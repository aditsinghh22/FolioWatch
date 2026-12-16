-- Add optional unique Telegram chat ID for pluggable Telegram Bot channel
alter table public.users
  add column if not exists telegram_chat_id text unique;
