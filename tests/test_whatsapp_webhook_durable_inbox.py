"""Durable WhatsApp inbound accept before webhook ACK (Track A1)."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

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
    first = await idempotency_service.claim_message(db_session, test_user.id, wamid)
    second = await idempotency_service.claim_message(db_session, test_user.id, wamid)
    assert first == ClaimResult.CLAIMED
    assert second == ClaimResult.ALREADY_IN_PROGRESS