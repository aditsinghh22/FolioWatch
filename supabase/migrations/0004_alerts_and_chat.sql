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
