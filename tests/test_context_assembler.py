"""Priority context assembler for ordering turns (V2 §4.5.3)."""

import json
import uuid

import pytest

from src.services.commerce_episodic_store import EpisodicEvent
from src.services.commerce_runtime.state import CommerceState
from src.services.commerce_working_memory import (
    PendingQuestion,
    WorkingMemorySnapshot,
)
from src.services.context_assembler import (
    AssembledContext,
    MINIMAL_SAFETY_SYSTEM_STUB,
    assemble_ordering_context,
    ordering_context_fallback,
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
    mini = resolve_ordering_token_budget("gpt-4o-mini", token_budget=None)
    turbo = resolve_ordering_token_budget("gpt-3.5-turbo", token_budget=None)
    unknown = resolve_ordering_token_budget("custom-model", token_budget=None)
    assert mini > 2000
    assert turbo > 2000
    assert unknown >= 256
    assert mini != unknown or mini > 8000


def test_huge_system_prompt_keeps_current_message_and_commerce_state():
    huge = "x" * 20_000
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
        token_budget=600,
    )
    assert isinstance(assembled, AssembledContext)
    assert assembled.telemetry.system_prompt_mode == "safety_stub"
    assert assembled.telemetry.omitted_section.count("system_prompt") >= 1
    roles = [m["role"] for m in assembled.messages]
    assert roles[-1] == "user"
    assert assembled.messages[-1]["content"] == "Add another pilau"
    joined = "\n".join(m["content"] for m in assembled.messages)
    assert "p1" in joined or "Pilau" in joined
    assert huge[:100] not in joined
    assert MINIMAL_SAFETY_SYSTEM_STUB[:20] in joined


def test_long_transcript_does_not_evict_working_memory():
    wm = WorkingMemorySnapshot(
        tenant_id=uuid.uuid4(),
        conversation_id="ccm:test",
        sequence=1,
        pending_question=PendingQuestion(
            field="size", options=["small", "large"], expected_answer="large"
        ),
        constraints={"budget_kes": 3000},
    )
    episodes = []
    for i in range(1, 41):
        episodes.append(_episode(i * 2 - 1, "user", f"noise {i} " * 15, f"wamid.u{i}"))
        episodes.append(_episode(i * 2, "assistant", f"reply {i} " * 15, f"wamid.a{i}"))
    assembled = assemble_ordering_context(
        model_id="gpt-4o-mini",
        system_prompt="sys",
        current_message="large",
        working_memory=wm,
        commerce_state=None,
        recent_episodes=episodes,
        summary="",
        long_term_prefs=None,
        token_budget=400,
    )
    joined = "\n".join(m["content"] for m in assembled.messages)
    assert "pending_question" in joined or "size" in joined
    assert assembled.messages[-1]["content"] == "large"
    assert assembled.telemetry.omitted_episode_ids


def test_duplicate_short_inbound_keeps_both_yes_without_assistant_between():
    """Prior transcript is lone user 'yes' (no assistant reply); new inbound is also 'yes'."""
    episodes = [
        _episode(1, "user", "yes", "wamid.u1"),
    ]
    assembled = assemble_ordering_context(
        model_id="gpt-4o-mini",
        system_prompt="sys",
        current_message="yes",
        working_memory=None,
        commerce_state=None,
        recent_episodes=episodes,
        summary="",
        long_term_prefs=None,
        token_budget=2000,
    )
    yes_user_turns = [
        m for m in assembled.messages if m["role"] == "user" and m["content"] == "yes"
    ]
    assert len(yes_user_turns) >= 2, "current inbound must not collapse into a single yes"
    assert assembled.messages[-1] == {"role": "user", "content": "yes"}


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
    transcript = [m for m in assembled.messages if m["role"] in ("user", "assistant")]
    for i, msg in enumerate(transcript[:-1]):
        if msg["role"] == "assistant":
            assert i > 0 and transcript[i - 1]["role"] == "user"


def test_omitted_old_chat_recorded_in_telemetry_keeps_newest_pair():
    ancient_user_text = "ancient " * 40
    episodes = [
        _episode(1, "user", ancient_user_text, "wamid.omit1"),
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
    omitted = assembled.telemetry.omitted_episode_ids
    assert omitted, "old chat must be omitted under budget pressure"
    assert "wamid.omit1" in omitted
    assert "wamid.omit2" in omitted
    assert "wamid.keep1" not in omitted
    assert "wamid.keep2" not in omitted
    joined = "\n".join(m["content"] for m in assembled.messages)
    assert ancient_user_text.strip() not in joined
    assert ancient_user_text[:32] not in joined
    assert "recent" in joined
    assert "ok" in joined


def test_ordering_context_fallback_keeps_commerce_and_current():
    cart = CommerceState(cart_lines=[{"product_id": "x", "qty": 1}], phase="cart")
    fb = ordering_context_fallback(
        current_message="yes",
        commerce_state=cart,
        telemetry_reason="assembler_error",
    )
    joined = "\n".join(m["content"] for m in fb.messages)
    assert fb.messages[-1]["content"] == "yes"
    assert "x" in joined
    assert "assembler_error" in fb.telemetry.omitted_section