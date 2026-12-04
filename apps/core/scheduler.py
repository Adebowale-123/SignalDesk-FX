"""In-process scheduler: runs the analysis on a timer and keeps a free Render service awake.

Without it, the analysis only runs when a page is opened or an external scheduler calls /engine/tick/,
so a free service that nobody visits falls asleep and stops producing (and trading) signals.

Started once from config/wsgi.py when ENGINE_SCHEDULER is on (one gunicorn worker, so one scheduler).
"""

import logging
import threading
import time
import urllib.request

from django.conf import settings

log = logging.getLogger("apps.core")

CHECK_EVERY = 60  # seconds between "is a cycle due?" checks
_started = False
_lock = threading.Lock()


def keep_awake_url():
    """The service's own public health URL. Requests to it count as traffic, so Render doesn't sleep."""
    base = settings.KEEP_AWAKE_URL.rstrip("/")
    return f"{base}/healthz/" if base else ""


def ping(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "signaldesk-keepawake"}),
                                    timeout=30) as response:
            response.read(16)
        return True
    except Exception as exc:  # a failed ping must never stop the scheduler
        log.warning("Keep-awake ping failed: %s", exc)
        return False


def tick():
    """Start an analysis cycle if one is due. Shares the throttle with /engine/tick/ and page visits."""
    from django.core.cache import cache

    from apps.core.models import SiteSettings

    from .middleware import start_engine

    minutes = SiteSettings.load().engine_interval_minutes
    if cache.add("engine:last-run", True, max(60, minutes * 60 - 30)):
        start_engine()


def _loop():
    from django.db import close_old_connections, connection

    url = keep_awake_url()
    last_ping = 0.0
    log.info("Engine scheduler started (keep-awake: %s)", url or "off")
    while True:
        close_old_connections()
        try:
            tick()
        except Exception:
            log.exception("Scheduled analysis could not start")
        finally:
            connection.close()
        if url and time.monotonic() - last_ping >= settings.KEEP_AWAKE_MINUTES * 60:
            ping(url)
            last_ping = time.monotonic()
        time.sleep(CHECK_EVERY)


def start():
    """Start the scheduler thread once per process. Returns True if it was started now."""
    global _started
    with _lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, name="engine-scheduler", daemon=True).start()
    return True
