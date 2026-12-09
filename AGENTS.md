# FolioWatch Backend — Agent Instructions

FolioWatch is a **strictly read-only**, proactive AI portfolio monitoring agent for Indian equity investors (Zerodha). Deterministic Python code monitors live prices against cached holdings; the Gemini LLM wakes up only on verified market anomalies, scheduled briefings, or inbound user questions over WhatsApp.

## Before Any Task

1. Read `docs/INDEX.md` to locate the relevant section(s) of the spec.

2. Read those section(s) of `docs/backend-spec.md` in full.

3. Read the current task and its exact Acceptance Criteria (AC) in `TASKS.md`.

4. Execute **only** that single task. Do not peek ahead or pre-build later tasks.

## Stack

- **Runtime & API:** Python 3.12+, FastAPI, Uvicorn, APScheduler (managed with `uv` / `pyproject.toml`).

- **Database:** Hosted Supabase Postgres (region `ap-south-1`, Mumbai). Schema is version-controlled as sequential SQL files in `supabase/migrations/` and applied directly to the hosted Supabase project.

- **Broker (Read-Only):** Zerodha Kite Connect (`kiteconnect`) — used _strictly_ for OAuth session exchange and reading `holdings()` / `positions()`.

- **Market Data:** `yfinance` (NSE `.NS` tickers + indices) behind an abstract `MarketDataProvider` interface so paid Kite Connect quotes can be swapped in later without changing business logic.

- **AI Analyst:** Google Gemini API (`google-genai` SDK) — Flash model for intraday anomaly alerts, daily briefs, and 2-way chat; Pro model for Sunday weekly reviews, using Google Search grounding for live news and exchange filings.

- **Messaging:** Abstract `NotificationChannel` interface. Primary adapter: Meta WhatsApp Cloud API.

## Non-Negotiables

`python scripts/verify.py` automatically enforces rules **1, 2, 3, 4, 5, 13**. The remaining rules are strictly on you.

1.  **Absolute Read-Only Guarantee (Zero Order Execution):** No file in this repository may import, reference, wrap, or call any broker execution or account-mutation method (`place_order`, `modify_order`, `cancel_order`, `exit_order`, `place_gtt`, `modify_gtt`, `delete_gtt`, `convert_position`, `place_mf_order`, `cancel_mf_order`).

2.  **Zero LLM Calls in the Watchdog:** `app/watchdog/` must remain 100% deterministic math and rule evaluation. It must **never** import `google.genai` or `app.analyst`, or call any LLM. Gemini is invoked _only_ through `app/analyst/` after a trigger passes cooldown or a scheduled job fires.

3.  **RLS Enabled on Every Table:** Every `create table` statement in `supabase/migrations/` must be accompanied by `alter table <name> enable row level security;` in the same migration. Public `anon` and `authenticated` access to user, portfolio, credential, and alert tables must be denied.

4.  **Sequential, Immutable Migrations:** SQL migrations in `supabase/migrations/` use sequential prefixes (`0001_`, `0002_`, ...). **Never edit an already-applied migration** — always create a new numbered migration.

5.  **Single Database Access Module:** All Supabase client initialization and queries live exclusively in `app/db/client.py` and `app/db/repository.py`. No other file in `app/` may import `supabase`.

6.  **Mandatory Webhook Signature Verification:** Every inbound WhatsApp webhook (`POST /webhooks/whatsapp`) must verify the `X-Hub-Signature-256` HMAC-SHA256 signature against `WHATSAPP_APP_SECRET` using `hmac.compare_digest` _before_ parsing payloads, querying the DB, or invoking the LLM.

7.  **Broker Secrets Encrypted at Rest:** Zerodha `api_secret` and `access_token` fields must be encrypted via Fernet (`cryptography.fernet`) using `ENCRYPTION_KEY` before being written to Postgres, and decrypted only in memory inside `app/broker/`. Never log decrypted secrets, tokens, or raw API keys.

8.  **Zero Daily 2FA Friction (Cached Holdings Architecture):** The Watchdog and scheduled briefs must **always** read portfolio holdings from the Supabase `holdings` cache and fetch live prices from `MarketDataProvider`. They must **never** fail, crash, or skip alerts when a user's Zerodha `access_token` is expired.

9.  **Deterministic Alert Deduplication & Cooldowns:** Every intraday alert must generate a deterministic `dedupe_key` (`{user_id}:{symbol}:{ist_date}:{trigger_type}:t{tier}`). Re-running a watchdog tick must never send duplicate alerts within the cooldown window unless the price move escalates to a higher severity tier.

10. **Strict IST Timezone Discipline:** All market-hours checks (`09:15`–`15:30`), NSE holiday checks, trading dates, and scheduler cron triggers must explicitly use `ZoneInfo("Asia/Kolkata")`. Never use naive `datetime.now()` or assume server local timezone. Store all DB timestamps as UTC `timestamptz`.

11. **Messaging Channel Abstraction & Dry-Run Mode:** Business logic (`watchdog`, `scheduler`, `analyst`) must never call Meta WhatsApp HTTP endpoints directly — always call `NotificationChannel.send_message(...)`. When `DRY_RUN=true`, the channel must log the exact formatted message locally without making external HTTP calls.

12. **Factual Attribution Only (No Stock Tips or Price Predictions):** Prompts in `app/analyst/prompts.py` must strictly instruct Gemini to report verified price moves, rupee portfolio impact, sector comparison, and grounded news/filings. Never generate buy/sell recommendations or price target predictions.

13. **No Committed Secrets:** Never hardcode API keys, phone numbers, Zerodha credentials, or Supabase keys in source code or tests. All configuration loads through `app/config.py` (Pydantic `BaseSettings`) and is documented in `.env.example`.

14. **Per-User Error Isolation:** Any scheduled sweep (Watchdog ticks, morning/evening/weekly briefs) iterating over multiple users must isolate exceptions per user (`try/except` per user or `asyncio.gather(..., return_exceptions=True)`). One user's API or delivery error must never abort processing for other users.

15. **Server-Protected Internal Endpoints:** Any HTTP endpoint that manually triggers a watchdog run, brief, or admin sync must require a valid `X-Internal-Secret` header matching `INTERNAL_API_SECRET` via `hmac.compare_digest`.

16. **Cloud-Only Supabase (NO Docker / NO Local Supabase):** This project connects directly to the hosted Supabase Cloud project (`https://<project-ref>.supabase.co`). **Never** run `supabase init`, `supabase start`, `supabase db reset`, or any Docker commands. Write `.sql` migration files cleanly into `supabase/migrations/` for Git version control, and instruct the user to run them in the hosted Supabase Dashboard SQL Editor (or via `supabase db push` if they have linked the remote project). All `pytest` tests must run offline using mocks — never against a local Docker database.

## Workflow

- **One task per session.** Complete only the assigned task in `TASKS.md`, verify it, report the result, and stop. Do not begin the next task automatically.

- **No invention.** Stop and ask if `docs/backend-spec.md` is ambiguous or incomplete. **Do not invent tables, columns, routes, env vars, or dependencies** that are not in the spec.

- **Strict task scoping.** Do not create, refactor, or edit files outside the current task's scope.

- **Update `TASKS.md` only after verification passes.** Mark `[x]` on the task only when all Acceptance Criteria and `verify.py` checks pass cleanly.

## Repo Layout

```
foliowatch/
├── AGENTS.md                    # This file. Read every session.
├── TASKS.md                     # Ordered task list & checkpoints.
├── pyproject.toml               # Dependencies, ruff, pytest config.
├── .env.example                 # All required environment variables (no real values).
├── Dockerfile                   # Single-worker production container.
├── docs/
│   ├── INDEX.md                 # Spec section map. Read, never edit.
│   └── backend-spec.md          # Source of truth. Read, never edit.
├── supabase/
│   └── migrations/              # Numbered SQL migrations (0001_...sql) for Cloud Supabase.
├── app/
│   ├── main.py                  # FastAPI entrypoint & lifespan (starts scheduler).
│   ├── config.py                # Pydantic Settings loader.
│   ├── crypto.py                # Fernet encrypt/decrypt helpers for broker secrets.
│   ├── time_utils.py            # IST timezone, market-hours & NSE holiday helpers.
│   ├── db/
│   │   ├── client.py            # Supabase client init (ONLY module importing supabase).
│   │   ├── models.py            # Pydantic domain models.
│   │   └── repository.py        # All database read/write methods.
│   ├── broker/
│   │   └── zerodha.py           # Read-only Kite Connect OAuth + holdings/positions sync.
│   ├── market/
│   │   ├── base.py              # Abstract MarketDataProvider interface.
│   │   └── yfinance_provider.py # NSE ticker, benchmark & sector index fetcher.
│   ├── watchdog/
│   │   ├── rules.py             # Pure deterministic anomaly detection math.
│   │   └── runner.py            # Watchdog tick orchestrator + cooldown filtering.
│   ├── analyst/
│   │   ├── prompts.py           # Prompt templates (alert, morning, evening, weekly, chat).
│   │   └── gemini_agent.py      # Gemini Flash/Pro client with Google Search grounding.
│   ├── channels/
│   │   ├── base.py              # Abstract NotificationChannel interface + DRY_RUN wrapper.
│   │   └── whatsapp.py          # Meta WhatsApp Cloud API adapter + signature verification.
│   ├── scheduler/
│   │   └── jobs.py              # APScheduler job definitions (IST cron + watchdog interval).
│   └── routes/
│       ├── health.py            # GET /health
│       ├── sync.py              # Zerodha 1-tap OAuth login & callback routes.
│       ├── webhooks.py          # WhatsApp Cloud API verify & inbound chat webhook.
│       └── admin.py             # Secret-protected manual trigger endpoints for testing.
├── scripts/
│   ├── verify.py                # Master verification script (invariants + lint + tests).
│   └── rls_test.sql             # Manual RLS isolation & anon-denial verification script.
└── tests/                       # Pytest unit & integration tests (all external APIs mocked).

```

## Verification & Reporting

After completing any task, run:

```
python scripts/verify.py

```

1. **Paste the complete, unedited command output** into the chat — never summarize or paraphrase test results.

2. **State explicitly** which Acceptance Criteria from `TASKS.md` were verified and how.

3. **If any check fails, STOP and report the failure** rather than bypassing the check, loosening a test, or weakening an invariant.

4. **If the spec appears self-contradictory or unsafe, STOP and flag it** immediately before writing code.
