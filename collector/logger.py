"""Structured JSON logger with automatic secret and credential redaction."""
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import re
import sys

_RUN_ID: ContextVar[str] = ContextVar("hackradar_run_id", default="local")

# Redact Telegram bot URLs, JWTs, Supabase secret keys, Bearer headers, and Postgres DSNs before emitting logs.
_SECRET_PATTERNS = (
    (re.compile(r"bot\d+:[A-Za-z0-9_-]{10,}"), "bot<REDACTED>"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "<JWT_REDACTED>"),
    (re.compile(r"sb_secret_[A-Za-z0-9_-]{10,}"), "<SECRET_REDACTED>"),
    (re.compile(r"Bearer\s+[A-Za-z0-9._-]+", re.I), "Bearer <REDACTED>"),
    (re.compile(r"postgres(?:ql)?://[^/\s:@]+:[^@\s]+@"), "postgresql://<REDACTED>@"),
)
_SECRET_KEY_RE = re.compile(r"^(?:.*_)?(?:token|secret|password|apikey|service_role_key|authorization)$", re.I)


def set_run_id(run_id: str) -> None:
    """Bind the current run correlation ID to the active execution context."""
    _RUN_ID.set(run_id or "local")


def get_run_id() -> str:
    return _RUN_ID.get()


def redact(value):
    """Recursively scrub credentials and secret tokens from strings and nested payloads."""
    if isinstance(value, str):
        out = value
        for rx, repl in _SECRET_PATTERNS:
            out = rx.sub(repl, out)
        return out
    if isinstance(value, dict):
        return {
            k: ("<REDACTED>" if _SECRET_KEY_RE.match(str(k)) else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def _emit(level: str, event: str, **fields) -> None:
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "run_id": _RUN_ID.get(),
        "event": event,
        **redact(fields),
    }
    stream = sys.stderr if level in ("WARNING", "ERROR") else sys.stdout
    print(json.dumps(payload, ensure_ascii=False, default=str), file=stream)


def info(event: str, **fields) -> None:
    _emit("INFO", event, **fields)


def warning(event: str, **fields) -> None:
    _emit("WARNING", event, **fields)


def error(event: str, **fields) -> None:
    _emit("ERROR", event, **fields)


def exception(event: str, exc: BaseException, **fields) -> None:
    _emit("ERROR", event, error_type=type(exc).__name__, error=redact(str(exc))[:500], **fields)
