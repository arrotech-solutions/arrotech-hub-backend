"""
Periodic recovery for durable WhatsApp inbound accepts (Track A3).

Redispatches stale pending/started/failed events after lease TTL, dead-letters
after bounded recovery attempts, and never steals while another FIFO lease holder
is active (A2).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .idempotency_service import STALE_THRESHOLD_SECONDS, idempotency_service
from .whatsapp_conversation_fifo import conversation_key, probe_fifo_lease

logger = logging.getLogger(__name__)

MAX_INBOUND_RECOVERY_ATTEMPTS = 5
_DEAD_LETTER_REASON = "inbound_recovery_max_attempts"
_MISSING_SNAPSHOT_REASON = "inbound_recovery_missing_snapshot"


def _naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _row_stale_at(row, *, now: datetime) -> Optional[datetime]:
    status = row.processing_status or "started"
    if status == "pending":
        return _naive_utc(row.received_at) or _naive_utc(row.created_at)
    return _naive_utc(row.received_at) or _naive_utc(row.created_at)


def _is_stale(row, *, now: datetime) -> bool:
    stale_at = _row_stale_at(row, now=now)
    if stale_at is None:
        return False
    age = now - stale_at
    return age > timedelta(seconds=STALE_THRESHOLD_SECONDS)


def _snapshot_is_replayable(snapshot: Any) -> bool:
    if not isinstance(snapshot, dict):
        return False
    messages = snapshot.get("messages") or []
    if not messages:
        return False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        msg_type = (msg.get("type") or "text").lower()
        if msg_type != "text":
            return True
        body = (msg.get("text") or {}).get("body")
        if body is not None and str(body).strip() != "":
            return True
    return False


def build_recovery_webhook_value(row) -> Optional[Dict[str, Any]]:
    """Return a replayable webhook payload, or None when redispatch is unsafe."""
    snapshot = getattr(row, "inbound_snapshot", None)
    if _snapshot_is_replayable(snapshot):
        return snapshot
    return None


def _default_dispatch(value: Dict[str, Any], user_id) -> None:
    from ..tasks.webhook_tasks import process_whatsapp_message_task

    process_whatsapp_message_task.delay(value, user_id=str(user_id))


async def _lease_blocks_recovery(row) -> bool:
    phone = (row.phone_number_id or "").strip()
    sender = (row.sender_wa_id or "").strip()
    if not phone or not sender or row.user_id is None:
        return False
    state, _holder = await probe_fifo_lease(
        conversation_key(row.user_id, phone, sender)
    )
    # unknown or held → do not redispatch (fail closed)
    return state in ("held", "unknown")


async def _reserve_recovery_attempt(db: AsyncSession, row_id) -> bool:
    from ..models import ProcessedWebhookMessage

    result = await db.execute(
        update(ProcessedWebhookMessage)
        .where(
            and_(
                ProcessedWebhookMessage.id == row_id,
                ProcessedWebhookMessage.processing_status.in_(
                    ("pending", "started", "failed")
                ),
                ProcessedWebhookMessage.recovery_attempts < MAX_INBOUND_RECOVERY_ATTEMPTS,
            )
        )
        .values(
            recovery_attempts=ProcessedWebhookMessage.recovery_attempts + 1,
        )
    )
    await db.commit()
    return result.rowcount == 1


async def requeue_stale_inbound_events(
    db: AsyncSession,
    *,
    now: Optional[datetime] = None,
    dispatch: Optional[Callable[..., None]] = None,
) -> Dict[str, int]:
    """Sweep stale inbox rows and redispatch or dead-letter."""
    from ..models import ProcessedWebhookMessage

    now = _naive_utc(now) or datetime.utcnow()
    send = dispatch or _default_dispatch
    stats = {
        "examined": 0,
        "redispatched": 0,
        "dead_lettered": 0,
        "skipped_lease_held": 0,
        "skipped_fresh": 0,
        "skipped_no_snapshot": 0,
    }

    result = await db.execute(
        select(ProcessedWebhookMessage).where(
            ProcessedWebhookMessage.processing_status.in_(
                ("pending", "started", "failed")
            )
        )
    )
    rows = result.scalars().all()

    for row in rows:
        stats["examined"] += 1
        if not _is_stale(row, now=now):
            stats["skipped_fresh"] += 1
            continue

        if await _lease_blocks_recovery(row):
            stats["skipped_lease_held"] += 1
            continue

        attempts = int(getattr(row, "recovery_attempts", 0) or 0)
        payload = build_recovery_webhook_value(row)
        if payload is None:
            stats["skipped_no_snapshot"] += 1
            if attempts >= MAX_INBOUND_RECOVERY_ATTEMPTS - 1:
                if await idempotency_service.mark_dead(
                    db,
                    row.user_id,
                    row.whatsapp_message_id,
                    _MISSING_SNAPSHOT_REASON,
                ):
                    stats["dead_lettered"] += 1
            continue

        if attempts >= MAX_INBOUND_RECOVERY_ATTEMPTS:
            if await idempotency_service.mark_dead(
                db,
                row.user_id,
                row.whatsapp_message_id,
                _DEAD_LETTER_REASON,
            ):
                stats["dead_lettered"] += 1
            continue

        if not await _reserve_recovery_attempt(db, row.id):
            continue

        try:
            send(payload, row.user_id)
            stats["redispatched"] += 1
        except Exception as exc:
            logger.warning(
                "[INBOUND_RECOVERY] dispatch failed for %s: %s",
                row.whatsapp_message_id,
                exc,
            )

    return stats