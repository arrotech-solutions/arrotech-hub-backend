# WhatsApp Ordering — Production Go-Live Master Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Execute **one track plan at a time** (or parallel tracks only when Interfaces do not conflict). Steps use checkbox (`- [ ]`) syntax in each track plan.

**Goal:** Ship the full V2 locked go-live bar for the WhatsApp Ordering Agent (Kenya restaurant-first): durable FIFO webhooks, four-layer memory, Responses-API brain on CommerceRuntime rails, restaurant menu domain, Meta catalog/Flows surfaces, and Hub Go Live — without silently dropping any V2 section.

**Architecture:** Six parallel tracks under one go-live gate (design Approach 2). Inside each track, risk-first dependency order (Approach 3). Arrotech DB + CommerceRuntime remain authoritative; Meta catalog/Flows are display/input only. LLM never owns money, stock, prices, or payment truth.

**Tech Stack:** FastAPI, SQLAlchemy async, PostgreSQL RLS, Alembic, Redis, Celery, WhatsApp Cloud API, Daraja/M-Pesa, OpenAI Responses API, React Hub frontend, pytest.

**Spec:** `docs/superpowers/specs/2026-11-28-whatsapp-ordering-production-go-live-design.md`  
**Locked brief:** partner-attached `ARROTECH_WHATSAPP_ORDERING_AGENT_MASTER_IMPLEMENTATION_PROMPT_V2.md`

## Track plans (execute these)

| Track | Plan file | Soft start after |
|-------|-----------|------------------|
| A Reliability spine | `2026-11-28-whatsapp-ordering-track-a-reliability.md` | — (start first) |
| B Memory & context | `2026-11-28-whatsapp-ordering-track-b-memory.md` | A Task 1 event model exists |
| C Brain & rails | `2026-11-28-whatsapp-ordering-track-c-brain-rails.md` | can start in parallel with A |
| D Restaurant domain | `2026-11-28-whatsapp-ordering-track-d-restaurant-menu.md` | C cart/place paths stable |
| E Meta surfaces | `2026-11-28-whatsapp-ordering-track-e-meta-surfaces.md` | D retailer/product IDs; C checkout phases |
| F Merchant product | `2026-11-28-whatsapp-ordering-track-f-merchant-go-live.md` | readiness hooks from C–E |

**Go-live:** all six track plans complete (or only external prerequisites listed as blocked — never fake green).

## Global Constraints

- Ordering vertical only — no rent/real-estate work in these plans.
- Everything in the V2 brief is in the go-live bar (including Catalog/Flows).
- Partner judges pushback — ask before cutting/reinterpreting the locked brief.
- No wholesale rewrite of `conversational_agent_service.py`; no second commerce engine.
- Mutations go through `CommerceRuntime` / existing payment services only.
- YES places only in `awaiting_yes`; no STK on place turn; paid only from verified Daraja or authorized offline settle.
- RLS + `set_tenant_context` on every tenant-scoped commerce/payment session.
- No live WhatsApp/STK/B2C in CI; no secrets in git; no commit/push/deploy unless partner asks.
- Model IDs from V2 are research defaults — verify against live OpenAI docs; if unavailable, **ask partner** before substituting.
- Prefer V2 go-live bar over older specs when they conflict; ask partner before regressing shipped rails behavior.
- Frontend extends existing Hub pages; preserve Hub visual language.

## Review Focus

- Duplicate Meta webhook (`same wamid`) → single durable event, single side effect.
- Two overlapping messages on one conversation → FIFO order; exactly one place on double YES.
- Redis flush / worker restart mid-conversation → recover from Postgres; no forgotten pending question.
- Customer answers “large” after “Which size?” → applies to pending product, not a greeting reset.
- Native Meta order prices in webhook → ignored; Arrotech recalculates; confirmation still required.
- Empty Meta catalog mapping → fallback product cards; conversation continues.
- STK success with RLS → Hub `paid`; receipt failure remains retryable (`payment_notified` false).
- Cross-tenant product/order/memory access via guessed IDs → denied.
- Go Live checklist → blocked when WhatsApp/M-Pesa/menu readiness fails; no fake green.

## Master file map (overview)

| Area | Primary paths |
|------|----------------|
| Webhook / FIFO | `src/routers/whatsapp_webhook.py`, `src/tasks/webhook_tasks.py`, `src/services/idempotency_service.py`, new lease/sequence module |
| Memory | `src/services/conversation_context_manager.py`, new working-memory + context-assembler modules, `models.py` |
| Agent / LLM | `src/services/conversational_agent_service.py`, `src/services/llm_service.py`, `src/config.py` |
| Commerce | `src/services/commerce_runtime/*`, `order_stk_payment_service.py`, returns/refund services |
| Menu | `models.py` + Alembic, catalog routers/services, frontend Catalog pages |
| WhatsApp native | `src/services/whatsapp_service.py`, webhook parsers, capability adapter |
| Hub Go Live | frontend WhatsApp Dashboard / setup flow, readiness APIs |

## Definition of done (master)

Match design + V2 §16. Final report uses V2 §17 format. Verdict one of: `Not ready` | `Ready for controlled pilot after listed external setup` | `Ready for production`.

## Execution note

After track plans are reviewed, choose **Subagent-driven** (recommended for this plan: many cross-track interfaces, money/reliability cost of mistakes is high) or **Native**. Do not start implementation until the partner confirms the plans capture what they want and picks an execution method.
