"""Budgeted, priority-ordered LLM context for WhatsApp ordering (V2 §4.5.3)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from .commerce_episodic_store import EpisodicEvent
from .commerce_runtime.state import CommerceState
from .commerce_working_memory import WorkingMemorySnapshot
from .conversation_context_manager import _estimate_tokens

logger = logging.getLogger(__name__)

# Reserve output/tool headroom; fraction of model window used for prompt assembly.
_DEFAULT_SAFETY_MARGIN = 0.85

_MODEL_INPUT_BUDGETS: dict[str, int] = {
    "gpt-4o": 120_000,
    "gpt-4o-mini": 120_000,
    "gpt-4.1": 120_000,
    "gpt-4.1-mini": 120_000,
}

_SECTION_ORDER_PROTECTED = (
    "current_message",
    "commerce_state",
    "working_memory",
    "system_prompt",
    "long_term_prefs",
    "summary",
    "transcript",
)

_SECTION_TRIM_ORDER = (
    "transcript",
    "summary",
    "long_term_prefs",
    "working_memory",
    "system_prompt",
)


@dataclass
class AssembledContextTelemetry:
    section_token_estimates: dict[str, int] = field(default_factory=dict)
    omitted_episode_ids: list[str] = field(default_factory=list)
    omitted_section: list[str] = field(default_factory=list)
    token_budget: int = 0
    token_used: int = 0


@dataclass
class AssembledContext:
    messages: list[dict[str, str]]
    telemetry: AssembledContextTelemetry


def resolve_ordering_token_budget(
    model_id: str,
    *,
    token_budget: int | None = None,
    safety_margin: float | None = None,
) -> int:
    if token_budget is not None and token_budget > 0:
        return int(token_budget)
    margin = safety_margin
    if margin is None:
        try:
            from ..config import settings

            margin = float(getattr(settings, "ORDERING_CONTEXT_TOKEN_SAFETY_MARGIN", _DEFAULT_SAFETY_MARGIN))
            explicit = getattr(settings, "ORDERING_CONTEXT_TOKEN_BUDGET", None)
            if explicit:
                return max(256, int(explicit * margin))
        except Exception:
            margin = _DEFAULT_SAFETY_MARGIN
    key = (model_id or "").strip().lower()
    base = _MODEL_INPUT_BUDGETS.get(key, 8_000)
    try:
        from ..config import settings

        base = int(getattr(settings, "ORDERING_CONTEXT_TOKEN_BUDGET", base) or base)
    except Exception:
        pass
    return max(256, int(base * (margin or _DEFAULT_SAFETY_MARGIN)))


def _episode_role(event: EpisodicEvent) -> str | None:
    kind = (event.event_type or "").lower()
    if kind in ("inbound", "customer", "user"):
        return "user"
    if kind in ("outbound", "assistant"):
        return "assistant"
    return None


def _commerce_section(state: CommerceState | dict[str, Any] | None) -> str:
    if state is None:
        return ""
    if isinstance(state, CommerceState):
        payload = {
            "cart_lines": state.cart_lines,
            "fulfillment_method": state.fulfillment_method,
            "checkout_fields": state.checkout_fields,
            "order_id": state.order_id,
            "payment_status": state.payment_status,
            "phase": state.phase,
        }
    else:
        payload = dict(state)
    if not any(payload.get(k) for k in ("cart_lines", "order_id", "phase")):
        if not payload.get("cart_lines"):
            return ""
    return (
        "Authoritative commerce state (Layer A — source of truth for cart/order/payment):\n"
        + json.dumps(payload, default=str, ensure_ascii=False)
    )


def _working_memory_section(snapshot: WorkingMemorySnapshot | None) -> str:
    if snapshot is None:
        return ""
    payload = snapshot.model_dump(
        mode="json",
        exclude={"tenant_id", "conversation_id", "sequence"},
        exclude_none=True,
    )
    if not payload:
        return ""
    return (
        "Structured working memory (Layer B — session task state, not commerce truth):\n"
        + json.dumps(payload, default=str, ensure_ascii=False)
    )


def _long_term_section(prefs: dict[str, Any] | None) -> str:
    if not prefs:
        return ""
    return (
        "Consented long-term customer preferences (Layer D):\n"
        + json.dumps(prefs, default=str, ensure_ascii=False)
    )


def _summary_section(summary: str | None) -> str:
    text = (summary or "").strip()
    if not text:
        return ""
    return f"Conversation summary (may be incomplete):\n{text}"


def _transcript_messages(
    episodes: list[EpisodicEvent],
) -> list[tuple[EpisodicEvent, dict[str, str]]]:
    out: list[tuple[EpisodicEvent, dict[str, str]]] = []
    for ev in sorted(episodes, key=lambda e: int(e.sequence or 0)):
        role = _episode_role(ev)
        text = (ev.text or "").strip()
        if not role or not text:
            continue
        out.append((ev, {"role": role, "content": text}))
    return out


def _group_turn_pairs(
    items: list[tuple[EpisodicEvent, dict[str, str]]],
) -> list[list[tuple[EpisodicEvent, dict[str, str]]]]:
    """Group transcript items into user→assistant turn pairs (FIFO)."""
    pairs: list[list[tuple[EpisodicEvent, dict[str, str]]]] = []
    current: list[tuple[EpisodicEvent, dict[str, str]]] = []
    expect_user = True
    for item in items:
        role = item[1]["role"]
        if expect_user:
            if role != "user":
                continue
            current = [item]
            expect_user = False
        elif role == "assistant":
            current.append(item)
            pairs.append(current)
            current = []
            expect_user = True
        else:
            if current:
                pairs.append(current)
            current = [item]
            expect_user = False
    if current:
        pairs.append(current)
    return pairs


def assemble_ordering_context(
    *,
    model_id: str,
    system_prompt: str,
    current_message: str,
    working_memory: WorkingMemorySnapshot | None,
    commerce_state: CommerceState | dict[str, Any] | None,
    recent_episodes: list[EpisodicEvent],
    summary: str | None,
    long_term_prefs: dict[str, Any] | None,
    token_budget: int | None = None,
) -> AssembledContext:
    """Build chat messages by priority; never drop current_message or Layer A commerce."""
    budget = resolve_ordering_token_budget(model_id, token_budget=token_budget)
    telemetry = AssembledContextTelemetry(token_budget=budget)

    sections: dict[str, Any] = {
        "system_prompt": (system_prompt or "").strip(),
        "commerce_state": _commerce_section(commerce_state),
        "working_memory": _working_memory_section(working_memory),
        "long_term_prefs": _long_term_section(long_term_prefs),
        "summary": _summary_section(summary),
        "current_message": (current_message or "").strip(),
    }

    transcript_items = _transcript_messages(recent_episodes)
    turn_pairs = _group_turn_pairs(transcript_items)

    for name, content in sections.items():
        if content:
            telemetry.section_token_estimates[name] = _estimate_tokens(content)

    protected_cost = sum(
        telemetry.section_token_estimates.get(n, 0)
        for n in ("current_message", "commerce_state")
    )
    remaining = budget - protected_cost

    included_pairs: list[list[tuple[EpisodicEvent, dict[str, str]]]] = []
    transcript_tokens = 0
    omitted_ids: list[str] = []

    if turn_pairs and remaining > 0:
        for pair in reversed(turn_pairs):
            pair_tokens = sum(_estimate_tokens(m["content"]) for _, m in pair)
            if transcript_tokens + pair_tokens <= remaining:
                included_pairs.insert(0, pair)
                transcript_tokens += pair_tokens
            else:
                for ev, _ in pair:
                    wamid = ev.provider_message_id
                    if wamid:
                        omitted_ids.append(wamid)
                    else:
                        omitted_ids.append(f"seq:{ev.sequence}")

    if included_pairs:
        telemetry.section_token_estimates["transcript"] = transcript_tokens
    remaining -= transcript_tokens

    optional_blocks: list[tuple[str, str]] = []
    for key in ("working_memory", "system_prompt", "long_term_prefs", "summary"):
        text = sections.get(key) or ""
        if text:
            optional_blocks.append((key, text))

    included_optional: dict[str, str] = {}
    for key, text in optional_blocks:
        cost = _estimate_tokens(text)
        if cost <= remaining:
            included_optional[key] = text
            remaining -= cost
            telemetry.section_token_estimates[key] = cost
        else:
            telemetry.omitted_section.append(key)

    # If still over budget on system_prompt only, hard-trim system tail (never commerce/current).
    sys_text = included_optional.get("system_prompt") or ""
    if sys_text and remaining < 0:
        trim_to = max(0, _estimate_tokens(sys_text) + remaining)
        if trim_to < _estimate_tokens(sys_text):
            chars = max(80, trim_to * 4)
            included_optional["system_prompt"] = sys_text[:chars] + "\n…[system prompt truncated]"
            telemetry.omitted_section.append("system_prompt_tail")

    messages: list[dict[str, str]] = []
    if included_optional.get("system_prompt"):
        messages.append({"role": "system", "content": included_optional["system_prompt"]})
    elif sections["system_prompt"]:
        messages.append({"role": "system", "content": sections["system_prompt"][: max(80, budget * 2)]})

    for key in ("commerce_state", "working_memory", "long_term_prefs", "summary"):
        block = included_optional.get(key) or (
            sections[key] if key in ("commerce_state",) and sections.get(key) else ""
        )
        if key == "commerce_state" and sections.get("commerce_state"):
            block = sections["commerce_state"]
        if block:
            messages.append({"role": "system", "content": block})

    for pair in included_pairs:
        for _, msg in pair:
            messages.append(msg)

    if sections["current_message"]:
        if not messages or messages[-1].get("content") != sections["current_message"]:
            messages.append({"role": "user", "content": sections["current_message"]})

    telemetry.omitted_episode_ids = omitted_ids
    telemetry.token_used = sum(_estimate_tokens(m.get("content", "")) for m in messages)

    if omitted_ids:
        logger.debug(
            "[CONTEXT_ASSEMBLER] omitted %d episode(s), budget=%s used=%s",
            len(omitted_ids),
            budget,
            telemetry.token_used,
        )

    return AssembledContext(messages=messages, telemetry=telemetry)