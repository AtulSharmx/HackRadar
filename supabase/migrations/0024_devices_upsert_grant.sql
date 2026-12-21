-- 0023 made devices writable only column by column, but left out `id` from UPDATE. The app saves
-- preferences with an upsert (prefs.js: upsert({ id, ...prefs }, { onConflict: 'id' })), and PostgREST's
-- ON CONFLICT ... DO UPDATE SET includes every payload column, `id` too, so every preference save failed with
-- "permission denied for table devices". Granting UPDATE (id) is safe: devices_update_own (0002) checks
-- id = auth.uid() before and after, so a user can only "update" their row's id to the same value.
grant update (id) on public.devices to authenticated;
