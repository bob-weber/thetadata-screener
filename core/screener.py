import re
import time
import json
import threading
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import numpy as np

from core.paths import prepare


def _us_market_holidays(year: int) -> dict[date, str]:
    """Return NYSE/Nasdaq market holidays for the given year, date → name."""
    def nth_weekday(y, m, wd, n):
        first = date(y, m, 1)
        delta = (wd - first.weekday()) % 7
        return first + timedelta(days=delta + 7 * (n - 1))

    def last_monday(y, m):
        last = date(y, m + 1, 1) - timedelta(days=1) if m < 12 else date(y, 12, 31)
        return last - timedelta(days=(last.weekday()) % 7)

    def observed(d):
        if d.weekday() == 5: return d - timedelta(days=1)
        if d.weekday() == 6: return d + timedelta(days=1)
        return d

    # Easter (Anonymous Gregorian algorithm) → Good Friday
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    ll = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ll) // 451
    month = (h + ll - 7 * m + 114) // 31
    day   = (h + ll - 7 * m + 114) % 31 + 1
    good_friday = date(year, month, day) - timedelta(days=2)

    # New Year's Day is the one holiday NYSE doesn't move back: when Jan 1 is
    # a Saturday the market stays open on Dec 31 (Rule 7.2).
    new_year = date(year, 1, 1)
    new_year = new_year + timedelta(days=1) if new_year.weekday() == 6 else new_year
    return {
        new_year:                     "New Year's Day",
        nth_weekday(year, 1, 0, 3):   "MLK Day",            # 3rd Mon Jan
        nth_weekday(year, 2, 0, 3):   "Presidents Day",     # 3rd Mon Feb
        good_friday:                  "Good Friday",
        last_monday(year, 5):         "Memorial Day",       # last Mon May
        observed(date(year, 6, 19)):  "Juneteenth",
        observed(date(year, 7, 4)):   "Independence Day",
        nth_weekday(year, 9, 0, 1):   "Labor Day",          # 1st Mon Sep
        nth_weekday(year, 11, 3, 4):  "Thanksgiving",       # 4th Thu Nov
        observed(date(year, 12, 25)): "Christmas",
    }


def _weekday_holiday_name(d: date) -> str | None:
    """The holiday closing the market on ``d``, or None (weekends included).

    Weekends are deliberately excluded. A Saturday or Sunday scan gets full
    greeks from Schwab — it keeps serving the last session's analytics through a
    weekend — so "the market is closed" is not the thing that predicts missing
    IV. A weekday holiday is: Schwab appears to roll to a new trading day and
    reset the greeks for a session that never opens.
    """
    if d.weekday() >= 5:
        return None
    return (_us_market_holidays(d.year) | _us_market_holidays(d.year - 1)).get(d)


def _last_trading_day(ref: date) -> date:
    """Return ref if it is a trading day, otherwise the most recent trading day before ref."""
    holidays = _us_market_holidays(ref.year) | _us_market_holidays(ref.year - 1)
    d = ref
    while d.weekday() >= 5 or d in holidays:
        d -= timedelta(days=1)
    return d


def _prev_trading_day() -> date:
    """Return the most recent trading day strictly before today."""
    return _last_session_before(date.today())


def _last_session_before(ref: date) -> date:
    """Return the most recent trading day strictly before ``ref``."""
    holidays = _us_market_holidays(ref.year) | _us_market_holidays(ref.year - 1)
    d = ref - timedelta(days=1)
    while d.weekday() >= 5 or d in holidays:
        d -= timedelta(days=1)
    return d


def _current_trade_date() -> date:
    """Return today if the market has closed (4:00 PM ET), otherwise the previous trading day."""
    from zoneinfo import ZoneInfo
    ET    = ZoneInfo("America/New_York")
    today = date.today()
    if _last_trading_day(today) == today:
        close_et = datetime(today.year, today.month, today.day, 16, 0, tzinfo=ET)
        if datetime.now(ET) >= close_et:
            return today
    return _prev_trading_day()

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
VALID_EXCHANGES  = {"NYSE", "Nasdaq", "NYSE MKT"}
UNIVERSE_FILE    = "data/universe.json"           # persisted scan universe; refreshed on demand
DROPPED_FILE     = "data/universe_dropped.json"   # diagnostic: EDGAR names Schwab didn't price

# Per-symbol Schwab fetches (Pass 2 history, option chains) run concurrently
# behind a self-tuning rate limiter (no GUI knob). Start conservatively below
# Schwab's account-wide ceiling: starting at the ceiling provokes 429/403s, and
# each hit triggers a multi-second cool-off, so a gentler start avoids the long
# stalls. Back off further on 429/403 and recover automatically.
_FETCH_WORKERS    = 8
_FETCH_START_RATE = 7    # requests/sec

_FUND_RE = re.compile(
    r"\betf\b"
    r"|\bfunds?\b"
    r"|\bspdr\b"
    r"|\bishares\b"
    r"|\bproshares\b"
    r"|\bdirexion\b"
    r"|\bwisdomtree\b"
    r"|exchange.traded",
    re.IGNORECASE,
)


def _is_fund(name: str) -> bool:
    return bool(_FUND_RE.search(name))


class ScreenerError(Exception):
    pass


_SCHWAB_AUTH_MSG = (
    "Schwab login expired — the refresh token is invalid or has been revoked. "
    "Re-run 'gui-env/bin/python -m core.schwab_client login', then retry."
)


class _FetchAborted(ScreenerError):
    """_concurrent_fetch gave up on a broker (expired login, or blocked).
    ``partial`` holds what arrived first, so a caller with a second broker can
    carry on from there instead of starting over."""
    def __init__(self, msg, partial=None, auth=False):
        super().__init__(msg)
        self.partial = partial or {}
        self.auth = auth


# ── Broker choice ─────────────────────────────────────────────────────────────
# Every pass takes config["source"]: "auto" (Schwab, then tastytrade for what
# Schwab couldn't fetch), "schwab" or "tastytrade" (that broker alone, never
# touching the other). See core/brokers.py.

def _no_broker_msg(src, source: str, what: str) -> str:
    from core import tastytrade_client
    parts = []
    if source in ("auto", "schwab"):
        parts.append(_SCHWAB_AUTH_MSG if src.schwab_login_expired else
                     f"Schwab authentication required for {what}. Run "
                     "'gui-env/bin/python -m core.schwab_client login' once, then retry.")
    if source in ("auto", "tastytrade"):
        if "tastytrade" in src.errors:
            parts.append("tastytrade: " + "; ".join(src.errors["tastytrade"]))
        elif source == "tastytrade":
            parts.append(f"tastytrade isn't set up: {tastytrade_client.TASTY_CREDS_FILE} "
                         "not found (see tastytrade_creds.txt.example).")
    return " ".join(parts)


def _open_brokers(config: dict, what: str, on_log=None):
    """core.brokers.Sources for config["source"]; ScreenerError if no broker
    is usable. Broker failures during the pass go to on_log."""
    from core import brokers
    source = config.get("source") or "auto"
    src = brokers.open_sources(source)
    src.mode = source
    src.on_error = (lambda line: on_log(f"  {line}")) if on_log else None
    if not src.live():
        raise ScreenerError(_no_broker_msg(src, source, what))
    return src


def _require_live(src, what: str) -> None:
    """Raise if every broker has dropped out mid-pass."""
    if not src.live():
        raise ScreenerError(_no_broker_msg(src, getattr(src, "mode", "auto"), what))


def _drop_schwab(src, exc: "_FetchAborted", on_log=None) -> None:
    """Schwab aborted a concurrent fetch; carry on with tastytrade."""
    if exc.auth:
        src.schwab_login_expired = True
    src.errors.setdefault("schwab", []).append(str(exc))
    src.schwab = None
    if on_log:
        on_log(f"  Schwab stopped answering ({exc}) — continuing with tastytrade.")


def _broker_label(src) -> str:
    names = {"schwab": "Schwab", "tastytrade": "tastytrade"}
    return " + ".join(names[n] for n, _ in src.live())


def _fmt_elapsed(seconds: float) -> str:
    """Human-readable elapsed time, e.g. '45.2s' or '1m 23s'."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    m, s = divmod(int(round(seconds)), 60)
    return f"{m}m {s:02d}s"


def _wilder_smooth(values: pd.Series, period: int) -> pd.Series:
    """Wilder's smoothed average: SMA of the first `period` values, then recursive.

    Seeding matters more than it looks. ``ewm(alpha=1/period, adjust=False)`` seeds
    the average with the *single* first value, which still carries ``(1-1/period)**n``
    of the weight n bars later — ~10% at bar 33 for a 14-period average. On the short
    history Pass 2 used to fetch that moved RSI by several points and pushed symbols
    across the screen's threshold; Wilder's own SMA seed converges far faster.
    """
    dense = values.dropna()
    if len(dense) < period:
        return pd.Series(np.nan, index=values.index)
    arr = dense.to_numpy(dtype=float)
    out = np.full(len(arr), np.nan)
    avg = arr[:period].mean()
    out[period - 1] = avg
    for i in range(period, len(arr)):
        avg = (avg * (period - 1) + arr[i]) / period
        out[i] = avg
    return pd.Series(out, index=dense.index).reindex(values.index)


def calc_rsi_series(closes: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's RSI as a full series (NaN until `period` bars have accumulated)."""
    delta    = closes.diff()
    avg_gain = _wilder_smooth(delta.clip(lower=0),    period)
    avg_loss = _wilder_smooth((-delta).clip(lower=0), period)
    # avg_loss == 0 with gains present divides to +inf, which lands on RSI 100 —
    # correct by definition. A dead-flat window leaves both at 0 and RSI undefined.
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def calc_bb_bands(closes: pd.Series, period: int = 20,
                  std_mult: float = 2.0) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Bollinger Bands as (middle SMA, upper, lower) series."""
    sma   = closes.rolling(period).mean()
    std   = closes.rolling(period).std(ddof=0)
    return sma, sma + std_mult * std, sma - std_mult * std


def calc_rsi(closes: pd.Series, period: int = 14) -> float:
    return float(calc_rsi_series(closes.dropna(), period).iloc[-1])


def bb_pct_at(value: float, upper: float, lower: float) -> float:
    """Where ``value`` sits in a Bollinger band: 0% = lower band, 100% = upper.

    Applied to the last close it's the stock's BB%. Applied to a strike it says
    where that strike sits on the same band — which is what the options pass
    tests, since a short put is assigned at the strike, not at today's price.
    Below 0 means the point is under the lower band: a breakdown for a price,
    but cushion for a strike.
    """
    if (upper - lower) == 0:
        return 50.0
    return float((value - lower) / (upper - lower) * 100)


def calc_bb_edges(closes: pd.Series, period: int = 20,
                  std_mult: float = 2.0) -> tuple[float, float] | None:
    """Latest (upper, lower) Bollinger band values, or None if not computable."""
    _, upper, lower = calc_bb_bands(closes, period, std_mult)
    u, l = upper.iloc[-1], lower.iloc[-1]
    if pd.isna(u) or pd.isna(l):
        return None
    return float(u), float(l)


def calc_bb_pct(closes: pd.Series, period: int = 20, std_mult: float = 2.0) -> float:
    edges = calc_bb_edges(closes, period, std_mult)
    if edges is None:
        return 50.0
    return bb_pct_at(float(closes.iloc[-1]), *edges)


def otm_pct(stock_price: float, strike: float, right: str) -> float:
    """How far out of the money a strike is, in % of the stock price.

    Out of the money is below the price for a put and above it for a call;
    measured the put way, every OTM call read as in the money.
    """
    gap = stock_price - strike
    return round((gap if right == "P" else -gap) / stock_price * 100, 2)


def calc_hv(closes: pd.Series, period: int = 20) -> float | None:
    """Annualized realized (historical) volatility % over the last ``period`` bars.

    Standard deviation of daily log returns, scaled by sqrt(252). Paired with a
    contract's implied volatility this answers whether options are pricing more
    movement than the stock has actually been delivering — the same question the
    IV percentile reaches for, but computable from one scan instead of a year of
    accumulated readings.
    """
    closes = pd.Series(closes, dtype=float).dropna()
    if len(closes) < period + 1:
        return None
    rets = np.log(closes / closes.shift(1)).dropna().iloc[-period:]
    if len(rets) < period or rets.std(ddof=1) == 0:
        return None
    return float(rets.std(ddof=1) * (252 ** 0.5) * 100)


def fetch_history_df(symbol: str, days: int = 180,
                     intraday_minutes: int | None = None,
                     source: str = "auto") -> pd.DataFrame:
    """OHLCV history for one symbol as a DataFrame indexed by timestamp.

    Used by the chart window. ``intraday_minutes`` (1/5/10/15/30) requests
    intraday candles (regular session) for the short timeframes; None gives
    daily candles. Pulls ``days`` of lookback — the caller adds indicator
    warm-up on top of the window it shows (see chart_window). ``source`` picks
    the broker as for the scan passes: Schwab first in "auto", tastytrade's
    DXLink feed if Schwab fails. Never prompts for a login (it runs off the GUI
    thread). Raises ScreenerError if no broker is usable or the symbol returns
    no candles. Times are Eastern wall-clock, tz dropped for plotting.
    """
    from core import dxlink, schwab_client
    src = _open_brokers({"source": source}, "chart history")
    start = datetime.now() - timedelta(days=days)

    if src.schwab is not None:
        try:
            if intraday_minutes:
                data = schwab_client.price_history_intraday(
                    src.schwab, symbol, minutes=intraday_minutes, start=start)
            else:
                data = schwab_client.price_history_daily(src.schwab, symbol, start=start)
            candles = [c for c in data.get("candles", []) if c.get("close") is not None]
            if candles:
                df = pd.DataFrame(candles)
                # Schwab stamps candles in UTC epoch ms; show them in Eastern
                # wall-clock time (so intraday axes read 9:30–16:00).
                df["dt"] = (pd.to_datetime(df["datetime"], unit="ms", utc=True)
                              .dt.tz_convert("America/New_York").dt.tz_localize(None))
                return df.set_index("dt")[["open", "high", "low", "close", "volume"]].sort_index()
        except Exception as e:
            src.fail("schwab", "history", e)
            if src.tastytrade is None:
                raise ScreenerError(_no_broker_msg(src, source, "chart history")
                                    if src.schwab is None else f"Schwab: {e}") from e

    if src.tastytrade is not None:
        period = f"{intraday_minutes}m" if intraday_minutes else "1d"
        bars = dxlink.fetch_candles(src.tastytrade, [symbol], start,
                                    period=period).get(symbol, [])
        if bars:
            df = pd.DataFrame(bars)
            ts = pd.to_datetime(df["time"], unit="ms", utc=True)
            # A daily bar is stamped midnight UTC of its trading date: keep that
            # date (in ET it would read as the evening before). Intraday → ET.
            df["dt"] = (ts.dt.tz_localize(None) if not intraday_minutes else
                        ts.dt.tz_convert("America/New_York").dt.tz_localize(None))
            return df.set_index("dt")[["open", "high", "low", "close", "volume"]].sort_index()

    raise ScreenerError(f"No price history for {symbol}.")


def fetch_stock_prices(
    symbols: list[str],
    on_log=None,
    on_progress=None,
    stop_flag=None,
    throttle: float = 0.1,
) -> list[dict]:
    """Fetch the latest price for each symbol via yfinance. Returns [{symbol, price}, ...]."""
    import yfinance as yf

    results = []
    total   = len(symbols)

    for i, sym in enumerate(symbols):
        if stop_flag and stop_flag():
            if on_log:
                on_log("Stopped by user.")
            break
        try:
            price = yf.Ticker(sym).fast_info.last_price
            if price and price > 0:
                results.append({"symbol": sym, "price": price})
                if on_log:
                    on_log(f"  {sym}: ${price:.2f}")
            else:
                if on_log:
                    on_log(f"  {sym}: no data")
        except Exception:
            if on_log:
                on_log(f"  {sym}: no data")
        if on_progress:
            on_progress(i + 1, total)

    return results


def _fetch_schwab_chain(client, symbol: str, right: str, to_date: date) -> dict:
    """Real-time option chain from Schwab as {expiration_date: DataFrame}.

    A single API call per symbol covers every expiration through ``to_date``.
    Each frame carries strike/bid/ask/delta/iv/open_interest columns. Returns {}
    for a genuine no-chain response; HTTP errors propagate so the caller's rate
    limiter can see 429/403. Adjusted contracts (e.g. IONQ1, deliverable "48
    IONQ, $1535.23") are dropped: their premium buys a different deliverable,
    and Schwab gives them no greeks (-999) and a near-empty book.
    """
    from core import brokers
    return {exp: pd.DataFrame(rows) for exp, rows in
            brokers.option_chain_rows_schwab(client, symbol, right, to_date).items()}


def _fetch_tasty_chain(src, symbol: str, right: str, to_date: date,
                       price: float | None) -> dict:
    """_fetch_schwab_chain from tastytrade — same frames. Its chain listing has
    no prices, so contracts are quoted 100 per call, and only strikes within
    brokers.TASTY_STRIKE_BAND of the price (the OTM side a seller looks at,
    plus near-ATM for the IV reading)."""
    from core import brokers
    return {exp: pd.DataFrame(rows) for exp, rows in
            brokers.option_chain_rows_tasty(src, symbol, right, to_date, price).items()}


def snap_expiration(requested: date, available: list[date]) -> date | None:
    """Snap a requested expiration to the closest listed one on or before it.

    Options expire only on dates the exchange lists; when the requested date is a
    weekend or holiday (e.g. Juneteenth 6/19) it won't appear, so we fall back to
    the nearest earlier listed expiration. Returns None if none qualifies.
    """
    on_or_before = [e for e in available if e <= requested]
    return max(on_or_before) if on_or_before else None


_WEEKLIES_HORIZON_DAYS = 70


def _has_weeklies(expirations: list[date], ref: date,
                  horizon_days: int = _WEEKLIES_HORIZON_DAYS) -> bool:
    """True if the symbol offers weekly options.

    Monthly-only names list expirations roughly a month apart (3rd Fridays);
    weeklies add an expiration nearly every Friday. We flag weeklies when two
    listed expirations within the horizon fall 10 or fewer days apart.
    """
    near = sorted(e for e in expirations if ref <= e <= ref + timedelta(days=horizon_days))
    if len(near) < 2:
        return False
    return any((b - a).days <= 10 for a, b in zip(near, near[1:]))


def _fetch_edgar_symbols(on_log=None) -> list[str]:
    """NYSE/Nasdaq common-stock tickers from SEC EDGAR, ETFs/funds filtered out."""
    if on_log:
        on_log("Fetching SEC EDGAR company list …")
    r = requests.get(
        SEC_TICKERS_URL,
        headers={"User-Agent": "screener/1.0 contact@example.com"},
        timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    if "fields" in data and "data" in data:
        df = pd.DataFrame(data["data"], columns=data["fields"])
    else:
        df = pd.DataFrame(list(data.values()))

    df = df[df["exchange"].isin(VALID_EXCHANGES)].copy()
    df["ticker"] = df["ticker"].str.upper().str.strip()
    # Nothing here infers a security type from the ticker string. Nasdaq's
    # 5th-letter convention (…W warrant, …R rights, …U unit) reads the same as
    # the last letter of a real 4-char name — AEHR, PLTR, SNOW, DOW — and every
    # length/suffix rule that tried to separate the two cost hundreds of real
    # tickers. The type is a fact Schwab reports per symbol, so the filtering
    # happens in _resolve_priceable() against the quote, not against the string.
    df = df[~df["ticker"].str.contains(r"[\^~\+]", regex=True)]
    df = df[~df["name"].apply(_is_fund)]
    df = df.drop_duplicates(subset="ticker")
    symbols = sorted(df["ticker"].tolist())
    if on_log:
        on_log(f"SEC company universe: {len(symbols)} tickers after ETF/fund filter")
    return symbols


# Schwab assetSubType → why the symbol is out of scope for a wheel screener.
# COE (common), ADR, ETF, CEF and ETN are kept; the fund-name filter upstream
# already removes most funds by name.
_EXCLUDED_SUBTYPES = {
    "WAR": "warrant",
    "RGT": "rights",
    "UIT": "unit",
    "PRF": "preferred",
}


def _quote_reject_kind(row: dict) -> str | None:
    """None if a quote row is a symbol worth scanning, else why it is excluded.

    Presence in a quote response proves nothing: Schwab prices warrants, rights,
    units and preferreds happily and reports assetMainType EQUITY for all of
    them. The security type is in ``assetSubType``, and whether the symbol has a
    listed chain at all is in ``reference.optionable`` — the question this
    screener actually cares about, since a symbol with no chain cannot produce a
    contract in Pass 3. Both fields ride along in the batch already fetched.
    """
    sub = row.get("assetSubType") or ""
    if sub in _EXCLUDED_SUBTYPES:
        return _EXCLUDED_SUBTYPES[sub]
    if not (row.get("reference") or {}).get("optionable"):
        return "not-optionable"
    return None


def _resolve_priceable(client, edgar_symbols: list[str], on_log=None, on_progress=None,
                       chunk: int = 250) -> tuple[dict, dict]:
    """Map each EDGAR ticker Schwab prices *and* we can wheel to its Schwab symbol.

    Direct hits map to themselves. Dual-class names lost to the EDGAR '-'/'.'
    vs Schwab '/' separator (BRK-B → BRK/B) are recovered with a normalized
    retry, and stored under their Schwab form. Returns
    ``({edgar: schwab}, {edgar: reject_kind})``; the second maps the symbols
    Schwab priced but ``_quote_reject_kind()`` ruled out, so the dropped-file
    breakdown can name a real reason instead of guessing from the suffix.
    """
    from core import schwab_client
    resolved: dict[str, str] = {}
    rejected: dict[str, str] = {}
    missing: list[str] = []
    total = len(edgar_symbols)
    for i in range(0, total, chunk):
        batch = edgar_symbols[i:i + chunk]
        try:
            data = schwab_client.quotes(client, batch)
            # Recognized symbols are top-level keys; unknowns are in errors.invalidSymbols.
            for s in batch:
                row = data.get(s)
                if row is None:
                    missing.append(s)
                    continue
                kind = _quote_reject_kind(row)
                if kind:
                    rejected[s] = kind
                else:
                    resolved[s] = s
        except Exception as e:
            # An expired token fails every batch the same way; keeping them all
            # would save an unvalidated universe (warrants, preferreds,
            # non-optionable names) as validated. That's a login problem.
            if schwab_client.is_auth_error(e):
                raise ScreenerError(_SCHWAB_AUTH_MSG) from e
            for s in batch:      # a transient error: keep the batch rather than drop it
                resolved[s] = s
        if on_progress:
            on_progress(min(i + chunk, total), total)

    # Recover dual-class commons via separator normalization (BRK-B → BRK/B).
    candidates = [s for s in missing if _classify_dropped(s) == "class_share"]
    for i in range(0, len(candidates), chunk):
        batch = candidates[i:i + chunk]
        alt = {s: re.sub(r"[-.]", "/", s) for s in batch}
        try:
            data = schwab_client.quotes(client, list(alt.values()))
        except Exception:
            continue
        for edgar_sym, schwab_sym in alt.items():
            row = data.get(schwab_sym)
            if row is None:
                continue
            kind = _quote_reject_kind(row)
            if kind:
                rejected[edgar_sym] = kind
            else:
                resolved[edgar_sym] = schwab_sym

    if on_log:
        recovered = sum(1 for e, s in resolved.items() if e != s)
        extra = f" ({recovered} dual-class recovered)" if recovered else ""
        on_log(f"Scannable in Schwab: {len(resolved)}/{total}{extra}; "
               f"{len(rejected)} priced but excluded by type/optionability")
    return resolved, rejected


def _resolve_tasty(tc, edgar_symbols: list[str], on_log=None, on_progress=None,
                   chunk: int = 200) -> tuple[dict, dict]:
    """_resolve_priceable from tastytrade's instrument records.

    Same return shape. The type comes from the instrument's description
    ("… - Warrant", "… - Units") and optionability from option-tick-sizes,
    via brokers.tasty_reject_kind; preferreds aren't listed by tastytrade at
    all and fall out as unpriced. Looser than Schwab's ``optionable``: a few
    names carry tick sizes with no listed chain (ABTS) and pass, to find an
    empty chain in the options pass.
    """
    from core import brokers, tastytrade_client
    resolved: dict[str, str] = {}
    rejected: dict[str, str] = {}
    missing: list[str] = []
    total = len(edgar_symbols)

    def lookup(symbols):
        try:
            return tc.instruments(symbols)
        except tastytrade_client.TastyAuthError as e:
            raise ScreenerError(str(e)) from e      # same rule as Schwab: no unvalidated save

    for i in range(0, total, chunk):
        batch = edgar_symbols[i:i + chunk]
        try:
            items = lookup(batch)
        except ScreenerError:
            raise
        except Exception:
            for s in batch:          # a transient error: keep the batch rather than drop it
                resolved[s] = s
            items = None
        if items is not None:
            for s in batch:
                it = items.get(s)
                if it is None:
                    missing.append(s)
                elif (kind := brokers.tasty_reject_kind(it)):
                    rejected[s] = kind
                else:
                    resolved[s] = s
        if on_progress:
            on_progress(min(i + chunk, total), total)

    # Dual-class commons: tastytrade uses Schwab's '/' form (BRK-B → BRK/B).
    candidates = [s for s in missing if _classify_dropped(s) == "class_share"]
    for i in range(0, len(candidates), chunk):
        alt = {s: re.sub(r"[-.]", "/", s) for s in candidates[i:i + chunk]}
        try:
            items = lookup(list(alt.values()))
        except ScreenerError:
            raise
        except Exception:
            continue
        for edgar_sym, t_sym in alt.items():
            it = items.get(t_sym)
            if it is None:
                continue
            kind = brokers.tasty_reject_kind(it)
            if kind:
                rejected[edgar_sym] = kind
            else:
                resolved[edgar_sym] = t_sym

    if on_log:
        recovered = sum(1 for e, s in resolved.items() if e != s)
        extra = f" ({recovered} dual-class recovered)" if recovered else ""
        on_log(f"Scannable in tastytrade: {len(resolved)}/{total}{extra}; "
               f"{len(rejected)} listed but excluded by type/optionability")
    return resolved, rejected


def _classify_dropped(sym: str) -> str:
    """Bucket an *unpriced* EDGAR ticker by its suffix after a -/./ separator.

    Only for symbols Schwab returned no quote for, where there is no reported
    type to go on. Anything Schwab did price is classified from its quote by
    ``_quote_reject_kind()`` instead.

    class_share names (e.g. BRK-B) are the ones likely lost only to the EDGAR
    '-' vs Schwab '/' format difference; the rest are genuinely out of scope.
    """
    parts = re.split(r"[-./]", sym, maxsplit=1)
    if len(parts) < 2:
        return "unlisted"                 # no separator → Schwab simply has no quote
    suffix = parts[1]
    if suffix.startswith("P"):
        return "preferred"                # ABR-PD, AGM-PE, …
    if suffix in ("W", "WT", "WS"):
        return "warrant"                  # ACHR-WT
    if suffix in ("R", "RT"):
        return "rights"
    if len(suffix) == 1 and suffix.isalpha():
        return "class_share"              # BRK-B → likely BRK/B in Schwab
    return "other"


def _record_dropped(dropped: list[str], on_log=None,
                    dropped_file: str | Path = DROPPED_FILE,
                    reasons: dict | None = None) -> None:
    """Persist the dropped tickers + a breakdown so exclusions are inspectable.

    ``reasons`` carries the reject kind Schwab's own quote reported; symbols
    absent from it were never priced and fall back to the suffix classifier.
    """
    from collections import Counter
    reasons = reasons or {}

    def kind_of(sym: str) -> str:
        return reasons.get(sym) or _classify_dropped(sym)

    kinds = Counter(kind_of(s) for s in dropped)
    class_shares = sorted(s for s in dropped if kind_of(s) == "class_share")
    prepare(dropped_file).write_text(json.dumps({
        "updated":      date.today().isoformat(),
        "count":        len(dropped),
        "by_kind":      dict(kinds),
        "class_share":  class_shares,     # candidates lost to -/. vs / format
        "dropped":      dropped,
    }, indent=2))
    if on_log:
        eg = ", ".join(class_shares[:3])
        # Summarise straight from the counter: the kinds now come from Schwab,
        # so a hand-written list of them would rot the next time one is added.
        summary = ", ".join(f"{cnt} {kind}" for kind, cnt in kinds.most_common())
        on_log(
            f"Dropped {len(dropped)}: {summary}"
            f"{f' — dual-class e.g. {eg}' if eg else ''} — see {dropped_file}"
        )


def build_universe(on_log=None, on_progress=None,
                   universe_file: str | Path = UNIVERSE_FILE,
                   validate: bool = True, source: str = "auto") -> dict:
    """Fetch the EDGAR universe, keep what the broker prices and lists options on.

    Returns the saved dict ``{updated, source, count, symbols}``. ``source``
    picks the broker as for the passes: "auto" validates against Schwab and
    falls back to tastytrade when Schwab can't log in. When no broker is
    available at all, saves the unvalidated EDGAR list instead of failing, so
    the stock scanner still has a universe to work from; an expired login met
    mid-validation raises instead. The names rejected are written to
    DROPPED_FILE with a breakdown by kind.
    """
    edgar = _fetch_edgar_symbols(on_log)
    if not edgar:
        raise ScreenerError("SEC EDGAR returned no symbols.")

    symbols = edgar
    label = "SEC EDGAR"
    if validate:
        from core import brokers
        src = brokers.open_sources(source)
        src.on_error = on_log
        resolved = None
        if src.schwab is not None:
            try:
                resolved, rejected = _resolve_priceable(src.schwab, edgar, on_log, on_progress)
                label = "SEC EDGAR + Schwab optionable"
            except ScreenerError:
                if src.tastytrade is None:
                    raise
                if on_log:
                    on_log("  Schwab login expired — validating against tastytrade instead.")
        if resolved is None and src.tastytrade is not None:
            resolved, rejected = _resolve_tasty(src.tastytrade, edgar, on_log, on_progress)
            label = "SEC EDGAR + tastytrade optionable"
        if resolved is None:
            if on_log:
                on_log(f"No broker available ({brokers.errors_text(src) or 'not set up'}) "
                       "— saving unvalidated EDGAR list")
        else:
            symbols = sorted(resolved.values())    # broker symbols (recovered forms included)
            _record_dropped(sorted(set(edgar) - set(resolved)), on_log, reasons=rejected)

    data = {
        "updated": date.today().isoformat(),
        "source":  label,
        "count":   len(symbols),
        "symbols": symbols,
    }
    prepare(universe_file).write_text(json.dumps(data, indent=2))
    # Drop the weekly-options flags so they get recomputed against the new
    # universe on the next options scan (listings change rarely, but a universe
    # rebuild is the natural point to refresh them).
    Path(WEEKLIES_CACHE_FILE).unlink(missing_ok=True)
    # Drop the scan caches too. Their keys cover the date and the scan
    # parameters but not the universe, so a screen run earlier the same day
    # would be reused verbatim and the symbols just added would stay invisible
    # until tomorrow. These are the default filenames the passes write.
    # The per-symbol history store is deliberately kept: those closes are still
    # good, and refetching them costs a request each.
    for stale_cache in ("data/price_screen_cache.json", "data/tech_candidates_cache.json"):
        Path(stale_cache).unlink(missing_ok=True)
    if on_log:
        on_log(f"Universe saved: {len(symbols)} tickers → {universe_file}")
    return data


def load_universe(universe_file: str | Path = UNIVERSE_FILE) -> list[str] | None:
    """Return the persisted universe symbols, or None if there's no usable file."""
    p = Path(universe_file)
    if not p.exists():
        return None
    try:
        symbols = json.loads(p.read_text()).get("symbols")
        return symbols or None
    except Exception:
        return None


# Persistent per-symbol daily-close store for Pass 2. Each entry holds the close
# series *through the last completed session* (today's bar is never stored — the
# live quote stands in for it). Symbols already current are skipped on the next
# scan; stale ones are fully refetched, which also self-heals split/dividend
# re-adjustments. Keyed per symbol, so it survives price-range/threshold changes.
HISTORY_STORE_FILE = "data/history_store_cache.json"

# Calendar days of daily history fetched for Pass 2 (~124 trading bars). The
# indicators need very different amounts: BB% and HV are windowed, so 20 bars fully
# determine them, but Wilder's RSI is recursive and only converges after several
# multiples of its period. At the 45 days this used to fetch (~33 bars) RSI read
# high by a median of 2 points across the universe and roughly 12% of symbols fell
# on the wrong side of the threshold. This costs no extra API calls — the same
# one-per-symbol request just returns more candles.
HISTORY_DAYS = 180


def _load_history_store(path: str | Path = HISTORY_STORE_FILE) -> dict:
    """Load the store as {symbol: {"last": iso_date, "days": int, "closes": [...]}}.

    ``days`` records the lookback the entry was fetched with, so widening
    :data:`HISTORY_DAYS` re-fetches short entries instead of reusing them.
    """
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_history_store(store: dict, path: str | Path = HISTORY_STORE_FILE) -> None:
    prepare(path).write_text(json.dumps(store))


WEEKLIES_CACHE_FILE = "data/weeklies_cache.json"


def _load_weeklies_cache(path: str | Path = WEEKLIES_CACHE_FILE) -> dict[str, bool]:
    """Load the persisted {symbol: has_weeklies} flags.

    Weekly-vs-monthly is a stable property of a stock, so we compute it once per
    symbol (from a chain wide enough for _has_weeklies to read Friday spacing) and
    reuse it. Cleared by build_universe so flags refresh when the universe is rebuilt.
    """
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
        return {k: bool(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_weeklies_cache(flags: dict[str, bool], path: str | Path = WEEKLIES_CACHE_FILE) -> None:
    prepare(path).write_text(json.dumps(flags))


# ── Implied volatility: expected move (σ) and a self-calibrating IV-percentile store ─
def _clean_iv(v) -> float | None:
    """Coerce a Schwab per-contract IV to a usable annualized %, else None.

    Schwab returns a sentinel (e.g. -999) for no-data and skew-inflated values in
    the far-OTM tails (e.g. ~490% deep OTM); keep only plausible readings.
    """
    try:
        iv = float(v)
    except (TypeError, ValueError):
        return None
    return iv if 0 < iv <= 300 else None


def _period_sigma_pct(iv_pct: float, dte: int) -> float | None:
    """The underlying's expected move over ``dte`` days, as a %: IV × √(DTE/365)."""
    if not iv_pct or dte <= 0:
        return None
    return iv_pct * (dte / 365.0) ** 0.5


def _spread_pct(opt) -> float | None:
    """Bid-ask spread as a percentage of the mid, or None if there's no market.

    Measures how much of the premium a round trip gives back. A roll is a
    buy-to-close plus a sell-to-open, so a strike quoted 0.88/2.36 costs more to
    get out of than the time value it holds — however good the rest of it looks.
    """
    try:
        bid, ask = float(opt["bid"]), float(opt["ask"])
    except (KeyError, TypeError, ValueError):
        return None
    mid = (bid + ask) / 2
    if mid <= 0 or ask < bid:
        return None
    return round((ask - bid) / mid * 100, 1)


def _atm_iv(chain: pd.DataFrame, stock_price: float) -> float | None:
    """Near-ATM IV of a chain — the strike closest to spot. Used as the underlying's
    IV level (comparable across candidates), not the skew-inflated far-OTM IV."""
    if "iv" not in chain.columns or not stock_price:
        return None
    df = chain.copy()
    df["strike"] = pd.to_numeric(df["strike"], errors="coerce")
    df = df.dropna(subset=["strike"])
    if df.empty:
        return None
    idx = (df["strike"] - stock_price).abs().idxmin()
    return _clean_iv(df.loc[idx, "iv"])


IV_HISTORY_FILE = "data/iv_history_cache.json"
_IV_HISTORY_DAYS = 365          # trailing window for the IV percentile
_IV_PCTILE_MIN_OBS = 5          # below this the percentile is too thin to trust


def _load_iv_store(path: str | Path = IV_HISTORY_FILE) -> dict:
    """Load the per-symbol near-ATM IV history as {symbol: {iso_date: iv_pct}}."""
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_iv_store(store: dict, path: str | Path = IV_HISTORY_FILE) -> None:
    prepare(path).write_text(json.dumps(store))


def _record_iv(store: dict, symbol: str, iv_pct: float, ref: date) -> None:
    """Record one near-ATM IV reading for today and prune anything older than a year."""
    cutoff = (ref - timedelta(days=_IV_HISTORY_DAYS)).isoformat()
    hist = {d: v for d, v in store.get(symbol, {}).items() if d >= cutoff}
    hist[ref.isoformat()] = round(iv_pct, 2)
    store[symbol] = hist


def _iv_percentile(store: dict, symbol: str, iv_pct: float) -> float | None:
    """Percent of the symbol's trailing-year IV readings at or below ``iv_pct``.

    Self-calibrating: it only becomes meaningful once several scans have
    accumulated, so returns None until there are at least a handful of readings.
    """
    hist = store.get(symbol, {})
    vals = list(hist.values())
    if len(vals) < _IV_PCTILE_MIN_OBS:
        return None
    at_or_below = sum(1 for v in vals if v <= iv_pct)
    return round(at_or_below / len(vals) * 100, 1)


class _RateLimiter:
    """Self-tuning global pacer for concurrent Schwab calls.

    Starts at ``start_rate`` req/s and holds the aggregate rate just under
    Schwab's account-wide limit: Schwab 429/403s with no Retry-After, so on a
    rate-limit hit we pause every worker and slow down, then recover toward the
    start rate on sustained success. No upward probing → we don't provoke limits.
    """
    def __init__(self, start_rate: float):
        self._lock      = threading.Lock()
        self._start     = 1.0 / start_rate   # fastest allowed interval (seconds)
        self.interval   = self._start        # current interval; grows on limit
        self._next_slot = 0.0
        self._pause     = 0.0                # global cool-off after a hit
        self._last_grow = 0.0
        self.hits       = 0

    def pace(self):
        with self._lock:
            now  = time.monotonic()
            slot = max(now, self._next_slot, self._pause)
            self._next_slot = slot + self.interval
        delay = slot - now
        if delay > 0:
            time.sleep(delay)

    def hit(self, attempt: int):
        with self._lock:
            self.hits += 1
            now = time.monotonic()
            if now - self._last_grow > 1.0:        # grow at most once/sec (don't over-correct a burst)
                self.interval = min(self.interval * 1.5, 1.0)
                self._last_grow = now
            self._pause = max(self._pause, now + min(0.5 * 2 ** attempt, 8.0))

    def recover(self):
        with self._lock:
            if self.interval > self._start:
                self.interval = max(self._start, self.interval * 0.9)

    @property
    def rate(self) -> float:
        return 1.0 / self.interval


def _concurrent_fetch(keys, call_one, *, workers, start_rate,
                      on_progress=None, stop_flag=None, broker: str = "Schwab"):
    """Fetch ``call_one(key)`` for every key concurrently under a shared limiter.

    ``call_one`` makes ONE Schwab request and returns its result, raising on HTTP
    error (429/403 → rate-limit backoff; other errors → give up after 2 tries).
    Returns ``(results, limiter)`` where results maps key → value for everything
    that returned (None values are dropped). ``results`` is None if the user
    stopped; what had arrived by then is kept on ``limiter.partial``, and keys
    that failed outright on ``limiter.failed``. Raises ScreenerError if
    rate-limited with no success for 30s — measured from the last success, not
    the start, so a block that sets in mid-scan still trips it. Both aborts
    (that and an expired login) raise _FetchAborted, carrying what had arrived.
    ``broker`` ("Schwab" or "tastytrade") only words the messages.
    """
    from core import schwab_client, tastytrade_client
    limiter = _RateLimiter(start_rate)
    results: dict = {}
    limiter.partial = results
    limiter.failed  = []
    auth_error = None   # set by any worker that hits an expired/revoked token

    def _worker(key):
        nonlocal auth_error
        other_errors = 0
        for attempt in range(8):
            if stop_flag and stop_flag():          # don't keep retrying after Stop
                return key, None
            limiter.pace()
            try:
                value = call_one(key)
                limiter.recover()
                return key, value
            except Exception as e:
                if (schwab_client.is_auth_error(e)      # expired login → fatal, stop the scan
                        or isinstance(e, tastytrade_client.TastyAuthError)):
                    auth_error = e
                    break
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in (429, 403):           # 429 burst, or 403 once Schwab escalates
                    limiter.hit(attempt)
                else:
                    other_errors += 1
                    if other_errors >= 2:          # genuine failure (not rate limit) → give up
                        break
                    time.sleep(0.3)
        return key, None

    total = len(keys)
    done  = 0
    last_success = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_worker, k) for k in keys]
        for fut in as_completed(futures):
            # Record what just arrived before honouring Stop, so it's kept.
            key, value = fut.result()
            done += 1
            if value is not None:
                results[key] = value
                last_success = time.monotonic()
            else:
                limiter.failed.append(key)
            if stop_flag and stop_flag():
                for f in futures:
                    f.cancel()
                # Fetches that finished but weren't collected yet are kept too.
                for f in futures:
                    if f is not fut and f.done() and not f.cancelled():
                        k, v = f.result()
                        if v is not None:
                            results[k] = v
                return None, limiter
            if auth_error is not None:             # expired token → surface it, don't return empty
                for f in futures:
                    f.cancel()
                msg = _SCHWAB_AUTH_MSG if broker == "Schwab" else str(auth_error)
                raise _FetchAborted(msg, partial=results, auth=True) from auth_error
            # Circuit breaker: rate-limited with no success for 30s = hard block.
            if limiter.hits and time.monotonic() - last_success > 30:
                for f in futures:
                    f.cancel()
                raise _FetchAborted(
                    f"{broker} is blocking requests (rate limit / temporary cool-off). "
                    "Wait a few minutes, then retry."
                    + (" If it persists, re-run the Schwab login." if broker == "Schwab" else ""),
                    partial=results)
            if on_progress:
                on_progress(done, total)
    return results, limiter


def _scan_symbols(config: dict) -> list[str]:
    """Explicit symbol list to scan ('my stocks'), or [] for a universe scan."""
    return [s.strip().upper() for s in (config.get("symbols") or []) if s.strip()]


def _price_key(config: dict) -> dict:
    symbols = _scan_symbols(config)
    if symbols:
        # A my-stocks scan ignores the price range, so the range must stay out of
        # the key — otherwise nudging it would invalidate an identical result.
        return {"date": date.today().isoformat(), "symbols": sorted(set(symbols))}
    return {
        "date":      date.today().isoformat(),
        "price_min": config.get("price_min", 10.0),
        "price_max": config.get("price_max", 400.0),
    }


def _full_key(config: dict) -> dict:
    # Thresholds belong in the key for every scan: a universe scan filters on
    # them, and an explicit-list scan records pass/fail against them per row, so
    # changing one changes the result either way.
    return {
        **_price_key(config),
        "rsi_period":       config.get("rsi_period",       14),
        "bb_period":        config.get("bb_period",        20),
        "rsi_threshold":    config.get("rsi_threshold",    45.0),
        "bb_pct_threshold": config.get("bb_pct_threshold", 60.0),
    }


def run_price_screen(
    config: dict,
    on_log=None,
    on_progress=None,
    on_found=None,
    stop_flag=None,
    watchlist_file: str | Path | None = None,
    price_cache_file: str | Path = "data/price_screen_cache.json",
    use_cache: bool = True,
) -> list[dict]:
    """Pass 1 — screen the symbol universe down to those inside the price range.

    Writes ``data/price_screen_cache.json`` and returns ``[{"symbol", "price"}, …]``.
    This is the slow, rarely-changing pass; the GUI drives it from its own button.
    ``on_found(rows)`` is called with each batch's newly qualified rows so the GUI
    can populate the list as the scan runs.

    ``config["symbols"]`` scans exactly those tickers ('my stocks') instead of the
    universe, and keeps every one that quotes: a price range is there to narrow
    thousands of unknown symbols, not a handful you picked deliberately.
    """
    price_min      = config.get("price_min",      10.0)
    price_max      = config.get("price_max",     400.0)
    mine           = _scan_symbols(config)

    price_key  = _price_key(config)
    price_path = Path(price_cache_file)

    if use_cache and price_path.exists():
        try:
            cached = json.loads(price_path.read_text())
            if all(cached.get(k) == v for k, v in price_key.items()):
                qualified = cached["qualified"]
                if on_log:
                    on_log(f"Price screen cache hit — {len(qualified)} symbols in ${price_min}–${price_max}")
                return qualified
        except Exception:
            pass

    from core import brokers
    src = _open_brokers(config, "the price screen", on_log)

    # ── Symbol universe ───────────────────────────────────────────────────────
    # Precedence: my stocks → manual watchlist → saved universe.json → EDGAR.
    if mine:
        all_symbols = mine
        if on_log:
            on_log(f"Scanning my stocks: {len(all_symbols)} symbols (price range not applied)")
    elif watchlist_file and Path(watchlist_file).exists():
        # Commas, spaces or newlines, like the GUI's ticker lists.
        all_symbols = [t.upper() for t in re.split(r"[\s,]+", Path(watchlist_file).read_text())
                       if t.strip()]
        if on_log:
            on_log(f"Using watchlist: {len(all_symbols)} symbols")
    else:
        all_symbols = load_universe()
        if all_symbols is None:
            if on_log:
                on_log("No saved universe — building from SEC EDGAR (use Update Universe to refresh) …")
            all_symbols = build_universe(on_log=on_log).get("symbols", [])
        elif on_log:
            on_log(f"Using saved universe: {len(all_symbols)} tickers")

    if on_log and not mine:
        on_log(f"Pass 1: price screen — {len(all_symbols)} symbols "
               f"(batched quotes, {_broker_label(src)}) …")
    price_qualified: list[dict] = []
    total   = len(all_symbols)
    skipped = 0
    chunk   = 250
    failed_batches = 0

    for i in range(0, total, chunk):
        if stop_flag and stop_flag():
            if on_log:
                on_log("Stopped by user.")
            return []

        batch = all_symbols[i:i + chunk]
        # fetch_quotes asks Schwab, then tastytrade for whatever Schwab didn't
        # price; a broker failure is recorded in src.errors rather than raised.
        # A new failure with symbols still unpriced is worth a retry — those
        # may be transient (5xx/timeout), not symbols without a quote.
        data: dict = {}
        incomplete = False
        for attempt in range(3):
            failures = src.failures
            data.update(brokers.fetch_quotes(src, [s for s in batch if s not in data], []))
            _require_live(src, "the price screen")     # every broker gone (expired login)
            incomplete = src.failures > failures and any(s not in data for s in batch)
            if not incomplete:
                break
            time.sleep(1.0 * (attempt + 1))
        if incomplete:
            # Still failing: these symbols weren't screened, which is not the
            # same as having no quote — say so, and don't cache the gap.
            failed_batches += 1
            if on_log:
                on_log(f"  Quote batch {i // chunk + 1} failed after retries — "
                       f"{sum(s not in data for s in batch)} symbols not screened "
                       f"({batch[0]} … {batch[-1]}).")

        batch_qualified: list[dict] = []
        for sym in batch:
            price = data.get(sym, {}).get("last")
            if price is None:
                skipped += 1
            elif mine or price_min <= price <= price_max:
                batch_qualified.append({"symbol": sym, "price": round(float(price), 2)})

        price_qualified.extend(batch_qualified)
        if on_found and batch_qualified:
            on_found(batch_qualified)
        if on_progress:
            on_progress(min(i + chunk, total), total)
        time.sleep(0.1)   # gentle pace between the ~20 batched quote calls

    if on_log:
        if mine:
            on_log(f"Pass 1 done — priced {len(price_qualified)} of my stocks"
                   + (f", {skipped} with no quote" if skipped else ""))
        else:
            on_log(f"Pass 1 done — {len(price_qualified)} in ${price_min}–${price_max}, {skipped} skipped")

    if failed_batches:
        if on_log:
            on_log(f"Price screen incomplete ({failed_batches} batch(es) failed) — "
                   "not cached; re-run to fill the gap.")
    else:
        prepare(price_path).write_text(json.dumps({
            **price_key,
            "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "qualified":  price_qualified,
        }))
    return price_qualified


def _evaluate_candidate(sym, closes_list, price_lookup, *, rsi_period, bb_period,
                        bb_std_mult, rsi_threshold, bb_pct_threshold,
                        append_live=True) -> dict | None:
    """Measure RSI/BB% for one close series; return a row (None if unpriced).

    ``closes_list`` holds daily closes *through yesterday*. When ``append_live`` is
    set (a live trading session), the symbol's current quote from ``price_lookup``
    is appended as today's close so RSI/BB% reflect the exact live price rather than
    the prior session's close. ``closes_list`` already excludes today's bar, so this
    never double-counts.

    The thresholds are measured but never reject. Every row carries ``passes`` —
    whether it *would* have survived them — so the GUI can show the whole
    price-screened list with each symbol's RSI and BB% beside it, grey the
    failures, and let the options scan skip them. Rejecting here instead threw
    away the only answer to "why didn't this one make it?", and it threw it away
    before BB% was even computed: the old filter returned on a failing RSI, so a
    symbol excluded on RSI had no BB% to show. A symbol too new to compute an
    indicator still comes back, with RSI/BB% blank; it cannot be confirmed as
    meeting the thresholds, so it fails.
    """
    live = price_lookup.get(sym)
    closes_list = list(closes_list)
    if append_live and live is not None:
        closes_list.append(live)
    closes = pd.Series(closes_list, dtype=float)
    if len(closes) < bb_period + 2:
        if live is None:
            return None
        return {"symbol": sym, "price": round(live, 2), "rsi": None,
                "bb_pct": None, "bb_upper": None, "bb_lower": None,
                "hv": None, "passes": False}
    rsi = calc_rsi(closes, rsi_period)
    # A dead-flat window leaves RSI undefined. NaN compares False against every
    # threshold, so without this it would neither reject nor set `passes` — and a
    # universe scan would carry a blank-RSI row that its callers assume passed.
    if not np.isfinite(rsi):
        if live is None:
            return None
        return {"symbol": sym, "price": round(live, 2), "rsi": None,
                "bb_pct": None, "bb_upper": None, "bb_lower": None,
                "hv": None, "passes": False}
    # The band edges travel with the row, not just the price's position on it:
    # the options pass re-reads them to place each strike on the same band.
    edges  = calc_bb_edges(closes, bb_period, bb_std_mult)
    bb_pct = (bb_pct_at(float(closes.iloc[-1]), *edges) if edges else 50.0)
    hv = calc_hv(closes)
    return {
        "symbol": sym,
        "price":  round(live if live is not None else float(closes.iloc[-1]), 2),
        "rsi":    round(rsi, 1),
        "bb_pct": round(bb_pct, 1),
        "bb_upper": round(edges[0], 2) if edges else None,
        "bb_lower": round(edges[1], 2) if edges else None,
        "hv":     round(hv, 1) if hv is not None else None,
        "passes": bool(rsi < rsi_threshold and bb_pct < bb_pct_threshold),
    }


def run_technical_filter(
    config: dict,
    price_qualified: list[dict],
    on_log=None,
    on_progress=None,
    on_found=None,
    stop_flag=None,
    history_store_file: str | Path = HISTORY_STORE_FILE,
    candidates_cache_file: str | Path = "data/tech_candidates_cache.json",
    use_cache: bool = True,
) -> list[dict]:
    """Pass 2 — get daily history for the price-qualified list and apply RSI/BB%.

    Writes ``data/tech_candidates_cache.json`` and returns
    ``[{"symbol", "price", "rsi", "bb_pct"}, …]``. Takes the price-screened list
    (from :func:`run_price_screen`) as input so it can be re-run on its own.
    ``on_found(rows)`` is called with each candidate as it's evaluated so the GUI
    can populate the list as the scan runs.

    Daily history is served from a persistent per-symbol store
    (:data:`HISTORY_STORE_FILE`): symbols already current through the last
    completed session *and* stored with at least :data:`HISTORY_DAYS` of lookback
    are reused with no fetch; the rest are fetched in full and the store is
    updated. ``use_cache=False`` forces a full refetch of every symbol (still
    updating the store).

    Every price-screened symbol is returned, whether or not it met the
    thresholds, each row carrying ``passes``. A universe scan used to drop its
    failures, which meant the only record of *why* a symbol missed the cut was
    discarded along with it. Callers filter on ``passes``: the Options Scanner
    skips the failures, and the Stock Scanner greys them.
    """
    rsi_period       = config.get("rsi_period",       14)
    bb_period        = config.get("bb_period",        20)
    bb_std_mult      = config.get("bb_std_mult",       2.0)
    rsi_threshold    = config.get("rsi_threshold",    45.0)
    bb_pct_threshold = config.get("bb_pct_threshold", 60.0)

    today      = date.today()
    hist_start = today - timedelta(days=HISTORY_DAYS)

    full_key  = _full_key(config)

    if not price_qualified:
        if on_log:
            on_log("No price-screened symbols — run the Price Scan first.")
        return []

    # "Today" is the current market (ET) date — the machine's local date can differ
    # near midnight. On a trading day we substitute the live quote for today's bar;
    # on a weekend/holiday there's no new bar, so the stored closes stand as-is.
    from zoneinfo import ZoneInfo
    et_now           = datetime.now(ZoneInfo("America/New_York"))
    et_today         = et_now.date()
    # Before the 9:30 open there is no session yet: the "live" price is the
    # prior close (or a thin pre-market print), and appending it would add a
    # phantom bar that shifts RSI and the band window.
    is_trading_today = (_last_trading_day(et_today) == et_today
                        and (et_now.hour, et_now.minute) >= (9, 30))

    price_lookup = {item["symbol"]: item["price"] for item in price_qualified}
    filter_kw = dict(
        rsi_period=rsi_period, bb_period=bb_period, bb_std_mult=bb_std_mult,
        rsi_threshold=rsi_threshold, bb_pct_threshold=bb_pct_threshold,
        append_live=is_trading_today,
    )

    # ── Per-symbol history store: reuse what's current, fetch only the rest ────
    # The store holds daily closes through the last completed session; today's bar
    # is always synthesized from the live quote, so a "current" symbol needs no
    # fetch (its daily closes can't change intraday). Stale/new symbols are fetched
    # in full, which also re-syncs any split/dividend re-adjustment.
    last_session_str = _last_session_before(et_today).isoformat()
    store_path = Path(history_store_file)
    store      = _load_history_store(store_path)

    symbols = [item["symbol"] for item in price_qualified]
    fresh: dict[str, list] = {}
    stale: list[str]       = []
    for sym in symbols:
        entry = store.get(sym)
        # A shorter lookback than we now want is as stale as an out-of-date one:
        # the closes are current but there aren't enough of them for RSI to settle.
        if (use_cache and entry and entry.get("last") == last_session_str
                and entry.get("closes") and entry.get("days", 0) >= HISTORY_DAYS):
            fresh[sym] = entry["closes"]
        else:
            stale.append(sym)

    # Already-current symbols stream in immediately — no fetch needed for these.
    if on_found:
        for sym, closes in fresh.items():
            cand = _evaluate_candidate(sym, closes, price_lookup, **filter_kw)
            if cand:
                on_found([cand])

    n_total = len(symbols)
    if on_progress and fresh:
        on_progress(len(fresh), n_total)
    if on_log:
        on_log(f"Pass 2: {len(fresh)} symbols current in store, fetching {len(stale)} …")

    fetched: dict[str, tuple] = {}
    failed: set[str] = set()
    elapsed = 0.0
    if stale:
        from core import dxlink, schwab_client
        src = _open_brokers(config, "technical history", on_log)
        hist_start_dt = datetime.combine(hist_start, datetime.min.time())
        # End a day out so today's bar is always returned regardless of the
        # machine's timezone vs. ET; we strip it below and use the live quote.
        end_dt = datetime.combine(today + timedelta(days=1), datetime.min.time())
        ET = ZoneInfo("America/New_York")

        def _keep(sym, closes, last_date):
            # Evaluate as the history arrives so qualifying symbols stream into
            # the GUI list instead of waiting for every fetch.
            if on_found:
                cand = _evaluate_candidate(sym, closes, price_lookup, **filter_kw)
                if cand:
                    on_found([cand])
            return closes, last_date

        def _save_partial(partial: dict) -> None:
            # Keep what was fetched before a Stop: the next scan would otherwise
            # pay for every one of those requests again.
            for sym, (closes, last_date) in partial.items():
                if last_date and len(closes) >= bb_period + 1:
                    store[sym] = {"last": last_date, "days": HISTORY_DAYS,
                                  "closes": closes}
            _save_history_store(store, store_path)
            if on_log:
                on_log(f"Stopped by user — kept {len(partial)} histories fetched so far.")

        # Schwab's price-history endpoint is single-symbol, so we can't batch — but
        # the calls are independent network I/O, so fetch them concurrently behind
        # the shared self-tuning limiter.
        def _fetch_history(sym):
            data = schwab_client.price_history_daily(
                src.schwab, sym, start=hist_start_dt, end=end_dt)
            # Keep daily closes *through yesterday* (ET); today's still-forming bar
            # is dropped here and replaced by the live quote in _evaluate_candidate,
            # so the indicators track the exact current price without double-counting.
            kept = [
                c for c in data.get("candles", [])
                if c.get("close") is not None
                and datetime.fromtimestamp(c["datetime"] / 1000, ET).date() < et_today
            ]
            closes    = [c["close"] for c in kept]
            last_date = (datetime.fromtimestamp(kept[-1]["datetime"] / 1000, ET)
                         .date().isoformat()) if kept else None
            return _keep(sym, closes, last_date)

        def _prog(done, _total):
            if on_progress:
                on_progress(len(fresh) + done, n_total)

        fetch_start = time.monotonic()
        remaining = list(stale)
        if src.schwab is not None:
            try:
                got, limiter = _concurrent_fetch(
                    remaining, _fetch_history,
                    workers=_FETCH_WORKERS, start_rate=_FETCH_START_RATE,
                    on_progress=_prog, stop_flag=stop_flag)
            except _FetchAborted as e:
                if src.tastytrade is None:
                    raise
                _drop_schwab(src, e, on_log)
                got, limiter = dict(e.partial), None
            if got is None:                          # user stopped
                _save_partial(limiter.partial)
                return []
            fetched.update(got)
            if limiter is not None and limiter.hits and on_log:
                on_log(f"Schwab rate-limited {limiter.hits}× — auto-throttled to "
                       f"~{limiter.rate:.0f} req/s (recovers automatically).")
            remaining = [s for s in stale if s not in fetched]

        # tastytrade: everything when it's the only broker, else what Schwab
        # couldn't fetch. Its history comes over the DXLink stream, many
        # symbols per connection, not one request each.
        if remaining and src.tastytrade is not None:
            if on_log:
                on_log(f"  Fetching {len(remaining)} histories from tastytrade (DXLink) …")
            base = len(fetched)

            def _on_symbol(sym, bars):
                # A daily bar is stamped midnight UTC of its trading date — read
                # the date in UTC (in ET it's the evening before).
                kept = [b for b in bars
                        if datetime.fromtimestamp(b["time"] / 1000, timezone.utc).date() < et_today]
                closes = [b["close"] for b in kept]
                last_date = (datetime.fromtimestamp(kept[-1]["time"] / 1000, timezone.utc)
                             .date().isoformat()) if kept else None
                fetched[sym] = _keep(sym, closes, last_date)
                _prog(len(fetched), n_total)

            try:
                dxlink.fetch_candles(src.tastytrade, remaining, hist_start_dt,
                                     on_symbol=_on_symbol, stop_flag=stop_flag)
            except Exception as e:
                src.fail("tastytrade", "history", e)
            if stop_flag and stop_flag():
                _save_partial(fetched)
                return []
            if on_log:
                on_log(f"  tastytrade returned {len(fetched) - base} of {len(remaining)}.")
        failed = set(stale) - set(fetched)
        elapsed = time.monotonic() - fetch_start

    # ── Merge reused + freshly fetched closes; persist the store ──────────────
    # Stored closes run through yesterday; the live bar is appended at evaluation,
    # so one fewer stored close is needed for a full window.
    histories: dict[str, list] = dict(fresh)
    for sym, (closes, last_date) in fetched.items():
        if len(closes) >= bb_period + 1:
            histories[sym] = closes
            if last_date:
                store[sym] = {"last": last_date, "days": HISTORY_DAYS,
                              "closes": closes}
    _save_history_store(store, store_path)

    if on_log:
        rate = f" ({len(stale) / max(elapsed, 1e-3):.1f} fetched/s)" if stale else ""
        on_log(f"Pass 2 done — {len(histories)} histories "
               f"({len(fresh)} reused, {len(fetched)} fetched) in {_fmt_elapsed(elapsed)}{rate}")

    # ── Apply RSI / BB% filter in memory ──────────────────────────────────────
    tech_candidates: list[dict] = []

    # Every price-screened symbol comes back, measured or not: one whose history
    # couldn't be fetched, or is too short for the indicators (a recent IPO),
    # returns blank RSI/BB% and fails — a greyed row says why it isn't a
    # candidate, where dropping it made it simply vanish from the scan.
    for sym in symbols:
        closes_list = histories.get(sym) or (fetched.get(sym) or ([], None))[0]
        cand = _evaluate_candidate(sym, closes_list, price_lookup, **filter_kw)
        if cand is None:
            continue
        if sym in failed:
            cand["note"] = "history fetch failed"
        elif cand.get("rsi") is None and sym not in histories:
            cand["note"] = "not enough history"
        tech_candidates.append(cand)
    if failed and on_log:
        on_log(f"{len(failed)} symbol(s) had no history after retries "
               f"(shown with blank RSI/BB%): {', '.join(sorted(failed)[:10])}"
               + (" …" if len(failed) > 10 else ""))

    n_pass = sum(1 for c in tech_candidates if c.get("passes"))
    if on_log:
        on_log(f"Technical filter done — {n_pass} of {len(tech_candidates)} "
               f"symbols met the RSI / BB% thresholds.")

    prepare(candidates_cache_file).write_text(json.dumps({
        **full_key,
        "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "candidates": tech_candidates,
    }))
    return tech_candidates


def run_stock_filter(
    config: dict,
    on_log=None,
    on_pass1_progress=None,
    on_pass2_progress=None,
    stop_flag=None,
    price_cache_file: str | Path   = "data/price_screen_cache.json",
    history_store_file: str | Path = HISTORY_STORE_FILE,
    candidates_cache_file: str | Path = "data/tech_candidates_cache.json",
    watchlist_file: str | Path | None = None,
    skip_candidates_cache: bool = False,
) -> list[dict]:
    """Convenience wrapper: price screen (Pass 1) then technical filter (Pass 2)."""
    full_key  = _full_key(config)
    cand_path = Path(candidates_cache_file)
    if not skip_candidates_cache and cand_path.exists():
        try:
            cached = json.loads(cand_path.read_text())
            if all(cached.get(k) == v for k, v in full_key.items()):
                if on_log:
                    on_log(f"Loaded {len(cached['candidates'])} candidates from cache.")
                return cached["candidates"]
        except Exception:
            pass

    price_qualified = run_price_screen(
        config,
        on_log=on_log,
        on_progress=on_pass1_progress,
        stop_flag=stop_flag,
        watchlist_file=watchlist_file,
        price_cache_file=price_cache_file,
    )
    if not price_qualified:
        if on_log:
            on_log("No symbols passed the price filter.")
        return []

    return run_technical_filter(
        config,
        price_qualified,
        on_log=on_log,
        on_progress=on_pass2_progress,
        stop_flag=stop_flag,
        history_store_file=history_store_file,
        candidates_cache_file=candidates_cache_file,
    )


def run_options_filter(
    candidates: list[dict],
    config: dict,
    on_log=None,
    on_progress=None,
    stop_flag=None,
) -> list[dict]:
    premium_pct_min  = config.get("premium_pct_min",  0.009)
    premium_pct_max  = config.get("premium_pct_max",  0.020)
    right            = config.get("right",            "P")    # "P" or "C"
    side             = config.get("side",             "sell") # "sell" or "buy"
    weeklies_only    = config.get("weeklies_only",    False)
    price_col        = "bid" if side == "sell" else "ask"

    # Strike-level Bollinger test. The stock scan's BB% gate picks which symbols
    # get a chain fetched at all; this decides which *strikes* on that chain are
    # worth selling, which is the position you actually take on. The comparison
    # flips with the right: a put wants its strike low on the band (under the
    # lower band is cushion, not a breakdown), a call wants it high.
    strike_bb_filter = config.get("strike_bb_filter", False)
    strike_bb_pct    = config.get("strike_bb_pct",    33.0)
    bandless_syms    = []

    # Minimum open interest. On a cheap underlying the premium % rule stops
    # being monotonic once the bid hits the $0.01 tick: premium ÷ strike climbs
    # again as the strike shrinks, so a 2¢ bid on a $3 strike reads as 0.67% and
    # clears a 0.6% floor that the $9 strike (also 2¢) misses. Those strikes have
    # no market behind them — RUN's $3 put quoted 0.02/0.09 with zero OI — and
    # open interest is what separates them from a real quote. A missing OI counts
    # as zero: unknown depth is exactly the case this is here to catch.
    oi_min = config.get("oi_min", 1)

    today = date.today()

    exp_date_str  = config.get("expiration_date")
    requested_exp = date.fromisoformat(exp_date_str) if exp_date_str else None
    dte_min = config.get("dte_min",  4)
    dte_max = config.get("dte_max", 21)
    results = []
    total   = len(candidates)

    # Option chains come from the broker(s) config["source"] picks; the scanner
    # runs off the main thread, so never block on stdin — require a cached login.
    src = _open_brokers(config, "option chains", on_log)

    if on_log:
        label = f"{'Put' if right == 'P' else 'Call'} {'sells' if side == 'sell' else 'buys'}"
        on_log(f"Scanning {label} chains ({_broker_label(src)} real-time) "
               f"for {total} candidates …")

    # Weekly-vs-monthly is a stable per-symbol property, cached across scans
    # (build_universe clears it). Drop known monthly-only names up front so we
    # never even fetch their chains; the rest are fetched and scanned below.
    weekly_flags = _load_weeklies_cache() if weeklies_only else {}
    weekly_dirty = False
    iv_store = _load_iv_store()          # self-calibrating near-ATM IV history
    iv_dirty = False
    if weeklies_only:
        n_before = len(candidates)
        candidates = [r for r in candidates if weekly_flags.get(r["symbol"]) is not False]
        skipped = n_before - len(candidates)
        if skipped and on_log:
            on_log(f"  Skipped {skipped} known monthly-only names (cached); "
                   f"fetching {len(candidates)} with weeklies.")
    total = len(candidates)

    # One Schwab call per symbol covers every expiration through the horizon;
    # fetch all candidates concurrently behind the shared self-tuning limiter.
    base_horizon = requested_exp if requested_exp is not None else today + timedelta(days=dte_max)
    # Symbols whose weekly status is still unknown need a wider chain so
    # _has_weeklies can read Friday-to-Friday spacing; otherwise targeting the
    # nearest expiration truncates the chain to a single date — e.g. the Thu 7/2
    # expiration when 7/3 is the observed Independence Day holiday — and weekly
    # names get wrongly rejected. Cached names just need the scan window.
    wide_horizon = max(base_horizon, today + timedelta(days=_WEEKLIES_HORIZON_DAYS))

    def _horizon_for(sym: str) -> date:
        if weeklies_only and sym not in weekly_flags:
            return wide_horizon
        return base_horizon

    fetch_start = time.monotonic()
    syms = [row["symbol"] for row in candidates]
    price_by_sym = {row["symbol"]: row["price"] for row in candidates}
    fetched: dict = {}
    if src.schwab is not None:
        try:
            got, limiter = _concurrent_fetch(
                syms,
                lambda sym: _fetch_schwab_chain(src.schwab, sym, right, _horizon_for(sym)),
                workers=_FETCH_WORKERS, start_rate=_FETCH_START_RATE,
                on_progress=on_progress, stop_flag=stop_flag)
        except _FetchAborted as e:
            if src.tastytrade is None:
                raise
            _drop_schwab(src, e, on_log)
            got, limiter = dict(e.partial), None
        if got is None:                              # user stopped
            if on_log:
                on_log("Stopped by user.")
            return []
        fetched = got
        if limiter is not None and limiter.hits and on_log:
            on_log(f"Schwab rate-limited {limiter.hits}× — auto-throttled to "
                   f"~{limiter.rate:.0f} req/s (recovers automatically).")
        # Schwab sometimes answers with -999 in every volatility field — a 200 the
        # rate limiter can't see, so it sails through as a valid chain. Losing the
        # near-ATM IV costs the σ-cushion, the IV band and IV/HV all at once, and it
        # clusters on whatever is fetched late in a run. Give those one more try.
        def _has_usable_iv(sym: str, chains: dict | None) -> bool:
            px = price_by_sym.get(sym)
            return bool(chains) and any(
                _atm_iv(df, px) is not None for df in chains.values())

        retry = sorted(s for s, ch in fetched.items() if ch and not _has_usable_iv(s, ch))
        if retry and not any(_has_usable_iv(s, ch) for s, ch in fetched.items() if ch):
            # Not one symbol in the whole run came back with an IV, so this is not
            # the clustering the retry was written for — refetching every chain
            # would double the API calls to recover nothing.
            holiday = _weekday_holiday_name(today)
            if on_log:
                on_log(
                    f"  No usable IV on any of {len(retry)} symbols"
                    + (f" — the market is closed today ({holiday}) and Schwab "
                       f"returns -999 in every greek field."
                       if holiday else
                       " — Schwab is returning -999 across the board.")
                    + " IV, σ-cushion and IV/HV will be blank for this scan; "
                      "HV is unaffected. Skipping the retry pass.")
            retry = []
        if retry and src.schwab is not None:        # not if Schwab just dropped out
            if on_log:
                on_log(f"  {len(retry)} symbol(s) came back with no usable IV "
                       f"({', '.join(retry[:8])}{' …' if len(retry) > 8 else ''}) — retrying")
            again, _ = _concurrent_fetch(
                retry,
                lambda sym: _fetch_schwab_chain(src.schwab, sym, right, _horizon_for(sym)),
                workers=_FETCH_WORKERS, start_rate=_FETCH_START_RATE,
                stop_flag=stop_flag)
            recovered = 0
            for sym, ch in (again or {}).items():
                if _has_usable_iv(sym, ch):
                    fetched[sym] = ch
                    recovered += 1
            still = [s for s in retry if not _has_usable_iv(s, fetched.get(s))]
            if on_log:
                on_log(f"  recovered IV for {recovered} of {len(retry)}"
                       + (f"; still missing: {', '.join(still)}" if still else ""))

    # tastytrade: every chain when it's the only broker, else the ones Schwab
    # couldn't fetch. A chain Schwab answered as empty stays empty.
    remaining = [sym for sym in syms if sym not in fetched]
    if remaining and src.tastytrade is not None:
        if on_log:
            on_log(f"  Fetching {len(remaining)} chains from tastytrade …")
        base = len(fetched)
        try:
            got, _ = _concurrent_fetch(
                remaining,
                lambda sym: _fetch_tasty_chain(src, sym, right, _horizon_for(sym),
                                               price_by_sym.get(sym)),
                workers=_FETCH_WORKERS, start_rate=_FETCH_START_RATE,
                on_progress=lambda d, t: on_progress and on_progress(base + d, total),
                stop_flag=stop_flag, broker="tastytrade")
        except _FetchAborted as e:
            if on_log:
                on_log(f"  tastytrade stopped answering ({e}).")
            got = dict(e.partial)
        if got is None:                              # user stopped
            if on_log:
                on_log("Stopped by user.")
            return []
        fetched.update(got)
    elapsed = time.monotonic() - fetch_start

    if on_log:
        on_log(f"Fetched {len(fetched)}/{total} chains in {_fmt_elapsed(elapsed)} "
               f"({total / max(elapsed, 1e-3):.1f} symbols/s)")

    # ── Filter the fetched chains in memory ───────────────────────────────────
    for row in candidates:
        sym         = row["symbol"]
        stock_price = row["price"]
        chains      = fetched.get(sym)
        if not chains:
            if on_log:
                on_log(f"  {sym}: no chain data")
            continue

        available = sorted(chains)
        if weeklies_only:
            has_w = weekly_flags.get(sym)
            if has_w is None:                       # first time we've seen this symbol
                has_w = _has_weeklies(available, today)
                weekly_flags[sym] = has_w
                weekly_dirty = True
            if not has_w:
                if on_log:
                    on_log(f"  {sym}: no weekly options — skipped")
                continue

        if requested_exp is not None:
            exp = snap_expiration(requested_exp, available)
            if exp is None:
                if on_log:
                    on_log(f"  {sym}: no listed expiration on or before {requested_exp}")
                continue
            if exp != requested_exp and on_log:
                on_log(f"  {sym}: {requested_exp} not listed — using {exp}")
            expirations = [exp]
        else:
            expirations = [e for e in available if dte_min <= (e - today).days <= dte_max]

        # Realized vol and Bollinger edges of the underlying, from the stock
        # scan's own closes. A cache written before the edges were carried
        # through has neither, so every strike keeps a blank BB% and the filter
        # stands down for that symbol rather than silently rejecting it.
        sym_hv = row.get("hv")
        bb_u, bb_l = row.get("bb_upper"), row.get("bb_lower")
        if bb_u is None or bb_l is None:
            bandless_syms.append(sym)
        sym_iv_recorded = False
        for exp in expirations:
            full_chain = chains[exp]
            if price_col not in full_chain.columns:
                continue
            dte = (exp - today).days

            # Near-ATM IV (from the full chain, before premium filtering): the
            # underlying's expected move σ and its IV level for grading/percentile.
            atm_iv    = _atm_iv(full_chain, stock_price)
            sigma_pct = _period_sigma_pct(atm_iv, dte) if atm_iv else None
            if atm_iv and not sym_iv_recorded:
                # Still recorded so a real IV percentile becomes possible after
                # a year of scanning, even though nothing consumes it today.
                _record_iv(iv_store, sym, atm_iv, today)
                iv_dirty = True
                sym_iv_recorded = True

            chain = full_chain.copy()
            chain[price_col] = pd.to_numeric(chain[price_col], errors="coerce")
            chain = chain[chain[price_col] > 0].dropna(subset=[price_col]).copy()
            if chain.empty:
                if on_log:
                    on_log(f"  {sym}: chain found but no positive {price_col}")
                continue

            # Premium as a percentage of the capital the trade actually ties up —
            # the "1% rule" figure, and what a strike qualifies on. A short put is
            # secured by strike x 100 in cash, so the strike is the denominator; a
            # covered call ties up the shares instead, which are worth the share
            # price. Using the share price for a put would understate the return,
            # since the strike sits below it.
            collateral = chain["strike"] if right == "P" else stock_price
            chain["premium_pct"] = chain[price_col] / collateral
            in_range = chain[
                (chain["premium_pct"] >= premium_pct_min) &
                (chain["premium_pct"] <= premium_pct_max)
            ].copy()

            # Where each strike sits on the underlying's Bollinger band.
            if bb_u is not None and bb_l is not None:
                in_range["strike_bb_pct"] = [
                    None if pd.isna(s) else round(bb_pct_at(float(s), bb_u, bb_l), 1)
                    for s in in_range["strike"]
                ]
            else:
                in_range["strike_bb_pct"] = None

            n_premium = len(in_range)
            bb_note   = ""
            if strike_bb_filter and bb_u is not None and bb_l is not None:
                vals = pd.to_numeric(in_range["strike_bb_pct"], errors="coerce")
                keep = (vals <= strike_bb_pct if right == "P"
                        else vals >= strike_bb_pct)
                in_range = in_range[keep.fillna(False)]
                op      = "≤" if right == "P" else "≥"
                bb_note = (f", {len(in_range)} with strike BB% "
                           f"{op} {strike_bb_pct:.0f}")

            oi_note = ""
            if oi_min > 0:
                oi = pd.to_numeric(in_range.get("open_interest"), errors="coerce")
                in_range = in_range[oi.fillna(0) >= oi_min]
                oi_note  = f", {len(in_range)} with OI ≥ {oi_min}"
            if on_log:
                on_log(
                    f"  {sym}: {len(chain)} strikes, "
                    f"{n_premium} in premium range "
                    f"({premium_pct_min*100:.1f}%–{premium_pct_max*100:.1f}%)"
                    f"{bb_note}{oi_note}"
                )
            chain = in_range
            if chain.empty:
                continue

            for _, opt in chain.iterrows():
                try:
                    strike = round(float(opt["strike"]), 2)
                except (TypeError, ValueError, KeyError):
                    strike = None

                delta = opt.get("delta")
                try:
                    delta = round(float(delta), 3) if delta is not None else None
                except (TypeError, ValueError):
                    delta = None

                try:
                    otm = otm_pct(stock_price, float(opt["strike"]), right)
                except (TypeError, ValueError):
                    otm = None

                # Cushion in σ at this strike: OTM% / the underlying's expected move.
                cushion_sigma = (round(otm / sigma_pct, 2)
                                 if sigma_pct and otm is not None else None)

                # Back to a plain float: the column is numpy-typed, and the
                # results are written to the cache as JSON.
                strike_bb = opt.get("strike_bb_pct")
                strike_bb = (None if strike_bb is None or pd.isna(strike_bb)
                             else round(float(strike_bb), 1))

                results.append({
                    "symbol":     sym,
                    "expiration": exp.strftime("%Y-%m-%d"),
                    "dte":        dte,
                    "strike":     strike,
                    "otm_pct":    otm,
                    "premium":    round(float(opt[price_col]), 2),
                    "premium_pct": round(float(opt["premium_pct"]) * 100, 2),
                    "delta":      delta,
                    "iv":            round(atm_iv, 1) if atm_iv else None,
                    "sigma_pct":     round(sigma_pct, 2) if sigma_pct else None,
                    "cushion_sigma": cushion_sigma,
                    # Implied vs realized: >1 means options price more movement
                    # than the stock has actually delivered — premium is rich.
                    "iv_hv":         (round(atm_iv / sym_hv, 2)
                                      if atm_iv and sym_hv else None),
                    "hv":            sym_hv,
                    # Carried from the stock scan so the options table and the
                    # LSO grade can both see where the underlying sits.
                    "rsi":           row.get("rsi"),
                    "bb_pct":        row.get("bb_pct"),
                    # Where the strike sits on the same band the stock's BB% is
                    # read from — a separate field, since the two read in
                    # opposite directions and the LSO grade scores the stock's.
                    "strike_bb_pct": strike_bb,
                    # What it costs to get back out. A position is only as
                    # rollable as its market is tight — on a deep-ITM strike the
                    # spread routinely exceeds the whole extrinsic value, so the
                    # roll exists on paper and nowhere else.
                    "spread_pct":    _spread_pct(opt),
                    # A strike with no OI in a chain where others have it is NaN
                    # in the frame, and int(NaN) raised — aborting the scan.
                    "open_interest": (int(opt["open_interest"])
                                      if pd.notna(opt.get("open_interest")) else None),
                })

    if on_log and bandless_syms:
        on_log(f"  No Bollinger edges for {len(bandless_syms)} symbol(s) — "
               f"{', '.join(sorted(set(bandless_syms)))}. Their strike BB% is "
               "blank" + (" and the strike BB% filter was not applied to them"
                          if strike_bb_filter else "") +
               "; re-run the Stock Scanner to refresh the candidates cache.")

    # Say it out loud. A missing IV blanks three columns and stands the primary
    # risk gate down, so it shouldn't be something you notice by spotting a gap.
    if on_log:
        no_iv = sorted({r["symbol"] for r in results if r.get("iv") is None})
        if no_iv:
            on_log(f"  No usable IV for {len(no_iv)} symbol(s) — "
                   f"{', '.join(no_iv)}. Their σ-cushion, IV% and IV/HV are "
                   "unavailable and their grades are penalised for it.")

    if weekly_dirty:
        _save_weeklies_cache(weekly_flags)
    if iv_dirty:
        _save_iv_store(iv_store)
    return results


def run_screener(
    config: dict,
    on_log=None,
    on_stock_progress=None,
    on_options_progress=None,
    stop_flag=None,
    watchlist_file: str | Path | None = None,
) -> list[dict]:
    candidates = run_stock_filter(
        config,
        on_log=on_log,
        on_pass1_progress=on_stock_progress,
        on_pass2_progress=on_stock_progress,
        stop_flag=stop_flag,
        watchlist_file=watchlist_file,
    )
    if not candidates:
        return []
    return run_options_filter(candidates, config, on_log, on_options_progress, stop_flag)
