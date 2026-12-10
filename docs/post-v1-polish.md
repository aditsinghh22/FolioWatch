# FolioWatch — Post-v1 Polish & Hardening Specification

**When to Execute:** Only **after** v1 (`T01`–`T14` in `TASKS.md`) is complete and verified end-to-end.
**Audience:** AI coding agent (Antigravity). Follow `AGENTS.md` strictly—one task per session, offline mocked tests only, and `uv run python scripts/verify.py` must exit `0` after every task.

---

## Why This Spec Exists

During v1, we intentionally made three pragmatic shortcuts to keep the Watchdog fast and ship the end-to-end WhatsApp loop quickly:

1. **Hardcoded NSE Sector Map (`COMMON_NSE_SECTORS`):** Only top ~85 Nifty 100 stocks are mapped in `app/market/base.py`. Mid-caps and small-caps (e.g., `HAL`, `TRENT`, `CDSL`) default to `sector = None` and fall back to Nifty 50 comparison instead of their sector index.
2. **Single-Year Holiday Calendar (`NSE_HOLIDAYS_2026`):** `app/time_utils.py` only knows 2026 NSE holidays. Starting January 2027, the Watchdog will treat 2027 Indian market holidays as open trading days and waste `yfinance` polling calls.
3. **NSE-Only Ticker Suffix (`.NS`):** `app/market/yfinance_provider.py` translates all bare symbols to `{SYMBOL}.NS`. Any BSE-only micro-cap (`holdings.exchange == 'BSE'`) fails to resolve in `yfinance`.

This document specifies how to fix all three cleanly **without slowing down the 5-minute Watchdog tick**.

---

## P01 — Sync-Time Sector Resolution Fallback

### Problem & Constraint

- Zerodha Kite Connect's `holdings()` endpoint does **not** return a sector field.
- `yfinance.download()` batch calls only return OHLCV price/volume data—no sector metadata.
- Calling `yf.Ticker(sym).info` inside the 5-minute Watchdog loop is **forbidden**: it is slow, serial, and aggressively rate-limited by Yahoo Finance.

### Solution Architecture

Keep `COMMON_NSE_SECTORS` in `app/market/base.py` as an instant, zero-API-call fast path. Add a **sync-time fallback** that runs _only_ when a user syncs Zerodha holdings (`app/broker/zerodha.py`) or adds a new stock via manual chat (`apply_manual_trade`):

1. **GICS-to-NSE Sector Normalizer (`app/market/base.py`):**
    - Add `map_yf_metadata_to_nse_sector(sector: str | None, industry: str | None) -> str | None`.
    - Map Yahoo Finance's GICS `sector` / `industry` strings into our 9 canonical NSE index keys (`BANK`, `IT`, `AUTO`, `PHARMA`, `FMCG`, `METAL`, `ENERGY`, `REALTY`, `FINANCE`):
        - `industry` containing `"Bank"` → `"BANK"`
        - `sector == "Financial Services"` (non-bank: NBFCs, insurance, exchanges, asset managers) → `"FINANCE"`
        - `sector == "Technology"` → `"IT"`
        - `industry` containing `"Auto"` → `"AUTO"`
        - `sector == "Healthcare"` or `industry` containing `"Drug"` / `"Pharma"` → `"PHARMA"`
        - `sector == "Consumer Defensive"` → `"FMCG"`
        - `industry` containing `"Steel"`, `"Aluminum"`, `"Copper"`, `"Metal"`, `"Mining"` → `"METAL"`
        - `sector in ("Energy", "Utilities")` → `"ENERGY"`
        - `sector == "Real Estate"` → `"REALTY"`
        - Everything else (e.g., Defence, Retail, Chemicals, Aviation) → `None` (cleanly falls back to `NIFTY50` comparison).

2. **Async Fallback Fetcher (`app/market/yfinance_provider.py`):**
    - Add `async def resolve_sector_fallback(symbol: str, exchange: str = "NSE") -> str | None`.
    - Checks `get_sector_for_symbol(symbol)` first; if found, returns immediately with zero network calls.
    - Otherwise, calls `yf.Ticker(to_yf_symbol(symbol, exchange)).info` inside `asyncio.to_thread(...)` with a short timeout (e.g., `5.0s` via `asyncio.wait_for`).
    - Passes `info.get("sector")` and `info.get("industry")` to `map_yf_metadata_to_nse_sector(...)`.
    - **Fault tolerance:** On any network error, timeout, missing key, or rate limit, log a warning and return `None`. Never fail a Zerodha sync because of a sector lookup.

3. **Wire Into Sync Only (`app/broker/zerodha.py`):**
    - During `sync_user_holdings`, for any holding where `holding.sector is None`, call `resolve_sector_fallback(holding.tradingsymbol, holding.exchange)` (deduplicated per symbol, bounded concurrency via `asyncio.Semaphore(5)`).
    - Store the resolved sector in `holdings.sector` in Supabase. The Watchdog continues reading `holding.sector` directly from Postgres with zero extra API calls.

### Acceptance Criteria (P01)

- `COMMON_NSE_SECTORS` hit returns immediately without calling `yf.Ticker`.
- Unknown symbol (e.g., `CDSL` with `sector="Financial Services"`, `industry="Financial Data & Stock Exchanges"`) resolves to `"FINANCE"`.
- Unknown symbol with no matching NSE index (e.g., `HAL` in Aerospace & Defense) returns `None` cleanly.
- Timeout or exception in `yf.Ticker.info` is caught, logged, and returns `None` without aborting sync.
- `uv run python scripts/verify.py` exits `0`.

---

## P02 — Multi-Year NSE Holiday Calendar & Stale-Year Guard

### Problem

`app/time_utils.py` currently hardcodes `NSE_HOLIDAYS_2026: set[date]`. Once the calendar rolls into 2027, `is_nse_holiday` will return `False` for every 2027 NSE holiday.

### Solution Architecture (`app/time_utils.py`)

1. Replace `NSE_HOLIDAYS_2026` with a year-keyed dictionary `NSE_HOLIDAYS_BY_YEAR: dict[int, set[date]]` containing:
    - `2026`: existing verified 2026 NSE equity holidays.
    - `2027`: official 2027 NSE equity trading holidays (verify against NSE India's published 2027 circular before committing).
    - Keep `NSE_HOLIDAYS_2026 = NSE_HOLIDAYS_BY_YEAR[2026]` as a backwards-compatible alias if any existing test imports it directly.
2. Update `is_nse_holiday(d: date) -> bool`:
    - Look up `holidays = NSE_HOLIDAYS_BY_YEAR.get(d.year)`.
    - If `holidays is None`, log a single warning per unconfigured year (e.g., `"NSE holiday calendar missing for year %s; assuming market open on weekdays"`) and return `False`.
    - Otherwise return `d in holidays`.

### Acceptance Criteria (P02)

- `is_nse_holiday` returns `True` for verified 2026 and 2027 NSE holidays.
- Calling `is_nse_holiday(date(2030, 1, 26))` logs a warning and returns `False` without crashing.
- All existing tests in `tests/test_time_utils.py` continue to pass.
- `uv run python scripts/verify.py` exits `0`.

---

## P03 — BSE-Only Equity Support (`.BO` Suffix)

### Problem

`to_yf_symbol` in `app/market/yfinance_provider.py` appends `.NS` unconditionally. Holdings synced from Zerodha with `exchange == "BSE"` (BSE-only small/micro-caps) fail to fetch quotes on Yahoo Finance because they require `.BO`.

### Solution Architecture

1. **Symbol Translation (`app/market/yfinance_provider.py`):**
    - Update `to_yf_symbol(tradingsymbol: str, exchange: str = "NSE") -> str`:
        - If symbol already ends with `.NS` or `.BO`, return as-is.
        - If `exchange.upper() == "BSE"`, return `f"{symbol}.BO"`.
        - Otherwise return `f"{symbol}.NS"`.
2. **Repository & Provider Plumbing (`app/db/repository.py`, `app/market/base.py`, `app/market/yfinance_provider.py`, `app/watchdog/runner.py`):**
    - Add `get_all_tracked_instruments() -> list[tuple[str, str]]` returning distinct `(tradingsymbol, exchange)` pairs across active users where `quantity > 0`.
    - Update `fetch_quotes` to accept an optional `exchange_map: dict[str, str] | None = None` (defaulting to `"NSE"` for backwards compatibility) so `YFinanceMarketDataProvider` translates BSE holdings to `.BO` while still keying the returned `dict[str, Quote]` by bare `tradingsymbol`.
    - Update `run_watchdog_tick` to pass the `exchange_map` into `fetch_quotes`.

### Acceptance Criteria (P03)

- `to_yf_symbol("HDFCBANK", "NSE") == "HDFCBANK.NS"` and `to_yf_symbol("MICROCAP", "BSE") == "MICROCAP.BO"`.
- `fetch_quotes` with a mixed NSE + BSE batch downloads `.NS` and `.BO` tickers in one batched `yfinance.download` call and returns quotes keyed by bare `tradingsymbol`.
- Existing callers passing `fetch_quotes(["TCS", "INFY"])` without `exchange_map` remain 100% backwards-compatible.
- `uv run python scripts/verify.py` exits `0`.

---

## Execution Order (Post-T14)

- [ ] **P01** Sync-time sector fallback (`app/market/base.py`, `app/market/yfinance_provider.py`, `app/broker/zerodha.py` + unit tests).
- [ ] **P02** Multi-year NSE holiday calendar (`app/time_utils.py` + unit tests).
- [ ] **P03** BSE `.BO` suffix support (`app/market/yfinance_provider.py`, `app/db/repository.py`, `app/watchdog/runner.py` + unit tests).
