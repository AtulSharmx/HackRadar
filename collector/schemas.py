"""Strict validation helpers and Pydantic DTO schemas for untrusted scraped payloads and community rows."""
import json
import math
import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .config import ROOT

VALID_THEMES = frozenset(json.loads((ROOT / "shared/constants.json").read_text(encoding="utf-8"))["themes"])
_HTTP_URL_RE = re.compile(r'^https?://[^\s"<>]+$', re.I)
_HTTPS_URL_RE = re.compile(r'^https://[^\s/"<>]+\.[^\s"<>]+$', re.I)


def safe_float(value) -> float | None:
    """Parse a finite float from untrusted scraped values, returning None on invalid/NaN/inf."""
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(str(value).strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def safe_int(value) -> int | None:
    """Parse an integer from untrusted scraped values, returning None on invalid input."""
    n = safe_float(value)
    if n is None:
        return None
    return round(n)


class EventSchema(BaseModel):
    """Validates a parsed Event before it enters deduplication and database sync."""

    model_config = ConfigDict(extra="ignore")

    source: str = Field(min_length=1, max_length=40)
    source_event_id: str = Field(min_length=1, max_length=300)
    source_url: str = Field(min_length=8, max_length=500)
    title: str = Field(min_length=3, max_length=200)
    registration_url: str = Field(min_length=8, max_length=500)
    event_url: str | None = Field(default=None, max_length=500)
    mode: Literal["online", "offline", "hybrid"] | None = None
    fee_amount: int | None = Field(default=None, ge=0)
    prize_amount_inr: int | None = Field(default=None, ge=0)
    team_min: int | None = Field(default=None, ge=1, le=100)
    team_max: int | None = Field(default=None, ge=1, le=100)
    themes: list[str] = Field(default_factory=list)

    @field_validator("title", "source", "source_event_id", mode="before")
    @classmethod
    def _strip_text(cls, v):
        return str(v).strip() if v is not None else v

    @field_validator("registration_url", "source_url")
    @classmethod
    def _check_http_url(cls, v: str) -> str:
        if not _HTTP_URL_RE.match(v):
            raise ValueError("invalid http(s) url")
        return v

    @field_validator("event_url")
    @classmethod
    def _check_optional_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not _HTTP_URL_RE.match(v):
            return None
        return v

    @field_validator("themes", mode="before")
    @classmethod
    def _filter_themes(cls, v):
        kept = [t for t in (v or []) if t in VALID_THEMES]
        return kept or ["other"]

    @model_validator(mode="after")
    def _fix_team_bounds(self):
        if self.team_min is not None and self.team_max is not None and self.team_max < self.team_min:
            self.team_max = None
        return self


def validate_event(event) -> bool:
    """Validate an Event instance in-place; returns False when required fields fail schema checks."""
    try:
        checked = EventSchema.model_validate(
            {
                "source": event.source,
                "source_event_id": event.source_event_id,
                "source_url": event.source_url,
                "title": event.title,
                "registration_url": event.registration_url,
                "event_url": event.event_url,
                "mode": event.mode,
                "fee_amount": event.fee_amount,
                "prize_amount_inr": event.prize_amount_inr,
                "team_min": event.team_min,
                "team_max": event.team_max,
                "themes": event.themes,
            }
        )
    except Exception:
        return False
    event.title = checked.title
    event.event_url = checked.event_url
    event.team_max = checked.team_max
    event.themes = checked.themes
    return True


class SubmissionRecord(BaseModel):
    """Validates approved community submission rows fetched from Supabase."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=3, max_length=200)
    registration_url: str = Field(min_length=10, max_length=500)
    organizer: str | None = Field(default=None, max_length=150)
    mode: Literal["online", "offline", "hybrid"]
    city: str | None = Field(default=None, max_length=80)
    registration_deadline: datetime
    start_date: datetime | None = None
    end_date: datetime | None = None
    fee_amount: int | None = Field(default=None, ge=0, le=100000)
    prize_text: str | None = Field(default=None, max_length=200)
    eligibility_text: str | None = Field(default=None, max_length=300)
    themes: list[str] = Field(default_factory=list)

    @field_validator("title", "organizer", "city", mode="before")
    @classmethod
    def _clean_optional_text(cls, v):
        if v is None:
            return None
        s = str(v).strip()
        return s or None

    @field_validator("registration_url")
    @classmethod
    def _check_https(cls, v: str) -> str:
        if not _HTTPS_URL_RE.match(v):
            raise ValueError("submission registration_url must be https://")
        return v

    @field_validator("themes", mode="before")
    @classmethod
    def _clean_themes(cls, v):
        return [t for t in (v or []) if t in VALID_THEMES]
