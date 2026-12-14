"""Tests for Module 3: atomic sync, per-batch push durability, notify ordering, geocode isolation, and daily counts."""
from datetime import datetime, timedelta, timezone
import uuid

import httpx
import pytest

from collector import config, daily, geocode, notify, push, sync
from collector.db import Db
from collector.models import Event


def test_sync_uses_atomic_rpc_and_loads_missing_reopened_ids():
    old_id = str(uuid.uuid4())
    links = [{"source": "unstop", "source_event_id": "42", "event_id": old_id}]
    rpc_calls = []
    select_calls = []

    class RpcDb:
        def select_all(self, table, **params):
            select_calls.append((table, params))
            if table == "event_sources":
                return links
            if table == "events":
                # Simulate windowed load: old_id was closed >30d ago so initial active query omits it
                if "id" in params:
                    return [{
                        "id": old_id, "title": "Returning Hack", "registration_url": "https://unstop.com/h/42",
                        "status": "closed", "fingerprint": None, "sources": ["unstop"],
                    }]
                return []
            return []

        def rpc(self, fn, **args):
            rpc_calls.append((fn, args))
            return None

    ev = Event(
        source="unstop", source_event_id="42", source_url="https://unstop.com/h/42",
        title="Returning Hack", registration_url="https://unstop.com/h/42", mode="online",
    )
    new_cnt, n_changes, new_ids = sync.sync(RpcDb(), [ev])
    assert new_cnt == {} and new_ids == [] and n_changes == 0
    assert len(rpc_calls) == 1 and rpc_calls[0][0] == "sync_events_batch"
    payload = rpc_calls[0][1]
    assert len(payload["p_events"]) == 1 and payload["p_events"][0]["id"] == old_id
    assert payload["p_events"][0]["status"] == "open"
    assert len(payload["p_sources"]) == 1


def test_push_deliver_persists_tickets_per_batch_and_chunks_receipts(monkeypatch):
    posted_batches = []
    patched_batches = []

    class BatchDb:
        def __init__(self):
            self.http = self

        def post(self, table, rows, on_conflict=None):
            if rows:
                posted_batches.append((table, len(rows)))

        def delete(self, path, params):
            return type("R", (), {"raise_for_status": lambda s: None})()

        def patch(self, path, params, json):
            patched_batches.append(params["ticket_id"])
            return type("R", (), {"raise_for_status": lambda s: None})()

        def select_all(self, table, **params):
            return [
                {"ticket_id": f"t{i}", "token": "ExponentPushToken[a]", "sent_at": "2026-09-29T00:00:00+00:00"}
                for i in range(150)
            ]

    call_n = 0

    def post_expo(url, body):
        nonlocal call_n
        call_n += 1
        if url == push.SEND:
            if call_n == 2:
                raise RuntimeError("batch 2 failed")
            return {"data": [{"status": "ok", "id": f"id-{i}"} for i in range(len(body))]}
        return {"data": {f"t{i}": {"status": "ok"} for i in range(150)}}

    monkeypatch.setattr(push, "_post", post_expo)
    outgoing = [("d1", "new_match", {"to": f"ExponentPushToken[{i}]", "title": "x"}) for i in range(120)]
    db = BatchDb()
    with pytest.raises(RuntimeError, match="batch 2 failed"):
        push.deliver(db, outgoing)
    # First 100 tickets were persisted immediately before batch 2 failed!
    assert posted_batches == [("push_tickets", 100)]

    res = push.check_receipts(db, datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc))
    assert res["checked"] == 150 and len(patched_batches) == 2


def test_notify_preserves_pending_digest_when_push_fails(monkeypatch):
    now = datetime(2026, 9, 29, 6, 30, tzinfo=timezone.utc)
    deleted = []

    class FailPushDb:
        def __init__(self):
            self.http = self
            self.pending = [{"device_id": "p1", "event_id": "e1"}]

        def select_all(self, table, **params):
            if table == "push_tokens":
                return [{"expo_push_token": "ExponentPushToken[abc]", "user_id": "p1"}]
            if table == "devices":
                return [{"id": "p1", "lat_rounded": None, "lng_rounded": None, "alerts_enabled": True,
                         "prefs": {"modes": ["online"]}, "quiet_start_min": 1380, "quiet_end_min": 480}]
            if table == "pending_digest":
                return list(self.pending)
            if table == "events":
                return [{"id": "e1", "title": "Hack", "mode": "online", "themes": ["ai_ml"], "status": "open",
                         "trust_label": "trusted_source", "fee_amount": 0, "registration_deadline": "2026-10-04T18:29:00+00:00"}]
            if table == "push_tickets":
                return []
            return []

        def post(self, table, rows, on_conflict=None):
            pass

        def delete(self, path, params):
            deleted.append((path, params))
            return type("R", (), {"raise_for_status": lambda s: None})()

    monkeypatch.setattr(notify.push, "deliver", lambda db, outgoing: (_ for _ in ()).throw(RuntimeError("expo down")))
    db = FailPushDb()
    with pytest.raises(RuntimeError, match="expo down"):
        notify.push_new_matches(db, [], now)
    assert deleted == []


def test_geocode_isolates_failures_caches_partials_and_batches_patches(monkeypatch):
    monkeypatch.setattr(geocode.time, "sleep", lambda _: None)
    e1, e2, e3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    patches = []
    cached = []

    class GeoDb:
        def __init__(self):
            self.http = self

        def select_all(self, table, **params):
            if table == "events":
                return [
                    {"id": e1, "venue_address": "TBA", "city": "Gurugram", "state": "Haryana", "lat": None, "location_approximate": True},
                    {"id": e2, "venue_address": "TBA", "city": "Gurugram", "state": "Haryana", "lat": None, "location_approximate": True},
                    {"id": e3, "venue_address": "Fails Campus", "city": "NowhereTown", "state": "Nowhere", "lat": None, "location_approximate": True},
                ]
            return []

        def post(self, table, rows, on_conflict=None):
            cached.extend(rows)

        def patch(self, path, params, json):
            patches.append((params["id"], json))
            return type("R", (), {"raise_for_status": lambda s: None})()

    def fake_search(self, q):
        raise httpx.ReadTimeout("nominatim timeout")

    monkeypatch.setattr(geocode.Nominatim, "search", fake_search)
    res = geocode.run(GeoDb())
    # e1 & e2 fell back to Gurugram centre and were patched in ONE grouped request; e3 failed cleanly
    assert res["events"] == 2 and res["failed"] == 1
    assert len(patches) == 1 and e1 in patches[0][0] and e2 in patches[0][0]
    assert len(cached) == 1


def test_daily_uses_exact_count_headers_on_real_db(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://proj.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "k")
    monkeypatch.setattr(config, "SUPABASE_URL", "https://proj.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_SERVICE_ROLE_KEY", "k")
    now = datetime(2026, 11, 25, 3, 47, tzinfo=timezone.utc)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/devices"):
            total = "2" if "alerts_enabled" in str(request.url.params) else "5"
            return httpx.Response(200, json=[], headers={"Content-Range": f"0-0/{total}"})
        if request.url.path.endswith("/events"):
            assert "or" in request.url.params
            return httpx.Response(200, json=[{
                "status": "open", "sources": ["unstop"],
                "first_seen_at": (now - timedelta(hours=2)).isoformat(),
                "updated_at": (now - timedelta(hours=2)).isoformat(),
            }])
        return httpx.Response(200, json=[])

    d = Db()
    d.http = httpx.Client(base_url="https://proj.supabase.co/rest/v1", transport=httpx.MockTransport(handler))
    try:
        msg = daily.build(d, now, excluded=1)
        assert "Devices: 5, alerts on: 2" in msg
        assert "Open hackathons: 1" in msg
    finally:
        d.close()
