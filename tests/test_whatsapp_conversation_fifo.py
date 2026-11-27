"""Distributed per-conversation FIFO lease (Track A2)."""

import asyncio
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select

from src.models import ProcessedWebhookMessage
from src.services.idempotency_service import AcceptResult, idempotency_service
from src.services.whatsapp_conversation_fifo import (
    acquire_lease,
    conversation_key,
    is_lowest_unprocessed_sequence,
    reclaim_expired_leases,
    release_lease,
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

    for idx, wamid in enumerate(["wamid.SEQ1", "wamid.SEQ2", "wamid.SEQ3"]):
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

    ck = conversation_key(test_user.id, phone_number_id, sender)
    assert await is_lowest_unprocessed_sequence(
        db_session, test_user.id, phone_number_id, sender, sequence=1
    )
    assert not await is_lowest_unprocessed_sequence(
        db_session, test_user.id, phone_number_id, sender, sequence=2
    )
    assert await acquire_lease(ck, "worker-1", ttl_seconds=60)