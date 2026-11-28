"""
Periodic recovery for durable WhatsApp inbound accepts (Track A3).

DLQ / recovery_attempts policy (round 3)
----------------------------------------
- Webhook accept never touches ``recovery_attempts``.
- First stale ``pending`` redispatch (no ``last_redispatched_at``): Celery wake-up
  only — set ``last_redispatched_at``, do **not** increment attempts.
- Further progress counting: increment ``recovery_attempts`` only when
  (a) status is already ``failed``, or
  (b) status is still ``pending`` and ``last_redispatched_at`` is older than the
  stale TTL (prior redispatch did not claim/complete).
- ``started`` + stale + no lease: reclassify to ``failed`` (retryable), never DLQ.
- ``mark_dead``: only ``pending``/``failed``, attempts >= MAX, lease probe ``none``,
  stale — never ``completed``, never ``started`` with live lease.
- Missing snapshots: never replay empty body; DLQ when attempts exhausted.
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

_SWEEP_STATUSES = ("pending", "failed", "started")
_DLQ_STATUSES = ("pending", "failed")


def _naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _row_stale_at(row, *, now: datetime) -> Optional[datetime]:
    return _naive_utc(row.received_at) or _naive_utc(row.created_at)


def _is_stale_at(ref: Optional[datetime], *, now: datetime) -> bool:
    ref_naive = _naive_utc(ref)
    if ref_naive is None:
        return False
    return (now - ref_naive) > timedelta(seconds=STALE_THRESHOLD_SECONDS)


def _is_stale(row, *, now: datetime) -> bool:
    return _is_stale_at(_row_stale_at(row, now=now), now=now)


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


async def _lease_probe(row) -> tuple[str, Optional[str]]:
    phone = (row.phone_number_id or "").strip()
    sender = (row.sender_wa_id or "").strip()
    if not phone or not sender or row.user_id is None:
        return "unknown", None
    return await probe_fifo_lease(conversation_key(row.user_id, phone, sender))


def _can_mark_dead(
    row, *, now: datetime, lease_state: str, attempts: int
) -> bool:
    if row.processing_status not in _DLQ_STATUSES:
        return False
    if lease_state in ("held", "unknown"):
        return False
    if not _is_stale(row, now=now):
        return False
    return attempts >= MAX_INBOUND_RECOVERY_ATTEMPTS


async def _record_last_redispatch(db: AsyncSession, row_id, *, when: datetime) -> bool:
    from ..models import ProcessedWebhookMessage

    result = await db.execute(
        update(ProcessedWebhookMessage)
        .where(ProcessedWebhookMessage.id == row_id)
        .values(last_redispatched_at=when)
    )
    await db.commit()
    return result.rowcount == 1


async def _increment_recovery_attempt(db: AsyncSession, row_id) -> bool:
    from ..models import ProcessedWebhookMessage

    result = await db.execute(
        update(ProcessedWebhookMessage)
        .where(
            and_(
                ProcessedWebhookMessage.id == row_id,
                ProcessedWebhookMessage.recovery_attempts < MAX_INBOUND_RECOVERY_ATTEMPTS,
            )
        )
        .values(
            recovery_attempts=ProcessedWebhookMessage.recovery_attempts + 1,
        )
    )
    await db.commit()
    return result.rowcount == 1


async def _reclassify_started_as_failed(db: AsyncSession, row) -> bool:
    from ..models import ProcessedWebhookMessage

    result = await db.execute(
        update(ProcessedWebhookMessage)
        .where(
            and_(
                ProcessedWebhookMessage.id == row.id,
                ProcessedWebhookMessage.processing_status == "started",
            )
        )
        .values(processing_status="failed")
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
        "started_to_failed": 0,
    }

    result = await db.execute(
        select(ProcessedWebhookMessage).where(
            ProcessedWebhookMessage.processing_status.in_(_SWEEP_STATUSES)
        )
    )
    rows = result.scalars().all()

    for row in rows:
        stats["examined"] += 1
        lease_state, _holder = await _lease_probe(row)
        if lease_state in ("held", "unknown"):
            stats["skipped_lease_held"] += 1
            continue

        status = row.processing_status or "pending"
        attempts = int(getattr(row, "recovery_attempts", 0) or 0)

        if status == "started":
            if not _is_stale(row, now=now):
                stats["skipped_fresh"] += 1
                continue
            if await _reclassify_started_as_failed(db, row):
                stats["started_to_failed"] += 1
            continue

        if not _is_stale(row, now=now):
            stats["skipped_fresh"] += 1
            continue

        payload = build_recovery_webhook_value(row)
        if payload is None:
            stats["skipped_no_snapshot"] += 1
            if _can_mark_dead(row, now=now, lease_state=lease_state, attempts=attempts):
                if await idempotency_service.mark_dead(
                    db,
                    row.user_id,
                    row.whatsapp_message_id,
                    _MISSING_SNAPSHOT_REASON,
                ):
                    stats["dead_lettered"] += 1
            continue

        if _can_mark_dead(row, now=now, lease_state=lease_state, attempts=attempts):
            if await idempotency_service.mark_dead(
                db,
                row.user_id,
                row.whatsapp_message_id,
                _DEAD_LETTER_REASON,
            ):
                stats["dead_lettered"] += 1
            continue

        last_redispatched = _naive_utc(getattr(row, "last_redispatched_at", None))
        first_pending_wake = (
            status == "pending" and last_redispatched is None
        )
        repeat_no_progress = (
            status == "pending"
            and last_redispatched is not None
            and _is_stale_at(last_redispatched, now=now)
        )
        failed_redispatch = status == "failed"

        if not (first_pending_wake or repeat_no_progress or failed_redispatch):
            stats["skipped_fresh"] += 1
            continue

        if repeat_no_progress or failed_redispatch:
            if not await _increment_recovery_attempt(db, row.id):
                continue
            await db.refresh(row)
            attempts = int(getattr(row, "recovery_attempts", 0) or 0)
            if _can_mark_dead(row, now=now, lease_state=lease_state, attempts=attempts):
                if await idempotency_service.mark_dead(
                    db,
                    row.user_id,
                    row.whatsapp_message_id,
                    _DEAD_LETTER_REASON,
                ):
                    stats["dead_lettered"] += 1
                continue

        if not await _record_last_redispatch(db, row.id, when=now):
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