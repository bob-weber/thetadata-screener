"""Tests for core.dxlink (tastytrade price history over the DXLink stream).

No network: the WebSocket is tests.fakes.FakeDXLink, which only answers a
handshake step after it is sent, the way the real server does.
"""
import unittest
from datetime import datetime, timezone
from unittest import mock

from core import dxlink
from core import tastytrade_client as tt
from tests.fakes import CREDS, FakeDXLink, FakeTastySession


def _ms(y, m, d):
    return int(datetime(y, m, d, tzinfo=timezone.utc).timestamp() * 1000)


class FetchCandles(unittest.TestCase):
    def _fetch(self, bars, symbols, **kw):
        ws = FakeDXLink(bars)
        tc = tt.TastyClient(CREDS, FakeTastySession())
        with mock.patch.object(dxlink, "connect", return_value=ws):
            out = dxlink.fetch_candles(tc, symbols, datetime(2026, 11, 1),
                                       idle_timeout=0.05, **kw)
        return out, ws

    def test_history_comes_back_oldest_first(self):
        bars = {"MU": [(_ms(2026, 11, 30), 690.46), (_ms(2026, 11, 27), 646.95)]}
        out, ws = self._fetch(bars, ["MU"])
        self.assertEqual([b["close"] for b in out["MU"]], [646.95, 690.46])

    def test_handshake_waits_for_each_reply(self):
        _, ws = self._fetch({"MU": [(_ms(2026, 11, 30), 1.0)]}, ["MU"])
        self.assertEqual([m["type"] for m in ws.sent[:5]],
                         ["SETUP", "AUTH", "CHANNEL_REQUEST", "FEED_SETUP", "FEED_SUBSCRIPTION"])
        self.assertEqual(ws.sent[1]["token"], "QT")

    def test_silent_symbol_is_missing_not_hung(self):
        out, _ = self._fetch({"MU": [(_ms(2026, 11, 30), 1.0)]}, ["MU", "SQ"])
        self.assertEqual(list(out), ["MU"])

    def test_intraday_asks_for_regular_hours(self):
        _, ws = self._fetch({"MU": [(_ms(2026, 11, 30), 1.0)]}, ["MU"], period="30m")
        sub = next(m for m in ws.sent if m["type"] == "FEED_SUBSCRIPTION")
        self.assertEqual(sub["add"][0]["symbol"], "MU{=30m,tho=true}")

    def test_daily_has_no_session_attribute(self):
        _, ws = self._fetch({"MU": [(_ms(2026, 11, 30), 1.0)]}, ["MU"])
        sub = next(m for m in ws.sent if m["type"] == "FEED_SUBSCRIPTION")
        self.assertEqual(sub["add"][0]["symbol"], "MU{=1d}")

    def test_symbols_are_subscribed_in_batches(self):
        bars = {f"S{i}": [(_ms(2026, 11, 30), 1.0)] for i in range(5)}
        out, ws = self._fetch(bars, list(bars), batch=2)
        adds = [m for m in ws.sent if m["type"] == "FEED_SUBSCRIPTION" and "add" in m]
        self.assertEqual([len(m["add"]) for m in adds], [2, 2, 1])
        self.assertEqual(len(out), 5)


if __name__ == "__main__":
    unittest.main()
