# Track F — Merchant Go Live & Ops

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans.

**Goal:** Restaurant owner completes guided Hub setup through a safe test order and honest Go Live checklist; pause/resume; ops and definition-backed analytics from durable events.

**Architecture:** Extend existing WhatsApp Dashboard / Catalog / Orders / Policy / Returns / Conversations. Backend readiness aggregator; test mode that blocks real STK; metrics from DB events not LLM claims.

**Tech Stack:** React Hub, existing API client patterns, FastAPI readiness endpoints, pytest + frontend tests.

**Spec:** Design Track F + V2 §10, §13 (ops metrics)  
**Master:** `2026-11-28-whatsapp-ordering-go-live-master.md`  
**Depends on:** readiness signals from Tracks C–E.

## Global Constraints

Inherit master. No fake green checks. Test mode must not send real STK or live customer messages. Preserve Hub design tokens / responsive patterns.

## Review Focus

- Missing M-Pesa live config → Go Live blocked with actionable reason.
- Test order path → labeled test; no Daraja live call.
- Pause agent → AI silent until resume.
- Analytics “orders confirmed” counts Hub rows, not tool claims.
- Mobile layout usable for orders + checklist.

## File map

| File | Responsibility |
|------|----------------|
| Backend readiness router/service | Aggregate WhatsApp, menu, payments, catalog map, policy |
| Frontend WhatsApp setup / Go Live wizard | Resumable stages per V2 §10.1 |
| `WhatsAppDashboard.tsx`, settings, conversations | Pause/resume, health |
| Orders/Returns existing pages | Modifier snapshot display, payment/receipt states |
| Analytics tab | Definition-backed metrics |
| Tests: backend readiness + frontend wizard tests |

---

### Task F1: Readiness API (honest blockers)

**Files:** `src/routers/` readiness endpoint, service aggregating checks  
**Test:** `tests/test_ordering_go_live_readiness.py`

**Interfaces:**
- `GET /api/whatsapp/ordering/readiness` → `{ ready: bool, checks: [{id, status, message, blocking}] }`
- Checks at minimum: WhatsApp connected, webhook healthy, menu has ≥1 sellable item, M-Pesa configured (sandbox vs live labeled), policy hours present, (if native catalog enabled) mapping valid OR fallback acknowledged

- [ ] **Step 1: Failing tests** — missing paybill/Daraja → `ready=false` + blocking check; all green → `ready=true`

- [ ] **Step 2–4: Implement + PASS**

- [ ] **Step 5: Commit** `feat(hub): ordering go-live readiness API`

---

### Task F2: Guided setup wizard + test mode

**Files:** frontend wizard stages 1–10 per V2 §10.1; persist progress; test-mode flag on agent/payment  
**Test:** frontend tests for resume + blocked activation; backend test mode rejects live STK

**Interfaces:**
- `ordering_test_mode: bool` on business/agent config
- When true: STK initiation returns simulated success path or hard-block live Daraja (builder picks; test asserts **no** live HTTP to Daraja)
- Activate only if readiness.ready

- [ ] **Step 1: Failing tests** — activate disabled when not ready; test mode no live STK

- [ ] **Step 2–4: Implement + PASS**

- [ ] **Step 5: Commit** `feat(hub): ordering setup wizard and test mode`

---

### Task F3: Ops polish — orders snapshot, pause/resume, handoff visible

**Files:** `CommerceOrders` detail shows modifier snapshots; Conversations pause/resume already exists — wire readiness; payment vs receipt states distinct in UI  
**Test:** component tests for states

- [ ] **Step 1–5: TDD + commit** `feat(hub): ordering ops surfaces for modifiers and payment states`

---

### Task F4: Analytics from durable events

**Files:** analytics service + WhatsApp analytics tab  
**Test:** metric denominators documented in code comments + unit tests with fixture orders

**Interfaces:**
- Metrics per V2 §10.3: conversations started, search success, cart conversion, confirmed orders, GMV, M-Pesa success/fail/pending, abandoned unpaid, handoff rate, time-to-order, LLM cost estimate when usage logged
- Each metric function names its event source table

- [ ] **Step 1–5: TDD + commit** `feat(hub): ordering analytics from durable events`

---

### Task F5: Docs, runbooks, final verification gate

**Files:** `docs/` architecture notes, Go Live checklist, `.env.production.template` placeholders; run V2 §15 verification commands; produce §17 report  
**Test:** N/A (ops) — record command output in final report

- [ ] **Step 1: Update docs listed in V2 §14 relevant to ordering go-live**

- [ ] **Step 2: Run backend/frontend verification commands; capture pass/fail honestly**

- [ ] **Step 3: Commit** `docs(whatsapp): ordering go-live runbooks and config templates`

- [ ] **Step 4: Write final §17 report to partner (no false production claims)**
