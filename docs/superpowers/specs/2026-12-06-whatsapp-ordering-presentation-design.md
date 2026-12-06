# WhatsApp ordering presentation (customer UX)

**Status:** Approved (partner selections 2026-12-06)  
**Approach:** B — presentation layer + catalog list picker  
**Scope:** All ordering verticals on WhatsApp

## Goals

- Consistent, readable cart/checkout copy (structured blocks, not flat lists).
- Product discovery: 1–3 items → rich interactive cards; 4–10 → single list message.
- Checkout: summary text + confirm/edit/cancel buttons (no typing YES required).

## Non-goals

- Meta Catalog / Flows (Track E), Hub UI theme changes, LLM-generated layout.

## Implementation

- `src/services/whatsapp_ordering_presentation.py` — formatters + list rows.
- `whatsapp_service.send_product_card` — header/footer + stable `cart:{id}` buttons.
- `conversational_agent_service._send_whatsapp_product_cards` — list vs card routing.
- `whatsapp_webhook` — `catalog_pick:`, `checkout_confirm_yes`, `checkout_cancel`.
- `tool_executor` — checkout confirmation buttons after summary message.