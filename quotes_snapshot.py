#!/usr/bin/env python3
"""Dump stock quotes and open short options as JSON — for roll checks
and the morning brief.

Two sources, Schwab and tastytrade, either of which can fail without stopping
the run. Schwab uses the same cached token as the screener
(``core.schwab_client``) and never prompts for login; tastytrade is used when
creds/tastytrade_creds.txt exists (``core.tastytrade_client``); the code that picks
between them lives in ``core.brokers``. Positions come from ``data/positions.json``
when that file exists (written by ``lso_position_sync.py``), so a roll check
can quote chains from whichever broker is logged in — tastytrade for Schwab
lines included. Without the file, open positions are listed live from every
account both brokers can see:

    <venv python> lso_position_sync.py                    # → data/positions.json
    <venv python> quotes_snapshot.py                      # → data/quotes_snapshot.json
    <venv python> quotes_snapshot.py MU UPST VST          # plus extra tickers
    <venv python> quotes_snapshot.py --stdout             # print instead of writing
    <venv python> quotes_snapshot.py -c KTOS:261211C33 KTOS:261218C34
                                                          # plus extra option contracts

Output goes to data/quotes_snapshot.json (overwritten each run;
-o picks another path). Attach that file to the chat.

<venv python> is gui-env/bin/python on Linux, venv\\Scripts\\python on Windows.

"quotes" holds every ticker given, every held stock, and every option's
underlying. Each stock quote carries a "technicals" object from about 3 months
of completed daily bars plus the live price: atr14, sma20, sma50, bb_pct,
pct_vs_sma20, washout, and cc_target_band. Those bars are cached for the
trading date in .cache/daily_bars_YYYY-MM-DD.json. A failed history or fewer
than 50 bars leaves the technicals null and does not fail the snapshot.
"options" holds each SHORT option (long options such as LEAPs are
skipped) with intrinsic and time value. Every call also has headroom_atr,
(strike - price) / atr14.
put intrinsic = max(0, strike - underlying last), call = max(0, last - strike),
time_value = mark - intrinsic (not clamped; can dip below 0 on deep ITM lines).
--source schwab or --source tastytrade uses that broker alone for quotes
and chains, never logging in to the other. Positions still come from
data/positions.json when it is present, so --source tastytrade can price Schwab
shorts. --live-positions lists the book from the brokers instead.
"source_mode" in the output records which quote source ran.
Every quote, option row and roll target carries "source": "schwab" or
"tastytrade". Schwab is asked first; tastytrade quotes whatever Schwab didn't
return — everything, if Schwab is down — and supplies roll-target chains when
Schwab's fail. A source that failed is listed in "source_errors" with the
reason (an expired Schwab login gives the login command), and the run carries
on with the other. Symbols neither source priced are in "missing".

"contracts" holds any extra contracts given with -c/--contract, in compact
form UNDERLYING:YYMMDD[P|C]STRIKE (e.g. KTOS:261211C33, MU:261231P955) — the
same fields as "options" with account "quote" and qty 0 — for pricing call
roll-ups or any line the automatic roll targets don't cover.

tastytrade accounts read "TT <nickname>" from the nickname set on tastytrade
("TT ...NNN" without one); closed accounts are skipped.

Short PUTS that need a roll also get a "roll_target" (skip with --no-targets):
a put >= 5% ITM, or one expiring this week that is ITM or within 3% OTM, is
quoted at the same strike on the roll-band date (5-10% ITM -> 1 week past this
Friday, 10-15% -> 2, 15-20% -> 3, >20% -> 4 = the cap; expiring lines under
5% -> 1 week). The earliest listed expiry on or after that date (a holiday
Friday's Thursday counts) is used, so a strike missing from a monthly falls
through to the next weekly — one week at most. A target past the 4-week cap
(only possible that way) is flagged "past_cap". Lines already at or past
their band date get no target. Each target carries bid/ask/mark plus the roll
credit three ways: natural (new bid - old ask, worst case), mid (new mid - old
mid, ToS's default), and est (new bid - a realistic close cost: max(old mid,
intrinsic) when the old quote is sound — no one sells a put back below
intrinsic — else max(intrinsic, 0.02)). est is the limit to enter.
"old_quote_unreliable" flags a zero bid or a spread wider than half the mark —
e.g. a 0.00/1.00 placeholder on an expiring OTM put, which drags ToS's default
mid down. weeks_added counts Fridays (a Mon/Wed or holiday-Thursday expiry
belongs to its week's Friday), at least 1; min_credit is the
0.3%-of-strike-per-week marker for those weeks.

Symbol files: one or more tickers per line, '#' starts a comment.
Exit codes: 0 when anything was priced — even if one source failed, which
"source_errors" and the summary line report (an expired Schwab login prints
the exact ``-m core.schwab_client login`` command for this machine). Nothing
priced at all: 2 if the Schwab login had expired, else 1.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))       # main() also chdirs here; importing doesn't

from core.brokers import (  # noqa: E402
    POSITIONS_FILE, SOURCE_MODES, BrokerError, Sources, fetch_positions,
    fetch_quotes, find_put, held_and_shorts, load_book, open_sources, parse_occ)
from core import schwab_client  # noqa: E402

ET = ZoneInfo("America/New_York")
BARS_CACHE_DIR = Path(".cache")

def _read_symbols(paths: list[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        for line in Path(p).read_text().splitlines():
            out.extend(line.split("#", 1)[0].replace(",", " ").split())
    return out


def _compact_to_occ(spec: str) -> str:
    """'KTOS:261211C33' → 'KTOS  261211C00033000' (Schwab's OCC option symbol)."""
    try:
        und, rest = spec.split(":", 1)
        yymmdd, cp, strike = rest[:6], rest[6].upper(), float(rest[7:])
        datetime.strptime(yymmdd, "%y%m%d")
        if cp not in "PC" or strike <= 0:
            raise ValueError
    except (ValueError, IndexError):
        raise SystemExit(f"Bad contract '{spec}': use UNDERLYING:YYMMDD[P|C]STRIKE, "
                         "e.g. KTOS:261211C33")
    return f"{und.upper():<6}{yymmdd}{cp}{round(strike * 1000):08d}"


def _option_row(pos: dict, q: dict | None, und_last, today: date) -> dict:
    q = q or {}
    bid, ask, mark = q.get("bid"), q.get("ask"), q.get("mark")
    intrinsic = time_value = None
    if und_last is not None:
        diff = pos["strike"] - und_last if pos["type"] == "P" else und_last - pos["strike"]
        intrinsic = round(max(0.0, diff), 4)
        if mark is not None:
            time_value = round(mark - intrinsic, 4)
    return {
        "account": pos["account"], "symbol": pos["symbol"],
        "underlying": pos["underlying"], "type": pos["type"],
        "strike": pos["strike"], "expiry": pos["expiry"].isoformat(),
        "qty": pos["qty"], "bid": bid, "ask": ask, "mark": mark,
        "underlying_last": und_last, "intrinsic": intrinsic,
        "time_value": time_value, "dte": (pos["expiry"] - today).days,
        "source": q.get("source"),
    }


# ── Roll targets for short puts ────────────────────────────────────────────────

MARKER = 0.003          # minimum roll credit: 0.3% of strike per week added
CAP_WEEKS = 4           # roll cap: 4 Fridays past this coming Friday
NEAR_OTM = 0.03         # expiring lines this close OTM still get a target


def _this_friday(today: date) -> date:
    return today + timedelta(days=(4 - today.weekday()) % 7)


def _band_weeks(pct_itm: float) -> int:
    """Weeks past this Friday the roll bands call for (% ITM as a fraction)."""
    if pct_itm < 0.10:
        return 1
    if pct_itm < 0.15:
        return 2
    if pct_itm < 0.20:
        return 3
    return CAP_WEEKS


def _needs_target(row: dict, friday: date) -> int | None:
    """Weeks past this Friday to quote, or None when no roll target is needed."""
    if row["type"] != "P" or row["underlying_last"] in (None, 0):
        return None
    price = row["underlying_last"]
    pct_itm = (row["strike"] - price) / price            # price-denominated
    expiry = date.fromisoformat(row["expiry"])
    if pct_itm >= 0.05:
        weeks = _band_weeks(pct_itm)
    elif expiry <= friday and pct_itm >= -NEAR_OTM:
        weeks = 1
    else:
        return None
    # Already at its band: any expiry in the band week counts (Mon/Wed weeklies,
    # a holiday Thursday), so compare the Friday of the expiry's week.
    if _this_friday(expiry) >= friday + timedelta(weeks=weeks):
        return None
    return weeks


def _unreliable(bid, ask, mark) -> bool:
    if not bid or ask is None or not mark:
        return True
    return (ask - bid) > 0.5 * mark


def _roll_target(src: Sources, row: dict, weeks: int, friday: date) -> dict:
    target_date = friday + timedelta(weeks=weeks)
    earliest = target_date - timedelta(days=1)            # holiday Thursday
    try:
        source, found = find_put(src, row["underlying"], row["strike"], earliest)
    except BrokerError as exc:
        return {"error": str(exc)}
    if not found:
        return {"error": f"no {row['strike']:g}P listed within a week of {target_date}"}
    exp, c = found
    old_exp = date.fromisoformat(row["expiry"])
    if exp <= old_exp:                                   # never "roll" into itself
        return {"error": f"no {row['strike']:g}P listed after {old_exp} near {target_date}"}
    bid, ask, mark = c.get("bid"), c.get("ask"), c.get("mark")
    o_bid, o_ask, o_mark = row["bid"], row["ask"], row["mark"]
    bad_old = _unreliable(o_bid, o_ask, o_mark)
    intrinsic = row["intrinsic"] or 0.0
    # Nobody sells a put back below intrinsic, so a mid under it understates the close.
    close_est = max(intrinsic, 0.02) if bad_old else max(o_mark, intrinsic)
    weeks_added = max(1, (_this_friday(exp) - _this_friday(old_exp)).days // 7)

    def r(x):
        return None if x is None else round(x, 2)

    return {
        "source": source,
        "symbol": c.get("symbol"), "expiry": exp.isoformat(),
        "weeks_added": weeks_added,
        "bid": bid, "ask": ask, "mark": mark,
        "credit_natural": r(bid - o_ask) if None not in (bid, o_ask) else None,
        "credit_mid": r(mark - o_mark) if None not in (mark, o_mark) else None,
        "credit_est": r(bid - close_est) if bid is not None else None,
        "old_quote_unreliable": bad_old,
        "past_cap": exp > friday + timedelta(weeks=CAP_WEEKS),
        "min_credit": round(MARKER * row["strike"] * weeks_added, 3),
    }


def _null_technicals() -> dict:
    return {
        "atr14": None, "sma20": None, "sma50": None, "bb_pct": None,
        "pct_vs_sma20": None, "washout": None, "cc_target_band": None,
    }


def _trading_date(now: datetime | None = None) -> date:
    return (now or datetime.now(ET)).astimezone(ET).date()


def _bars_cache_path(trading_day: date) -> Path:
    return BARS_CACHE_DIR / f"daily_bars_{trading_day.isoformat()}.json"


def _candle_date(candle: dict) -> date | None:
    raw = candle.get("datetime")
    if raw is None:
        return None
    return datetime.fromtimestamp(raw / 1000, ET).date()


def _completed_bars(candles: list[dict], now: datetime | None = None) -> list[dict]:
    """Daily OHLC through the last completed session.

    Today's bar is still forming until the 16:00 ET close, so it is dropped
    and the live quote supplies the current price.
    """
    now = (now or datetime.now(ET)).astimezone(ET)
    today = now.date()
    # Before the 16:00 ET close on a weekday, today's bar is still forming.
    session_done = now.weekday() >= 5 or now.hour >= 16
    bars = []
    for candle in candles:
        day = _candle_date(candle)
        close = candle.get("close")
        high, low = candle.get("high"), candle.get("low")
        if day is None or None in (close, high, low):
            continue
        if day > today or (day == today and not session_done):
            continue
        bars.append({
            "date": day.isoformat(),
            "open": candle.get("open"),
            "high": float(high), "low": float(low), "close": float(close),
        })
    bars.sort(key=lambda bar: bar["date"])
    return bars


def _load_bars_cache(trading_day: date) -> dict:
    path = _bars_cache_path(trading_day)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    bars = payload.get("bars")
    return bars if isinstance(bars, dict) else {}


def _save_bars_cache(trading_day: date, bars: dict) -> None:
    BARS_CACHE_DIR.mkdir(exist_ok=True)
    path = _bars_cache_path(trading_day)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"trading_date": trading_day.isoformat(), "bars": bars}))
    os.replace(tmp, path)


def load_daily_bars(client, symbols: list[str], *,
                    now: datetime | None = None) -> tuple[dict, int]:
    """Completed daily bars per symbol, from today's cache when it is there.

    Returns (bars_by_symbol, fetched_count). A symbol already in the cache is
    not requested again. A failed fetch stores no bars for that symbol.
    """
    trading_day = _trading_date(now)
    cached = _load_bars_cache(trading_day)
    out = dict(cached)
    fetched = 0
    changed = False
    if client is None:
        return out, 0
    for symbol in symbols:
        if symbol in cached:
            continue
        try:
            data = schwab_client.price_history_3m(client, symbol)
        except Exception:
            continue
        fetched += 1
        out[symbol] = _completed_bars(data.get("candles") or [], now)
        changed = True
    if changed:
        _save_bars_cache(trading_day, out)
    return out, fetched


def _sma(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def _sd(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    window = values[-period:]
    mean = sum(window) / period
    return math.sqrt(sum((x - mean) ** 2 for x in window) / period)


def _atr14(bars: list[dict]) -> float | None:
    if len(bars) < 15:
        return None
    ranges = []
    for i, bar in enumerate(bars):
        high, low = bar["high"], bar["low"]
        if i == 0:
            ranges.append(high - low)
        else:
            prev = bars[i - 1]["close"]
            ranges.append(max(high - low, abs(high - prev), abs(low - prev)))
    atr = sum(ranges[:14]) / 14
    for tr in ranges[14:]:
        atr = (atr * 13 + tr) / 14
    return atr


def technicals_for(bars: list[dict] | None, price) -> dict:
    """ATR, averages, Bollinger %B and the covered-call band for one underlying."""
    blank = _null_technicals()
    if not bars or len(bars) < 50 or price in (None, 0):
        return blank
    closes = [bar["close"] for bar in bars]
    atr = _atr14(bars)
    sma20 = _sma(closes, 20)
    sma50 = _sma(closes, 50)
    sd20 = _sd(closes, 20)
    if None in (atr, sma20, sma50, sd20) or sma20 == 0:
        return blank
    price = float(price)
    pct = (price - sma20) / sma20 * 100
    bb = None if sd20 == 0 else (price - (sma20 - 2 * sd20)) / (4 * sd20)
    return {
        "atr14": atr,
        "sma20": sma20,
        "sma50": sma50,
        "bb_pct": bb,
        "pct_vs_sma20": pct,
        "washout": None if bb is None else (bb <= 0.15 and pct <= -10.0),
        "cc_target_band": [round(price + atr, 2), round(price + 1.5 * atr, 2)],
    }


def attach_technicals(quotes: dict, bars_by_symbol: dict) -> None:
    for symbol, quote in quotes.items():
        quote["technicals"] = technicals_for(bars_by_symbol.get(symbol), quote.get("last"))


def attach_headroom(rows: list[dict], quotes: dict) -> None:
    for row in rows:
        if row.get("type") != "C":
            continue
        tech = (quotes.get(row.get("underlying")) or {}).get("technicals") or {}
        atr = tech.get("atr14")
        price = row.get("underlying_last")
        strike = row.get("strike")
        if atr in (None, 0) or price is None or strike is None:
            row["headroom_atr"] = None
        else:
            row["headroom_atr"] = round((float(strike) - float(price)) / float(atr), 2)


def add_roll_targets(src: Sources, options: list[dict], today: date) -> None:
    """Attach "roll_target" to each short put needing a roll, in place.

    One chain lookup per (underlying, strike, expiry, weeks); accounts holding
    the same line share the result. Schwab is tried first and tastytrade if
    Schwab fails; when both fail the reasons land in the target's "error".
    """
    friday = _this_friday(today)
    cache: dict = {}
    for row in options:
        weeks = _needs_target(row, friday)
        if weeks is None:
            continue
        key = (row["underlying"], row["strike"], row["expiry"], weeks)
        if key not in cache:
            cache[key] = _roll_target(src, row, weeks, friday)
        row["roll_target"] = cache[key]


def main() -> int:
    from core.paths import chdir_repo, data_file
    chdir_repo()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("symbols", nargs="*", help="extra tickers")
    ap.add_argument("-f", "--file", action="append", default=[],
                    help="ticker file (repeatable)")
    ap.add_argument("-o", "--out", default=str(data_file("quotes_snapshot.json")),
                    help="output file (default: data/quotes_snapshot.json)")
    ap.add_argument("--stdout", action="store_true", help="print the JSON instead")
    ap.add_argument("-c", "--contract", action="extend", nargs="+", default=[],
                    metavar="UND:YYMMDDCSTRIKE",
                    help="extra option contracts to quote, e.g. KTOS:261211C33")
    ap.add_argument("--source", choices=SOURCE_MODES, default="auto",
                    help="auto (default): Schwab, with tastytrade filling gaps; "
                         "schwab / tastytrade: that broker only for quotes and "
                         "chains")
    ap.add_argument("--positions", default=str(POSITIONS_FILE),
                    help="positions file from lso_position_sync.py "
                         "(default: data/positions.json)")
    ap.add_argument("--live-positions", action="store_true",
                    help="list positions from the brokers instead of the file")
    ap.add_argument("--no-targets", action="store_true",
                    help="skip roll-target quotes for short puts")
    args = ap.parse_args()

    extra = []                      # -c contracts, as position-shaped dicts
    for spec in dict.fromkeys(args.contract):
        sym = _compact_to_occ(spec)
        und, expiry, cp, strike = parse_occ(sym)
        extra.append({"account": "quote", "symbol": sym, "underlying": und,
                      "type": cp, "strike": strike, "expiry": expiry, "qty": 0})

    result = {"as_of": datetime.now(timezone.utc).isoformat(),
              "quotes": {}, "missing": [], "options": []}
    if extra:
        result["contracts"] = []

    src = open_sources(args.source)
    result["source_mode"] = args.source
    if not src.live() and not src.errors:
        print("No creds/tastytrade_creds.txt — --source tastytrade needs it "
              "(see tastytrade_creds.txt.example).", file=sys.stderr)
        return 1

    pos_path = Path(args.positions)
    if not args.live_positions and pos_path.exists():
        try:
            stocks, options, raw = load_book(pos_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"Could not read {pos_path}: {exc}", file=sys.stderr)
            return 1
        held, positions = held_and_shorts(stocks, options)
        result["positions_file"] = str(pos_path)
        if raw.get("as_of"):
            result["positions_as_of"] = raw["as_of"]
    else:
        held, positions = fetch_positions(src)

    # Stocks: explicit tickers, held shares, every option underlying —
    # upper-cased, de-duplicated, first-seen order.
    stocks = list(dict.fromkeys(s.upper() for s in
                                args.symbols + _read_symbols(args.file) +
                                held + [p["underlying"] for p in positions + extra]))
    contracts = list(dict.fromkeys(p["symbol"] for p in positions + extra))
    if not stocks + contracts:
        print("No tickers given and no positions found.", file=sys.stderr)
        return 2 if src.schwab_login_expired and src.tastytrade is None else 1
    quoted = fetch_quotes(src, stocks, contracts)

    for s in stocks:
        if s in quoted:
            result["quotes"][s] = quoted[s]
        else:
            result["missing"].append(s)

    today = date.today()
    for key, rows in (("options", positions), ("contracts", extra)):
        for pos in rows:
            q = quoted.get(pos["symbol"])
            if q is None and pos["symbol"] not in result["missing"]:
                result["missing"].append(pos["symbol"])
            und_last = result["quotes"].get(pos["underlying"], {}).get("last")
            result[key].append(_option_row(pos, q, und_last, today))

    bars, _fetched = load_daily_bars(src.schwab, list(result["quotes"]))
    attach_technicals(result["quotes"], bars)
    attach_headroom(result["options"], result["quotes"])
    if extra:
        attach_headroom(result["contracts"], result["quotes"])

    if not args.no_targets and src.live():
        add_roll_targets(src, result["options"], today)

    if src.errors:
        result["source_errors"] = {n: "; ".join(m) for n, m in src.errors.items()}

    text = json.dumps(result, indent=1)
    if args.stdout:
        print(text)
    else:
        from core.paths import prepare
        out = prepare(args.out)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(text)
        os.replace(tmp, out)
        accts = sorted({o["account"] for o in result["options"]})
        print(f"Wrote {args.out}: {len(result['quotes'])} stocks, "
              f"{len(result['options'])} short options ({', '.join(accts) or 'none'})"
              + (f", {len(result['contracts'])} extra contracts" if extra else "")
              + (f", MISSING {len(result['missing'])}" if result["missing"] else "")
              + "".join(f", {n.upper()} FAILED" for n in src.errors),
              file=sys.stderr)
    if not quoted:                  # nothing priced from either source
        return 2 if src.schwab_login_expired else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
