# Track A — Reliability Spine (Durable Webhook + FIFO)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Persist WhatsApp inbound events before ACK; process each conversation FIFO across workers; recover from Redis/Celery loss without duplicate side effects.

**Architecture:** Durable inbox on PostgreSQL (extend `ProcessedWebhookMessage` / idempotency service); Celery as wake-up only; distributed per-conversation lease + monotonic sequence; DLQ and stale-lease reclaim.

**Tech Stack:** FastAPI webhook, SQLAlchemy async, Redis, Celery, pytest.

**Spec:** `docs/superpowers/specs/2026-11-28-whatsapp-ordering-production-go-live-design.md` (Track A) + V2 §8. Completes deferred Tasks 5–7 from `2026-11-15-whatsapp-agent-reliability-hardening.md`.

**Master:** `docs/superpowers/plans/2026-11-28-whatsapp-ordering-go-live-master.md`

## Global Constraints

Inherit master Global Constraints. Process-local `asyncio.Lock` alone is insufficient. Never return HTTP 200 if durable persist failed. Conversation key = tenant + WhatsApp connection identity + sender — never phone-only across tenants.

## Review Focus

- Persist failure → non-2xx so Meta retries.
- Celery down after persist → recovery poller redispatches.
- Same `wamid` twice → one process.
- Overlapping YES on one session → one place.
- Worker death holding lease → reclaim after TTL; no stuck forever, no double execute.

## File map

| File | Responsibility |
|------|----------------|
| `src/models.py` | Extend webhook/event fields if needed (sequence, lease, status, attempts) |
| `alembic/versions/*_whatsapp_inbound_fifo.py` | Migration |
| `src/services/idempotency_service.py` | Durable accept / mark processed |
| `src/services/whatsapp_conversation_fifo.py` (create) | Lease acquire/release/reclaim + sequence claim |
| `src/routers/whatsapp_webhook.py` | Persist-before-ACK; dispatch after commit |
| `src/tasks/webhook_tasks.py` | Claim lease → process → release; recovery sweep |
| `tests/test_whatsapp_webhook_durable_inbox.py` | Persist/ACK/dedupe |
| `tests/test_whatsapp_conversation_fifo.py` | Lease + order |
| `tests/test_whatsapp_fifo_burst.py` | Adversarial overlapping turns |

---

### Task A1: Durable inbound event + persist-before-ACK

**Files:**
- Modify: `src/models.py`, `src/services/idempotency_service.py`, `src/routers/whatsapp_webhook.py`
- Create: `alembic/versions/<rev>_whatsapp_inbound_event_fields.py` (only if schema gaps)
- Test: `tests/test_whatsapp_webhook_durable_inbox.py`

**Interfaces:**
- Consumes: existing `ProcessedWebhookMessage` / `idempotency_service`
- Produces:
  - `async def accept_inbound_message(*, user_id, phone_number_id, wa_message_id, payload_ref, received_at) -> AcceptResult` where `AcceptResult` is `created | duplicate`
  - Unique DB constraint on `(user_id, whatsapp_message_id)` (or equivalent existing)
  - Webhook handler: on `created`, commit then enqueue Celery; on persist error, return non-2xx; on `duplicate`, return 200 without re-side-effect

- [ ] **Step 1: Write failing tests**

```python
async def test_accept_persists_before_ack_and_dedupes_wamid():
    # first accept -> created; second same wamid -> duplicate; no second dispatch
    ...

async def test_persist_failure_returns_non_2xx():
    # force DB failure; assert status >= 500 (or 503); no Celery send
    ...
```

- [ ] **Step 2: Run** `pytest tests/test_whatsapp_webhook_durable_inbox.py -v` — expect FAIL

- [ ] **Step 3: Implement `accept_inbound_message` + webhook persist-before-ACK**

- [ ] **Step 4: Run** — expect PASS

- [ ] **Step 5: Commit** `fix(whatsapp): durable inbound accept before webhook ACK`

---

### Task A2: Per-conversation FIFO lease across workers

**Files:**
- Create: `src/services/whatsapp_conversation_fifo.py`
- Modify: `src/tasks/webhook_tasks.py` (and any direct agent dispatch path)
- Test: `tests/test_whatsapp_conversation_fifo.py`

**Interfaces:**
- Consumes: A1 accepted events with assigned `sequence` (monotonic per conversation key)
- Produces:
  - `conversation_key(user_id: UUID, phone_number_id: str, sender_wa_id: str) -> str`
  - `async def acquire_lease(key: str, owner: str, *, ttl_seconds: int) -> bool`
  - `async def release_lease(key: str, owner: str) -> None`
  - `async def reclaim_expired_leases(*, now) -> int`
  - Worker processes next pending event only if it holds lease and event is the lowest unprocessed sequence

- [ ] **Step 1: Write failing tests** — two workers; only one acquires; expired lease reclaimable; lower sequence before higher

- [ ] **Step 2: Run** — FAIL

- [ ] **Step 3: Implement Redis and/or DB lease (builder chooses hybrid; document in commit). Must work multi-process.

- [ ] **Step 4: Run** — PASS

- [ ] **Step 5: Commit** `feat(whatsapp): distributed FIFO lease per conversation`

---

### Task A3: Recovery poller + DLQ + adversarial burst

**Files:**
- Modify: `src/tasks/webhook_tasks.py`, `src/celery_app.py` (periodic task)
- Test: `tests/test_whatsapp_fifo_burst.py`, extend durable inbox tests for recovery

**Interfaces:**
- Consumes: A1 status fields (`pending` | `processing` | `done` | `dead`), A2 lease
- Produces:
  - Periodic `requeue_stale_inbound_events()` for pending/processing past lease TTL
  - Dead-letter after bounded retries with safe error reason
  - Burst pump: N overlapping messages same session → processed in sequence order; double YES → one place (mock agent/runtime)

- [ ] **Step 1: Write failing tests** — stale pending redispatched; max retries → dead; burst YES places once in order

- [ ] **Step 2: Run** — FAIL

- [ ] **Step 3: Implement recovery + DLQ + wire burst test to mocked place path

- [ ] **Step 4: Run** — PASS

- [ ] **Step 5: Commit** `feat(whatsapp): inbound recovery, DLQ, and FIFO burst tests`
