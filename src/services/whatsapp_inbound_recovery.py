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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .idempotency_service import STALE_THRESHOLD_SECONDS, idempotency_service
from .whatsapp_conversation_fifo import conversation_key, get_lease_owner

logger = logging.getLogger(__name__)

MAX_INBOUND_RECOVERY_ATTEMPTS = 5
_DEAD_LETTER_REASON = "inbound_recovery_max_attempts"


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
    return _naive_utc(row.created_at)


def _is_stale(row, *, now: datetime) -> bool:
    stale_at = _row_stale_at(row, now=now)
    if stale_at is None:
        return False
    age = now - stale_at
    return age > timedelta(seconds=STALE_THRESHOLD_SECONDS)


def build_recovery_webhook_value(row) -> Dict[str, Any]:
    """Reconstruct a minimal webhook ``value`` dict for Celery redispatch."""
    snapshot = getattr(row, "inbound_snapshot", None)
    if isinstance(snapshot, dict) and snapshot.get("messages"):
        return snapshot

    phone = (row.phone_number_id or "").strip()
    sender = (row.sender_wa_id or "").strip()
    wamid = row.whatsapp_message_id
    ts = "1700000000"
    if row.received_at:
        try:
            ts = str(int(row.received_at.timestamp()))
        except (TypeError, ValueError, OSError):
            pass
    return {
        "metadata": {"phone_number_id": phone},
        "messages": [
            {
                "id": wamid,
                "from": sender,
                "timestamp": ts,
                "type": "text",
                "text": {"body": ""},
            }
        ],
        "contacts": [{"wa_id": sender, "profile": {"name": ""}}] if sender else [],
    }


def _default_dispatch(value: Dict[str, Any], user_id) -> None:
    from ..tasks.webhook_tasks import process_whatsapp_message_task

    process_whatsapp_message_task.delay(value, user_id=str(user_id))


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

        phone = (row.phone_number_id or "").strip()
        sender = (row.sender_wa_id or "").strip()
        if phone and sender and row.user_id is not None:
            holder = await get_lease_owner(
                conversation_key(row.user_id, phone, sender)
            )
            if holder and row.processing_status in ("started", "failed"):
                stats["skipped_lease_held"] += 1
                continue

        attempts = int(getattr(row, "recovery_attempts", 0) or 0)
        if attempts >= MAX_INBOUND_RECOVERY_ATTEMPTS:
            await idempotency_service.mark_dead(
                db,
                row.user_id,
                row.whatsapp_message_id,
                _DEAD_LETTER_REASON,
            )
            stats["dead_lettered"] += 1
            continue

        row.recovery_attempts = attempts + 1
        await db.commit()

        try:
            payload = build_recovery_webhook_value(row)
            send(payload, row.user_id)
            stats["redispatched"] += 1
        except Exception as exc:
            logger.warning(
                "[INBOUND_RECOVERY] dispatch failed for %s: %s",
                row.whatsapp_message_id,
                exc,
            )

    return stats