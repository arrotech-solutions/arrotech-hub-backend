"""Durable WhatsApp inbound accept before webhook ACK (Track A1)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from tests.test_whatsapp_conversation_fifo import lease_redis  # noqa: F401

from src.models import Connection, ProcessedWebhookMessage
from src.services.idempotency_service import (
    AcceptResult,
    ClaimResult,
    InboundPersistError,
    idempotency_service,
)


def _sample_webhook_value(wamid: str, phone_number_id: str = "100200300"):
    return {
        "metadata": {"phone_number_id": phone_number_id},
        "messages": [
            {
                "id": wamid,
                "from": "254712345678",
                "timestamp": "1700000000",
                "type": "text",
                "text": {"body": "hello"},
            }
        ],
        "contacts": [
            {"wa_id": "254712345678", "profile": {"name": "Buyer"}},
        ],
    }


def _webhook_body(value: dict) -> dict:
    return {
        "entry": [
            {
                "changes": [{"value": value}],
            }
        ]
    }


@pytest.mark.asyncio
async def test_accept_persists_before_ack_and_dedupes_wamid(db_session, test_user):
    """First accept -> created; second same wamid -> duplicate; no second dispatch."""
    wamid = "wamid.DURABLE1"
    phone_number_id = "100200300"
    received_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    conn = Connection(
        user_id=test_user.id,
        platform="whatsapp",
        name="WA",
        config={"phone_number_id": phone_number_id, "access_token": "tok"},
        status="active",
    )
    db_session.add(conn)
    await db_session.commit()
    dispatch_count = {"n": 0}

    def _fake_dispatch(value, background_tasks):
        dispatch_count["n"] += 1

    with patch(
        "src.routers.whatsapp_webhook._dispatch_whatsapp_incoming",
        side_effect=_fake_dispatch,
    ):
        from src.routers.whatsapp_webhook import accept_and_dispatch_whatsapp_incoming

        first = await idempotency_service.accept_inbound_message(
            db_session,
            user_id=test_user.id,
            phone_number_id=phone_number_id,
            wa_message_id=wamid,
            payload_ref=f"wa:{phone_number_id}:{wamid}",
            received_at=received_at,
        )
        assert first == AcceptResult.created

        row = (
            await db_session.execute(
                select(ProcessedWebhookMessage).where(
                    ProcessedWebhookMessage.whatsapp_message_id == wamid
                )
            )
        ).scalar_one()
        assert row.phone_number_id == phone_number_id
        assert row.processing_status == "pending"

        second = await idempotency_service.accept_inbound_message(
            db_session,
            user_id=test_user.id,
            phone_number_id=phone_number_id,
            wa_message_id=wamid,
            payload_ref=f"wa:{phone_number_id}:{wamid}",
            received_at=received_at,
        )
        assert second == AcceptResult.duplicate

        value2 = _sample_webhook_value("wamid.DURABLE2", phone_number_id)
        await accept_and_dispatch_whatsapp_incoming(value2, db_session, None)
        assert dispatch_count["n"] == 1
        # Duplicate while still pending should re-enqueue (idempotent wake-up).
        await accept_and_dispatch_whatsapp_incoming(value2, db_session, None)
        assert dispatch_count["n"] == 2


@pytest.mark.asyncio
async def test_duplicate_pending_reenqueues_but_completed_does_not(db_session, test_user):
    wamid = "wamid.WAKEUP1"
    phone_number_id = "100200300"
    conn = Connection(
        user_id=test_user.id,
        platform="whatsapp",
        name="WA",
        config={"phone_number_id": phone_number_id, "access_token": "tok"},
        status="active",
    )
    db_session.add(conn)
    await db_session.commit()

    dispatch_count = {"n": 0}

    def _fake_dispatch(value, background_tasks):
        dispatch_count["n"] += 1

    value = _sample_webhook_value(wamid, phone_number_id)
    with patch(
        "src.routers.whatsapp_webhook._dispatch_whatsapp_incoming",
        side_effect=_fake_dispatch,
    ):
        from src.routers.whatsapp_webhook import accept_and_dispatch_whatsapp_incoming

        await accept_and_dispatch_whatsapp_incoming(value, db_session, None)
        assert dispatch_count["n"] == 1
        await accept_and_dispatch_whatsapp_incoming(value, db_session, None)
        assert dispatch_count["n"] == 2

        await idempotency_service.mark_completed(db_session, test_user.id, wamid)
        await accept_and_dispatch_whatsapp_incoming(value, db_session, None)
        assert dispatch_count["n"] == 2


@pytest.mark.asyncio
async def test_receive_webhook_sets_rls_bypass(client: AsyncClient):
    with patch(
        "src.routers.whatsapp_webhook.set_rls_bypass",
        new_callable=AsyncMock,
    ) as bypass_mock:
        response = await client.post("/api/whatsapp/webhook", json={"entry": []})
    assert response.status_code == 200
    bypass_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_accept_inbound_commit_failure_raises(db_session, test_user):
    wamid = "wamid.COMMITFAIL1"

    async def fail_commit(*_args, **_kwargs):
        raise RuntimeError("db down")

    with patch.object(db_session, "commit", side_effect=fail_commit):
        with pytest.raises(InboundPersistError):
            await idempotency_service.accept_inbound_message(
                db_session,
                user_id=test_user.id,
                phone_number_id="pn",
                wa_message_id=wamid,
                payload_ref=f"wa:pn:{wamid}",
                received_at=datetime.now(timezone.utc),
            )


@pytest.mark.asyncio
async def test_persist_failure_returns_non_2xx(
    client: AsyncClient, db_session, test_user
):
    """Webhook returns non-2xx when durable accept cannot commit."""
    wamid = "wamid.PERSISTFAIL1"
    phone_number_id = "100200300"
    conn = Connection(
        user_id=test_user.id,
        platform="whatsapp",
        name="WA",
        config={"phone_number_id": phone_number_id, "access_token": "tok"},
        status="active",
    )
    db_session.add(conn)
    await db_session.commit()

    body = _webhook_body(_sample_webhook_value(wamid, phone_number_id))
    celery_mock = MagicMock()

    async def failing_accept(*_args, **_kwargs):
        raise InboundPersistError("db down")

    with patch(
        "src.routers.whatsapp_webhook.idempotency_service.accept_inbound_message",
        side_effect=failing_accept,
    ), patch(
        "src.tasks.webhook_tasks.process_whatsapp_message_task",
        celery_mock,
    ):
        response = await client.post("/api/whatsapp/webhook", json=body)

    assert response.status_code >= 500
    celery_mock.delay.assert_not_called()


@pytest.mark.asyncio
async def test_webhook_persists_before_ok_and_dedupes_wamid(
    client: AsyncClient, db_session, test_user
):
    wamid = "wamid.HTTPDEDUP1"
    phone_number_id = "100200300"
    conn = Connection(
        user_id=test_user.id,
        platform="whatsapp",
        name="WA",
        config={"phone_number_id": phone_number_id, "access_token": "tok"},
        status="active",
    )
    db_session.add(conn)
    await db_session.commit()

    body = _webhook_body(_sample_webhook_value(wamid, phone_number_id))
    celery_mock = MagicMock()
    with patch(
        "src.tasks.webhook_tasks.process_whatsapp_message_task",
        celery_mock,
    ):
        r1 = await client.post("/api/whatsapp/webhook", json=body)
        r2 = await client.post("/api/whatsapp/webhook", json=body)

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert celery_mock.delay.call_count == 2

    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one_or_none()
    assert row is not None


@pytest.mark.asyncio
async def test_claim_pending_is_atomic_single_winner(db_session, test_user):
    wamid = "wamid.CLAIM1"
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id="pn",
        wa_message_id=wamid,
        payload_ref="wa:pn:wamid",
        received_at=datetime.now(timezone.utc),
    )
    first = await idempotency_service.claim_message(
        db_session, test_user.id, wamid, fifo_gate_passed=True
    )
    second = await idempotency_service.claim_message(db_session, test_user.id, wamid)
    assert first == ClaimResult.CLAIMED
    assert second == ClaimResult.ALREADY_IN_PROGRESS


@pytest.mark.asyncio
async def test_stale_pending_redispatched_by_recovery_sweep(
    db_session, test_user, lease_redis
):
    """Recovery poller re-enqueues durable accepts left pending past lease TTL."""
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS
    from src.services.whatsapp_inbound_recovery import requeue_stale_inbound_events

    wamid = "wamid.STALE_PENDING"
    phone_number_id = "recovery-pn"
    sender = "254700000099"
    received_at = datetime.now(timezone.utc) - timedelta(seconds=STALE_THRESHOLD_SECONDS + 60)

    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id=wamid,
        payload_ref=f"wa:{phone_number_id}:{wamid}",
        received_at=received_at,
        inbound_snapshot={
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [
                {
                    "id": wamid,
                    "from": sender,
                    "timestamp": "1700000000",
                    "type": "text",
                    "text": {"body": "hello"},
                }
            ],
            "contacts": [],
        },
    )
    dispatch_calls = []

    def _capture_dispatch(value, user_id=None, **_kwargs):
        dispatch_calls.append((value, user_id))

    result = await requeue_stale_inbound_events(
        db_session,
        dispatch=_capture_dispatch,
    )
    assert result["redispatched"] >= 1
    assert dispatch_calls
    assert dispatch_calls[0][0]["messages"][0]["id"] == wamid
    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one()
    assert row.recovery_attempts == 0
    assert row.last_redispatched_at is not None
    assert row.processing_status != "dead"


@pytest.mark.asyncio
async def test_max_recovery_attempts_dead_letters(db_session, test_user, lease_redis):
    from src.services.whatsapp_inbound_recovery import (
        MAX_INBOUND_RECOVERY_ATTEMPTS,
        requeue_stale_inbound_events,
    )
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS

    wamid = "wamid.DEAD1"
    phone_number_id = "recovery-pn"
    sender = "254700000098"
    received_at = datetime.now(timezone.utc) - timedelta(seconds=STALE_THRESHOLD_SECONDS + 60)

    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id=wamid,
        payload_ref=f"wa:{phone_number_id}:{wamid}",
        received_at=received_at,
        inbound_snapshot={
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [
                {"id": wamid, "from": sender, "type": "text", "text": {"body": "dead"}},
            ],
            "contacts": [],
        },
    )
    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one()
    row.recovery_attempts = MAX_INBOUND_RECOVERY_ATTEMPTS
    row.processing_status = "failed"
    row.received_at = received_at
    await db_session.commit()

    result = await requeue_stale_inbound_events(db_session, dispatch=lambda *a, **k: None)
    assert result["dead_lettered"] >= 1

    await db_session.refresh(row)
    assert row.processing_status == "dead"
    assert "max_attempts" in (row.dead_letter_reason or "")


@pytest.mark.asyncio
async def test_mark_completed_wins_over_erroneous_mark_dead(db_session, test_user):
    wamid = "wamid.COMPLETE_WINS"
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id="pn",
        sender_wa_id="254700000001",
        wa_message_id=wamid,
        payload_ref=f"wa:pn:{wamid}",
        received_at=datetime.now(timezone.utc),
    )
    await idempotency_service.mark_completed(db_session, test_user.id, wamid)
    dead = await idempotency_service.mark_dead(
        db_session, test_user.id, wamid, "inbound_recovery_max_attempts"
    )
    assert dead is False
    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one()
    assert row.processing_status == "completed"


@pytest.mark.asyncio
async def test_recovery_skips_pending_when_fifo_lease_held(
    db_session, test_user, lease_redis
):
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS
    from src.services.whatsapp_inbound_recovery import requeue_stale_inbound_events
    from src.services.whatsapp_conversation_fifo import acquire_lease, conversation_key

    wamid = "wamid.PENDING_HELD"
    phone_number_id = "9034"
    sender = "254733344455"
    received_at = datetime.now(timezone.utc) - timedelta(
        seconds=STALE_THRESHOLD_SECONDS + 60
    )
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id=wamid,
        payload_ref=f"wa:{phone_number_id}:{wamid}",
        received_at=received_at,
        inbound_snapshot={
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [
                {
                    "id": wamid,
                    "from": sender,
                    "type": "text",
                    "text": {"body": "hi"},
                }
            ],
            "contacts": [],
        },
    )
    key = conversation_key(test_user.id, phone_number_id, sender)
    assert await acquire_lease(key, "owner-pending", ttl_seconds=900) is True
    dispatch_calls = []

    def _noop(*_a, **_k):
        dispatch_calls.append(1)

    result = await requeue_stale_inbound_events(db_session, dispatch=_noop)
    assert result.get("skipped_lease_held", 0) >= 1
    assert not dispatch_calls


@pytest.mark.asyncio
async def test_pending_repeat_redispatch_increments_attempts(
    db_session, test_user, lease_redis
):
    """Second stale wakeup after no progress increments recovery_attempts."""
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS
    from src.services.whatsapp_inbound_recovery import requeue_stale_inbound_events

    wamid = "wamid.PENDING_REPEAT"
    phone_number_id = "recovery-pn"
    sender = "254700000097"
    received_at = datetime.now(timezone.utc) - timedelta(
        seconds=STALE_THRESHOLD_SECONDS + 120
    )
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id=wamid,
        payload_ref=f"wa:{phone_number_id}:{wamid}",
        received_at=received_at,
        inbound_snapshot={
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [
                {
                    "id": wamid,
                    "from": sender,
                    "type": "text",
                    "text": {"body": "still here"},
                }
            ],
            "contacts": [],
        },
    )
    now = datetime.utcnow()
    await requeue_stale_inbound_events(db_session, dispatch=lambda *a, **k: None, now=now)
    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one()
    assert row.recovery_attempts == 0
    assert row.last_redispatched_at is not None

    row.last_redispatched_at = now - timedelta(seconds=STALE_THRESHOLD_SECONDS + 30)
    await db_session.commit()
    await requeue_stale_inbound_events(
        db_session, dispatch=lambda *a, **k: None, now=now
    )
    await db_session.refresh(row)
    assert row.recovery_attempts == 1


@pytest.mark.asyncio
async def test_started_stale_without_lease_becomes_failed(
    db_session, test_user, lease_redis
):
    from src.services.idempotency_service import ClaimResult, STALE_THRESHOLD_SECONDS
    from src.services.whatsapp_inbound_recovery import requeue_stale_inbound_events

    wamid = "wamid.STARTED_FAIL"
    phone_number_id = "9036"
    sender = "254755566677"
    received_at = datetime.now(timezone.utc) - timedelta(
        seconds=STALE_THRESHOLD_SECONDS + 60
    )
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id=wamid,
        payload_ref=f"wa:{phone_number_id}:{wamid}",
        received_at=received_at,
        inbound_snapshot={
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [
                {"id": wamid, "from": sender, "type": "text", "text": {"body": "x"}}
            ],
            "contacts": [],
        },
    )
    assert (
        await idempotency_service.claim_message(
            db_session, test_user.id, wamid, fifo_gate_passed=True
        )
        == ClaimResult.CLAIMED
    )
    result = await requeue_stale_inbound_events(db_session, dispatch=lambda *a, **k: None)
    assert result.get("started_to_failed", 0) >= 1
    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one()
    assert row.processing_status == "failed"


@pytest.mark.asyncio
async def test_failed_row_hits_dead_after_max_recovery_attempts(
    db_session, test_user, lease_redis
):
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS
    from src.services.whatsapp_inbound_recovery import (
        MAX_INBOUND_RECOVERY_ATTEMPTS,
        requeue_stale_inbound_events,
    )

    wamid = "wamid.FAILED_MAX"
    phone_number_id = "9037"
    sender = "254766677788"
    received_at = datetime.now(timezone.utc) - timedelta(
        seconds=STALE_THRESHOLD_SECONDS + 60
    )
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id=wamid,
        payload_ref=f"wa:{phone_number_id}:{wamid}",
        received_at=received_at,
        inbound_snapshot={
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [
                {"id": wamid, "from": sender, "type": "text", "text": {"body": "go"}}
            ],
            "contacts": [],
        },
    )
    await idempotency_service.mark_failed(db_session, test_user.id, wamid)
    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one()
    row.recovery_attempts = MAX_INBOUND_RECOVERY_ATTEMPTS
    await db_session.commit()

    result = await requeue_stale_inbound_events(db_session, dispatch=lambda *a, **k: None)
    assert result.get("dead_lettered", 0) >= 1
    await db_session.refresh(row)
    assert row.processing_status == "dead"


async def _seed_stale_replayable(
    db_session,
    test_user,
    *,
    wamid: str,
    phone_number_id: str,
    sender: str,
    body: str = "retry me",
):
    """Accept a replayable inbox row already older than the lease TTL."""
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS

    received_at = datetime.now(timezone.utc) - timedelta(
        seconds=STALE_THRESHOLD_SECONDS + 180
    )
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id=wamid,
        payload_ref=f"wa:{phone_number_id}:{wamid}",
        received_at=received_at,
        inbound_snapshot={
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [
                {
                    "id": wamid,
                    "from": sender,
                    "type": "text",
                    "text": {"body": body},
                }
            ],
            "contacts": [],
        },
    )
    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one()
    return row


@pytest.mark.asyncio
async def test_failed_row_not_dead_on_beats_inside_lease_ttl(
    db_session, test_user, lease_redis
):
    """Consecutive 5-minute beats must not DLQ a failed row inside one lease."""
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS
    from src.services.whatsapp_inbound_recovery import (
        MAX_INBOUND_RECOVERY_ATTEMPTS,
        requeue_stale_inbound_events,
    )

    wamid = "wamid.FAILED_LEASE"
    row = await _seed_stale_replayable(
        db_session,
        test_user,
        wamid=wamid,
        phone_number_id="9041",
        sender="254700111001",
    )
    await idempotency_service.mark_failed(db_session, test_user.id, wamid)
    await db_session.refresh(row)
    row.recovery_attempts = MAX_INBOUND_RECOVERY_ATTEMPTS - 1
    row.last_redispatched_at = None
    await db_session.commit()

    calls = []
    origin = datetime.utcnow()
    first = await requeue_stale_inbound_events(
        db_session,
        now=origin,
        dispatch=lambda *a, **k: calls.append(1),
    )
    assert first["redispatched"] == 1
    assert first["dead_lettered"] == 0
    await db_session.refresh(row)
    assert row.processing_status == "failed"
    assert row.recovery_attempts == MAX_INBOUND_RECOVERY_ATTEMPTS
    assert row.last_redispatched_at is not None

    for minutes in (5, 10):
        beat = await requeue_stale_inbound_events(
            db_session,
            now=origin + timedelta(minutes=minutes),
            dispatch=lambda *a, **k: calls.append(1),
        )
        assert beat["redispatched"] == 0
        assert beat["dead_lettered"] == 0

    await db_session.refresh(row)
    assert row.processing_status == "failed"
    assert row.recovery_attempts == MAX_INBOUND_RECOVERY_ATTEMPTS
    assert len(calls) == 1
    assert minutes * 60 < STALE_THRESHOLD_SECONDS

    claim = await idempotency_service.claim_message(
        db_session, test_user.id, wamid, fifo_gate_passed=True
    )
    assert claim == ClaimResult.STALE_RETRY


@pytest.mark.asyncio
async def test_failed_row_dies_only_after_max_cycles_spaced_by_ttl(
    db_session, test_user, lease_redis
):
    """MAX failed redispatches, each a lease TTL apart, then the next eligible beat DLQs."""
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS
    from src.services.whatsapp_inbound_recovery import (
        MAX_INBOUND_RECOVERY_ATTEMPTS,
        requeue_stale_inbound_events,
    )

    wamid = "wamid.FAILED_SPACED"
    row = await _seed_stale_replayable(
        db_session,
        test_user,
        wamid=wamid,
        phone_number_id="9042",
        sender="254700111002",
    )
    await idempotency_service.mark_failed(db_session, test_user.id, wamid)
    await db_session.refresh(row)
    row.recovery_attempts = 0
    row.last_redispatched_at = None
    await db_session.commit()

    origin = datetime.utcnow()
    step = timedelta(seconds=STALE_THRESHOLD_SECONDS + 5)
    calls = []
    for cycle in range(MAX_INBOUND_RECOVERY_ATTEMPTS):
        beat = await requeue_stale_inbound_events(
            db_session,
            now=origin + step * cycle,
            dispatch=lambda *a, **k: calls.append(1),
        )
        assert beat["redispatched"] == 1
        assert beat["dead_lettered"] == 0
        await db_session.refresh(row)
        assert row.processing_status == "failed"
        assert row.recovery_attempts == cycle + 1

    last_wake = origin + step * (MAX_INBOUND_RECOVERY_ATTEMPTS - 1)
    inside = await requeue_stale_inbound_events(
        db_session,
        now=last_wake + timedelta(seconds=STALE_THRESHOLD_SECONDS - 30),
        dispatch=lambda *a, **k: calls.append(1),
    )
    assert inside["redispatched"] == 0
    assert inside["dead_lettered"] == 0
    await db_session.refresh(row)
    assert row.processing_status == "failed"

    dying = await requeue_stale_inbound_events(
        db_session,
        now=last_wake + timedelta(seconds=STALE_THRESHOLD_SECONDS + 30),
        dispatch=lambda *a, **k: calls.append(1),
    )
    assert dying["dead_lettered"] == 1
    assert dying["redispatched"] == 0
    await db_session.refresh(row)
    assert row.processing_status == "dead"
    assert len(calls) == MAX_INBOUND_RECOVERY_ATTEMPTS


@pytest.mark.asyncio
async def test_started_to_failed_gets_redispatch_before_dead(
    db_session, test_user, lease_redis
):
    """A crashed started row at high attempts is reclassified, then redispatched once."""
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS
    from src.services.whatsapp_inbound_recovery import (
        MAX_INBOUND_RECOVERY_ATTEMPTS,
        requeue_stale_inbound_events,
    )

    wamid = "wamid.STARTED_REDISPATCH"
    phone_number_id = "9043"
    sender = "254700111003"
    row = await _seed_stale_replayable(
        db_session,
        test_user,
        wamid=wamid,
        phone_number_id=phone_number_id,
        sender=sender,
    )
    assert (
        await idempotency_service.claim_message(
            db_session, test_user.id, wamid, fifo_gate_passed=True
        )
        == ClaimResult.CLAIMED
    )
    await db_session.refresh(row)
    row.recovery_attempts = MAX_INBOUND_RECOVERY_ATTEMPTS - 1
    row.last_redispatched_at = datetime.utcnow()
    await db_session.commit()

    calls = []
    now = datetime.utcnow()
    reclass = await requeue_stale_inbound_events(
        db_session,
        now=now,
        dispatch=lambda *a, **k: calls.append(1),
    )
    assert reclass["started_to_failed"] >= 1
    assert reclass["redispatched"] == 0
    assert reclass["dead_lettered"] == 0
    await db_session.refresh(row)
    assert row.processing_status == "failed"
    assert row.last_redispatched_at is None
    assert row.recovery_attempts == MAX_INBOUND_RECOVERY_ATTEMPTS - 1

    follow = await requeue_stale_inbound_events(
        db_session,
        now=now + timedelta(minutes=5),
        dispatch=lambda *a, **k: calls.append(1),
    )
    assert follow["redispatched"] == 1
    assert follow["dead_lettered"] == 0
    await db_session.refresh(row)
    assert row.processing_status == "failed"
    assert row.recovery_attempts == MAX_INBOUND_RECOVERY_ATTEMPTS
    assert len(calls) == 1
    assert 5 * 60 < STALE_THRESHOLD_SECONDS


@pytest.mark.asyncio
async def test_claim_without_fifo_gate_leaves_pending(db_session, test_user):
    """Duplicate delivery must not pending→started before FIFO gate."""
    from src.services.idempotency_service import ClaimResult

    wamid = "wamid.NOGATE1"
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id="pn",
        sender_wa_id="254711122233",
        wa_message_id=wamid,
        payload_ref="wa:pn:wamid",
        received_at=datetime.now(timezone.utc),
    )
    assert (
        await idempotency_service.claim_message(db_session, test_user.id, wamid)
        == ClaimResult.ALREADY_IN_PROGRESS
    )
    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one()
    assert row.processing_status == "pending"
    assert (
        await idempotency_service.claim_message(
            db_session, test_user.id, wamid, fifo_gate_passed=True
        )
        == ClaimResult.CLAIMED
    )


async def test_recovery_skips_when_fifo_lease_held(
    db_session, test_user, lease_redis
):
    """Stale pending rows are not redispatched while another owner holds the lease."""
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS
    from src.services.whatsapp_inbound_recovery import requeue_stale_inbound_events
    from src.services.whatsapp_conversation_fifo import acquire_lease, conversation_key

    wamid = "wamid.LEASE_BLOCK"
    phone_number_id = "9033"
    sender = "254711122233"
    received_at = datetime.now(timezone.utc) - timedelta(
        seconds=STALE_THRESHOLD_SECONDS + 30
    )
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id=wamid,
        payload_ref=f"wa:{phone_number_id}:{wamid}",
        received_at=received_at,
        inbound_snapshot={
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [
                {"id": wamid, "from": sender, "type": "text", "text": {"body": "x"}}
            ],
            "contacts": [],
        },
    )

    key = conversation_key(test_user.id, phone_number_id, sender)
    assert await acquire_lease(key, "owner-a", ttl_seconds=900) is True

    result = await requeue_stale_inbound_events(db_session, dispatch=lambda *a, **k: None)
    assert result.get("skipped_lease_held", 0) >= 1


@pytest.mark.asyncio
async def test_recovery_skips_when_lease_probe_unknown(db_session, test_user):
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS
    from src.services.whatsapp_inbound_recovery import requeue_stale_inbound_events

    wamid = "wamid.LEASE_UNKNOWN"
    phone_number_id = "9035"
    sender = "254744455566"
    received_at = datetime.now(timezone.utc) - timedelta(
        seconds=STALE_THRESHOLD_SECONDS + 60
    )
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id=wamid,
        payload_ref=f"wa:{phone_number_id}:{wamid}",
        received_at=received_at,
        inbound_snapshot={
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [
                {
                    "id": wamid,
                    "from": sender,
                    "type": "text",
                    "text": {"body": "wake"},
                }
            ],
            "contacts": [],
        },
    )
    dispatch_calls = []

    with patch(
        "src.services.whatsapp_inbound_recovery.probe_fifo_lease",
        return_value=("unknown", None),
    ):
        result = await requeue_stale_inbound_events(
            db_session,
            dispatch=lambda *a, **k: dispatch_calls.append(1),
        )
    assert result.get("skipped_lease_held", 0) >= 1
    assert not dispatch_calls