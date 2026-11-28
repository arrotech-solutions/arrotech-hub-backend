"""Priority context assembler for ordering turns (V2 §4.5.3)."""

import json
import uuid

import pytest

from src.services.commerce_episodic_store import EpisodicEvent
from src.services.commerce_runtime.state import CommerceState
from src.services.commerce_working_memory import WorkingMemorySnapshot
from src.services.context_assembler import (
    AssembledContext,
    assemble_ordering_context,
    resolve_ordering_token_budget,
)


def _episode(seq: int, role: str, text: str, wamid: str) -> EpisodicEvent:
    event_type = "inbound" if role == "user" else "outbound"
    return EpisodicEvent(
        tenant_id=uuid.uuid4(),
        conversation_id="ccm:test:conv",
        sequence=seq,
        event_type=event_type,
        provider_message_id=wamid,
        text=text,
    )


def test_resolve_token_budget_uses_model_not_hardcoded_2k():
    budget = resolve_ordering_token_budget("gpt-4o-mini", token_budget=None)
    assert budget > 2000


def test_huge_system_prompt_keeps_current_message_and_commerce_state():
    huge = "x" * 6000
    cart = CommerceState(
        cart_lines=[{"product_id": "p1", "name": "Pilau", "qty": 2}],
        phase="cart",
    )
    assembled = assemble_ordering_context(
        model_id="gpt-4o-mini",
        system_prompt=huge,
        current_message="Add another pilau",
        working_memory=None,
        commerce_state=cart,
        recent_episodes=[],
        summary="old summary " * 200,
        long_term_prefs=None,
        token_budget=1200,
    )
    assert isinstance(assembled, AssembledContext)
    roles = [m["role"] for m in assembled.messages]
    assert roles[-1] == "user"
    assert assembled.messages[-1]["content"] == "Add another pilau"
    commerce_blob = json.dumps(
        {
            "cart_lines": cart.cart_lines,
            "phase": cart.phase,
        }
    )
    joined = "\n".join(m["content"] for m in assembled.messages)
    assert "Pilau" in joined or "p1" in joined or commerce_blob[:20] in joined
    assert assembled.telemetry.section_token_estimates.get("current_message", 0) > 0
    assert assembled.telemetry.section_token_estimates.get("commerce_state", 0) > 0


def test_trim_preserves_complete_turn_pairs():
    episodes = [
        _episode(1, "user", "old question", "wamid.u1"),
        _episode(2, "assistant", "old answer", "wamid.a1"),
        _episode(3, "user", "mid question", "wamid.u2"),
        _episode(4, "assistant", "mid answer", "wamid.a2"),
        _episode(5, "user", "latest question", "wamid.u3"),
        _episode(6, "assistant", "latest answer", "wamid.a3"),
    ]
    assembled = assemble_ordering_context(
        model_id="gpt-4o-mini",
        system_prompt="You are the ordering agent.",
        current_message="make it two",
        working_memory=None,
        commerce_state=None,
        recent_episodes=episodes,
        summary="",
        long_term_prefs=None,
        token_budget=80,
    )
    transcript = [
        m for m in assembled.messages if m["role"] in ("user", "assistant")
    ]
    # No dangling assistant without a preceding user in transcript (excluding final current user).
    for i, msg in enumerate(transcript[:-1]):
        if msg["role"] == "assistant":
            assert i > 0 and transcript[i - 1]["role"] == "user"


def test_omitted_old_chat_recorded_in_telemetry():
    episodes = [
        _episode(1, "user", "ancient " * 40, "wamid.omit1"),
        _episode(2, "assistant", "reply " * 40, "wamid.omit2"),
        _episode(3, "user", "recent", "wamid.keep1"),
        _episode(4, "assistant", "ok", "wamid.keep2"),
    ]
    assembled = assemble_ordering_context(
        model_id="gpt-4o-mini",
        system_prompt="short",
        current_message="now",
        working_memory=None,
        commerce_state=None,
        recent_episodes=episodes,
        summary="",
        long_term_prefs=None,
        token_budget=55,
    )
    assert assembled.telemetry.omitted_episode_ids
    assert "wamid.omit1" in assembled.telemetry.omitted_episode_ids or any(
        oid in assembled.telemetry.omitted_episode_ids for oid in ("wamid.omit1", "wamid.omit2")
    )


def test_working_memory_included_when_budget_allows():
    wm = WorkingMemorySnapshot(
        tenant_id=uuid.uuid4(),
        conversation_id="ccm:test",
        sequence=1,
        pending_question=None,
        constraints={"budget_kes": 3000},
        active_task="order_meal",
    )
    assembled = assemble_ordering_context(
        model_id="gpt-4o-mini",
        system_prompt="sys",
        current_message="large",
        working_memory=wm,
        commerce_state=None,
        recent_episodes=[],
        summary="",
        long_term_prefs=None,
        token_budget=2000,
    )
    joined = "\n".join(m["content"] for m in assembled.messages)
    assert "3000" in joined or "budget_kes" in joined