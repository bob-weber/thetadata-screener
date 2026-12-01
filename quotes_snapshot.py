#!/usr/bin/env python3
"""Dump stock quotes and open short options as JSON — for roll checks
and the morning brief.

Two sources, Schwab and tastytrade, either of which can fail without stopping
the run. Schwab uses the same cached token as the screener
(``core.schwab_client``) and never prompts for login; tastytrade is used when
tastytrade_creds.txt exists (``core.tastytrade_client``). Open positions come
from every account both can see, so there is no position list to maintain:

    <venv python> quotes_snapshot.py                      # → quotes_snapshot.json
    <venv python> quotes_snapshot.py MU UPST VST          # plus extra tickers
    <venv python> quotes_snapshot.py --stdout             # print instead of writing
    <venv python> quotes_snapshot.py -c KTOS:261211C33 KTOS:261218C34
                                                          # plus extra option contracts

Output goes to quotes_snapshot.json in the repo folder (overwritten each run;
-o picks another path). Attach that file to the chat.

<venv python> is gui-env/bin/python on Linux, venv\\Scripts\\python on Windows.

"quotes" holds every ticker given, every held stock, and every option's
underlying. "options" holds each SHORT option (long options such as LEAPs are
skipped) with intrinsic and time value:
put intrinsic = max(0, strike - underlying last), call = max(0, last - strike),
time_value = mark - intrinsic (not clamped; can dip below 0 on deep ITM lines).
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
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))       # main() also chdirs here; importing doesn't

from core.schwab_client import get_client, is_auth_error, quotes  # noqa: E402
from core import tastytrade_client  # noqa: E402

BATCH = 250                         # same batch size the price screen uses

# Account names by the last 3 digits of the account number, as schwab.com
# shows them ("...576"). Unlisted accounts are reported as "...NNN".
ACCOUNT_NAMES = {"576": "IRA", "060": "LSO", "463": "Michelle LSO", "891": "Stocks"}
# tastytrade accounts are labelled "TT <nickname>" from the nickname set on
# tastytrade ("TT ...NNN" without one) — the prefix keeps a tastytrade "LSO"
# apart from the Schwab one. They sort after the Schwab accounts.
ACCOUNT_ORDER = list(ACCOUNT_NAMES.values())


def _read_symbols(paths: list[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        for line in Path(p).read_text().splitlines():
            out.extend(line.split("#", 1)[0].replace(",", " ").split())
    return out


def _ms_to_iso(ms) -> str | None:
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def _python_cmd() -> str:
    """This interpreter as a command that pastes cleanly into the user's shell.

    Relative to the repo root when the venv lives inside it (venv\\Scripts\\
    python.exe on Windows, gui-env/bin/python on Linux). A path with spaces is
    quoted, and on Windows prefixed with PowerShell's '&' call operator —
    without it PowerShell parses a quoted path as a string, not a command.
    """
    exe = Path(sys.executable)
    try:
        cmd = str(exe.relative_to(ROOT))
    except ValueError:
        cmd = str(exe)
    if " " in cmd:
        cmd = f'& "{cmd}"' if os.name == "nt" else f'"{cmd}"'
    return cmd


def _slim_schwab(entry: dict) -> dict:
    """Keep the fields a roll check / brief actually uses."""
    q = entry.get("quote", {})
    return {
        "source":        "schwab",
        "last":          q.get("lastPrice"),               # incl. extended hours
        "regular_last":  q.get("regularMarketLastPrice"),  # regular session only
        "bid":           q.get("bidPrice"),
        "ask":           q.get("askPrice"),
        "mark":          q.get("mark"),
        "prev_close":    q.get("closePrice"),
        "change_pct":    q.get("netPercentChange"),
        "high_52w":      q.get("52WeekHigh"),
        "low_52w":       q.get("52WeekLow"),
        "volume":        q.get("totalVolume"),
        "quote_time":    _ms_to_iso(q.get("quoteTime")),
    }


def _num(x):
    try:
        return None if x in (None, "") else float(x)
    except (TypeError, ValueError):
        return None


def _slim_tasty(it: dict) -> dict:
    """A tastytrade /market-data/by-type item in _slim_schwab's shape.
    Its prices arrive as strings; change_pct is computed, as Schwab's is,
    from last against the previous close."""
    last, prev, vol = _num(it.get("last")), _num(it.get("prev-close")), _num(it.get("volume"))
    return {
        "source":        "tastytrade",
        "last":          last,                       # incl. extended hours
        "regular_last":  _num(it.get("last-mkt")),   # regular session only
        "bid":           _num(it.get("bid")),
        "ask":           _num(it.get("ask")),
        "mark":          _num(it.get("mark")),
        "prev_close":    prev,
        "change_pct":    round((last - prev) / prev * 100, 4) if last is not None and prev else None,
        "high_52w":      _num(it.get("year-high-price")),
        "low_52w":       _num(it.get("year-low-price")),
        "volume":        int(vol) if vol is not None else None,
        "quote_time":    it.get("updated-at"),
    }


# ── Data sources ───────────────────────────────────────────────────────────────

class Sources:
    """The two brokers, either of which may be missing or fail mid-run.

    ``schwab`` / ``tastytrade`` hold a client, or None once that source is
    unusable. ``fail()`` records why under ``errors[name]`` (written to the
    output as "source_errors") and drops the client only on an auth failure —
    a 503 on one chain call shouldn't stop the next one from trying.
    """

    NAMES = ("schwab", "tastytrade")

    def __init__(self, schwab=None, tastytrade=None):
        self.schwab, self.tastytrade = schwab, tastytrade
        self.errors: dict[str, list[str]] = {}
        self.schwab_login_expired = False
        self._chains: dict = {}             # tastytrade nested chains per underlying

    def live(self):
        return [(n, getattr(self, n)) for n in self.NAMES if getattr(self, n) is not None]

    def fail(self, name: str, stage: str, exc: Exception) -> None:
        if name == "schwab":
            auth = is_auth_error(exc) or "No Schwab token" in str(exc)
        else:
            auth = isinstance(exc, tastytrade_client.TastyAuthError)
        if auth and name == "schwab":
            self.schwab_login_expired = True
            msg = (f"login expired — from {ROOT} run: "
                   f"{_python_cmd()} -m core.schwab_client login")
        elif auth:
            msg = str(exc)                  # already says to make a new grant
        else:
            msg = f"{stage}: {str(exc)[:200]}"
        if stage == "login":
            auth = True                     # no client to keep
        msgs = self.errors.setdefault(name, [])
        if msg not in msgs:
            msgs.append(msg)
            print(f"{name} failed — {msg}", file=sys.stderr)
        if auth:
            setattr(self, name, None)

    def tasty_chain(self, underlying: str) -> list[dict]:
        if underlying not in self._chains:
            self._chains[underlying] = self.tastytrade.option_chain(underlying)
        return self._chains[underlying]


def fetch_quotes(src: Sources, stocks: list[str], contracts: list[str]) -> dict:
    """{symbol: slim quote} from Schwab first, then tastytrade for whatever
    Schwab didn't return — all of it, when Schwab is down."""
    out: dict = {}
    if src.schwab is not None:
        wanted = stocks + contracts
        try:
            for i in range(0, len(wanted), BATCH):
                raw = quotes(src.schwab, wanted[i:i + BATCH])
                out.update({s: _slim_schwab(e) for s, e in raw.items()
                            if s in wanted and "quote" in e})
        except Exception as exc:
            src.fail("schwab", "quotes", exc)
    rest_s = [s for s in stocks if s not in out]
    rest_c = [c for c in contracts if c not in out]
    if (rest_s or rest_c) and src.tastytrade is not None:
        try:
            raw = src.tastytrade.quotes(equities=rest_s, options=rest_c)
            out.update({s: _slim_tasty(it) for s, it in raw.items()
                        if s in rest_s or s in rest_c})
        except Exception as exc:
            src.fail("tastytrade", "quotes", exc)
    return out


# ── Positions (Accounts API) ───────────────────────────────────────────────────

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


def _parse_occ(sym: str) -> tuple[str, date, str, float]:
    """'ASTS  261120P00027000' → ('ASTS', 2026-11-20, 'P', 27.0)."""
    return (sym[:6].strip(),
            datetime.strptime(sym[6:12], "%y%m%d").date(),
            sym[12],
            int(sym[13:]) / 1000)


def _fetch_positions(client) -> tuple[list[str], list[dict]]:
    """Held stock tickers and short option positions across every account."""
    resp = client.get_accounts(fields=[client.Account.Fields.POSITIONS])
    resp.raise_for_status()
    stocks: list[str] = []
    options: list[dict] = []
    for acct in resp.json():
        sa = acct.get("securitiesAccount", {})
        num = str(sa.get("accountNumber", ""))
        name = ACCOUNT_NAMES.get(num[-3:], f"...{num[-3:]}")
        for p in sa.get("positions", []):
            inst = p.get("instrument", {})
            kind = inst.get("assetType")
            if kind in ("EQUITY", "COLLECTIVE_INVESTMENT") and p.get("longQuantity", 0) > 0:
                stocks.append(inst["symbol"])
            elif kind == "OPTION" and p.get("shortQuantity", 0) > 0:
                sym = inst["symbol"]
                und, expiry, cp, strike = _parse_occ(sym)
                options.append({
                    "account": name, "symbol": sym,
                    "underlying": inst.get("underlyingSymbol") or und,
                    "type": cp, "strike": strike, "expiry": expiry,
                    "qty": -int(p["shortQuantity"]),
                })
    _sort_options(options)
    return stocks, options


def _sort_options(options: list[dict]) -> None:
    rank = {n: i for i, n in enumerate(ACCOUNT_ORDER)}
    options.sort(key=lambda o: (rank.get(o["account"], 99), o["account"],
                                o["expiry"], o["underlying"], o["strike"]))


def _fetch_tasty_positions(tc) -> tuple[list[str], list[dict]]:
    """Held stock tickers and short equity-option positions in every tastytrade
    account, in the same shape as _fetch_positions. Futures, futures options
    and crypto are skipped — Schwab can't quote them."""
    stocks: list[str] = []
    options: list[dict] = []
    for acct in tc.accounts():
        num = acct["number"]
        name = f"TT {acct['nickname'] or '...' + num[-3:]}"
        for p in tc.positions(num):
            kind = p.get("instrument-type")
            qty = abs(float(p.get("quantity") or 0))
            direction = p.get("quantity-direction")
            if not qty:
                continue
            if kind == "Equity" and direction == "Long":
                stocks.append(p["symbol"])
            elif kind == "Equity Option" and direction == "Short":
                sym = tastytrade_client.occ_symbol(p.get("symbol", ""))
                if sym is None:
                    continue
                und, expiry, cp, strike = _parse_occ(sym)
                options.append({
                    "account": name, "symbol": sym,
                    "underlying": p.get("underlying-symbol") or und,
                    "type": cp, "strike": strike, "expiry": expiry,
                    "qty": -int(qty),
                })
    return stocks, options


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


def _fetch_put(client, underlying: str, strike: float, earliest: date):
    """Earliest listed put at this strike expiring on/after `earliest` (≤ 1 wk later)."""
    resp = client.get_option_chain(
        underlying,
        contract_type=client.Options.ContractType.PUT,
        strike=strike,
        from_date=earliest,
        to_date=earliest + timedelta(days=8))     # band Thursday → next Friday
    resp.raise_for_status()
    best = None
    for key, strikes in resp.json().get("putExpDateMap", {}).items():
        exp = date.fromisoformat(key.split(":")[0])
        for k, contracts in strikes.items():
            if abs(float(k) - strike) < 1e-6 and contracts and exp >= earliest:
                if best is None or exp < best[0]:
                    best = (exp, contracts[0])
    return best


def _fetch_put_tasty(src: Sources, underlying: str, strike: float, earliest: date):
    """_fetch_put from tastytrade: the chain listing picks the contract, then
    one quote call prices it. Same window: on/after `earliest`, ≤ 8 days later."""
    best = None
    for item in src.tasty_chain(underlying):
        if item.get("option-chain-type", "Standard") != "Standard":
            continue                        # adjusted chains after corporate actions
        for e in item.get("expirations", []):
            exp = date.fromisoformat(e["expiration-date"])
            if not earliest <= exp <= earliest + timedelta(days=8):
                continue
            for k in e.get("strikes", []):
                if k.get("put") and abs(float(k["strike-price"]) - strike) < 1e-6:
                    if best is None or exp < best[0]:
                        best = (exp, k["put"])
    if best is None:
        return None
    exp, sym = best
    q = _slim_tasty(src.tastytrade.quotes(options=[sym]).get(sym, {}))
    return exp, {"symbol": sym, "bid": q["bid"], "ask": q["ask"], "mark": q["mark"]}


def _roll_target(src: Sources, row: dict, weeks: int, friday: date) -> dict:
    target_date = friday + timedelta(weeks=weeks)
    earliest = target_date - timedelta(days=1)            # holiday Thursday
    errors: list[str] = []
    for name, client in src.live():
        try:
            if name == "schwab":
                found = _fetch_put(client, row["underlying"], row["strike"], earliest)
            else:
                found = _fetch_put_tasty(src, row["underlying"], row["strike"], earliest)
            source = name
            break
        except Exception as exc:
            if name == "schwab" and is_auth_error(exc):
                src.fail(name, "roll targets", exc)
            elif isinstance(exc, tastytrade_client.TastyAuthError):
                src.fail(name, "roll targets", exc)
            errors.append(f"{name}: {str(exc)[:200]}")
    else:
        return {"error": "; ".join(errors) or "no quote source available"}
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
    os.chdir(ROOT)                  # creds/token paths are repo-relative
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("symbols", nargs="*", help="extra tickers")
    ap.add_argument("-f", "--file", action="append", default=[],
                    help="ticker file (repeatable)")
    ap.add_argument("-o", "--out", default=str(ROOT / "quotes_snapshot.json"),
                    help="output file (default: quotes_snapshot.json in the repo folder)")
    ap.add_argument("--stdout", action="store_true", help="print the JSON instead")
    ap.add_argument("-c", "--contract", action="extend", nargs="+", default=[],
                    metavar="UND:YYMMDDCSTRIKE",
                    help="extra option contracts to quote, e.g. KTOS:261211C33")
    ap.add_argument("--no-targets", action="store_true",
                    help="skip roll-target quotes for short puts")
    args = ap.parse_args()

    extra = []                      # -c contracts, as position-shaped dicts
    for spec in dict.fromkeys(args.contract):
        sym = _compact_to_occ(spec)
        und, expiry, cp, strike = _parse_occ(sym)
        extra.append({"account": "quote", "symbol": sym, "underlying": und,
                      "type": cp, "strike": strike, "expiry": expiry, "qty": 0})

    result = {"as_of": datetime.now(timezone.utc).isoformat(),
              "quotes": {}, "missing": [], "options": []}
    if extra:
        result["contracts"] = []

    # Either source may be absent or fail; each failure is noted and the run
    # carries on with whatever the other one can supply.
    src = Sources()
    try:
        src.schwab = get_client(interactive=False)
    except Exception as exc:
        src.fail("schwab", "login", exc)
    if tastytrade_client.TASTY_CREDS_FILE.exists():
        try:
            src.tastytrade = tastytrade_client.get_client()
        except Exception as exc:
            src.fail("tastytrade", "login", exc)

    held: list[str] = []
    positions: list[dict] = []
    for name, fetch in (("schwab", _fetch_positions),
                        ("tastytrade", _fetch_tasty_positions)):
        client = getattr(src, name)
        if client is None:
            continue
        try:
            h, p = fetch(client)
            held += h
            positions += p
        except Exception as exc:
            src.fail(name, "positions", exc)
    _sort_options(positions)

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

    if not args.no_targets and src.live():
        add_roll_targets(src, result["options"], today)

    if src.errors:
        result["source_errors"] = {n: "; ".join(m) for n, m in src.errors.items()}

    text = json.dumps(result, indent=1)
    if args.stdout:
        print(text)
    else:
        tmp = f"{args.out}.tmp"
        Path(tmp).write_text(text)
        os.replace(tmp, args.out)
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
