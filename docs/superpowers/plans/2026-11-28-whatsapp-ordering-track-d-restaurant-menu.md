# Track D — Restaurant Menu Domain

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans.

**Goal:** Backward-compatible restaurant menu layer (categories, variants, modifiers, allergen metadata, availability) with cart line snapshots and server-side validation — without breaking simple retail `CatalogProduct` rows.

**Architecture:** New related tables / JSONB extensions under tenant RLS; CommerceRuntime line commands accept validated option selections; Hub Catalog UI CRUD; agent tools resolve modifiers by canonical IDs only.

**Tech Stack:** Alembic, SQLAlchemy, FastAPI schemas, React Catalog pages, pytest.

**Spec:** Design Track D + V2 §6  
**Master:** `2026-11-28-whatsapp-ordering-go-live-master.md`  
**Depends on:** Track C cart/place paths stable.

## Global Constraints

Inherit master. Old products without modifiers remain sellable. LLM cannot invent option IDs. Prices decimal-safe; snapshots immutable on place.

## Review Focus

- Required modifier missing → reject add/place.
- Two lines same item different options → distinct lines.
- Price change between add and checkout → reconfirm.
- Unknown allergen → “unknown”, never “safe”.
- Retail product without modifiers → still orders on existing path.

## File map

| File | Responsibility |
|------|----------------|
| `src/models.py` + Alembic | Menu category, variant, modifier group/option, product links, allergen fields |
| `src/services/menu_service.py` (create) | CRUD + validation |
| `src/services/commerce_runtime/runtime.py` | Line snapshot with options |
| Catalog routers + frontend `CatalogProducts.tsx` / builder | Merchant CRUD |
| Tests: `tests/test_menu_modifiers.py`, `tests/test_commerce_runtime_modifiers.py` |

---

### Task D1: Schema + menu service

**Files:** models, migration, `menu_service.py`, API schemas/router  
**Test:** `tests/test_menu_modifiers.py`

**Interfaces:**
- Produces tenant-scoped:
  - `Modifier_group(min_select, max_select, required)`
  - `modifier_option(price_delta, available)`
  - `variant(price_delta)`
  - `async def validate_line_selections(product_id, variant_id, option_ids) -> ValidatedLine | MenuValidationError`

- [ ] **Step 1: Failing tests** — required group empty fails; max_select exceeded fails; unavailable option fails

- [ ] **Step 2–4: Migration + service + PASS**

- [ ] **Step 5: Commit** `feat(menu): variants and modifier groups schema`

---

### Task D2: CommerceRuntime cart lines with option snapshots

**Files:** `commerce_runtime/runtime.py`, `state.py`, place snapshot persistence  
**Test:** `tests/test_commerce_runtime_modifiers.py`

**Interfaces:**
- `add_line` / `update_line` store variant + options + unit price + line total
- Place writes immutable snapshot including modifiers
- Merge policy: different options → distinct lines

- [ ] **Step 1: Failing tests** — distinct lines; place snapshot includes options; checkout revalidate on price change

- [ ] **Step 2–4: Implement + PASS**

- [ ] **Step 5: Commit** `feat(commerce): modifier-aware cart line snapshots`

---

### Task D3: Hub Catalog UI + agent resolution

**Files:** frontend catalog forms; agent search/display includes variant/modifier prompts; tools pass canonical IDs  
**Test:** frontend component tests + agent wiring test with menu fixture

**Interfaces:**
- Merchant can CRUD modifiers; sold-out toggle
- Agent asks one clarifying question when size/modifier ambiguous
- Kiswahili/EN fixture: “kuku quarter na chips” resolves against menu IDs

- [ ] **Step 1–5: TDD + commit** `feat(menu): hub CRUD and agent modifier clarification`

---

### Task D4: Fulfilment rules (hours, zones, fees, min order)

**Files:** `commerce_policy.py` / runtime `set_fulfillment` validation  
**Test:** closed-hours, out-of-zone, below-minimum

**Interfaces:**
- Server rejects delivery outside configured coverage; no invented fees
- Closed-now uses merchant timezone schedule

- [ ] **Step 1–5: TDD + commit** `feat(commerce): restaurant fulfilment rule validation`
