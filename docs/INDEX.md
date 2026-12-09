# FolioWatch Spec Index

Find the section you need for your current task in `TASKS.md`, read it in full, then implement only that task.

---

## Available Now

| Need                                                                    | File                   | Section |
| :---------------------------------------------------------------------- | :--------------------- | :------ |
| System overview, data flow, core invariants                             | `docs/backend-spec.md` | §0      |
| Project setup, dependencies, `.env` vars, local dev                     | `docs/backend-spec.md` | §1      |
| Database schema — tables, columns, constraints, indexes                 | `docs/backend-spec.md` | §2      |
| Row Level Security (RLS) policies & isolation test                      | `docs/backend-spec.md` | §3      |
| Core utilities — Pydantic settings, Fernet crypto, IST & NSE holidays   | `docs/backend-spec.md` | §4      |
| Database client, domain models & repository layer                       | `docs/backend-spec.md` | §5      |
| Zerodha Kite Connect read-only OAuth & holdings sync                    | `docs/backend-spec.md` | §6      |
| Market data provider (`yfinance`), benchmarks & sector mapping          | `docs/backend-spec.md` | §7      |
| Deterministic Watchdog — anomaly rules, cooldowns & deduplication       | `docs/backend-spec.md` | §8      |
| Gemini AI Analyst — Flash/Pro models, grounding, prompts & 2-way chat   | `docs/backend-spec.md` | §9      |
| Notification channels, `DRY_RUN`, WhatsApp Cloud API & webhook security | `docs/backend-spec.md` | §10     |
| APScheduler IST jobs, FastAPI lifespan, health & admin routes           | `docs/backend-spec.md` | §11     |
| Verification script (`scripts/verify.py`), test suite & deployment      | `docs/backend-spec.md` | §12     |
| Non-negotiables (enforcement matrix)                                    | `docs/backend-spec.md` | §13     |

---

## Deferred / Not Yet Added to This Repo

Do **not** invent, stub, or build these unless explicitly instructed in a future task. If a current task appears to depend on any of these, stop and ask.

| Scope                                   | Future File                | Notes                                                                  |
| :-------------------------------------- | :------------------------- | :--------------------------------------------------------------------- |
| Telegram Bot adapter (fallback channel) | `docs/telegram-spec.md`    | Plugs into `NotificationChannel` interface if client opts for Telegram |
| `ntfy.sh` iPhone push adapter           | `docs/ntfy-spec.md`        | Optional urgent-alert companion channel                                |
| Paid Kite Connect live WebSocket quotes | `docs/kite-quotes-spec.md` | Future swap-in for `MarketDataProvider` (replaces `yfinance`)          |
| Zerodha Contract Note email auto-parser | `docs/email-sync-spec.md`  | Optional zero-tap holdings sync via forwarded trade emails             |
| Optional Web Dashboard (React/Vite)     | `docs/frontend-spec.md`    | Not part of backend v1; WhatsApp is the primary user interface         |
