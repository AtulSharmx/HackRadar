"""Admin messages to my Telegram chat. Missing token/chat id = print instead (local runs, tests)."""
import html
import os
import time

import httpx

from . import logger


def esc(text) -> str:
    return html.escape(str(text), quote=False)


def esc_attr(text) -> str:
    """For values inside an attribute (href="..."): quotes escaped too, so a link can't break out."""
    return html.escape(str(text), quote=True)


def send(text_html: str) -> bool:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        logger.info("telegram_dry_run", length=len(text_html))
        print("[telegram not configured]\n" + text_html)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat,
        "text": text_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    # Catch httpx.HTTPError inside send() so bot<TOKEN> in the request URL never leaks into tracebacks.
    for attempt in range(2):
        try:
            r = httpx.post(url, timeout=20, json=payload)
        except httpx.HTTPError as exc:
            logger.error("telegram_transport_error", error_type=type(exc).__name__)
            return False
        if r.status_code == 200:
            return True
        if attempt == 0 and (r.status_code == 429 or r.status_code >= 500):
            time.sleep(1.5)
            continue
        logger.error("telegram_http_error", status=r.status_code, body=r.text[:200])
        return False
    return False
