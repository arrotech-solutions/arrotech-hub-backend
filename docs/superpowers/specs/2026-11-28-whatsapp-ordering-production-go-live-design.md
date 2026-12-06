# WhatsApp Ordering Agent — Production Go-Live (V2 Locked Brief)

**Date:** 2026-11-28  
**Status:** Approved (partner 2026-11-28)  
**Scope:** Production go-live for the Arrotech Hub **WhatsApp Ordering Agent** only (not rent, real estate, or other Wave 2 verticals).  
**Authoritative research brief:** Partner-attached `ARROTECH_WHATSAPP_ORDERING_AGENT_MASTER_IMPLEMENTATION_PROMPT_V2.md` (Context & Memory Hardened). That document is **locked product/engineering research**. This design sequences and grounds it in the current repos; it does not silently drop sections.

**Related (do not reopen defaults; harden and extend):**

- `2026-11-12-kenya-whatsapp-commerce-design.md` — WhatsApp + M-Pesa + Arrotech DB default  
- `2026-11-14-whatsapp-ordering-commerce-rails-design.md` — CommerceRuntime rails + Hub ops  
- `2026-11-15-whatsapp-agent-reliability-hardening-design.md` — reliability; Tasks 5–7 (FIFO) deferred historically  
- `2026-11-19-whatsapp-pay-after-yes-and-receipts-design.md` — pay choice before STK; receipts  
- `2026-11-19-stk-paid-rls-tenant-context-design.md` — RLS on STK finalize  

**Repos:** `arrotech-hub-backend`, `arrotech-hub-frontend` (discover actual folder names in workspace).

---

## Intent and why

Make Arrotech’s WhatsApp ordering agent the product that can **impress and beat Meta’s commerce defaults for Kenyan SMEs** — especially restaurants and food businesses — by winning how people already buy: messy chat + M-Pesa + a merchant-owned ledger in Hub, not Meta Commerce Manager homework.

Kenyan SMEs largely do **not** run Meta Catalog as their daily shop. The competitive wedge is still conversation-native selling on hard rails. The locked V2 brief still requires **native Meta catalog/product messages and optional Flows** in the same go-live bar (capability-aware adapter, Arrotech DB remains authoritative). Partner judgment: **everything in the V2 brief is in scope for go-live**; Catalog/Flows are not optional deferrals past launch.

The LLM is the conversational layer only. Prices, stock, totals, payment status, order creation, refunds, fulfilment promises, policies, and permissions are owned by deterministic services and the database.

---

## Goals

1. **Full customer journey (Kenya restaurant-first, general commerce underneath):** natural EN / Kiswahili / mixed language → real menu/catalog discovery → coherent cart with variants/modifiers → explicit confirmation → single order place → M-Pesa pay choice (same WA number or other) → verified paid → truthful receipt → status / cancel-within-policy → returns/complaints → human handoff with commerce packet.  
2. **Four-layer memory/context (P0):** authoritative commerce state; structured working memory; durable episodic events; consented long-term customer memory — with a real context assembler (not CCM 20-message / 2k-token truncation as the product).  
3. **Durable webhook + per-conversation FIFO (P0):** persist-before-ACK, idempotent `wamid`, distributed lease/sequence across workers, adversarial burst tests.  
4. **Restaurant-grade menu domain** on Hub DB: categories, variants, modifier groups/options, allergen/dietary metadata where merchant-supplied, availability — without breaking existing simple `CatalogProduct` retail rows.  
5. **WhatsApp-native surfaces:** catalog / single / multi-product messages + inbound native order mapping into the **same** `CommerceRuntime`; optional Flows for structured checkout/reservation; custom cards/lists as fallback.  
6. **Model path upgrade:** primary ordering on configured Responses API + routing/escalation; stop routing live commerce turns through the cheap background model by accident; model IDs env-configurable and verified against live OpenAI docs at implementation time.  
7. **Merchant Go Live:** guided Hub setup through test order and checklist; pause/resume; ops for menu/orders/payments/returns/handoff; definition-backed analytics from durable events.  
8. **Release gate:** deterministic tests + offline golden-dialogue memory/commerce evals per V2 §12 / §4.6; honest production-readiness verdict.

---

## Non-goals

- Rent collection, real estate, or other Wave 2 verticals in this go-live.  
- Rewriting `conversational_agent_service.py` wholesale or building a second commerce engine beside `CommerceRuntime`.  
- Depending on Meta Business Agent APIs as the product brain.  
- Replacing Daraja/M-Pesa with Meta Payments or a new PSP.  
- Redesigning the entire Hub chrome/design system.  
- Claiming world-class / production-ready without meeting V2 Definition of Done and evidence.

---

## Anti-goals

- Technically complete but loses messages, double-places orders, or invents prices/stock/payment.  
- “Pilot-lite” that ships without Catalog/Flows/menu/memory while calling the V2 brief done.  
- Meta Catalog as source of truth for price/stock (display only; Arrotech DB authoritative).  
- Silent scope cuts by the builder; pushback must be raised to the partner as a question, never decided unilaterally.  
- Fake green Go Live checks or mocked production success paths.

---

## Constraints

- Preserve uncommitted work; no destructive git; no commit/push/deploy unless partner asks; no live WhatsApp/STK/B2C in tests; no secret leakage.  
- Obey backend/frontend `AGENTS.md`, Cursor rules, and existing Superpowers specs/plans for overlapping flows.  
- Kenya default: WhatsApp + M-Pesa + **`arrotech_db`**. Sheets/Airtable remain non-default if present.  
- Multi-tenant isolation + RLS + `set_tenant_context` on every commerce/payment DB session (including STK callback/poll).  
- Incremental improvement of the large conversational service; thin typed tools → CommerceRuntime.  
- Frontend: extend existing WhatsApp Dashboard, Catalog, Orders, Policy, Returns, Conversations — no parallel dashboard.  
- Graph API version = repo-configured / current Meta docs at implement time.  
- **Partner protocol:** when the builder would cut, reinterpret, or override the locked brief, **ask the partner first**; partner is the judge.

---

## Approaches considered

| Approach | Summary | Tradeoff |
|----------|---------|----------|
| 1. Strict Phase A→F only | Single linear pass matching V2 §15 | Easy to follow; late integration risk; Catalog/memory collide late |
| **2. Parallel tracks, one go-live gate (chosen)** | Concurrent tracks; nothing omitted from go-live; continuous integration | Coordination cost; fastest path to *complete* bar |
| 3. Risk-first sequence only | FIFO/memory/pay before Meta/menu/wizard; same finish line | Safest money path; Meta may start too late if not parallelized |

**Chosen:** Approach **2**, with Approach **3’s dependency order inside each track** (partner confirmed 2026-11-28).

---

## Delivery shape (how — decided)

### Parallel tracks (all required before go-live)

| Track | Owns | Depends on (soft order inside track) |
|-------|------|--------------------------------------|
| **A — Reliability spine** | Durable inbox/outbox, `wamid` idempotency, persist-before-ACK, Celery recovery, per-conversation FIFO/lease, DLQ/observability, adversarial burst tests | Existing webhook/Celery/`ProcessedWebhookMessage` |
| **B — Memory & context** | Four layers, context assembler, structured summarization, turn lifecycle with FIFO, golden dialogue evals (§4.5–4.6) | Track A sequence/event model; CommerceRuntime as Layer A truth |
| **C — Brain & rails** | Responses API adapter, model routing/escalation, tool-call lifecycle, remove accidental background-model path for live commerce, CommerceRuntime-only mutations, pay/receipt/returns hardening | Existing `llm_service`, rails, STK/receipt specs |
| **D — Restaurant domain** | Menu/variants/modifiers/allergens migrations + APIs + cart line snapshots + fulfilment rules (hours/zones/fees) | CommerceRuntime cart/place; Catalog Builder/Products UX |
| **E — Meta surfaces** | Capability-aware WhatsApp adapter: catalog / SPM / MPM, retailer ID mapping, inbound native `order` → same runtime, optional Flows + `nfm_reply`, policy/window/opt-out | Arrotech catalog + retailer mapping; Track C checkout phases |
| **F — Merchant product** | Go Live wizard stages, test mode (no real STK), pause/resume, ops polish, analytics from durable events | Tracks C–E readiness signals |

Integrate continuously. Go-live means **all tracks meet V2 Definition of Done** (or listed external prerequisites only — never fake green).

### Hard invariants (summary; full list = V2 §3)

- DB authoritative; no invented products/prices/stock/payment.  
- YES only places in `awaiting_yes`; once; no STK on place turn.  
- Paid only from verified Daraja success or authorized offline settlement.  
- Idempotent place/pay/refund; tenant-scoped everything.  
- Handoff stops AI until release; packet includes cart/order/payment context.

### Architecture sketch

```
Meta webhook
  → verify signature → durable event (wamid) → ACK
  → FIFO lease per (tenant, connection, sender)
  → load Layer A commerce + Layer B working memory + assembler context
  → LLM (primary/escalation) + strict tools
       ⇄ CommerceRuntime / payments / returns
  → persist events + working memory → WhatsApp send (native or fallback)
  → Hub orders / receipts / handoff
```

Arrotech DB remains SoT for catalog, cart, orders, payments. Meta catalog/Flows are display/input surfaces only; recalculate and revalidate server-side.

### Model strategy (intent locked; IDs verified at build)

- Primary live ordering: configured primary model via **Responses API** (V2 names `gpt-6.2-sol` etc. are research defaults — **verify against live OpenAI docs**; if unavailable, partner-judged substitution with same routing shape).  
- Escalation model for hard turns only; background/low-cost only for non-mutating auxiliaries.  
- Env-configurable; no silent fallback to a weaker model that pretends success.

### What’s left to the builder

- Exact FIFO coordination mechanism (Redis lease vs DB claim vs hybrid) with tested failure/recovery.  
- Exact working-memory / episodic schema and migration layout.  
- Menu schema details that stay backward-compatible with `CatalogProduct`.  
- Meta catalog sync/mapping UX details and Flow JSON storage.  
- Responses API adapter shape behind `LLMService` without breaking non-ordering Hub callers.  
- CI wiring, coverage gates for *new* critical modules, runbooks and diagrams.  
- Any conflict between V2 and an older approved Superpowers spec: **prefer V2 go-live bar**, preserve already-shipped rails behavior unless partner decides otherwise — **ask when behavior would regress**.

### External prerequisites (may block “Ready for production” but not code/test completeness)

OpenAI API billing/key; Meta WABA verification, catalog linkage, Flow approvals; deployed webhook + Redis/Celery workers; Daraja sandbox/production credentials; migrations on non-prod then prod; merchant consent/privacy policy text where legally required.

---

## Size

**Large project** — multi-track production go-live across backend, frontend, AI, WhatsApp, payments, and eval gates. Not a small change. Implementation plan after this design is approved.

---

## Approval

Partner decisions already recorded:

1. Focus on WhatsApp **ordering** (not rent/RE) for this effort.  
2. Beat Meta in Kenya via conversation-native SME commerce; Catalog is still **in** go-live per locked V2.  
3. V2 master prompt is **locked research** — respect it; pushback only as questions for partner judgment.  
4. **Everything** in the V2 doc is in scope for go-live.  
5. Delivery approach **2** (parallel tracks, one gate) with internal risk-order dependencies.

Awaiting partner approval of this design document before writing the implementation plan (`writing-plans`) and before any product implementation.
