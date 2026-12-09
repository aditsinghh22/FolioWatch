-- Manual RLS Isolation & Anon/Authenticated Denial Test (T05)
-- Run directly inside the hosted Supabase Dashboard -> SQL Editor
-- after applying migrations 0001 through 0005.

begin;

-- ── 1. Seed 2 test users (User A, User B), credentials, holdings & related rows ──
insert into users (id, display_name, whatsapp_phone, preferred_lang)
values
  ('00000000-0000-0000-0000-00000000000a', 'RLS Test User A', '910000000001', 'en'),
  ('00000000-0000-0000-0000-00000000000b', 'RLS Test User B', '910000000002', 'hinglish');

insert into broker_credentials (user_id, api_key, api_secret_enc, access_token_enc)
values
  ('00000000-0000-0000-0000-00000000000a', 'rls_test_key_a', 'dummy_fernet_secret_a', 'dummy_fernet_token_a'),
  ('00000000-0000-0000-0000-00000000000b', 'rls_test_key_b', 'dummy_fernet_secret_b', 'dummy_fernet_token_b');

insert into oauth_states (token, user_id, expires_at)
values
  ('rls_test_oauth_token_a', '00000000-0000-0000-0000-00000000000a', now() + interval '15 minutes'),
  ('rls_test_oauth_token_b', '00000000-0000-0000-0000-00000000000b', now() + interval '15 minutes');

insert into holdings (user_id, tradingsymbol, exchange, sector, quantity, average_price, source)
values
  ('00000000-0000-0000-0000-00000000000a', 'TCS',  'NSE', 'IT',   10.0000, 3800.0000, 'zerodha'),
  ('00000000-0000-0000-0000-00000000000b', 'INFY', 'NSE', 'IT',   20.0000, 1500.0000, 'zerodha');

insert into price_snapshots (tradingsymbol, exchange, price, prev_close, day_change_pct, volume, avg_volume_20d)
values
  ('RLSTEST', 'NSE', 105.0000, 100.0000, 5.0000, 100000, 50000);

insert into alerts (user_id, dedupe_key, tradingsymbol, alert_type, severity_tier, trigger_payload, message_body, delivery_status)
values
  ('00000000-0000-0000-0000-00000000000a', 'rls-test-a:TCS:2026-01-01:intraday_pct:t1',  'TCS',  'intraday_pct', 1, '{}'::jsonb, 'RLS test alert A', 'dry_run'),
  ('00000000-0000-0000-0000-00000000000b', 'rls-test-b:INFY:2026-01-01:intraday_pct:t1', 'INFY', 'intraday_pct', 1, '{}'::jsonb, 'RLS test alert B', 'dry_run');

insert into chat_messages (user_id, direction, wa_message_id, body, intent)
values
  ('00000000-0000-0000-0000-00000000000a', 'inbound', 'wamid.rls_test_a', 'sync', 'sync'),
  ('00000000-0000-0000-0000-00000000000b', 'inbound', 'wamid.rls_test_b', 'sync', 'sync');

-- ── 2. Verify anon sees 0 rows on all 7 tables ──
set local role anon;

select 'anon' as role_tested, 'users'              as table_name, count(*) as visible_rows from users
union all
select 'anon', 'broker_credentials', count(*) from broker_credentials
union all
select 'anon', 'oauth_states',       count(*) from oauth_states
union all
select 'anon', 'holdings',           count(*) from holdings
union all
select 'anon', 'price_snapshots',    count(*) from price_snapshots
union all
select 'anon', 'alerts',             count(*) from alerts
union all
select 'anon', 'chat_messages',      count(*) from chat_messages;

do $$
declare
  c bigint;
begin
  select count(*) into c from users;              if c <> 0 then raise exception 'RLS FAIL (anon): users returned % rows', c; end if;
  select count(*) into c from broker_credentials; if c <> 0 then raise exception 'RLS FAIL (anon): broker_credentials returned % rows', c; end if;
  select count(*) into c from oauth_states;       if c <> 0 then raise exception 'RLS FAIL (anon): oauth_states returned % rows', c; end if;
  select count(*) into c from holdings;           if c <> 0 then raise exception 'RLS FAIL (anon): holdings returned % rows', c; end if;
  select count(*) into c from price_snapshots;    if c <> 0 then raise exception 'RLS FAIL (anon): price_snapshots returned % rows', c; end if;
  select count(*) into c from alerts;             if c <> 0 then raise exception 'RLS FAIL (anon): alerts returned % rows', c; end if;
  select count(*) into c from chat_messages;      if c <> 0 then raise exception 'RLS FAIL (anon): chat_messages returned % rows', c; end if;
end $$;

reset role;

-- ── 3. Verify authenticated (with dummy User A JWT) sees 0 rows on all 7 tables ──
select set_config(
  'request.jwt.claims',
  '{"sub":"00000000-0000-0000-0000-00000000000a","role":"authenticated"}',
  true
);
select set_config(
  'request.jwt.claim.sub',
  '00000000-0000-0000-0000-00000000000a',
  true
);

set local role authenticated;

select 'authenticated' as role_tested, 'users'              as table_name, count(*) as visible_rows from users
union all
select 'authenticated', 'broker_credentials', count(*) from broker_credentials
union all
select 'authenticated', 'oauth_states',       count(*) from oauth_states
union all
select 'authenticated', 'holdings',           count(*) from holdings
union all
select 'authenticated', 'price_snapshots',    count(*) from price_snapshots
union all
select 'authenticated', 'alerts',             count(*) from alerts
union all
select 'authenticated', 'chat_messages',      count(*) from chat_messages;

do $$
declare
  c bigint;
begin
  select count(*) into c from users;              if c <> 0 then raise exception 'RLS FAIL (authenticated): users returned % rows', c; end if;
  select count(*) into c from broker_credentials; if c <> 0 then raise exception 'RLS FAIL (authenticated): broker_credentials returned % rows', c; end if;
  select count(*) into c from oauth_states;       if c <> 0 then raise exception 'RLS FAIL (authenticated): oauth_states returned % rows', c; end if;
  select count(*) into c from holdings;           if c <> 0 then raise exception 'RLS FAIL (authenticated): holdings returned % rows', c; end if;
  select count(*) into c from price_snapshots;    if c <> 0 then raise exception 'RLS FAIL (authenticated): price_snapshots returned % rows', c; end if;
  select count(*) into c from alerts;             if c <> 0 then raise exception 'RLS FAIL (authenticated): alerts returned % rows', c; end if;
  select count(*) into c from chat_messages;      if c <> 0 then raise exception 'RLS FAIL (authenticated): chat_messages returned % rows', c; end if;
end $$;

reset role;

-- ── 4. Clean teardown of seeded test rows (cascade deletes child user rows) ──
delete from price_snapshots where tradingsymbol = 'RLSTEST';
delete from users where id in (
  '00000000-0000-0000-0000-00000000000a',
  '00000000-0000-0000-0000-00000000000b'
);

do $$
declare
  remaining bigint;
begin
  select count(*) into remaining
  from users
  where id in (
    '00000000-0000-0000-0000-00000000000a',
    '00000000-0000-0000-0000-00000000000b'
  );
  if remaining <> 0 then
    raise exception 'Teardown FAIL: % test user(s) still remain', remaining;
  end if;
end $$;

commit;
