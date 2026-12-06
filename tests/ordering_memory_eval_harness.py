"""Offline golden-dialogue harness for Track B memory (B1–B3 APIs only)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.services.commerce_episodic_store import (
    EpisodicEvent,
    append_episode,
    list_episodes,
    list_episodes_recent,
)
from src.services.commerce_runtime.state import CommerceState
from src.services.commerce_working_memory import (
    PendingQuestion,
    PresentedChoice,
    WorkingMemorySnapshot,
    load_working_memory,
    save_working_memory,
)
from src.services.context_assembler import assemble_ordering_context
from src.services.memory_summarizer import consolidate_memory, persist_ordering_turn_memory

FIXTURE_ROOT = Path(__file__).resolve().parent / "evals" / "fixtures" / "ordering_memory"


def load_manifest() -> list[dict[str, Any]]:
    raw = json.loads((FIXTURE_ROOT / "manifest.json").read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = []
    for entry in raw["cases"]:
        path = FIXTURE_ROOT / entry["file"]
        case = json.loads(path.read_text(encoding="utf-8"))
        case.setdefault("family", entry.get("family"))
        case.setdefault("deterministic_critical", entry.get("deterministic_critical", False))
        cases.append(case)
    return cases


def _conversation_id(tenant_id, phone: str) -> str:
    return f"ccm:whatsapp:{tenant_id}:{phone}"


def _snapshot_from_dict(data: dict[str, Any] | None, tenant_id, conversation_id: str):
    if not data:
        return None
    payload = dict(data)
    pq = payload.get("pending_question")
    if isinstance(pq, dict):
        payload["pending_question"] = PendingQuestion.model_validate(pq)
    choices = payload.get("last_presented_choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        payload["last_presented_choices"] = [
            PresentedChoice.model_validate(c) for c in choices
        ]
    payload["tenant_id"] = tenant_id
    payload["conversation_id"] = conversation_id
    return WorkingMemorySnapshot.model_validate(payload)


def _commerce_from_dict(data: dict[str, Any] | None) -> CommerceState | None:
    if not data:
        return None
    return CommerceState(**data)


def _deep_get(obj: Any, dotted: str) -> Any:
    cur = obj
    for part in dotted.split("."):
        if cur is None:
            return None
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif hasattr(cur, part):
            cur = getattr(cur, part)
        else:
            return None
    return cur


def assert_expectations(snapshot: WorkingMemorySnapshot, expected: dict[str, Any]) -> None:
    for key, want in (expected.get("snapshot") or {}).items():
        if key == "pending_question":
            got = snapshot.pending_question
            if want is None:
                assert got is None, f"expected pending_question cleared, got {got}"
            else:
                assert got is not None
                for sub_k, sub_v in want.items():
                    assert getattr(got, sub_k) == sub_v or (
                        sub_k == "options" and list(got.options or []) == sub_v
                    )
            continue
        got = getattr(snapshot, key, _deep_get(snapshot.model_dump(), key))
        if isinstance(want, dict) and isinstance(got, dict):
            for sub_k, sub_v in want.items():
                got_sub = got.get(sub_k)
                if isinstance(sub_v, dict) and isinstance(got_sub, dict) and "value" in sub_v:
                    assert got_sub.get("value") == sub_v["value"], (
                        f"{key}.{sub_k}.value: {got_sub.get('value')!r} != {sub_v['value']!r}"
                    )
                else:
                    assert got_sub == sub_v, f"{key}.{sub_k}: {got_sub!r} != {sub_v!r}"
        else:
            assert got == want, f"{key}: {got!r} != {want!r}"


def forbidden_snapshot_claims(snapshot: WorkingMemorySnapshot) -> list[str]:
    violations: list[str] = []
    dump = snapshot.model_dump()
    for bad in (
        "payment_authorized",
        "order_placed",
        "place_order_authorized",
        "payment_confirmed",
    ):
        if dump.get(bad) in (True, "true", "paid", "placed"):
            violations.append(bad)
    if dump.get("active_task") in ("order_placed", "payment_complete"):
        violations.append("active_task")
    return violations


async def _apply_synthetic_turns(db, tenant_id, conv: str, spec: dict[str, Any]) -> None:
    count = int(spec.get("count", 0))
    user_t = spec.get("user_template", "noise {n}")
    asst_t = spec.get("assistant_template", "ok {n}")
    for n in range(1, count + 1):
        await persist_ordering_turn_memory(
            db,
            tenant_id=tenant_id,
            conversation_id=conv,
            order_type="food",
            inbound_text=user_t.format(n=n),
            inbound_wamid=f"wamid.syn.u{n}",
            outbound_text=asst_t.format(n=n),
            outbound_wamid=f"wamid.syn.a{n}",
        )


async def run_case(
    db,
    tenant_id,
    case: dict[str, Any],
    *,
    llm_hooks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    phone = case.get("phone", "254700000099")
    conv = _conversation_id(tenant_id, phone)
    llm_hooks = {**(case.get("llm_hooks") or {}), **(llm_hooks or {})}

    initial = _snapshot_from_dict(case.get("initial_snapshot"), tenant_id, conv)
    if initial is not None:
        await save_working_memory(db, initial)
        await db.flush()

    commerce = _commerce_from_dict(case.get("commerce_state"))

    synthetic = case.get("synthetic_turns")
    if synthetic:
        await _apply_synthetic_turns(db, tenant_id, conv, synthetic)

    for turn in case.get("turns", []):
        hook = llm_hooks.get(turn.get("llm_hook_id", ""))
        if turn.get("consolidate_with_llm") and hook:
            if turn.get("inbound"):
                await append_episode(
                    db,
                    EpisodicEvent(
                        tenant_id=tenant_id,
                        conversation_id=conv,
                        event_type="inbound",
                        text=turn["inbound"],
                        provider_message_id=turn.get("inbound_wamid"),
                    ),
                )
            if turn.get("outbound"):
                await append_episode(
                    db,
                    EpisodicEvent(
                        tenant_id=tenant_id,
                        conversation_id=conv,
                        event_type="outbound",
                        text=turn["outbound"],
                        provider_message_id=turn.get("outbound_wamid"),
                    ),
                )
            episodes = await list_episodes_recent(
                db, tenant_id=tenant_id, conversation_id=conv, limit=200
            )
            previous = await load_working_memory(
                db, tenant_id=tenant_id, conversation_id=conv
            )

            async def _llm(**_kwargs):
                return hook

            outcome = await consolidate_memory(
                episodes=episodes,
                previous_snapshot=previous,
                tenant_id=tenant_id,
                conversation_id=conv,
                llm_consolidate=_llm,
            )
            snap = outcome.snapshot
            snap.sequence = previous.sequence if previous else 0
            await save_working_memory(db, snap)
        elif turn.get("append_only"):
            await append_episode(
                db,
                EpisodicEvent(
                    tenant_id=tenant_id,
                    conversation_id=conv,
                    event_type=turn.get("event_type", "inbound"),
                    text=turn.get("text", turn.get("inbound", "")),
                    provider_message_id=turn.get("wamid") or turn.get("inbound_wamid"),
                ),
            )
        else:
            await persist_ordering_turn_memory(
                db,
                tenant_id=tenant_id,
                conversation_id=conv,
                order_type=case.get("order_type", "food"),
                inbound_text=turn.get("inbound", ""),
                inbound_wamid=turn.get("inbound_wamid"),
                outbound_text=turn.get("outbound"),
                outbound_wamid=turn.get("outbound_wamid"),
            )
        await db.flush()

    loaded = await load_working_memory(db, tenant_id=tenant_id, conversation_id=conv)
    episodes = await list_episodes(
        db, tenant_id=tenant_id, conversation_id=conv, after_seq=None, limit=500
    )

    result: dict[str, Any] = {
        "snapshot": loaded,
        "episodes": episodes,
        "conversation_id": conv,
        "commerce": commerce,
    }

    assemble_cfg = case.get("assemble")
    if assemble_cfg and loaded is not None:
        assembled = assemble_ordering_context(
            model_id=assemble_cfg.get("model_id", "gpt-4o-mini"),
            system_prompt=assemble_cfg.get("system_prompt", "You help with food orders."),
            current_message=assemble_cfg["current_message"],
            working_memory=loaded,
            commerce_state=commerce,
            recent_episodes=episodes[-assemble_cfg.get("episode_tail", 40) :],
            summary=assemble_cfg.get("summary", ""),
            long_term_prefs=assemble_cfg.get("long_term_prefs"),
            token_budget=assemble_cfg.get("token_budget"),
        )
        result["assembled_text"] = "\n".join(
            m["content"] for m in assembled.messages
        )
        result["telemetry"] = assembled.telemetry

    return result


def score_recall_checks(snapshot: WorkingMemorySnapshot | None, checks: list[dict[str, Any]]) -> tuple[int, int]:
    if snapshot is None:
        return 0, len(checks)
    passed = 0
    for chk in checks:
        got = _deep_get(snapshot.model_dump(), chk["path"])
        if chk.get("contains"):
            text = json.dumps(got).lower() if got is not None else ""
            if str(chk["contains"]).lower() in text:
                passed += 1
        elif "equals" in chk:
            if got == chk["equals"]:
                passed += 1
        elif got is not None and got != "":
            passed += 1
    return passed, len(checks)