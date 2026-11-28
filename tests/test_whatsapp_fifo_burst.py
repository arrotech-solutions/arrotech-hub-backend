"""Adversarial FIFO burst + recovery redispatch (Track A3)."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.models import ProcessedWebhookMessage, WhatsAppContact, WhatsAppMessage
from src.services.idempotency_service import idempotency_service
from src.services.whatsapp_workflow_trigger import WhatsAppWorkflowTrigger
from tests.test_whatsapp_conversation_fifo import lease_redis  # noqa: F401


async def _overlap_pump_all_incomplete(
    test_user,
    contact_id,
    msg_ids,
    *,
    rounds: int = 60,
    worker_sessions: list[AsyncSession] | None = None,
):
    """Concurrent workers race every incomplete message each round."""
    from src.routers.whatsapp_webhook import background_process_message

    async def _one_pass():
        await asyncio.gather(
            *[
                background_process_message(test_user.id, contact_id, msg_id)
                for msg_id in msg_ids
            ],
            return_exceptions=True,
        )

    if worker_sessions:
        for _ in range(rounds):

            async def _worker(session: AsyncSession):
                for msg_id in msg_ids:
                    row = await session.execute(
                        select(ProcessedWebhookMessage)
                        .join(
                            WhatsAppMessage,
                            WhatsAppMessage.whatsapp_message_id
                            == ProcessedWebhookMessage.whatsapp_message_id,
                        )
                        .where(WhatsAppMessage.id == msg_id)
                    )
                    prow = row.scalar_one_or_none()
                    if prow and prow.processing_status != "completed":
                        await background_process_message(
                            test_user.id, contact_id, msg_id
                        )

            await asyncio.gather(
                *[_worker(s) for s in worker_sessions],
                return_exceptions=True,
            )
            await asyncio.sleep(0.01)
    else:
        for _ in range(rounds):
            await _one_pass()
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_burst_fifo_completes_in_sequence_order(
    db_session, test_user, async_engine, lease_redis
):
    """Overlapping workers must start and complete turns in conversation_sequence order."""
    phone_number_id = "burst-1"
    sender = "254701001001"
    base_received = datetime(2026, 7, 1, tzinfo=timezone.utc)
    wamids = [f"wamid.BURST{i}" for i in range(1, 4)]

    for i, wamid in enumerate(wamids):
        await idempotency_service.accept_inbound_message(
            db_session,
            user_id=test_user.id,
            phone_number_id=phone_number_id,
            sender_wa_id=sender,
            wa_message_id=wamid,
            payload_ref=f"wa:{phone_number_id}:{wamid}",
            received_at=base_received + timedelta(seconds=i),
        )

    contact = WhatsAppContact(user_id=test_user.id, phone_number=sender, name="Buyer")
    db_session.add(contact)
    await db_session.commit()
    await db_session.refresh(contact)

    msg_ids = []
    for i, wamid in enumerate(wamids, start=1):
        msg = WhatsAppMessage(
            user_id=test_user.id,
            contact_id=contact.id,
            direction="incoming",
            message_type="text",
            content=f"msg{i}",
            whatsapp_message_id=wamid,
            status="delivered",
        )
        db_session.add(msg)
        await db_session.commit()
        await db_session.refresh(msg)
        msg_ids.append(msg.id)

    process_starts: list[tuple[int, str]] = []
    start_lock = asyncio.Lock()

    async def _agent(_user_id, _contact, message):
        wamid = message.whatsapp_message_id
        row = (
            await db_session.execute(
                select(ProcessedWebhookMessage).where(
                    ProcessedWebhookMessage.whatsapp_message_id == wamid
                )
            )
        ).scalar_one()
        seq = int(row.conversation_sequence)
        async with start_lock:
            if not any(w == wamid for _, w in process_starts):
                process_starts.append((seq, wamid))
        await asyncio.sleep(0.08)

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
        side_effect=_agent,
    ), patch(
        "src.services.whatsapp_service.WhatsAppService.mark_message_read",
        new=AsyncMock(return_value=None),
    ):
        async with maker() as s1, maker() as s2, maker() as s3:
            pump_task = asyncio.create_task(
                _overlap_pump_all_incomplete(
                    test_user,
                    contact.id,
                    msg_ids,
                    rounds=80,
                    worker_sessions=[s1, s2, s3],
                )
            )
            for _ in range(500):
                rows = (
                    await db_session.execute(
                        select(ProcessedWebhookMessage).where(
                            ProcessedWebhookMessage.whatsapp_message_id.in_(wamids)
                        )
                    )
                ).scalars().all()
                if rows and all(r.processing_status == "completed" for r in rows):
                    break
                await asyncio.sleep(0.02)
            pump_task.cancel()
            try:
                await pump_task
            except asyncio.CancelledError:
                pass

    assert len(process_starts) == 3
    assert [seq for seq, _ in process_starts] == [1, 2, 3]
    assert [w for _, w in process_starts] == wamids

    rows = (
        await db_session.execute(
            select(ProcessedWebhookMessage)
            .where(ProcessedWebhookMessage.whatsapp_message_id.in_(wamids))
            .order_by(ProcessedWebhookMessage.completed_at.asc())
        )
    ).scalars().all()
    assert [int(r.conversation_sequence) for r in rows] == [1, 2, 3]


@pytest.mark.asyncio
async def test_double_yes_burst_places_at_most_once(
    db_session, test_user, async_engine, lease_redis
):
    """Concurrent YES turns → exactly one order claim across the conversation."""
    phone_number_id = "burst-yes"
    sender = "254701001002"
    base_received = datetime(2026, 7, 2, tzinfo=timezone.utc)
    wamids = ["wamid.YES1", "wamid.YES2"]

    for i, wamid in enumerate(wamids):
        await idempotency_service.accept_inbound_message(
            db_session,
            user_id=test_user.id,
            phone_number_id=phone_number_id,
            sender_wa_id=sender,
            wa_message_id=wamid,
            payload_ref=f"wa:{phone_number_id}:{wamid}",
            received_at=base_received + timedelta(seconds=i),
        )

    contact = WhatsAppContact(user_id=test_user.id, phone_number=sender, name="Buyer")
    db_session.add(contact)
    await db_session.commit()
    await db_session.refresh(contact)

    msg_ids = []
    for wamid in wamids:
        msg = WhatsAppMessage(
            user_id=test_user.id,
            contact_id=contact.id,
            direction="incoming",
            message_type="text",
            content="YES",
            whatsapp_message_id=wamid,
            status="delivered",
        )
        db_session.add(msg)
        await db_session.commit()
        await db_session.refresh(msg)
        msg_ids.append(msg.id)

    place_count = {"n": 0}
    place_lock = asyncio.Lock()

    async def _agent_yes(user_id, _contact, message):
        if (message.content or "").strip().upper() != "YES":
            return
        from src.services.idempotency_service import idempotency_service as idem

        async with place_lock:
            existing = (
                await db_session.execute(
                    select(ProcessedWebhookMessage).where(
                        and_(
                            ProcessedWebhookMessage.user_id == user_id,
                            ProcessedWebhookMessage.phone_number_id == phone_number_id,
                            ProcessedWebhookMessage.sender_wa_id == sender,
                            ProcessedWebhookMessage.order_id.isnot(None),
                            ProcessedWebhookMessage.order_id != "__creating__",
                        )
                    )
                )
            ).scalars().first()
            if existing is not None:
                return
            claimed, _ = await idem.claim_order_creation(
                db_session, user_id, message.whatsapp_message_id
            )
            if not claimed:
                return
            place_count["n"] += 1
            await idem.finalize_order_creation(
                db_session,
                user_id,
                message.whatsapp_message_id,
                f"ORD-{place_count['n']}",
            )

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
        side_effect=_agent_yes,
    ), patch(
        "src.services.whatsapp_service.WhatsAppService.mark_message_read",
        new=AsyncMock(return_value=None),
    ):
        async with maker() as s1, maker() as s2:
            pump_task = asyncio.create_task(
                _overlap_pump_all_incomplete(
                    test_user,
                    contact.id,
                    msg_ids,
                    rounds=80,
                    worker_sessions=[s1, s2],
                )
            )
            for _ in range(500):
                rows = (
                    await db_session.execute(
                        select(ProcessedWebhookMessage).where(
                            ProcessedWebhookMessage.whatsapp_message_id.in_(wamids)
                        )
                    )
                ).scalars().all()
                if rows and all(r.processing_status == "completed" for r in rows):
                    break
                await asyncio.sleep(0.02)
            pump_task.cancel()
            try:
                await pump_task
            except asyncio.CancelledError:
                pass

    assert place_count["n"] == 1