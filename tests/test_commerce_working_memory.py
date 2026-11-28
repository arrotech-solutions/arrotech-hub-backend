"""Layer B — commerce working memory snapshot store."""

import uuid

import pytest

from src.services.commerce_working_memory import (
    WorkingMemorySnapshot,
    WorkingMemoryStaleError,
    load_working_memory,
    save_working_memory,
)


def _snapshot(
    tenant_id,
    conversation_id: str,
    *,
    sequence: int = 0,
    pending_question: str | None = "Which size?",
) -> WorkingMemorySnapshot:
    return WorkingMemorySnapshot(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        sequence=sequence,
        schema_version=1,
        active_intent="order_meal",
        pending_question=pending_question,
        constraints={"party_size": 6, "budget_kes": 3000},
        selected_options=[],
        rejected_options=[],
        last_presented_choices=["small", "medium", "large"],
    )


@pytest.mark.asyncio
async def test_save_load_roundtrip(db_session, test_user):
    conv = "ccm:whatsapp:" + str(test_user.id) + ":254712345678"
    snap = _snapshot(test_user.id, conv)

    await save_working_memory(db_session, snap)
    await db_session.commit()

    loaded = await load_working_memory(
        db_session, tenant_id=test_user.id, conversation_id=conv
    )
    assert loaded is not None
    assert loaded.sequence == 1
    assert loaded.pending_question == "Which size?"
    assert loaded.constraints["party_size"] == 6


@pytest.mark.asyncio
async def test_stale_overwrite_rejected(db_session, test_user):
    conv = "ccm:whatsapp:" + str(test_user.id) + ":254700000001"
    snap = _snapshot(test_user.id, conv)
    await save_working_memory(db_session, snap)
    await db_session.commit()

    first = await load_working_memory(
        db_session, tenant_id=test_user.id, conversation_id=conv
    )
    assert first is not None

    first.pending_question = "Updated once"
    await save_working_memory(db_session, first)
    await db_session.commit()

    stale = WorkingMemorySnapshot.model_validate(first.model_dump())
    stale.sequence = 1
    stale.pending_question = "Must not win"

    with pytest.raises(WorkingMemoryStaleError):
        await save_working_memory(db_session, stale)


@pytest.mark.asyncio
async def test_load_missing_returns_none(db_session, test_user):
    missing = await load_working_memory(
        db_session,
        tenant_id=test_user.id,
        conversation_id="ccm:whatsapp:" + str(uuid.uuid4()) + ":none",
    )
    assert missing is None