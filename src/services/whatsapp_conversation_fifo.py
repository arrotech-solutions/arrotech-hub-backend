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

# Lease TTL must exceed idempotency STALE_THRESHOLD_SECONDS (300) and typical agent turns.
# Heartbeat renews at LEASE_HEARTBEAT_INTERVAL_SECONDS so live owners keep TTL fresh.
DEFAULT_LEASE_TTL_SECONDS = 900
LEASE_HEARTBEAT_INTERVAL_SECONDS = 180
FIFO_STALE_CLAIM_ALIGN_SECONDS = DEFAULT_LEASE_TTL_SECONDS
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


async def lease_heartbeat_loop(
    conv_key: str,
    owner: str,
    stop: asyncio.Event,
    *,
    ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
    interval_seconds: int = LEASE_HEARTBEAT_INTERVAL_SECONDS,
) -> None:
    """Renew Redis lease periodically until ``stop`` is set (long-turn safety)."""
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
            return
        except asyncio.TimeoutError:
            renewed = await renew_lease(conv_key, owner, ttl_seconds=ttl_seconds)
            if not renewed:
                logger.warning("[FIFO] heartbeat lost lease for %s", conv_key)
                return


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


def _chronological_order():
    from ..models import ProcessedWebhookMessage

    return (
        func.coalesce(
            ProcessedWebhookMessage.received_at,
            ProcessedWebhookMessage.created_at,
        ).asc(),
        ProcessedWebhookMessage.created_at.asc(),
    )


async def _conversation_advisory_lock(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
) -> None:
    import zlib
    from sqlalchemy import text

    lock_key = zlib.crc32(
        conversation_key(user_id, phone_number_id, sender_wa_id).encode()
    ) & 0x7FFFFFFF
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": lock_key})


async def backfill_null_sequences_chronological(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
    wa_message_id: str,
) -> Optional[int]:
    """Assign sequences to ALL null active rows in time order (only when ``wa_message_id`` is oldest null)."""
    from ..models import ProcessedWebhookMessage

    conv = _conversation_filter(user_id, phone_number_id, sender_wa_id)
    null_rows = (
        await db.execute(
            select(ProcessedWebhookMessage)
            .where(conv, ProcessedWebhookMessage.conversation_sequence.is_(None))
            .order_by(*_chronological_order())
        )
    ).scalars().all()

    if not null_rows:
        row = (
            await db.execute(
                select(ProcessedWebhookMessage).where(
                    ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                )
            )
        ).scalar_one_or_none()
        if row and row.conversation_sequence is not None:
            return int(row.conversation_sequence)
        return None

    if null_rows[0].whatsapp_message_id != wa_message_id:
        return None

    await _conversation_advisory_lock(db, user_id, phone_number_id, sender_wa_id)

    active_rows = (
        await db.execute(
            select(ProcessedWebhookMessage).where(conv).order_by(*_chronological_order())
        )
    ).scalars().all()

    next_seq = 1
    target_seq: Optional[int] = None
    for row in active_rows:
        if row.conversation_sequence is not None:
            existing = int(row.conversation_sequence)
            if existing < next_seq:
                existing = next_seq
            next_seq = max(next_seq, existing + 1)
            if row.whatsapp_message_id == wa_message_id:
                target_seq = existing
        else:
            await db.execute(
                update(ProcessedWebhookMessage)
                .where(ProcessedWebhookMessage.id == row.id)
                .values(
                    conversation_sequence=next_seq,
                    phone_number_id=row.phone_number_id or phone_number_id,
                    sender_wa_id=row.sender_wa_id or sender_wa_id,
                )
            )
            if row.whatsapp_message_id == wa_message_id:
                target_seq = next_seq
            next_seq += 1

    await db.commit()
    return target_seq


async def ensure_conversation_sequence(
    db: AsyncSession,
    user_id,
    wa_message_id: str,
    *,
    phone_number_id: str,
    sender_wa_id: str,
) -> Optional[int]:
    """Resolve sequence; backfill null backlog in chronological order when eligible."""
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

    return await backfill_null_sequences_chronological(
        db, user_id, phone_number_id, sender_wa_id, wa_message_id
    )


async def has_null_sequence_backlog(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
) -> bool:
    from ..models import ProcessedWebhookMessage

    conv = _conversation_filter(user_id, phone_number_id, sender_wa_id)
    count = (
        await db.execute(
            select(func.count())
            .select_from(ProcessedWebhookMessage)
            .where(conv, ProcessedWebhookMessage.conversation_sequence.is_(None))
        )
    ).scalar_one()
    return bool(count and int(count) > 0)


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
    """True when this event is head: no null backlog ahead and lowest sequence."""
    from ..models import ProcessedWebhookMessage

    conv = _conversation_filter(user_id, phone_number_id, sender_wa_id)

    if await has_null_sequence_backlog(db, user_id, phone_number_id, sender_wa_id):
        return False

    min_seq = (
        await db.execute(
            select(func.min(ProcessedWebhookMessage.conversation_sequence)).where(conv)
        )
    ).scalar_one_or_none()
    if min_seq is None:
        return False
    return int(sequence) == int(min_seq)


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

    from ..models import ProcessedWebhookMessage

    current = (
        await db.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
            )
        )
    ).scalar_one_or_none()
    if current and current.conversation_sequence is not None:
        if await has_null_sequence_backlog(db, user_id, auth_phone, auth_sender):
            return FifoGateResult(proceed=False, reason="null_sequence_backlog")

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