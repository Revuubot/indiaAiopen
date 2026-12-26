# Architecture — Dellivery NDR Rescue

This document describes the system architecture, data flow, reliability guarantees, safety boundaries, and database design of **Dellivery NDR Rescue**.

---

## 1. System Topology

Dellivery NDR Rescue deploys as a **single Docker container** (multi-stage build: `node:22-alpine` compiles the React SPA; `python:3.12-slim` serves both the FastAPI REST API and static frontend assets on `$PORT`), backed by **PostgreSQL** (Railway Managed PostgreSQL in production; SQLite supported for local tests).

```mermaid
flowchart TD
    Cust["Customer Browser (/chat)"] --> App
    Ops["NDR Desk & Ops Head (/ops)"] --> App
    Eval["Automated Eval Harness (/api/eval/*)"] --> App
    TMSHook["TMS Webhook (optional, best-effort)"] --> App

    subgraph Container["Single Docker Container (FastAPI + React SPA)"]
        App["FastAPI Router & Static SPA Host"]
        Engine["Deterministic Conversation State Machine"]
        Parsers["Pre-LLM STOP, Code-Only Address & IST Date Engines"]
        LLM["Strict-JSON LLM Adapter (Zero PII)"]
        TMSClient["Outbox-First TMS Client & Fault Injector"]
        Limiter["Shared 25/min Rate Limiter (Writes > Polling)"]
        Poller["Paginated NDR Poller & Reminder Loop"]

        App --> Engine
        App --> TMSClient
        Engine --> Parsers
        Engine --> LLM
        Engine --> TMSClient
        TMSClient --> Limiter
        Poller --> Limiter
        Poller --> Engine
    end

    Limiter --> PG[("PostgreSQL (Railway)")]
    TMSClient --> PG
    Engine --> PG
    LLM --> LLMAPI["LLM Provider API (Gemini / OpenAI / Anthropic)"]
    TMSClient --> TMSAPI["Dellivery TMS API (30/min limit, flaky 5xx)"]
```

---

## 2. Core Architectural Principles

1. **No Agent Framework:** The LLM is strictly a stateless JSON intent/slot classifier (`intent`, `day_word`, `slot`, `language`, `rto_reason`). Python code owns all state transitions, IST calendar math, pincode serviceability checks, brand policy enforcement, template rendering, and TMS writes.
2. **Idempotent, Outbox-First Writes:** Every TMS write is persisted to `tms_outbox` with a deterministic `Idempotency-Key` **before** any HTTP request is transmitted, and recovered via shipment timeline inspection on uncertain failures.
3. **Explicit Confirmation Before Write:** No TMS write fires without explicit customer confirmation, except **STOP / opt-out**, which executes immediately, confirms once, and suppresses the customer's `phone_hash` across all shipments for that tenant.
4. **Structural PII Isolation:** Customer phone numbers, street addresses, and raw names never enter LLM prompts or application logs. Messages with address markers or pincodes are parsed 100% in code and never reach the LLM.
5. **Poll-Authoritative Ingestion:** Because the TMS webhook drops events, full-pagination polling (`GET /v1/ndr`, `per_page=50`, following `next_page` until `null`) deduplicated on `(tenant_key_hash, ndr_id)` is the authoritative source of truth; `/webhooks/tms` feeds the same idempotent ingestion function.
6. **Honest Metrics:** Final delivery status is unavailable from the TMS sandbox, so metrics report **Outcome-Captured %** (confirmed TMS writes / contacted) and **Cost per Outcome (INR)** from logged LLM token usage — never mislabeled as "rescued".

---

## 3. TMS Integration & Reliability Architecture

Implemented in `app/tms/client.py`, `app/tms/rate_limiter.py`, `app/tms/idempotency.py`, and `app/tms/poller.py`.

### 3.1 Idempotency Key Construction
```text
idempotency_key = sha256(f"{awb}|{ndr_id}|{action}|{canonical_json(body)}")
```
Live sandbox probing (`tests/fixtures/tms_probe_responses.json`) revealed that the TMS sandbox returns `200` with `idempotent-replay: true` and **silently replays the original cached response** even when the same `Idempotency-Key` is sent with a *different* request body. Embedding `canonical_json(body)` (sorted keys, compact separators) guarantees:
- Exact retries reuse the identical key and deduplicate cleanly.
- Subsequent customer corrections (e.g., changing slot or address) receive a distinct key and are never silently dropped.

### 3.2 Shared Per-Key Rate Limiter (25 req/min, Writes Before Polling)
- Backed by PostgreSQL tables `tms_rate_limit_state` (locked with `SELECT ... FOR UPDATE` across workers) and `tms_rate_limit_hits` (60-second sliding window), keyed by `sha256(api_key)`.
- Enforces **25 requests/minute per API key** (5 req/min safety margin below the TMS 30/min limit).
- **Write Priority:** Interactive writes enter `write_priority(api_key)` (incrementing `pending_writes` in DB) and have access to all 25/min slots. Background polling yields whenever `pending_writes > 0` or any outbox write is `pending`/`sending`/`uncertain`, and leaves a 5-slot write reserve (`poll_write_reserve=5`).
- **Global `429 Retry-After` Cooldown:** Any `429` parses `Retry-After` (numeric seconds or HTTP-date) and persists `blocked_until` in `tms_rate_limit_state` so every worker immediately pauses for that API key.

### 3.3 Durable Outbox & Uncertain-Failure Recovery

```mermaid
sequenceDiagram
    participant E as ConversationEngine
    participant DB as PostgreSQL (tms_outbox)
    participant RL as SharedRateLimiter
    participant TMS as Dellivery TMS API

    E->>DB: Insert outbox row (idempotency_key, status=pending) BEFORE send
    alt Already status=succeeded
        DB-->>E: Return cached WriteResult (deduplicated=True, 0 HTTP calls)
    else Needs send
        E->>RL: write_priority() + acquire(priority="write")
        E->>DB: Mark status=sending, attempts += 1
        E->>TMS: POST /v1/shipments/{awb}/{action} + Idempotency-Key
        alt 2xx Success
            TMS-->>E: 200 OK
            E->>DB: Mark status=succeeded + response_body + attempt_log
        else Timeout / Lost Response (Uncertain)
            E->>DB: Mark status=uncertain
            E->>TMS: GET /v1/shipments/{awb} (inspect state + timeline)
            alt Action verified on timeline
                E->>DB: Mark status=succeeded (verified_via_timeline=True)
            else Not yet on timeline
                E->>TMS: Bounded exp backoff + jitter retry (SAME Idempotency-Key)
            end
        else HTTP 5xx
            E->>TMS: Bounded exp backoff + jitter retry (SAME Idempotency-Key)
        else HTTP 429
            E->>RL: Persist Retry-After blocked_until across all workers
            E->>TMS: Retry after cooldown (SAME Idempotency-Key)
        else Deterministic 4xx or Retries Exhausted
            E->>TMS: Final timeline check if uncertain
            E->>DB: Mark status=failed (Engine hands off; NEVER says "done")
        end
    end
```

---

## 4. Conversation State Machine & Routing Pipeline

Implemented in `app/agent/engine.py` and companion deterministic modules in `app/agent/`.

### 4.1 State Diagram

```mermaid
stateDiagram-v2
    [*] --> opted_out : Phone hash already suppressed (0 messages)
    [*] --> opened : Opening sent (preferred_language or Hinglish+EN)
    opened --> collecting : Partial info / question / redirect / no_promise
    opened --> awaiting_confirmation : Complete valid outcome collected
    opened --> closed : Abuse (polite close + desk contact, no write)
    opened --> writing : Pre-LLM STOP (immediate opt-out)
    opened --> handed_off : No reply (1 reminder @ 30m -> handoff) or human request

    collecting --> collecting : Missing field / invalid date or pincode / brand blocked
    collecting --> awaiting_confirmation : All required fields valid
    collecting --> writing : Pre-LLM STOP
    collecting --> closed : Abuse
    collecting --> handed_off : Reminder timeout or human request

    awaiting_confirmation --> collecting : Customer says No / Change / invalid edit
    awaiting_confirmation --> awaiting_confirmation : Customer edits field (re-confirm)
    awaiting_confirmation --> writing : Explicit Yes confirmation OR STOP
    awaiting_confirmation --> handed_off : Reminder timeout or human request

    writing --> resolved : TMS write succeeded (or verified via timeline)
    writing --> opted_out : TMS opt-out succeeded + phone_hash suppressed
    writing --> handed_off : TMS write failed (never says "done")
```

*Human takeover (`taken_over_by IS NOT NULL`) silences automated replies and reminder jobs in any active state while preserving customer message ingestion for the Ops Console.*

### 4.2 Per-Turn Processing Order (Strict Priority)

Each incoming message acquires a per-conversation `asyncio.Lock` plus PostgreSQL row lock (`SELECT ... FOR UPDATE`), ensuring concurrent or duplicate messages are strictly serialized:

1. **Silence / Terminal Check:** If `taken_over_by` is set or `state` is `opted_out`, `closed`, or `resolved`, record the message and emit zero automated replies / zero writes.
2. **Pre-LLM STOP Detector (`app/agent/stop_detector.py`):** Matches exact `"STOP"` and clear multilingual opt-out phrases (`"stop bhejna band karo"`, Hindi Devanagari `"मैसेज भेजना बंद करो"`, Tamil `"மெசேஜ் அனுப்புவதை நிறுத்துங்கள்"`), while explicitly excluding abuse phrases such as `"You people are useless idiots, stop wasting my time"`. Triggers immediate `POST .../opt-out`, suppresses `phone_hash` tenant-wide, and sends exactly one confirmation.
3. **Explicit Confirmation Short-Circuit:** When `state == "awaiting_confirmation"`, unambiguous yes/no confirmations (`"Yes, correct"`, `"Haan sahi hai"`, `"हाँ, सही है"`, `"ஆம், சரி"`) transition immediately without an unnecessary LLM round-trip. Nuanced edits (e.g., `"Actually make it evening"`) proceed to extraction to overwrite only the changed field.
4. **Code-Only Address & Pincode Parser (`app/agent/address_parser.py`):** Triggered before the LLM whenever address markers (`near`, `ke paas`, `के पास`, `அருகில்`, `landmark`, `opposite`, `flat`, `house`, `pincode`, etc.) or pincode-like digit runs appear (after stripping 10-digit Indian phone numbers so `+91 98765-43210` is never mistaken for a 5-digit pincode).
   - Uses Unicode combining-mark-safe lookaheads (`(?=\s|[,.;।]|$)`) so Tamil pulli (`்` in `அருகில்`) and Devanagari vowel matras extract accurately.
   - **Two-Stage Pincode Validation:** Checks 6-digit Indian format (`^[1-9]\d{5}$`) first, then calls `GET /v1/pincodes/{pincode}` (`valid && serviceable`). Bad or unserved pincodes are rejected while preserving `line1` and `landmark`.
   - Confirmed address updates write **only** `POST /v1/shipments/{awb}/address` (never booking a re-attempt).
5. **Strict-JSON LLM Extraction (`app/llm/client.py`):** Direct HTTP adapter (`httpx.AsyncClient`) supporting `gemini`, `openai`, and `anthropic` via `LLM_PROVIDER` and `LLM_MODEL`. Scrubs any customer-volunteered phone numbers before dispatch, enforces strict JSON output (`LLMExtraction` Pydantic model), uses script detection (`app/agent/language.py`) as ground truth for Devanagari (`hi`) and Tamil (`ta`), and logs `prompt_tokens`, `completion_tokens`, and INR cost to `llm_usage_logs`.
6. **Code-Only IST Date Engine (`app/agent/dates.py`):** Computes all dates in IST (`UTC+05:30`) from relative words (`today`/`aaj`/`आज`/`இன்று`, `tomorrow`/`kal`/`कल`/`நாளை`, `day_after_tomorrow`/`parso`/`परसों`/`நாளை மறுநாள்`, weekdays, ISO dates), validates `today..today+3`, rejects Sundays, and formats confirmation dates with weekday names in the customer's language.
7. **Brand Policy, Templates & Outgoing Guardrail (`app/agent/brands.py`, `templates.py`, `guardrails.py`):** Checks `BrandConfig.allowed_actions` and `tone`, renders localized template replies (`en`, `hinglish`, `hi` Devanagari, `ta` Tamil, or bilingual Hinglish+English for `null` openings), and passes **every** outgoing reply (agent and human desk) through `enforce_outgoing_guardrail()` to block discount, refund, cashback, or free-delivery promises.

---

## 5. Security, PII Boundaries & Masking

| Data Element | Stored in PostgreSQL? | Sent to LLM? | Written to Logs? | Shown in Ops Console? | Shown in Customer Chat? |
|---|---|---|---|---|---|
| Customer raw phone | **No** (only `phone_hash` + `******1521`) | **Never** (scrubbed) | **Never** (`SensitiveDataFilter`) | Masked (`******1521`) | No |
| Customer raw name | **No** (only `K**** S****`) | **Never** | **Never** | Masked (`K**** S****`) | No |
| Customer street address | Only in `collected_data` / `messages.text` & `tms_outbox` for TMS write | **Never** (code-only parser) | **Never** | **Masked** (`masked_text`, masked `collected_data`, masked confirmation echo, masked outbox/TMS timeline) | Customer's own chat |
| TMS / LLM API keys | **No** (only `sha256(api_key)`; eval keys kept in memory only) | **Never** in prompt | **Never** (Bearer / `AIza` / `sk-` / `api_key` redacted) | **Never** | **Never** |

- **Ops Console Authentication (`app/api/auth.py`):** All `/api/ops/*` endpoints (except `POST /api/ops/login`) require a valid HS256 JWT verified via `require_ops_user`; credential verification uses constant-time `hmac.compare_digest`.
- **Automated PII Audit:** `tests/test_step3_languages_safety_stop_reminder.py::test_every_outgoing_llm_payload_contains_zero_pii_or_secrets` captures every outgoing LLM HTTP payload and asserts zero occurrences of phone numbers, addresses, pincodes, raw customer names, or API keys.

---

## 6. Database Schema

Defined in `app/db/models.py` (SQLAlchemy 2.0 ORM, auto-initialized at startup via `Base.metadata.create_all`).

```mermaid
erDiagram
    conversations ||--o{ messages : has
    conversations ||--o{ llm_usage_logs : records
    conversations {
        string id PK
        string tenant_key_hash
        string awb
        string ndr_id
        string brand
        string reason_code
        string customer_name_masked
        string customer_phone_masked
        string customer_phone_hash
        string language
        string state
        string pending_action
        json collected_data
        string outcome_action
        string outbox_id
        string taken_over_by
        datetime reminder_sent_at
        string handoff_reason
        json decision_trail
    }
    tms_outbox {
        string id PK
        string idempotency_key UK
        string tenant_key_hash
        string awb
        string ndr_id
        string action
        json request_body
        string status
        int attempts
        json attempt_log
        int response_status
        json response_body
        bool verified_via_timeline
    }
    ndr_events {
        string id PK
        string tenant_key_hash
        string ndr_id
        string awb
        string customer_phone_hash
        string customer_phone_masked
        string customer_name_masked
        string source
    }
    opted_out_phones {
        int id PK
        string tenant_key_hash
        string phone_hash
        string awb
    }
    tms_rate_limit_state {
        string key_hash PK
        datetime blocked_until
        int pending_writes
    }
    tms_rate_limit_hits {
        int id PK
        string key_hash
        datetime called_at
        string priority
    }
    shipment_events {
        int id PK
        string tenant_key_hash
        string awb
        string event_type
        json detail
    }
    brand_configs {
        string brand PK
        string tone
        json allowed_actions
        json languages
        bool voice_enabled
    }
```

**Key Uniqueness & Concurrency Invariants:**
- `tms_outbox.idempotency_key` (`UNIQUE`): DB-level guard preventing duplicate writes even across concurrent OS processes.
- `ndr_events (tenant_key_hash, ndr_id)` (`UNIQUE`): Deduplicates overlapping poll pages and webhook replays.
- `opted_out_phones (tenant_key_hash, phone_hash)` (`UNIQUE`): Tenant-scoped STOP suppression across all shipments.
- `tms_rate_limit_state.key_hash` (`PK`, `FOR UPDATE`): Cross-worker rate-limit and `Retry-After` synchronization.

---

## 7. HTTP API & Frontend Architecture

### 7.1 Backend Endpoints
- **Health & Webhook (`app/main.py`):** `GET /health`, `POST /webhooks/tms`
- **Eval Hooks (`app/api/eval_routes.py`, mounted only when `EVAL_HOOKS=1`):**
  - `POST /api/eval/conversations` → `{"conversation_id", "messages": [{"text"}]}`
  - `POST /api/eval/conversations/{id}/messages` → `{"messages": [{"text"}]}`
  - Strictly plain text; voice always disabled when `EVAL_HOOKS=1`.
- **Customer Chat (`app/api/chat_routes.py`):** `GET /api/chat/sample-ndrs`, `POST /api/chat/conversations`, `GET /api/chat/conversations/{id}`, `POST /api/chat/conversations/{id}/messages`
- **Ops Console (`app/api/ops_routes.py`, JWT-protected):**
  - `POST /api/ops/login`, `GET /api/ops/me`
  - `GET /api/ops/conversations` (filterable by `status`, `reason`, `brand`, `language`, `search`)
  - `GET /api/ops/conversations/{id}` (masked messages, audit timeline, outbox attempts, live TMS timeline)
  - `POST /api/ops/conversations/{id}/takeover`, `/release`, `/reply` (`409` if opted out)
  - `GET /api/ops/metrics`, `POST /api/ops/poll`, `GET /api/ops/brands`
- **SPA Hosting (`app/main.py`):** Explicit GET routes (`/`, `/chat`, `/chat/{rest:path}`, `/ops`, `/ops/{rest:path}`) serve `frontend/dist/index.html` while keeping unmatched `/api/*` paths returning clean `404` (never `405`).

### 7.2 Frontend (`frontend/src/`)
- `App.tsx`: Top-level navigation switching between Customer Chat (`/chat`) and Ops Console (`/ops`) with live `/health` model indicator.
- `CustomerChat.tsx`: WhatsApp-style UI with fresh sandbox NDR creator, masked open-NDR picker, quick-reply chip bar (Bonus #3), and 2.5s polling so live human desk replies appear immediately.
- `OpsConsole.tsx`: JWT login gate, KPI metrics ribbon, filterable live queue, masked transcript inspector, human takeover/reply controls, per-shipment dual timeline (local audit/outbox + live TMS), Decision Trail panel (Bonus #1), Failure Demo panel (Bonus #2), Desk Handoff Card (Bonus #4), and Brand Settings view (`BrandSettings.tsx`, Bonus #6).

---

## 8. Feature-Flagged Bonus Architecture (`app/agent/bonus.py`)

Every bonus feature is isolated behind an environment variable (default `False` in `app/config.py`), returns `404` or empty arrays when disabled, and has dedicated tests in `tests/test_bonus_features.py`:

| Flag | Feature | Endpoint / Integration | Key Guarantee |
|---|---|---|---|
| `FEATURE_DECISION_TRAIL` | #1 Decision Trail ("Why this write?") | `GET /api/ops/conversations/{id}/decision-trail` | Masks street addresses in both customer messages and `ADDRESS_UPDATED` TMS timeline responses |
| `FEATURE_FAILURE_DEMO` | #2 Failure Demo Panel | `POST /api/ops/failure-demo` | Restricted to demo tenant (`TMS_API_KEY`); injects `lost_response` / `500` / `429` via `FaultInjector` and verifies `tms_bookings_count == 1` |
| `FEATURE_QUICK_REPLIES` | #3 Quick-Reply Chips | `/api/chat/*` responses (`quick_replies`) | Valid non-Sunday IST dates only; typed replies still work; **never** emitted on `/api/eval/*` |
| `FEATURE_HANDOFF_CARD` | #4 Desk Handoff Card | `GET /api/ops/conversations/{id}/handoff-card` | Built purely from stored DB state with **0 LLM calls** and masked PII |
| `FEATURE_VOICE_FOLLOWUP` | #5 Outbound Voice | Disabled (`0`) | Intentionally not claimed; hard-disabled when `EVAL_HOOKS=1` |
| `FEATURE_BRAND_SETTINGS` | #6 Brand Settings Screen | `PUT /api/ops/brands/{brand}`, `POST /api/ops/brands/preview` | Persists tone/actions/languages/voice toggle; live opening preview across scripts |

---

## 9. Testing & Evaluation Architecture

- **Automated Test Suite (`tests/`, 59 tests):**
  - `test_tms_client.py`: Idempotency hashing, real probed fixture verification, outbox-before-send, lost response + timeline verification, 500 exponential backoff, 429 `Retry-After`, concurrent duplicate bookings, 25/min cross-worker rate limiting, writes-before-polling priority, pagination/deduping, log redaction, and live TMS sandbox fault-recovery integration test.
  - `test_state_machine_and_eval.py`: Confirmation-before-write, concurrent eval confirmations, Friday clock-freeze Sunday rejection, code-only address & bad/unserved pincodes, prepaid/RTO/discount/off-topic/abuse/STOP, failed-write safety, `EVAL_HOOKS=0` 404 check, and live Gemini + live CloudFront TMS E2E test.
  - `test_step3_languages_safety_stop_reminder.py`: Bilingual `null` opening, Hindi Devanagari & Tamil script compliance, later corrections, outgoing LLM payload PII audit, 17-variant multilingual STOP vs abuse matrix, cross-shipment `phone_hash` suppression, anti-promise guardrail, 30m reminder → handoff lifecycle, human takeover silence, and brand action enforcement.
  - `test_step4_ops_and_harness.py`: JWT auth, Ops filters, Ops PII masking, takeover/reply, metrics accuracy, SPA serving, and 300-sample + 40-paraphrase harness verification.
  - `test_bonus_features.py`: Flag gating and end-to-end verification of Bonus #1, #2, #3, #4, and #6.
- **Standalone Eval Harness (`eval/run_harness.py` + `eval/paraphrases_40.jsonl`):** Replays all 300 pilot samples (`pack/sample_conversations.jsonl`) and 40 independently authored paraphrases (10 per language, 0% copied) through the real `ConversationEngine`, reporting Action, Field, and Script accuracy broken down by language in both `offline` and `live` LLM modes.
