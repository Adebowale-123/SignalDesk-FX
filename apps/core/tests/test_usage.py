from datetime import datetime, timedelta, timezone
from unittest import mock

from django.test import TestCase, override_settings

from apps.core import usage
from apps.core.models import SiteSettings
from apps.market import data
from apps.market.models import Candle, Instrument

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


class FakeResult:
    ntuples, nfields = 100, 2

    def get_value(self, row, col):
        return b"x" * 10


class FakeCursor:
    pgresult = FakeResult()


@override_settings(DB_TRANSFER_LIMIT_GB=0.001, DB_SIZE_LIMIT_MB=1000)  # 1 MB transfer allowance
class UsageTests(TestCase):
    def setUp(self):
        usage.take_pending()

    def test_measures_result_sets(self):
        usage._measure(lambda *a: "ok", "SELECT 1", None, False, {"cursor": FakeCursor()})
        self.assertEqual(usage.take_pending(), 100 * (20 + 7 + 8))
        self.assertEqual(usage.take_pending(), 0)

    def test_measuring_never_breaks_a_query(self):
        self.assertEqual(usage._measure(lambda *a: "ok", "SELECT 1", None, False, {"cursor": object()}), "ok")

    def test_monthly_total_warns_once_per_threshold_and_resets(self):
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        with mock.patch("apps.alerts.services.notify") as notify, \
                mock.patch("apps.core.usage.database_size", return_value=1000):
            usage._pending_bytes = 650_000
            usage.record_and_check(now)
            usage.record_and_check(now)  # no new reads: no repeat warning
            usage._pending_bytes = 300_000
            site = usage.record_and_check(now)
        self.assertEqual(site.db_read_bytes, 950_000)
        self.assertEqual(notify.call_count, 2)  # 60% then 85%
        self.assertIn("transfer:85", site.db_usage_warned)
        with mock.patch("apps.alerts.services.notify"), mock.patch("apps.core.usage.database_size", return_value=1):
            site = usage.record_and_check(now + timedelta(days=30))
        self.assertEqual((site.db_usage_month, site.db_read_bytes, site.db_usage_warned), ("2027-01", 0, []))

    def test_status_page_reports_usage(self):
        SiteSettings.load().save()
        SiteSettings.objects.update(db_read_bytes=500_000, db_size_bytes=50_000_000, db_usage_month="2026-12")
        report = usage.report(SiteSettings.load())
        self.assertEqual((report["transfer_pct"], report["size_mb"], report["size_pct"]), (50.0, 50.0, 5.0))


class PruneTests(TestCase):
    def test_keeps_only_the_newest_candles_per_pair_and_timeframe(self):
        pair = Instrument.objects.create(symbol="EUR/USD", pip_size=0.0001, yahoo_symbol="EURUSD=X")
        for tf, n in (("15m", 30), ("1h", 5)):
            Candle.objects.bulk_create(
                Candle(instrument=pair, timeframe=tf, time=T0 + timedelta(minutes=15 * i), open=1, high=1, low=1,
                       close=1) for i in range(n))
        self.assertEqual(data.prune_candles(10), 20)
        kept = Candle.objects.filter(instrument=pair, timeframe="15m")
        self.assertEqual(kept.count(), 10)
        self.assertEqual(kept.order_by("time").first().time, T0 + timedelta(minutes=15 * 20))
        self.assertEqual(Candle.objects.filter(timeframe="1h").count(), 5)
