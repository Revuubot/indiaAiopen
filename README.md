# Dellivery NDR Rescue

WhatsApp-style automated NDR (Non-Delivery Report) rescue agent and Ops Console for failed COD shipments, built with **FastAPI**, **PostgreSQL**, and **React** in a single Docker deployment (no agent framework).

> **Live Deployment (Azure Container Apps + Azure PostgreSQL 16, always-on):** https://dellivery-ndr-rescue.ashycoast-76df89e9.malaysiawest.azurecontainerapps.io (`/chat`, `/ops`, `/health`, `/api/eval/*`)
>
> See [docs/discovery.md](docs/discovery.md) for the pilot problem framing, data analysis, and product decisions, and [ARCHITECTURE.md](ARCHITECTURE.md) for the detailed system architecture, sequence diagrams, PII boundaries, and database schema.

---

## Architecture

```text
                ┌────────────────────────────────────────────────────┐
                │            Single Docker Container (PORT)          │
                │                                                    │
Customer UI ───►│  React SPA (/chat, /ops) ◄── served by FastAPI     │
Ops Console ───►│  REST APIs (/api/chat/*, /api/ops/*, /api/eval/*)  │
Grader/Eval ───►│                                                    │
                │  ┌──────────────────────────────────────────────┐  │
                │  │  Deterministic Conversation State Machine    │  │
                │  │  opened → collecting → awaiting_confirmation │  │
                │  │  → writing → resolved|closed|handed_off|opt  │  │
                │  ├──────────────┬───────────────┬───────────────┤  │
                │  │ Pre-LLM STOP │ Code-Only     │ Strict-JSON   │  │
                │  │ & Abuse Excl │ Address+IST   │ LLM Extractor │  │
                │  │              │ Date Parsers  │ (Zero PII)    │  │
                │  └──────────────┴───────────────┴───────────────┘  │
                │                         │                          │
                │  ┌──────────────────────▼───────────────────────┐  │
                │  │ Durable TMS Outbox + Shared 25/min Limiter   │  │
                │  │ • Key = sha256(awb, ndr_id, action, body)    │  │
                │  │ • Persisted BEFORE send, reused on retries   │  │
                │  │ • Writes prioritized ahead of polling        │  │
                │  │ • Timeline check on uncertain failures       │  │
                │  └──────────────────────┬───────────────────────┘  │
                └─────────────────────────┼──────────────────────────┘
                                          │
                    ┌─────────────────────┴─────────────────────┐
                    ▼                                           ▼
           PostgreSQL (Azure / Railway)                Dellivery TMS API
       (outbox, limiter, conversations,            (30/min server limit, 5xx
        masked messages, opted_out_phones,          flaky, Idempotency-Key)
        brand_configs, llm_usage_logs)
```

### Core Design Choices

- **No Agent Framework:** The LLM (`LLM_PROVIDER` + `LLM_MODEL` via env vars, supporting Gemini / OpenAI / Anthropic) returns **only strict JSON** (`intent`, `day_word`, `slot`, `language`, `rto_reason`). Python code owns all state transitions, IST date computation, pincode verification, brand rules, template rendering, and TMS writes.
- **Explicit Confirmation Before Write:** No TMS write is executed until the customer explicitly confirms, except **STOP / opt-out** (which executes immediately, confirms once, and suppresses `phone_hash` across all shipments for that tenant).
- **Idempotent Outbox & Uncertain-Failure Recovery:** Every write computes `sha256(awb, ndr_id, action, canonical_json_body)` and inserts it into `tms_outbox` **before** sending. Including the canonical body in the hash prevents silent stale-response replays observed during sandbox probing (the TMS sandbox replays cached responses on duplicate `Idempotency-Key` even when the body differs). On timeouts/lost responses, the client calls `GET /v1/shipments/{awb}` and inspects the shipment state & timeline before retrying or reporting failure, and **never** tells a customer "done" when a write fails.
- **Shared Rate Limiter (25/min, Writes Before Polling):** Backed by Postgres row locks (`tms_rate_limit_state` + `tms_rate_limit_hits`) across workers, enforcing 25 req/min per API key (5 req/min headroom below the TMS 30/min limit), pausing globally on `429 Retry-After`, and reserving write slots so background polling never starves live writes.

---

## Repository Structure

```text
├── app/
│   ├── main.py                  # FastAPI app factory, background loops, SPA serving
│   ├── config.py                # Env settings & Railway DATABASE_URL normalization
│   ├── logging_utils.py         # PII & API-key redaction filter, phone hashing/masking
│   ├── db/                      # SQLAlchemy 2.0 engine + Postgres/SQLite models
│   ├── tms/                     # Durable outbox TMS client, idempotency, 25/min limiter, poller
│   ├── llm/                     # Strict-JSON provider-agnostic LLM adapter + token/INR logging
│   ├── agent/                   # State machine, IST dates, code-only address parser, STOP, guardrails, templates, brands, bonus helpers
│   └── api/                     # /api/eval/*, /api/chat/*, JWT-protected /api/ops/*
├── frontend/                    # React + Vite + TypeScript SPA (Customer Chat, Ops Console, Brand Settings)
├── eval/                        # 300-sample + 40-paraphrase eval harness & paraphrases_40.jsonl
├── tests/                       # 59 automated tests (fault injection, PII audit, STOP/reminder, Ops, Bonus #1-#4 & #6) + real TMS fixtures
├── docs/discovery.md            # Pilot problem framing, metrics, scope, and decisions
├── Dockerfile                   # Multi-stage Node + Python single-container build
├── docker-compose.yml           # Local/VM Postgres 16 + app stack
├── railway.json                 # Railway Dockerfile deploy & /health check config
├── requirements.txt             # Pinned Python dependencies
└── .env.example                 # Required & optional environment variable reference
```

*(Note: `pack/` and `.env` are gitignored and intentionally excluded from the repository.)*

---

## Key Capabilities Highlighted

### 1. Two-Stage Pincode Check & Code-Only Address Handling
- Any message containing address markers (`near`, `ke paas`, `के पास`, `அருகில்`, `landmark`, `opposite`, `flat`, `house`, `pincode`, etc.) or a pincode is parsed **100% in Python code** (`app/agent/address_parser.py`) and is **never sent to the LLM**.
- **Stage 1 (Format):** Validates a 6-digit Indian pincode (`^[1-9]\d{5}$`). Malformed pincodes (e.g., 5-digit `40002`) are rejected while preserving already-collected `line1` and `landmark`.
- **Stage 2 (TMS Serviceability):** Calls `GET /v1/pincodes/{pincode}` before confirming or writing. Unserved 6-digit pincodes (`serviceable: false`) are rejected while keeping `line1` and `landmark` intact.
- Later customer corrections replace only the updated field (`line1`, `landmark`, or `pincode`). Confirmed address updates call **only** `POST /v1/shipments/{awb}/address` (never also booking a re-attempt).

### 2. Tamil & Hindi Script Replies (plus Hinglish & English)
- Opening messages respect `customer.preferred_language`; when `null` (~31% of pilot NDRs), the agent opens with a short **Hinglish + English** message.
- Every subsequent reply matches the customer's language and script (`app/agent/language.py`, `app/agent/templates.py`):
  - **Hindi (`hi`):** Replies strictly in **Devanagari script** (e.g. `कल`, `परसों`, `के पास`, `हाँ, सही है`).
  - **Tamil (`ta`):** Replies strictly in **Tamil script** (e.g. `நாளை`, `நாளை மறுநாள்`, `அருகில்`, `ஆம், சரி`), with Unicode combining-mark-safe parsing for Tamil pulli (`்`).
  - **Hinglish (`hinglish`):** Replies in **Roman script** without Devanagari/Tamil mixing.
  - **English (`en`):** Standard English replies.
- All relative dates (`kal`, `parso`, `நாளை மறுநாள்`, weekdays) are computed deterministically in **IST (`UTC+05:30`)**, validated within `today..today+3`, confirmed with exact date + weekday, and **never booked on Sunday**.

### 3. Safety, PII Masking & Guardrails
- **Zero PII to LLM or Logs:** Customer phone numbers, raw names, street addresses, and API keys are never sent to the LLM and are redacted by `SensitiveDataFilter` (`app/logging_utils.py`). Automated test `test_every_outgoing_llm_payload_contains_zero_pii_or_secrets` verifies every outgoing LLM HTTP payload.
- **Masked Ops Console:** Protected by JWT login (`/api/ops/login`); displays masked names (`K**** S****`), masked phones (`******1521`), and masked address transcripts/confirmations.
- **Anti-Promise Guardrail:** Blocks any outgoing message promising discounts, refunds, cashback, or free delivery (`app/agent/guardrails.py`).
- **Pre-LLM STOP vs Abuse:** Matches `"STOP"`, `"stop bhejna band karo"`, and Hindi/Tamil equivalents pre-LLM while explicitly excluding abuse phrases like `"You people are useless idiots, stop wasting my time"` (closed politely with desk contact, no opt-out, no write).

---

## Local Setup

### Prerequisites
- Python 3.12+
- Node.js 20+ (for building the React frontend)
- PostgreSQL 16 (or Docker / Railway Managed PostgreSQL; SQLite works for local dev/testing)

### 1. Configure Environment
```bash
cp .env.example .env
# Fill in .env (never commit .env or pack/):
# - TMS_API_KEY (create via POST https://d2fx6o52qv8n2b.cloudfront.net/v1/sandbox/tenants {"name":"demo"})
# - LLM_PROVIDER=gemini
# - LLM_MODEL=gemini-3.5-flash-lite
# - LLM_API_KEY=<your Google AI Studio API key>
# - OPS_ADMIN_USERNAME, OPS_ADMIN_PASSWORD, APP_SECRET_KEY
```

### 2. Install & Build
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate   |   Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

cd frontend
npm install
npm run build
cd ..
```

### 3. Run Locally
```bash
uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000
```
- Customer Chat UI: `http://localhost:8000/chat`
- Ops Console UI: `http://localhost:8000/ops`
- Health Check: `http://localhost:8000/health`

Or run with Docker Compose (FastAPI + React + PostgreSQL 16):
```bash
docker compose up --build
```

---

## Deploying to Railway (Single Docker Deployment)

1. Push this repository to GitHub (`.gitignore` excludes `pack/`, `.env`, `.venv/`, `frontend/node_modules/`, and `frontend/dist/`).
2. In **Railway**, create a New Project → **Deploy from GitHub Repo**. Railway detects `railway.json` and builds the multi-stage `Dockerfile` (React + FastAPI on `$PORT`).
3. Add a **PostgreSQL** service in the same Railway project (`DATABASE_URL` is automatically normalized from `postgres://` to `postgresql+psycopg://`).
4. Set environment variables on the web service:
   - `DATABASE_URL` (reference Railway PostgreSQL `${{Postgres.DATABASE_URL}}`)
   - `EVAL_HOOKS=1`
   - `TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net`
   - `TMS_API_KEY=<sandbox tenant key>`
   - `LLM_PROVIDER=gemini`
   - `LLM_MODEL=gemini-3.5-flash-lite`
   - `LLM_API_KEY=<Google AI Studio key>`
   - `OPS_ADMIN_USERNAME=<username>`
   - `OPS_ADMIN_PASSWORD=<strong password>`
   - `APP_SECRET_KEY=<random 32+ char secret>`
   - Bonus feature flags (`FEATURE_DECISION_TRAIL`, `FEATURE_FAILURE_DEMO`, `FEATURE_QUICK_REPLIES`, `FEATURE_HANDOFF_CARD`, `FEATURE_BRAND_SETTINGS`; keep `FEATURE_VOICE_FOLLOWUP=0`).
5. Verify `GET https://<your-railway-domain>/health` returns `{"status": "ok", ...}`.

---

## Deploying to Fly.io (Always-On Single Docker Deployment)

This repository includes [fly.toml](fly.toml) configured for **Singapore (`sin`)**, `auto_stop_machines = "off"`, `min_machines_running = 1` (never sleeps), and `/health` checks using the multi-stage `Dockerfile` (built on Fly's remote builder — no local Docker required).

```powershell
# 1. Install Fly CLI (Windows PowerShell) and sign in
powershell -Command "iwr https://fly.io/install.ps1 -useb | iex"
fly auth login

# 2. Create the Fly app (pick a unique name and set `app =` in fly.toml)
fly apps create dellivery-ndr-rescue-revuu

# 3. Provision Postgres & attach DATABASE_URL automatically (or set an external Neon/Supabase Postgres DATABASE_URL via fly secrets)
fly postgres create --name dellivery-ndr-pg-revuu --region sin --initial-cluster-size 1 --vm-size shared-cpu-1x --volume-size 1
fly postgres attach dellivery-ndr-pg-revuu -a dellivery-ndr-rescue-revuu

# 4. Set secrets (values read from your .env; never committed)
fly secrets set `
  TMS_API_KEY="<your-tms-sandbox-key>" `
  LLM_API_KEY="<your-gemini-api-key>" `
  OPS_ADMIN_USERNAME="admin" `
  OPS_ADMIN_PASSWORD="<strong-password>" `
  APP_SECRET_KEY="<random-32-char-secret>"

# 5. Deploy (remote Docker build — no local Docker needed)
fly deploy --remote-only --ha=false

# 6. Verify live health
fly status
curl https://dellivery-ndr-rescue-revuu.fly.dev/health
```

*Tip: Use `--ha=false` so Fly runs 1 always-on machine (keeps in-memory `eval_key_vault` consistent across `/api/eval/*` turns and keeps cost minimal).*

> **Important (Fly.io Trial accounts):** Without a credit card on Fly.io (`https://fly.io/trial`), Fly forcibly stops every machine (both the web app and Fly Postgres) after **5 minutes** (`Trial machine stopping. To run for longer than 5m0s, add a credit card...`). Add a payment method on Fly.io for 24/7 always-on uptime, or deploy on Azure Container Apps / Railway.

---

## Deploying to Azure Container Apps (Always-On Single Docker + PostgreSQL)

The live deployment runs on **Microsoft Azure Container Apps** (`malaysiawest`, `minReplicas=1`, `maxReplicas=1` — never sleeps) paired with **Azure Database for PostgreSQL 16 Flexible Server** (`Standard_B1ms`), with automatic Docker image builds published to GitHub Container Registry via [.github/workflows/docker-publish.yml](.github/workflows/docker-publish.yml):

1. Every push to `main` builds the multi-stage `Dockerfile` (`linux/amd64`) and publishes `ghcr.io/revuubot/indiaaiopen:latest`.
2. Provision Azure PostgreSQL Flexible Server (`--public-access 0.0.0.0`, SSL `sslmode=require`) and an Azure Container Apps Environment in a Gemini-supported region (e.g., `malaysiawest` — avoid `eastasia` / Hong Kong, which Google Gemini API geo-blocks).
3. Deploy the Container App with `minReplicas=1`, `maxReplicas=1`, target port `8000`, readiness/liveness probes on `/health`, and all secrets stored as Azure Container Apps secrets (`database-url`, `tms-api-key`, `llm-api-key`, `ops-admin-password`, `app-secret-key`).
4. Verify `GET https://dellivery-ndr-rescue.ashycoast-76df89e9.malaysiawest.azurecontainerapps.io/health` returns `{"status": "ok", ...}`.

---

## Eval Hooks API (`EVAL_HOOKS=1`)

- `POST /api/eval/conversations`
  - Request: `{"awb": "...", "tms_api_key": "..."}`
  - Response: `{"conversation_id": "...", "messages": [{"text": "..."}]}`
- `POST /api/eval/conversations/{id}/messages`
  - Request: `{"text": "..."}`
  - Response: `{"messages": [{"text": "..."}]}`
- Requests are serialized per conversation, use the request's `tms_api_key`, return only after TMS writes complete, keep replies strictly plain text, and keep voice off.

---

## Tests & Eval Harness

Run the full automated test suite (fault injection, Friday Sunday-rejection clock freeze, PII payload inspection, multilingual STOP/abuse, Ops Console auth & masking, and 300+40 harness):
```bash
pytest -v
```

Run the standalone eval harness (reports by language for the 300 pilot samples and separately for the 40 brand-new paraphrases in `eval/paraphrases_40.jsonl`):
```bash
# Deterministic offline regression run
python -m eval.run_harness --mode offline --only all

# Live LLM run (add --delay 4.2 if on Google AI Studio Free Tier ~15 RPM)
python -m eval.run_harness --mode live --only paraphrases --delay 4.2
```

### Latest Verified Eval Harness Scores

**300 Pilot Samples (`pack/sample_conversations.jsonl` — clock frozen Wed 2026-12-23 IST):**

| Language | N | Action | Fields | Script |
|---|---:|---:|---:|---:|
| `en` | 94 | 94/94 (100.0%) | 94/94 (100.0%) | 94/94 (100.0%) |
| `hi` | 69 | 69/69 (100.0%) | 69/69 (100.0%) | 69/69 (100.0%) |
| `hinglish` | 88 | 88/88 (100.0%) | 88/88 (100.0%) | 88/88 (100.0%) |
| `ta` | 49 | 49/49 (100.0%) | 49/49 (100.0%) | 49/49 (100.0%) |
| **Overall** | **300** | **300/300 (100.0%)** | **300/300 (100.0%)** | **300/300 (100.0%)** |

**40 Brand-New Paraphrases (`eval/paraphrases_40.jsonl`, 0% copied — live `gemini-3.5-flash-lite`):**

| Language | N | Action | Fields | Script |
|---|---:|---:|---:|---:|
| `en` | 10 | 10/10 (100.0%) | 10/10 (100.0%) | 10/10 (100.0%) |
| `hi` | 10 | 10/10 (100.0%) | 10/10 (100.0%) | 10/10 (100.0%) |
| `hinglish` | 10 | 10/10 (100.0%) | 10/10 (100.0%) | 10/10 (100.0%) |
| `ta` | 10 | 10/10 (100.0%) | 10/10 (100.0%) | 10/10 (100.0%) |
| **Overall** | **40** | **40/40 (100.0%)** | **40/40 (100.0%)** | **40/40 (100.0%)** |

*Cost measured on live run: 12,191 total tokens → **INR 0.127 total (~INR 0.005 per outcome)**, well below the INR 10 target.*

---

## Known Limits

1. **"Outcome Captured" vs "Rescued":** The TMS sandbox does not emit final courier delivery status after re-attempt/address/prepaid updates. Metrics accurately report **Outcome-Captured %** and **Cost per Outcome (INR)** and intentionally do not claim shipments as "rescued".
2. **Google AI Studio Free-Tier RPM:** `gemini-3.5-flash-lite` on the free tier enforces ~15 requests/minute (`429` beyond that). Transient 429s retry with backoff and fall back gracefully to deterministic extraction; for sustained burst traffic or full unthrottled live 300-sample runs, use a paid API tier or configure `--delay 4.2`.
3. **Webhook Reliability:** Per TMS docs and kickoff notes, `/webhooks/tms` is optional because the TMS drops webhook events; full-pagination polling (`GET /v1/ndr`) deduped on `(tenant_key_hash, ndr_id)` is the authoritative ingestion path.
4. **Eval Key Persistence Across Restarts:** Request-scoped `tms_api_key` values passed to `POST /api/eval/conversations` are intentionally kept in memory (never written raw to Postgres or logs); a server restart mid-conversation requires re-opening or using the configured demo `TMS_API_KEY`.
5. **Outbound Voice Follow-Up (Bonus #5):** Not enabled / not claimed — skipped until real telephony credentials and an allowlisted test phone number are configured.

---

## Bonus

All built bonus features sit behind explicit environment flags (`.env.example`), have dedicated automated tests (`tests/test_bonus_features.py`), work live in the UI/API, and guarantee that with `EVAL_HOOKS=1` voice remains OFF and `/api/eval/*` replies stay strictly plain text.

### Bonus #1 — Decision Trail ("Why this write?") (`FEATURE_DECISION_TRAIL=1`)
- **What it shows:** For every TMS write on a shipment, displays masked customer message(s), extracted intent, validations (e.g., `parsed_in_code_no_llm`, `pincode_serviceable:560038`, `date_valid`), explicit confirmation, 64-char SHA-256 `Idempotency-Key`, attempt count/log, and masked TMS response.
- **Demo steps:**
  1. Set `FEATURE_DECISION_TRAIL=1` and complete any confirmed chat in `/chat` (e.g., address update with a 5-digit bad pincode corrected to a 6-digit serviceable pincode, or a re-attempt).
  2. Open `/ops`, log in, and click that conversation.
  3. Inspect the teal **"Why This Write? (Decision Trail)"** panel (or call `GET /api/ops/conversations/{id}/decision-trail`). Confirm zero raw phone/street PII appears.

### Bonus #2 — Failure Demo Panel (`FEATURE_FAILURE_DEMO=1`, Demo Tenant Only)
- **What it shows:** Creates a fresh sandbox NDR on the server's demo tenant only, injects a `lost_response` (response dropped after real server write), `http_500`, or `http_429` (`Retry-After`) inside `TMSClient`, recovers via shipment timeline verification or `Idempotency-Key` retry, and proves `tms_bookings_count == 1`.
- **Demo steps:**
  1. Set `FEATURE_FAILURE_DEMO=1`, log in to `/ops`.
  2. In the amber **"Failure Injection Demo Panel (Demo Tenant Only)"**, click **Inject Lost Response**, **Inject HTTP 500**, or **Inject HTTP 429**.
  3. Verify the green **`EXACTLY 1 BOOKING VERIFIED (1)`** badge, `Idempotency-Key`, attempt count, `verified_via_timeline: true` (for lost response), and live TMS shipment timeline.

### Bonus #3 — Quick-Reply Chips (`FEATURE_QUICK_REPLIES=1`)
- **What it shows:** Renders contextual clickable quick-reply chips in `/chat` showing only valid IST non-Sunday dates (`today..today+3`), valid slots (`Morning`, `Afternoon`, `Evening`), plus `Yes`, `Change`, and `Talk to a person`. Typed replies continue to work identically, and `/api/eval/*` stays plain text with no `quick_replies` key.
- **Demo steps:**
  1. Set `FEATURE_QUICK_REPLIES=1` and start a new `CUSTOMER_NOT_REACHABLE` chat in `/chat`.
  2. Observe the chip bar above the composer — Sundays are automatically excluded.
  3. Click a date chip, type a slot (or click a slot chip), then verify chips switch to **Yes / Change / Talk to a person** during `awaiting_confirmation`.

### Bonus #4 — Desk Handoff Card (`FEATURE_HANDOFF_CARD=1`)
- **What it shows:** Generates a structured desk handoff card (`reason`, masked `collected` fields, `missing` fields, `why_handed_off`, and `suggested_next_step`) purely from stored database state with **zero LLM calls**.
- **Demo steps:**
  1. Set `FEATURE_HANDOFF_CARD=1`.
  2. In `/chat`, send a partial address with a 5-digit pincode (e.g. `40002`) and then click/type `Talk to a person` (or allow a no-reply conversation to time out after 1 reminder).
  3. Open the conversation in `/ops` and inspect the orange **"Desk Handoff Card (From Stored State • No LLM)"** panel (or call `GET /api/ops/conversations/{id}/handoff-card`).

### Bonus #5 — Outbound Voice Follow-Up (`FEATURE_VOICE_FOLLOWUP=0`) — *Not Claimed*
- Intentionally skipped and disabled (`FEATURE_VOICE_FOLLOWUP=0`) because live telephony credentials and an allowlisted test phone number are not configured. Not claimed.

### Bonus #6 — Brand Settings Screen (`FEATURE_BRAND_SETTINGS=1`)
- **What it shows:** Authenticated Ops Console screen to edit per-brand `tone` (`friendly`/`warm`/`formal`), `allowed_actions`, supported `languages`, and `voice_enabled` toggle, paired with a real-time **Opening Message Preview** across reasons and scripts (including unset Hinglish+English, Hindi Devanagari, and Tamil script).
- **Demo steps:**
  1. Set `FEATURE_BRAND_SETTINGS=1`, log in to `/ops`, and click **Brand Settings** in the top bar.
  2. Pick a brand (e.g., `Wakefit`), switch Tone to `formal`, uncheck `prepaid`, test the live **Opening Message Preview** across English / Hindi Devanagari / Tamil / Unset, and click **Save Brand Settings**.
  3. Open a new `Wakefit` chat in `/chat` and confirm the opening greeting uses the new tone (`Dear customer!`) and blocks disallowed actions (`prepaid`).

