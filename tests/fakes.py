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
