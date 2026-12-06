# Track E — Meta Catalog, Native Orders & Flows

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans.

**Goal:** Capability-aware WhatsApp adapter for native catalog/SPM/MPM, inbound native `order` → same CommerceRuntime, optional Flows for structured checkout — Arrotech DB remains price/stock authority. In go-live bar per partner (not deferred).

**Architecture:** `WhatsAppCommerceAdapter` selects native vs fallback cards; retailer ID map per tenant product; webhook parsers for `order` and `nfm_reply`; always revalidate and require same YES/pay sequence.

**Tech Stack:** WhatsApp Cloud API (repo Graph version), existing `whatsapp_service.py`, webhook router, pytest payload fixtures.

**Spec:** Design Track E + V2 §5  
**Master:** `2026-11-28-whatsapp-ordering-go-live-master.md`  
**Depends on:** Track D product IDs; Track C checkout phases.

## Global Constraints

Inherit master. Never send native product message without valid retailer mapping. Client prices untrusted. Flows optional per merchant; conversational fallback required. Signature validation fails closed in production.

## Review Focus

- Missing retailer map → fallback card, no crash.
- Native order with stale Meta price → Arrotech price used; confirmation required.
- Unknown retailer ID → clarify/reject, no cross-tenant map.
- Flow failure → conversational checkout continues.
- Outside service window → template/opt rules respected (no illegal freeform).

## File map

| File | Responsibility |
|------|----------------|
| `src/services/whatsapp_commerce_adapter.py` (create) | Choose native vs fallback |
| `src/services/whatsapp_service.py` | `send_catalog_message`, `send_single_product`, `send_product_list` |
| `src/services/meta_catalog_mapping_service.py` (create) | retailer_id ↔ product_id |
| `src/routers/whatsapp_webhook.py` | Parse `order`, `nfm_reply` |
| `src/services/whatsapp_native_order_import.py` (create) | Map to CommerceRuntime cart |
| Flows config models + handler | Optional |
| Tests: `tests/test_whatsapp_native_catalog.py`, `tests/test_whatsapp_native_order_import.py`, `tests/test_whatsapp_flows_checkout.py` |

---

### Task E1: Retailer mapping + native send methods + fallback

**Files:** mapping service, `whatsapp_service.py`, adapter  
**Test:** `tests/test_whatsapp_native_catalog.py`

**Interfaces:**
- `async def get_retailer_id(tenant_id, product_id) -> str | None`
- `async def send_products_for_browse(adapter_ctx, products) -> SendResult` — native if all mapped + catalog configured, else existing `send_product_card`
- Validate Graph payloads against repo API version

- [ ] **Step 1: Failing tests** — mapped → product_list payload shape; unmapped → `send_product_card`; Meta error → fallback

- [ ] **Step 2–4: Implement + PASS**

- [ ] **Step 5: Commit** `feat(whatsapp): native catalog messages with card fallback`

---

### Task E2: Inbound native order → CommerceRuntime

**Files:** webhook parse, `whatsapp_native_order_import.py`, agent/runtime wiring  
**Test:** `tests/test_whatsapp_native_order_import.py`

**Interfaces:**
- `async def import_whatsapp_order(*, tenant_id, order_payload) -> ImportResult`
- Map each `product_retailer_id` in-tenant; refetch price/stock; ignore client totals
- Lands in same session cart; still requires summary + `awaiting_yes` before place
- Dedupe redelivered order payloads

- [ ] **Step 1: Failing tests** — price ignored; unknown retailer rejected; duplicate webhook no double cart lines; confirmation still required

- [ ] **Step 2–4: Implement + PASS**

- [ ] **Step 5: Commit** `feat(whatsapp): import native cart orders into CommerceRuntime`

---

### Task E3: Optional Flows for checkout fields + nfm_reply

**Files:** Flow config per merchant, webhook `nfm_reply`, runtime `set_fulfillment` / checkout fields  
**Test:** `tests/test_whatsapp_flows_checkout.py`

**Interfaces:**
- Feature-gated; if no Flow configured, conversational path only
- Validate Flow values server-side; never trust client fees/payment
- Failure → agent continues conversationally

- [ ] **Step 1–5: TDD + commit** `feat(whatsapp): optional Flows for checkout capture`

---

### Task E4: Window / template / opt-out enforcement hooks

**Files:** `whatsapp_compliance_service.py` (extend), outbound send guards  
**Test:** outside-window block for non-template; STOP opt-out honored for marketing class

- [ ] **Step 1–5: TDD + commit** `fix(whatsapp): service window and opt-out guards`
