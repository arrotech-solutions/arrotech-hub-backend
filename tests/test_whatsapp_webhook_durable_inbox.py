"""Durable WhatsApp inbound accept before webhook ACK (Track A1)."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from src.models import Connection, ProcessedWebhookMessage
from src.services.idempotency_service import (
    AcceptResult,
    InboundPersistError,
    idempotency_service,
)


def _sample_webhook_value(wamid: str, phone_number_id: str = "100200300"):
    return {
        "metadata": {"phone_number_id": phone_number_id},
        "messages": [
            {
                "id": wamid,
                "from": "254712345678",
                "timestamp": "1700000000",
                "type": "text",
                "text": {"body": "hello"},
            }
        ],
        "contacts": [
            {"wa_id": "254712345678", "profile": {"name": "Buyer"}},
        ],
    }


def _webhook_body(value: dict) -> dict:
    return {
        "entry": [
            {
                "changes": [{"value": value}],
            }
        ]
    }


@pytest.mark.asyncio
async def test_accept_persists_before_ack_and_dedupes_wamid(db_session, test_user):
    """First accept -> created; second same wamid -> duplicate; no second dispatch."""
    wamid = "wamid.DURABLE1"
    phone_number_id = "100200300"
    received_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    conn = Connection(
        user_id=test_user.id,
        platform="whatsapp",
        name="WA",
        config={"phone_number_id": phone_number_id, "access_token": "tok"},
        status="active",
    )
    db_session.add(conn)
    await db_session.commit()
    dispatch_count = {"n": 0}

    def _fake_dispatch(value, background_tasks):
        dispatch_count["n"] += 1

    with patch(
        "src.routers.whatsapp_webhook._dispatch_whatsapp_incoming",
        side_effect=_fake_dispatch,
    ):
        from src.routers.whatsapp_webhook import accept_and_dispatch_whatsapp_incoming

        first = await idempotency_service.accept_inbound_message(
            db_session,
            user_id=test_user.id,
            phone_number_id=phone_number_id,
            wa_message_id=wamid,
            payload_ref=f"wa:{phone_number_id}:{wamid}",
            received_at=received_at,
        )
        assert first == AcceptResult.created

        row = (
            await db_session.execute(
                select(ProcessedWebhookMessage).where(
                    ProcessedWebhookMessage.whatsapp_message_id == wamid
                )
            )
        ).scalar_one()
        assert row.phone_number_id == phone_number_id
        assert row.processing_status == "pending"

        second = await idempotency_service.accept_inbound_message(
            db_session,
            user_id=test_user.id,
            phone_number_id=phone_number_id,
            wa_message_id=wamid,
            payload_ref=f"wa:{phone_number_id}:{wamid}",
            received_at=received_at,
        )
        assert second == AcceptResult.duplicate

        value2 = _sample_webhook_value("wamid.DURABLE2", phone_number_id)
        await accept_and_dispatch_whatsapp_incoming(value2, db_session, None)
        assert dispatch_count["n"] == 1
        await accept_and_dispatch_whatsapp_incoming(value2, db_session, None)
        assert dispatch_count["n"] == 1


@pytest.mark.asyncio
async def test_persist_failure_returns_non_2xx(
    client: AsyncClient, db_session, test_user
):
    """Force DB failure; assert status >= 500; no Celery send."""
    wamid = "wamid.PERSISTFAIL1"
    phone_number_id = "100200300"
    conn = Connection(
        user_id=test_user.id,
        platform="whatsapp",
        name="WA",
        config={"phone_number_id": phone_number_id, "access_token": "tok"},
        status="active",
    )
    db_session.add(conn)
    await db_session.commit()

    body = _webhook_body(_sample_webhook_value(wamid, phone_number_id))
    celery_mock = MagicMock()

    with patch(
        "src.routers.whatsapp_webhook.idempotency_service.accept_inbound_message",
        side_effect=InboundPersistError("db down"),
    ), patch(
        "src.tasks.webhook_tasks.process_whatsapp_message_task",
        celery_mock,
    ):
        response = await client.post("/api/whatsapp/webhook", json=body)

    assert response.status_code >= 500
    celery_mock.delay.assert_not_called()


@pytest.mark.asyncio
async def test_webhook_persists_before_ok_and_dedupes_wamid(
    client: AsyncClient, db_session, test_user
):
    wamid = "wamid.HTTPDEDUP1"
    phone_number_id = "100200300"
    conn = Connection(
        user_id=test_user.id,
        platform="whatsapp",
        name="WA",
        config={"phone_number_id": phone_number_id, "access_token": "tok"},
        status="active",
    )
    db_session.add(conn)
    await db_session.commit()

    body = _webhook_body(_sample_webhook_value(wamid, phone_number_id))
    celery_mock = MagicMock()
    with patch(
        "src.tasks.webhook_tasks.process_whatsapp_message_task",
        celery_mock,
    ):
        r1 = await client.post("/api/whatsapp/webhook", json=body)
        r2 = await client.post("/api/whatsapp/webhook", json=body)

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert celery_mock.delay.call_count == 1

    row = (
        await db_session.execute(
            select(ProcessedWebhookMessage).where(
                ProcessedWebhookMessage.whatsapp_message_id == wamid
            )
        )
    ).scalar_one_or_none()
    assert row is not None