import hmac

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, HttpResponseForbidden

from apps.core.models import SiteSettings

from .middleware import start_engine


def healthz(request):
    return HttpResponse("ok", content_type="text/plain")


def engine_tick(request):
    """Called by an external scheduler (e.g. cron-job.org) every few minutes to keep the analysis running.

    Needs ?key=ENGINE_TICK_KEY. Also keeps a free Render service awake.
    """
    key = settings.ENGINE_TICK_KEY
    # "+" in a key arrives as a space when the link isn't URL-encoded (Render's generated keys can contain "+").
    given = request.GET.get("key", "").replace(" ", "+")
    if not key or not hmac.compare_digest(given, key):
        return HttpResponseForbidden("bad key")
    minutes = SiteSettings.load().engine_interval_minutes
    if cache.add("engine:last-run", True, max(60, minutes * 60 - 30)):
        started = start_engine()
        return HttpResponse("started" if started else "already running", content_type="text/plain")
    return HttpResponse("ok, ran recently", content_type="text/plain")


def _key_ok(request):
    key = settings.ENGINE_TICK_KEY
    given = request.GET.get("key", "").replace(" ", "+")
    return bool(key) and hmac.compare_digest(given, key)


def engine_status(request):
    """Health report for the whole pipeline (analysis -> signals -> alerts -> trades). Needs ?key=ENGINE_TICK_KEY.

    Shows only states and yes/no flags, never secrets.
    """
    from datetime import timedelta

    from django.http import JsonResponse
    from django.utils import timezone

    from apps.signals.models import PairState, Signal, StrategyProfile
    from apps.trading.models import AutoTrader, BrokerTrade

    from . import background

    if not _key_ok(request):
        return HttpResponseForbidden("bad key")
    now = timezone.now()
    site = SiteSettings.load()
    trader = AutoTrader.load()
    week = now - timedelta(days=7)
    last = site.last_cycle_at

    def when(dt):
        return dt.isoformat() if dt else None

    from . import usage

    return JsonResponse({
        "now": now.isoformat(),
        "database": usage.report(site),
        "engine": {
            "scheduler_on": settings.ENGINE_SCHEDULER,
            "keep_awake_url_set": bool(settings.KEEP_AWAKE_URL),
            "running_now": background.is_running("engine"),
            "last_cycle_at": when(last),
            "minutes_since_last_cycle": round((now - last).total_seconds() / 60, 1) if last else None,
            "last_cycle_summary": site.last_cycle_summary,
            "data_provider": site.data_provider,
            "pair_errors": list(PairState.objects.exclude(error="").values_list("instrument__symbol", "error")[:10]),
        },
        "strategies": [
            {"id": p.pk, "name": p.name, "entry": p.entry_timeframe, "min_score": p.min_score,
             "last_tuned_at": when(p.last_tuned_at)}
            for p in StrategyProfile.objects.filter(is_active=True)
        ],
        "signals": {
            "last_7_days": Signal.objects.filter(created_at__gte=week).count(),
            "open": Signal.objects.filter(status=Signal.Status.OPEN).count(),
            "latest": [
                {"pair": s.instrument.symbol, "direction": s.direction, "status": s.status,
                 "time": when(s.candle_time), "confidence": s.confidence}
                for s in Signal.objects.select_related("instrument").order_by("-candle_time")[:5]
            ],
        },
        "alerts": {
            "telegram_set": bool(site.telegram_bot_token and site.telegram_chat_id),
            "email_set": bool(site.email_list),
        },
        "auto_trading": {
            "switched_on": trader.enabled,
            "broker": trader.broker_type,
            "capital_credentials_set": bool(trader.capital_api_key and trader.capital_identifier
                                            and trader.capital_password),
            "environment": trader.capital_environment,
            "halted_until": when(trader.halted_until),
            "halt_reason": trader.halt_reason,
            "last_error": trader.last_error,
            "last_sync_at": when(trader.last_sync_at),
            "balance": trader.balance,
            "trades_last_7_days": BrokerTrade.objects.filter(created_at__gte=week)
                                                    .values_list("status", flat=True).count(),
            "latest_trades": list(BrokerTrade.objects.order_by("-created_at")
                                  .values("status", "message", "created_at")[:5]),
        },
    })
