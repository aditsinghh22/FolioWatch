# FolioWatch Backend — Build Tasks

**Rules:** One task per session. Read `docs/INDEX.md` → read the matching `docs/backend-spec.md` section in full → implement only that task → run `python scripts/verify.py` and paste the complete output → commit → `/clear`.

**Database Rule:** No Docker, no local Supabase. SQL migrations are written to `supabase/migrations/` and applied directly in the hosted Supabase Dashboard SQL Editor.

---

## Phase 0 — Project Scaffold & Verification Gate

- [x] **T01** Project scaffold: `pyproject.toml`, `.env.example`, `.gitignore`, empty package `__init__.py` files per `AGENTS.md` layout, and `scripts/verify.py` — spec §1, §12.1.
    - **AC:** `uv sync --extra dev` succeeds; `python scripts/verify.py` runs all invariant scans, `ruff`, and `pytest` cleanly and exits `0`.

---

## Phase 1 — Database Schema & Security (Hosted Supabase)

- [x] **T02** `supabase/migrations/0001_extensions.sql` + `0002_users_and_credentials.sql` — spec §2.
    - **AC:** `python scripts/verify.py` passes migration numbering and RLS checks.
- [x] **T03** `supabase/migrations/0003_portfolio_and_market.sql` + `0004_alerts_and_chat.sql` — spec §2.
    - **AC:** `python scripts/verify.py` passes migration numbering and RLS checks.
- [x] **T04** `supabase/migrations/0005_rls_policies.sql` + `scripts/rls_test.sql` — spec §3.
    - **AC:** `python scripts/verify.py` passes.
- [x] **T05** **⚠ MANUAL CHECKPOINT (Hosted Supabase):** Run `0001`–`0005` in order inside the hosted Supabase Dashboard → SQL Editor, then run `scripts/rls_test.sql`. Confirm `anon` and `authenticated` roles return `0` rows on all 7 tables and teardown succeeds. **DO NOT PROCEED UNTIL THIS PASSES.**

---

## Phase 2 — Core Utilities & Database Layer

- [x] **T06** `app/config.py`, `app/crypto.py`, `app/time_utils.py` + `tests/test_crypto.py`, `tests/test_time_utils.py` — spec §4.
    - **AC:** Fernet round-trip & invalid-token tests pass; IST market hours (`09:14`, `09:15`, `15:30`, `15:31`), weekends, NSE holidays, and `next_zerodha_expiry_utc` tests pass; `verify.py` exits `0`.
- [ ] **T07** `app/db/client.py`, `app/db/models.py`, `app/db/repository.py` + unit tests with mocked Supabase client — spec §5.
    - **AC:** Only `app/db/client.py` imports `supabase`; `apply_manual_trade` weighted-average math (buy + partial sell + full exit) is unit-tested; `verify.py` exits `0`.

---

## Phase 3 — Broker (Read-Only) & Market Data

- [ ] **T08** `app/broker/zerodha.py` + `app/routes/sync.py` + `tests/test_zerodha_sync.py` — spec §6.
    - **AC:** Holdings + CNC delivery positions merge correctly, F&O/MIS ignored, expired OAuth state returns `403`, zero forbidden Kite execution methods exist; `verify.py` exits `0`.
- [ ] **T09** `app/market/base.py` + `app/market/yfinance_provider.py` + unit tests (mocked `yfinance`) — spec §7.
    - **AC:** Translates NSE symbols to `.NS`, computes `day_change_pct` and `avg_volume_20d`, fetches Nifty 50 / VIX / sector indices, and skips bad/NaN tickers without crashing; `verify.py` exits `0`.

---

## Phase 4 — Deterministic Watchdog (Zero LLM)

- [ ] **T10** `app/watchdog/rules.py` + `app/watchdog/runner.py` + `tests/test_watchdog_rules.py` — spec §8.
    - **AC:** All 4 rules (`intraday_pct`, `rapid_move`, `inr_impact`, `volume_spike`), `< ₹1,000` dust guard, deterministic `dedupe_key`, cooldown suppression, and tier escalation (`-3%` → `-5%`) pass unit tests; `verify.py` confirms zero `google.genai`/`app.analyst` imports in `app/watchdog/`.

---

## Phase 5 — Gemini AI Analyst

- [ ] **T11** `app/analyst/prompts.py` + `app/analyst/gemini_agent.py` + `tests/test_analyst_and_chat.py` — spec §9.
    - **AC:** Flash/Pro model routing, Google Search grounding tool wiring, English/Hinglish prompt selection, `"sync"` fast-path (no LLM), and `"Bought 20 TCS at 3950"` structured JSON intent parsing pass mocked unit tests; `verify.py` exits `0`.

---

## Phase 6 — WhatsApp Cloud API & Webhooks

- [ ] **T12** `app/channels/base.py` + `app/channels/whatsapp.py` + `app/routes/webhooks.py` + `tests/test_whatsapp_webhook.py` — spec §10.
    - **AC:** `DRY_RUN=true` logs locally with zero HTTP calls; 24-hour window switches between free-form text and Meta template; valid vs invalid `X-Hub-Signature-256` returns `200` vs `403`; duplicate `wa_message_id` is ignored idempotently; `verify.py` exits `0`.

---

## Phase 7 — Scheduler, App Wiring & Live Sandbox Check

- [ ] **T13** `app/scheduler/jobs.py`, `app/routes/health.py`, `app/routes/admin.py`, `app/main.py`, `Dockerfile` + `tests/test_admin_routes.py` — spec §11, §12.3.
    - **AC:** `GET /health` returns IST time & market status; `/admin/*` returns `403` without valid `X-Internal-Secret`; APScheduler registers all 5 IST jobs inside FastAPI lifespan; `Dockerfile` runs `--workers 1`; `verify.py` exits `0`.
- [ ] **T14** **⚠ MANUAL E2E CHECKPOINT (Live Cloud Test):**
    1. Fill `.env` with your hosted Supabase URL + service role key, Gemini API key, Fernet key, and Meta Free Test Number credentials (`DRY_RUN=false`).
    2. Insert your user row + encrypted Zerodha API key/secret into Supabase, run `uvicorn app.main:app --port 8000`, and trigger `POST /admin/sync-link/{user_id}` to complete 1-tap Zerodha sync.
    3. Trigger `POST /admin/run-watchdog?force=true` and `POST /admin/run-brief/post_market` and confirm real WhatsApp messages arrive on your phone.
