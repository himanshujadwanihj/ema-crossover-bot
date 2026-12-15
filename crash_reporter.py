"""
crash_reporter.py — Lightweight backend & frontend crash analytics for AlphaSniper.
Provides:
  - Optional Sentry SDK initialization when SENTRY_DSN is set.
  - Global sys.excepthook + asyncio exception handler hooks.
  - Thread-safe ring buffer of recent crashes (for /api/admin/crashes).
  - Rate-limited Admin Telegram crash alerts (non-blocking).
"""

from collections import deque
from datetime import datetime, timezone
import html
import json
import logging
import os
import sys
import threading
import time
import traceback
import urllib.request
from typing import Any, Dict, List, Optional

logger = logging.getLogger("crash_reporter")

_CRASH_LOCK = threading.Lock()
_RECENT_CRASHES: deque = deque(maxlen=50)
_ALERT_TIMESTAMPS: Dict[str, float] = {}
_INITIALIZED_SERVICES: set = set()


def init_crash_analytics(service_name: str = "alphasniper") -> bool:
    """Initializes optional Sentry SDK if SENTRY_DSN is configured."""
    if service_name in _INITIALIZED_SERVICES:
        return False
    _INITIALIZED_SERVICES.add(service_name)
    dsn = (os.getenv("SENTRY_DSN") or "").strip()
    if not dsn:
        return False
    try:
        import sentry_sdk  # type: ignore

        sentry_sdk.init(
            dsn=dsn,
            environment=(os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("ENVIRONMENT") or "production").strip(),
            release=service_name,
            traces_sample_rate=0.1,
        )
        logger.info(f"Sentry crash analytics initialized for {service_name}.")
        return True
    except Exception as e:
        logger.warning(f"Sentry initialization skipped for {service_name}: {e}")
        return False


def _send_telegram_crash_alert_sync(text: str) -> None:
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("FILTER_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = json.dumps({
            "chat_id": chat_id,
            "text": text[:3900],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=6):
            pass
    except Exception:
        pass


def record_crash(
    source: str,
    err_or_msg: Any,
    context: str = "",
    user_id: Optional[int] = None,
    notify_telegram: bool = True,
    cooldown_sec: float = 600.0,
) -> Dict[str, Any]:
    """Records a crash into the ring buffer, logs it, forwards to Sentry if active, and alerts Admin."""
    if isinstance(err_or_msg, BaseException):
        err_type = type(err_or_msg).__name__
        err_msg = str(err_or_msg)
        tb_text = "".join(traceback.format_exception(type(err_or_msg), err_or_msg, err_or_msg.__traceback__))
    else:
        err_type = "RuntimeError"
        err_msg = str(err_or_msg)
        tb_text = ""

    entry: Dict[str, Any] = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "source": str(source or "unknown")[:64],
        "error_type": err_type[:80],
        "message": err_msg[:500],
        "context": str(context or "")[:240],
        "user_id": user_id,
        "traceback": tb_text[-2000:] if tb_text else "",
    }

    with _CRASH_LOCK:
        _RECENT_CRASHES.appendleft(entry)
        rate_key = f"{entry['source']}:{entry['error_type']}"
        now_ts = time.time()
        should_notify = notify_telegram and (now_ts - _ALERT_TIMESTAMPS.get(rate_key, 0.0) >= cooldown_sec)
        if should_notify:
            _ALERT_TIMESTAMPS[rate_key] = now_ts

    logger.critical(f"CRASH [{entry['source']}] {entry['error_type']}: {entry['message']} ({entry['context']})")

    if isinstance(err_or_msg, BaseException):
        try:
            import sentry_sdk  # type: ignore

            sentry_sdk.capture_exception(err_or_msg)
        except Exception:
            pass

    if should_notify:
        tg_msg = (
            f"🚨 <b>CRASH REPORT [{html.escape(entry['source'])}]</b>\n"
            f"<b>Type:</b> <code>{html.escape(entry['error_type'])}</code>\n"
            f"<b>Context:</b> <code>{html.escape(entry['context'] or '-')}</code>\n"
            f"<b>Error:</b> <code>{html.escape(entry['message'][:300])}</code>"
        )
        threading.Thread(target=_send_telegram_crash_alert_sync, args=(tg_msg,), daemon=True).start()

    return entry


def get_recent_crashes(limit: int = 25) -> List[Dict[str, Any]]:
    """Returns most recent recorded crashes (newest first)."""
    lim = max(1, min(int(limit or 25), 50))
    with _CRASH_LOCK:
        return list(_RECENT_CRASHES)[:lim]


def install_global_crash_hooks(service_name: str = "alphasniper") -> None:
    """Installs sys.excepthook to capture uncaught synchronous crashes."""
    prev_hook = sys.excepthook

    def _crash_excepthook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            prev_hook(exc_type, exc_value, exc_tb)
            return
        record_crash(f"{service_name}.uncaught", exc_value, context="sys.excepthook")
        prev_hook(exc_type, exc_value, exc_tb)

    sys.excepthook = _crash_excepthook


def install_asyncio_crash_handler(loop: Any, service_name: str = "alphasniper") -> None:
    """Installs an asyncio event-loop exception handler for unhandled task exceptions."""
    if loop is None:
        return

    def _loop_exc_handler(_loop, context_dict: dict):
        exc = context_dict.get("exception")
        msg = context_dict.get("message", "Unhandled asyncio exception")
        record_crash(f"{service_name}.asyncio", exc or msg, context=msg)

    loop.set_exception_handler(_loop_exc_handler)
