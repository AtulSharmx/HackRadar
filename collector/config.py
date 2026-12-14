import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

from . import logger

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")  # local runs; GitHub Actions sets real env vars

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()

_contact = re.sub(r"[\r\n]+", " ", os.environ.get("HACKRADAR_CONTACT", "")).strip()
# Sanitize User-Agent so Postgres fetch_url header guard (0023) never rejects it
USER_AGENT = ("HackRadar/1.0 (hackathon finder for students in India" + (f"; {_contact}" if _contact else "") + ")")[:256]

REQUEST_DELAY_S = 2.0   # min gap between requests to the same host
MAX_PAGES = 20          # per source per run
MAX_DETAILS_PER_RUN = int(os.environ.get("MAX_DETAILS_PER_RUN", "60"))  # detail pages per source per run
if not 1 <= MAX_DETAILS_PER_RUN <= 500:
    raise ValueError(f"MAX_DETAILS_PER_RUN must be between 1 and 500, got {MAX_DETAILS_PER_RUN}")

USD_TO_INR = 88.0       # fixed rate; converted prizes are marked approximate

# trust rules (TRD "Trust labels"); tune here, not in trust.py
FEE_LIMIT = 500                 # ₹ per team; above this with no prize/perk = high_fee
DATE_CONFLICT_DAYS = 1          # sources disagreeing on the deadline by more than this = date_conflict
PLATFORM_HOSTS = ("devpost.com", "unstop.com", "devfolio.co", "forms.gle", "docs.google.com",
                  "forms.office.com", "lu.ma", "luma.com", "typeform.com", "tally.so")
SOCIAL_HOSTS = ("instagram.com", "wa.me", "chat.whatsapp.com", "whatsapp.com", "t.me", "linktr.ee",
                "bit.ly", "tinyurl.com", "rb.gy", "shorturl.at", "cutt.ly")
NO_ORGANIZER_FIELD = ("hack2skill", "hackerearth", "reskilll", "devevents")   # their lists never name one (Devfolio has its own "verified" flag)
DEADLINE_IS_END_DATE = ("devevents", "hackerearth")   # no registration date in their lists: disagreeing is not a conflict
TRUSTED_SOURCES = ("devpost", "unstop", "devfolio", "hack2skill", "hackerearth", "ethglobal", "hackster", "hackindia", "reskilll", "devevents", "community")  # community: admin-reviewed


def editor_url() -> str:
    """Return the Supabase submissions table editor URL without hardcoding project IDs."""
    override = os.environ.get("SUPABASE_EDITOR_URL", "").strip()
    if override:
        return override
    host = urlsplit(os.environ.get("SUPABASE_URL", "").strip()).hostname or ""
    if host.endswith(".supabase.co") and host.count(".") == 2:
        ref = host.split(".", 1)[0]
        return f"https://supabase.com/dashboard/project/{ref}/editor"
    return "https://supabase.com/dashboard"


def validate_runtime_env() -> None:
    """Fail fast at collector/DB startup when required Supabase env vars are missing or malformed."""
    url = os.environ.get("SUPABASE_URL", SUPABASE_URL).strip()
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", SUPABASE_SERVICE_ROLE_KEY).strip()
    if not (url and key):
        raise RuntimeError("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY missing in .env")
    parts = urlsplit(url)
    local = parts.hostname in ("127.0.0.1", "localhost")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise RuntimeError(f"SUPABASE_URL must use https:// (got scheme={parts.scheme!r})")
    tg_token = bool(os.environ.get("TELEGRAM_BOT_TOKEN"))
    tg_chat = bool(os.environ.get("TELEGRAM_CHAT_ID"))
    if tg_token != tg_chat:
        logger.warning("incomplete_telegram_config", has_token=tg_token, has_chat=tg_chat)
