"""Tests for quotes_snapshot.py's roll targets for short puts.

Run:  gui-env/bin/python -m unittest discover tests

No network: the Schwab client is a stub that honours the chain call's strike
and date window, so the next-weekly fallback is tested as Schwab would answer
it. Importing quotes_snapshot does not change the working directory (only
main() does), so this file leaves the other tests' temp directories alone.
"""
import unittest
from datetime import date, timedelta

import quotes_snapshot as qs

FRI = date(2026, 11, 27)        # a Friday; 24 Dec 2026 is the Christmas Thursday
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


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class FakeClient:
    """get_option_chain over a fixed list of (expiry, strike, bid, ask, mark)."""

    class Options:
        class ContractType:
            PUT = "PUT"

    def __init__(self, listings=(), error=None):
        self.listings = list(listings)
        self.error = error
        self.calls = []

    def get_option_chain(self, symbol, *, contract_type, strike, from_date, to_date):
        self.calls.append((symbol, strike, from_date, to_date))
        if self.error:
            raise self.error
        exp_map: dict = {}
        for exp, k, bid, ask, mark in self.listings:
            if from_date <= exp <= to_date:
                key = f"{exp.isoformat()}:{(exp - FRI).days}"
                exp_map.setdefault(key, {})[f"{k:.1f}"] = [
                    {"symbol": f"{symbol} {exp} P{k:g}", "bid": bid, "ask": ask, "mark": mark}]
        return _Resp({"putExpDateMap": exp_map})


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
        t = qs._roll_target(qs.Sources(schwab=c), row, 4, FRI)
        self.assertFalse(t["old_quote_unreliable"])
        self.assertEqual(t["credit_mid"], 0.80)        # what ToS's mid shows
        self.assertEqual(t["credit_est"], 0.30)        # 10.60 bid - 10.30 intrinsic
        self.assertEqual(t["min_credit"], 0.6)
        self.assertLess(t["credit_est"], t["min_credit"])

    def test_placeholder_quote_on_expiring_otm_put(self):
        # FLY 27 Nov 2026: 19P expiring, 0.00/1.00 placeholder; filled at 0.70.
        row = _row(strike=19.0, price=19.32, bid=0.0, ask=1.0, mark=0.5, underlying="FLY")
        c = FakeClient([(FRI + timedelta(7), 19.0, 0.70, 1.00, 0.85)])
        t = qs._roll_target(qs.Sources(schwab=c), row, 1, FRI)
        self.assertTrue(t["old_quote_unreliable"])
        self.assertEqual(t["credit_mid"], 0.35)
        self.assertEqual(t["credit_natural"], -0.30)
        self.assertEqual(t["credit_est"], 0.68)        # new bid - 0.02
        self.assertEqual(t["weeks_added"], 1)

    def test_sound_otm_quote_uses_old_mid(self):
        row = _row(price=51.0, bid=0.20, ask=0.24, mark=0.22)
        c = FakeClient([(FRI + timedelta(7), 50.0, 0.90, 1.00, 0.95)])
        self.assertEqual(qs._roll_target(qs.Sources(schwab=c), row, 1, FRI)["credit_est"], 0.68)

    def test_wide_spread_marks_old_quote_unreliable(self):
        self.assertTrue(qs._unreliable(0.10, 0.90, 0.50))
        self.assertTrue(qs._unreliable(0.0, 0.05, 0.03))
        self.assertTrue(qs._unreliable(0.20, None, 0.25))
        self.assertFalse(qs._unreliable(0.40, 0.50, 0.45))

    def test_holiday_thursday_counts_as_its_friday(self):
        row = _row(price=_itm(0.25), bid=12, ask=12.4, mark=12.2)
        c = FakeClient([(date(2026, 12, 24), 50.0, 12.5, 12.9, 12.7)])
        t = qs._roll_target(qs.Sources(schwab=c), row, 4, FRI)
        self.assertEqual(t["expiry"], "2026-12-24")
        self.assertEqual(t["weeks_added"], 4)
        self.assertFalse(t["past_cap"])

    def test_mid_week_old_expiry_counts_whole_weeks(self):
        row = _row(price=_itm(0.12), expiry=WED_NEXT, bid=6, ask=6.2, mark=6.1)
        c = FakeClient([(FRI + timedelta(weeks=2), 50.0, 6.5, 6.7, 6.6)])
        t = qs._roll_target(qs.Sources(schwab=c), row, 2, FRI)
        self.assertEqual(t["weeks_added"], 1)
        self.assertEqual(t["min_credit"], 0.15)

    def test_strike_missing_at_band_falls_to_next_weekly(self):
        row = _row(price=_itm(0.12), bid=6, ask=6.2, mark=6.1)
        c = FakeClient([(FRI + timedelta(weeks=2), 55.0, 9, 9.2, 9.1),    # other strike
                        (FRI + timedelta(weeks=3), 50.0, 6.8, 7.0, 6.9)])
        t = qs._roll_target(qs.Sources(schwab=c), row, 2, FRI)
        self.assertEqual(t["expiry"], (FRI + timedelta(weeks=3)).isoformat())
        self.assertEqual(t["weeks_added"], 3)
        self.assertFalse(t["past_cap"])

    def test_fallback_past_the_cap_is_flagged(self):
        row = _row(price=_itm(0.25), bid=12, ask=12.4, mark=12.2)
        c = FakeClient([(FRI + timedelta(weeks=5), 50.0, 13, 13.4, 13.2)])
        t = qs._roll_target(qs.Sources(schwab=c), row, 4, FRI)
        self.assertTrue(t["past_cap"])
        self.assertEqual(t["weeks_added"], 5)

    def test_no_search_beyond_the_next_weekly(self):
        # A monthly 3 weeks past the cap is not a roll target.
        row = _row(price=_itm(0.25), bid=12, ask=12.4, mark=12.2)
        c = FakeClient([(date(2027, 1, 15), 50.0, 13, 13.4, 13.2)])
        self.assertIn("error", qs._roll_target(qs.Sources(schwab=c), row, 4, FRI))
        _, _, frm, to = c.calls[0]
        self.assertEqual((frm, to), (date(2026, 12, 24), date(2027, 1, 1)))

    def test_chain_failure_is_recorded_auth_failure_drops_schwab(self):
        row = _row(price=_itm(0.07), bid=3, ask=3.2, mark=3.1)
        src = qs.Sources(schwab=FakeClient(error=RuntimeError("503 boom")))
        self.assertIn("503 boom", qs._roll_target(src, row, 1, FRI)["error"])
        self.assertIsNotNone(src.schwab)                 # one bad call isn't fatal
        src = qs.Sources(schwab=FakeClient(error=RuntimeError("invalid_grant")))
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
        qs.add_roll_targets(qs.Sources(schwab=c), rows, FRI)
        self.assertEqual(len(c.calls), 1)
        self.assertEqual(rows[0]["roll_target"], rows[2]["roll_target"])
        self.assertEqual(rows[0]["roll_target"]["credit_est"], 0.2)     # 3.60 - 3.40
        self.assertNotIn("roll_target", rows[3])


# ── tastytrade positions ───────────────────────────────────────────────────────

from core import tastytrade_client as tt  # noqa: E402


class _HttpResp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._data


class FakeTastySession:
    """Answers the token, accounts, positions, quote and chain endpoints the
    way tastytrade does (string prices, unknown symbols omitted)."""

    def __init__(self, positions=None, token_status=200, quotes=None, chains=None,
                 fail=None, accounts=None):
        self.headers = {}
        self.positions = positions or {}    # {account number: [items]}
        self.accounts = accounts            # raw account dicts; default from positions
        self.token_status = token_status
        self.quotes = quotes or {}          # {symbol: raw item}
        self.chains = chains or {}          # {underlying: [chain items]}
        self.fail = fail                    # exception raised by every GET
        self.posts, self.gets = [], []

    def post(self, url, json=None, timeout=None):
        self.posts.append((url, json))
        return _HttpResp({"access_token": "AT", "expires_in": 900},
                         self.token_status)

    def get(self, url, params=None, headers=None, timeout=None):
        self.gets.append((url, params))
        assert headers == {"Authorization": "Bearer AT"}
        if self.fail:
            raise self.fail
        if url.endswith("/customers/me/accounts"):
            accts = self.accounts or [{"account-number": n} for n in self.positions]
            return _HttpResp({"data": {"items": [{"account": a} for a in accts]}})
        if url.endswith("/market-data/by-type"):
            assert len(params) <= tt.QUOTE_BATCH
            return _HttpResp({"data": {"items": [
                self.quotes[sym] for _, sym in params if sym in self.quotes]}})
        if url.endswith("/nested"):
            und = url.rsplit("/", 2)[-2]
            return _HttpResp({"data": {"items": self.chains.get(und, [])}})
        num = url.rsplit("/", 2)[-2]
        return _HttpResp({"data": {"items": self.positions[num]}})


CREDS = {"client_secret": "S", "refresh_token": "R"}


class TastyPositions(unittest.TestCase):
    def test_short_options_and_long_stock_in_schwab_shape(self):
        sess = FakeTastySession({"5WX12345": [
            {"symbol": "ASTS  261120P00027000", "instrument-type": "Equity Option",
             "underlying-symbol": "ASTS", "quantity": "2", "quantity-direction": "Short"},
            {"symbol": "SOFI  261218P00015500", "instrument-type": "Equity Option",
             "underlying-symbol": "SOFI", "quantity": 1, "quantity-direction": "Long"},
            {"symbol": "MU", "instrument-type": "Equity",
             "underlying-symbol": "MU", "quantity": "100", "quantity-direction": "Long"},
            {"symbol": "./ESZ6", "instrument-type": "Future",
             "quantity": "1", "quantity-direction": "Short"},
        ]})
        stocks, options = qs._fetch_tasty_positions(tt.TastyClient(CREDS, sess))
        self.assertEqual(stocks, ["MU"])
        self.assertEqual(options, [{
            "account": "TT ...345", "symbol": "ASTS  261120P00027000",
            "underlying": "ASTS", "type": "P", "strike": 27.0,
            "expiry": date(2026, 11, 20), "qty": -2}])
        self.assertEqual(len(sess.posts), 1)             # one token per run
        self.assertEqual(sess.posts[0][1]["grant_type"], "refresh_token")

    def test_nickname_labels_the_account_and_closed_accounts_are_skipped(self):
        put = {"symbol": "ASTS  261120P00027000", "instrument-type": "Equity Option",
               "underlying-symbol": "ASTS", "quantity": "1", "quantity-direction": "Short"}
        sess = FakeTastySession(
            positions={"5WX00303": [put], "5WX00329": [put], "5WX00111": [put]},
            accounts=[{"account-number": "5WX00303", "nickname": "LSO"},
                      {"account-number": "5WX00329", "nickname": ""},
                      {"account-number": "5WX00111", "nickname": "Old", "is-closed": True}])
        _, options = qs._fetch_tasty_positions(tt.TastyClient(CREDS, sess))
        self.assertEqual([o["account"] for o in options], ["TT LSO", "TT ...329"])
        self.assertFalse(any("5WX00111" in url for url, _ in sess.gets))

    def test_unpadded_symbol_is_normalised_to_occ(self):
        self.assertEqual(tt.occ_symbol("F 261218C00012000"), "F     261218C00012000")
        self.assertIsNone(tt.occ_symbol("./ESZ6 EW4X6 261127P5800"))

    def test_refused_refresh_token_is_an_auth_error(self):
        sess = FakeTastySession({}, token_status=401)
        with self.assertRaises(tt.TastyAuthError):
            tt.TastyClient(CREDS, sess).accounts()

    def test_sandbox_flag_picks_cert_host(self):
        sess = FakeTastySession({})
        tt.TastyClient({**CREDS, "sandbox": "true"}, sess).accounts()
        self.assertTrue(sess.posts[0][0].startswith(tt.SANDBOX_URL))

    def test_missing_secret_is_reported(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "creds.txt"
            p.write_text("client_id=X\nclient_secret=\nrefresh_token=R\n")
            with self.assertRaisesRegex(ValueError, "client_secret"):
                tt.load_credentials(p)


# ── Either source can carry the run ────────────────────────────────────────────

def _tq(sym, bid, ask, mark, last=None, prev=None):
    """A tastytrade quote item, prices as strings the way the API sends them."""
    it = {"symbol": sym, "bid": str(bid), "ask": str(ask), "mark": str(mark)}
    if last is not None:
        it.update({"last": str(last), "last-mkt": str(last), "prev-close": str(prev),
                   "year-high-price": "80.0", "year-low-price": "20.0",
                   "volume": "1234.5", "updated-at": "2026-11-27T21:00:00Z"})
    return it


class FakeSchwab(FakeClient):
    """FakeClient plus get_quotes over a fixed {symbol: Schwab quote} map."""

    def __init__(self, quotes=None, quote_error=None, **kw):
        super().__init__(**kw)
        self.quote_map = quotes or {}
        self.quote_error = quote_error

    def get_quotes(self, symbols, fields=None):
        if self.quote_error:
            raise self.quote_error
        return _Resp({s: {"quote": self.quote_map[s]} for s in symbols
                      if s in self.quote_map})


PUT = "X     261204P00050000"


class FetchQuotes(unittest.TestCase):
    def test_tastytrade_fills_what_schwab_missed(self):
        schwab = FakeSchwab({"X": {"lastPrice": 47.0, "mark": 47.0}})
        sess = FakeTastySession(quotes={PUT: _tq(PUT, 3.1, 3.3, 3.2),
                                        "X": _tq("X", 1, 1, 1)})
        src = qs.Sources(schwab, tt.TastyClient(CREDS, sess))
        out = qs.fetch_quotes(src, ["X"], [PUT])
        self.assertEqual(out["X"]["source"], "schwab")
        self.assertEqual((out[PUT]["source"], out[PUT]["bid"]), ("tastytrade", 3.1))
        self.assertEqual(sess.gets[-1][1], [("equity-option", PUT)])   # only the gap
        self.assertEqual(src.errors, {})

    def test_schwab_login_expired_tastytrade_quotes_everything(self):
        schwab = FakeSchwab(quote_error=RuntimeError("invalid_grant"))
        sess = FakeTastySession(quotes={"X": _tq("X", 46.9, 47.1, 47, 47, 50)})
        src = qs.Sources(schwab, tt.TastyClient(CREDS, sess))
        out = qs.fetch_quotes(src, ["X", "NOPE"], [])
        self.assertEqual(out["X"]["last"], 47.0)
        self.assertEqual(out["X"]["change_pct"], -6.0)
        self.assertEqual(out["X"]["volume"], 1234)
        self.assertNotIn("NOPE", out)
        self.assertIsNone(src.schwab)
        self.assertIn("login expired", src.errors["schwab"][0])

    def test_tastytrade_down_schwab_still_quotes(self):
        schwab = FakeSchwab({"X": {"lastPrice": 47.0}})
        sess = FakeTastySession(fail=RuntimeError("HTTP 502"))
        src = qs.Sources(schwab, tt.TastyClient(CREDS, sess))
        out = qs.fetch_quotes(src, ["X", "Y"], [])
        self.assertEqual(list(out), ["X"])
        self.assertIn("HTTP 502", src.errors["tastytrade"][0])
        self.assertIsNotNone(src.tastytrade)             # not an auth failure

    def test_refused_tastytrade_grant_drops_the_source(self):
        sess = FakeTastySession(token_status=401)
        src = qs.Sources(None, tt.TastyClient(CREDS, sess))
        self.assertEqual(qs.fetch_quotes(src, ["X"], []), {})
        self.assertIsNone(src.tastytrade)
        self.assertIn("personal grant", src.errors["tastytrade"][0])


def _chain(*expiries):
    """tastytrade nested chain: {expiry: [strikes]} → one Standard item."""
    return [{"option-chain-type": "Standard", "expirations": [
        {"expiration-date": e.isoformat(), "strikes": [
            {"strike-price": f"{k:.1f}",
             "put": f"X     {e:%y%m%d}P{round(k * 1000):08d}"} for k in ks]}
        for e, ks in expiries]}]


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
        t = qs._roll_target(qs.Sources(None, self._tasty()), self.ROW, 1, FRI)
        self.assertEqual(t["source"], "tastytrade")
        self.assertEqual((t["symbol"], t["expiry"]), (self.NEXT_PUT, self.NEXT.isoformat()))
        self.assertEqual(t["credit_est"], 0.2)                 # 3.60 - 3.40

    def test_schwab_chain_error_falls_back_to_tastytrade(self):
        src = qs.Sources(FakeClient(error=RuntimeError("503 boom")), self._tasty())
        t = qs._roll_target(src, self.ROW, 1, FRI)
        self.assertEqual(t["source"], "tastytrade")
        self.assertIsNotNone(src.schwab)

    def test_schwab_answers_first(self):
        c = FakeClient([(self.NEXT, 50.0, 3.6, 3.8, 3.7)])
        t = qs._roll_target(qs.Sources(c, self._tasty()), self.ROW, 1, FRI)
        self.assertEqual(t["source"], "schwab")

    def test_both_failing_reports_both(self):
        tasty = tt.TastyClient(CREDS, FakeTastySession(fail=RuntimeError("HTTP 502")))
        src = qs.Sources(FakeClient(error=RuntimeError("503 boom")), tasty)
        err = qs._roll_target(src, self.ROW, 1, FRI)["error"]
        self.assertIn("schwab: 503 boom", err)
        self.assertIn("tastytrade: HTTP 502", err)


if __name__ == "__main__":
    unittest.main()
