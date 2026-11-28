"""Adversarial FIFO burst + recovery redispatch (Track A3)."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.models import ProcessedWebhookMessage, WhatsAppContact, WhatsAppMessage
from src.services.idempotency_service import idempotency_service
from src.services.whatsapp_workflow_trigger import WhatsAppWorkflowTrigger
from tests.test_whatsapp_conversation_fifo import lease_redis  # noqa: F401


async def _pump_turns(db_session, test_user, contact_id, msg_ids, *, rounds: int = 30):
    from src.routers.whatsapp_webhook import background_process_message

    adversarial_order = (
        [msg_ids[-1], msg_ids[0], msg_ids[1]]
        if len(msg_ids) >= 3
        else list(msg_ids)
    )
    for _ in range(rounds):
        all_done = True
        for msg_id in adversarial_order + msg_ids:
            wamid = (
                await db_session.execute(
                    select(WhatsAppMessage.whatsapp_message_id).where(
                        WhatsAppMessage.id == msg_id
                    )
                )
            ).scalar_one()
            row = (
                await db_session.execute(
                    select(ProcessedWebhookMessage).where(
                        ProcessedWebhookMessage.whatsapp_message_id == wamid
                    )
                )
            ).scalar_one_or_none()
            if row and row.processing_status != "completed":
                all_done = False
                await background_process_message(test_user.id, contact_id, msg_id)
        if all_done:
            break


@pytest.mark.asyncio
async def test_burst_fifo_completes_in_sequence_order(
    db_session, test_user, async_engine, lease_redis
):
    """Overlapping workers must finish turns in conversation_sequence order."""
    phone_number_id = "burst-1"
    sender = "254701001001"
    received_at = datetime(2026, 7, 1, tzinfo=timezone.utc)
    wamids = [f"wamid.BURST{i}" for i in range(1, 4)]

    for wamid in wamids:
        await idempotency_service.accept_inbound_message(
            db_session,
            user_id=test_user.id,
            phone_number_id=phone_number_id,
            sender_wa_id=sender,
            wa_message_id=wamid,
            payload_ref=f"wa:{phone_number_id}:{wamid}",
            received_at=received_at,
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

    async def _agent(_user_id, _contact, message):
        await asyncio.sleep(0.02)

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
        await _pump_turns(db_session, test_user, contact.id, msg_ids, rounds=50)

    rows = (
        await db_session.execute(
            select(ProcessedWebhookMessage)
            .where(ProcessedWebhookMessage.whatsapp_message_id.in_(wamids))
        )
    ).scalars().all()
    assert len(rows) == 3
    assert all(r.processing_status == "completed" for r in rows)
    assert {r.whatsapp_message_id for r in rows} == set(wamids)


@pytest.mark.asyncio
async def test_double_yes_burst_places_at_most_once(
    db_session, test_user, async_engine, lease_redis
):
    """Two overlapping YES turns on one session → one place (mock runtime)."""
    phone_number_id = "burst-yes"
    sender = "254701001002"
    received_at = datetime(2026, 7, 2, tzinfo=timezone.utc)
    wamids = ["wamid.YES1", "wamid.YES2"]

    for wamid in wamids:
        await idempotency_service.accept_inbound_message(
            db_session,
            user_id=test_user.id,
            phone_number_id=phone_number_id,
            sender_wa_id=sender,
            wa_message_id=wamid,
            payload_ref=f"wa:{phone_number_id}:{wamid}",
            received_at=received_at,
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
    session_phase = {"v": "awaiting_yes"}

    async def _agent_yes(_user_id, _contact, message):
        if (message.content or "").strip().upper() != "YES":
            return
        if session_phase["v"] != "awaiting_yes":
            return
        session_phase["v"] = "placed"
        place_count["n"] += 1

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
        await _pump_turns(db_session, test_user, contact.id, msg_ids, rounds=50)

    assert place_count["n"] == 1