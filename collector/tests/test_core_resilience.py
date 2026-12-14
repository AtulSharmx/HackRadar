"""Tests for Module 2 core security, secret redaction, input schemas, and collector resilience."""
import uuid

import httpx
import pytest

from collector import community, config, db, logger, main, schemas, telegram
from collector.adapters import devevents, hackindia, knowafest
from collector.models import Event


def test_logger_redacts_secrets_and_urls(capsys):
    # Assemble token-like fixtures at runtime so the repo secret scanner does not flag this test file.
    secret_token = "123456789" + ":" + "AAFakeSecretTokenValueForTests1234"
    jwt = "eyJhbGci" + "OiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoic2VydmljZV9yb2xlIn0.sig1234567890"
    logger.error(
        "probe",
        url=f"https://api.telegram.org/bot{secret_token}/sendMessage",
        auth=f"Bearer {jwt}",
        dsn="postgresql://postgres:" + "supersecret@db.example.com:5432/postgres",
        apikey="sb_" + "secret_abcdefghijklmnop",
        address_key="delhi|delhi|india",
    )
    err = capsys.readouterr().err
    assert secret_token not in err
    assert jwt not in err
    assert "supersecret" not in err
    assert "sb_secret_" not in err
    assert "delhi|delhi|india" in err


def test_telegram_catches_errors_without_leaking_token_and_retries_5xx(monkeypatch, capsys):
    secret = "99887766" + ":" + "AAHiddenBotSecretTokenValue98765"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", secret)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(telegram.time, "sleep", lambda _: None)

    calls = []

    def fail_then_ok(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            return httpx.Response(503, text="upstream down")
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx, "post", fail_then_ok)
    assert telegram.send("hello") is True
    assert len(calls) == 2

    def transport_err(url, **kwargs):
        raise httpx.ConnectError(f"failed talking to {url}")

    monkeypatch.setattr(httpx, "post", transport_err)
    assert telegram.send("hello") is False
    err = capsys.readouterr().err
    assert secret not in err
    assert "telegram_transport_error" in err


def test_pg_in_escapes_injection_and_validates_uuids():
    injected = 'abc"),status.eq.closed,("x'
    res = db.pg_in([injected, 'a\\b'])
    assert res == 'in.("abc\\"),status.eq.closed,(\\"x","a\\\\b")'
    uid = str(uuid.uuid4())
    assert db.pg_in([uid], uuid_only=True) == f'in.("{uid}")'
    with pytest.raises(ValueError):
        db.pg_in(["not-a-uuid"], uuid_only=True)
    assert [len(c) for c in db.chunks(range(250), 100)] == [100, 100, 50]


def test_db_retries_transient_503_and_validates_env(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "http://evil.example.com")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "k")
    with pytest.raises(RuntimeError):
        config.validate_runtime_env()

    monkeypatch.setenv("SUPABASE_URL", "https://proj.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_URL", "https://proj.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_SERVICE_ROLE_KEY", "k")
    monkeypatch.setattr(db.time, "sleep", lambda _: None)

    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        if len(attempts) == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json=[{"id": "1"}])

    d = db.Db()
    d.http = httpx.Client(base_url="https://proj.supabase.co/rest/v1", transport=httpx.MockTransport(handler))
    try:
        rows = d.select_all("events", select="id")
        assert rows == [{"id": "1"}] and len(attempts) == 2
    finally:
        d.close()


def test_schemas_and_adapter_guards():
    assert schemas.safe_int("Free") is None
    assert schemas.safe_float("nan") is None
    assert schemas.safe_int("250.00") == 250

    bad = Event(source="u", source_event_id="1", source_url="https://x.io", title="Hi", registration_url="javascript:alert(1)")
    assert not schemas.validate_event(bad)

    good = Event(
        source="u", source_event_id="1", source_url="https://x.io", title="  Hack 2026  ",
        registration_url="https://x.io/reg", team_min=4, team_max=2, themes=["ai_ml", "bogus"],
    )
    assert schemas.validate_event(good)
    assert good.title == "Hack 2026" and good.team_max is None and good.themes == ["ai_ml"]

    # devevents exact host check allows official URL with ?ref=dev.events
    html = '<a href="https://dev.events/foo">skip</a><a href="https://hack.example.com/?ref=dev.events">go</a>'
    assert devevents.official_link(html) == "https://hack.example.com/?ref=dev.events"

    # Non-numeric fee strings must not crash hackindia or knowafest
    hi = hackindia.parse({
        "id": 9, "title": "Safe Hack", "url": "https://hackindia.org/hackathons",
        "registration_fee": "Free", "registration_fee_currency": "INR", "is_online": True,
    })
    assert hi.fee_amount is None

    kf = knowafest.parse({
        "slug": "safe", "data": {"name": "Safe Fest", "offers": {"price": "Free", "priceCurrency": "INR"}},
        "deadline": None, "link": "https://forms.gle/xyz",
    })
    assert kf.fee_amount is None

    # Corrupt community row is skipped instead of crashing all approved events
    class BadCommunityDb:
        def select_all(self, *a, **k):
            return [{"id": "s1", "title": "Bad", "registration_url": "http://insecure.io", "mode": "online", "registration_deadline": "2099-01-01T00:00:00Z"}]
    assert community.events(BadCommunityDb()) == []


def test_main_exits_cleanly_when_lock_busy_and_releases_on_error(monkeypatch):
    events_log = []

    class LockBusyDb:
        def acquire_lock(self, name, holder):
            events_log.append(("acquire", name))
            return False

        def release_lock(self, name, holder):
            events_log.append(("release", name))

        def close(self):
            events_log.append(("close_db",))

    class FakeClient:
        def close(self):
            events_log.append(("close_client",))

    monkeypatch.setattr(main, "Db", LockBusyDb)
    monkeypatch.setattr(main, "Client", FakeClient)
    assert main.main() == 0
    assert events_log == [("acquire", "collect"), ("close_client",), ("close_db",)]

    events_log.clear()

    class FailingSyncDb(LockBusyDb):
        def acquire_lock(self, name, holder):
            events_log.append(("acquire", name))
            return True

    monkeypatch.setattr(main, "Db", FailingSyncDb)
    monkeypatch.setattr(main, "ADAPTERS", [])
    monkeypatch.setattr(main.community, "events", lambda db: [])
    monkeypatch.setattr(main, "sync", lambda db, evs, down: (_ for _ in ()).throw(RuntimeError("db write failed")))
    assert main.main() == 1
    assert events_log == [("acquire", "collect"), ("release", "collect"), ("close_client",), ("close_db",)]
