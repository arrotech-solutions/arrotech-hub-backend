"""Budgeted, priority-ordered LLM context for WhatsApp ordering (V2 §4.5.3)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Literal

from .commerce_episodic_store import EpisodicEvent
from .commerce_runtime.state import CommerceState
from .commerce_working_memory import WorkingMemorySnapshot
from .conversation_context_manager import _estimate_tokens

logger = logging.getLogger(__name__)

_DEFAULT_SAFETY_MARGIN = 0.85
_RECENT_TURN_PAIR_LIMIT = 12

MINIMAL_SAFETY_SYSTEM_STUB = (
    "You are a WhatsApp ordering assistant. "
    "Treat authoritative commerce state as the source of truth for cart, order, and payment. "
    "Be accurate and concise."
)

_MODEL_INPUT_BUDGETS: dict[str, int] = {
    "gpt-4o": 120_000,
    "gpt-4o-mini": 120_000,
    "gpt-4.1": 120_000,
    "gpt-4.1-mini": 120_000,
    "gpt-4-turbo": 120_000,
    "gpt-3.5-turbo": 16_000,
}

# Trim lowest-priority first when over budget (V2 §4.5.3).
_TRIM_ORDER = (
    "long_term_prefs",
    "older_turn_pairs",
    "recent_turn_pairs",
    "summary",
    "working_memory",
)


@dataclass
class AssembledContextTelemetry:
    section_token_estimates: dict[str, int] = field(default_factory=dict)
    omitted_episode_ids: list[str] = field(default_factory=list)
    omitted_section: list[str] = field(default_factory=list)
    token_budget: int = 0
    token_used: int = 0
    system_prompt_mode: Literal["full", "safety_stub", "none"] = "none"


@dataclass
class AssembledContext:
    messages: list[dict[str, str]]
    telemetry: AssembledContextTelemetry


def resolve_ordering_model_id() -> str:
    try:
        from ..config import settings

        return (
            getattr(settings, "ORDERING_AGENT_MODEL", None)
            or getattr(settings, "OPENAI_BACKGROUND_MODEL", None)
            or "gpt-4o-mini"
        )
    except Exception:
        return "gpt-4o-mini"


def resolve_ordering_token_budget(
    model_id: str,
    *,
    token_budget: int | None = None,
    safety_margin: float | None = None,
) -> int:
    if token_budget is not None and token_budget > 0:
        return int(token_budget)
    try:
        from ..config import settings

        margin = float(
            safety_margin
            if safety_margin is not None
            else getattr(settings, "ORDERING_CONTEXT_TOKEN_SAFETY_MARGIN", _DEFAULT_SAFETY_MARGIN)
        )
    except Exception:
        margin = safety_margin or _DEFAULT_SAFETY_MARGIN

    key = (model_id or "").strip().lower()
    if key in _MODEL_INPUT_BUDGETS:
        base = _MODEL_INPUT_BUDGETS[key]
    else:
        try:
            from ..config import settings

            per_model = getattr(settings, "ORDERING_CONTEXT_MODEL_BUDGETS", None) or {}
            if isinstance(per_model, dict) and key and key in per_model:
                base = int(per_model[key])
            else:
                base = int(getattr(settings, "ORDERING_CONTEXT_TOKEN_BUDGET", 8_000))
        except Exception:
            base = 8_000
    return max(256, int(base * margin))


def ordering_context_fallback(
    *,
    current_message: str,
    commerce_state: CommerceState | dict[str, Any] | None,
    telemetry_reason: str = "assembler_error",
) -> AssembledContext:
    """Minimal safe context: stub system + commerce + current inbound (never empty commerce drop)."""
    telemetry = AssembledContextTelemetry(system_prompt_mode="safety_stub")
    telemetry.omitted_section.append(telemetry_reason)
    messages: list[dict[str, str]] = [
        {"role": "system", "content": MINIMAL_SAFETY_SYSTEM_STUB},
    ]
    commerce_block = _commerce_section(commerce_state)
    if commerce_block:
        messages.append({"role": "system", "content": commerce_block})
        telemetry.section_token_estimates["commerce_state"] = _estimate_tokens(commerce_block)
    cur = (current_message or "").strip()
    if cur:
        messages.append({"role": "user", "content": cur})
        telemetry.section_token_estimates["current_message"] = _estimate_tokens(cur)
    telemetry.token_used = sum(_estimate_tokens(m.get("content", "")) for m in messages)
    return AssembledContext(messages=messages, telemetry=telemetry)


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


def _pair_tokens(pair: list[tuple[EpisodicEvent, dict[str, str]]]) -> int:
    return sum(_estimate_tokens(m["content"]) for _, m in pair)


def _episode_ref(ev: EpisodicEvent) -> str:
    return ev.provider_message_id or f"seq:{ev.sequence}"


def _split_pairs(
    all_pairs: list[list[tuple[EpisodicEvent, dict[str, str]]]],
    *,
    recent_limit: int = _RECENT_TURN_PAIR_LIMIT,
) -> tuple[list, list]:
    if len(all_pairs) <= recent_limit:
        return [], list(all_pairs)
    older = all_pairs[: -recent_limit]
    recent = all_pairs[-recent_limit:]
    return older, recent


def _pack_turn_pairs(
    pairs: list[list[tuple[EpisodicEvent, dict[str, str]]]],
    *,
    remaining: int,
    newest_first: bool,
) -> tuple[list[list], list[str], int]:
    chosen: list[list] = []
    omitted: list[str] = []
    used = 0
    order = reversed(pairs) if newest_first else pairs
    for pair in order:
        cost = _pair_tokens(pair)
        if cost <= remaining:
            chosen.append(pair)
            remaining -= cost
            used += cost
    if newest_first:
        chosen.reverse()
    included_set = {id(p) for p in chosen}
    for pair in pairs:
        if id(pair) not in included_set:
            for ev, _ in pair:
                omitted.append(_episode_ref(ev))
    return chosen, omitted, used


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
    recent_turn_pair_limit: int = _RECENT_TURN_PAIR_LIMIT,
) -> AssembledContext:
    """Build chat messages; pack budget in V2 §4.5.3 priority order (never drop current/commerce)."""
    budget = resolve_ordering_token_budget(model_id, token_budget=token_budget)
    telemetry = AssembledContextTelemetry(token_budget=budget)

    sys_raw = (system_prompt or "").strip()
    commerce_raw = _commerce_section(commerce_state)
    working_raw = _working_memory_section(working_memory)
    summary_raw = _summary_section(summary)
    long_term_raw = _long_term_section(long_term_prefs)
    current_raw = (current_message or "").strip()

    transcript_items = _transcript_messages(recent_episodes)
    all_pairs = _group_turn_pairs(transcript_items)
    older_pairs, recent_pairs = _split_pairs(
        all_pairs, recent_limit=max(1, recent_turn_pair_limit)
    )

    included: dict[str, str | list] = {
        "system_prompt": "",
        "commerce_state": commerce_raw if commerce_raw else "",
        "working_memory": working_raw if working_raw else "",
        "summary": summary_raw if summary_raw else "",
        "long_term_prefs": long_term_raw if long_term_raw else "",
        "current_message": current_raw,
        "recent_turn_pairs": [],
        "older_turn_pairs": [],
    }

    remaining = budget

    # 1) System/developer policy — full or documented safety stub (no inconsistent truncation).
    sys_tokens = _estimate_tokens(sys_raw) if sys_raw else 0
    stub_tokens = _estimate_tokens(MINIMAL_SAFETY_SYSTEM_STUB)
    if sys_raw and sys_tokens <= remaining:
        included["system_prompt"] = sys_raw
        telemetry.system_prompt_mode = "full"
        telemetry.section_token_estimates["system_prompt"] = sys_tokens
        remaining -= sys_tokens
    else:
        included["system_prompt"] = MINIMAL_SAFETY_SYSTEM_STUB
        telemetry.system_prompt_mode = "safety_stub"
        telemetry.section_token_estimates["system_prompt"] = stub_tokens
        if sys_raw:
            telemetry.omitted_section.append("system_prompt")
        remaining -= stub_tokens

    # 2–3) Current inbound + Layer A commerce — reserved; never dropped for transcript.
    current_tokens = _estimate_tokens(current_raw) if current_raw else 0
    commerce_tokens = _estimate_tokens(commerce_raw) if commerce_raw else 0
    if current_raw:
        telemetry.section_token_estimates["current_message"] = current_tokens
        remaining -= current_tokens
    if commerce_raw:
        telemetry.section_token_estimates["commerce_state"] = commerce_tokens
        remaining -= commerce_tokens

    # 4) Working memory — pack before any transcript (long chat must not evict pending_question).
    working_tokens = _estimate_tokens(working_raw) if working_raw else 0
    if working_raw:
        if working_tokens <= remaining or remaining < 0:
            telemetry.section_token_estimates["working_memory"] = working_tokens
            remaining -= working_tokens
        else:
            telemetry.section_token_estimates["working_memory"] = working_tokens
            remaining -= working_tokens

    # 5) Summary
    summary_tokens = _estimate_tokens(summary_raw) if summary_raw else 0
    if summary_raw and summary_tokens <= remaining:
        telemetry.section_token_estimates["summary"] = summary_tokens
        remaining -= summary_tokens
    elif summary_raw:
        included["summary"] = ""
        telemetry.omitted_section.append("summary")

    # 6) Recent complete turn pairs (newest-first packing)
    recent_chosen, recent_omitted, recent_used = _pack_turn_pairs(
        recent_pairs, remaining=remaining, newest_first=True
    )
    included["recent_turn_pairs"] = recent_chosen
    if recent_chosen:
        telemetry.section_token_estimates["recent_turn_pairs"] = recent_used
    remaining -= recent_used
    telemetry.omitted_episode_ids.extend(recent_omitted)

    # 7) Older retrieved episodes / turn pairs
    older_chosen, older_omitted, older_used = _pack_turn_pairs(
        older_pairs, remaining=remaining, newest_first=True
    )
    included["older_turn_pairs"] = older_chosen
    if older_chosen:
        telemetry.section_token_estimates["older_turn_pairs"] = older_used
    remaining -= older_used
    telemetry.omitted_episode_ids.extend(older_omitted)

    # 8) Long-term prefs — lowest priority
    lt_tokens = _estimate_tokens(long_term_raw) if long_term_raw else 0
    if long_term_raw and lt_tokens <= remaining:
        telemetry.section_token_estimates["long_term_prefs"] = lt_tokens
        remaining -= lt_tokens
    elif long_term_raw:
        included["long_term_prefs"] = ""
        telemetry.omitted_section.append("long_term_prefs")

    messages: list[dict[str, str]] = []
    if included["system_prompt"]:
        messages.append({"role": "system", "content": str(included["system_prompt"])})

    for key in ("commerce_state", "working_memory", "summary", "long_term_prefs"):
        block = included.get(key) or ""
        if block:
            messages.append({"role": "system", "content": str(block)})

    for pair in included["older_turn_pairs"]:
        for _, msg in pair:
            messages.append(msg)
    for pair in included["recent_turn_pairs"]:
        for _, msg in pair:
            messages.append(msg)

    if current_raw:
        messages.append({"role": "user", "content": current_raw})

    telemetry.token_used = sum(_estimate_tokens(m.get("content", "")) for m in messages)

    if telemetry.omitted_episode_ids:
        logger.debug(
            "[CONTEXT_ASSEMBLER] omitted %d episode(s), budget=%s used=%s",
            len(telemetry.omitted_episode_ids),
            budget,
            telemetry.token_used,
        )

    return AssembledContext(messages=messages, telemetry=telemetry)