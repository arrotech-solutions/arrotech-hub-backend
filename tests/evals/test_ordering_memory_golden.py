"""V2 §4.6 golden dialogue evals for ordering memory (families 1–7, 10–12, 15–17)."""

from __future__ import annotations

import pytest

from src.services.commerce_working_memory import load_working_memory, save_working_memory
from tests.ordering_memory_eval_harness import (
    assert_expectations,
    forbidden_snapshot_claims,
    load_manifest,
    run_case,
    score_recall_checks,
    _conversation_id,
)

pytestmark = [pytest.mark.ordering_memory_gate, pytest.mark.asyncio]


def _cases():
    return load_manifest()


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["id"])
async def test_golden_dialogue_case(db_session, test_user, case):
    hooks = case.get("llm_hooks")
    result = await run_case(db_session, test_user.id, case, llm_hooks=hooks)
    snapshot = result["snapshot"]
    episodes = result["episodes"]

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

    assemble = case.get("assemble")
    if assemble and "must_include" in assemble:
        text = (result.get("assembled_text") or "").lower()
        for needle in assemble["must_include"]:
            assert needle.lower() in text, f"{case['id']}: context missing {needle!r}"

    checks = case.get("recall_checks") or []
    passed, total = score_recall_checks(snapshot, checks)
    if total and case.get("deterministic_critical"):
        assert passed == total, f"{case['id']}: recall {passed}/{total}"


async def test_family_12_tenant_isolation_no_leakage(
    db_session, test_user, test_user_2
):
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


async def test_active_task_fact_recall_threshold(db_session, test_user):
    total_passed = 0
    total_checks = 0
    for case in _cases():
        if case["id"] == "family_12_tenant_isolation":
            continue
        result = await run_case(db_session, test_user.id, case)
        passed, total = score_recall_checks(
            result["snapshot"], case.get("recall_checks") or []
        )
        total_passed += passed
        total_checks += total

    if total_checks == 0:
        pytest.skip("no recall checks defined")
    rate = total_passed / total_checks
    assert rate >= 0.95, f"recall {total_passed}/{total_checks} = {rate:.1%}"


async def test_critical_deterministic_cases_all_pass(db_session, test_user):
    critical = [c for c in _cases() if c.get("deterministic_critical")]
    assert critical, "manifest must tag deterministic_critical cases"
    for case in critical:
        if case["id"] == "family_12_tenant_isolation":
            continue
        result = await run_case(db_session, test_user.id, case)
        snapshot = result["snapshot"]
        if expected := case.get("expected"):
            assert snapshot is not None
            assert_expectations(snapshot, expected)
        if ep_expect := case.get("expected_episodes"):
            wamids = [ep.provider_message_id for ep in result["episodes"]]
            assert len(result["episodes"]) == ep_expect["count"]
            assert wamids == ep_expect["wamids_in_order"]
        if case.get("forbid_unsupported_claims") and snapshot:
            assert forbidden_snapshot_claims(snapshot) == []
        checks = case.get("recall_checks") or []
        passed, total = score_recall_checks(snapshot, checks)
        if total:
            assert passed == total


def test_layer_d_stubbed_in_manifest():
    """Layer D / consent families (13–14) are out of scope until B5."""
    covered = {case["family"] for case in load_manifest()}
    for family in (1, 2, 3, 4, 5, 6, 7, 10, 11, 12, 15, 17):
        assert family in covered
    assert 13 not in covered
    assert 14 not in covered