-- 0023's caps counted rows of the same table inside its own RLS policy (saved_events, reports). Postgres
-- rejects that with "infinite recursion detected in policy", so every save and every report from the app
-- failed. The counts move into SECURITY DEFINER functions, which read past RLS but only ever count the
-- caller's own rows, so the policies no longer reference their own table.

create or replace function public.my_saved_events_count()
returns bigint
language sql
stable
security definer
set search_path = ''
as $$
  select count(*) from public.saved_events where device_id = (select auth.uid())
$$;
revoke all on function public.my_saved_events_count() from public, anon;
grant execute on function public.my_saved_events_count() to authenticated;

create or replace function public.my_reports_today_count()
returns bigint
language sql
stable
security definer
set search_path = ''
as $$
  select count(*) from public.reports
  where user_id = (select auth.uid()) and created_at > now() - interval '1 day'
$$;
revoke all on function public.my_reports_today_count() from public, anon;
grant execute on function public.my_reports_today_count() to authenticated;

drop policy if exists saved_insert_own on public.saved_events;
create policy saved_insert_own on public.saved_events
  for insert to authenticated
  with check (device_id = (select auth.uid()) and public.my_saved_events_count() < 500);

drop policy if exists reports_insert_own on public.reports;
create policy reports_insert_own on public.reports
  for insert to authenticated
  with check (user_id = (select auth.uid()) and notified = false and public.my_reports_today_count() < 10);
