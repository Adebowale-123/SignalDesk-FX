"""Store candles and load them as pandas DataFrames for analysis."""

import threading
from datetime import datetime, timedelta, timezone

import pandas as pd

from .models import TIMEFRAMES, Candle

RESAMPLE_SOURCE = {"4h": "1h", "1h": "15m", "30m": "15m", "15m": "5m"}


def source_timeframe(provider, timeframe):
    """The timeframe actually downloaded for `timeframe` (itself, or a smaller one to resample)."""
    tf = timeframe
    while tf not in provider.native:
        tf = RESAMPLE_SOURCE[tf]
    return tf


def needs_update(instrument, timeframe, now=None):
    """True when a newer closed candle should exist than the last one stored."""
    now = now or datetime.now(timezone.utc)
    last = Candle.objects.filter(instrument=instrument, timeframe=timeframe).order_by("-time").values_list(
        "time", flat=True).first()
    if last is None:
        return True
    return last + timedelta(minutes=2 * TIMEFRAMES[timeframe]) <= now


def update_candles(instrument, timeframe, provider, *, history=False, force=False):
    """Download and store closed candles. Returns how many were new."""
    tf = source_timeframe(provider, timeframe)
    if not (history or force or needs_update(instrument, tf)):
        return 0
    if not Candle.objects.filter(instrument=instrument, timeframe=tf).exists():
        history = True  # first download: get enough past data for the long averages
    candles = provider.fetch(instrument, tf, history=history)
    if not candles:
        return 0
    existing = set(Candle.objects.filter(instrument=instrument, timeframe=tf, time__gte=candles[0]["time"])
                   .values_list("time", flat=True))
    new = [Candle(instrument=instrument, timeframe=tf, **c) for c in candles if c["time"] not in existing]
    Candle.objects.bulk_create(new, ignore_conflicts=True, batch_size=1000)
    if new:
        _forget_if_older(instrument.pk, tf, min(c.time for c in new))
    return len(new)


# ---------------------------------------------------------------------------
# In-memory candle cache
#
# The analysis runs every few minutes and needs the latest few thousand candles per pair and timeframe.
# Reading them all from the database each time sent ~50 GB a month over the network (free database
# plans allow ~5 GB). Instead, keep them in memory and read only candles newer than the last one held.
# Candles are closed and never change, so appending is enough; anything that inserts older candles or
# deletes candles clears the cache.
# ---------------------------------------------------------------------------

CACHE_MAX_ROWS = 10000  # bigger requests (backtests, discovery) read the database directly
_cache = {}  # (instrument_id, timeframe) -> {"df": DataFrame, "complete": no older candles exist}
_cache_lock = threading.Lock()


def clear_candle_cache():
    with _cache_lock:
        _cache.clear()


def _forget_if_older(instrument_id, timeframe, oldest_new):
    with _cache_lock:
        entry = _cache.get((instrument_id, timeframe))
        if entry is not None and len(entry["df"]) and oldest_new <= entry["df"].index[-1]:
            del _cache[(instrument_id, timeframe)]


def _query(instrument, timeframe, n, after=None):
    qs = Candle.objects.filter(instrument=instrument, timeframe=timeframe)
    if after is not None:
        qs = qs.filter(time__gt=after)
    rows = list(qs.order_by("-time").values_list("time", "open", "high", "low", "close", "volume")[:n])
    return _frame(list(reversed(rows))), len(rows)


def _source_rows(instrument, timeframe, n):
    """The latest n stored candles, served from memory when possible."""
    if n > CACHE_MAX_ROWS:
        return _query(instrument, timeframe, n)[0]
    key = (instrument.pk, timeframe)
    with _cache_lock:
        entry = _cache.get(key)
    if entry is not None and len(entry["df"]):
        newer, count = _query(instrument, timeframe, CACHE_MAX_ROWS, after=entry["df"].index[-1].to_pydatetime())
        if count >= CACHE_MAX_ROWS:  # fell far behind: start again
            entry = None
        elif count:
            df = pd.concat([entry["df"], newer])
            df = df[~df.index.duplicated(keep="last")].iloc[-CACHE_MAX_ROWS:]
            entry = {"df": df, "complete": entry["complete"] and len(df) < CACHE_MAX_ROWS}
    if entry is None or not len(entry["df"]) or (len(entry["df"]) < n and not entry["complete"]):
        df, count = _query(instrument, timeframe, n)
        entry = {"df": df, "complete": count < n}
    with _cache_lock:
        _cache[key] = entry
    return entry["df"].iloc[-n:]


def prune_candles(keep):
    """Delete all but the newest `keep` candles of each pair and timeframe. Returns how many were deleted."""
    from django.db.models import Count

    deleted = 0
    groups = (Candle.objects.values("instrument_id", "timeframe").annotate(n=Count("id")).filter(n__gt=keep)
              .values_list("instrument_id", "timeframe"))
    for instrument_id, timeframe in list(groups):
        qs = Candle.objects.filter(instrument_id=instrument_id, timeframe=timeframe)
        cutoff = qs.order_by("-time").values_list("time", flat=True)[keep:keep + 1].first()
        if cutoff is not None:
            deleted += qs.filter(time__lte=cutoff).delete()[0]
    if deleted:
        clear_candle_cache()
    return deleted


def _frame(rows):
    df = pd.DataFrame.from_records(rows, columns=["time", "open", "high", "low", "close", "volume"])
    if df.empty:
        return df
    df["time"] = pd.to_datetime(df["time"], utc=True)
    return df.set_index("time").sort_index()


def load_frame(instrument, timeframe, provider, *, limit=3000):
    """Closed candles for `timeframe`, resampled from a smaller timeframe when needed."""
    tf = source_timeframe(provider, timeframe)
    factor = TIMEFRAMES[timeframe] // TIMEFRAMES[tf]
    df = _source_rows(instrument, tf, limit * factor)
    if df.empty or tf == timeframe:
        return df
    rule = f"{TIMEFRAMES[timeframe]}min"
    agg = df.resample(rule, label="left", closed="left", origin="epoch").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    counts = df["close"].resample(rule, label="left", closed="left", origin="epoch").count()
    agg = agg[counts > 0].dropna()
    # Drop the last bucket if it hasn't finished yet.
    last_source_close = df.index[-1] + timedelta(minutes=TIMEFRAMES[tf])
    if len(agg) and agg.index[-1] + timedelta(minutes=TIMEFRAMES[timeframe]) > last_source_close:
        agg = agg.iloc[:-1]
    return agg


def latest_price(instrument):
    candle = Candle.objects.filter(instrument=instrument).order_by("-time").only("close", "time").first()
    return candle.close if candle else None
