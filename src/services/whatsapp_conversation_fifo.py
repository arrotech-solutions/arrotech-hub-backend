"""
Distributed per-conversation FIFO for WhatsApp inbound processing (Track A2).

Hybrid design (documented in commit): Redis holds short-lived conversation
leases (shared by API and Celery workers via the same broker Redis URL);
PostgreSQL stores monotonic ``conversation_sequence`` on ``ProcessedWebhookMessage``
for ordering pending events.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime
from typing import Optional
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

DEFAULT_LEASE_TTL_SECONDS = 300
_LEASE_PREFIX = "wa:fifo:lease:"

_RELEASE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


def conversation_key(
    user_id: UUID,
    phone_number_id: str,
    sender_wa_id: str,
) -> str:
    """Stable conversation identity across tenants and WhatsApp senders."""
    return f"wa:conv:{user_id}:{phone_number_id}:{sender_wa_id}"


def _lease_redis_key(conversation_key_str: str) -> str:
    return f"{_LEASE_PREFIX}{conversation_key_str}"


def _lease_redis_client():
    from .cache_service import cache_service

    if cache_service._ensure_redis():
        return cache_service.redis_client
    return None


async def acquire_lease(key: str, owner: str, *, ttl_seconds: int) -> bool:
    """Try to acquire a distributed lease for a conversation (multi-process safe)."""
    redis_client = _lease_redis_client()
    if redis_client is None:
        logger.warning("[FIFO] Redis unavailable — cannot acquire lease for %s", key)
        return False

    lease_key = _lease_redis_key(key)

    def _acquire() -> bool:
        return bool(redis_client.set(lease_key, owner, nx=True, ex=ttl_seconds))

    return await asyncio.to_thread(_acquire)


async def release_lease(key: str, owner: str) -> None:
    """Release lease only if this owner still holds it."""
    redis_client = _lease_redis_client()
    if redis_client is None:
        return
    lease_key = _lease_redis_key(key)

    def _release() -> None:
        redis_client.eval(_RELEASE_LUA, 1, lease_key, owner)

    await asyncio.to_thread(_release)


async def reclaim_expired_leases(*, now: datetime) -> int:
    """Remove lease keys with no TTL or already expired (Redis TTL handles normal expiry)."""
    _ = now
    redis_client = _lease_redis_client()
    if redis_client is None:
        return 0

    def _reclaim() -> int:
        reclaimed = 0
        pattern = f"{_LEASE_PREFIX}*"
        for key in redis_client.scan_iter(match=pattern):
            ttl = redis_client.ttl(key)
            if ttl == -2:
                reclaimed += 1
            elif ttl == -1:
                redis_client.delete(key)
                reclaimed += 1
        return reclaimed

    return await asyncio.to_thread(_reclaim)


async def next_conversation_sequence(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
) -> int:
    """Allocate the next monotonic sequence for a conversation (DB authority)."""
    from ..models import ProcessedWebhookMessage
    import zlib

    lock_key = zlib.crc32(
        conversation_key(user_id, phone_number_id, sender_wa_id).encode()
    ) & 0x7FFFFFFF
    from sqlalchemy import text

    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": lock_key})

    result = await db.execute(
        select(func.coalesce(func.max(ProcessedWebhookMessage.conversation_sequence), 0)).where(
            and_(
                ProcessedWebhookMessage.user_id == user_id,
                ProcessedWebhookMessage.phone_number_id == phone_number_id,
                ProcessedWebhookMessage.sender_wa_id == sender_wa_id,
            )
        )
    )
    current = result.scalar_one() or 0
    return int(current) + 1


async def is_lowest_unprocessed_sequence(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
    *,
    sequence: int,
) -> bool:
    """True when no older pending/failed/in-flight message blocks this sequence."""
    from ..models import ProcessedWebhookMessage

    result = await db.execute(
        select(func.min(ProcessedWebhookMessage.conversation_sequence)).where(
            and_(
                ProcessedWebhookMessage.user_id == user_id,
                ProcessedWebhookMessage.phone_number_id == phone_number_id,
                ProcessedWebhookMessage.sender_wa_id == sender_wa_id,
                ProcessedWebhookMessage.conversation_sequence.isnot(None),
                ProcessedWebhookMessage.processing_status.in_(("pending", "started", "failed")),
            )
        )
    )
    head = result.scalar_one_or_none()
    if head is None:
        return True
    return int(sequence) == int(head)


async def get_event_sequence(
    db: AsyncSession,
    user_id,
    wa_message_id: str,
) -> Optional[int]:
    from ..models import ProcessedWebhookMessage

    row = (
        await db.execute(
            select(ProcessedWebhookMessage).where(
                and_(
                    ProcessedWebhookMessage.user_id == user_id,
                    ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                )
            )
        )
    ).scalar_one_or_none()
    if not row or row.conversation_sequence is None:
        return None
    return int(row.conversation_sequence)


class FifoGateResult:
    def __init__(self, *, proceed: bool, reason: str = ""):
        self.proceed = proceed
        self.reason = reason


async def evaluate_fifo_gate(
    db: AsyncSession,
    *,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
    wa_message_id: str,
    owner: str,
    ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
) -> FifoGateResult:
    """Acquire lease and verify this event is the head of the pending queue."""
    ck = conversation_key(user_id, phone_number_id, sender_wa_id)
    seq = await get_event_sequence(db, user_id, wa_message_id)
    if seq is None:
        return FifoGateResult(proceed=True, reason="no_sequence_legacy")

    if not await is_lowest_unprocessed_sequence(
        db, user_id, phone_number_id, sender_wa_id, sequence=seq
    ):
        return FifoGateResult(proceed=False, reason="not_head_of_queue")

    if not await acquire_lease(ck, owner, ttl_seconds=ttl_seconds):
        return FifoGateResult(proceed=False, reason="lease_held")

    return FifoGateResult(proceed=True, reason="ok")


def make_worker_owner(prefix: str = "worker") -> str:
    return f"{prefix}:{uuid.uuid4()}"