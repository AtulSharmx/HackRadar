"""Write one run's parsed events to Supabase: match known links, dedupe new ones, merge, upsert."""
import hashlib
import json
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from . import changes, dedupe, trust
from .db import Db, chunks, pg_in
from .models import Event

SYNC_EVENT_COLS = (
    "id,title,organizer,description_short,mode,venue_address,city,state,lat,lng,location_approximate,"
    "registration_url,event_url,registration_deadline,start_date,end_date,themes,team_min,team_max,"
    "solo_allowed,fee_amount,is_paid,prize_text,prize_amount_inr,prize_approximate,perks,"
    "eligibility_text,eligible_degrees,eligible_years,trust_label,warnings,fingerprint,status,"
    "source_verified,rounds,posted_at,sources,updated_at"
)
ACTIVE_WINDOW_DAYS = 30


def _load_stored(db, links: list[dict], cutoff_iso: str) -> dict[str, dict]:
    """Fetch only active or recently updated events first; look up older linked IDs only if re-seen."""
    if isinstance(db, Db):
        active = db.select_all(
            "events",
            select=SYNC_EVENT_COLS,
            **{"or": f"(status.eq.open,updated_at.gte.{cutoff_iso})"},
        )
    else:
        active = db.select_all("events", select=SYNC_EVENT_COLS)
    return {r["id"]: r for r in active}


def sync(db: Db, events: list[Event], down: set[str] = frozenset()) -> tuple[dict[str, int], int, list[str]]:
    """Returns (new-event counts per source, number of tracked changes recorded, new event ids).
    down: sources that failed or were skipped this run. Events linked to them are left as stored, because merging
    only the surviving source's values would record fake changes (and flip back next run)."""
    now_dt = datetime.now(timezone.utc)
    cutoff_iso = (now_dt - timedelta(days=ACTIVE_WINDOW_DAYS)).isoformat()
    links = db.select_all("event_sources", select="source,source_event_id,event_id")
    link_of = {(l["source"], l["source_event_id"]): l["event_id"] for l in links}
    sources_of = defaultdict(set)
    for l in links:
        sources_of[l["event_id"]].add(l["source"])

    stored = _load_stored(db, links, cutoff_iso)
    unique_events = list({(e.source, e.source_event_id): e for e in events}.values())

    # If a returning event links to an older closed/stale row outside the 30-day window, fetch it on demand.
    missing_ids = sorted({
        link_of[(e.source, e.source_event_id)]
        for e in unique_events
        if (e.source, e.source_event_id) in link_of and link_of[(e.source, e.source_event_id)] not in stored
    })
    for batch in chunks(missing_ids, 100):
        for r in db.select_all("events", select=SYNC_EVENT_COLS, id=pg_in(batch, uuid_only=True)):
            stored[r["id"]] = r

    now = now_dt.isoformat()
    incoming = defaultdict(dict)     # event_id -> {source: row}
    new_ids, new_count, reviews = set(), defaultdict(int), []
    source_rows = []
    # Keep fuzzy-match candidate pool bounded to open/recent rows.
    pool = [
        dict(r) for r in stored.values()
        if r.get("status", "open") == "open" or (r.get("updated_at") or "") >= cutoff_iso
    ]

    for e in unique_events:
        row = e.to_row()
        event_id = link_of.get((e.source, e.source_event_id))
        if event_id is None:
            # never merge two records of the same source: each source's own id is authoritative
            cands = [c for c in pool if e.source not in sources_of[c["id"]]]
            match, s = dedupe.best_match(row, cands)
            if match and s >= dedupe.MERGE_AT:
                event_id = match["id"]
            else:
                event_id = str(uuid.uuid4())
                new_ids.add(event_id)
                new_count[e.source] += 1
                pool.append({"id": event_id, **row})
                if match and s >= dedupe.REVIEW_AT:
                    reviews.append({"reason": "possible_duplicate", "event_a": event_id,
                                    "event_b": match["id"], "score": min(s, 32767)})
            sources_of[event_id].add(e.source)
        incoming[event_id][e.source] = row
        source_rows.append({
            "source": e.source, "source_event_id": e.source_event_id, "event_id": event_id,
            "source_url": e.source_url, "missing_runs": 0, "last_seen_at": now,
            "source_updated_at": e.detail_updated_at,   # None = details still to fetch next run
            "raw_hash": hashlib.sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest(),
        })

    event_rows, change_rows = [], []
    for event_id, by_source in incoming.items():
        old = stored.get(event_id)
        if old and sources_of[event_id] & down:
            continue
        merged = dedupe.merge(list(by_source.values()), old)
        # seen on a source this run and passed is_relevant (still open): reopen if it was closed/stale
        merged["status"] = "open"
        # verified by any platform that lists it (merge would otherwise keep only one row's False/True)
        merged["source_verified"] = any(r.get("source_verified") for r in by_source.values()) or bool((old or {}).get("source_verified"))
        merged["sources"] = sorted(sources_of[event_id])   # the Feed mixes and filters by platform
        merged["warnings"] = trust.red_flags(merged, by_source)
        merged["trust_label"] = trust.label(merged, merged["warnings"], sources_of[event_id])
        merged["fingerprint"] = changes.fingerprint(merged)
        # old fingerprint missing = first run with change tracking: set it, don't report a change
        if old and old.get("fingerprint") and old["fingerprint"] != merged["fingerprint"]:
            change = changes.diff(old, merged)
            if change:
                change_rows.append({"event_id": event_id, **change})
        # only write real changes, so updated_at (what the app syncs on) moves only then
        if old is None or any(not changes.same(merged[k], old.get(k)) for k in merged):
            event_rows.append({"id": event_id, **merged, "last_checked_at": now})

    moved = [c["event_id"] for c in change_rows if {"venue_address", "city"} & set(c["changed_fields"])]

    rpc = getattr(db, "rpc", None)
    if callable(rpc):
        # Persist events, event_sources, reviews, changes, and moved-venue resets in one Postgres transaction.
        rpc(
            "sync_events_batch",
            p_events=event_rows,
            p_sources=source_rows,
            p_reviews=reviews,
            p_changes=change_rows,
            p_moved_ids=moved,
        )
    else:
        db.post("events", event_rows, on_conflict="id")
        db.post("event_sources", source_rows, on_conflict="source,source_event_id")
        db.post("review_queue", reviews)
        db.post("event_changes", change_rows)
        for batch in chunks(moved, 100):
            r = db.http.patch(
                "/events",
                params={"id": pg_in(batch, uuid_only=True)},
                json={"lat": None, "lng": None, "location_approximate": False},
            )
            r.raise_for_status()
    return dict(new_count), len(change_rows), sorted(new_ids)
