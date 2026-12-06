# Track C — Brain & Commerce Rails Hardening

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans.

**Goal:** Live ordering uses a configured primary OpenAI Responses API path (not accidental `use_background_model`); tools stay thin and CommerceRuntime-backed; place/pay/receipt/returns invariants stay proven.

**Architecture:** Responses adapter behind `LLMService`; router for primary vs escalation vs auxiliary; ordering tool loop preserves `call_id`s; existing pay-after-YES and STK RLS behaviors preserved and regression-tested.

**Tech Stack:** OpenAI Python SDK (upgrade deliberately), `llm_service.py`, `commerce_runtime`, Daraja STK services, pytest.

**Spec:** Design Track C + V2 §4.1–4.4, §7  
**Master:** `2026-11-28-whatsapp-ordering-go-live-master.md`

## Global Constraints

Inherit master. Ask partner before changing model IDs if V2 names unavailable. Do not break non-WhatsApp Hub LLM callers. Never mark paid from LLM/customer assertion.

## Review Focus

- Ordering turn with `use_background_model` removed on primary path → primary model config used.
- Malformed tool args → rejected; no place.
- YES outside `awaiting_yes` → no place.
- Double YES → one order.
- STK success → Hub paid with tenant context; receipt fail → retryable.

## File map

| File | Responsibility |
|------|----------------|
| `src/services/llm_service.py` | Responses API adapter + compatibility |
| `src/services/llm_model_router.py` (create) | Primary / escalation / auxiliary |
| `src/config.py`, `.env.production.template` | Model env knobs (placeholders only) |
| `src/services/conversational_agent_service.py` | Ordering tool loop on Responses path |
| `src/services/commerce_runtime/*` | Harden command auth/idempotency as needed |
| `src/services/order_stk_payment_service.py` | Regress pay/receipt |
| Tests: `tests/test_llm_responses_adapter.py`, `tests/test_ordering_model_routing.py`, existing rails/STK tests |

---

### Task C1: Responses API adapter behind LLMService

**Files:**
- Modify: `requirements.txt` (pin SDK deliberately), `llm_service.py`
- Test: `tests/test_llm_responses_adapter.py`

**Interfaces:**
- Produces:
  - `async def responses_tool_turn(*, model, input_items, tools, reasoning_effort, ...) -> LLMResponsesTurn`
  - `LLMResponsesTurn` exposes assistant text, `function_calls: list[{call_id, name, arguments}]`, refusal/incomplete flags, usage
  - Legacy `chat_completion` remains for non-ordering callers

- [ ] **Step 1: Failing test** — mock Responses payload with two function calls; adapter returns both `call_id`s; tool output round-trip shape documented in test

- [ ] **Step 2–4: Implement adapter + PASS**

- [ ] **Step 5: Commit** `feat(llm): OpenAI Responses API adapter`

---

### Task C2: Model routing + stop background-model on live ordering

**Files:**
- Create: `llm_model_router.py`
- Modify: `config.py`, `.env.production.template`, ordering call sites in `conversational_agent_service.py` (today `use_background_model=True` ~2786, ~4186 — verify all ordering sites)
- Test: `tests/test_ordering_model_routing.py`

**Interfaces:**
- `select_ordering_model(turn_signals) -> ModelRoute(model_id, reasoning_effort, is_escalation)`
- Config keys per V2 suggested env names; values verified at implement time
- Ordering customer turns: primary route, **not** `use_background_model=True`

- [ ] **Step 1: Failing tests** — default browse/cart turn selects primary; escalation only when signals say so; ordering execute does not pass `use_background_model=True`

- [ ] **Step 2–4: Implement + PASS**

- [ ] **Step 5: Commit** `feat(llm): ordering model router and primary path`

---

### Task C3: Ordering tool loop on Responses + CommerceRuntime-only mutations

**Files:**
- Modify: ordering tool-call loop in `conversational_agent_service.py` / `commerce_runtime/agent_wiring.py`
- Test: extend `tests/test_commerce_rails_agent_wiring.py`, `tests/test_commerce_rails_journeys.py`

**Interfaces:**
- Each tool result submitted as `function_call_output` with exact `call_id`
- Mutating tools map only to CommerceRuntime/payment services; unknown tools rejected
- Bound tool loops; identical repeated calls aborted safely

- [ ] **Step 1: Failing journey** — add→confirm→YES places once via runtime; hostile double tool place prevented by idempotency

- [ ] **Step 2–4: Implement + PASS**

- [ ] **Step 5: Commit** `feat(agent): Responses tool loop on commerce rails`

---

### Task C4: Pay / receipt / returns regression lock

**Files:**
- Tests extending STK RLS, pay-after-YES, receipt retry, returns/refund idempotency
- Fix only if regressions found — do not redesign payment

**Interfaces:**
- Preserve: no STK on YES; pay choice first; `mark_order_paid` + `set_tenant_context`; `payment_notified` only after send success

- [ ] **Step 1: Ensure failing-first if any gap vs V2 §7.3–7.4**

- [ ] **Step 2–4: Close gaps + PASS focused suite**

- [ ] **Step 5: Commit** `test(payments): lock pay-after-YES receipt and returns invariants`
