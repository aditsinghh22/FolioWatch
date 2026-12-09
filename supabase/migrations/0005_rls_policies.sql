-- Explicit deny-all for anon and authenticated PostgREST clients.
-- Only the backend service_role may read or write these tables in v1.

create policy deny_all_users              on users              for all to anon, authenticated using (false) with check (false);
create policy deny_all_broker_credentials on broker_credentials for all to anon, authenticated using (false) with check (false);
create policy deny_all_oauth_states       on oauth_states       for all to anon, authenticated using (false) with check (false);
create policy deny_all_holdings           on holdings           for all to anon, authenticated using (false) with check (false);
create policy deny_all_price_snapshots    on price_snapshots    for all to anon, authenticated using (false) with check (false);
create policy deny_all_alerts             on alerts             for all to anon, authenticated using (false) with check (false);
create policy deny_all_chat_messages      on chat_messages      for all to anon, authenticated using (false) with check (false);
