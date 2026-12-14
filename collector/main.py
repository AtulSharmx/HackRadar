"""One collector run: every adapter fetches + parses (isolated), then everything is deduped and saved together.

Run with:  python -m collector.main
"""
import os
import re
import signal
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from . import community, config, daily, geocode, health, logger, notify, push, quality, schemas
from .adapters import ADAPTERS, HEAVY
from .db import Db, chunks, pg_in
from .http_client import Client
from .sync import sync


def due(adapters, now: datetime, event: str | None) -> list:
    """Scheduled runs fetch the heavy sources only every 6 h; a run started by hand fetches everything.
    A skipped source isn't in ok_sources, so end_of_run doesn't count its events as missing."""
    # the hour the run was scheduled for: collect.yml fires at :47 UTC and GitHub often starts it late
    if event != "schedule" or (now - timedelta(minutes=47)).hour % 6 == 0:
        return list(adapters)
    return [a for a in adapters if a.name not in HEAVY]


def valid(e) -> bool:
    return bool(e.title and len(e.title) >= 3 and re.match(r"^https?://", e.registration_url or "")) and schemas.validate_event(e)


def collect(adapter, client) -> tuple[list, dict]:
    """Fetch + parse one source. Never raises: a broken source must not stop the others."""
    t0 = time.monotonic()
    stat = {"found": 0, "error": None, "fetched": 0, "ok": False, "excluded": {}, "excluded_ids": []}
    events = []
    try:
        raws = adapter.fetch(client)
        stat["fetched"] = len(raws)
        bad = 0
        for raw in raws:
            try:
                e = adapter.parse(raw)
            except Exception:
                bad += 1
                continue
            if valid(e) and adapter.is_relevant(e):
                reason = quality.not_hackathon_reason(e.title)
                if reason:   # quality gate (Plan A2): esports, quizzes, robot races... never reach the feed
                    stat["excluded"][reason] = stat["excluded"].get(reason, 0) + 1
                    stat["excluded_ids"].append(e.source_event_id)
                    continue
                events.append(e)
        if bad:
            stat["error"] = f"{bad} of {len(raws)} records failed to parse"
        stat["ok"] = len(raws) > 0   # fetched fine; parse errors on a few records don't count as down
    except Exception as exc:
        logger.exception("adapter_collect_failed", exc, source=adapter.name)
        stat["error"] = logger.redact(f"{type(exc).__name__}: {exc}")[:1000]
    stat["found"] = len(events)
    stat["ms"] = int((time.monotonic() - t0) * 1000)
    return events, stat


def hide_excluded(db, stats):
    """Events stored before the quality gate existed disappear now, not after 3 missed runs."""
    for name, s in stats.items():
        ids = s.get("excluded_ids") or []
        for batch in chunks(ids, 100):
            # Quote scraped source_event_ids to prevent PostgREST filter injection.
            links = db.select_all("event_sources", select="event_id", source=f"eq.{name}",
                                  source_event_id=pg_in(batch))
            for link_batch in chunks([l["event_id"] for l in links if l.get("event_id")], 100):
                r = db.http.patch("/events", params={"id": pg_in(link_batch, uuid_only=True), "status": "eq.open"},
                                  json={"status": "stale", "trust_label": "stale"})
                r.raise_for_status()


def _install_signal_handlers(stop_event: threading.Event) -> list[tuple[int, object]]:
    previous = []
    def _on_signal(signum, _frame):
        logger.warning("shutdown_signal_received", signal=signum)
        stop_event.set()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            previous.append((sig, signal.getsignal(sig)))
            signal.signal(sig, _on_signal)
    return previous


def _restore_signal_handlers(previous: list[tuple[int, object]]) -> None:
    for sig, handler in previous:
        signal.signal(sig, handler)


def main() -> int:
    run_id = str(uuid.uuid4())
    logger.set_run_id(run_id)
    now = datetime.now(timezone.utc)
    run_started = now.isoformat()
    stop_event = threading.Event()
    prev_signals = _install_signal_handlers(stop_event)

    db, client = Db(), Client()
    lock_acquired = False
    try:
        acquire_lock = getattr(db, "acquire_lock", None)
        if callable(acquire_lock):
            lock_acquired = acquire_lock("collect", run_id)
            if not lock_acquired:
                logger.warning("collector_lock_busy", lock_name="collect")
                return 0

        all_events, stats = [], {}
        adapters = due(ADAPTERS, now, os.environ.get("GITHUB_EVENT_NAME"))   # GitHub Actions sets it: schedule / workflow_dispatch
        skipped = {a.name for a in ADAPTERS if a not in adapters}
        if skipped:
            logger.info("adapters_skipped_heavy", skipped=sorted(skipped))

        for a in adapters:
            if stop_event.is_set():
                logger.warning("collector_stopped_early", before_source=a.name)
                return 130
            events, stats[a.name] = collect(a, client)
            if events and hasattr(a, "enrich") and not stop_event.is_set():
                try:   # details are extra: a failure here must not drop the source's events
                    known = {r["source_event_id"]: r["source_updated_at"] for r in
                             db.select_all("event_sources", select="source_event_id,source_updated_at", source=f"eq.{a.name}")}
                    stats[a.name]["enrich"] = a.enrich(client, events, known, config.MAX_DETAILS_PER_RUN)
                except Exception as exc:
                    logger.exception("adapter_enrich_failed", exc, source=a.name)
                    stats[a.name]["enrich"] = {"error": logger.redact(f"{type(exc).__name__}: {exc}")[:200]}
            all_events += events

        try:   # approved submissions go through the same sync as every platform (dedupe, trust, alerts)
            submitted = community.events(db)
            all_events += submitted
            logger.info("community_loaded", approved_open=len(submitted))
        except Exception as exc:
            logger.exception("community_load_failed", exc)

        # a skipped source counts as down: merging an event's other sources alone would flip its values every hour
        down = skipped | {n for n, s in stats.items() if not s["ok"]}
        try:
            new, n_changes, new_ids = sync(db, all_events, down=down)
            for name, s in stats.items():
                db.log_run(name, s["found"], new.get(name, 0), s["ms"], s["error"])
                logger.info(
                    "source_completed",
                    source=name,
                    fetched=s["fetched"],
                    kept=s["found"],
                    new=new.get(name, 0),
                    duration_ms=s["ms"],
                    details=s.get("enrich"),
                    excluded=s.get("excluded") or None,
                    error=s["error"],
                )
            hide_excluded(db, stats)
            ok = [name for name, s in stats.items() if s["ok"]]
            end = db.rpc("end_of_run", ok_sources=ok, run_started=run_started)[0]
        except Exception as exc:
            logger.exception("critical_persistence_failed", exc)
            return 1

        blocked = end.get("stale_blocked") or 0   # migration 0022's safety brake; the key is missing before it
        logger.info(
            "end_of_run",
            changes=n_changes,
            closed=end["closed_count"],
            stale=end["stale_count"],
            stale_blocked=blocked,
        )

        for step_name, fn in (
            ("geocode", lambda: geocode.run(db)),
            ("push_receipts", lambda: push.check_receipts(db)),
            ("push_new_matches", lambda: notify.push_new_matches(db, new_ids)),
            ("saved_changes", lambda: notify.saved_changes(db)),
            ("admin_queue", lambda: community.admin_queue(db)),
            ("blowup_alert", lambda: health.blowup_alert(db, blocked) if blocked else False),
            ("health_alerts", lambda: health.check_and_alert(db, [a.name for a in ADAPTERS])),
            ("daily_report", lambda: daily.send_if_due(db, now, sum(sum(s["excluded"].values()) for s in stats.values()))),
        ):
            if stop_event.is_set():
                logger.warning("collector_stopped_before_post_step", step=step_name)
                break
            try:
                result = fn()
                logger.info("post_step_done", step=step_name, result=result)
            except Exception as exc:
                logger.exception("post_step_failed", exc, step=step_name)

        # Best-effort operational retention cleanup on real Db instances
        if isinstance(db, Db) and not stop_event.is_set():
            try:
                logger.info("cleanup_operational_data", result=db.rpc("cleanup_operational_data"))
            except Exception as exc:
                logger.exception("cleanup_operational_data_failed", exc)

        return 1 if all(s["found"] == 0 and s["error"] for s in stats.values()) else 0
    finally:
        if lock_acquired:
            try:
                db.release_lock("collect", run_id)
            except Exception as exc:
                logger.exception("release_lock_failed", exc)
        for resource in (client, db):
            close = getattr(resource, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        _restore_signal_handlers(prev_signals)


if __name__ == "__main__":
    sys.exit(main())
