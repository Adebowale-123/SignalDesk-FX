"""Test helper: a stored economic calendar that covers every test date and blocks nothing."""

from datetime import datetime, timezone

from apps.core.models import SiteSettings
from apps.news.models import EconomicEvent


def cover_all_dates():
    for year in (2000, 2100):
        EconomicEvent.objects.create(title="Bank holiday", currency="XXX", impact="low",
                                     time=datetime(year, 1, 1, tzinfo=timezone.utc))
    site = SiteSettings.load()
    site.calendar_ok_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
    site.save()
