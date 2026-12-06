"""Layer B — structured memory consolidation (Task B3)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from src.services.commerce_episodic_store import EpisodicEvent, append_episode, list_episodes
from src.services.commerce_working_memory import (
    PendingQuestion,
    WorkingMemorySnapshot,
    load_working_memory,
    save_working_memory,
)
from src.services.memory_summarizer import (
    ConsolidationOutcome,
    MemorySummarizerError,
    consolidate_memory,
)


def _ep(
    tenant_id,
    conv: str,
    seq: int,
    *,
    role: str,
    text: str,
    wamid: str,
) -> EpisodicEvent:
    return EpisodicEvent(
        tenant_id=tenant_id,
        conversation_id=conv,
        sequence=seq,
        event_type="inbound" if role == "user" else "outbound",
        text=text,
        provider_message_id=wamid,
    )


def _base_snapshot(tenant_id, conv: str) -> WorkingMemorySnapshot:
    return WorkingMemorySnapshot(
        tenant_id=tenant_id,
        conversation_id=conv,
        sequence=0,
        constraints={"party_size": 6, "budget_kes": 3000},
        known_fields={
            "quantity": {"value": 2},
            "party_size": {"value": 6},
        },
        pending_question=PendingQuestion(
            field="size",
            options=["small", "medium", "large"],
            asked_at="2026-11-28T10:00:00Z",
        ),
        last_processed_sequence=0,
    )


@pytest.mark.asyncio
async def test_compaction_retains_quantity_budget_and_pending_question(test_user):
    tenant_id = test_user.id
    conv = "ccm:whatsapp:" + str(tenant_id) + ":254711122233"
    previous = _base_snapshot(tenant_id, conv)

    episodes = [
        _ep(tenant_id, conv, 1, role="user", text="make it 8", wamid="wamid.u1"),
        _ep(
            tenant_id,
            conv,
            2,
            role="assistant",
            text="Got it, party of 8.",
            wamid="wamid.a1",
        ),
    ]

    async def ok_llm(**_kwargs: Any) -> dict[str, Any]:
        return {"constraints": {"party_size": 8}}

    outcome = await consolidate_memory(
        episodes=episodes,
        previous_snapshot=previous,
        llm_consolidate=ok_llm,
    )

    assert outcome.summarizer_ok is True
    snap = outcome.snapshot
    assert snap.constraints["budget_kes"] == 3000
    assert snap.known_fields["quantity"]["value"] == 2
    assert snap.constraints["party_size"] == 8
    assert snap.pending_question is not None
    assert snap.pending_question.field == "size"


@pytest.mark.asyncio
async def test_pending_question_answer_applies_size_choice(test_user):
    tenant_id = test_user.id
    conv = "ccm:whatsapp:" + str(tenant_id) + ":254733344455"
    previous = _base_snapshot(tenant_id, conv)

    episodes = [
        _ep(tenant_id, conv, 1, role="user", text="large", wamid="wamid.u2"),
    ]

    outcome = await consolidate_memory(
        episodes=episodes,
        previous_snapshot=previous,
    )

    assert outcome.summarizer_ok is True
    assert outcome.snapshot.known_fields.get("size", {}).get("value") == "large"
    assert outcome.snapshot.pending_question is None


@pytest.mark.asyncio
async def test_summarizer_failure_preserves_last_good_snapshot(test_user):
    tenant_id = test_user.id
    conv = "ccm:whatsapp:" + str(tenant_id) + ":254755566677"
    previous = _base_snapshot(tenant_id, conv)

    episodes = [
        _ep(tenant_id, conv, 1, role="user", text="make it 8", wamid="wamid.u3"),
    ]

    async def fail_llm(**_kwargs: Any):
        raise MemorySummarizerError("llm down")

    outcome = await consolidate_memory(
        episodes=episodes,
        previous_snapshot=previous,
        llm_consolidate=fail_llm,
    )

    assert outcome.summarizer_ok is False
    assert outcome.snapshot.constraints["party_size"] == 6
    assert outcome.snapshot.constraints["budget_kes"] == 3000
    assert outcome.compacted_through_sequence is None
    assert outcome.snapshot.last_processed_sequence == 0


@pytest.mark.asyncio
async def test_failure_does_not_delete_unsummarized_episodes(db_session, test_user):
    tenant_id = test_user.id
    conv = "ccm:whatsapp:" + str(tenant_id) + ":254766677788"
    text = "dinner for 6 budget 3000"

    await append_episode(
        db_session,
        EpisodicEvent(
            tenant_id=tenant_id,
            conversation_id=conv,
            event_type="inbound",
            text=text,
            provider_message_id="wamid.raw.1",
        ),
    )
    await db_session.commit()

    before = await list_episodes(
        db_session, tenant_id=tenant_id, conversation_id=conv, after_seq=None, limit=50
    )
    assert len(before) == 1

    async def fail_llm(**_kwargs: Any):
        raise MemorySummarizerError("boom")

    outcome = await consolidate_memory(
        episodes=before,
        previous_snapshot=None,
        tenant_id=tenant_id,
        conversation_id=conv,
        llm_consolidate=fail_llm,
    )
    assert isinstance(outcome, ConsolidationOutcome)
    assert outcome.summarizer_ok is False

    after = await list_episodes(
        db_session, tenant_id=tenant_id, conversation_id=conv, after_seq=None, limit=50
    )
    assert len(after) == 1
    assert after[0].text == text


@pytest.mark.asyncio
async def test_llm_rejects_snapshot_json_only_values(test_user):
    tenant_id = test_user.id
    conv = "ccm:whatsapp:" + str(tenant_id) + ":254710000001"
    previous = _base_snapshot(tenant_id, conv)
    episodes = [
        _ep(tenant_id, conv, 1, role="user", text="hello", wamid="wamid.snap1"),
    ]

    async def snapshot_only_llm(**_kwargs: Any) -> dict[str, Any]:
        return {
            "constraints": {"party_size": 6, "budget_kes": 3000},
            "known_fields": {"quantity": {"value": 2}},
        }

    outcome = await consolidate_memory(
        episodes=episodes,
        previous_snapshot=previous,
        llm_consolidate=snapshot_only_llm,
    )

    assert outcome.compacted_through_sequence is None
    assert outcome.snapshot.last_processed_sequence == 0
    assert outcome.snapshot.constraints["party_size"] == 6
    assert outcome.snapshot.known_fields["quantity"]["value"] == 2


@pytest.mark.asyncio
async def test_llm_rejects_invented_pay_place_authorization(test_user):
    tenant_id = test_user.id
    conv = "ccm:whatsapp:" + str(tenant_id) + ":254710000002"
    previous = _base_snapshot(tenant_id, conv)
    episodes = [
        _ep(tenant_id, conv, 1, role="user", text="thanks", wamid="wamid.auth1"),
    ]

    async def auth_llm(**_kwargs: Any) -> dict[str, Any]:
        return {
            "constraints": {"payment_authorized": True, "place_order": True},
            "active_task": "place_order",
            "task_stage": "authorized_to_pay",
        }

    outcome = await consolidate_memory(
        episodes=episodes,
        previous_snapshot=previous,
        llm_consolidate=auth_llm,
    )

    assert outcome.compacted_through_sequence is None
    assert "payment_authorized" not in (outcome.snapshot.constraints or {})
    assert outcome.snapshot.active_task != "place_order"


@pytest.mark.asyncio
async def test_llm_merge_rejects_invented_budget(test_user):
    tenant_id = test_user.id
    conv = "ccm:whatsapp:" + str(tenant_id) + ":254711100000"
    previous = _base_snapshot(tenant_id, conv)
    episodes = [
        _ep(tenant_id, conv, 1, role="user", text="make it 8", wamid="wamid.inv2"),
    ]

    async def invent_llm(**_kwargs: Any) -> dict[str, Any]:
        return {"constraints": {"party_size": 8, "budget_kes": 123456}}

    outcome = await consolidate_memory(
        episodes=episodes,
        previous_snapshot=previous,
        llm_consolidate=invent_llm,
    )
    assert outcome.snapshot.constraints["party_size"] == 8
    assert outcome.snapshot.constraints["budget_kes"] == 3000


@pytest.mark.asyncio
async def test_next_turn_loads_consolidated_facts(db_session, test_user):
    tenant_id = test_user.id
    conv = "ccm:whatsapp:" + str(tenant_id) + ":254799988877"
    episodes = [
        _ep(
            tenant_id,
            conv,
            1,
            role="user",
            text="Dinner for 6, budget 3000",
            wamid="wamid.u4",
        ),
    ]

    outcome = await consolidate_memory(
        episodes=episodes,
        previous_snapshot=None,
        tenant_id=tenant_id,
        conversation_id=conv,
    )
    assert outcome.summarizer_ok is True
    outcome.snapshot.sequence = 0
    saved = await save_working_memory(db_session, outcome.snapshot)
    await db_session.commit()

    loaded = await load_working_memory(
        db_session, tenant_id=tenant_id, conversation_id=conv
    )
    assert loaded is not None
    assert loaded.sequence == saved.sequence
    assert loaded.constraints.get("party_size") == 6
    assert loaded.constraints.get("budget_kes") == 3000