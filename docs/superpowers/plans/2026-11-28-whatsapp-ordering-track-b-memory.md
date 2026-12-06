# Track B — Memory & Context Assembler

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans.

**Goal:** Replace lossy CCM 20-message / 2k-token truncation with four-layer memory and a priority context assembler so multi-turn Kenya restaurant chats stay coherent after compaction, Redis loss, and worker restart.

**Architecture:** Layer A = CommerceRuntime/DB (unchanged authority). Layer B = schema-versioned working memory. Layer C = append-only episodic events keyed by `wamid`/sequence. Layer D = consented long-term prefs (minimal). Assembler builds each LLM turn by priority; summarizer produces validated structured deltas — never commerce truth.

**Tech Stack:** PostgreSQL, Redis cache (not SoT), SQLAlchemy, pytest golden dialogues.

**Spec:** Design Track B + V2 §4.5–4.6  
**Master:** `2026-11-28-whatsapp-ordering-go-live-master.md`  
**Depends on:** Track A sequence / inbound event identity for Layer C idempotency.

## Global Constraints

Inherit master. Never store chain-of-thought or secrets. Summaries cannot authorize place/pay. Cross-tenant memory isolation required. Allergy/health not promoted to Layer D.

## Review Focus

- Pending question “Which size?” + “large” → size applied, no greeting.
- “Dinner for 6, budget 3000” then “make it 8” → party size 8, budget kept.
- 50+ turn fixture with early constraint → retained after compaction.
- Redis flush → Postgres snapshot restores working memory.
- Same text two different `wamid`s → two events (no false dedupe).

## File map

| File | Responsibility |
|------|----------------|
| `src/services/commerce_working_memory.py` (create) | Layer B load/update schema |
| `src/services/commerce_episodic_store.py` (create) | Layer C append/get range |
| `src/services/context_assembler.py` (create) | Budgeted prompt sections |
| `src/services/memory_summarizer.py` (create) | Structured incremental summary |
| `src/services/conversation_context_manager.py` | Stop destructive truncate-as-product; integrate assembler path |
| `src/services/conversational_agent_service.py` | Turn lifecycle: load → assemble → tools → persist |
| `src/models.py` + Alembic | Working memory + episodic tables |
| `tests/test_commerce_working_memory.py` | |
| `tests/test_context_assembler.py` | |
| `tests/evals/test_ordering_memory_golden.py` | Golden dialogue suite |

---

### Task B1: Layer B working memory + Layer C episodic tables

**Files:**
- Create models/migration + `commerce_working_memory.py`, `commerce_episodic_store.py`
- Test: `tests/test_commerce_working_memory.py`, `tests/test_commerce_episodic_store.py`

**Interfaces:**
- Produces:
  - `WorkingMemorySnapshot` (schema_version, active_intent, pending_question, constraints, selected/rejected options, last_presented_choices, … per V2 §4.5.2)
  - `async def load_working_memory(db, *, tenant_id, conversation_id) -> WorkingMemorySnapshot | None`
  - `async def save_working_memory(db, snapshot: WorkingMemorySnapshot) -> None` (optimistic sequence / no stale overwrite)
  - `async def append_episode(db, event: EpisodicEvent) -> EpisodicEvent` idempotent on `(tenant_id, provider_message_id)` for inbound
  - `async def list_episodes(db, *, conversation_id, after_seq: int | None, limit: int) -> list[EpisodicEvent]`

- [x] **Step 1: Failing tests** — save/load roundtrip; stale overwrite rejected; duplicate wamid append is no-op; two same-text different wamids both stored

- [x] **Step 2–4: Implement + PASS**

- [x] **Step 5: Commit** `feat(memory): working memory and episodic event store`

---

### Task B2: Context assembler replaces fixed 2k history path

**Files:**
- Create: `src/services/context_assembler.py`
- Modify: `conversational_agent_service.py` `_load_conversation_history` path for ordering
- Test: `tests/test_context_assembler.py`

**Interfaces:**
- Consumes: B1 stores + CommerceRuntime state reader
- Produces:
  - `assemble_ordering_context(*, model_id, system_prompt, current_message, working_memory, commerce_state, recent_episodes, summary, long_term_prefs, token_budget) -> AssembledContext`
  - Priority order per V2 §4.5.3; current message never dropped; telemetry fields (section token estimates, omitted IDs)

- [x] **Step 1: Failing tests** — huge system prompt still keeps current message + cart state; complete turn pairs preserved; omitted old chat recorded in telemetry

- [x] **Step 2–4: Wire ordering agent to assembler (feature flag OK; default on for ordering)**

- [x] **Step 5: Commit** `feat(memory): context assembler for ordering turns`

---

### Task B3: Structured summarization + turn lifecycle hooks

**Files:**
- Create: `src/services/memory_summarizer.py`
- Modify: agent turn save path; disable “truncate only” as sole strategy when summarization fails (preserve raw)
- Test: summarizer unit + integration

**Interfaces:**
- `async def consolidate_memory(*, episodes, previous_snapshot) -> WorkingMemorySnapshot` validated schema; no invented facts
- On summarizer failure: keep raw episodes + last good snapshot

- [x] **Step 1: Failing tests** — compaction retains quantity/budget/pending_question; failure does not delete unsummarized episodes

- [x] **Step 2–4: Implement + PASS**

- [x] **Step 5: Commit** `feat(memory): structured memory consolidation`

---

### Task B4: Golden dialogue eval suite (CI-gated)

**Files:**
- Create: `tests/evals/test_ordering_memory_golden.py` + fixture dialogues under `tests/evals/fixtures/ordering_memory/`
- Cover V2 §4.6 families 1–7, 10–12, 15–17 at minimum in this track (consent/Layer D can be stubbed until B5)

**Interfaces:**
- Harness runs inbound → durable episode → assemble → mocked LLM/tools → assert working memory + commerce state
- Acceptance: 100% deterministic critical cases; ≥95% explicit active-task fact recall on curated set

- [x] **Step 1: Add fixtures + failing assertions for pending-question, correction, constraint carry-forward, restart**

- [x] **Step 2–4: Make pass against B1–B3**

- [x] **Step 5: Commit** `test(memory): golden ordering dialogue evals` (+ fix round `test(memory): B4 golden eval review fix round 1`; CI job `ordering-memory-gate`)

---

### Task B5: Layer D long-term prefs (consent-scoped)

**Files:**
- Model + service for merchant-scoped prefs; forget/opt-out path; agent hooks
- Test: consent off → no write; forget deletes derived cache; no allergy promotion

- [ ] **Step 1–5: TDD + commit** `feat(memory): consented long-term customer preferences`
