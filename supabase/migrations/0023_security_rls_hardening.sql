-- 0023_security_rls_hardening.sql
-- Module 1 security & scale hardening:
-- 1) Revoke unused event_changes read access from app clients.
-- 2) Prevent mass-assignment, oversized JSONB, and invalid coords on devices.
-- 3) Cap saved_events per user; rate-limit reports & tighten submissions validation.
-- 4) Harden register_push_token (per-user cap, platform validation, empty search_path) & fetch_url headers.
-- 5) Add missing operational/RLS indexes.
-- 6) Add lease-based collector_locks, atomic sync_events_batch, and cleanup_operational_data RPCs.

-- 1. event_changes: only the collector (service_role) reads/updates change history
drop policy if exists event_changes_read on public.event_changes;
revoke select on public.event_changes from anon, authenticated;

-- 2. devices: restrict writable columns and enforce bounds / JSONB size caps
alter table public.devices drop constraint if exists devices_expo_push_token_key;

revoke insert, update on public.devices from authenticated;
grant insert (id, city, state, lat_rounded, lng_rounded, prefs, alert_filter, alerts_enabled, quiet_start_min, quiet_end_min, digest_mode)
  on public.devices to authenticated;
grant update (city, state, lat_rounded, lng_rounded, prefs, alert_filter, alerts_enabled, quiet_start_min, quiet_end_min, digest_mode)
  on public.devices to authenticated;

alter table public.devices
  add constraint devices_city_len_check check (city is null or length(city) <= 100),
  add constraint devices_state_len_check check (state is null or length(state) <= 100),
  add constraint devices_coords_check check (
    (lat_rounded is null and lng_rounded is null)
    or (lat_rounded between -90 and 90 and lng_rounded between -180 and 180)
  ),
  add constraint devices_prefs_obj_check check (jsonb_typeof(prefs) = 'object' and pg_column_size(prefs) <= 4096),
  add constraint devices_alert_filter_obj_check check (
    alert_filter is null or (jsonb_typeof(alert_filter) = 'object' and pg_column_size(alert_filter) <= 4096)
  );

-- 3. saved_events: cap rows per account to prevent unbounded storage abuse
drop policy if exists saved_insert_own on public.saved_events;
create policy saved_insert_own on public.saved_events
  for insert to authenticated
  with check (
    device_id = (select auth.uid())
    and (select count(*) from public.saved_events s where s.device_id = (select auth.uid())) < 500
  );

-- 4. reports: rate-limit to 10/day per user (protects Telegram admin_queue) and block whitespace-only notes
drop policy if exists reports_insert_own on public.reports;
create policy reports_insert_own on public.reports
  for insert to authenticated
  with check (
    user_id = (select auth.uid())
    and notified = false
    and (select count(*) from public.reports r
         where r.user_id = (select auth.uid())
           and r.created_at > now() - interval '1 day') < 10
  );

alter table public.reports
  add constraint reports_note_not_blank check (note is null or length(btrim(note)) between 1 and 300);

-- 5. submissions: reject whitespace-only strings, invalid themes, and localhost/private-IP URLs
alter table public.submissions
  add constraint submissions_title_not_blank check (length(btrim(title)) between 3 and 200),
  add constraint submissions_organizer_not_blank check (length(btrim(organizer)) between 2 and 150),
  add constraint submissions_city_not_blank check (city is null or length(btrim(city)) between 1 and 80),
  add constraint submissions_themes_valid check (
    cardinality(themes) <= 15
    and themes <@ array[
      'ai_ml','cybersecurity','web','mobile','data_science',
      'blockchain','iot_hardware','open_innovation','coding_contest','other'
    ]::text[]
  );

alter table public.submissions drop constraint if exists submissions_registration_url_check;
alter table public.submissions add constraint submissions_registration_url_check
  check (
    registration_url ~ '^https://[^\s/"<>]+\.[^\s"<>]+$'
    and length(registration_url) <= 500
    and registration_url !~* '^https://(localhost|127\.|10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2[0-9]|3[0-1])\.|0\.0\.0\.0|\[::1\])'
  );

-- 6. register_push_token: empty search_path, explicit input validation, and max 5 tokens per user
create or replace function public.register_push_token(p_token text, p_platform text default 'android')
returns void
language plpgsql
security definer
set search_path = ''
as $$
begin
  if auth.uid() is null then
    raise exception 'sign in first';
  end if;
  if p_token is null or p_token !~ '^Expo(nent)?PushToken\[[^\]]{1,180}\]$' then
    raise exception 'invalid push token';
  end if;
  if p_platform is null or p_platform not in ('android', 'ios') then
    raise exception 'invalid platform';
  end if;

  insert into public.devices (id) values (auth.uid()) on conflict (id) do nothing;

  insert into public.push_tokens (expo_push_token, user_id, platform, updated_at)
  values (p_token, auth.uid(), p_platform, now())
  on conflict (expo_push_token)
  do update set user_id = excluded.user_id, platform = excluded.platform, updated_at = now();

  -- Keep at most 5 most-recently-active phones per user to prevent token-table bloat
  delete from public.push_tokens
  where user_id = auth.uid()
    and expo_push_token not in (
      select expo_push_token from public.push_tokens
      where user_id = auth.uid()
      order by updated_at desc
      limit 5
    );
end;
$$;
revoke all on function public.register_push_token(text, text) from public, anon;
grant execute on function public.register_push_token(text, text) to authenticated;

-- 7. fetch_url & fetch_url_post: guard User-Agent header against CRLF injection / oversize values
create or replace function public.fetch_url(url text, user_agent text)
returns table (status integer, content_type text, body text)
language plpgsql
security definer
set search_path = ''
as $$
begin
  if user_agent is null or length(user_agent) > 256 or user_agent ~ '[\r\n]' then
    raise exception 'fetch_url: invalid user_agent';
  end if;
  if not (
       url ~ '^https://unstop\.com/robots\.txt$'
    or url ~ '^https://unstop\.com/api/public/opportunity/search-result\?[A-Za-z0-9=&_%.-]*$'
    or url ~ '^https://unstop\.com/api/public/competition/[0-9]+$'
    or url ~ '^https://devpost\.com/robots\.txt$'
    or url ~ '^https://devpost\.com/api/hackathons\?[A-Za-z0-9=&_%.-]*$'
    or url ~ '^https://api\.devfolio\.co/robots\.txt$'
    or url ~ '^https://hack2skill\.com/robots\.txt$'
    or url ~ '^https://hack2skill\.com/api/v1/innovator/public/event/public-list\?[A-Za-z0-9=&_%.-]*$'
    or url ~ '^https://www\.hackerearth\.com/robots\.txt$'
    or url ~ '^https://www\.hackerearth\.com/api/events/upcoming/$'
    or url ~ '^https://ethglobal\.com/robots\.txt$'
    or url ~ '^https://ethglobal\.com/events$'
    or url ~ '^https://www\.hackster\.io/robots\.txt$'
    or url ~ '^https://www\.hackster\.io/contests$'
    or url ~ '^https://hackindia\.org/robots\.txt$'
    or url ~ '^https://hackindia\.org/hackathons$'
    or url ~ '^https://reskilll\.com/robots\.txt$'
    or url ~ '^https://reskilll\.com/allhacks$'
    or url ~ '^https://dev\.events/robots\.txt$'
    or url ~ '^https://dev\.events/hackathons(\?page=[0-9]+)?$'
    or url ~ '^https://dev\.events/conferences/[A-Za-z0-9_-]+$'
    or url ~ '^https://www\.knowafest\.com/robots\.txt$'
    or url ~ '^https://www\.knowafest\.com/explore/category/Hackathon$'
    or url ~ '^https://www\.knowafest\.com/feed\.xml$'
    or url ~ '^https://www\.knowafest\.com/event/[a-z0-9-]+$'
  ) then
    raise exception 'fetch_url: url not allowed: %', url;
  end if;
  perform extensions.http_set_curlopt('CURLOPT_TIMEOUT_MS', '20000');
  return query
    select r.status::integer, r.content_type::text, r.content::text
    from extensions.http((
      'GET', url,
      array[extensions.http_header('User-Agent', user_agent)],
      null, null
    )::extensions.http_request) as r;
end;
$$;
revoke all on function public.fetch_url(text, text) from public, anon, authenticated;
grant execute on function public.fetch_url(text, text) to service_role;

create or replace function public.fetch_url_post(url text, body jsonb, user_agent text)
returns table (status integer, content_type text, body_text text)
language plpgsql
security definer
set search_path = ''
as $$
begin
  if user_agent is null or length(user_agent) > 256 or user_agent ~ '[\r\n]' then
    raise exception 'fetch_url_post: invalid user_agent';
  end if;
  if url <> 'https://api.devfolio.co/api/search/hackathons' then
    raise exception 'fetch_url_post: url not allowed: %', url;
  end if;
  if (select array_agg(k order by k) from jsonb_object_keys(body) as k) <> array['from', 'size', 'type']
     or body->>'type' <> 'application_open'
     or jsonb_typeof(body->'from') <> 'number' or (body->>'from')::int not between 0 and 1000
     or jsonb_typeof(body->'size') <> 'number' or (body->>'size')::int not between 1 and 50 then
    raise exception 'fetch_url_post: body not allowed: %', body;
  end if;
  perform extensions.http_set_curlopt('CURLOPT_TIMEOUT_MS', '20000');
  return query
    select r.status::integer, r.content_type::text, r.content::text
    from extensions.http((
      'POST', url,
      array[extensions.http_header('User-Agent', user_agent)],
      'application/json', body::text
    )::extensions.http_request) as r;
end;
$$;
revoke all on function public.fetch_url_post(text, jsonb, text) from public, anon, authenticated;
grant execute on function public.fetch_url_post(text, jsonb, text) to service_role;

-- 8. Missing indexes for feed sync, collector queries, and RLS rate-limit subqueries
create index if not exists events_status_updated_idx on public.events (status, updated_at);
create index if not exists event_changes_pending_idx on public.event_changes (changed_at) where notified = false;
create index if not exists push_tickets_device_kind_sent_idx on public.push_tickets (device_id, kind, sent_at desc);
create index if not exists reports_pending_idx on public.reports (created_at) where notified = false;
create index if not exists reports_event_idx on public.reports (event_id);
create index if not exists reports_user_created_idx on public.reports (user_id, created_at desc);
create index if not exists submissions_user_created_idx on public.submissions (user_id, created_at desc);
create index if not exists submissions_pending_idx on public.submissions (status, created_at) where notified = false;
create index if not exists devices_alerts_enabled_idx on public.devices (id) where alerts_enabled = true;
create index if not exists pending_digest_device_idx on public.pending_digest (device_id);

-- 9. Lease lock table for collector runs (safe under Supavisor transaction pooling)
create table if not exists public.collector_locks (
  lock_name   text primary key,
  holder_id   uuid not null,
  acquired_at timestamptz not null default now(),
  expires_at  timestamptz not null
);
alter table public.collector_locks enable row level security;
revoke all on public.collector_locks from public, anon, authenticated;
grant all on public.collector_locks to service_role;

create or replace function public.acquire_collector_lock(
  p_name text,
  p_holder uuid,
  p_ttl_seconds integer default 900
) returns boolean
language plpgsql
set search_path = ''
as $$
declare
  got uuid;
begin
  insert into public.collector_locks (lock_name, holder_id, acquired_at, expires_at)
  values (p_name, p_holder, now(), now() + make_interval(secs => greatest(60, least(p_ttl_seconds, 3600))))
  on conflict (lock_name) do update
    set holder_id = excluded.holder_id,
        acquired_at = now(),
        expires_at = excluded.expires_at
  where public.collector_locks.expires_at < now()
     or public.collector_locks.holder_id = excluded.holder_id
  returning holder_id into got;

  return got = p_holder;
end;
$$;
revoke all on function public.acquire_collector_lock(text, uuid, integer) from public, anon, authenticated;
grant execute on function public.acquire_collector_lock(text, uuid, integer) to service_role;

create or replace function public.release_collector_lock(p_name text, p_holder uuid)
returns void
language plpgsql
set search_path = ''
as $$
begin
  delete from public.collector_locks
  where lock_name = p_name and holder_id = p_holder;
end;
$$;
revoke all on function public.release_collector_lock(text, uuid) from public, anon, authenticated;
grant execute on function public.release_collector_lock(text, uuid) to service_role;

-- 10. Atomic batch sync RPC (used by collector/sync.py in Module 3)
create or replace function public.sync_events_batch(
  p_events jsonb default '[]'::jsonb,
  p_sources jsonb default '[]'::jsonb,
  p_reviews jsonb default '[]'::jsonb,
  p_changes jsonb default '[]'::jsonb,
  p_moved_ids uuid[] default '{}'
) returns void
language plpgsql
set search_path = ''
as $$
begin
  if jsonb_array_length(coalesce(p_events, '[]'::jsonb)) > 0 then
    insert into public.events (
      id, title, organizer, description_short, mode, venue_address, city, state,
      registration_url, event_url, registration_deadline, start_date, end_date,
      themes, team_min, team_max, solo_allowed, fee_amount, is_paid,
      prize_text, prize_amount_inr, prize_approximate, perks, eligibility_text,
      eligible_degrees, eligible_years, trust_label, warnings, fingerprint,
      status, source_verified, rounds, posted_at, sources, last_checked_at
    )
    select
      x.id, x.title, x.organizer, x.description_short, x.mode, x.venue_address, x.city, x.state,
      x.registration_url, x.event_url, x.registration_deadline, x.start_date, x.end_date,
      coalesce(x.themes, '{}'), x.team_min, x.team_max, x.solo_allowed, x.fee_amount, x.is_paid,
      x.prize_text, x.prize_amount_inr, coalesce(x.prize_approximate, false),
      coalesce(x.perks, '{}'), x.eligibility_text, x.eligible_degrees, x.eligible_years,
      coalesce(x.trust_label, 'check_details'), coalesce(x.warnings, '[]'::jsonb), x.fingerprint,
      coalesce(x.status, 'open'), coalesce(x.source_verified, false),
      coalesce(x.rounds, '[]'::jsonb), x.posted_at, coalesce(x.sources, '{}'),
      coalesce(x.last_checked_at, now())
    from jsonb_to_recordset(p_events) as x(
      id uuid, title text, organizer text, description_short text, mode text, venue_address text,
      city text, state text, registration_url text, event_url text,
      registration_deadline timestamptz, start_date timestamptz, end_date timestamptz,
      themes text[], team_min smallint, team_max smallint, solo_allowed boolean,
      fee_amount integer, is_paid boolean, prize_text text, prize_amount_inr integer,
      prize_approximate boolean, perks text[], eligibility_text text,
      eligible_degrees text[], eligible_years smallint[], trust_label text,
      warnings jsonb, fingerprint text, status text, source_verified boolean,
      rounds jsonb, posted_at timestamptz, sources text[], last_checked_at timestamptz
    )
    on conflict (id) do update set
      title = excluded.title,
      organizer = excluded.organizer,
      description_short = excluded.description_short,
      mode = excluded.mode,
      venue_address = excluded.venue_address,
      city = excluded.city,
      state = excluded.state,
      registration_url = excluded.registration_url,
      event_url = excluded.event_url,
      registration_deadline = excluded.registration_deadline,
      start_date = excluded.start_date,
      end_date = excluded.end_date,
      themes = excluded.themes,
      team_min = excluded.team_min,
      team_max = excluded.team_max,
      solo_allowed = excluded.solo_allowed,
      fee_amount = excluded.fee_amount,
      is_paid = excluded.is_paid,
      prize_text = excluded.prize_text,
      prize_amount_inr = excluded.prize_amount_inr,
      prize_approximate = excluded.prize_approximate,
      perks = excluded.perks,
      eligibility_text = excluded.eligibility_text,
      eligible_degrees = excluded.eligible_degrees,
      eligible_years = excluded.eligible_years,
      trust_label = excluded.trust_label,
      warnings = excluded.warnings,
      fingerprint = excluded.fingerprint,
      status = excluded.status,
      source_verified = excluded.source_verified,
      rounds = excluded.rounds,
      posted_at = excluded.posted_at,
      sources = excluded.sources,
      last_checked_at = excluded.last_checked_at;
  end if;

  if jsonb_array_length(coalesce(p_sources, '[]'::jsonb)) > 0 then
    insert into public.event_sources (
      source, source_event_id, event_id, source_url, raw_hash, missing_runs, last_seen_at, source_updated_at
    )
    select
      x.source, x.source_event_id, x.event_id, x.source_url, x.raw_hash,
      coalesce(x.missing_runs, 0), coalesce(x.last_seen_at, now()), x.source_updated_at
    from jsonb_to_recordset(p_sources) as x(
      source text, source_event_id text, event_id uuid, source_url text,
      raw_hash text, missing_runs smallint, last_seen_at timestamptz, source_updated_at text
    )
    on conflict (source, source_event_id) do update set
      event_id = excluded.event_id,
      source_url = excluded.source_url,
      raw_hash = excluded.raw_hash,
      missing_runs = excluded.missing_runs,
      last_seen_at = excluded.last_seen_at,
      source_updated_at = excluded.source_updated_at;
  end if;

  if jsonb_array_length(coalesce(p_reviews, '[]'::jsonb)) > 0 then
    insert into public.review_queue (reason, event_a, event_b, score)
    select x.reason, x.event_a, x.event_b, x.score
    from jsonb_to_recordset(p_reviews) as x(reason text, event_a uuid, event_b uuid, score smallint);
  end if;

  if jsonb_array_length(coalesce(p_changes, '[]'::jsonb)) > 0 then
    insert into public.event_changes (event_id, changed_fields, old_values, new_values)
    select x.event_id, x.changed_fields, x.old_values, x.new_values
    from jsonb_to_recordset(p_changes) as x(
      event_id uuid, changed_fields text[], old_values jsonb, new_values jsonb
    );
  end if;

  if cardinality(p_moved_ids) > 0 then
    update public.events
    set lat = null, lng = null, location_approximate = false
    where id = any(p_moved_ids);
  end if;
end;
$$;
revoke all on function public.sync_events_batch(jsonb, jsonb, jsonb, jsonb, uuid[]) from public, anon, authenticated;
grant execute on function public.sync_events_batch(jsonb, jsonb, jsonb, jsonb, uuid[]) to service_role;

-- 11. Operational retention cleanup (prunes checked tickets, notified changes, old runs & resolved reviews)
create or replace function public.cleanup_operational_data(
  p_ticket_days integer default 30,
  p_change_days integer default 30,
  p_run_days integer default 90,
  p_review_days integer default 90
) returns table (deleted_tickets integer, deleted_changes integer, deleted_runs integer, deleted_reviews integer)
language plpgsql
set search_path = ''
as $$
declare
  t_cnt integer := 0;
  c_cnt integer := 0;
  r_cnt integer := 0;
  q_cnt integer := 0;
begin
  delete from public.push_tickets
  where checked = true and sent_at < now() - make_interval(days => greatest(7, p_ticket_days));
  get diagnostics t_cnt = row_count;

  delete from public.event_changes
  where notified = true and changed_at < now() - make_interval(days => greatest(7, p_change_days));
  get diagnostics c_cnt = row_count;

  delete from public.source_runs
  where source not like 'health:%' and run_at < now() - make_interval(days => greatest(30, p_run_days));
  get diagnostics r_cnt = row_count;

  delete from public.review_queue
  where resolved = true and created_at < now() - make_interval(days => greatest(30, p_review_days));
  get diagnostics q_cnt = row_count;

  return query select t_cnt, c_cnt, r_cnt, q_cnt;
end;
$$;
revoke all on function public.cleanup_operational_data(integer, integer, integer, integer) from public, anon, authenticated;
grant execute on function public.cleanup_operational_data(integer, integer, integer, integer) to service_role;
