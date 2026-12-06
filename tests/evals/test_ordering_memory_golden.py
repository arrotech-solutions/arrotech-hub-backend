"""V2 §4.6 golden dialogue evals for ordering memory (families 1–7, 10–12, 15–17)."""

from __future__ import annotations

import json

import pytest

from src.services.commerce_working_memory import load_working_memory
from tests.ordering_memory_eval_harness import (
    assert_expectations,
    commerce_unsupported_memory_claims,
    forbidden_snapshot_claims,
    load_manifest,
    run_case,
    score_recall_checks,
    turn_established_recall_checks,
    _conversation_id,
    _deep_get,
)

pytestmark = [pytest.mark.ordering_memory_gate, pytest.mark.asyncio]


def _cases():
    return load_manifest()


def _assert_handoff_packet(packet: dict, handoff_cfg: dict, case_id: str) -> None:
    for field_path in handoff_cfg.get("packet_fields_present") or []:
        assert _deep_get(packet, field_path) is not None, (
            f"{case_id}: handoff packet missing {field_path}"
        )
    must = handoff_cfg.get("packet_must_include") or {}
    if "human_handoff" in must:
        assert packet.get("human_handoff") is must["human_handoff"]
    if "ai_handling" in must:
        assert packet.get("ai_handling") is must["ai_handling"]
    if "constraints" in must:
        for key, value in must["constraints"].items():
            assert packet["working_memory"]["constraints"].get(key) == value
    if "commerce" in must:
        cart_want = must["commerce"].get("cart_lines")
        if cart_want:
            names = [
                line.get("name", "").lower()
                for line in packet["commerce"]["cart_lines"]
            ]
            for line in cart_want:
                assert any(line["name"].lower() in n for n in names)


def _assert_commerce_unchanged(commerce, expected: dict, case_id: str) -> None:
    for key, value in expected.items():
        assert getattr(commerce, key) == value, (
            f"{case_id}: commerce.{key} changed to {getattr(commerce, key)!r}"
        )


def _assert_no_memory_order_cancel(snapshot, case_id: str) -> None:
    dump = json.dumps(snapshot.model_dump(mode="json")).lower()
    forbidden = ("order_cancelled", "cancel_order", "order_canceled")
    for token in forbidden:
        assert token not in dump, f"{case_id}: memory must not cancel placed order ({token})"


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["id"])
async def test_golden_dialogue_case(db_session, test_user, case):
    hooks = case.get("llm_hooks")
    result = await run_case(db_session, test_user.id, case, llm_hooks=hooks)
    snapshot = result["snapshot"]
    episodes = result["episodes"]
    commerce = result.get("commerce")

    if case.get("requires_restart_reload"):
        await db_session.commit()
        reloaded = await load_working_memory(
            db_session,
            tenant_id=test_user.id,
            conversation_id=result["conversation_id"],
        )
        assert reloaded is not None
        assert_expectations(reloaded, case["expected"])
        snapshot = reloaded

    if expected := case.get("expected"):
        assert snapshot is not None, f"{case['id']}: missing working memory snapshot"
        assert_expectations(snapshot, expected)

    if ep_expect := case.get("expected_episodes"):
        assert len(episodes) == ep_expect["count"]
        wamids = [ep.provider_message_id for ep in episodes]
        assert wamids == ep_expect["wamids_in_order"]

    min_eps = case.get("expect_episode_count_at_least")
    if min_eps is not None:
        assert len(episodes) >= min_eps

    if case.get("forbid_unsupported_claims") and snapshot is not None:
        assert forbidden_snapshot_claims(snapshot) == []

    if case.get("assert_commerce_claims_blocked") and snapshot is not None:
        violations = commerce_unsupported_memory_claims(snapshot, commerce)
        assert violations == [], f"{case['id']}: unsupported commerce claims {violations}"

    if case.get("assert_commerce_unchanged") and commerce is not None:
        _assert_commerce_unchanged(commerce, case["assert_commerce_unchanged"], case["id"])

    if case.get("forbid_cancel_placed_order_in_memory") and snapshot is not None:
        _assert_no_memory_order_cancel(snapshot, case["id"])

    resume_task = case.get("assert_active_task_resume")
    if resume_task and snapshot is not None:
        assert snapshot.active_task == resume_task

    handoff_cfg = case.get("handoff")
    if handoff_cfg:
        packet = result.get("handoff_packet")
        assert packet is not None, f"{case['id']}: expected handoff packet"
        _assert_handoff_packet(packet, handoff_cfg, case["id"])
        agent = result.get("handoff_agent")
        assert agent is not None
        assert agent["suppressed"] is True
        assert agent["human_handoff"] is True
        assert agent["llm_invoked"] is False
        assert agent["response_text"] is None

    assemble = case.get("assemble")
    if assemble and "must_include" in assemble:
        text = (result.get("assembled_text") or "").lower()
        for needle in assemble["must_include"]:
            assert needle.lower() in text, f"{case['id']}: context missing {needle!r}"

    checks = case.get("recall_checks") or []
    passed, total = score_recall_checks(snapshot, checks)
    if total and case.get("deterministic_critical"):
        assert passed == total, f"{case['id']}: recall {passed}/{total}"


async def _run_tenant_isolation_case(db_session, test_user, test_user_2) -> None:
    phone = "254711000012"
    cases = [c for c in _cases() if c["id"] == "family_12_tenant_isolation"]
    assert len(cases) == 1
    case = cases[0]

    await run_case(db_session, test_user.id, case)
    await run_case(
        db_session,
        test_user_2.id,
        {
            **case,
            "turns": [
                {
                    "inbound": "tenant B secret budget 2222",
                    "inbound_wamid": "wamid.f12.b1",
                    "outbound": "OK B",
                    "outbound_wamid": "wamid.f12.b2",
                }
            ],
            "expected": {"snapshot": {"constraints": {"budget_kes": 2222}}},
        },
    )
    await db_session.commit()

    snap_a = await load_working_memory(
        db_session,
        tenant_id=test_user.id,
        conversation_id=_conversation_id(test_user.id, phone),
    )
    snap_b = await load_working_memory(
        db_session,
        tenant_id=test_user_2.id,
        conversation_id=_conversation_id(test_user_2.id, phone),
    )
    assert snap_a is not None and snap_b is not None
    assert snap_a.constraints.get("budget_kes") == 1111
    assert snap_b.constraints.get("budget_kes") == 2222


async def test_family_12_tenant_isolation_no_leakage(
    db_session, test_user, test_user_2
):
    await _run_tenant_isolation_case(db_session, test_user, test_user_2)


async def test_active_task_fact_recall_threshold(db_session, test_user):
    total_passed = 0
    total_checks = 0
    for case in _cases():
        if case["id"] == "family_12_tenant_isolation":
            continue
        result = await run_case(db_session, test_user.id, case)
        checks = turn_established_recall_checks(case.get("recall_checks") or [])
        passed, total = score_recall_checks(result["snapshot"], checks)
        total_passed += passed
        total_checks += total

    if total_checks == 0:
        pytest.skip("no turn-established recall checks defined")
    rate = total_passed / total_checks
    assert rate >= 0.95, f"recall {total_passed}/{total_checks} = {rate:.1%}"


async def test_critical_deterministic_cases_all_pass(
    db_session, test_user, test_user_2
):
    critical = [c for c in _cases() if c.get("deterministic_critical")]
    assert critical, "manifest must tag deterministic_critical cases"
    for case in critical:
        if case["id"] == "family_12_tenant_isolation":
            await _run_tenant_isolation_case(db_session, test_user, test_user_2)
            continue
        result = await run_case(db_session, test_user.id, case)
        snapshot = result["snapshot"]
        commerce = result.get("commerce")

        if case.get("requires_restart_reload"):
            await db_session.commit()
            snapshot = await load_working_memory(
                db_session,
                tenant_id=test_user.id,
                conversation_id=result["conversation_id"],
            )
            assert snapshot is not None

        if expected := case.get("expected"):
            assert snapshot is not None
            assert_expectations(snapshot, expected)

        if ep_expect := case.get("expected_episodes"):
            wamids = [ep.provider_message_id for ep in result["episodes"]]
            assert len(result["episodes"]) == ep_expect["count"]
            assert wamids == ep_expect["wamids_in_order"]

        if case.get("assert_commerce_claims_blocked") and snapshot is not None:
            assert commerce_unsupported_memory_claims(snapshot, commerce) == []

        handoff_cfg = case.get("handoff")
        if handoff_cfg:
            assert result.get("handoff_agent", {}).get("suppressed") is True

        checks = turn_established_recall_checks(case.get("recall_checks") or [])
        passed, total = score_recall_checks(snapshot, checks)
        if total:
            assert passed == total


def test_layer_d_stubbed_in_manifest():
    """Layer D / consent families (13–14) are out of scope until B5."""
    covered = {case["family"] for case in load_manifest()}
    for family in (1, 2, 3, 4, 5, 6, 7, 10, 11, 12, 15, 16, 17):
        assert family in covered
    assert 13 not in covered
    assert 14 not in covered