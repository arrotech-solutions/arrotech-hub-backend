"""
Distributed per-conversation FIFO for WhatsApp inbound processing (Track A2).

Hybrid design: Redis holds short-lived conversation leases; PostgreSQL stores
monotonic ``conversation_sequence`` on ``ProcessedWebhookMessage`` for ordering.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime
from typing import Optional, Tuple
from uuid import UUID

from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Longer than idempotency STALE_THRESHOLD (300s) so live turns are not stolen mid-flight.
DEFAULT_LEASE_TTL_SECONDS = 900
_LEASE_PREFIX = "wa:fifo:lease:"

_RELEASE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

_ACTIVE_STATUSES = ("pending", "started", "failed")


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


async def renew_lease(key: str, owner: str, *, ttl_seconds: int) -> bool:
    """Extend TTL when owner still holds the lease (heartbeat during long turns)."""
    redis_client = _lease_redis_client()
    if redis_client is None:
        return False
    lease_key = _lease_redis_key(key)

    def _renew() -> bool:
        if redis_client.get(lease_key) != owner:
            return False
        return bool(redis_client.expire(lease_key, ttl_seconds))

    return await asyncio.to_thread(_renew)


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
    """Remove lease keys with no TTL; count keys already expired at ``now``."""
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
            elif ttl == 0:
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


def _conversation_filter(user_id, phone_number_id: str, sender_wa_id: str):
    from ..models import ProcessedWebhookMessage

    return and_(
        ProcessedWebhookMessage.user_id == user_id,
        ProcessedWebhookMessage.phone_number_id == phone_number_id,
        ProcessedWebhookMessage.sender_wa_id == sender_wa_id,
        ProcessedWebhookMessage.processing_status.in_(_ACTIVE_STATUSES),
    )


async def ensure_conversation_sequence(
    db: AsyncSession,
    user_id,
    wa_message_id: str,
    *,
    phone_number_id: str,
    sender_wa_id: str,
) -> Optional[int]:
    """Backfill sequence on legacy/null rows before FIFO evaluation."""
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
    if not row:
        return None
    if row.conversation_sequence is not None:
        return int(row.conversation_sequence)

    seq = await next_conversation_sequence(db, user_id, phone_number_id, sender_wa_id)
    await db.execute(
        update(ProcessedWebhookMessage)
        .where(ProcessedWebhookMessage.id == row.id)
        .values(
            conversation_sequence=seq,
            phone_number_id=row.phone_number_id or phone_number_id,
            sender_wa_id=row.sender_wa_id or sender_wa_id,
        )
    )
    await db.commit()
    return seq


async def resolve_inbound_event_identity(
    db: AsyncSession,
    user_id,
    wa_message_id: str,
    *,
    fallback_phone_number_id: str = "",
    fallback_sender_wa_id: str = "",
) -> Tuple[Optional[str], Optional[str]]:
    """Identity from durable accept row (authoritative), not contact phone mismatch."""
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
    if not row:
        return None, None

    phone = (row.phone_number_id or fallback_phone_number_id or "").strip()
    sender = (row.sender_wa_id or "").strip()
    if not sender:
        return None, None
    if not phone:
        return None, None
    return phone, sender


async def is_lowest_unprocessed_sequence(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
    *,
    sequence: int,
    wa_message_id: str,
) -> bool:
    """True when this event is head of queue (null-sequence legacy rows block younger events)."""
    from ..models import ProcessedWebhookMessage

    conv = _conversation_filter(user_id, phone_number_id, sender_wa_id)

    min_seq = (
        await db.execute(
            select(func.min(ProcessedWebhookMessage.conversation_sequence)).where(conv)
        )
    ).scalar_one_or_none()
    if min_seq is not None and int(sequence) > int(min_seq):
        return False
    if min_seq is not None and int(sequence) != int(min_seq):
        return False

    my_row = (
        await db.execute(
            select(ProcessedWebhookMessage).where(
                and_(
                    ProcessedWebhookMessage.user_id == user_id,
                    ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                )
            )
        )
    ).scalar_one_or_none()
    if not my_row:
        return False

    null_older = (
        await db.execute(
            select(func.count())
            .select_from(ProcessedWebhookMessage)
            .where(
                conv,
                ProcessedWebhookMessage.conversation_sequence.is_(None),
                ProcessedWebhookMessage.id != my_row.id,
                ProcessedWebhookMessage.created_at < my_row.created_at,
            )
        )
    ).scalar_one()
    if null_older and null_older > 0:
        return False

    if min_seq is None:
        null_rows = (
            await db.execute(
                select(ProcessedWebhookMessage)
                .where(conv, ProcessedWebhookMessage.conversation_sequence.is_(None))
                .order_by(ProcessedWebhookMessage.created_at.asc())
            )
        ).scalars().all()
        if null_rows and null_rows[0].whatsapp_message_id != wa_message_id:
            return False

    return True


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
    """Fail-closed: defer unless identity is complete, head of queue, and lease acquired."""
    phone = (phone_number_id or "").strip()
    sender = (sender_wa_id or "").strip()
    if not phone or not sender:
        return FifoGateResult(proceed=False, reason="incomplete_conversation_identity")

    auth_phone, auth_sender = await resolve_inbound_event_identity(
        db,
        user_id,
        wa_message_id,
        fallback_phone_number_id=phone,
        fallback_sender_wa_id=sender,
    )
    if not auth_phone or not auth_sender:
        return FifoGateResult(proceed=False, reason="missing_inbound_event")

    seq = await ensure_conversation_sequence(
        db,
        user_id,
        wa_message_id,
        phone_number_id=auth_phone,
        sender_wa_id=auth_sender,
    )
    if seq is None:
        return FifoGateResult(proceed=False, reason="sequence_unavailable")

    if not await is_lowest_unprocessed_sequence(
        db,
        user_id,
        auth_phone,
        auth_sender,
        sequence=seq,
        wa_message_id=wa_message_id,
    ):
        return FifoGateResult(proceed=False, reason="not_head_of_queue")

    ck = conversation_key(user_id, auth_phone, auth_sender)
    if not await acquire_lease(ck, owner, ttl_seconds=ttl_seconds):
        return FifoGateResult(proceed=False, reason="lease_unavailable")

    return FifoGateResult(proceed=True, reason="ok")


def make_worker_owner(prefix: str = "worker") -> str:
    return f"{prefix}:{uuid.uuid4()}"