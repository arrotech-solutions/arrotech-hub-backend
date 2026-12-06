"""Adversarial FIFO burst + recovery redispatch (Track A3)."""

import asyncio
import random
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.models import ProcessedWebhookMessage, WhatsAppContact, WhatsAppMessage
from src.services.idempotency_service import idempotency_service
from src.services.whatsapp_workflow_trigger import WhatsAppWorkflowTrigger
from tests.test_whatsapp_conversation_fifo import lease_redis  # noqa: F401


async def _overlap_pump_any_order(
    test_user,
    contact_id,
    msg_ids,
    *,
    rounds: int = 80,
    worker_count: int = 3,
):
    """Concurrent workers repeatedly race ANY incomplete message (out-of-order)."""
    from src.routers.whatsapp_webhook import background_process_message

    rng = random.Random(97)

    async def _worker(worker_id: int):
        for round_idx in range(rounds):
            order = list(msg_ids)
            if round_idx % 2 == 0:
                order = list(reversed(order))
            else:
                rng.shuffle(order)
            await asyncio.gather(
                *[
                    background_process_message(test_user.id, contact_id, mid)
                    for mid in order
                ],
                return_exceptions=True,
            )
            await asyncio.sleep(0.01)

    await asyncio.gather(
        *[_worker(i) for i in range(worker_count)],
        return_exceptions=True,
    )


@pytest.mark.asyncio
async def test_burst_fifo_completes_in_sequence_order(
    db_session, test_user, async_engine, lease_redis
):
    """Overlapping out-of-order workers → agent starts in conversation_sequence order."""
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

    maker = async_sessionmaker(
        async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )

    async def _agent(_user_id, _contact, message):
        wamid = message.whatsapp_message_id
        # Background workers use their own sessions; never read FIFO rows on the
        # shared db_session fixture (async session is not concurrency-safe).
        async with maker() as sess:
            row = (
                await sess.execute(
                    select(ProcessedWebhookMessage).where(
                        ProcessedWebhookMessage.whatsapp_message_id == wamid
                    )
                )
            ).scalar_one()
            seq = int(row.conversation_sequence)
        async with start_lock:
            if not any(w == wamid for _, w in process_starts):
                process_starts.append((seq, wamid))
        await asyncio.sleep(0.06)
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
        pump_task = asyncio.create_task(
            _overlap_pump_any_order(
                test_user, contact.id, msg_ids, rounds=60, worker_count=4
            )
        )
        for _ in range(600):
            async with maker() as sess:
                rows = (
                    await sess.execute(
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

    async with maker() as sess:
        rows = (
            await sess.execute(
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
    """YES2 may be attempted first; FIFO + shared confirmation key → one place."""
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

    msg_by_wamid = {}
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
        msg_by_wamid[wamid] = msg.id

    place_count = {"n": 0}
    place_lock = asyncio.Lock()
    yes1_in_agent = asyncio.Event()

    async def _agent_yes(user_id, _contact, message):
        if (message.content or "").strip().upper() != "YES":
            return
        wamid = message.whatsapp_message_id
        if wamid == "wamid.YES1":
            yes1_in_agent.set()
            await asyncio.sleep(0.12)
        from src.services.idempotency_service import idempotency_service as idem

        async with place_lock:
            claimed, _ = await idem.claim_conversation_confirmation_order(
                db_session,
                user_id,
                phone_number_id=phone_number_id,
                sender_wa_id=sender,
            )
            if not claimed:
                return
            place_count["n"] += 1
            await idem.finalize_conversation_confirmation_order(
                db_session,
                user_id,
                phone_number_id=phone_number_id,
                sender_wa_id=sender,
                order_id=f"ORD-{place_count['n']}",
            )

    maker = async_sessionmaker(
        async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )

    async def _yes2_first_pump():
        from src.routers.whatsapp_webhook import background_process_message

        for _ in range(40):
            await background_process_message(
                test_user.id, contact.id, msg_by_wamid["wamid.YES2"]
            )
            if yes1_in_agent.is_set():
                break
            await asyncio.sleep(0.01)
        await _overlap_pump_any_order(
            test_user, contact.id, msg_ids, rounds=50, worker_count=3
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
        pump_task = asyncio.create_task(_yes2_first_pump())
        try:
            await asyncio.wait_for(pump_task, timeout=25.0)
        except asyncio.TimeoutError:
            pump_task.cancel()
            try:
                await pump_task
            except asyncio.CancelledError:
                pass
        for _ in range(200):
            rows = (
                await db_session.execute(
                    select(ProcessedWebhookMessage).where(
                        ProcessedWebhookMessage.whatsapp_message_id.in_(wamids)
                    )
                )
            ).scalars().all()
            if rows and all(r.processing_status == "completed" for r in rows):
                break
            await asyncio.sleep(0.05)

    assert place_count["n"] == 1
    rows = (
        await db_session.execute(
            select(ProcessedWebhookMessage)
            .where(ProcessedWebhookMessage.whatsapp_message_id.in_(wamids))
            .order_by(ProcessedWebhookMessage.conversation_sequence.asc())
        )
    ).scalars().all()
    yes1, yes2 = rows[0], rows[1]
    assert yes1.processing_status == "completed"
    assert yes2.processing_status == "completed"
    assert yes1.completed_at is not None and yes2.completed_at is not None
    assert yes1.completed_at <= yes2.completed_at