"""tastytrade API client — positions, quotes and option-chain listings.

``lso_position_sync.py`` uses this to list tastytrade positions next to Schwab's,
and as the second quote source: whatever Schwab can't price (or everything,
when Schwab is down) is quoted here. tastytrade option symbols are in the same
OCC format (``ASTS  261120P00027000``) that Schwab uses, so a symbol from
either broker can be quoted by either.

Everything is REST. ``/market-data/by-type`` returns a snapshot quote (bid,
ask, mark, last, prev close, 52-week range) for up to ``QUOTE_BATCH`` symbols
per call and silently omits symbols it doesn't know; ``/option-chains/{sym}/
nested`` lists expirations and strikes with their OCC symbols but no prices.
The DXLink streaming feed is not used.

Authentication is OAuth 2.0 with a *personal grant*: the refresh token is made
once in the tastytrade developer portal and exchanged for a ~15-minute access
token on every run. There is no browser login and no token file. The grant
should carry only the ``read`` scope; ``trade`` is not needed for anything
here, and leaving it off means this credential cannot place orders.

Credentials live in ``TASTY_CREDS_FILE`` (gitignored), as key=value lines:

    client_id=YOUR_CLIENT_ID          # recorded for reference; not sent
    client_secret=YOUR_CLIENT_SECRET
    refresh_token=YOUR_REFRESH_TOKEN
    sandbox=false                     # optional; true → the cert environment

Smoke test (prints account endings, nicknames and position counts, nothing else):

    gui-env/bin/python -m core.tastytrade_client
"""

from __future__ import annotations

import re
from pathlib import Path

import requests

from core.paths import creds_file

TASTY_CREDS_FILE = creds_file("tastytrade_creds.txt")
PROD_URL = "https://api.tastyworks.com"
SANDBOX_URL = "https://api.cert.tastyworks.com"
USER_AGENT = "lso-tools/1.0"
TIMEOUT = 20
QUOTE_BATCH = 100       # /market-data/by-type rejects 101+ symbols (HTTP 400)
INSTRUMENT_BATCH = 200  # /instruments/equities: 250 works, 500 is a 414 (URL too long)


class TastyAuthError(RuntimeError):
    """The refresh token or client secret was refused — make a new grant."""


def load_credentials(path: Path = TASTY_CREDS_FILE) -> dict:
    """Read client_secret / refresh_token (and optional sandbox) from the creds file."""
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found. Copy tastytrade_creds.txt.example to creds/tastytrade_creds.txt and "
            "fill in client_secret and refresh_token.")
    creds: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or "=" not in line:
            continue
        key, val = line.split("=", 1)
        creds[key.strip()] = val.strip()
    missing = {"client_secret", "refresh_token"} - {k for k, v in creds.items() if v}
    if missing:
        raise ValueError(f"{path} is missing: {', '.join(sorted(missing))}")
    return creds


class TastyClient:
    """Read-only REST client. ``session`` is injectable for tests."""

    def __init__(self, creds: dict, session=None):
        self.creds = creds
        sandbox = creds.get("sandbox", "").lower() in ("1", "true", "yes")
        self.base = SANDBOX_URL if sandbox else PROD_URL
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT,
                                     "Accept": "application/json"})
        self._token: str | None = None

    def _authenticate(self) -> None:
        resp = self.session.post(f"{self.base}/oauth/token", timeout=TIMEOUT, json={
            "grant_type": "refresh_token",
            "refresh_token": self.creds["refresh_token"],
            "client_secret": self.creds["client_secret"],
        })
        if resp.status_code in (400, 401, 403):
            raise TastyAuthError(
                f"tastytrade refused the refresh token (HTTP {resp.status_code}); "
                "create a new personal grant and update "
                f"{TASTY_CREDS_FILE}")
        resp.raise_for_status()
        self._token = resp.json()["access_token"]

    def _get(self, path: str, params=None) -> dict:
        if self._token is None:
            self._authenticate()
        resp = self.session.get(f"{self.base}{path}", params=params, timeout=TIMEOUT,
                                headers={"Authorization": f"Bearer {self._token}"})
        resp.raise_for_status()
        return resp.json()

    def accounts(self) -> list[dict]:
        """Open accounts as {"number", "nickname"}. Closed ones are skipped —
        tastytrade keeps listing an account after it's closed. The nickname is
        what you set on tastytrade ("" if none)."""
        out = []
        for it in self._get("/customers/me/accounts").get("data", {}).get("items", []):
            a = it.get("account", {})
            if a.get("account-number") and not a.get("is-closed"):
                out.append({"number": str(a["account-number"]),
                            "nickname": (a.get("nickname") or "").strip()})
        return out

    def positions(self, account_number: str) -> list[dict]:
        return self._get(f"/accounts/{account_number}/positions"
                         ).get("data", {}).get("items", [])

    def balances(self, account_number: str) -> dict:
        """Current balance object (cash, buying power, NLV, …)."""
        return self._get(f"/accounts/{account_number}/balances").get("data") or {}

    def transactions(self, account_number: str, *,
                     start_date: str | None = None,
                     end_date: str | None = None,
                     per_page: int = 250) -> list[dict]:
        """Account ledger (trades, money movements, expirations, assignments).

        Newest-first pages of ``per_page`` (tastytrade's max is 250). Optional
        ``start_date`` / ``end_date`` are ``YYYY-MM-DD``. Same shape the
        History → Transactions CSV export uses, as JSON.
        """
        out: list[dict] = []
        page = 0
        while True:
            params: dict = {"per-page": per_page, "page-offset": page, "sort": "Asc"}
            if start_date:
                params["start-date"] = start_date
            if end_date:
                params["end-date"] = end_date
            resp = self._get(f"/accounts/{account_number}/transactions", params=params)
            items = resp.get("data", {}).get("items", [])
            out.extend(items)
            pag = resp.get("pagination") or {}
            total_pages = pag.get("total-pages")
            if total_pages is not None:
                if page + 1 >= total_pages:
                    break
            elif len(items) < per_page:
                break
            page += 1
        return out

    def quotes(self, equities=(), options=()) -> dict:
        """{symbol: raw quote item} for stock tickers and OCC option symbols.
        Prices arrive as strings; unknown symbols are simply absent."""
        pairs = ([("equity", s) for s in equities] +
                 [("equity-option", s) for s in options])
        out: dict = {}
        for i in range(0, len(pairs), QUOTE_BATCH):
            items = self._get("/market-data/by-type", params=pairs[i:i + QUOTE_BATCH]
                              ).get("data", {}).get("items", [])
            out.update({it["symbol"]: it for it in items if it.get("symbol")})
        return out

    def instruments(self, symbols) -> dict:
        """{symbol: equity instrument} — description, is-etf, active,
        option-tick-sizes (present when options are permitted, though not
        proof that any are listed). Unknown symbols are simply absent."""
        symbols = list(symbols)
        out: dict = {}
        for i in range(0, len(symbols), INSTRUMENT_BATCH):
            items = self._get("/instruments/equities", params=[
                ("symbol[]", s) for s in symbols[i:i + INSTRUMENT_BATCH]]
                ).get("data", {}).get("items", [])
            out.update({it["symbol"]: it for it in items if it.get("symbol")})
        return out

    def option_chain(self, underlying: str) -> list[dict]:
        """Nested chain items: each has "option-chain-type" and "expirations",
        each expiration "expiration-date" and "strikes" ({strike-price, put, call})."""
        return self._get(f"/option-chains/{underlying}/nested"
                         ).get("data", {}).get("items", [])


def get_client(session=None) -> TastyClient:
    return TastyClient(load_credentials(), session=session)


_OCC_RE = re.compile(r"^\s*([A-Z0-9.]{1,6})\s*(\d{6})([CP])(\d{8})\s*$")


def occ_symbol(sym: str) -> str | None:
    """Normalise an option symbol to the 21-character padded OCC form, or None."""
    m = _OCC_RE.match(sym or "")
    if not m:
        return None
    root, ymd, cp, strike = m.groups()
    return f"{root:<6}{ymd}{cp}{strike}"


if __name__ == "__main__":
    import sys
    from core.paths import chdir_repo
    chdir_repo()
    try:
        client = get_client()
    except (FileNotFoundError, ValueError) as exc:
        sys.exit(str(exc))
    for acct in client.accounts():
        items = client.positions(acct["number"])
        print(f"...{acct['number'][-3:]} {acct['nickname'] or '(no nickname)'}: "
              f"{len(items)} position(s)")
    print("tastytrade login OK.")
