"""
Distributed per-conversation FIFO for WhatsApp inbound processing (Track A2).

Hybrid design: Redis holds short-lived conversation leases; PostgreSQL stores
monotonic ``conversation_sequence`` on ``ProcessedWebhookMessage`` for ordering.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
import zlib
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional, Tuple
from uuid import UUID

from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Redis lease TTL and idempotency stale reclaim for FIFO turns share FIFO_STALE_CLAIM_ALIGN_SECONDS.
# Heartbeat renews every LEASE_HEARTBEAT_INTERVAL_SECONDS for the whole turn.
# The first renew failure signals lease loss so the turn stops instead of continuing.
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

_process_fifo_locks: dict[str, asyncio.Lock] = {}
_process_fifo_locks_guard = asyncio.Lock()


def _db_uses_pg_advisory_lock(db: AsyncSession) -> bool:
    bind = db.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


async def _get_process_fifo_lock(conversation_key_str: str) -> asyncio.Lock:
    async with _process_fifo_locks_guard:
        lock = _process_fifo_locks.get(conversation_key_str)
        if lock is None:
            lock = asyncio.Lock()
            _process_fifo_locks[conversation_key_str] = lock
        return lock


async def _pg_conversation_xact_lock(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
) -> None:
    from sqlalchemy import text

    lock_key = zlib.crc32(
        conversation_key(user_id, phone_number_id, sender_wa_id).encode()
    ) & 0x7FFFFFFF
    await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": lock_key})


@asynccontextmanager
async def conversation_ordering_lock(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
):
    """Serialize FIFO sequence/head checks (PG advisory lock; in-process lock on SQLite)."""
    phone = (phone_number_id or "").strip()
    sender = (sender_wa_id or "").strip()
    ck = conversation_key(user_id, phone, sender)
    if _db_uses_pg_advisory_lock(db):
        await _pg_conversation_xact_lock(db, user_id, phone, sender)
        yield
    else:
        lock = await _get_process_fifo_lock(ck)
        async with lock:
            yield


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


async def probe_fifo_lease(key: str) -> tuple[str, Optional[str]]:
    """Return lease probe state: ``none``, ``held``, or ``unknown`` (+ owner if held)."""
    redis_client = _lease_redis_client()
    if redis_client is None:
        return "unknown", None
    lease_key = _lease_redis_key(key)

    def _get():
        value = redis_client.get(lease_key)
        if value is None:
            return None
        if isinstance(value, bytes):
            return value.decode()
        return str(value)

    try:
        owner = await asyncio.to_thread(_get)
    except Exception:
        logger.warning("[FIFO] lease owner read failed for %s", key, exc_info=True)
        return "unknown", None
    if not owner:
        return "none", None
    return "held", owner


async def get_lease_owner(key: str) -> Optional[str]:
    """Return the owner token if a live FIFO lease exists, else None."""
    state, owner = await probe_fifo_lease(key)
    if state == "held":
        return owner
    return None


class FifoLeaseLost(Exception):
    """Raised when this turn no longer holds the conversation lease."""


async def run_until_lease_lost(awaitable, lease_lost: Optional[asyncio.Event]):
    """Await ``awaitable`` until it finishes or ``lease_lost`` is set.

    On lease loss the in-flight task is cancelled and ``FifoLeaseLost`` is raised
    so the caller can stop without completing the turn.
    """
    if lease_lost is None:
        return await awaitable
    if lease_lost.is_set():
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        raise FifoLeaseLost()

    work = asyncio.ensure_future(awaitable)
    watcher = asyncio.create_task(lease_lost.wait())
    try:
        done, _pending = await asyncio.wait(
            {work, watcher},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if work in done:
            if not watcher.done():
                watcher.cancel()
            return work.result()
        work.cancel()
        try:
            await work
        except asyncio.CancelledError:
            pass
        raise FifoLeaseLost()
    finally:
        if not watcher.done():
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass


async def lease_heartbeat_loop(
    conv_key: str,
    owner: str,
    stop: asyncio.Event,
    lease_lost: Optional[asyncio.Event] = None,
    *,
    ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
    interval_seconds: int = LEASE_HEARTBEAT_INTERVAL_SECONDS,
) -> None:
    """Renew the Redis lease until ``stop`` or the first renew failure.

    A failed or errored renew sets ``lease_lost`` immediately so the turn can
    stop while it still owns the in-flight work, including during the agent call.
    """
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
            return
        except asyncio.TimeoutError:
            pass
        try:
            renewed = await renew_lease(conv_key, owner, ttl_seconds=ttl_seconds)
        except Exception:
            logger.exception("[FIFO] heartbeat renew error for %s", conv_key)
            renewed = False
        if stop.is_set():
            return
        if renewed:
            continue
        if lease_lost is not None:
            lease_lost.set()
        logger.error(
            "[FIFO] heartbeat stopping turn — lease renew failed for %s",
            conv_key,
        )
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

    async with conversation_ordering_lock(db, user_id, phone_number_id, sender_wa_id):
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
        ProcessedWebhookMessage.id.asc(),
    )


def _active_rows_need_sequence_reassignment(rows) -> bool:
    if not rows:
        return False
    if any(r.conversation_sequence is None for r in rows):
        return True
    seqs = sorted(int(r.conversation_sequence) for r in rows)
    if len(seqs) != len(set(seqs)):
        return True
    # Remaining active tail keeps global numbers (e.g. 2,3 after 1 completed).
    for i in range(1, len(seqs)):
        if seqs[i] != seqs[i - 1] + 1:
            return True
    return False


async def _load_active_conversation_rows(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
):
    from ..models import ProcessedWebhookMessage

    conv = _conversation_filter(user_id, phone_number_id, sender_wa_id)
    return (
        await db.execute(
            select(ProcessedWebhookMessage).where(conv).order_by(*_chronological_order())
        )
    ).scalars().all()


async def reconcile_active_conversation_sequences(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
    wa_message_id: str,
) -> Optional[int]:
    """Reassign 1..N in chronological order when nulls, gaps, duplicates, or timeline mismatch."""
    from ..models import ProcessedWebhookMessage

    active_rows = await _load_active_conversation_rows(
        db, user_id, phone_number_id, sender_wa_id
    )
    if not active_rows:
        return None

    current_in_active = any(r.whatsapp_message_id == wa_message_id for r in active_rows)
    if not current_in_active:
        return None

    if _active_rows_need_sequence_reassignment(active_rows):
        active_rows = await _load_active_conversation_rows(
            db, user_id, phone_number_id, sender_wa_id
        )
        target_seq: Optional[int] = None
        base_seq = 1
        present = [
            int(r.conversation_sequence)
            for r in active_rows
            if r.conversation_sequence is not None
        ]
        if present:
            base_seq = min(present)
        for index, row in enumerate(active_rows):
            new_seq = base_seq + index
            if row.conversation_sequence != new_seq:
                await db.execute(
                    update(ProcessedWebhookMessage)
                    .where(ProcessedWebhookMessage.id == row.id)
                    .values(
                        conversation_sequence=new_seq,
                        phone_number_id=row.phone_number_id or phone_number_id,
                        sender_wa_id=row.sender_wa_id or sender_wa_id,
                    )
                )
            if row.whatsapp_message_id == wa_message_id:
                target_seq = new_seq
        await db.commit()
        return target_seq

    for row in active_rows:
        if row.whatsapp_message_id == wa_message_id:
            return int(row.conversation_sequence)
    return None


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


async def conversation_head_sequence(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
) -> Optional[int]:
    from ..models import ProcessedWebhookMessage

    conv = _conversation_filter(user_id, phone_number_id, sender_wa_id)
    head = (
        await db.execute(
            select(func.min(ProcessedWebhookMessage.conversation_sequence)).where(
                conv,
                ProcessedWebhookMessage.conversation_sequence.isnot(None),
            )
        )
    ).scalar_one_or_none()
    if head is None:
        return None
    return int(head)


async def is_lowest_unprocessed_sequence(
    db: AsyncSession,
    user_id,
    phone_number_id: str,
    sender_wa_id: str,
    *,
    sequence: int,
    wa_message_id: str,
) -> bool:
    """True when ``sequence`` equals head after reconciliation."""
    _ = wa_message_id
    head = await conversation_head_sequence(db, user_id, phone_number_id, sender_wa_id)
    if head is None:
        return False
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

    async with conversation_ordering_lock(
        db, user_id, auth_phone, auth_sender
    ):
        seq = await reconcile_active_conversation_sequences(
            db,
            user_id,
            auth_phone,
            auth_sender,
            wa_message_id,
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