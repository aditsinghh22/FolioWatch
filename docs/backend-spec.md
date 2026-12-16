# FolioWatch — Backend Specification (v1)

**Target:** Python 3.12+ (FastAPI + APScheduler) · Hosted Supabase Postgres (`ap-south-1`) · Zerodha Kite Connect (Read-Only) · `yfinance` · Google Gemini API · Meta WhatsApp Cloud API
**Audience:** AI coding agent (Antigravity) executing `TASKS.md` one task per session.

This document is the single source of truth for v1. Do not invent tables, columns, routes, env vars, or features outside this specification.

---

## 0. System Overview

```text
┌─────────────────────────┐          ┌──────────────────────────────────┐
│  ZERODHA KITE CONNECT   │          │  MARKET DATA (yfinance / .NS)    │
│  Read-only OAuth sync   │          │  Live quotes, 5m bars, 20d vol,  │
│  holdings() + positions │          │  Nifty 50, VIX, Sector indices   │
└────────────┬────────────┘          └────────────────┬─────────────────┘
             │ On-demand (1-tap link)                 │ Every 5 min (IST)
             ▼                                        ▼
┌───────────────────────────────────────────────────────────────────────┐
│  FOLIOWATCH PYTHON BACKEND (FastAPI + APScheduler)                    │
│                                                                       │
│  1. Sync Router (/sync)    → Caches holdings in Supabase Postgres     │
│  2. Watchdog (ZERO LLM)    → Evaluates ±%, 30m move, ₹ impact, vol    │
│  3. Cooldown Gate          → Deterministic dedupe_key + tier check    │
│  4. Gemini Analyst         → Flash (alerts/briefs/chat) + Pro (weekly)│
│                              with Google Search grounding             │
│  5. Webhook (/webhooks)    → Verified 2-way WhatsApp chat & updates   │
└────────────┬────────────────────────────────────────┬─────────────────┘
             │ Service role (private server)          │ Outbound HTTPS
             ▼                                        ▼
┌─────────────────────────┐          ┌──────────────────────────────────┐
│  HOSTED SUPABASE        │          │  META WHATSAPP CLOUD API         │
│  (ap-south-1, RLS ON)   │          │  Alerts, Briefs & 2-Way Chat     │
│  users, credentials,    │          │  (DRY_RUN mode for local dev)    │
│  holdings, snapshots,   │          └──────────────────────────────────┘
│  alerts, chat_messages  │
└─────────────────────────┘
```

### Core Architectural Invariants

1. **Strictly Read-Only Broker Integration:** The backend has zero order-placement, GTT, or fund-transfer capability.
2. **Cached Portfolio, Live Prices:** Zerodha's daily 2FA token expiry must never interrupt monitoring. Holdings are cached in Supabase; prices come from `MarketDataProvider`.
3. **Deterministic Guard, Probabilistic Analyst:** Pure Python math watches prices every 5 minutes (`₹0` LLM cost). Gemini wakes up _only_ when an anomaly passes cooldown, a scheduled briefing fires, or a user sends a WhatsApp message.
4. **Idempotency Everywhere:** Alerts deduplicate by deterministic `dedupe_key`; inbound WhatsApp webhooks deduplicate by `wa_message_id`.
5. **Cloud-Only Supabase:** No Docker or local Supabase emulator. SQL migrations are saved in `supabase/migrations/` and executed directly on the hosted Supabase Dashboard SQL Editor.

---

## 1. Project Setup & Environment

### 1.1 `pyproject.toml`

Use Python `>=3.12` and `uv` (or `pip`). Exact v1 dependencies — do not add unlisted packages without approval:

```toml
[project]
name = "foliowatch"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = [
    "fastapi>=0.115.0",
    "uvicorn[standard]>=0.32.0",
    "pydantic>=2.9.0",
    "pydantic-settings>=2.6.0",
    "apscheduler>=3.10.4",
    "httpx>=0.27.2",
    "supabase>=2.10.0",
    "kiteconnect>=5.0.1",
    "yfinance>=0.2.50",
    "google-genai>=1.0.0",
    "cryptography>=43.0.0",
]

[project.optional-dependencies]
dev = [
    "pytest>=8.3.0",
    "pytest-asyncio>=0.24.0",
    "respx>=0.21.1",
    "ruff>=0.7.0",
]

[tool.ruff]
target-version = "py312"
line-length = 100

[tool.ruff.lint]
select = ["E", "F", "I", "UP", "B"]

[tool.pytest.ini_options]
asyncio_mode = "auto"
testpaths = ["tests"]
```

### 1.2 Environment Variables (`.env.example`)

```bash
# App
APP_ENV=development                     # development | production
BASE_URL=http://localhost:8000          # Public HTTPS URL in prod (for Zerodha callback & sync links)
DRY_RUN=true                            # true = log outbound WhatsApp payloads locally, no HTTP send
INTERNAL_API_SECRET=change-me-32-chars  # Protects /admin/* endpoints
ENCRYPTION_KEY=                         # Fernet base64 key: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

# Hosted Supabase Cloud (ap-south-1)
SUPABASE_URL=https://<project-ref>.supabase.co
SUPABASE_SERVICE_ROLE_KEY=

# Google Gemini
GEMINI_API_KEY=
GEMINI_WEEKLY_MODEL=gemini-4-hydrogen
GEMINI_DAILY_MODEL=gemini-3.8-flash
GEMINI_FALLBACK_MODEL=gemini-3.5-flash-lite
GEMINI_INTENT_MODEL=gemini-3.5-flash-lite
GEMINI_ENABLE_SEARCH_GROUNDING=false   # false uses free Google News India RSS (Free Tier ready); flip to true on Gemini Paid Tier for native Google Search grounding

# Meta WhatsApp Cloud API
WHATSAPP_API_VERSION=v21.0
WHATSAPP_PHONE_NUMBER_ID=
WHATSAPP_ACCESS_TOKEN=
WHATSAPP_APP_SECRET=                    # Used for X-Hub-Signature-256 HMAC verification
WHATSAPP_VERIFY_TOKEN=                  # Used for GET /webhooks/whatsapp handshake
WHATSAPP_USE_TEMPLATES=false            # false in sandbox/dev; true in prod for out-of-window alerts
WHATSAPP_ALERT_TEMPLATE_NAME=foliowatch_alert
WHATSAPP_TEMPLATE_LANG=en

# Notification Channel Selector & Telegram Bot API
NOTIFICATION_CHANNEL=whatsapp           # whatsapp | telegram
TELEGRAM_BOT_TOKEN=                     # Bot token from @BotFather
TELEGRAM_WEBHOOK_SECRET=                # Secret for X-Telegram-Bot-Api-Secret-Token header validation
TELEGRAM_POLLING_ENABLED=false          # true enables local getUpdates long polling (no ngrok needed when DRY_RUN=false)
```

### 1.3 Local Development Commands (No Docker)

```bash
uv sync --extra dev                     # Install dependencies
uvicorn app.main:app --reload --port 8000
python scripts/verify.py                # Master verification gate (invariants + ruff + pytest)
```

> **Database workflow:** Do **not** run `supabase start`, `supabase db reset`, or Docker. Create the `.sql` files in `supabase/migrations/` and run them in order inside the hosted Supabase Dashboard → **SQL Editor**.

---

## 2. Database Schema

Migrations live in `supabase/migrations/`, numbered sequentially (`0001_`–`0005_`). **Every `create table` must be followed by `alter table ... enable row level security;` in the same migration file.**

### `0001_extensions.sql`

```sql
create extension if not exists pgcrypto;
```

### `0002_users_and_credentials.sql`

```sql
-- ─────────────── USERS ───────────────
create table users (
  id                         uuid primary key default gen_random_uuid(),
  display_name               text not null,
  -- E.164 digits only, no leading '+' (Meta WhatsApp format, e.g. '919876543210')
  whatsapp_phone             text not null unique check (whatsapp_phone ~ '^[0-9]{10,15}$'),
  preferred_lang             text not null default 'en' check (preferred_lang in ('en', 'hinglish')),

  -- Per-user watchdog thresholds (customizable without code changes)
  alert_pct_threshold        numeric(5,2) not null default 3.00 check (alert_pct_threshold > 0),
  rapid_move_pct_threshold   numeric(5,2) not null default 2.00 check (rapid_move_pct_threshold > 0),
  alert_inr_threshold        numeric(12,2) not null default 5000.00 check (alert_inr_threshold > 0),
  volume_multiplier          numeric(5,2) not null default 2.50 check (volume_multiplier >= 1.0),
  cooldown_minutes           int not null default 180 check (cooldown_minutes >= 15),

  active                     boolean not null default true,
  last_whatsapp_inbound_at   timestamptz,
  created_at                 timestamptz not null default now(),
  updated_at                 timestamptz not null default now()
);
alter table users enable row level security;

-- ─────────────── BROKER CREDENTIALS (ENCRYPTED AT REST) ───────────────
create table broker_credentials (
  user_id          uuid primary key references users(id) on delete cascade,
  broker           text not null default 'zerodha' check (broker in ('zerodha')),
  api_key          text not null,
  api_secret_enc   text not null,         -- Fernet ciphertext
  access_token_enc text,                  -- Fernet ciphertext; expires daily ~06:00 IST
  token_expires_at timestamptz,
  last_synced_at   timestamptz,
  updated_at       timestamptz not null default now()
);
alter table broker_credentials enable row level security;

-- ─────────────── SHORT-LIVED OAUTH SYNC TOKENS ───────────────
create table oauth_states (
  token       text primary key,           -- URL-safe 32-byte random token
  user_id     uuid not null references users(id) on delete cascade,
  expires_at  timestamptz not null,
  consumed    boolean not null default false,
  created_at  timestamptz not null default now()
);
alter table oauth_states enable row level security;
create index oauth_states_user_exp_idx on oauth_states (user_id, expires_at desc);
```

### `0003_portfolio_and_market.sql`

```sql
-- ─────────────── CACHED HOLDINGS (SOURCE OF TRUTH FOR WATCHDOG) ───────────────
create table holdings (
  id               uuid primary key default gen_random_uuid(),
  user_id          uuid not null references users(id) on delete cascade,
  tradingsymbol    text not null,         -- NSE symbol without '.NS', e.g. 'HDFCBANK', 'TCS'
  exchange         text not null default 'NSE' check (exchange in ('NSE', 'BSE')),
  isin             text,
  sector           text,                  -- Normalized sector key, e.g. 'IT', 'BANK', 'AUTO'
  quantity         numeric(14,4) not null check (quantity >= 0),
  average_price    numeric(14,4) not null check (average_price >= 0),
  last_known_price numeric(14,4),
  source           text not null default 'zerodha' check (source in ('zerodha', 'manual_chat')),
  updated_at       timestamptz not null default now(),
  unique (user_id, tradingsymbol, exchange)
);
alter table holdings enable row level security;
create index holdings_user_active_idx on holdings (user_id) where quantity > 0;

-- ─────────────── INTRADAY PRICE SNAPSHOTS (FOR 30-MIN RAPID MOVE) ───────────────
create table price_snapshots (
  id             bigserial primary key,
  tradingsymbol  text not null,
  exchange       text not null default 'NSE',
  price          numeric(14,4) not null,
  prev_close     numeric(14,4) not null,
  day_change_pct numeric(8,4) not null,
  volume         bigint,
  avg_volume_20d bigint,
  captured_at    timestamptz not null default now()
);
alter table price_snapshots enable row level security;
create index price_snapshots_sym_time_idx on price_snapshots (tradingsymbol, captured_at desc);
```

### `0004_alerts_and_chat.sql`

```sql
-- ─────────────── OUTBOUND ALERTS & COOLDOWN LOG ───────────────
create table alerts (
  id                  uuid primary key default gen_random_uuid(),
  user_id             uuid not null references users(id) on delete cascade,
  dedupe_key          text not null unique,
  tradingsymbol       text,               -- NULL for portfolio-wide daily/weekly briefs
  alert_type          text not null check (
    alert_type in (
      'intraday_pct', 'rapid_move', 'inr_impact', 'volume_spike',
      'pre_market', 'post_market', 'weekly_review'
    )
  ),
  severity_tier       int not null default 1 check (severity_tier between 1 and 3),
  trigger_payload     jsonb not null,
  message_body        text not null,
  delivery_status     text not null default 'pending' check (
    delivery_status in ('pending', 'sent', 'dry_run', 'failed')
  ),
  provider_message_id text,
  error_detail        text,
  created_at          timestamptz not null default now()
);
alter table alerts enable row level security;
create index alerts_user_sym_time_idx on alerts (user_id, tradingsymbol, created_at desc);

-- ─────────────── 2-WAY WHATSAPP CHAT HISTORY ───────────────
create table chat_messages (
  id            uuid primary key default gen_random_uuid(),
  user_id       uuid not null references users(id) on delete cascade,
  direction     text not null check (direction in ('inbound', 'outbound')),
  wa_message_id text unique,              -- Meta message ID for webhook retry idempotency
  body          text not null,
  intent        text,                     -- 'sync' | 'portfolio_update' | 'question' | 'alert_reply'
  created_at    timestamptz not null default now()
);
alter table chat_messages enable row level security;
create index chat_messages_user_time_idx on chat_messages (user_id, created_at desc);
```

---

## 3. Row Level Security (RLS) & Isolation Test

Because v1 has **no browser frontend** and the Python FastAPI server connects privately using `SUPABASE_SERVICE_ROLE_KEY` (which bypasses RLS), the security posture is **default-deny for `anon` and `authenticated` roles on every table**.

### `0005_rls_policies.sql`

```sql
-- Explicit deny-all for anon and authenticated PostgREST clients.
-- Only the backend service_role may read or write these tables in v1.

create policy deny_all_users              on users              for all to anon, authenticated using (false) with check (false);
create policy deny_all_broker_credentials on broker_credentials for all to anon, authenticated using (false) with check (false);
create policy deny_all_oauth_states       on oauth_states       for all to anon, authenticated using (false) with check (false);
create policy deny_all_holdings           on holdings           for all to anon, authenticated using (false) with check (false);
create policy deny_all_price_snapshots    on price_snapshots    for all to anon, authenticated using (false) with check (false);
create policy deny_all_alerts             on alerts             for all to anon, authenticated using (false) with check (false);
create policy deny_all_chat_messages      on chat_messages      for all to anon, authenticated using (false) with check (false);
```

### `scripts/rls_test.sql` (Manual Security Checkpoint)

Must be runnable directly in the hosted **Supabase Dashboard → SQL Editor** after applying `0001`–`0005`:

1. Seed 2 test users (`User A`, `User B`), credentials, and holdings.
2. Switch to `set local role anon;` → verify `select count(*)` returns `0` on all 7 tables.
3. Switch to `set local role authenticated;` with a dummy JWT → verify `select count(*)` returns `0` on all 7 tables (specifically confirming `broker_credentials` cannot leak).
4. Tear down both seeded test users cleanly.

---

## 4. Core Utilities

### 4.1 `app/config.py`

- Defines `Settings(BaseSettings)` loading all variables listed in §1.2 via `model_config = SettingsConfigDict(env_file=".env", extra="ignore")`.
- Expose a cached singleton `get_settings() -> Settings` using `@lru_cache`.
- Validate that `ENCRYPTION_KEY` is present and valid base64 Fernet format when used.

### 4.2 `app/crypto.py`

- Pure wrapper around `cryptography.fernet.Fernet`:
    - `encrypt_secret(plaintext: str, key: str) -> str`
    - `decrypt_secret(ciphertext: str, key: str) -> str`
- Raises `ValueError("Failed to decrypt credential")` on `InvalidToken` — never prints plaintext or key in exception messages.

### 4.3 `app/time_utils.py`

- Constant: `IST = ZoneInfo("Asia/Kolkata")`.
- Helper functions:
    - `now_ist() -> datetime`: `datetime.now(tz=IST)`.
    - `now_utc() -> datetime`: `datetime.now(tz=timezone.utc)`.
    - `today_ist_str() -> str`: `YYYY-MM-DD` in IST.
    - `next_zerodha_expiry_utc(ref: datetime | None = None) -> datetime`: returns the next `06:00:00 IST` (if `ref` in IST is before 06:00, today 06:00 IST; otherwise tomorrow 06:00 IST), converted to UTC.
    - `is_nse_holiday(d: date) -> bool`: checks against an explicit `NSE_HOLIDAYS_2026: set[date]` constant (standard Indian equity market holidays).
    - `is_market_open(dt: datetime | None = None) -> bool`: converts `dt` (or `now_ist()`) to IST; returns `True` iff weekday (`0 <= weekday <= 4`), not `is_nse_holiday(dt.date())`, and `time(9, 15) <= dt.time() <= time(15, 30)`.

---

## 5. Database Layer (`app/db/`)

### 5.1 `app/db/client.py`

- **The ONLY module in `app/` allowed to import `supabase`.**
- Exports `get_supabase_client() -> Client` initialized with `settings.SUPABASE_URL` and `settings.SUPABASE_SERVICE_ROLE_KEY`.

### 5.2 `app/db/models.py`

Pydantic v2 domain models (strict typing, no raw dicts passed between modules):

- `User`, `BrokerCredentials`, `Holding`, `PriceSnapshot`, `AlertRecord`, `ChatMessage`
- `Quote` (`tradingsymbol`, `price`, `prev_close`, `day_change_pct`, `volume`, `avg_volume_20d`, `sector`, `captured_at`)
- `MarketContext` (`nifty50_pct`, `india_vix`, `sector_changes: dict[str, float]`)
- `AnomalyTrigger` (`user_id`, `tradingsymbol`, `alert_type`, `severity_tier`, `dedupe_key`, `current_price`, `prev_close`, `day_change_pct`, `change_30m_pct`, `quantity`, `average_price`, `position_value_inr`, `portfolio_weight_pct`, `day_pnl_inr`, `total_pnl_inr`, `volume_ratio`, `sector`, `sector_change_pct`, `nifty50_pct`)

### 5.3 `app/db/repository.py`

Accepts a Supabase client (defaulting to `get_supabase_client()`) so unit tests can inject a mock client cleanly. Required methods:

- **Users & Credentials:**
    - `get_active_users() -> list[User]`
    - `get_user_by_id(user_id: UUID) -> User | None`
    - `get_user_by_phone(whatsapp_phone: str) -> User | None`
    - `touch_user_inbound_timestamp(user_id: UUID, at: datetime) -> None`
    - `get_broker_credentials(user_id: UUID) -> BrokerCredentials | None`
    - `update_broker_token(user_id: UUID, access_token_enc: str, expires_at: datetime, synced_at: datetime) -> None`
- **OAuth States:**
    - `create_oauth_state(user_id: UUID, ttl_minutes: int = 15) -> str` (returns `token`)
    - `consume_valid_oauth_state_for_user(user_id: UUID) -> bool`
    - `get_valid_oauth_state(token: str) -> UUID | None`
- **Holdings:**
    - `get_user_holdings(user_id: UUID) -> list[Holding]` (filters `quantity > 0`)
    - `get_all_tracked_symbols() -> list[str]` (distinct `tradingsymbol` across active users where `quantity > 0`)
    - `replace_zerodha_holdings(user_id: UUID, holdings: list[Holding]) -> int`
    - `apply_manual_trade(user_id: UUID, symbol: str, action: Literal["buy", "sell"], quantity: Decimal, price: Decimal | None) -> Holding | None`
        - On `buy`: computes weighted average price `((old_qty * old_avg) + (qty * price)) / (old_qty + qty)` and sets `source='manual_chat'`.
        - On `sell`: subtracts `quantity`; if resulting quantity `<= 0`, deletes row and returns `None`.
- **Price Snapshots:**
    - `insert_price_snapshots(snapshots: list[PriceSnapshot]) -> None`
    - `get_snapshot_around_minutes_ago(symbol: str, minutes: int = 30, tolerance_minutes: int = 10) -> PriceSnapshot | None`
    - `prune_old_snapshots(keep_days: int = 14) -> None`
- **Alerts & Chat:**
    - `get_recent_alerts(user_id: UUID, symbol: str, since_utc: datetime) -> list[AlertRecord]`
    - `alert_exists_by_dedupe_key(dedupe_key: str) -> bool`
    - `record_alert(alert: AlertRecord) -> AlertRecord`
    - `update_alert_delivery(alert_id: UUID, status: str, provider_msg_id: str | None, error_detail: str | None) -> None`
    - `chat_message_exists(wa_message_id: str) -> bool`
    - `insert_chat_message(msg: ChatMessage) -> ChatMessage`
    - `get_recent_chat_history(user_id: UUID, limit: int = 8) -> list[ChatMessage]`

---

## 6. Zerodha Read-Only OAuth & Portfolio Sync

Files: `app/broker/zerodha.py`, `app/routes/sync.py`.

### 6.1 Strict Read-Only Contract

`app/broker/zerodha.py` may **only** call three methods on `KiteConnect`:

1. `kite.login_url()`
2. `kite.generate_session(request_token, api_secret=...)`
3. `kite.holdings()` and `kite.positions()`

No other `KiteConnect` write/order methods may appear anywhere in the repository.

### 6.2 1-Tap Sync Flow (Static Redirect URL Compatible)

Zerodha Kite Connect Personal apps require a fixed Redirect URL configured in `developers.kite.trade`:
`https://<BASE_URL>/sync/callback/{user_id}`

1. **Generate Magic Link:** When a user texts `sync` on WhatsApp (or admin triggers `/admin/sync-link/{user_id}`), the backend calls `repo.create_oauth_state(user_id, ttl_minutes=15)` and sends:
   `{BASE_URL}/sync/start/{token}`
2. **`GET /sync/start/{token}`:**
    - Validates `token` via `repo.get_valid_oauth_state(token)`. If invalid/expired, returns HTTP `400` HTML page.
    - Loads `broker_credentials.api_key` for that user.
    - Returns `302 Redirect` to `kite.login_url()`.
3. **`GET /sync/callback/{user_id}`** (query params: `request_token`, `status`):
    - If `status != "success"` or `request_token` missing → returns HTTP `400` HTML error page.
    - Verifies and consumes an active unconsumed `oauth_states` row for `user_id` (`consume_valid_oauth_state_for_user`). If none exists, returns HTTP `403`.
    - Decrypts `api_secret_enc` in memory, calls `kite.generate_session(request_token, api_secret)`.
    - Encrypts `access_token`, saves to `broker_credentials` with `next_zerodha_expiry_utc()`.
    - Calls `sync_user_holdings(user_id, kite)`:
        - Fetches `kite.holdings()` (uses `quantity + t1_quantity` as total shares).
        - Fetches `kite.positions().get("net", [])`: includes **only** equity CNC delivery positions (`exchange in ("NSE", "BSE")` and `product == "CNC"` and `quantity > 0`). Ignores MIS and F&O (`NFO`, `MCX`, `CDS`).
        - Merges overlapping symbols (weighted average price), attaches static sector mapping from §7.3, and calls `repo.replace_zerodha_holdings(...)`.
    - Sends a WhatsApp confirmation summarizing count of stocks synced and total invested value.
    - Returns a clean `200 OK` HTML confirmation page.

---

## 7. Market Data Provider (`app/market/`)

### 7.1 `app/market/base.py`

Abstract base class `MarketDataProvider`:

- `async def fetch_quotes(self, symbols: list[str]) -> dict[str, Quote]`
- `async def fetch_market_context(self, sectors: set[str]) -> MarketContext`

### 7.2 `app/market/yfinance_provider.py`

- Translates bare NSE symbols to Yahoo Finance format (`HDFCBANK` → `HDFCBANK.NS`).
- **Non-blocking:** Executes all synchronous `yfinance` calls inside `asyncio.to_thread(...)`.
- **Batch Fetch:** Fetches 1-month daily history in a single batched call per watchdog tick to compute `price`, `prev_close`, `day_change_pct`, `volume`, and `avg_volume_20d`.
- **Fault Tolerance:** If an individual ticker returns `NaN`, empty DataFrame, or raises an exception, log a warning and skip that ticker — never crash the batch.

### 7.3 Benchmark & Sector Index Mapping

- Benchmarks: `NIFTY50 = "^NSEI"`, `INDIA_VIX = "^INDIAVIX"`
- Sector Indices: `BANK: ^NSEBANK`, `IT: ^CNXIT`, `AUTO: ^CNXAUTO`, `PHARMA: ^CNXPHARMA`, `FMCG: ^CNXFMCG`, `METAL: ^CNXMETAL`, `ENERGY: ^CNXENERGY`, `REALTY: ^CNXREALTY`, `FINANCE: ^CNXFIN`
- Include a starter `COMMON_NSE_SECTORS` dictionary for top Nifty 100 tickers. Unknown tickers default to `sector = None` (compared against `NIFTY50`).

---

## 8. Deterministic Watchdog (`app/watchdog/`)

**Hard Rule:** Zero imports of `google.genai` or `app.analyst` inside `app/watchdog/`. `runner.py` accepts an async `on_triggers` callback injected by `scheduler/jobs.py` and `routes/admin.py`.

### 8.1 `app/watchdog/rules.py` (Pure Functions — 100% Unit-Testable)

Given a `User`, their `list[Holding]`, live `dict[str, Quote]`, 30-min-ago `dict[str, PriceSnapshot | None]`, and `MarketContext`:

1. Compute total portfolio market value: `total_val = sum(h.quantity * quote.price)`.
2. For each holding with a valid quote, compute `position_val`, `weight_pct`, `day_pnl_inr`, `total_pnl_inr`, `change_30m_pct`, and `volume_ratio`.
3. Evaluate **4 anomaly rules** (in priority order; emit at most **one** highest-priority trigger per `(user, symbol)` per tick):
    - **Rule A — `intraday_pct`:** `abs(day_change_pct) >= user.alert_pct_threshold`
        - Tier 1: `>= threshold` | Tier 2: `>= threshold * 1.67` | Tier 3: `>= threshold * 2.67`
    - **Rule B — `rapid_move`:** `change_30m_pct is not None and abs(change_30m_pct) >= user.rapid_move_pct_threshold`
        - Tier 1 (or Tier 2 if `>= threshold * 2`)
    - **Rule C — `inr_impact`:** `abs(day_pnl_inr) >= user.alert_inr_threshold`
        - Tier 1 (or Tier 2 if `>= 2 * threshold`, Tier 3 if `>= 3 * threshold`)
    - **Rule D — `volume_spike`:** `volume_ratio is not None and volume_ratio >= user.volume_multiplier and abs(day_change_pct) >= 1.5`
        - Tier 1
4. **Noise Guard:** Skip `volume_spike` and `intraday_pct` Tier 1 alerts if `position_val < 1000` INR.
5. **Deterministic `dedupe_key`:**
   `f"{user.id}:{holding.tradingsymbol}:{today_ist_str()}:{alert_type}:t{severity_tier}"`

### 8.2 Cooldown & Escalation Filtering (`app/watchdog/runner.py`)

For each candidate `AnomalyTrigger`:

1. If `repo.alert_exists_by_dedupe_key(trigger.dedupe_key)` → **drop**.
2. Query `recent = repo.get_recent_alerts(user.id, trigger.tradingsymbol, since=now_utc - timedelta(minutes=user.cooldown_minutes))`.
3. If `recent` is non-empty, **drop** unless `trigger.severity_tier > max(a.severity_tier for a in recent)`.
4. Persist snapshots (`insert_price_snapshots`) once per tick _before_ evaluating rules.
5. Isolate exceptions per user (`try/except` per user).

---

## 9. Gemini AI Analyst (`app/analyst/`)

Files: `app/analyst/prompts.py`, `app/analyst/gemini_agent.py`.

### 9.1 SDK, Model Routing & Fallback Chain

- Use `from google import genai` and `from google.genai import types`.
- **Daily Grounded (`settings.GEMINI_DAILY_MODEL`, default `gemini-3.8-flash`):**
    - `generate_anomaly_alert`, `generate_pre_market_brief`, `generate_post_market_wrap`, `answer_user_question`.
    - Fallback chain on `429` / `RESOURCE_EXHAUSTED` / `503` / `UNAVAILABLE`: `[GEMINI_DAILY_MODEL, GEMINI_FALLBACK_MODEL]` (logs a warning with the model switched to).
- **Weekly Deep Review (`settings.GEMINI_WEEKLY_MODEL`, default `gemini-4-hydrogen`):**
    - `generate_weekly_review`.
    - Fallback chain on `429` / `RESOURCE_EXHAUSTED` / `503` / `UNAVAILABLE`: `[GEMINI_WEEKLY_MODEL, GEMINI_DAILY_MODEL, GEMINI_FALLBACK_MODEL]`.
    - Do not pass `temperature` / `top_p` / `top_k` when calling `gemini-4-hydrogen` (it ignores sampling params and uses default high thinking).
- **Hybrid News & Search Grounding (`settings.GEMINI_ENABLE_SEARCH_GROUNDING`, default `False`):**
    - **Free Tier (`False`, default):** Fetches live Indian market and stock headlines from `GoogleNewsRSSProvider` (`app/market/news_provider.py`, free Google News India RSS) and injects a compact `Recent Public Headlines (India)` section into the prompt while skipping the `google_search` tool.
    - **Paid Tier (`True`):** Attempts native `tools=[types.Tool(google_search=types.GoogleSearch())]` first without fetching RSS. If the API rejects `google_search` (e.g., Free Tier restriction), logs a warning, fetches RSS headlines, and retries the same model once without `google_search`.
    - `classify_inbound_message` and the deterministic `"sync"` fast path never invoke RSS news fetching.
- **Intent Classification (`settings.GEMINI_INTENT_MODEL`, default `gemini-3.5-flash-lite`, Structured JSON, NO search tool):**
    - `classify_inbound_message` using `response_mime_type="application/json"` and Pydantic schema `InboundIntent` (so chat parsing does not consume the 20 RPD daily quota).

### 9.2 Prompt Guardrails (`app/analyst/prompts.py`)

Every system prompt must enforce:

1. **Language Matching:** Crisp English (`en`) or natural WhatsApp Hinglish (`hinglish`).
2. **Strict Factual Attribution Only:** Never recommend buying, selling, holding, or predict future prices.
3. **WhatsApp-Native Formatting:** WhatsApp bold (`*text*`), bullets (`•`), short scannable lines. Intraday alerts `< 120 words`; daily briefs `< 220 words`.
4. **Honest Uncertainty:** If Google Search finds no news/filing, state explicitly: _"No specific company news or exchange filing found right now — move appears technical/sector-driven."_

### 9.3 2-Way Inbound Chat Flow (`classify_inbound_message`)

1. **Deterministic Fast Path (no LLM):** If lowercased stripped text is `"sync"`, `"/sync"`, or `"refresh"` → generate fresh 1-tap Zerodha sync link and reply immediately.
2. **LLM Intent Classification (`InboundIntent`):**
    - `"portfolio_update"`: extracts `action ("buy" | "sell")`, `tradingsymbol`, `quantity`, `price`. If `action == "buy"` and `price is None`, ask user for the buy price. Otherwise apply via `repo.apply_manual_trade(...)` and reply with updated holding summary.
    - `"question"`: pass user's holdings, latest prices, and last 6 chat messages to `answer_user_question(...)` and reply.

---

## 10. Messaging Channels & WhatsApp Webhook (`app/channels/`, `app/routes/webhooks.py`)

### 10.1 `app/channels/base.py`

```python
@dataclass
class SendResult:
    status: Literal["sent", "dry_run", "failed"]
    provider_message_id: str | None = None
    error_detail: str | None = None

class NotificationChannel(ABC):
    @abstractmethod
    async def send_message(
        self,
        user: User,
        text: str,
        *,
        is_proactive: bool = False,
        header_title: str | None = None,
    ) -> SendResult: ...
```

- When `settings.DRY_RUN` is `True`, log the recipient phone, mode, and full message body cleanly via `logging`, and return `SendResult(status="dry_run", provider_message_id="dry-run")` with zero HTTP calls.

### 10.2 `app/channels/whatsapp.py`

- Endpoint: `POST https://graph.facebook.com/{WHATSAPP_API_VERSION}/{WHATSAPP_PHONE_NUMBER_ID}/messages`
- **24-Hour Customer Service Window:**
    - If `user.last_whatsapp_inbound_at` is within the last **23.5 hours** OR `settings.WHATSAPP_USE_TEMPLATES` is `False` → send free-form text (`type: "text"`).
    - Otherwise (if `is_proactive=True` and `WHATSAPP_USE_TEMPLATES=True`) → send Meta Utility Template (`type: "template"`, `name: settings.WHATSAPP_ALERT_TEMPLATE_NAME`).
- Catch `httpx.HTTPError` and return `SendResult(status="failed", error_detail=str(exc))`.

### 10.3 Signature Verification & Webhook Routes (`app/routes/webhooks.py`)

- **`GET /webhooks/whatsapp`:** Verifies `hub.mode == "subscribe"` and `hub.verify_token` via `hmac.compare_digest`; returns `PlainTextResponse(hub.challenge)` (`200`) or `403`.
- **`POST /webhooks/whatsapp`:**
    1. Verify `X-Hub-Signature-256` HMAC-SHA256 over raw body bytes using `WHATSAPP_APP_SECRET` and `hmac.compare_digest` → `403` on failure.
    2. Ignore non-message status callbacks (`200 OK`).
    3. Deduplicate by `wa_message_id` via `repo.chat_message_exists` (`200 OK`).
    4. Look up user by `from_phone`; ignore unknown numbers (`200 OK`).
    5. Dispatch `handle_inbound_message` via FastAPI `BackgroundTasks` and immediately return `200 OK`.

### 10.4 Pluggable Telegram Bot API Channel (`app/channels/telegram.py`)

- Selected via `NOTIFICATION_CHANNEL=telegram` in `create_notification_channel()` (default remains `whatsapp` / `WhatsAppChannel`).
- Endpoint: `POST https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage`, reading recipient from `users.telegram_chat_id` (migration `0006_telegram_chat_id.sql`).
- Formats WhatsApp-style `*bold*` into Telegram HTML (`<b>...</b>` after escaping `&`, `<`, `>`), chunks payloads longer than 4,096 characters, and retries once as plain text on HTTP 400 entity-parsing errors.
- **`POST /webhooks/telegram`:** Verifies `X-Telegram-Bot-Api-Secret-Token` via `hmac.compare_digest` (`403` on failure), deduplicates via `tg:{update_id}`, looks up active user via `get_user_by_telegram_chat_id`, and dispatches `GeminiAnalyst` in `BackgroundTasks`.
- **Local `getUpdates` Long Polling:** When `NOTIFICATION_CHANNEL=telegram`, `TELEGRAM_POLLING_ENABLED=true`, and `DRY_RUN=false`, FastAPI lifespan runs an async `getUpdates` polling loop (`offset = last_update_id + 1`) routed into the same inbound handler for local 2-way chat without `ngrok`.

---

## 11. Scheduler, FastAPI Lifespan & Routes

### 11.1 `app/scheduler/jobs.py` (APScheduler, Explicit `IST` Timezone)

Configure `AsyncIOScheduler(timezone=IST)` started in FastAPI's `lifespan` context manager. Weekday market jobs check `not is_nse_holiday(now_ist().date())`:

| Job ID             | Schedule (IST)                      | Action                                                                                             |
| :----------------- | :---------------------------------- | :------------------------------------------------------------------------------------------------- |
| `watchdog_tick`    | Every 5 min, `09:15–15:30`, Mon–Fri | Fetches quotes, stores snapshots, evaluates rules, wakes Gemini on passing triggers, sends alerts. |
| `pre_market_brief` | `08:45`, Mon–Fri                    | Generates & sends pre-market brief per active user.                                                |
| `post_market_wrap` | `16:00`, Mon–Fri                    | Generates & sends post-market wrap per active user.                                                |
| `weekly_review`    | `18:00`, Sunday                     | Uses Gemini Pro; generates & sends weekly portfolio review.                                        |
| `snapshot_cleanup` | `02:00`, Sunday                     | Calls `repo.prune_old_snapshots(keep_days=14)`.                                                    |

### 11.2 HTTP Routes Summary

| Route                                | Auth                      | Purpose                                                                              |
| :----------------------------------- | :------------------------ | :----------------------------------------------------------------------------------- |
| `GET /health`                        | Public                    | Returns `{"status": "ok", "market_open": bool, "dry_run": bool, "time_ist": str}`.   |
| `GET /sync/start/{token}`            | Short-lived OAuth token   | Redirects user to Zerodha Kite Connect login page.                                   |
| `GET /sync/callback/{user_id}`       | Active `oauth_states` row | Exchanges `request_token`, caches holdings in Supabase, sends WhatsApp confirmation. |
| `GET /webhooks/whatsapp`             | `WHATSAPP_VERIFY_TOKEN`   | Meta webhook verification handshake.                                                 |
| `POST /webhooks/whatsapp`            | `X-Hub-Signature-256`     | Receives inbound WhatsApp messages and dispatches 2-way chat.                        |
| `POST /webhooks/telegram`            | `X-Telegram-Bot-Api-Secret-Token` | Receives inbound Telegram updates and dispatches 2-way chat.                 |
| `POST /admin/run-watchdog`           | `X-Internal-Secret`       | Manually triggers one watchdog tick (`?force=true` bypasses market-hours check).     |
| `POST /admin/run-brief/{brief_type}` | `X-Internal-Secret`       | Manually triggers `pre_market`, `post_market`, or `weekly_review`.                   |
| `POST /admin/sync-link/{user_id}`    | `X-Internal-Secret`       | Generates and returns a 1-tap Zerodha sync URL.                                      |

---

## 12. Verification (`scripts/verify.py`), Tests & Deployment

### 12.1 `scripts/verify.py` (Master Gate)

Must exit `0` only if **all** checks pass, printing full output:

1. **Invariant 1 (Read-Only Scan):** AST/regex scan of `app/` verifying zero forbidden Kite Connect order/GTT/MF mutation identifiers.
2. **Invariant 2 (Watchdog Isolation Scan):** AST import scan of `app/watchdog/` verifying zero imports of `google.genai`, `genai`, or `app.analyst`.
3. **Invariant 3 (Migration RLS Scan):** Asserts every `create table` in `supabase/migrations/*.sql` has a matching `alter table <name> enable row level security` in the same file.
4. **Invariant 4 (Migration Numbering Scan):** Asserts sequential `0001_`, `0002_`, ... filenames with no gaps or duplicates.
5. **Invariant 5 (Single DB Client Scan):** AST import scan of `app/` verifying only `app/db/client.py` imports `supabase`.
6. **Invariant 13 (Secret Leak Scan):** Rejects accidentally committed API keys (`AIza...`, `eyJhbGci`, `EAAG...`).
7. **Linter:** `ruff check .`
8. **Tests:** `pytest -v`

### 12.2 Deployment Target

- Single lightweight container (`Dockerfile` running `uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1` — **must run `--workers 1`** so APScheduler does not duplicate cron jobs).

---

## 13. Non-Negotiables (Enforcement Matrix)

| #   | Rule                                                                       | Enforced By                             |
| :-- | :------------------------------------------------------------------------- | :-------------------------------------- |
| 1   | Zero broker order/GTT/MF execution methods anywhere in `app/`              | `scripts/verify.py` (automated)         |
| 2   | Zero `google.genai` or `app.analyst` imports in `app/watchdog/`            | `scripts/verify.py` (automated)         |
| 3   | Every `create table` has `enable row level security` in the same migration | `scripts/verify.py` (automated)         |
| 4   | Sequential, immutable numbered migrations (`0001_`...)                     | `scripts/verify.py` (automated)         |
| 5   | Only `app/db/client.py` imports `supabase`                                 | `scripts/verify.py` (automated)         |
| 6   | HMAC-SHA256 signature verification on `POST /webhooks/whatsapp`            | `test_whatsapp_webhook.py`              |
| 7   | Fernet encryption at rest for Zerodha `api_secret` & `access_token`        | `test_crypto.py`                        |
| 8   | Watchdog & briefs run purely from cached holdings + `MarketDataProvider`   | Architecture + `test_watchdog_rules.py` |
| 9   | Deterministic `dedupe_key` + cooldown/tier escalation                      | `test_watchdog_rules.py`                |
| 10  | Explicit `ZoneInfo("Asia/Kolkata")` for all market-hours & cron logic      | `test_time_utils.py`                    |
| 11  | Outbound messaging via `NotificationChannel` + `DRY_RUN` support           | `test_whatsapp_webhook.py`              |
| 12  | Factual attribution only (no buy/sell tips or price predictions)           | `app/analyst/prompts.py`                |
| 13  | No committed secrets or real API keys                                      | `scripts/verify.py` (automated)         |
| 14  | Per-user exception isolation in all multi-user sweeps                      | `runner.py` & `jobs.py`                 |
| 15  | `X-Internal-Secret` required on all `/admin/*` endpoints                   | `test_admin_routes.py`                  |
| 16  | Cloud-only Supabase (no Docker, no local Supabase CLI emulator)            | `AGENTS.md` + workflow                  |
