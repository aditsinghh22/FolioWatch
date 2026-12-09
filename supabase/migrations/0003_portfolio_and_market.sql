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
