"""
Idempotency Service — atomic check-before-act guards for WhatsApp webhook processing.

Wraps the ProcessedWebhookMessage table with clean methods that each downstream
side-effecting step (order creation, confirmation send, receipt send) can call
to guarantee at-most-once execution even under race conditions.

Every guard uses database-level atomicity (INSERT ON CONFLICT, UPDATE … WHERE)
so that it holds even when two Celery workers or background tasks race on the
same inbound message_id.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Optional

from sqlalchemy import select, update, and_
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# If a 'started' record is older than this, we consider it stale
# (the original processor likely crashed) and allow a retry.
from .whatsapp_conversation_fifo import FIFO_STALE_CLAIM_ALIGN_SECONDS

# Aligned with Redis FIFO lease TTL so active turns are not stolen at 300s while lease is 900s.
STALE_THRESHOLD_SECONDS = FIFO_STALE_CLAIM_ALIGN_SECONDS


class ClaimResult(str, Enum):
    """Outcome of attempting to claim a message for processing."""
    CLAIMED = "claimed"                    # Successfully claimed — caller should process
    ALREADY_COMPLETED = "already_completed"  # Already fully processed — caller should skip
    ALREADY_IN_PROGRESS = "already_in_progress"  # Another worker is actively processing — skip
    STALE_RETRY = "stale_retry"            # Previous attempt is stale — caller should retry


class AcceptResult(str, Enum):
    """Outcome of durable inbound webhook accept (persist-before-ACK)."""
    created = "created"
    duplicate = "duplicate"


class InboundPersistError(Exception):
    """Raised when durable inbound accept cannot be committed."""


class IdempotencyService:
    """Atomic idempotency guards for WhatsApp webhook side effects.

    Usage flow:
        1. claim_message()  → at the top of background_process_message()
        2. get_order_for_message() → before creating an order
        3. record_order_created() → after order creation succeeds
        4. check_and_set_flag("confirmation_sent") → before sending confirmation
        5. check_and_set_flag("receipt_sent") → before sending receipt
        6. mark_completed() → after all processing finishes
        On error: mark_failed() → allows retry on next attempt
    """

    async def accept_inbound_message(
        self,
        db: AsyncSession,
        *,
        user_id,
        phone_number_id: str,
        wa_message_id: str,
        payload_ref: str,
        received_at: datetime,
        sender_wa_id: Optional[str] = None,
        inbound_snapshot: Optional[Dict[str, Any]] = None,
    ) -> AcceptResult:
        """Durably accept an inbound WhatsApp message before webhook HTTP ACK.

        Inserts a row keyed by (user_id, whatsapp_message_id). A duplicate wamid
        returns ``AcceptResult.duplicate`` without mutating the existing row.
        """
        from ..models import ProcessedWebhookMessage
        from .whatsapp_conversation_fifo import next_conversation_sequence

        try:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            sequence = None
            if sender_wa_id:
                sequence = await next_conversation_sequence(
                    db, user_id, phone_number_id, sender_wa_id
                )

            stmt = (
                pg_insert(ProcessedWebhookMessage)
                .values(
                    id=uuid.uuid4(),
                    user_id=user_id,
                    whatsapp_message_id=wa_message_id,
                    processing_status="pending",
                    phone_number_id=phone_number_id,
                    sender_wa_id=sender_wa_id,
                    conversation_sequence=sequence,
                    payload_ref=payload_ref,
                    received_at=received_at,
                    inbound_snapshot=inbound_snapshot,
                )
                .on_conflict_do_nothing(constraint="uq_processed_user_wa_msg")
            )
            result = await db.execute(stmt)
            await db.commit()

            if result.rowcount == 1:
                return AcceptResult.created
            return AcceptResult.duplicate
        except Exception as exc:
            await db.rollback()
            logger.error(
                "[IDEMPOTENCY] accept_inbound_message failed for %s: %s",
                wa_message_id,
                exc,
            )
            raise InboundPersistError(str(exc)) from exc

    async def inbound_needs_processing_wakeup(
        self,
        db: AsyncSession,
        user_id,
        wa_message_id: str,
    ) -> bool:
        """True when durable accept exists but processing has not started yet."""
        from ..models import ProcessedWebhookMessage

        result = await db.execute(
            select(ProcessedWebhookMessage.processing_status).where(
                and_(
                    ProcessedWebhookMessage.user_id == user_id,
                    ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                )
            )
        )
        status = result.scalar_one_or_none()
        return status == "pending"

    async def _try_claim_pending_status(
        self,
        db: AsyncSession,
        user_id,
        wa_message_id: str,
    ) -> bool:
        """Atomically transition pending → started. Returns True if this worker won."""
        from ..models import ProcessedWebhookMessage

        stmt = (
            update(ProcessedWebhookMessage)
            .where(
                and_(
                    ProcessedWebhookMessage.user_id == user_id,
                    ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                    ProcessedWebhookMessage.processing_status == "pending",
                )
            )
            .values(
                processing_status="started",
            )
        )
        result = await db.execute(stmt)
        if result.rowcount == 1:
            await db.commit()
            logger.info(
                "[IDEMPOTENCY] Atomically claimed pending message %s",
                wa_message_id,
            )
            return True
        return False

    async def _other_owner_holds_fifo_lease(self, row, lease_owner: Optional[str]) -> bool:
        """True when a different worker still holds this conversation's FIFO lease."""
        phone = (getattr(row, "phone_number_id", None) or "").strip()
        sender = (getattr(row, "sender_wa_id", None) or "").strip()
        if not phone or not sender or getattr(row, "user_id", None) is None:
            return False
        from .whatsapp_conversation_fifo import conversation_key, probe_fifo_lease

        state, holder = await probe_fifo_lease(
            conversation_key(row.user_id, phone, sender)
        )
        if state == "unknown":
            # Fail closed: do not steal when lease state is ambiguous.
            return True
        if state != "held" or not holder:
            return False
        if lease_owner and holder == lease_owner:
            return False
        return True

    @staticmethod
    def _claim_stale_reference_at(row) -> datetime:
        ref = row.received_at or row.created_at
        if ref is None:
            return datetime.utcnow()
        if ref.tzinfo is not None:
            return ref.astimezone(timezone.utc).replace(tzinfo=None)
        return ref

    async def claim_message(
        self,
        db: AsyncSession,
        user_id,
        wa_message_id: str,
        lease_owner: Optional[str] = None,
        *,
        fifo_gate_passed: bool = False,
    ) -> ClaimResult:
        """Attempt to claim a message for processing.

        ``fifo_gate_passed`` must be True before transitioning pending→started
        (after FIFO gate). Duplicate delivery paths must leave rows pending.

        Uses INSERT … ON CONFLICT DO NOTHING to atomically prevent two
        workers from both claiming the same message.

        Returns:
            ClaimResult.CLAIMED — this worker now owns processing
            ClaimResult.ALREADY_COMPLETED — already fully processed (skip)
            ClaimResult.ALREADY_IN_PROGRESS — another worker is actively on it (skip)
            ClaimResult.STALE_RETRY — previous attempt is stale, reclaimed for retry
        """
        from ..models import ProcessedWebhookMessage

        try:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt = pg_insert(ProcessedWebhookMessage).values(
                id=uuid.uuid4(),
                user_id=user_id,
                whatsapp_message_id=wa_message_id,
                processing_status="started",
            ).on_conflict_do_nothing(
                constraint="uq_processed_user_wa_msg"
            )
            result = await db.execute(stmt)
            await db.commit()

            if result.rowcount == 1:
                # Fresh claim — this worker owns processing
                return ClaimResult.CLAIMED

            # Row already exists — check its status
            existing = await db.execute(
                select(ProcessedWebhookMessage).where(
                    and_(
                        ProcessedWebhookMessage.user_id == user_id,
                        ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                    )
                )
            )
            row = existing.scalar_one_or_none()
            if not row:
                # Shouldn't happen, but treat as claimable
                return ClaimResult.CLAIMED

            status = row.processing_status

            # NULL or 'completed' → already done
            if status is None or status == "completed" or status == "dead":
                return ClaimResult.ALREADY_COMPLETED

            if status == "pending":
                if fifo_gate_passed and await self._try_claim_pending_status(
                    db, user_id, wa_message_id
                ):
                    return ClaimResult.CLAIMED
                return ClaimResult.ALREADY_IN_PROGRESS

            # 'failed' → allow retry by resetting to 'started'
            if status == "failed":
                if await self._other_owner_holds_fifo_lease(row, lease_owner):
                    logger.info(
                        "[IDEMPOTENCY] Not reclaiming failed message %s; "
                        "FIFO lease held by another owner",
                        wa_message_id,
                    )
                    return ClaimResult.ALREADY_IN_PROGRESS
                row.processing_status = "started"
                await db.commit()
                logger.info(
                    "[IDEMPOTENCY] Reclaiming failed message %s for retry",
                    wa_message_id,
                )
                return ClaimResult.STALE_RETRY

            # 'started' → check if stale
            if status == "started":
                ref = self._claim_stale_reference_at(row)
                age = datetime.utcnow() - ref
                if age > timedelta(seconds=STALE_THRESHOLD_SECONDS):
                    if await self._other_owner_holds_fifo_lease(row, lease_owner):
                        logger.info(
                            "[IDEMPOTENCY] Not reclaiming stale message %s; "
                            "FIFO lease held by another owner",
                            wa_message_id,
                        )
                        return ClaimResult.ALREADY_IN_PROGRESS
                    # Stale — previous worker likely crashed; reclaim without resetting clock
                    await db.commit()
                    logger.info(
                        "[IDEMPOTENCY] Reclaiming stale message %s (age=%ss) for retry",
                        wa_message_id,
                        int(age.total_seconds()),
                    )
                    return ClaimResult.STALE_RETRY
                else:
                    # Another worker is actively processing
                    return ClaimResult.ALREADY_IN_PROGRESS

            # Unknown status — treat as completed to be safe
            return ClaimResult.ALREADY_COMPLETED

        except Exception as e:
            logger.warning(
                "[IDEMPOTENCY] claim_message failed for %s (proceeding anyway): %s",
                wa_message_id,
                e,
            )
            # If idempotency infra fails (e.g. table missing during rollout),
            # let processing continue rather than silently dropping the message.
            return ClaimResult.CLAIMED

    async def mark_completed(
        self,
        db: AsyncSession,
        user_id,
        wa_message_id: str,
        *,
        order_id: Optional[str] = None,
        processing_result: Optional[str] = None,
    ) -> None:
        """Mark a message as fully processed."""
        from ..models import ProcessedWebhookMessage

        try:
            values = {
                "processing_status": "completed",
                "completed_at": datetime.utcnow(),
            }
            if order_id:
                values["order_id"] = order_id
            if processing_result:
                values["processing_result"] = processing_result

            await db.execute(
                update(ProcessedWebhookMessage)
                .where(
                    and_(
                        ProcessedWebhookMessage.user_id == user_id,
                        ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                    )
                )
                .values(**values)
            )
            await db.commit()
        except Exception as e:
            logger.warning(
                "[IDEMPOTENCY] mark_completed failed for %s: %s",
                wa_message_id,
                e,
            )

    @staticmethod
    def conversation_confirmation_order_key(
        user_id, phone_number_id: str, sender_wa_id: str
    ) -> str:
        """Tenant + session + confirmation scope for at-most-one place."""
        return f"{user_id}:{phone_number_id}:{sender_wa_id}:confirmation"

    async def claim_conversation_confirmation_order(
        self,
        db: AsyncSession,
        user_id,
        *,
        phone_number_id: str,
        sender_wa_id: str,
    ) -> tuple:
        """Claim order creation on the conversation anchor wamid (lowest sequence)."""
        from ..models import ProcessedWebhookMessage

        anchor = (
            await db.execute(
                select(ProcessedWebhookMessage.whatsapp_message_id)
                .where(
                    and_(
                        ProcessedWebhookMessage.user_id == user_id,
                        ProcessedWebhookMessage.phone_number_id == phone_number_id,
                        ProcessedWebhookMessage.sender_wa_id == sender_wa_id,
                        ProcessedWebhookMessage.conversation_sequence.isnot(None),
                    )
                )
                .order_by(ProcessedWebhookMessage.conversation_sequence.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if not anchor:
            return False, None
        _ = self.conversation_confirmation_order_key(
            user_id, phone_number_id, sender_wa_id
        )
        return await self.claim_order_creation(db, user_id, anchor)

    async def finalize_conversation_confirmation_order(
        self,
        db: AsyncSession,
        user_id,
        *,
        phone_number_id: str,
        sender_wa_id: str,
        order_id: str,
    ) -> None:
        """Finalize order on the same anchor wamid used for confirmation place."""
        from ..models import ProcessedWebhookMessage

        anchor = (
            await db.execute(
                select(ProcessedWebhookMessage.whatsapp_message_id)
                .where(
                    and_(
                        ProcessedWebhookMessage.user_id == user_id,
                        ProcessedWebhookMessage.phone_number_id == phone_number_id,
                        ProcessedWebhookMessage.sender_wa_id == sender_wa_id,
                        ProcessedWebhookMessage.conversation_sequence.isnot(None),
                    )
                )
                .order_by(ProcessedWebhookMessage.conversation_sequence.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if anchor:
            await self.finalize_order_creation(db, user_id, anchor, order_id)

    async def mark_dead(
        self,
        db: AsyncSession,
        user_id,
        wa_message_id: str,
        reason: str,
    ) -> bool:
        """Dead-letter only pending/failed rows; never steal completed/started turns."""
        from ..models import ProcessedWebhookMessage

        safe_reason = (reason or "unknown")[:240]
        try:
            result = await db.execute(
                update(ProcessedWebhookMessage)
                .where(
                    and_(
                        ProcessedWebhookMessage.user_id == user_id,
                        ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                        ProcessedWebhookMessage.processing_status.in_(
                            ("pending", "failed")
                        ),
                    )
                )
                .values(
                    processing_status="dead",
                    dead_letter_reason=safe_reason,
                    processing_result="dead_letter",
                    completed_at=datetime.utcnow(),
                )
            )
            await db.commit()
            return result.rowcount > 0
        except Exception as e:
            logger.warning(
                "[IDEMPOTENCY] mark_dead failed for %s: %s",
                wa_message_id,
                e,
            )
            return False

    async def mark_failed(
        self,
        db: AsyncSession,
        user_id,
        wa_message_id: str,
    ) -> None:
        """Mark a message as failed (allows retry on next attempt)."""
        from ..models import ProcessedWebhookMessage

        try:
            await db.execute(
                update(ProcessedWebhookMessage)
                .where(
                    and_(
                        ProcessedWebhookMessage.user_id == user_id,
                        ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                    )
                )
                .values(processing_status="failed")
            )
            await db.commit()
        except Exception as e:
            logger.warning(
                "[IDEMPOTENCY] mark_failed failed for %s: %s",
                wa_message_id,
                e,
            )

    async def claim_order_creation(
        self,
        db: AsyncSession,
        user_id,
        wa_message_id: str,
    ) -> tuple:
        """Atomically claim the right to create an order for this message.

        Uses UPDATE … WHERE order_id IS NULL — PostgreSQL row-level locking
        guarantees that only ONE worker's UPDATE can succeed:

          Worker A:  UPDATE … SET order_id='__creating__' WHERE order_id IS NULL
                     → acquires row lock, rowcount=1 ✓
          Worker B:  UPDATE … SET order_id='__creating__' WHERE order_id IS NULL
                     → blocks on row lock, then re-evaluates WHERE → order_id
                     is now '__creating__' (not NULL) → rowcount=0 ✗

        This eliminates the check-then-act race condition because the check
        (WHERE order_id IS NULL) and the act (SET order_id='__creating__')
        happen inside a single atomic database operation.

        Returns:
            (True, None)                — this worker won; proceed to create order
            (False, existing_order_id)  — another worker already created it; skip
        """
        from ..models import ProcessedWebhookMessage

        try:
            # Atomic claim: only one worker can flip order_id from NULL
            stmt = (
                update(ProcessedWebhookMessage)
                .where(
                    and_(
                        ProcessedWebhookMessage.user_id == user_id,
                        ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                        ProcessedWebhookMessage.order_id.is_(None),
                    )
                )
                .values(order_id="__creating__")
            )
            result = await db.execute(stmt)
            await db.commit()

            if result.rowcount == 1:
                # We won the race — caller should create the order
                return True, None

            # Another worker already claimed it — fetch the real order_id
            existing = await db.execute(
                select(ProcessedWebhookMessage.order_id).where(
                    and_(
                        ProcessedWebhookMessage.user_id == user_id,
                        ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                    )
                )
            )
            existing_order_id = existing.scalar_one_or_none()
            # If it's still '__creating__', another worker is mid-creation
            if existing_order_id == "__creating__":
                existing_order_id = None
            return False, existing_order_id

        except Exception as e:
            logger.warning(
                "[IDEMPOTENCY] claim_order_creation failed for %s (proceeding): %s",
                wa_message_id,
                e,
            )
            # Fail open: let the caller proceed rather than dropping the order
            return True, None

    async def finalize_order_creation(
        self,
        db: AsyncSession,
        user_id,
        wa_message_id: str,
        order_id: str,
    ) -> None:
        """Replace the '__creating__' sentinel with the real order_id.

        Called after order_service.create_order() succeeds.
        """
        from ..models import ProcessedWebhookMessage

        try:
            await db.execute(
                update(ProcessedWebhookMessage)
                .where(
                    and_(
                        ProcessedWebhookMessage.user_id == user_id,
                        ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                    )
                )
                .values(order_id=order_id)
            )
            await db.commit()
        except Exception as e:
            logger.warning(
                "[IDEMPOTENCY] finalize_order_creation failed for %s / %s: %s",
                wa_message_id,
                order_id,
                e,
            )

    async def check_and_set_flag(
        self,
        db: AsyncSession,
        user_id,
        wa_message_id: str,
        flag_name: str,
    ) -> bool:
        """Atomically check a boolean flag and set it to True.

        Uses UPDATE … WHERE flag = false RETURNING id so that exactly one
        caller wins the race even if two workers check simultaneously.

        Args:
            flag_name: 'confirmation_sent' or 'receipt_sent'

        Returns:
            True  → flag was False, now set to True (caller should proceed)
            False → flag was already True (caller should skip)
        """
        from ..models import ProcessedWebhookMessage

        if flag_name not in ("confirmation_sent", "receipt_sent"):
            logger.error("[IDEMPOTENCY] Invalid flag_name: %s", flag_name)
            return True  # Don't block on invalid usage

        try:
            flag_col = getattr(ProcessedWebhookMessage, flag_name)
            stmt = (
                update(ProcessedWebhookMessage)
                .where(
                    and_(
                        ProcessedWebhookMessage.user_id == user_id,
                        ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                        flag_col == False,  # noqa: E712  — SQLAlchemy requires == for column comparison
                    )
                )
                .values(**{flag_name: True})
            )
            result = await db.execute(stmt)
            await db.commit()

            if result.rowcount == 1:
                # We flipped it — caller should proceed
                return True
            elif result.rowcount == 0:
                # Either already True, or no matching row.
                # Check if the row exists at all (if not, let the caller proceed
                # rather than silently swallowing the message).
                exists = await db.execute(
                    select(ProcessedWebhookMessage.id).where(
                        and_(
                            ProcessedWebhookMessage.user_id == user_id,
                            ProcessedWebhookMessage.whatsapp_message_id == wa_message_id,
                        )
                    )
                )
                if exists.scalar_one_or_none() is None:
                    # No idempotency row (e.g. table new, message predates it)
                    return True
                # Row exists and flag was already True
                return False
            return True
        except Exception as e:
            logger.warning(
                "[IDEMPOTENCY] check_and_set_flag(%s) failed for %s: %s",
                flag_name,
                wa_message_id,
                e,
            )
            # On failure, let the caller proceed rather than silently dropping
            return True


    async def duplicate_delivery_action(
        self,
        db: AsyncSession,
        user_id,
        wa_message_id: str,
    ) -> str:
        """What a second delivery of the same wamid should do.

        ``skip`` after a successful finalize or while another worker holds
        the claim. ``reprocess`` when this delivery now owns a failed or
        missing claim. The claim is taken before ``reprocess`` is returned.
        """
        claim = await self.claim_message(db, user_id, wa_message_id)
        if claim in (ClaimResult.ALREADY_COMPLETED, ClaimResult.ALREADY_IN_PROGRESS):
            return "skip"
        return "reprocess"


# Module-level singleton
idempotency_service = IdempotencyService()
