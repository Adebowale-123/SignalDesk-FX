from datetime import datetime, timedelta, timezone

from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection

from apps.market import data
from apps.market.models import Candle, Instrument

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


class FakeProvider:
    native = {"15m", "1h", "1d"}

    def __init__(self, candles=()):
        self.candles = list(candles)

    def fetch(self, instrument, tf, history=False):
        return self.candles


def candle(i, price=1.0):
    return {"time": T0 + timedelta(minutes=15 * i), "open": price, "high": price, "low": price,
            "close": price, "volume": 0}


class CandleCacheTests(TestCase):
    def setUp(self):
        data.clear_candle_cache()
        self.pair = Instrument.objects.create(symbol="EUR/USD", pip_size=0.0001, yahoo_symbol="EURUSD=X")
        Candle.objects.bulk_create(Candle(instrument=self.pair, timeframe="15m", **candle(i, 1 + i / 1000))
                                   for i in range(100))

    def tearDown(self):
        data.clear_candle_cache()

    def load(self, limit=50):
        return data.load_frame(self.pair, "15m", FakeProvider(), limit=limit)

    def test_same_result_as_reading_the_database(self):
        first = self.load()
        self.assertEqual(len(first), 50)
        self.assertEqual(first.index[-1], T0 + timedelta(minutes=15 * 99))
        self.assertTrue(first.equals(self.load()))

    def test_second_read_only_fetches_newer_candles(self):
        self.load()
        Candle.objects.create(instrument=self.pair, timeframe="15m", **candle(100, 9.0))
        with CaptureQueriesContext(connection) as queries:
            df = self.load()
        self.assertEqual(len(queries), 1)
        self.assertIn('"time" >', queries[0]["sql"])
        self.assertEqual((len(df), df["close"].iloc[-1]), (50, 9.0))

    def test_larger_request_reads_more_history(self):
        self.load(limit=20)
        self.assertEqual(len(self.load(limit=80)), 80)
        self.assertEqual(len(self.load(limit=500)), 100)

    def test_older_candles_inserted_clear_the_cache(self):
        self.load()
        Candle.objects.filter(time=T0 + timedelta(minutes=15 * 60)).update(close=5.0)  # pretend: gap refilled
        data.update_candles(self.pair, "15m", FakeProvider([candle(-1)]), force=True)
        self.assertEqual(self.load(limit=200).index[0], T0 - timedelta(minutes=15))
        self.assertIn(5.0, self.load()["close"].tolist())

    def test_cleared_after_deleting_candles(self):
        self.load()
        Candle.objects.all().delete()
        data.clear_candle_cache()
        self.assertTrue(self.load().empty)
