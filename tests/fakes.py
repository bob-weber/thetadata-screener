"""Stub brokers shared by the broker and snapshot tests — no network.

FakeClient / FakeSchwab stand in for a schwab-py client (FakeClient's chain
call honours the strike and date window); FakeTastySession stands in for the
requests session under core.tastytrade_client.TastyClient and answers the way
tastytrade does (string prices, unknown symbols omitted).
"""
from datetime import date

from core import tastytrade_client as tt

FRI = date(2026, 11, 27)        # a Friday; 24 Dec 2026 is the Christmas Thursday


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
                 fail=None, accounts=None, instruments=None, transactions=None,
                 balances=None):
        self.headers = {}
        self.positions = positions or {}    # {account number: [items]}
        self.transactions = transactions or {}  # {account number: [items]}
        self.balances = balances or {}      # {account number: balance object}
        self.accounts = accounts            # raw account dicts; default from positions
        self.token_status = token_status
        self.quotes = quotes or {}          # {symbol: raw item}
        self.chains = chains or {}          # {underlying: [chain items]}
        self.instruments = instruments or {}  # {symbol: equity instrument}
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
        if url.endswith("/instruments/equities"):
            assert len(params) <= tt.INSTRUMENT_BATCH
            return _HttpResp({"data": {"items": [
                self.instruments[sym] for _, sym in params if sym in self.instruments]}})
        if url.endswith("/api-quote-tokens"):
            return _HttpResp({"data": {"token": "QT", "dxlink-url": "wss://fake/realtime"}})
        if url.endswith("/nested"):
            und = url.rsplit("/", 2)[-2]
            return _HttpResp({"data": {"items": self.chains.get(und, [])}})
        if url.endswith("/transactions"):
            num = url.rsplit("/", 2)[-2]
            items = self.transactions.get(num, [])
            return _HttpResp({
                "data": {"items": items},
                "pagination": {"per-page": 250, "page-offset": 0,
                               "total-pages": 1, "total-items": len(items),
                               "current-item-count": len(items)},
            })
        if url.endswith("/positions"):
            num = url.rsplit("/", 2)[-2]
            return _HttpResp({"data": {"items": self.positions.get(num, [])}})
        if url.endswith("/balances"):
            num = url.rsplit("/", 2)[-2]
            bal = getattr(self, "balances", None) or {}
            return _HttpResp({"data": bal.get(num, {})})
        raise AssertionError(f"unexpected GET {url}")


CREDS = {"client_secret": "S", "refresh_token": "R"}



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




def _chain(*expiries):
    """tastytrade nested chain: {expiry: [strikes]} → one Standard item."""
    return [{"option-chain-type": "Standard", "expirations": [
        {"expiration-date": e.isoformat(), "strikes": [
            {"strike-price": f"{k:.1f}",
             "put": f"X     {e:%y%m%d}P{round(k * 1000):08d}"} for k in ks]}
        for e, ks in expiries]}]


def _inst(sym, desc, optionable=True, active=True):
    """A tastytrade /instruments/equities item."""
    it = {"symbol": sym, "description": desc, "active": active}
    if optionable:
        it["option-tick-sizes"] = [{"value": "0.01"}]
    return it


class FakeDXLink:
    """A scripted DXLink WebSocket for core.dxlink.fetch_candles.

    Replies to each handshake step only once that step is sent (as the real
    server does), then answers a FEED_SUBSCRIPTION with ``bars`` — {symbol:
    [(epoch ms, close), ...]} — oldest first, the last event flagged
    SNAPSHOT_END. A symbol absent from ``bars`` is silent, like a dead ticker.
    """

    def __init__(self, bars):
        self.bars = bars
        self.sent, self.queue = [], []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def send(self, text):
        import json as _json
        m = _json.loads(text)
        self.sent.append(m)
        t = m["type"]
        if t == "SETUP":
            self.queue.append({"type": "AUTH_STATE", "channel": 0, "state": "UNAUTHORIZED"})
        elif t == "AUTH":
            self.queue.append({"type": "AUTH_STATE", "channel": 0, "state": "AUTHORIZED"})
        elif t == "CHANNEL_REQUEST":
            self.queue.append({"type": "CHANNEL_OPENED", "channel": 1})
        elif t == "FEED_SUBSCRIPTION" and "add" in m:
            for sub in m["add"]:
                sym = sub["symbol"].split("{", 1)[0]
                if sym not in self.bars:
                    continue
                series = self.bars[sym]
                events = [{"eventType": "Candle", "eventSymbol": sub["symbol"], "time": ts,
                           "open": c, "high": c, "low": c, "close": c, "volume": 100.0,
                           "eventFlags": 0x08 if k == len(series) - 1 else 0}
                          for k, (ts, c) in enumerate(series)]
                self.queue.append({"type": "FEED_DATA", "channel": 1, "data": events})

    def recv(self, timeout=None):
        import json as _json
        if not self.queue:
            raise TimeoutError
        return _json.dumps(self.queue.pop(0))

