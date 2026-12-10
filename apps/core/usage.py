"""Watch database usage against free-plan limits, and warn well before a limit cuts the database off.

Free database plans cap two things per month: data sent out of the database ("egress" / "network transfer")
and storage. Neon cut SignalDesk off in Dec 2026 when egress passed 5 GB. This module:

- estimates bytes read from the database (every query result, measured by psycopg as it arrives),
- measures the database size,
- keeps monthly totals in SiteSettings and sends a Telegram/email warning at each threshold.

The egress figure is an estimate from the app's side (the provider also counts protocol and TLS overhead),
so warnings start early.
"""

import logging
import threading

from django.conf import settings
from django.db import connection
from django.db.backends.signals import connection_created
from django.utils import timezone

log = logging.getLogger("apps.core")

WARN_AT = (0.6, 0.85)  # fractions of each limit that trigger a warning (once per month each)
_lock = threading.Lock()
_pending_bytes = 0


def _measure(execute, sql, params, many, context):
    """Django execute wrapper: count the size of each result set sent by PostgreSQL."""
    global _pending_bytes
    result = execute(sql, params, many, context)
    try:
        pg = getattr(context["cursor"], "pgresult", None)
        if pg is not None and pg.ntuples:
            first_row = sum(len(pg.get_value(0, c) or b"") for c in range(pg.nfields))
            size = pg.ntuples * (first_row + 7 + 4 * pg.nfields)  # values + DataRow message overhead
            with _lock:
                _pending_bytes += size
    except Exception:  # measuring must never break a query
        pass
    return result


def _install(sender, connection, **kwargs):
    if connection.vendor == "postgresql" and _measure not in connection.execute_wrappers:
        connection.execute_wrappers.append(_measure)


connection_created.connect(_install, dispatch_uid="signaldesk-db-usage")


def take_pending():
    global _pending_bytes
    with _lock:
        value, _pending_bytes = _pending_bytes, 0
    return value


def database_size():
    """Bytes used by the database, or None if unknown."""
    try:
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_database_size(current_database())")
                return int(cursor.fetchone()[0])
        if connection.vendor == "sqlite":
            from pathlib import Path

            path = Path(str(connection.settings_dict["NAME"]))
            return path.stat().st_size if path.is_file() else None  # None for in-memory test databases
    except Exception:
        log.exception("Could not measure the database size")
    return None


def limits():
    return {"transfer": settings.DB_TRANSFER_LIMIT_GB * 1e9, "size": settings.DB_SIZE_LIMIT_MB * 1e6}


def record_and_check(now=None):
    """Add this period's reads to the monthly total, refresh the size, and warn if a threshold is crossed."""
    from django.db.models import F

    from apps.core.models import SiteSettings

    now = now or timezone.now()
    month = now.strftime("%Y-%m")
    added = take_pending()
    site = SiteSettings.load()
    if site.db_usage_month != month:  # new month: transfer allowance resets
        SiteSettings.objects.filter(pk=site.pk).update(db_usage_month=month, db_read_bytes=added,
                                                       db_usage_warned=[])
    else:
        SiteSettings.objects.filter(pk=site.pk).update(db_read_bytes=F("db_read_bytes") + added)
    size = database_size()
    if size is not None:
        SiteSettings.objects.filter(pk=site.pk).update(db_size_bytes=size)
    site.refresh_from_db()
    if _warn(site):
        site.refresh_from_db()
    return site


def report(site):
    cap = limits()
    used = {"transfer": site.db_read_bytes or 0, "size": site.db_size_bytes or 0}
    return {
        "month": site.db_usage_month,
        "transfer_mb": round(used["transfer"] / 1e6, 1),
        "transfer_limit_mb": round(cap["transfer"] / 1e6),
        "transfer_pct": round(100 * used["transfer"] / cap["transfer"], 1) if cap["transfer"] else None,
        "size_mb": round(used["size"] / 1e6, 1) if site.db_size_bytes is not None else None,
        "size_limit_mb": round(cap["size"] / 1e6),
        "size_pct": round(100 * used["size"] / cap["size"], 1) if cap["size"] and site.db_size_bytes else None,
    }


def worst_pct(site):
    r = report(site)
    return max(r["transfer_pct"] or 0, r["size_pct"] or 0)


def _warn(site):
    from apps.core.models import SiteSettings

    r = report(site)
    warned = list(site.db_usage_warned or [])
    lines = []
    for kind, pct, text in (
        ("transfer", r["transfer_pct"], f"Data read this month: ~{r['transfer_mb']:.0f} MB of {r['transfer_limit_mb']} MB"),
        ("size", r["size_pct"], f"Database size: {r['size_mb']} MB of {r['size_limit_mb']} MB"),
    ):
        if pct is None:
            continue
        for level in WARN_AT:
            tag = f"{kind}:{int(level * 100)}"
            if pct >= level * 100 and tag not in warned:
                warned.append(tag)
                lines.append(f"{text} ({pct:.0f}%).")
    if not lines:
        return False
    SiteSettings.objects.filter(pk=site.pk).update(db_usage_warned=warned)
    lines.append("If a limit is reached the database provider cuts the database off and SignalDesk stops. "
                 "Ask for the usage to be reduced, or upgrade the database plan.")
    try:
        from apps.alerts.services import notify

        notify("SignalDesk database usage warning", lines)
    except Exception:
        log.exception("Could not send the database usage warning")
    return True
