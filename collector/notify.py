"""Alerts: new matching events + changes to saved events, by push only.

Push (B3, docs/design/specs/2026-10-01-b3-push-design.md): devices with alerts on and a token in
push_tokens. New matches go out grouped, never in the device's quiet hours and never within 8 h of the
last one (they wait in pending_digest), so the hourly runs still give at most 2 a day (about 08:17, then
16:17 or 17:17 IST): B3's decision, and what the store listing promises.
Telegram is the admin's console only (B5, plan 7.2): no match or change messages go there.
Every line is built from the stored event, never from fixed placeholder text.
"""
import re
from datetime import datetime, timedelta, timezone

from . import match, push
from .db import chunks, pg_in
from .normalize import IST

CHANGE_PUSH_FIELDS = {"registration_deadline", "venue_address", "city"}   # TRD: other changes don't alert
NEW_CHANNEL, CHANGE_CHANNEL = "new_hackathons", "deadlines"   # Android channels the app creates
GAP = timedelta(hours=8)   # at most one new-match push per device in this window; 2 gaps outlast the 15 h of 08:00-23:00
DEFAULT_QUIET = (23 * 60, 8 * 60)   # IST minutes, same defaults as devices.quiet_start_min / quiet_end_min

# Fetch only alert-relevant columns instead of full JSONB rounds/descriptions.
EVENT_ALERT_COLS = (
    "id,title,mode,city,lat,lng,location_approximate,themes,fee_amount,is_paid,"
    "status,trust_label,registration_deadline,eligible_degrees,solo_allowed"
)
DEVICE_ALERT_COLS = "id,prefs,alert_filter,lat_rounded,lng_rounded,quiet_start_min,quiet_end_min,alerts_enabled"
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _in_ids(values) -> str:
    vals = [str(v) for v in values]
    if all(_SAFE_ID_RE.match(v) for v in vals):
        return f"in.({','.join(vals)})"
    return pg_in(vals)


def _when(v) -> str:
    d = datetime.fromisoformat(v).astimezone(IST)
    return f"{d.day} {d:%b}, {d.hour % 12 or 12}:{d:%M %p}"   # "5 Oct, 6:29 PM", no zero padding


def _fee(e) -> str:
    fee = e.get("fee_amount")
    if fee is None:
        return "Paid, fee amount not listed" if e.get("is_paid") else "Fee not listed"
    return "Free" if fee == 0 else f"Fee ₹{fee:,}"


def _where(e, dev) -> str:
    if e.get("mode") == "online":
        return "Online"
    km = match.distance_km(e, dev)
    place = e.get("city") or "venue not listed"
    far = f", about {round(km)} km" + (" (approx.)" if e.get("location_approximate") else "") if km is not None else ""
    return ("Hybrid · " if e.get("mode") == "hybrid" else "") + place + far


def in_quiet(now: datetime, dev: dict) -> bool:
    t = now.astimezone(IST)
    m = t.hour * 60 + t.minute
    s = dev.get("quiet_start_min", DEFAULT_QUIET[0])
    e = dev.get("quiet_end_min", DEFAULT_QUIET[1])
    if s == e:
        return False
    return s <= m or m < e if s > e else s <= m < e   # s > e: the window crosses midnight


def _day(v) -> str:
    d = datetime.fromisoformat(v).astimezone(IST)
    return f"{d:%a} {d.day} {d:%b}"   # "Fri 3 Oct"


def _short(text: str, n: int = 60) -> str:
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def match_message(events: list[dict], dev: dict) -> dict:
    """One grouped push for a device's new matches (already sorted best first)."""
    if len(events) == 1:
        e = events[0]
        closes = f"Closes {_day(e['registration_deadline'])}" if e.get("registration_deadline") else "Deadline not listed"
        return {"title": f"New hackathon for you: {_short(e['title'])}",
                "body": " · ".join((closes, _where(e, dev), _fee(e))),
                "data": {"kind": "new_match", "ids": [e["id"]]}, "channelId": NEW_CHANNEL}
    more = len(events) - 3
    return {"title": f"{len(events)} new hackathons match",
            "body": ", ".join(_short(e["title"], 40) for e in events[:3]) + (f" and {more} more" if more > 0 else ""),
            "data": {"kind": "new_match", "ids": [e["id"] for e in events[:30]]},   # 30 ids stay far under 4 KB
            "channelId": NEW_CHANNEL}


def change_message(items: list[tuple[dict, dict]]) -> dict:
    """items: (event, change) for one device's saved events that changed in this run."""
    if len(items) > 1:
        return {"title": f"{len(items)} saved hackathons changed",
                "body": ", ".join(_short(e["title"], 40) for e, _ in items[:3]),
                "data": {"kind": "change", "saved": True}, "channelId": CHANGE_CHANNEL, "priority": "high"}
    e, c = items[0]
    fields = CHANGE_PUSH_FIELDS & set(c["changed_fields"])
    f = next(x for x in ("registration_deadline", "venue_address", "city") if x in fields)
    old, new = c["old_values"].get(f), c["new_values"].get(f)
    if f == "registration_deadline":
        show = _when if old and new and _day(old) == _day(new) else _day   # same day: the time is what moved
        title = f"Deadline changed: {_short(e['title'])}"
        body = (f"Now closes {show(new)}" if new else "The deadline is no longer listed") + (f" (was {show(old)})." if old else ".")
    else:
        title = f"Venue changed: {_short(e['title'])}"
        body = f"Now at {new or 'a venue not listed yet'}" + (f" (was {old})." if old else ".")
    return {"title": title, "body": body, "data": {"kind": "change", "eventId": e["id"]},
            "channelId": CHANGE_CHANNEL, "priority": "high"}


def _events(db, ids) -> dict:
    out = {}
    for batch in chunks(sorted(set(ids)), 100):   # keep the URL short
        out.update({
            e["id"]: e
            for e in db.select_all("events", select=EVENT_ALERT_COLS, id=_in_ids(batch))
        })
    return out


def push_devices(db) -> list[tuple[dict, list[str]]]:
    """(device, its tokens) for devices with alerts on and at least one phone registered. A device that
    never finished onboarding is skipped: with no answers at all, its filter would match every event."""
    tokens: dict[str, list[str]] = {}
    for t in db.select_all("push_tokens", select="expo_push_token,user_id"):
        tokens.setdefault(t["user_id"], []).append(t["expo_push_token"])
    if not tokens:
        return []
    return [(d, tokens[d["id"]]) for d in db.select_all("devices", select=DEVICE_ALERT_COLS, alerts_enabled="is.true")
            if d["id"] in tokens and d.get("prefs")]


def push_new_matches(db, new_ids: list[str], now: datetime | None = None) -> int:
    """One grouped push per device: this run's matches plus the ones held back earlier."""
    now = now or datetime.now(timezone.utc)
    devices = push_devices(db)
    if not devices:
        return 0
    held: dict[str, list[str]] = {}
    for p in db.select_all("pending_digest", select="device_id,event_id"):
        held.setdefault(p["device_id"], []).append(p["event_id"])
    events = _events(db, list(new_ids) + [i for ids in held.values() for i in ids])
    recent = {t["device_id"] for t in db.select_all("push_tickets", select="device_id", kind="eq.new_match",
                                                     sent_at=f"gte.{(now - GAP).isoformat()}")}
    outgoing, queue, flushed = [], [], []
    for dev, tokens in devices:
        hits = [events[i] for i in new_ids if i in events and match.matches(events[i], dev, now)]
        if in_quiet(now, dev) or dev["id"] in recent:
            queue += [{"device_id": dev["id"], "event_id": e["id"]} for e in hits]
            continue
        waiting = [events[i] for i in held.get(dev["id"], []) if i in events and match.matches(events[i], dev, now)]
        if dev["id"] in held:
            flushed.append(dev["id"])   # sent now, or closed / no longer matching: either way done
        both = list({e["id"]: e for e in waiting + hits}.values())
        if not both:
            continue
        both.sort(key=lambda e: (-match.score(e, dev, now)[0], e.get("registration_deadline") or "9999"))
        msg = match_message(both, dev)
        outgoing += [(dev["id"], "new_match", {**msg, "to": t}) for t in tokens]

    # Deliver pushes before clearing pending_digest so a transient Expo outage never drops held matches.
    accepted = push.deliver(db, outgoing) if outgoing else 0
    for batch in chunks(queue, 200):
        db.post("pending_digest", batch, on_conflict="device_id,event_id")
    for dev_id in flushed:
        db.http.delete("/pending_digest", params={"device_id": f"eq.{dev_id}"}).raise_for_status()
    return accepted


def _push_changes(db, pending: list[dict]) -> int:
    devices = push_devices(db)
    if not devices:
        return 0
    ids = {c["event_id"] for c in pending if CHANGE_PUSH_FIELDS & set(c["changed_fields"])}
    if not ids:
        return 0
    events = _events(db, ids)
    saved = []
    # Chunk PostgREST in.() filters to prevent HTTP 414 URI Too Long.
    for batch in chunks(sorted(ids), 100):
        saved.extend(db.select_all("saved_events", select="device_id,event_id", event_id=_in_ids(batch)))
    outgoing = []
    for dev, tokens in devices:
        mine = {s["event_id"] for s in saved if s["device_id"] == dev["id"]}
        latest = {}   # one line per event: its latest change in this batch
        for c in pending:
            if c["event_id"] in mine and c["event_id"] in events and CHANGE_PUSH_FIELDS & set(c["changed_fields"]):
                latest[c["event_id"]] = (events[c["event_id"]], c)
        if latest:
            msg = change_message(list(latest.values()))
            outgoing += [(dev["id"], "change", {**msg, "to": t}) for t in tokens]
    return push.deliver(db, outgoing) if outgoing else 0


def saved_changes(db, now: datetime | None = None) -> int:
    """Push deadline/venue changes on saved events, then mark every pending change as handled.
    Between 11 pm and 8 am IST nothing is sent and nothing is marked: the next run handles them.
    ponytail: one quiet window for every device; per-device quiet hours for changes come with B4."""
    now = now or datetime.now(timezone.utc)
    if in_quiet(now, {}):
        return 0
    pending = db.select_all("event_changes", select="*", notified="is.false", order="changed_at")
    if not pending:
        return 0
    sent = _push_changes(db, pending)
    for batch in chunks([c["id"] for c in pending], 100):
        r = db.http.patch("/event_changes", params={"id": pg_in(batch)}, json={"notified": True})
        r.raise_for_status()
    return sent
