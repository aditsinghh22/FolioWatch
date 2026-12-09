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
