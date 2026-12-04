from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.core import scheduler
from apps.core.models import SiteSettings
from apps.signals.services import run_recorded_cycle


class SchedulerTests(TestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_tick_starts_a_cycle_once_per_interval(self):
        with mock.patch("apps.core.middleware.start_engine") as start:
            scheduler.tick()
            scheduler.tick()
        self.assertEqual(start.call_count, 1)

    @override_settings(KEEP_AWAKE_URL="https://example.onrender.com/")
    def test_keep_awake_url_is_the_health_check(self):
        self.assertEqual(scheduler.keep_awake_url(), "https://example.onrender.com/healthz/")

    @override_settings(KEEP_AWAKE_URL="")
    def test_no_keep_awake_without_a_public_url(self):
        self.assertEqual(scheduler.keep_awake_url(), "")


class RecordedCycleTests(TestCase):
    def test_records_finish_time_and_summary(self):
        with mock.patch("apps.signals.services.run_cycle", return_value={"pairs": 8}):
            run_recorded_cycle()
        site = SiteSettings.load()
        self.assertIsNotNone(site.last_cycle_at)
        self.assertEqual(site.last_cycle_summary, {"pairs": 8})

    def test_a_crash_is_recorded_not_raised(self):
        with mock.patch("apps.signals.services.run_cycle", side_effect=RuntimeError("boom")):
            run_recorded_cycle()
        self.assertIn("boom", SiteSettings.load().last_cycle_summary["error"])

    @override_settings(ENGINE_GAP_ALERT_MINUTES=45)
    def test_warns_after_a_long_stop(self):
        SiteSettings.load().save()
        SiteSettings.objects.update(last_cycle_at=timezone.now() - timedelta(hours=5))
        with mock.patch("apps.signals.services.run_cycle", return_value={}), \
                mock.patch("apps.alerts.services.notify") as notify:
            run_recorded_cycle()
        notify.assert_called_once()
        self.assertIn("5.0 hours", notify.call_args[0][1][0])

    def test_no_warning_when_running_normally(self):
        SiteSettings.load().save()
        SiteSettings.objects.update(last_cycle_at=timezone.now() - timedelta(minutes=5))
        with mock.patch("apps.signals.services.run_cycle", return_value={}), \
                mock.patch("apps.alerts.services.notify") as notify:
            run_recorded_cycle()
        notify.assert_not_called()


@override_settings(ENGINE_TICK_KEY="secret+key")
class StatusTests(TestCase):
    def test_needs_the_key(self):
        self.assertEqual(self.client.get("/engine/status/").status_code, 403)
        self.assertEqual(self.client.get("/engine/status/?key=wrong").status_code, 403)

    def test_reports_pipeline_without_secrets(self):
        site = SiteSettings.load()
        site.telegram_bot_token = "TOKEN-VALUE"
        site.save()
        response = self.client.get("/engine/status/?key=secret%2Bkey")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        for section in ("engine", "strategies", "signals", "alerts", "auto_trading"):
            self.assertIn(section, data)
        self.assertNotIn("TOKEN-VALUE", response.content.decode())
