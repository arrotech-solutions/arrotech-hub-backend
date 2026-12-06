"""Layer B — commerce working memory snapshot store."""

import uuid

import pytest

from src.models import CommerceWorkingMemorySnapshot
from src.services.commerce_working_memory import (
    FactProvenance,
    PendingQuestion,
    PresentedChoice,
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
) -> WorkingMemorySnapshot:
    return WorkingMemorySnapshot(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        sequence=sequence,
        schema_version=1,
        active_task="order_meal",
        task_stage="collect_options",
        active_intent="order_meal",
        entities={"item": "pilau"},
        explicit_preferences={"spice": "mild"},
        known_fields={
            "party_size": {
                "value": 6,
                "provenance": FactProvenance(
                    source="user_explicit", scope="session", explicit=True
                ).model_dump(),
            }
        },
        missing_fields=["size"],
        unresolved_ambiguities=["delivery vs pickup"],
        corrections=[{"field": "party_size", "from": 4, "to": 6}],
        last_customer_message_id="wamid.cust.1",
        last_processed_sequence=12,
        last_assistant_message_id="wamid.asst.1",
        pending_question=PendingQuestion(
            field="size",
            options=["small", "medium", "large"],
            asked_at="2026-11-28T10:00:00Z",
            expected_answer="size_id",
        ),
        constraints={"party_size": 6, "budget_kes": 3000},
        selected_options=[],
        rejected_options=["small"],
        last_presented_choices=[
            PresentedChoice(id="size_sm", label="Small"),
            PresentedChoice(id="size_lg", label="Large"),
        ],
        custom_extension_key="preserved",
    )


@pytest.mark.asyncio
async def test_save_load_roundtrip_v2_fields(db_session, test_user):
    conv = "ccm:whatsapp:" + str(test_user.id) + ":254712345678"
    snap = _snapshot(test_user.id, conv)

    saved = await save_working_memory(db_session, snap)
    await db_session.commit()

    assert saved.sequence == 1
    assert saved.last_updated_at is not None

    loaded = await load_working_memory(
        db_session, tenant_id=test_user.id, conversation_id=conv
    )
    assert loaded is not None
    assert loaded.sequence == 1
    assert loaded.active_task == "order_meal"
    assert loaded.task_stage == "collect_options"
    assert loaded.pending_question is not None
    assert loaded.pending_question.field == "size"
    assert loaded.pending_question.options == ["small", "medium", "large"]
    assert loaded.last_presented_choices[0].id == "size_sm"
    assert loaded.known_fields["party_size"]["value"] == 6
    assert loaded.custom_extension_key == "preserved"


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

    first.task_stage = "confirm"
    saved = await save_working_memory(db_session, first)
    await db_session.commit()
    assert saved.sequence == 2

    stale = WorkingMemorySnapshot.model_validate(first.model_dump())
    stale.sequence = 1
    stale.task_stage = "must not win"

    with pytest.raises(WorkingMemoryStaleError):
        await save_working_memory(db_session, stale)


@pytest.mark.asyncio
async def test_concurrent_first_snapshot_raises_stale(db_session, test_user):
    conv = "ccm:whatsapp:" + str(test_user.id) + ":254700000099"
    db_session.add(
        CommerceWorkingMemorySnapshot(
            user_id=test_user.id,
            conversation_id=conv,
            sequence=1,
            snapshot={"schema_version": 1},
        )
    )
    await db_session.flush()

    with pytest.raises(WorkingMemoryStaleError):
        await save_working_memory(db_session, _snapshot(test_user.id, conv))


@pytest.mark.asyncio
async def test_load_missing_returns_none(db_session, test_user):
    missing = await load_working_memory(
        db_session,
        tenant_id=test_user.id,
        conversation_id="ccm:whatsapp:" + str(uuid.uuid4()) + ":none",
    )
    assert missing is None