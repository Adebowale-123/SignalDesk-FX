"""Run slow jobs (analysis, backtests) in a background thread so web requests return at once.

Used on hosting without a separate worker. One job per key at a time in this process.
"""

import logging
import threading

from django.db import close_old_connections, connection

log = logging.getLogger("apps.core")
_running = set()
_lock = threading.Lock()


# Memory- and CPU-heavy jobs. On a small server (Render free: 512 MB) two at once can run it out of memory
# and crash it, so automatic scheduling starts at most one at a time.
HEAVY_PREFIXES = ("tune:", "backtest:", "discover")


def is_running(key):
    return key in _running


def heavy_running():
    """True while any heavy job (tuning, backtest, strategy discovery) runs in this process."""
    return any(key.startswith(HEAVY_PREFIXES) for key in list(_running))


def start(key, fn, *args, **kwargs):
    """Start fn in a thread unless a job with this key is already running. Returns True if started."""
    with _lock:
        if key in _running:
            return False
        _running.add(key)

    def job():
        close_old_connections()
        try:
            fn(*args, **kwargs)
        except Exception:
            log.exception("Background job %s failed", key)
        finally:
            connection.close()
            with _lock:
                _running.discard(key)

    threading.Thread(target=job, name=f"job:{key}", daemon=True).start()
    return True
