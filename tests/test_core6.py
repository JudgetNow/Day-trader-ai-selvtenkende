"""Offline regression tests. No credentials or network needed."""
from datetime import date, timedelta
import os
import unittest
from unittest.mock import patch

from bot import core6 as c


def sample():
    prices = {}
    day = c.WARMUP
    while day < date(2027, 2, 1):
        if day.weekday() < 5:
            prices[day] = dict.fromkeys(c.SYMBOLS, 100.)
        day += timedelta(days=1)
    prices[date(2026, 11, 30)]["SMH"] = 120.
    prices[date(2026, 12, 31)]["QQQ"] = 130.
    return prices


class TestCore6(unittest.TestCase):
    def test_six_full_months(self):
        data = sample()
        weights, _, first, last = c.signal(data, c.INCEPTION)
        self.assertEqual((first, last), (date(2026, 5, 29), date(2026, 11, 30)))
        self.assertEqual(weights, {"SPY": .5, "SMH": .5})
        data[c.INCEPTION]["QQQ"] = 10000.
        self.assertEqual(c.signal(data, c.INCEPTION)[0], weights)

    def test_cash_and_spy(self):
        data = sample()
        data[date(2026, 11, 30)]["SMH"] = 90.
        self.assertEqual(c.signal(data, c.INCEPTION)[0], {"SPY": .5})
        data[date(2026, 11, 30)]["SPY"] = 102.
        self.assertEqual(c.signal(data, c.INCEPTION)[0], {"SPY": 1.})

    def test_no_reentry_or_future_bar(self):
        data = sample()
        before = {d: x for d, x in data.items() if d < c.INCEPTION}
        self.assertEqual(c.replay(before, 3)["CORE6"].trades, 0)
        mid = {d: x for d, x in data.items() if d < date(2026, 12, 31)}
        self.assertEqual(c.replay(mid, 3)["CORE6"].trades, 2)
        self.assertEqual(c.replay(mid, 3), c.replay(mid, 3))
        book = c.replay(data, 3)["CORE6"]
        self.assertEqual(book.units["SMH"], 0)
        self.assertGreater(book.units["QQQ"], 0)
        self.assertGreaterEqual(book.cash, -1e-7)
        self.assertEqual(c.replay(data, 3)["SPY"].trades, 1)

    def test_costs_and_rounding(self):
        one = {d: x for d, x in sample().items() if d <= c.INCEPTION}
        base, stress = c.replay(one, 3), c.replay(one, 8)
        for name, b in base.items():
            self.assertGreaterEqual(b.cash, -1e-7)
            self.assertLess(b.net, c.CAPITAL)
            self.assertLess(stress[name].net, b.net)
            self.assertTrue(all(isinstance(q, int) and q >= 0 for q in b.units.values()))

    def test_only_paper_data(self):
        with patch.dict(os.environ, {"PAPER_KEY": "AK_test", "PAPER_SECRET": "test"}):
            with self.assertRaises(ValueError):
                c.get(c.BARS)
        with patch.dict(os.environ, {"PAPER_KEY": "PK_test", "PAPER_SECRET": "test"}):
            with self.assertRaises(ValueError):
                c.get("https://paper-api.alpaca.markets/v2/orders")

    def test_fail_closed(self):
        with patch.object(c, "get", return_value={"bars": {}}):
            with self.assertRaises(ValueError):
                c.history([c.INCEPTION])
        with self.assertRaises(ValueError):
            c.signal({}, c.INCEPTION)
        with patch.object(c, "get", return_value=[]):
            with self.assertRaises(ValueError):
                c.calendar(c.INCEPTION)

    def test_monday_before_open(self):
        data = sample()
        days = [d for d in data if d <= c.INCEPTION]
        def fake(endpoint, **params):
            if endpoint == c.CALENDAR:
                return [{"date": str(d)} for d in days]
            self.assertEqual(endpoint, c.BARS)
            self.assertTrue(params["end"].startswith("2026-12-18"))
            return {"bars": {s: [{"t": f"{d}T12:00:00Z", "c": data[d][s]} for d in days[:-1]]
                             for s in c.SYMBOLS}}
        with patch.object(c, "get", side_effect=fake):
            text = c.summary(c.INCEPTION)
        self.assertIn("2026-12-18", text)
        self.assertIn("Første modellkjøp", text)
        self.assertIn("| SMH | +20.00% | 50% |", text)
