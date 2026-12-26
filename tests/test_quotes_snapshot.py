"""Tests for quotes_snapshot.py's roll targets for short puts.

Run:  gui-env/bin/python -m unittest discover tests

No network: the Schwab client is a stub that honours the chain call's strike
and date window, so the next-weekly fallback is tested as Schwab would answer
it. Importing quotes_snapshot does not change the working directory (only
main() does), so this file leaves the other tests' temp directories alone.
"""
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import quotes_snapshot as qs
from core import brokers
from core import tastytrade_client as tt
from tests.fakes import CREDS, FakeClient, FakeTastySession, _chain, _tq

from tests.fakes import FRI  # noqa: E402  a Friday; 24 Dec 2026 is the Christmas Thursday
WED_NEXT = date(2026, 12, 2)


def _row(strike=50.0, price=None, expiry=FRI, bid=None, ask=None, mark=None,
         typ="P", account="LSO", underlying="X"):
    intrinsic = None
    if price is not None:
        diff = strike - price if typ == "P" else price - strike
        intrinsic = round(max(0.0, diff), 4)
    return {"account": account, "symbol": f"{underlying} {expiry} {typ}{strike:g}",
            "underlying": underlying, "type": typ, "strike": strike,
            "expiry": expiry.isoformat(), "qty": -1, "bid": bid, "ask": ask,
            "mark": mark, "underlying_last": price, "intrinsic": intrinsic}


def _itm(pct, strike=50.0):
    """Underlying price that leaves a put at `strike` `pct` ITM (price-denominated)."""
    return strike / (1 + pct)


class ThisFriday(unittest.TestCase):
    def test_weekdays_and_weekend(self):
        self.assertEqual(qs._this_friday(date(2026, 11, 23)), FRI)     # Monday
        self.assertEqual(qs._this_friday(FRI), FRI)
        self.assertEqual(qs._this_friday(date(2026, 11, 28)), FRI + timedelta(7))  # Sat
        self.assertEqual(qs._this_friday(date(2026, 11, 29)), FRI + timedelta(7))  # Sun


class NeedsTarget(unittest.TestCase):
    def weeks(self, pct, expiry=FRI, **kw):
        return qs._needs_target(_row(price=_itm(pct), expiry=expiry, **kw), FRI)

    def test_bands_for_an_expiring_line(self):
        self.assertEqual(self.weeks(0.07), 1)
        self.assertEqual(self.weeks(0.12), 2)
        self.assertEqual(self.weeks(0.17), 3)
        self.assertEqual(self.weeks(0.25), 4)

    def test_pct_itm_is_price_denominated(self):
        # 50 strike, 47.5 price: 5.26% of price (needs a roll), 5.0% of strike.
        self.assertEqual(qs._needs_target(_row(price=47.5), FRI), 1)
        # 47.7: 4.8% of price -> under 5%, so a line expiring next week holds.
        self.assertIsNone(qs._needs_target(_row(price=47.7, expiry=FRI + timedelta(7)), FRI))

    def test_at_band_holds(self):
        self.assertIsNone(self.weeks(0.07, expiry=FRI + timedelta(weeks=1)))
        self.assertIsNone(self.weeks(0.12, expiry=FRI + timedelta(weeks=2)))
        self.assertEqual(self.weeks(0.12, expiry=FRI + timedelta(weeks=1)), 2)

    def test_maxed_line_gets_no_target(self):
        self.assertIsNone(self.weeks(0.30, expiry=FRI + timedelta(weeks=4)))
        self.assertIsNone(self.weeks(0.30, expiry=date(2026, 12, 24)))   # holiday Thursday

    def test_mid_week_expiry_in_the_band_week_is_at_band(self):
        self.assertIsNone(self.weeks(0.07, expiry=WED_NEXT))
        self.assertEqual(self.weeks(0.12, expiry=WED_NEXT), 2)

    def test_under_five_percent_waits_for_expiration_day(self):
        self.assertIsNone(self.weeks(0.03, expiry=FRI + timedelta(7)))
        self.assertEqual(self.weeks(0.03), 1)

    def test_expiring_near_otm(self):
        self.assertEqual(qs._needs_target(_row(price=50 * 1.02), FRI), 1)    # 2% OTM
        self.assertIsNone(qs._needs_target(_row(price=50 * 1.04), FRI))      # 4% OTM

    def test_calls_and_missing_price_skipped(self):
        self.assertIsNone(qs._needs_target(_row(price=40.0, typ="C"), FRI))
        self.assertIsNone(qs._needs_target(_row(price=None), FRI))


class RollTarget(unittest.TestCase):
    def test_deep_itm_close_cost_is_at_least_intrinsic(self):
        # Old 9.80/10.20 mid 10.00 under 10.30 intrinsic: closing costs >= 10.30.
        row = _row(price=39.70, bid=9.80, ask=10.20, mark=10.00)
        c = FakeClient([(FRI + timedelta(weeks=4), 50.0, 10.60, 11.00, 10.80)])
        t = qs._roll_target(brokers.Sources(schwab=c), row, 4, FRI)
        self.assertFalse(t["old_quote_unreliable"])
        self.assertEqual(t["credit_mid"], 0.80)        # what ToS's mid shows
        self.assertEqual(t["credit_est"], 0.30)        # 10.60 bid - 10.30 intrinsic
        self.assertEqual(t["min_credit"], 0.6)
        self.assertLess(t["credit_est"], t["min_credit"])

    def test_placeholder_quote_on_expiring_otm_put(self):
        # FLY 27 Nov 2026: 19P expiring, 0.00/1.00 placeholder; filled at 0.70.
        row = _row(strike=19.0, price=19.32, bid=0.0, ask=1.0, mark=0.5, underlying="FLY")
        c = FakeClient([(FRI + timedelta(7), 19.0, 0.70, 1.00, 0.85)])
        t = qs._roll_target(brokers.Sources(schwab=c), row, 1, FRI)
        self.assertTrue(t["old_quote_unreliable"])
        self.assertEqual(t["credit_mid"], 0.35)
        self.assertEqual(t["credit_natural"], -0.30)
        self.assertEqual(t["credit_est"], 0.68)        # new bid - 0.02
        self.assertEqual(t["weeks_added"], 1)

    def test_sound_otm_quote_uses_old_mid(self):
        row = _row(price=51.0, bid=0.20, ask=0.24, mark=0.22)
        c = FakeClient([(FRI + timedelta(7), 50.0, 0.90, 1.00, 0.95)])
        self.assertEqual(qs._roll_target(brokers.Sources(schwab=c), row, 1, FRI)["credit_est"], 0.68)

    def test_wide_spread_marks_old_quote_unreliable(self):
        self.assertTrue(qs._unreliable(0.10, 0.90, 0.50))
        self.assertTrue(qs._unreliable(0.0, 0.05, 0.03))
        self.assertTrue(qs._unreliable(0.20, None, 0.25))
        self.assertFalse(qs._unreliable(0.40, 0.50, 0.45))

    def test_holiday_thursday_counts_as_its_friday(self):
        row = _row(price=_itm(0.25), bid=12, ask=12.4, mark=12.2)
        c = FakeClient([(date(2026, 12, 24), 50.0, 12.5, 12.9, 12.7)])
        t = qs._roll_target(brokers.Sources(schwab=c), row, 4, FRI)
        self.assertEqual(t["expiry"], "2026-12-24")
        self.assertEqual(t["weeks_added"], 4)
        self.assertFalse(t["past_cap"])

    def test_mid_week_old_expiry_counts_whole_weeks(self):
        row = _row(price=_itm(0.12), expiry=WED_NEXT, bid=6, ask=6.2, mark=6.1)
        c = FakeClient([(FRI + timedelta(weeks=2), 50.0, 6.5, 6.7, 6.6)])
        t = qs._roll_target(brokers.Sources(schwab=c), row, 2, FRI)
        self.assertEqual(t["weeks_added"], 1)
        self.assertEqual(t["min_credit"], 0.15)

    def test_strike_missing_at_band_falls_to_next_weekly(self):
        row = _row(price=_itm(0.12), bid=6, ask=6.2, mark=6.1)
        c = FakeClient([(FRI + timedelta(weeks=2), 55.0, 9, 9.2, 9.1),    # other strike
                        (FRI + timedelta(weeks=3), 50.0, 6.8, 7.0, 6.9)])
        t = qs._roll_target(brokers.Sources(schwab=c), row, 2, FRI)
        self.assertEqual(t["expiry"], (FRI + timedelta(weeks=3)).isoformat())
        self.assertEqual(t["weeks_added"], 3)
        self.assertFalse(t["past_cap"])

    def test_fallback_past_the_cap_is_flagged(self):
        row = _row(price=_itm(0.25), bid=12, ask=12.4, mark=12.2)
        c = FakeClient([(FRI + timedelta(weeks=5), 50.0, 13, 13.4, 13.2)])
        t = qs._roll_target(brokers.Sources(schwab=c), row, 4, FRI)
        self.assertTrue(t["past_cap"])
        self.assertEqual(t["weeks_added"], 5)

    def test_no_search_beyond_the_next_weekly(self):
        # A monthly 3 weeks past the cap is not a roll target.
        row = _row(price=_itm(0.25), bid=12, ask=12.4, mark=12.2)
        c = FakeClient([(date(2027, 1, 15), 50.0, 13, 13.4, 13.2)])
        self.assertIn("error", qs._roll_target(brokers.Sources(schwab=c), row, 4, FRI))
        _, _, frm, to = c.calls[0]
        self.assertEqual((frm, to), (date(2026, 12, 24), date(2027, 1, 1)))

    def test_chain_failure_is_recorded_auth_failure_drops_schwab(self):
        row = _row(price=_itm(0.07), bid=3, ask=3.2, mark=3.1)
        src = brokers.Sources(schwab=FakeClient(error=RuntimeError("503 boom")))
        self.assertIn("503 boom", qs._roll_target(src, row, 1, FRI)["error"])
        self.assertIsNotNone(src.schwab)                 # one bad call isn't fatal
        src = brokers.Sources(schwab=FakeClient(error=RuntimeError("invalid_grant")))
        qs._roll_target(src, row, 1, FRI)
        self.assertIsNone(src.schwab)
        self.assertTrue(src.schwab_login_expired)
        self.assertIn("core.schwab_client login", src.errors["schwab"][0])


class AddRollTargets(unittest.TestCase):
    def test_line_held_in_several_accounts_costs_one_chain_call(self):
        price = _itm(0.07)
        rows = [_row(price=price, bid=3.3, ask=3.5, mark=3.4, account=a)
                for a in ("IRA", "LSO", "Michelle LSO")]
        rows.append(_row(strike=40.0, price=price, account="LSO"))      # OTM, no target
        c = FakeClient([(FRI + timedelta(7), 50.0, 3.6, 3.8, 3.7)])
        qs.add_roll_targets(brokers.Sources(schwab=c), rows, FRI)
        self.assertEqual(len(c.calls), 1)
        self.assertEqual(rows[0]["roll_target"], rows[2]["roll_target"])
        self.assertEqual(rows[0]["roll_target"]["credit_est"], 0.2)     # 3.60 - 3.40
        self.assertNotIn("roll_target", rows[3])


class PositionsFile(unittest.TestCase):
    def test_file_shorts_are_ready_for_a_roll_check(self):
        payload = brokers.book_payload(
            [{"account": "LSO", "symbol": "X", "shares": 100.0, "source": "schwab"}],
            [{"account": "LSO", "symbol": f"X     {FRI:%y%m%d}P00050000",
              "underlying": "X", "type": "P", "strike": 50.0, "expiry": FRI,
              "qty": -1, "source": "schwab"}],
            source_mode="auto")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "positions.json"
            path.write_text(json.dumps(payload))
            stocks, options, raw = brokers.load_book(path)
        held, shorts = brokers.held_and_shorts(stocks, options)
        self.assertEqual(held, ["X"])
        self.assertEqual(shorts[0]["expiry"], FRI)
        self.assertEqual(shorts[0]["account"], "LSO")
        self.assertEqual(raw["as_of"], payload["as_of"])


class RollTargetFallback(unittest.TestCase):
    ROW = _row(price=_itm(0.07), bid=3.3, ask=3.5, mark=3.4)
    NEXT = FRI + timedelta(7)
    NEXT_PUT = f"X     {NEXT:%y%m%d}P00050000"

    def _tasty(self):
        return tt.TastyClient(CREDS, FakeTastySession(
            chains={"X": _chain((FRI, [50.0]), (self.NEXT, [45.0, 50.0]),
                                (FRI + timedelta(14), [50.0]))},
            quotes={self.NEXT_PUT: _tq(self.NEXT_PUT, 3.6, 3.8, 3.7)}))

    def test_tastytrade_chain_when_schwab_is_out(self):
        t = qs._roll_target(brokers.Sources(None, self._tasty()), self.ROW, 1, FRI)
        self.assertEqual(t["source"], "tastytrade")
        self.assertEqual((t["symbol"], t["expiry"]), (self.NEXT_PUT, self.NEXT.isoformat()))
        self.assertEqual(t["credit_est"], 0.2)                 # 3.60 - 3.40

    def test_schwab_chain_error_falls_back_to_tastytrade(self):
        src = brokers.Sources(FakeClient(error=RuntimeError("503 boom")), self._tasty())
        t = qs._roll_target(src, self.ROW, 1, FRI)
        self.assertEqual(t["source"], "tastytrade")
        self.assertIsNotNone(src.schwab)

    def test_schwab_answers_first(self):
        c = FakeClient([(self.NEXT, 50.0, 3.6, 3.8, 3.7)])
        t = qs._roll_target(brokers.Sources(c, self._tasty()), self.ROW, 1, FRI)
        self.assertEqual(t["source"], "schwab")

    def test_both_failing_reports_both(self):
        tasty = tt.TastyClient(CREDS, FakeTastySession(fail=RuntimeError("HTTP 502")))
        src = brokers.Sources(FakeClient(error=RuntimeError("503 boom")), tasty)
        err = qs._roll_target(src, self.ROW, 1, FRI)["error"]
        self.assertIn("schwab: 503 boom", err)
        self.assertIn("tastytrade: HTTP 502", err)


def _bars(n, close=100.0):
    start = date(2026, 9, 1)
    out = []
    for i in range(n):
        out.append({"date": (start + timedelta(days=i)).isoformat(),
                    "open": close, "high": close + 1, "low": close - 1,
                    "close": close})
    return out


class Technicals(unittest.TestCase):
    def test_short_history_is_null(self):
        tech = qs.technicals_for(_bars(40), 100.0)
        self.assertIsNone(tech["atr14"])
        self.assertIsNone(tech["washout"])
        self.assertIsNone(tech["cc_target_band"])

    def test_flat_history_has_averages_and_a_call_band(self):
        tech = qs.technicals_for(_bars(60), 100.0)
        self.assertEqual(tech["sma20"], 100.0)
        self.assertEqual(tech["sma50"], 100.0)
        self.assertIsNone(tech["bb_pct"])          # zero width band
        self.assertEqual(tech["pct_vs_sma20"], 0.0)
        self.assertIsNone(tech["washout"])
        self.assertEqual(tech["atr14"], 2.0)
        self.assertEqual(tech["cc_target_band"], [102.0, 103.0])

    def test_headroom_is_only_on_calls(self):
        quotes = {"X": {"last": 100.0, "technicals": {"atr14": 2.0}}}
        rows = [
            {"type": "C", "underlying": "X", "strike": 106.0, "underlying_last": 100.0},
            {"type": "P", "underlying": "X", "strike": 90.0, "underlying_last": 100.0},
        ]
        qs.attach_headroom(rows, quotes)
        self.assertEqual(rows[0]["headroom_atr"], 3.0)
        self.assertNotIn("headroom_atr", rows[1])

    def test_second_load_reuses_the_trading_date_cache(self):
        calls = []

        def fake_history(client, symbol):
            calls.append(symbol)
            candles = []
            day = datetime(2026, 9, 1, tzinfo=qs.ET)
            for i in range(60):
                stamp = day + timedelta(days=i)
                candles.append({"datetime": int(stamp.timestamp() * 1000),
                                "open": 10, "high": 11, "low": 9, "close": 10})
            return {"candles": candles}

        now = datetime(2026, 12, 26, 12, 0, tzinfo=qs.ET)
        with tempfile.TemporaryDirectory() as d:
            cwd = Path.cwd()
            try:
                import os
                os.chdir(d)
                with mock.patch.object(qs.schwab_client, "price_history_3m", fake_history):
                    first, n1 = qs.load_daily_bars(object(), ["MU"], now=now)
                    second, n2 = qs.load_daily_bars(object(), ["MU"], now=now)
            finally:
                os.chdir(cwd)
        self.assertEqual(n1, 1)
        self.assertEqual(n2, 0)
        self.assertEqual(calls, ["MU"])
        self.assertEqual(len(first["MU"]), 60)
        self.assertEqual(second["MU"], first["MU"])


if __name__ == "__main__":
    unittest.main()
