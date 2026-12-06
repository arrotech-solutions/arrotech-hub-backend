"""Turn lifecycle hooks — CCM + summarizer failure behavior."""

from __future__ import annotations

from typing import Any

import pytest

from src.services.commerce_episodic_store import list_episodes
from src.services.commerce_working_memory import load_working_memory, save_working_memory
from src.services.conversation_context_manager import (
    ConversationSession,
    context_manager,
)
from src.services.memory_summarizer import persist_ordering_turn_memory
from tests.test_memory_summarizer import _base_snapshot


@pytest.mark.asyncio
async def test_ccm_summarization_failure_preserves_raw_messages(monkeypatch):
    """Non-ordering sessions must not truncate when summarization fails."""
    monkeypatch.setattr(
        "src.services.conversation_context_manager.CCM_ENABLE_SUMMARIZATION", True
    )
    monkeypatch.setattr(
        "src.services.conversation_context_manager.CCM_SUMMARY_THRESHOLD", 2
    )
    monkeypatch.setattr(
        "src.services.conversation_context_manager.CCM_MAX_MESSAGES", 2
    )
    async def _noop_db(_session):
        return None

    monkeypatch.setattr(context_manager, "_save_to_db", _noop_db)
    monkeypatch.setattr(context_manager, "_save_to_redis", lambda _session: None)

    session = ConversationSession(
        session_key="ccm:whatsapp:tenant:254700000001",
        platform="whatsapp",
        owner_user_id="tenant",
        sender_id="254700000001",
        metadata={"order_type": "support"},
    )
    for i in range(5):
        session.messages.append(
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"}
        )
    oldest = session.messages[0]["content"]
    calls = {"n": 0}

    async def _fail_summary(_session):
        calls["n"] += 1
        raise RuntimeError("summarizer unavailable")

    monkeypatch.setattr(context_manager, "_summarize_old_messages", _fail_summary)

    await context_manager.add_message(session, "user", "fresh inbound")

    assert calls["n"] == 1
    assert session.messages[0]["content"] == oldest
    assert len(session.messages) == 6
    assert session.messages[-1]["content"] == "fresh inbound"


@pytest.mark.asyncio
async def test_llm_patch_discards_invented_constraint_values(test_user):
    from src.services.commerce_episodic_store import EpisodicEvent
    from src.services.memory_summarizer import consolidate_memory

    tenant_id = test_user.id
    conv = "ccm:whatsapp:" + str(tenant_id) + ":254712399999"
    previous = _base_snapshot(tenant_id, conv)
    episodes = [
        EpisodicEvent(
            tenant_id=tenant_id,
            conversation_id=conv,
            sequence=1,
            event_type="inbound",
            text="make it 8",
            provider_message_id="wamid.inv1",
        )
    ]

    async def invent_llm(**_kwargs: Any) -> dict[str, Any]:
        return {
            "constraints": {"party_size": 8, "budget_kes": 99999},
            "active_task": "wire_fraud_payment",
        }

    outcome = await consolidate_memory(
        episodes=episodes,
        previous_snapshot=previous,
        llm_consolidate=invent_llm,
    )

    assert outcome.summarizer_ok is True
    assert outcome.snapshot.constraints["party_size"] == 8
    assert outcome.snapshot.constraints["budget_kes"] == 3000
    assert outcome.snapshot.active_task != "wire_fraud_payment"


@pytest.mark.asyncio
async def test_persist_turn_failure_keeps_last_good_snapshot(
    db_session, test_user, monkeypatch
):
    from src.services.memory_summarizer import ConsolidationOutcome

    tenant_id = test_user.id
    conv = "ccm:whatsapp:" + str(tenant_id) + ":254712388888"
    snap = _base_snapshot(tenant_id, conv)
    await save_working_memory(db_session, snap)
    await db_session.commit()

    async def failing_consolidate(**kwargs):
        previous = kwargs.get("previous_snapshot")
        assert previous is not None
        return ConsolidationOutcome(
            snapshot=previous.model_copy(deep=True),
            summarizer_ok=False,
            compacted_through_sequence=None,
        )

    monkeypatch.setattr(
        "src.services.memory_summarizer.consolidate_memory",
        failing_consolidate,
    )

    await persist_ordering_turn_memory(
        db_session,
        tenant_id=tenant_id,
        conversation_id=conv,
        order_type="food",
        inbound_text="make it 8",
        inbound_wamid="wamid.fail1",
        outbound_text="Sure thing.",
    )
    await db_session.commit()

    loaded = await load_working_memory(
        db_session, tenant_id=tenant_id, conversation_id=conv
    )
    episodes = await list_episodes(
        db_session, tenant_id=tenant_id, conversation_id=conv, after_seq=None, limit=20
    )
    assert loaded is not None
    assert loaded.constraints["party_size"] == 6
    assert len(episodes) >= 2
    assert any(ep.text == "make it 8" for ep in episodes)