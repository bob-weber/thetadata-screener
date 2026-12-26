"""Schwab API client.

Thin wrapper over schwab-py for the screener's pricing needs: stock quotes,
option chains, and price history. Authentication is OAuth 2.0; the access token
is cached in ``SCHWAB_TOKEN_FILE`` and auto-refreshed by schwab-py. The refresh
token expires after ~7 days — once it does, the next API call fails with an auth
error and you re-run the interactive login (``python -m core.schwab_client login``,
or delete the token file and call ``get_client()``).

Credentials live in ``SCHWAB_CREDS_FILE`` (gitignored), as key=value lines:

    app_key=YOUR_APP_KEY
    app_secret=YOUR_APP_SECRET
    callback_url=https://127.0.0.1   # optional; this is the default

The token has account access as well as market data (lso_position_sync.py reads
positions through the Accounts API), so it is not read-only by construction:
nothing here places, replaces or cancels orders, and nothing should.
"""

from __future__ import annotations

import json
import os
import webbrowser
from pathlib import Path

from schwab import auth
from schwab.client import Client

from core.paths import creds_file, ensure_dirs

SCHWAB_CREDS_FILE = creds_file("schwab_creds.txt")
SCHWAB_TOKEN_FILE = creds_file("schwab_token.json")
DEFAULT_CALLBACK  = "https://127.0.0.1"


# ── Credentials & client ──────────────────────────────────────────────────────

def load_credentials(path: Path = SCHWAB_CREDS_FILE) -> dict:
    """Read app_key / app_secret / callback_url from the gitignored creds file."""
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found. Copy schwab_creds.txt.example to creds/schwab_creds.txt "
            "and fill in app_key and app_secret."
        )
    creds: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        creds[key.strip()] = val.strip()

    missing = {"app_key", "app_secret"} - creds.keys()
    if missing:
        raise ValueError(f"{path} is missing: {', '.join(sorted(missing))}")
    creds.setdefault("callback_url", DEFAULT_CALLBACK)
    return creds


def _read_token_file() -> dict:
    with open(SCHWAB_TOKEN_FILE) as f:
        return json.load(f)


def _write_token_file(token: dict, *args, **kwargs) -> None:
    """Persist the (metadata-wrapped) token atomically, never losing the refresh
    token. Schwab's ~7-day refresh token must survive every access-token refresh;
    if a refresh response ever omits it, carry forward the one already on disk.
    Temp-file + rename keeps a concurrent scan's refreshes from corrupting it.
    """
    inner = token.get("token") if isinstance(token.get("token"), dict) else None
    if inner is not None and not inner.get("refresh_token"):
        try:
            prev_rt = (_read_token_file().get("token") or {}).get("refresh_token")
            if prev_rt:
                inner["refresh_token"] = prev_rt
        except Exception:
            pass
    ensure_dirs()
    tmp = SCHWAB_TOKEN_FILE.with_name(SCHWAB_TOKEN_FILE.name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(token, f)
    os.replace(tmp, SCHWAB_TOKEN_FILE)


def get_client(*, interactive: bool = True, force_login: bool = False) -> Client:
    """Return an authenticated read-only Schwab client.

    Uses the cached token when present (schwab-py auto-refreshes the 30-minute
    access token from the refresh token). With no usable token and
    ``interactive=True``, runs the browser login; with ``interactive=False`` it
    raises instead of blocking on stdin — use that from the GUI, where a token
    must already exist. ``force_login=True`` skips the cached token entirely and
    re-authenticates (used to refresh an expired/revoked refresh token).
    """
    creds = load_credentials()
    if force_login:
        if not interactive:
            raise RuntimeError("force_login requires an interactive session.")
        return login()
    if SCHWAB_TOKEN_FILE.exists():
        # Custom read/write funcs (vs client_from_token_file) so refreshes go
        # through _write_token_file, which preserves the refresh token.
        return auth.client_from_access_functions(
            creds["app_key"], creds["app_secret"],
            _read_token_file, _write_token_file)
    if not interactive:
        raise RuntimeError(
            f"No Schwab token at {SCHWAB_TOKEN_FILE}; run "
            "'python -m core.schwab_client login' once to authenticate."
        )
    return login()


def login() -> Client:
    """Run the interactive browser login and (over)write the token file.

    Always performs a fresh OAuth authorization — it never reuses the cached
    token — so it doubles as the weekly refresh once the refresh token expires;
    no need to delete the token file first. Builds the Schwab authorization URL,
    opens it in the default browser, and prints it prominently as a fallback,
    then exchanges the pasted redirect URL for a new token.

    A single auth context is used end to end because its ``state`` is validated
    when the redirect is exchanged.
    """
    creds = load_credentials()
    ctx = auth.get_auth_context(creds["app_key"], creds["callback_url"])
    url = ctx.authorization_url

    bar = "=" * 72
    print(f"\n{bar}\n  SCHWAB LOGIN — authorize this app in your browser\n{bar}\n")
    try:
        opened = webbrowser.open(url)
    except Exception:
        opened = False
    print("A browser window was opened for you." if opened
          else "Could not open a browser automatically.")
    print("If it didn't open (or you're on another machine), copy this URL:\n")
    print(f"    {url}\n")
    print("STEP 1 — Log in with your schwab.com BROKERAGE credentials (the same")
    print("Login ID you use for the website / thinkorswim), then click Allow.")
    print("If Schwab says 'Invalid login ID or password', that's a REAL login")
    print("failure — fix the credentials (watch for stale autofill). It is the")
    print("only error that means something is wrong.\n")
    print(f"STEP 2 — Your browser then jumps to a '{creds['callback_url']}/...' address.")
    print("Depending on the browser it may show a connection error, a blank page,")
    print("or just flash by — all fine, there's no server there. What matters is")
    print("the ADDRESS BAR: copy the FULL 'https://127.0.0.1/...?code=...' URL.\n")

    received = input(
        "Paste the https://127.0.0.1/...?code=... address here, then press Enter> "
    ).strip()

    # authlib's fetch_token silently falls back to a *client_credentials* grant
    # when the pasted URL has no '?code=' — that returns an app-only token with
    # NO refresh token (1-hour, dies with nothing to refresh), yet raises no
    # error because Schwab's market-data endpoints accept it. Reject a code-less
    # URL up front so a mis-paste can't masquerade as a successful login.
    if "code=" not in received:
        raise ValueError(
            "That address has no '?code=...' in it. Pasting it would silently "
            "produce a 1-hour app-only token (no refresh token), so login is "
            "aborted. Re-run login: after you click Allow, copy the FULL URL "
            "from the browser's ADDRESS BAR — it must contain '?code='."
        )

    client = auth.client_from_received_url(
        creds["app_key"], creds["app_secret"], ctx, received, _write_token_file)

    # A proper authorization-code login returns a ~7-day refresh token. If it's
    # missing, the exchange did not complete as an authorization_code grant —
    # surface that loudly rather than treating it as normal.
    try:
        inner = _read_token_file().get("token") or {}
        saved_rt = inner.get("refresh_token")
    except Exception:
        saved_rt = None

    if saved_rt:
        print("\nLogin successful. Refresh token saved — session lasts ~7 days.")
    else:
        print("\nWARNING: login returned NO refresh token — you have a 1-hour")
        print("app-only token. This means the OAuth exchange fell back to a")
        print("client-credentials grant (the redirect URL likely lacked '?code=').")
        print("Re-run login and paste the FULL 'https://127.0.0.1/...?code=...'")
        print("address from the browser's address bar after clicking Allow.")

    return client


# ── Data helpers (return parsed JSON, raise on HTTP error) ─────────────────────

try:  # authlib raises this when the refresh token is expired/revoked
    from authlib.integrations.base_client.errors import OAuthError as _OAuthError
except Exception:  # pragma: no cover — defensive if authlib's layout changes
    _OAuthError = ()

_AUTH_MARKERS = (
    "invalid_grant", "invalid, expired or revoked",
    "unsupported_token_type", "401 unauthorized",
)


def is_auth_error(exc: Exception) -> bool:
    """True if ``exc`` is a Schwab OAuth/authentication failure.

    Fires when the cached refresh token has expired or been revoked (needs a
    fresh ``python -m core.schwab_client login``). Matches by exception type and,
    defensively, by message text so it survives authlib internals changing.
    """
    if _OAuthError and isinstance(exc, _OAuthError):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _AUTH_MARKERS)


def _json(resp):
    resp.raise_for_status()
    return resp.json()


def quotes(client: Client, symbols, *, fields=None) -> dict:
    """Quote(s) for one symbol or a list → {symbol: {quote, reference, ...}}."""
    if isinstance(symbols, str):
        symbols = [symbols]
    return _json(client.get_quotes(symbols, fields=fields))


def option_chain(client: Client, symbol: str, *,
                 contract_type=Client.Options.ContractType.ALL, **kwargs) -> dict:
    """Full option chain for a symbol (bid/ask, greeks, etc.).

    Extra schwab-py kwargs pass through: strike_count, strike_range, from_date,
    to_date, days_to_expiration, strategy, include_underlying_quote, ...
    """
    return _json(client.get_option_chain(
        symbol, contract_type=contract_type, **kwargs))


def price_history_daily(client: Client, symbol: str, *,
                        start=None, end=None) -> dict:
    """Daily candles for a symbol (start/end are datetimes; None → API default)."""
    return _json(client.get_price_history_every_day(
        symbol, start_datetime=start, end_datetime=end))


def price_history_3m(client: Client, symbol: str) -> dict:
    """About 3 months of daily OHLC from the pricehistory endpoint.

    schwab-py's Period enum has no three-month name, but period 3 with
    periodType month is the API value that window uses.
    """
    history = client.PriceHistory
    return _json(client.get_price_history(
        symbol,
        period_type=history.PeriodType.MONTH,
        period=history.Period(3),
        frequency_type=history.FrequencyType.DAILY,
        frequency=history.Frequency(1),
    ))


_INTRADAY_METHODS = {
    1:  "get_price_history_every_minute",
    5:  "get_price_history_every_five_minutes",
    10: "get_price_history_every_ten_minutes",
    15: "get_price_history_every_fifteen_minutes",
    30: "get_price_history_every_thirty_minutes",
}


def price_history_intraday(client: Client, symbol: str, *, minutes: int = 30,
                           start=None, end=None, extended_hours=False) -> dict:
    """Intraday candles at a 1/5/10/15/30-minute interval (start/end are datetimes)."""
    try:
        method = getattr(client, _INTRADAY_METHODS[minutes])
    except KeyError:
        raise ValueError(f"Unsupported intraday interval: {minutes} min "
                         f"(use one of {sorted(_INTRADAY_METHODS)})")
    return _json(method(symbol, start_datetime=start, end_datetime=end,
                        need_extended_hours_data=extended_hours))


# ── Account ledger (portfolio sync) ───────────────────────────────────────────

# Schwab rejects a start more than a year before the end date. 364 days is the
# longest window that still returns; 365 is refused. Older history still needs
# a TOS Account Statement CSV import.
TRANSACTIONS_MAX_DAYS = 364


def account_numbers(client: Client) -> list[dict]:
    """[{number, hash}] for every account on this token (hash is what other
    account endpoints want, not the raw number)."""
    return [{"number": str(a["accountNumber"]), "hash": a["hashValue"]}
            for a in _json(client.get_account_numbers())]


def transactions(client: Client, account_hash: str, *,
                 start_date=None, end_date=None) -> list[dict]:
    """Account ledger for ``account_hash`` (from ``account_numbers``).

    ``start_date`` / ``end_date`` are ``datetime.date`` or ``datetime.datetime``.
    A date is sent as midnight UTC of that day, so an end of ``date.today()``
    excludes the current session; pass a UTC datetime for “through now”.
    Schwab rejects a start more than a year before the end; ``TRANSACTIONS_MAX_DAYS``
    is 364, the longest span that still returns. The end should be a UTC datetime
    so the current session is included, and the start should be measured back
    from that same UTC time. A start taken from the local date can be 365 days
    before a UTC end after midnight UTC, which Schwab rejects. Omitted start
    uses schwab-py's own default, which is shorter. Returns the raw transaction list.
    """
    data = _json(client.get_transactions(
        account_hash, start_date=start_date, end_date=end_date))
    return data if isinstance(data, list) else []


def _equities_from_account(sa: dict) -> list[dict]:
    """[{symbol, shares, price}, …] from a get_account securitiesAccount."""
    out = []
    for p in sa.get("positions") or []:
        inst = p.get("instrument") or {}
        if inst.get("assetType") not in ("EQUITY", "COLLECTIVE_INVESTMENT"):
            continue
        shares = float(p.get("longQuantity") or 0) - float(p.get("shortQuantity") or 0)
        if abs(shares) < 1e-9:
            continue
        # averagePrice is per share when present.
        price = float(p.get("averagePrice") or p.get("averageLongPrice") or 0)
        out.append({"symbol": inst.get("symbol", "").upper(),
                    "shares": shares, "price": price})
    return out


def available_cash_from_balances(balances: dict) -> float | None:
    """Cash free for new trades (CSPs / cash buys) from currentBalances.

    Cash accounts expose ``cashAvailableForTrading``. Margin accounts use
    ``buyingPowerNonMarginableTrade`` for cash-secured / non-marginable trades
    — that is the figure TOS shows for CSP buying power, not the 2× margin BP.
    """
    if not balances:
        return None
    for key in (
        "buyingPowerNonMarginableTrade",
        "cashAvailableForTrading",
        "availableFundsNonMarginableTrade",
        "availableFunds",
        "cashBalance",
        "totalCash",
    ):
        if key in balances and balances[key] is not None:
            try:
                return float(balances[key])
            except (TypeError, ValueError):
                continue
    return None


def account_snapshot(client: Client, account_hash: str) -> dict:
    """One get_account call → equities + available_cash for sync."""
    data = _json(client.get_account(
        account_hash, fields=[Client.Account.Fields.POSITIONS]))
    sa = data.get("securitiesAccount") or data
    bal = sa.get("currentBalances") or {}
    return {
        "equities": _equities_from_account(sa),
        "available_cash": available_cash_from_balances(bal),
    }


def equity_positions(client: Client, account_hash: str) -> list[dict]:
    """Equity holdings for one account: [{symbol, shares, price}, …]."""
    return account_snapshot(client, account_hash)["equities"]


# ── First-run login / smoke test ──────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    from core.paths import chdir_repo
    chdir_repo()

    cmd = sys.argv[1] if len(sys.argv) > 1 else "login"
    # `login` always forces a fresh browser auth (overwriting any stale token);
    # any other arg just uses/refreshes the cached token.
    client = login() if cmd == "login" else get_client(interactive=True)
    print(f"Authenticated. Token cached at {SCHWAB_TOKEN_FILE}.")

    if cmd == "login":
        # Quick read to prove the token works end to end.
        data = quotes(client, "AAPL")
        q = data.get("AAPL", {}).get("quote", {})
        print(f"AAPL last={q.get('lastPrice')} bid={q.get('bidPrice')} "
              f"ask={q.get('askPrice')}")
