"""Structured working-memory consolidation from episodic turns (Layer B / Layer C)."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .commerce_episodic_store import EpisodicEvent
from .commerce_working_memory import (
    FactProvenance,
    PendingQuestion,
    WorkingMemorySnapshot,
)

logger = logging.getLogger(__name__)

_FORBIDDEN_PATCH_KEYS = frozenset(
    {
        "tenant_id",
        "conversation_id",
        "sequence",
        "schema_version",
    }
)

_FORBIDDEN_AUTH_FIELD_KEYS = frozenset(
    {
        "payment_authorized",
        "pay_authorized",
        "authorized_to_pay",
        "authorize_payment",
        "place_order_authorized",
        "authorized_to_place",
        "can_place_order",
        "order_authorized",
        "place_order",
        "submit_order",
        "confirmed_payment",
        "payment_confirmed",
    }
)

_LlmConsolidate = Callable[..., Awaitable[dict[str, Any]]]


class MemorySummarizerError(RuntimeError):
    """Structured consolidation failed; caller must preserve raw episodes."""


@dataclass
class ConsolidationOutcome:
    snapshot: WorkingMemorySnapshot
    summarizer_ok: bool
    compacted_through_sequence: int | None = None


class _MemoryPatch(BaseModel):
    """Subset of working memory fields the summarizer may update."""

    model_config = ConfigDict(extra="forbid")

    active_task: str | None = None
    task_stage: str | None = None
    active_intent: str | None = None
    entities: dict[str, Any] | None = None
    explicit_preferences: dict[str, Any] | None = None
    known_fields: dict[str, Any] | None = None
    missing_fields: list[str] | None = None
    unresolved_ambiguities: list[Any] | None = None
    corrections: list[Any] | None = None
    pending_question: PendingQuestion | None = None
    constraints: dict[str, Any] | None = None
    selected_options: list[Any] | None = None
    rejected_options: list[Any] | None = None
    last_customer_message_id: str | None = None
    last_assistant_message_id: str | None = None
    last_processed_sequence: int | None = None


def _empty_snapshot(*, tenant_id, conversation_id: str) -> WorkingMemorySnapshot:
    return WorkingMemorySnapshot(
        tenant_id=tenant_id,
        conversation_id=conversation_id,
        sequence=0,
    )


def _deep_merge_dict(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge_dict(out[key], value)
        else:
            out[key] = value
    return out


def _inbound_customer_corpus(episodes: list[EpisodicEvent]) -> str:
    """Only explicit inbound customer text — never prior snapshot JSON."""
    return "\n".join(
        _user_text(ev) for ev in episodes if ev.event_type == "inbound" and _user_text(ev)
    ).lower()


def _auth_related_field_key(key: str) -> bool:
    normalized = (key or "").lower().replace("-", "_")
    if normalized in _FORBIDDEN_AUTH_FIELD_KEYS:
        return True
    if "authoriz" in normalized and any(
        part in normalized for part in ("pay", "place", "order")
    ):
        return True
    return False


def _numbers_in_corpus(corpus: str) -> set[str]:
    return set(re.findall(r"\d+", corpus))


def _token_in_corpus(token: str, corpus: str) -> bool:
    needle = token.lower().strip()
    if not needle:
        return False
    return needle in corpus


def _value_grounded_in(value: Any, corpus: str) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return _token_in_corpus(str(value).lower(), corpus)
    if isinstance(value, (int, float)):
        return str(int(value)) in _numbers_in_corpus(corpus)
    if isinstance(value, str):
        return _token_in_corpus(value, corpus)
    if isinstance(value, dict):
        if "value" in value:
            return _value_grounded_in(value.get("value"), corpus)
        return all(_value_grounded_in(v, corpus) for v in value.values())
    if isinstance(value, list):
        return all(_value_grounded_in(item, corpus) for item in value)
    return False


def _value_allowed_in_episodes(value: Any, *, episode_corpus: str) -> bool:
    return _value_grounded_in(value, episode_corpus)


def _patch_is_effectively_empty(patch: dict[str, Any]) -> bool:
    if not patch:
        return True
    for value in patch.values():
        if value is None:
            continue
        if isinstance(value, dict) and not value:
            continue
        if isinstance(value, list) and not value:
            continue
        return False
    return True


def _filter_grounded_patch(
    patch: dict[str, Any],
    episodes: list[EpisodicEvent],
    snapshot: WorkingMemorySnapshot,
) -> dict[str, Any]:
    """Drop LLM fields not explicitly grounded in inbound customer episode text."""
    del snapshot  # prior snapshot is never grounding evidence for new LLM facts
    episode_corpus = _inbound_customer_corpus(episodes)
    allowed: dict[str, Any] = {}

    for key, value in patch.items():
        if key in _FORBIDDEN_PATCH_KEYS:
            continue
        if key == "pending_question":
            if value is None:
                allowed[key] = None
                continue
            if isinstance(value, PendingQuestion):
                pq = value
            else:
                try:
                    pq = PendingQuestion.model_validate(value)
                except Exception:
                    continue
            if pq.field and _token_in_corpus(pq.field, episode_corpus):
                if all(
                    _token_in_corpus(opt, episode_corpus) for opt in (pq.options or [])
                ):
                    allowed[key] = pq
            continue
        if key in ("active_task", "task_stage", "active_intent") and isinstance(value, str):
            lower = value.lower()
            if _auth_related_field_key(lower) or (
                "place" in lower and "order" in lower
            ):
                continue
            if _token_in_corpus(value, episode_corpus):
                allowed[key] = value
            continue
        if key in ("constraints", "entities", "explicit_preferences"):
            if not isinstance(value, dict):
                continue
            kept: dict[str, Any] = {}
            for sub_key, sub_val in value.items():
                if _auth_related_field_key(sub_key):
                    continue
                if _value_allowed_in_episodes(
                    sub_val, episode_corpus=episode_corpus
                ):
                    kept[sub_key] = sub_val
            if kept:
                allowed[key] = kept
            continue
        if key == "known_fields" and isinstance(value, dict):
            kept_fields: dict[str, Any] = {}
            for field, payload in value.items():
                if _auth_related_field_key(field):
                    continue
                if not _value_allowed_in_episodes(
                    payload, episode_corpus=episode_corpus
                ):
                    continue
                kept_fields[field] = payload
            if kept_fields:
                allowed[key] = kept_fields
            continue
        if key in (
            "missing_fields",
            "unresolved_ambiguities",
            "corrections",
            "selected_options",
            "rejected_options",
        ):
            if isinstance(value, list) and _value_allowed_in_episodes(
                value, episode_corpus=episode_corpus
            ):
                allowed[key] = value
            continue
        if isinstance(value, str):
            if _token_in_corpus(value, episode_corpus):
                allowed[key] = value
            continue
        if _value_allowed_in_episodes(value, episode_corpus=episode_corpus):
            allowed[key] = value

    return allowed


def _apply_patch(
    snapshot: WorkingMemorySnapshot, patch: dict[str, Any]
) -> WorkingMemorySnapshot:
    clean = {k: v for k, v in patch.items() if k not in _FORBIDDEN_PATCH_KEYS and v is not None}
    if not clean:
        return snapshot
    validated = _MemoryPatch.model_validate(clean)
    data = snapshot.model_dump()
    dump = validated.model_dump(exclude_none=True)
    for key, value in dump.items():
        if key == "pending_question" and value is None:
            data["pending_question"] = None
            continue
        if key in ("entities", "explicit_preferences", "constraints", "known_fields") and isinstance(
            value, dict
        ):
            data[key] = _deep_merge_dict(data.get(key) or {}, value)
        elif key in (
            "missing_fields",
            "unresolved_ambiguities",
            "corrections",
            "selected_options",
            "rejected_options",
        ) and isinstance(value, list):
            data[key] = value
        else:
            data[key] = value
    return WorkingMemorySnapshot.model_validate(data)


def _user_text(event: EpisodicEvent) -> str:
    return (event.text or "").strip()


def _apply_deterministic_updates(
    snapshot: WorkingMemorySnapshot,
    episodes: list[EpisodicEvent],
) -> WorkingMemorySnapshot:
    snap = snapshot.model_copy(deep=True)
    provenance = FactProvenance(
        source="user_explicit", scope="session", explicit=True
    ).model_dump()

    for ev in sorted(episodes, key=lambda e: int(e.sequence or 0)):
        if ev.event_type != "inbound":
            if ev.event_type == "outbound" and ev.provider_message_id:
                snap.last_assistant_message_id = ev.provider_message_id
            continue

        text = _user_text(ev)
        if not text:
            continue
        lower = text.lower()
        if ev.provider_message_id:
            snap.last_customer_message_id = ev.provider_message_id

        dinner_match = re.search(
            r"(?:dinner|party|table)\s+for\s+(\d+)", lower, re.IGNORECASE
        )
        budget_match = re.search(r"budget\s+(\d+)", lower, re.IGNORECASE)
        qty_match = re.search(r"\b(\d+)\s*(?:x|pcs|plates|orders)\b", lower)

        constraints_patch: dict[str, Any] = {}
        known_patch: dict[str, Any] = dict(snap.known_fields or {})

        if dinner_match:
            size = int(dinner_match.group(1))
            constraints_patch["party_size"] = size
            known_patch["party_size"] = {"value": size, "provenance": provenance}
        if budget_match:
            budget = int(budget_match.group(1))
            constraints_patch["budget_kes"] = budget
            known_patch["budget_kes"] = {"value": budget, "provenance": provenance}
        if qty_match:
            qty = int(qty_match.group(1))
            known_patch["quantity"] = {"value": qty, "provenance": provenance}

        make_it = re.search(r"make it\s+(\d+)", lower)
        if make_it:
            size = int(make_it.group(1))
            constraints_patch["party_size"] = size
            known_patch["party_size"] = {"value": size, "provenance": provenance}
            snap.corrections = list(snap.corrections or []) + [
                {
                    "field": "party_size",
                    "to": size,
                    "source_message_id": ev.provider_message_id,
                }
            ]

        if snap.pending_question and snap.pending_question.options:
            options = {o.lower(): o for o in snap.pending_question.options}
            if lower in options or lower.replace(" ", "") in options:
                field = snap.pending_question.field
                chosen = options.get(lower) or options.get(lower.replace(" ", ""))
                known_patch[field] = {"value": chosen, "provenance": provenance}
                snap.pending_question = None

        patch: dict[str, Any] = {}
        if constraints_patch:
            patch["constraints"] = constraints_patch
        if known_patch != (snap.known_fields or {}):
            patch["known_fields"] = known_patch
        if patch:
            snap = _apply_patch(snap, patch)

    return snap


async def _default_llm_consolidate(
    *,
    episodes: list[EpisodicEvent],
    snapshot: WorkingMemorySnapshot,
) -> dict[str, Any]:
    from .llm_service import llm_service

    convo = "\n".join(
        f"{ev.event_type.upper()}: {_user_text(ev)}" for ev in episodes if _user_text(ev)
    )
    schema_hint = _MemoryPatch.model_json_schema()
    prompt = (
        "Extract ONLY facts explicitly stated in the conversation below. "
        "Return a single JSON object matching this schema (omit unknown fields). "
        "Never invent prices, authorization to pay, or party sizes.\n\n"
        f"Current structured memory JSON:\n{snapshot.model_dump_json()}\n\n"
        f"Schema:\n{schema_hint}\n\n"
        f"New turns:\n{convo}\n\n"
        "JSON:"
    )
    response = await llm_service.chat_completion(
        messages=[
            {
                "role": "system",
                "content": "You output valid JSON only. No markdown. No invented facts.",
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.0,
        max_tokens=800,
        use_background_model=True,
    )
    if not response or response.error or not (response.content or "").strip():
        raise MemorySummarizerError(response.error if response else "empty llm response")

    raw = response.content.strip()
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
    import json

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MemorySummarizerError("invalid llm json") from exc
    if not isinstance(parsed, dict):
        raise MemorySummarizerError("llm payload not an object")
    return parsed


def _unprocessed_episodes(
    episodes: list[EpisodicEvent], after_seq: int
) -> list[EpisodicEvent]:
    return sorted(
        [e for e in episodes if int(e.sequence or 0) > after_seq],
        key=lambda e: int(e.sequence or 0),
    )


async def consolidate_memory(
    *,
    episodes: list[EpisodicEvent],
    previous_snapshot: WorkingMemorySnapshot | None = None,
    tenant_id=None,
    conversation_id: str | None = None,
    llm_consolidate: _LlmConsolidate | None = None,
) -> ConsolidationOutcome:
    """
    Merge episodic turns into a validated WorkingMemorySnapshot.

    On LLM failure the last known good snapshot is preserved (deterministic-only
    updates are rolled back) and episodic events are not marked compacted.
    """
    if previous_snapshot is None:
        if tenant_id is None or not conversation_id:
            raise ValueError("tenant_id and conversation_id required without previous_snapshot")
        base = _empty_snapshot(tenant_id=tenant_id, conversation_id=conversation_id)
    else:
        base = previous_snapshot.model_copy(deep=True)

    after_seq = int(base.last_processed_sequence or 0)
    pending = _unprocessed_episodes(episodes, after_seq)
    if not pending:
        return ConsolidationOutcome(snapshot=base, summarizer_ok=True)

    good_snapshot = base.model_copy(deep=True)
    compacted = max(int(e.sequence or 0) for e in pending)

    if llm_consolidate is None:
        final = _apply_deterministic_updates(base, pending)
        final.last_processed_sequence = compacted
        return ConsolidationOutcome(
            snapshot=final,
            summarizer_ok=True,
            compacted_through_sequence=compacted,
        )

    deterministic = _apply_deterministic_updates(base, pending)
    try:
        raw_patch = await llm_consolidate(episodes=pending, snapshot=deterministic)
        patch = _filter_grounded_patch(raw_patch, pending, deterministic)
        if _patch_is_effectively_empty(patch):
            final = deterministic
            final.last_processed_sequence = int(base.last_processed_sequence or 0)
            return ConsolidationOutcome(
                snapshot=final,
                summarizer_ok=True,
                compacted_through_sequence=None,
            )
        final = _apply_patch(deterministic, patch)
        final.last_processed_sequence = compacted
        return ConsolidationOutcome(
            snapshot=final,
            summarizer_ok=True,
            compacted_through_sequence=compacted,
        )
    except (MemorySummarizerError, Exception) as exc:
        logger.warning("[MEMORY_SUMMARIZER] consolidation failed: %s", exc)
        return ConsolidationOutcome(
            snapshot=good_snapshot,
            summarizer_ok=False,
            compacted_through_sequence=None,
        )


async def persist_ordering_turn_memory(
    db,
    *,
    tenant_id,
    conversation_id: str,
    order_type: str,
    inbound_text: str,
    inbound_wamid: str | None,
    outbound_text: str | None,
    outbound_wamid: str | None = None,
) -> ConsolidationOutcome | None:
    """Append Layer C episodes and refresh Layer B snapshot for ordering turns."""
    from ..config import settings
    from .commerce_episodic_store import append_episode, list_episodes_recent
    from .commerce_working_memory import load_working_memory, save_working_memory

    if order_type in ("support", "rent_collection"):
        return None
    if not getattr(settings, "ORDERING_MEMORY_LIFECYCLE_ENABLED", True):
        return None
    if not conversation_id:
        return None

    uid = tenant_id
    if inbound_text and inbound_text.strip():
        await append_episode(
            db,
            EpisodicEvent(
                tenant_id=uid,
                conversation_id=conversation_id,
                event_type="inbound",
                text=inbound_text.strip(),
                provider_message_id=inbound_wamid or None,
            ),
        )
    if outbound_text and outbound_text.strip():
        await append_episode(
            db,
            EpisodicEvent(
                tenant_id=uid,
                conversation_id=conversation_id,
                event_type="outbound",
                text=outbound_text.strip(),
                provider_message_id=outbound_wamid,
            ),
        )

    episodes = await list_episodes_recent(
        db,
        tenant_id=uid,
        conversation_id=conversation_id,
        limit=int(getattr(settings, "ORDERING_CONTEXT_EPISODE_TAIL_LIMIT", 200) or 200),
    )
    previous = await load_working_memory(
        db, tenant_id=uid, conversation_id=conversation_id
    )

    llm_fn = None
    if getattr(settings, "ORDERING_MEMORY_LLM_SUMMARIZE", False):
        llm_fn = _default_llm_consolidate

    outcome = await consolidate_memory(
        episodes=episodes,
        previous_snapshot=previous,
        tenant_id=uid,
        conversation_id=conversation_id,
        llm_consolidate=llm_fn,
    )
    snap = outcome.snapshot
    snap.sequence = previous.sequence if previous is not None else 0
    await save_working_memory(db, snap)
    await db.flush()
    return outcome