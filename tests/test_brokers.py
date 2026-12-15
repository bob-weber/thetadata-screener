"""Tests for core.brokers: either broker can carry a run.

Run:  gui-env/bin/python -m unittest discover tests

No network: Schwab and tastytrade are the stubs in tests/fakes.py.
"""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from core import brokers
from core import tastytrade_client as tt
from tests.fakes import CREDS, FakeClient, FakeSchwab, FakeTastySession, _chain, _inst, _tq

PUT = "X     261204P00050000"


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
        stocks, options = brokers.fetch_tasty_positions(tt.TastyClient(CREDS, sess))
        self.assertEqual(stocks, ["MU"])
        self.assertEqual(options, [{
            "account": "TT ...345", "symbol": "ASTS  261120P00027000",
            "underlying": "ASTS", "type": "P", "strike": 27.0,
            "expiry": date(2026, 11, 20), "qty": -2, "source": "tastytrade"}])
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
        _, options = brokers.fetch_tasty_positions(tt.TastyClient(CREDS, sess))
        self.assertEqual([o["account"] for o in options], ["TT LSO", "TT ...329"])
        self.assertFalse(any("5WX00111" in url for url, _ in sess.gets))

    def test_book_keeps_long_options_and_share_counts(self):
        sess = FakeTastySession({"5WX12345": [
            {"symbol": "ASTS  261120P00027000", "instrument-type": "Equity Option",
             "underlying-symbol": "ASTS", "quantity": "2", "quantity-direction": "Short"},
            {"symbol": "SOFI  261218P00015500", "instrument-type": "Equity Option",
             "underlying-symbol": "SOFI", "quantity": 1, "quantity-direction": "Long"},
            {"symbol": "MU", "instrument-type": "Equity",
             "underlying-symbol": "MU", "quantity": "100", "quantity-direction": "Long"},
        ]}, accounts=[{"account-number": "5WX12345", "nickname": "LSO"}])
        stocks, options = brokers.fetch_tasty_book(tt.TastyClient(CREDS, sess))
        self.assertEqual(stocks, [{"account": "TT LSO", "symbol": "MU",
                                   "shares": 100.0, "source": "tastytrade"}])
        self.assertEqual([(o["underlying"], o["qty"]) for o in options],
                         [("ASTS", -2), ("SOFI", 1)])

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
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "creds.txt"
            p.write_text("client_id=X\nclient_secret=\nrefresh_token=R\n")
            with self.assertRaisesRegex(ValueError, "client_secret"):
                tt.load_credentials(p)


class FetchQuotes(unittest.TestCase):
    def test_tastytrade_fills_what_schwab_missed(self):
        schwab = FakeSchwab({"X": {"lastPrice": 47.0, "mark": 47.0}})
        sess = FakeTastySession(quotes={PUT: _tq(PUT, 3.1, 3.3, 3.2),
                                        "X": _tq("X", 1, 1, 1)})
        src = brokers.Sources(schwab, tt.TastyClient(CREDS, sess))
        out = brokers.fetch_quotes(src, ["X"], [PUT])
        self.assertEqual(out["X"]["source"], "schwab")
        self.assertEqual((out[PUT]["source"], out[PUT]["bid"]), ("tastytrade", 3.1))
        self.assertEqual(sess.gets[-1][1], [("equity-option", PUT)])   # only the gap
        self.assertEqual(src.errors, {})

    def test_schwab_login_expired_tastytrade_quotes_everything(self):
        schwab = FakeSchwab(quote_error=RuntimeError("invalid_grant"))
        sess = FakeTastySession(quotes={"X": _tq("X", 46.9, 47.1, 47, 47, 50)})
        src = brokers.Sources(schwab, tt.TastyClient(CREDS, sess))
        out = brokers.fetch_quotes(src, ["X", "NOPE"], [])
        self.assertEqual(out["X"]["last"], 47.0)
        self.assertEqual(out["X"]["change_pct"], -6.0)
        self.assertEqual(out["X"]["volume"], 1234)
        self.assertNotIn("NOPE", out)
        self.assertIsNone(src.schwab)
        self.assertIn("login expired", src.errors["schwab"][0])

    def test_tastytrade_down_schwab_still_quotes(self):
        schwab = FakeSchwab({"X": {"lastPrice": 47.0}})
        sess = FakeTastySession(fail=RuntimeError("HTTP 502"))
        src = brokers.Sources(schwab, tt.TastyClient(CREDS, sess))
        out = brokers.fetch_quotes(src, ["X", "Y"], [])
        self.assertEqual(list(out), ["X"])
        self.assertIn("HTTP 502", src.errors["tastytrade"][0])
        self.assertIsNotNone(src.tastytrade)             # not an auth failure

    def test_refused_tastytrade_grant_drops_the_source(self):
        sess = FakeTastySession(token_status=401)
        src = brokers.Sources(None, tt.TastyClient(CREDS, sess))
        self.assertEqual(brokers.fetch_quotes(src, ["X"], []), {})
        self.assertIsNone(src.tastytrade)
        self.assertIn("personal grant", src.errors["tastytrade"][0])


class OpenSources(unittest.TestCase):
    """--source: one broker means the other is never logged in to at all."""

    def _open(self, mode, creds_exist=True):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            creds = Path(d) / "tastytrade_creds.txt"
            if creds_exist:
                creds.write_text("client_secret=S\nrefresh_token=R\n")
            with mock.patch.object(tt, "TASTY_CREDS_FILE", creds):
                src = brokers.open_sources(mode,
                                      schwab_login=lambda: calls.append("schwab") or "S",
                                      tasty_login=lambda: calls.append("tasty") or "T")
        return src, calls

    def test_auto_uses_both(self):
        src, calls = self._open("auto")
        self.assertEqual((src.schwab, src.tastytrade, calls), ("S", "T", ["schwab", "tasty"]))

    def test_auto_without_tasty_creds_is_schwab_only(self):
        src, calls = self._open("auto", creds_exist=False)
        self.assertEqual((calls, src.errors), (["schwab"], {}))

    def test_schwab_only_never_touches_tastytrade(self):
        src, calls = self._open("schwab")
        self.assertEqual((calls, src.tastytrade), (["schwab"], None))

    def test_tastytrade_only_never_touches_schwab(self):
        src, calls = self._open("tastytrade")
        self.assertEqual((calls, src.schwab), (["tasty"], None))

    def test_tastytrade_only_without_creds_has_nothing_live(self):
        src, calls = self._open("tastytrade", creds_exist=False)
        self.assertEqual((calls, src.live(), src.errors), ([], [], {}))


class FindPut(unittest.TestCase):
    def test_no_live_broker_raises(self):
        with self.assertRaisesRegex(brokers.BrokerError, "no quote source"):
            brokers.find_put(brokers.Sources(), "X", 50.0, date(2026, 12, 3))

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            brokers.open_sources("etrade")


class TastyRejectKind(unittest.TestCase):
    def kind(self, desc, **kw):
        return brokers.tasty_reject_kind(_inst("X", desc, **kw))

    def test_spac_pieces(self):
        self.assertEqual(self.kind("Armada Acquisition Corp. III - Units"), "unit")
        self.assertEqual(self.kind("Armada Acquisition Corp. III - Warrant"), "warrant")
        self.assertEqual(self.kind("Core Scientific, Inc. - Tranche 1 Warrants"), "warrant")
        self.assertEqual(self.kind("Gen Digital Inc. - Contingent Value Rights"), "rights")

    def test_partnership_units_are_stock(self):
        self.assertIsNone(self.kind("Plains All American Pipeline, L.P. - Common Units "
                                    "representing Limited Partner Interests"))
        self.assertIsNone(self.kind("Icahn Enterprises L.P. - Depositary Units "
                                    "representing Limited Partner Interests"))

    def test_type_words_in_the_company_name_dont_count(self):
        self.assertIsNone(self.kind("Rights Holdings Units Inc - Common Stock"))

    def test_optionability_and_activity(self):
        self.assertEqual(self.kind("ATA Creativity - American Depositary Shares",
                                   optionable=False), "not-optionable")
        self.assertEqual(self.kind("Luxfer - Ordinary Shares", active=False), "inactive")
        self.assertIsNone(self.kind("Micron Technology, Inc. - Common Stock"))


class TastyChainRows(unittest.TestCase):
    TODAY = date(2026, 11, 30)
    EXP = date(2026, 12, 11)

    def _src(self, quotes):
        chain = _chain((self.EXP, [15.0, 45.0, 50.0, 70.0]),
                       (date(2027, 3, 19), [45.0]))                # beyond to_date
        chain.append({"option-chain-type": "Non-standard", "expirations": [
            {"expiration-date": self.EXP.isoformat(), "strikes": [
                {"strike-price": "45.0", "put": "X1    261211P00045000"}]}]})
        sess = FakeTastySession(chains={"X": chain}, quotes=quotes)
        return brokers.Sources(None, tt.TastyClient(CREDS, sess)), sess

    def test_rows_match_schwabs_shape_with_iv_in_percent(self):
        sym = f"X     {self.EXP:%y%m%d}P00045000"
        q = {**_tq(sym, 0.9, 1.0, 0.95), "delta": "-0.21", "volatility": "0.4512",
             "open-interest": 340}
        src, _ = self._src({sym: q})
        rows = brokers.option_chain_rows_tasty(src, "X", "P", date(2026, 12, 31),
                                               price=50.0, today=self.TODAY)
        self.assertEqual(list(rows), [self.EXP])
        self.assertEqual(rows[self.EXP], [{"strike": 45.0, "bid": 0.9, "ask": 1.0,
                                           "delta": -0.21, "iv": 45.12, "open_interest": 340}])

    def test_strike_band_and_adjusted_chain_limit_what_is_quoted(self):
        src, sess = self._src({})
        brokers.option_chain_rows_tasty(src, "X", "P", date(2026, 12, 31),
                                        price=50.0, today=self.TODAY)
        quoted = [sym for url, params in sess.gets if url.endswith("/by-type")
                  for _, sym in params]
        # 15 is under 0.40×50, 70 over 1.15×50; the X1 adjusted contract and
        # the March expiry (past to_date) are skipped.
        self.assertEqual(sorted(quoted), [f"X     {self.EXP:%y%m%d}P{k:05d}000" for k in (45, 50)])


class PositionsFile(unittest.TestCase):
    def test_roundtrip_keeps_expiry_as_date(self):
        stocks = [{"account": "LSO", "symbol": "MU", "shares": 100.0,
                   "source": "schwab"}]
        options = [{
            "account": "LSO", "symbol": "MU    261218P00090000",
            "underlying": "MU", "type": "P", "strike": 90.0,
            "expiry": date(2026, 12, 18), "qty": -2, "source": "schwab",
        }, {
            "account": "TT LSO", "symbol": "SOFI  261218P00015500",
            "underlying": "SOFI", "type": "P", "strike": 15.5,
            "expiry": date(2026, 12, 18), "qty": 1, "source": "tastytrade",
        }]
        payload = brokers.book_payload(stocks, options, source_mode="auto")
        self.assertEqual(payload["options"][0]["expiry"], "2026-12-18")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "positions.json"
            path.write_text(json.dumps(payload))
            got_s, got_o, raw = brokers.load_book(path)
        self.assertEqual(got_s, stocks)
        self.assertEqual(got_o[0]["expiry"], date(2026, 12, 18))
        held, shorts = brokers.held_and_shorts(got_s, got_o)
        self.assertEqual(held, ["MU"])
        self.assertEqual([o["underlying"] for o in shorts], ["MU"])
        self.assertEqual(raw["source_mode"], "auto")


if __name__ == "__main__":
    unittest.main()
