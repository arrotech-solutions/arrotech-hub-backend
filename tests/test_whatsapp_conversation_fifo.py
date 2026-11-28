"""Distributed per-conversation FIFO lease (Track A2)."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select

from src.models import ProcessedWebhookMessage
from src.services.idempotency_service import AcceptResult, ClaimResult, idempotency_service
from src.services.whatsapp_conversation_fifo import (
    DEFAULT_LEASE_TTL_SECONDS,
    acquire_lease,
    conversation_key,
    evaluate_fifo_gate,
    is_lowest_unprocessed_sequence,
    reclaim_expired_leases,
    release_lease,
    renew_lease,
)


class _InMemoryLeaseRedis:
    """Minimal Redis subset for lease tests (multi-key NX + TTL)."""

    def __init__(self):
        self._store: dict[str, tuple[str, float | None]] = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and self.get(key) is not None:
            return False
        expiry = None
        if ex is not None:
            import time

            expiry = time.time() + ex
        self._store[key] = (value, expiry)
        return True

    def get(self, key):
        import time

        if key not in self._store:
            return None
        value, expiry = self._store[key]
        if expiry is not None and time.time() >= expiry:
            del self._store[key]
            return None
        return value

    def ttl(self, key):
        import time

        if key not in self._store:
            return -2
        _, expiry = self._store[key]
        if expiry is None:
            return -1
        remaining = expiry - time.time()
        if remaining <= 0:
            del self._store[key]
            return -2
        return int(remaining)

    def expire(self, key, seconds):
        if key not in self._store:
            return False
        import time

        value, _ = self._store[key]
        self._store[key] = (value, time.time() + seconds)
        return True

    def delete(self, key):
        if key in self._store:
            del self._store[key]
            return 1
        return 0

    def eval(self, script, numkeys, key, owner):
        if self.get(key) == owner:
            return self.delete(key)
        return 0

    def scan_iter(self, match=None):
        import fnmatch

        for key in list(self._store.keys()):
            if match and not fnmatch.fnmatch(key, match):
                continue
            yield key


@pytest.fixture
def lease_redis():
    client = _InMemoryLeaseRedis()
    with patch(
        "src.services.whatsapp_conversation_fifo._lease_redis_client",
        return_value=client,
    ):
        yield client


def test_conversation_key_includes_tenant_and_sender():
    uid = uuid.uuid4()
    k1 = conversation_key(uid, "pn-100", "254700000001")
    k2 = conversation_key(uid, "pn-100", "254700000002")
    k3 = conversation_key(uuid.uuid4(), "pn-100", "254700000001")
    assert k1 != k2
    assert k1 != k3
    assert "pn-100" in k1
    assert str(uid) in k1


def test_default_lease_ttl_aligns_with_stale_claim_window():
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS

    assert DEFAULT_LEASE_TTL_SECONDS == STALE_THRESHOLD_SECONDS


@pytest.mark.asyncio
async def test_only_one_worker_acquires_lease(lease_redis):
    key = "wa:test:conv:1"
    a = await acquire_lease(key, "worker-a", ttl_seconds=60)
    b = await acquire_lease(key, "worker-b", ttl_seconds=60)
    assert a is True
    assert b is False
    await release_lease(key, "worker-a")
    c = await acquire_lease(key, "worker-b", ttl_seconds=60)
    assert c is True


@pytest.mark.asyncio
async def test_renew_lease_extends_holder(lease_redis):
    key = "wa:test:conv:renew"
    owner = "worker-renew"
    assert await acquire_lease(key, owner, ttl_seconds=2) is True
    assert await renew_lease(key, owner, ttl_seconds=60) is True
    assert await acquire_lease(key, "other", ttl_seconds=60) is False
    await asyncio.sleep(2.1)
    lease_key = f"wa:fifo:lease:{key}"
    assert lease_redis.get(lease_key) is not None


@pytest.mark.asyncio
async def test_expired_lease_is_reclaimable(lease_redis):
    key = "wa:test:conv:expired"
    assert await acquire_lease(key, "worker-a", ttl_seconds=1) is True
    await asyncio.sleep(1.1)
    assert await acquire_lease(key, "worker-b", ttl_seconds=60) is True


@pytest.mark.asyncio
async def test_reclaim_expired_leases_clears_stale_keys(lease_redis):
    key = "wa:fifo:lease:stale"
    lease_redis._store[key] = ("orphan", None)
    cleared = await reclaim_expired_leases(now=datetime.now(timezone.utc))
    assert cleared >= 1
    assert key not in lease_redis._store


@pytest.mark.asyncio
async def test_accept_assigns_monotonic_sequence_per_conversation(db_session, test_user):
    phone_number_id = "9001"
    sender = "254711111111"
    received_at = datetime(2026, 6, 1, tzinfo=timezone.utc)

    for wamid in ["wamid.SEQ1", "wamid.SEQ2", "wamid.SEQ3"]:
        result = await idempotency_service.accept_inbound_message(
            db_session,
            user_id=test_user.id,
            phone_number_id=phone_number_id,
            sender_wa_id=sender,
            wa_message_id=wamid,
            payload_ref=f"wa:{phone_number_id}:{wamid}",
            received_at=received_at,
        )
        assert result == AcceptResult.created

    rows = (
        await db_session.execute(
            select(ProcessedWebhookMessage)
            .where(
                ProcessedWebhookMessage.user_id == test_user.id,
                ProcessedWebhookMessage.phone_number_id == phone_number_id,
                ProcessedWebhookMessage.sender_wa_id == sender,
            )
            .order_by(ProcessedWebhookMessage.conversation_sequence)
        )
    ).scalars().all()
    assert [r.conversation_sequence for r in rows] == [1, 2, 3]


@pytest.mark.asyncio
async def test_lower_sequence_must_process_before_higher(db_session, test_user, lease_redis):
    phone_number_id = "9002"
    sender = "254722222222"
    received_at = datetime(2026, 6, 1, tzinfo=timezone.utc)
    wamids = ["wamid.FIFO_A", "wamid.FIFO_B"]
    for wamid in wamids:
        await idempotency_service.accept_inbound_message(
            db_session,
            user_id=test_user.id,
            phone_number_id=phone_number_id,
            sender_wa_id=sender,
            wa_message_id=wamid,
            payload_ref=f"wa:{phone_number_id}:{wamid}",
            received_at=received_at,
        )

    assert await is_lowest_unprocessed_sequence(
        db_session,
        test_user.id,
        phone_number_id,
        sender,
        sequence=1,
        wa_message_id="wamid.FIFO_A",
    )
    assert not await is_lowest_unprocessed_sequence(
        db_session,
        test_user.id,
        phone_number_id,
        sender,
        sequence=2,
        wa_message_id="wamid.FIFO_B",
    )


@pytest.mark.asyncio
async def test_evaluate_fifo_gate_lower_sequence_first(db_session, test_user, lease_redis):
    phone_number_id = "9010"
    sender = "254733333333"
    for idx, wamid in enumerate(["wamid.GATE_1", "wamid.GATE_2"]):
        await idempotency_service.accept_inbound_message(
            db_session,
            user_id=test_user.id,
            phone_number_id=phone_number_id,
            sender_wa_id=sender,
            wa_message_id=wamid,
            payload_ref=f"wa:{phone_number_id}:{wamid}",
            received_at=datetime(2026, 6, 1, idx, 0, tzinfo=timezone.utc),
        )

    head = await evaluate_fifo_gate(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id="wamid.GATE_1",
        owner="worker-head",
    )
    tail = await evaluate_fifo_gate(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id="wamid.GATE_2",
        owner="worker-tail",
    )
    assert head.proceed is True
    assert tail.proceed is False
    assert tail.reason == "not_head_of_queue"


@pytest.mark.asyncio
async def test_null_sequence_does_not_bypass_gate(db_session, test_user, lease_redis):
    phone_number_id = "9011"
    sender = "254744444444"
    row = ProcessedWebhookMessage(
        id=uuid.uuid4(),
        user_id=test_user.id,
        whatsapp_message_id="wamid.LEGACY_NULL",
        processing_status="pending",
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        conversation_sequence=None,
    )
    db_session.add(row)
    await db_session.commit()

    gate = await evaluate_fifo_gate(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id="wamid.LEGACY_NULL",
        owner="worker-legacy",
    )
    assert gate.proceed is True
    refreshed = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == "wamid.LEGACY_NULL"
            )
        )
    ).scalar_one()
    assert refreshed.conversation_sequence == 1


@pytest.mark.asyncio
async def test_wrong_sender_fallback_defers_when_row_has_no_sender(
    db_session, test_user, lease_redis
):
    phone_number_id = "9012"
    row = ProcessedWebhookMessage(
        id=uuid.uuid4(),
        user_id=test_user.id,
        whatsapp_message_id="wamid.SENDER_GAP",
        processing_status="pending",
        phone_number_id=phone_number_id,
        sender_wa_id=None,
        conversation_sequence=1,
    )
    db_session.add(row)
    await db_session.commit()

    gate = await evaluate_fifo_gate(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id="254799999999",
        wa_message_id="wamid.SENDER_GAP",
        owner="worker-wrong",
    )
    assert gate.proceed is False
    assert gate.reason == "missing_inbound_event"


@pytest.mark.asyncio
async def test_evaluate_uses_accept_sender_not_mismatched_hint(
    db_session, test_user, lease_redis
):
    phone_number_id = "9013"
    sender = "254766666666"
    received_at = datetime(2026, 6, 1, tzinfo=timezone.utc)
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id="wamid.AUTH_SENDER",
        payload_ref=f"wa:{phone_number_id}:wamid.AUTH_SENDER",
        received_at=received_at,
    )
    gate = await evaluate_fifo_gate(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id="254700000000",
        wa_message_id="wamid.AUTH_SENDER",
        owner="worker-auth",
    )
    assert gate.proceed is True


@pytest.mark.asyncio
async def test_reconcile_null_older_sequenced_younger_exact_pair(
    db_session, test_user, lease_redis,
):
    """Older pending NULL + younger pending sequence=1: younger must defer after reconcile."""
    phone_number_id = "9030"
    sender = "254799999991"
    older = ProcessedWebhookMessage(
        id=uuid.uuid4(),
        user_id=test_user.id,
        whatsapp_message_id="wamid.EXACT_OLD",
        processing_status="pending",
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        conversation_sequence=None,
        created_at=datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc),
        received_at=datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc),
    )
    younger = ProcessedWebhookMessage(
        id=uuid.uuid4(),
        user_id=test_user.id,
        whatsapp_message_id="wamid.EXACT_YOUNG",
        processing_status="pending",
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        conversation_sequence=1,
        created_at=datetime(2026, 3, 1, 9, 5, tzinfo=timezone.utc),
        received_at=datetime(2026, 3, 1, 9, 5, tzinfo=timezone.utc),
    )
    db_session.add_all([older, younger])
    await db_session.commit()

    gate = await evaluate_fifo_gate(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id="wamid.EXACT_YOUNG",
        owner="worker-exact-young",
    )
    assert gate.proceed is False
    old_row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == "wamid.EXACT_OLD"
            )
        )
    ).scalar_one()
    young_row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == "wamid.EXACT_YOUNG"
            )
        )
    ).scalar_one()
    assert old_row.conversation_sequence == 1
    assert young_row.conversation_sequence == 2
    assert old_row.processing_status == "pending"


@pytest.mark.asyncio
async def test_younger_sequenced_blocked_by_older_null_sibling(
    db_session, test_user, lease_redis
):
    """Younger row with sequence N must not run while an older null sibling is pending."""
    phone_number_id = "9020"
    sender = "254788888888"
    older = ProcessedWebhookMessage(
        id=uuid.uuid4(),
        user_id=test_user.id,
        whatsapp_message_id="wamid.NULL_OLD",
        processing_status="pending",
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        conversation_sequence=None,
        created_at=datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
        received_at=datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
    )
    younger = ProcessedWebhookMessage(
        id=uuid.uuid4(),
        user_id=test_user.id,
        whatsapp_message_id="wamid.SEQ_YOUNG",
        processing_status="pending",
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        conversation_sequence=1,
        created_at=datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc),
        received_at=datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc),
    )
    db_session.add_all([older, younger])
    await db_session.commit()

    gate = await evaluate_fifo_gate(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id="wamid.SEQ_YOUNG",
        owner="worker-young",
    )
    assert gate.proceed is False
    assert gate.reason == "not_head_of_queue"
    young_row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == "wamid.SEQ_YOUNG"
            )
        )
    ).scalar_one()
    assert young_row.conversation_sequence == 2

    head = await evaluate_fifo_gate(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id="wamid.NULL_OLD",
        owner="worker-old",
    )
    assert head.proceed is True
    assert (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == "wamid.NULL_OLD"
            )
        )
    ).scalar_one().conversation_sequence == 1


@pytest.mark.asyncio
async def test_background_process_message_defers_younger_fifo(
    db_session, test_user, async_engine, lease_redis
):
    """Worker path returns early when FIFO blocks a younger wamid."""
    from unittest.mock import AsyncMock, patch

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.models import WhatsAppContact, WhatsAppMessage
    from src.routers.whatsapp_webhook import background_process_message
    from src.services.whatsapp_workflow_trigger import WhatsAppWorkflowTrigger

    phone_number_id = "9021"
    sender = "254777777777"
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id="wamid.BG_OLD",
        payload_ref=f"wa:{phone_number_id}:wamid.BG_OLD",
        received_at=datetime(2026, 2, 1, 9, 0, tzinfo=timezone.utc),
    )
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id="wamid.BG_YOUNG",
        payload_ref=f"wa:{phone_number_id}:wamid.BG_YOUNG",
        received_at=datetime(2026, 2, 1, 9, 5, tzinfo=timezone.utc),
    )

    contact = WhatsAppContact(
        user_id=test_user.id,
        phone_number=sender,
        name="Buyer",
    )
    db_session.add(contact)
    await db_session.commit()
    await db_session.refresh(contact)

    msg = WhatsAppMessage(
        user_id=test_user.id,
        contact_id=contact.id,
        direction="incoming",
        message_type="text",
        content="second",
        whatsapp_message_id="wamid.BG_YOUNG",
        status="delivered",
    )
    db_session.add(msg)
    await db_session.commit()
    await db_session.refresh(msg)

    workflow_mock = AsyncMock()
    maker = async_sessionmaker(
        async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    with patch(
        "src.routers.whatsapp_webhook.get_session_maker",
        return_value=maker,
    ), patch.object(
        WhatsAppWorkflowTrigger,
        "has_active_conversational_agent",
        new=AsyncMock(return_value=True),
    ), patch.object(
        WhatsAppWorkflowTrigger,
        "on_message_received",
        workflow_mock,
    ), patch(
        "src.services.whatsapp_service.WhatsAppService.mark_message_read",
        new=AsyncMock(return_value=None),
    ):
        await background_process_message(
            test_user.id,
            contact.id,
            msg.id,
        )

    workflow_mock.assert_not_called()
    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == "wamid.BG_YOUNG"
            )
        )
    ).scalar_one()
    assert row.processing_status == "pending"


@pytest.mark.asyncio
async def test_missing_identity_defers_without_lease(db_session, test_user, lease_redis):
    gate = await evaluate_fifo_gate(
        db_session,
        user_id=test_user.id,
        phone_number_id="",
        sender_wa_id="",
        wa_message_id="wamid.NONE",
        owner="worker-x",
    )
    assert gate.proceed is False
    assert gate.reason == "incomplete_conversation_identity"


@pytest.mark.asyncio
async def test_active_lease_blocks_other_owner_stale_reclaim(
    db_session, test_user, async_engine, lease_redis
):
    """Owner B must not STALE_RETRY or process a message while owner A holds the FIFO lease.

    Production break: claim_message reclaims a started row older than
    STALE_THRESHOLD even when another owner still holds the Redis lease, and a
    second worker then treats that reclaim as permission to process.
    """
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.models import WhatsAppContact, WhatsAppMessage
    from src.routers.whatsapp_webhook import background_process_message
    from src.services.idempotency_service import STALE_THRESHOLD_SECONDS
    from src.services.whatsapp_workflow_trigger import WhatsAppWorkflowTrigger

    phone_number_id = "9030"
    sender = "254788888888"
    wamid = "wamid.STALE_HELD"
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id=wamid,
        payload_ref=f"wa:{phone_number_id}:{wamid}",
        received_at=datetime(2026, 3, 1, 8, 0, tzinfo=timezone.utc),
    )
    assert (
        await idempotency_service.claim_message(
            db_session, test_user.id, wamid, fifo_gate_passed=True
        )
        == ClaimResult.CLAIMED
    )
    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one()
    stale_at = datetime.utcnow() - timedelta(seconds=STALE_THRESHOLD_SECONDS + 30)
    row.created_at = stale_at
    row.received_at = stale_at
    await db_session.commit()

    key = conversation_key(test_user.id, phone_number_id, sender)
    assert await acquire_lease(key, "owner-a", ttl_seconds=900) is True

    stolen = await idempotency_service.claim_message(
        db_session, test_user.id, wamid, lease_owner="owner-b"
    )
    assert stolen == ClaimResult.ALREADY_IN_PROGRESS
    await db_session.refresh(row)
    assert row.processing_status == "started"
    claim_age = datetime.utcnow() - row.created_at.replace(tzinfo=None)
    assert claim_age.total_seconds() > STALE_THRESHOLD_SECONDS

    contact = WhatsAppContact(
        user_id=test_user.id,
        phone_number=sender,
        name="Buyer",
    )
    db_session.add(contact)
    await db_session.commit()
    await db_session.refresh(contact)
    msg = WhatsAppMessage(
        user_id=test_user.id,
        contact_id=contact.id,
        direction="incoming",
        message_type="text",
        content="one",
        whatsapp_message_id=wamid,
        status="delivered",
    )
    db_session.add(msg)
    await db_session.commit()
    await db_session.refresh(msg)

    workflow_mock = AsyncMock()
    maker = async_sessionmaker(
        async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    with patch(
        "src.routers.whatsapp_webhook.get_session_maker",
        return_value=maker,
    ), patch.object(
        WhatsAppWorkflowTrigger,
        "has_active_conversational_agent",
        new=AsyncMock(return_value=True),
    ), patch.object(
        WhatsAppWorkflowTrigger,
        "on_message_received",
        workflow_mock,
    ), patch(
        "src.services.whatsapp_service.WhatsAppService.mark_message_read",
        new=AsyncMock(return_value=None),
    ):
        await background_process_message(
            test_user.id,
            contact.id,
            msg.id,
            lease_owner="owner-b",
        )

    workflow_mock.assert_not_called()
    await db_session.refresh(row)
    assert row.processing_status == "started"
    assert lease_redis.get(f"wa:fifo:lease:{key}") == "owner-a"

    await release_lease(key, "owner-a")
    assert await acquire_lease(key, "owner-b", ttl_seconds=900) is True
    reclaimed = await idempotency_service.claim_message(
        db_session, test_user.id, wamid, lease_owner="owner-b"
    )
    assert reclaimed == ClaimResult.STALE_RETRY


@pytest.mark.asyncio
async def test_heartbeat_signals_lease_lost_on_renew_failure(lease_redis):
    """A failed renew must signal lease loss on the first failure, not after backoff."""
    from src.services.whatsapp_conversation_fifo import lease_heartbeat_loop

    key = "wa:test:conv:hb-fail"
    owner = "owner-a"
    assert await acquire_lease(key, owner, ttl_seconds=60) is True
    stop = asyncio.Event()
    lost = asyncio.Event()

    async def _renew_fails(_key, _owner, *, ttl_seconds):
        return False

    with patch(
        "src.services.whatsapp_conversation_fifo.renew_lease",
        side_effect=_renew_fails,
    ):
        task = asyncio.create_task(
            lease_heartbeat_loop(key, owner, stop, lost, interval_seconds=0.01)
        )
        try:
            try:
                await asyncio.wait_for(lost.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass
        finally:
            stop.set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    assert lost.is_set()


@pytest.mark.asyncio
async def test_renew_failure_during_agent_stops_turn(
    db_session, test_user, async_engine, lease_redis
):
    """Renew failure while the agent is running must stop the turn and stay retryable.

    Production break: lease_lost is read only before on_message_received, and the
    heartbeat waits out renew backoff, so the agent finishes and the wamid is
    marked completed after the lease renew has already failed.
    """
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    import src.services.whatsapp_conversation_fifo as fifo_mod
    from src.models import WhatsAppContact, WhatsAppMessage
    from src.routers.whatsapp_webhook import background_process_message
    from src.services.whatsapp_workflow_trigger import WhatsAppWorkflowTrigger

    phone_number_id = "9031"
    sender = "254799999999"
    wamid = "wamid.RENEW_LOST"
    await idempotency_service.accept_inbound_message(
        db_session,
        user_id=test_user.id,
        phone_number_id=phone_number_id,
        sender_wa_id=sender,
        wa_message_id=wamid,
        payload_ref=f"wa:{phone_number_id}:{wamid}",
        received_at=datetime(2026, 3, 2, 8, 0, tzinfo=timezone.utc),
    )
    contact = WhatsAppContact(
        user_id=test_user.id,
        phone_number=sender,
        name="Buyer",
    )
    db_session.add(contact)
    await db_session.commit()
    await db_session.refresh(contact)
    msg = WhatsAppMessage(
        user_id=test_user.id,
        contact_id=contact.id,
        direction="incoming",
        message_type="text",
        content="hello",
        whatsapp_message_id=wamid,
        status="delivered",
    )
    db_session.add(msg)
    await db_session.commit()
    await db_session.refresh(msg)

    agent_entered = asyncio.Event()
    agent_finished = asyncio.Event()
    renews_during_agent = {"n": 0}

    async def _renew(key, owner, *, ttl_seconds):
        if agent_entered.is_set():
            renews_during_agent["n"] += 1
            return False
        return True

    async def _agent(*_args, **_kwargs):
        agent_entered.set()
        await asyncio.sleep(2)
        agent_finished.set()

    orig_wait_for = fifo_mod.asyncio.wait_for

    async def _fast_heartbeat_wait(awaitable, timeout=None):
        if timeout == fifo_mod.LEASE_HEARTBEAT_INTERVAL_SECONDS:
            timeout = 0.05
        return await orig_wait_for(awaitable, timeout)

    maker = async_sessionmaker(
        async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    with patch(
        "src.routers.whatsapp_webhook.get_session_maker",
        return_value=maker,
    ), patch(
        "src.services.whatsapp_conversation_fifo.renew_lease",
        side_effect=_renew,
    ), patch(
        "src.services.whatsapp_conversation_fifo.asyncio.wait_for",
        side_effect=_fast_heartbeat_wait,
    ), patch.object(
        WhatsAppWorkflowTrigger,
        "has_active_conversational_agent",
        new=AsyncMock(return_value=True),
    ), patch.object(
        WhatsAppWorkflowTrigger,
        "on_message_received",
        side_effect=_agent,
    ), patch(
        "src.services.whatsapp_service.WhatsAppService.mark_message_read",
        new=AsyncMock(return_value=None),
    ):
        await background_process_message(
            test_user.id,
            contact.id,
            msg.id,
            lease_owner="owner-a",
        )

    assert renews_during_agent["n"] >= 1
    assert not agent_finished.is_set()
    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one()
    await db_session.refresh(row)
    assert row.processing_status == "failed"
    assert (
        await idempotency_service.claim_message(db_session, test_user.id, wamid)
        == ClaimResult.STALE_RETRY
    )