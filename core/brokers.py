"""Broker access for any tool: Schwab, tastytrade, or both.

The per-broker clients (``core.schwab_client``, ``core.tastytrade_client``)
each talk to one API. This module sits on top of them so a tool can ask for
quotes, positions or an option contract without caring which broker answers,
and keep running when one of them is down:

    src = open_sources("auto")            # or "schwab" / "tastytrade"
    held, positions = fetch_positions(src)
    stocks, options = fetch_book(src)     # current book for positions.json
    quoted = fetch_quotes(src, ["MU"], [occ_symbol])
    source, found = find_put(src, "MU", 690.0, earliest_date)
    src.errors                            # {"schwab": ["login expired — ..."]}

``Sources`` holds one client per broker, or None when that broker is absent or
has failed its login. "auto" asks Schwab first and tastytrade for whatever
Schwab can't supply; "schwab" / "tastytrade" never touch the other broker, so
a run shows exactly what that one broker covers. Every quote is tagged with its
``source``. Only an auth failure drops a broker for the rest of the run — a
503 on one call shouldn't stop the next one from trying.

Quotes, positions and option contracts come back in one shape whichever broker
supplied them (see ``slim_schwab`` / ``slim_tasty`` and the position dicts).
Symbols are OCC (``ASTS  261120P00027000``), which both brokers use.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from core import schwab_client, tastytrade_client
from core.paths import REPO_ROOT, data_file
SCHWAB_QUOTE_BATCH = 250            # same batch size the price screen uses
SOURCE_MODES = ("auto", "schwab", "tastytrade")
POSITIONS_FILE = data_file("positions.json")

# Schwab account names by the last 3 digits of the account number, as
# schwab.com shows them ("...576"). Unlisted accounts are reported as "...NNN".
ACCOUNT_NAMES = {"576": "IRA", "060": "LSO", "463": "Michelle LSO", "891": "Stocks"}
# tastytrade accounts are labelled "TT <nickname>" from the nickname set on
# tastytrade ("TT ...NNN" without one) — the prefix keeps a tastytrade "LSO"
# apart from the Schwab one. They sort after the Schwab accounts.
ACCOUNT_ORDER = list(ACCOUNT_NAMES.values())


class BrokerError(RuntimeError):
    """No broker could answer; the message lists each one's reason."""


def python_cmd() -> str:
    """This interpreter as a command that pastes cleanly into the user's shell.

    Relative to the repo root when the venv lives inside it (venv\\Scripts\\
    python.exe on Windows, gui-env/bin/python on Linux). A path with spaces is
    quoted, and on Windows prefixed with PowerShell's '&' call operator —
    without it PowerShell parses a quoted path as a string, not a command.
    """
    exe = Path(sys.executable)
    try:
        cmd = str(exe.relative_to(REPO_ROOT))
    except ValueError:
        cmd = str(exe)
    if " " in cmd:
        cmd = f'& "{cmd}"' if os.name == "nt" else f'"{cmd}"'
    return cmd


# ── Sources ────────────────────────────────────────────────────────────────────

class Sources:
    """The two brokers, either of which may be missing or fail mid-run.

    ``schwab`` / ``tastytrade`` hold a client, or None once that source is
    unusable. ``fail()`` records why under ``errors[name]`` and drops the client
    only on an auth failure (or a failed login, where there is no client).
    """

    NAMES = ("schwab", "tastytrade")

    def __init__(self, schwab=None, tastytrade=None):
        self.schwab, self.tastytrade = schwab, tastytrade
        self.errors: dict[str, list[str]] = {}
        self.schwab_login_expired = False
        self.failures = 0                   # every fail() call, repeats included
        self.on_error = None                # callable(str); stderr when None
        self._chains: dict = {}             # tastytrade nested chains per underlying

    def live(self):
        return [(n, getattr(self, n)) for n in self.NAMES if getattr(self, n) is not None]

    def fail(self, name: str, stage: str, exc: Exception) -> None:
        self.failures += 1
        if name == "schwab":
            auth = schwab_client.is_auth_error(exc) or "No Schwab token" in str(exc)
        else:
            auth = isinstance(exc, tastytrade_client.TastyAuthError)
        if auth and name == "schwab":
            self.schwab_login_expired = True
            msg = (f"login expired — from {REPO_ROOT} run: "
                   f"{python_cmd()} -m core.schwab_client login")
        elif auth:
            msg = str(exc)                  # already says to make a new grant
        else:
            msg = f"{stage}: {str(exc)[:200]}"
        if stage == "login":
            auth = True                     # no client to keep
        msgs = self.errors.setdefault(name, [])
        if msg not in msgs:
            msgs.append(msg)
            line = f"{name} failed — {msg}"
            if self.on_error:
                self.on_error(line)
            else:
                print(line, file=sys.stderr)
        if auth:
            setattr(self, name, None)

    def tasty_chain(self, underlying: str) -> list[dict]:
        if underlying not in self._chains:
            self._chains[underlying] = self.tastytrade.option_chain(underlying)
        return self._chains[underlying]


def open_sources(mode: str = "auto", schwab_login=None, tasty_login=None) -> Sources:
    """Log in to the brokers `mode` allows. "auto" uses both (tastytrade only
    when creds/tastytrade_creds.txt exists); "schwab" / "tastytrade" never touch the
    other broker at all. Never prompts: a failed login is noted in src.errors
    and leaves that client None. Creds paths are relative to the working
    directory, so call this from the repo root."""
    if mode not in SOURCE_MODES:
        raise ValueError(f"source mode {mode!r}: use one of {', '.join(SOURCE_MODES)}")
    schwab_login = schwab_login or (lambda: schwab_client.get_client(interactive=False))
    tasty_login = tasty_login or tastytrade_client.get_client
    src = Sources()
    if mode in ("auto", "schwab"):
        try:
            src.schwab = schwab_login()
        except Exception as exc:
            src.fail("schwab", "login", exc)
    if mode in ("auto", "tastytrade") and tastytrade_client.TASTY_CREDS_FILE.exists():
        try:
            src.tastytrade = tasty_login()
        except Exception as exc:
            src.fail("tastytrade", "login", exc)
    return src


# ── Quotes ─────────────────────────────────────────────────────────────────────

def _ms_to_iso(ms) -> str | None:
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def _num(x):
    try:
        return None if x in (None, "") else float(x)
    except (TypeError, ValueError):
        return None


def slim_schwab(entry: dict) -> dict:
    """A Schwab quote entry reduced to the common quote shape."""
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


def slim_tasty(it: dict) -> dict:
    """A tastytrade /market-data/by-type item in slim_schwab's shape.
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


def fetch_quotes(src: Sources, stocks: list[str], contracts: list[str]) -> dict:
    """{symbol: slim quote} from Schwab first, then tastytrade for whatever
    Schwab didn't return — all of it, when Schwab is down. Symbols neither
    broker priced are simply absent."""
    out: dict = {}
    if src.schwab is not None:
        wanted = stocks + contracts
        try:
            for i in range(0, len(wanted), SCHWAB_QUOTE_BATCH):
                raw = schwab_client.quotes(src.schwab, wanted[i:i + SCHWAB_QUOTE_BATCH])
                out.update({s: slim_schwab(e) for s, e in raw.items()
                            if s in wanted and "quote" in e})
        except Exception as exc:
            src.fail("schwab", "quotes", exc)
    rest_s = [s for s in stocks if s not in out]
    rest_c = [c for c in contracts if c not in out]
    if (rest_s or rest_c) and src.tastytrade is not None:
        try:
            raw = src.tastytrade.quotes(equities=rest_s, options=rest_c)
            out.update({s: slim_tasty(it) for s, it in raw.items()
                        if s in rest_s or s in rest_c})
        except Exception as exc:
            src.fail("tastytrade", "quotes", exc)
    return out


# ── Positions ──────────────────────────────────────────────────────────────────
# A position dict: {"account", "symbol" (OCC), "underlying", "type" ("P"/"C"),
# "strike", "expiry" (date), "qty" (negative = short)}.

def parse_occ(sym: str) -> tuple[str, date, str, float]:
    """'ASTS  261120P00027000' → ('ASTS', 2026-11-20, 'P', 27.0)."""
    return (sym[:6].strip(),
            datetime.strptime(sym[6:12], "%y%m%d").date(),
            sym[12],
            int(sym[13:]) / 1000)


def sort_positions(options: list[dict]) -> None:
    rank = {n: i for i, n in enumerate(ACCOUNT_ORDER)}
    options.sort(key=lambda o: (rank.get(o["account"], 99), o["account"],
                                o["expiry"], o["underlying"], o["strike"]))


def sort_stocks(stocks: list[dict]) -> None:
    rank = {n: i for i, n in enumerate(ACCOUNT_ORDER)}
    stocks.sort(key=lambda s: (rank.get(s["account"], 99), s["account"],
                               s["symbol"]))


def _option_row(account: str, sym: str, underlying: str, qty: int,
                source: str) -> dict:
    und, expiry, cp, strike = parse_occ(sym)
    return {
        "account": account, "symbol": sym,
        "underlying": underlying or und,
        "type": cp, "strike": strike, "expiry": expiry,
        "qty": qty, "source": source,
    }


def fetch_schwab_book(client) -> tuple[list[dict], list[dict]]:
    """Current stock and equity-option positions across every Schwab account."""
    resp = client.get_accounts(fields=[client.Account.Fields.POSITIONS])
    resp.raise_for_status()
    stocks: list[dict] = []
    options: list[dict] = []
    for acct in resp.json():
        sa = acct.get("securitiesAccount", {})
        num = str(sa.get("accountNumber", ""))
        name = ACCOUNT_NAMES.get(num[-3:], f"...{num[-3:]}")
        for p in sa.get("positions", []):
            inst = p.get("instrument", {})
            kind = inst.get("assetType")
            if kind in ("EQUITY", "COLLECTIVE_INVESTMENT"):
                shares = float(p.get("longQuantity") or 0) - float(
                    p.get("shortQuantity") or 0)
                if abs(shares) < 1e-9:
                    continue
                stocks.append({
                    "account": name, "symbol": inst["symbol"],
                    "shares": shares, "source": "schwab",
                })
            elif kind == "OPTION":
                qty = int(p.get("longQuantity") or 0) - int(
                    p.get("shortQuantity") or 0)
                if not qty:
                    continue
                options.append(_option_row(
                    name, inst["symbol"], inst.get("underlyingSymbol") or "",
                    qty, "schwab"))
    return stocks, options


def fetch_tasty_book(tc) -> tuple[list[dict], list[dict]]:
    """Current stock and equity-option positions in every open tastytrade
    account. Futures, futures options and crypto are skipped."""
    stocks: list[dict] = []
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
            signed = qty if direction == "Long" else -qty
            if kind == "Equity":
                stocks.append({
                    "account": name, "symbol": p["symbol"],
                    "shares": signed, "source": "tastytrade",
                })
            elif kind == "Equity Option":
                sym = tastytrade_client.occ_symbol(p.get("symbol", ""))
                if sym is None:
                    continue
                options.append(_option_row(
                    name, sym, p.get("underlying-symbol") or "",
                    int(signed), "tastytrade"))
    return stocks, options


def fetch_schwab_positions(client) -> tuple[list[str], list[dict]]:
    """Held stock tickers and short option positions across every Schwab account."""
    stocks, options = fetch_schwab_book(client)
    shorts = [o for o in options if o["qty"] < 0]
    sort_positions(shorts)
    return [s["symbol"] for s in stocks if s["shares"] > 0], shorts


def fetch_tasty_positions(tc) -> tuple[list[str], list[dict]]:
    """Held stock tickers and short equity-option positions in every open
    tastytrade account. Futures, futures options and crypto are skipped."""
    stocks, options = fetch_tasty_book(tc)
    return ([s["symbol"] for s in stocks if s["shares"] > 0],
            [o for o in options if o["qty"] < 0])


def fetch_book(src: Sources) -> tuple[list[dict], list[dict]]:
    """Current stocks and options from every live broker, Schwab accounts
    first. A broker that fails is noted in src.errors and skipped."""
    stocks: list[dict] = []
    options: list[dict] = []
    for name, fetch in (("schwab", fetch_schwab_book),
                        ("tastytrade", fetch_tasty_book)):
        client = getattr(src, name)
        if client is None:
            continue
        try:
            s, o = fetch(client)
            stocks += s
            options += o
        except Exception as exc:
            src.fail(name, "positions", exc)
    sort_stocks(stocks)
    sort_positions(options)
    return stocks, options


def fetch_positions(src: Sources) -> tuple[list[str], list[dict]]:
    """Held stocks and short options from every live broker, sorted Schwab
    accounts first. A broker that fails is noted in src.errors and skipped."""
    stocks, options = fetch_book(src)
    held = [s["symbol"] for s in stocks if s["shares"] > 0]
    shorts = [o for o in options if o["qty"] < 0]
    return held, shorts


def book_payload(stocks: list[dict], options: list[dict], *,
                 source_mode: str, errors: dict | None = None) -> dict:
    """JSON-ready positions.json body. Option expiries become ISO dates."""
    out = {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "source_mode": source_mode,
        "stocks": stocks,
        "options": [
            {**o, "expiry": o["expiry"].isoformat()
             if hasattr(o["expiry"], "isoformat") else o["expiry"]}
            for o in options
        ],
    }
    if errors:
        out["source_errors"] = {n: "; ".join(m) if isinstance(m, list) else m
                                for n, m in errors.items()}
    return out


def load_book(path: Path | str) -> tuple[list[dict], list[dict], dict]:
    """Read positions.json → (stocks, options with expiry as date, raw dict)."""
    data = json.loads(Path(path).read_text())
    stocks = list(data.get("stocks") or [])
    options = []
    for o in data.get("options") or []:
        row = dict(o)
        exp = row.get("expiry")
        if isinstance(exp, str):
            row["expiry"] = date.fromisoformat(exp)
        options.append(row)
    return stocks, options, data


def held_and_shorts(stocks: list[dict], options: list[dict]
                    ) -> tuple[list[str], list[dict]]:
    """Watch-list tickers' held stocks, plus short options for a roll check."""
    held = [s["symbol"] for s in stocks if float(s.get("shares") or 0) > 0]
    shorts = [o for o in options if int(o.get("qty") or 0) < 0]
    return held, shorts


# ── Option contracts ───────────────────────────────────────────────────────────
# find_put returns (expiry, {"symbol", "bid", "ask", "mark"}), or None when no
# put at that strike is listed in the window.

def find_put_schwab(client, underlying: str, strike: float, earliest: date):
    """Earliest listed put at this strike expiring on/after `earliest` (≤ 8 days later)."""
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


def find_put_tasty(src: Sources, underlying: str, strike: float, earliest: date):
    """find_put_schwab from tastytrade: the chain listing picks the contract,
    then one quote call prices it. Same window."""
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
    q = slim_tasty(src.tastytrade.quotes(options=[sym]).get(sym, {}))
    return exp, {"symbol": sym, "bid": q["bid"], "ask": q["ask"], "mark": q["mark"]}


def find_put(src: Sources, underlying: str, strike: float, earliest: date):
    """(source, found) from the first live broker that answers — found is
    (expiry, contract) or None if nothing is listed. A broker whose call fails
    is skipped (and dropped, on an auth failure); BrokerError if none answer."""
    errors: list[str] = []
    for name, client in src.live():
        try:
            if name == "schwab":
                return name, find_put_schwab(client, underlying, strike, earliest)
            return name, find_put_tasty(src, underlying, strike, earliest)
        except Exception as exc:
            if (name == "schwab" and schwab_client.is_auth_error(exc)) or \
                    isinstance(exc, tastytrade_client.TastyAuthError):
                src.fail(name, "option chain", exc)
            errors.append(f"{name}: {str(exc)[:200]}")
    raise BrokerError("; ".join(errors) or "no quote source available")


# ── Option chains (whole chains, for scanning) ─────────────────────────────────
# {expiry: [row, ...]}, each row {strike, bid, ask, delta, iv (annualized %),
# open_interest} — the same from either broker. Adjusted (non-standard)
# contracts are left out: their premium buys a different deliverable.

def option_chain_rows_schwab(client, symbol: str, right: str, to_date: date) -> dict:
    """Every standard contract of one right through ``to_date``, one Schwab call.
    {} for a no-chain answer; HTTP errors propagate (the caller's rate limiter
    needs to see 429/403). from_date is never passed — Schwab 400s when it
    equals today; the caller filters the near end."""
    ct = (client.Options.ContractType.PUT if right == "P"
          else client.Options.ContractType.CALL)
    data = schwab_client.option_chain(client, symbol, contract_type=ct, to_date=to_date)
    if data.get("status") != "SUCCESS":
        return {}
    out: dict = {}
    for exp_key, strikes in data.get("putExpDateMap" if right == "P" else "callExpDateMap",
                                     {}).items():
        try:                                # keys look like "2026-06-26:1"
            exp = date.fromisoformat(exp_key.split(":")[0])
        except ValueError:
            continue
        rows = [{"strike": c.get("strikePrice"), "bid": c.get("bid"), "ask": c.get("ask"),
                 "delta": c.get("delta"), "iv": c.get("volatility"),
                 "open_interest": c.get("openInterest")}
                for contracts in strikes.values() for c in contracts
                if not c.get("nonStandard")]
        if rows:
            out[exp] = rows
    return out


# Strikes priced on a tastytrade chain, as a multiple of the stock price. Its
# chain listing has no prices, so each contract costs a slot in a 100-symbol
# quote call; this keeps the OTM side a seller looks at plus the near-ATM
# strikes the IV reading needs, and skips deep ITM and far-OTM wings.
TASTY_STRIKE_BAND = {"P": (0.40, 1.15), "C": (0.85, 2.50)}


def option_chain_rows_tasty(src: Sources, symbol: str, right: str, to_date: date,
                            price: float | None = None, today: date | None = None) -> dict:
    """option_chain_rows_schwab from tastytrade: the nested chain lists the
    contracts, then quote calls (100 per call) price them — bid/ask, delta,
    IV and open interest all ride in the quote. With ``price``, only strikes in
    TASTY_STRIKE_BAND are priced. IV arrives as a fraction; it is returned as
    a percent, like Schwab's."""
    today = today or date.today()
    lo, hi = TASTY_STRIKE_BAND[right]
    side = "put" if right == "P" else "call"
    wanted: dict[str, tuple[date, float]] = {}
    for item in src.tastytrade.option_chain(symbol):
        if item.get("option-chain-type", "Standard") != "Standard":
            continue
        for e in item.get("expirations", []):
            exp = date.fromisoformat(e["expiration-date"])
            if not today <= exp <= to_date:
                continue
            for k in e.get("strikes", []):
                strike = _num(k.get("strike-price"))
                if strike is None or not k.get(side):
                    continue
                if price and not lo * price <= strike <= hi * price:
                    continue
                wanted[k[side]] = (exp, strike)
    if not wanted:
        return {}
    quoted = src.tastytrade.quotes(options=list(wanted))
    out: dict = {}
    for sym, (exp, strike) in wanted.items():
        q = quoted.get(sym)
        if q is None:
            continue
        iv = _num(q.get("volatility"))
        oi = q.get("open-interest")
        out.setdefault(exp, []).append({
            "strike": strike, "bid": _num(q.get("bid")), "ask": _num(q.get("ask")),
            "delta": _num(q.get("delta")),
            "iv": round(iv * 100, 4) if iv is not None else None,
            "open_interest": int(oi) if _num(oi) is not None else None,
        })
    return out


# ── Instrument type (universe building) ────────────────────────────────────────

# The security part of a tastytrade description follows its last " - ":
# "Armada Acquisition Corp. III - Warrant", "… - Units". That's the broker
# reporting the type, not a guess from the ticker string. "Units" must *start*
# the security part: a partnership's shares are "Common Units Representing
# Limited Partnership Interests" (PAA, ARLP) or "Depositary Units …" (IEP) —
# stock to wheel, not SPAC units. The others can sit anywhere: "Tranche 1
# Warrants" (CORZW), "Contingent Value Rights" (GENVR), "Depositary Shares,
# each … Series A Preferred".
_TASTY_TYPE_WORDS = [("warrant", re.compile(r"\bwarrants?\b", re.I)),
                     ("unit", re.compile(r"^units?\b", re.I)),
                     ("rights", re.compile(r"\brights?\b", re.I)),
                     ("preferred", re.compile(r"\bpreferred\b", re.I))]


def tasty_reject_kind(item: dict) -> str | None:
    """None if a tastytrade equity instrument is worth scanning, else why not —
    the counterpart of the screener's Schwab ``_quote_reject_kind``.

    No ``option-tick-sizes`` means options aren't permitted, so it is
    "not-optionable". Its presence is weaker than Schwab's ``optionable``: some
    names carry tick sizes with no listed chain (ABTS), and get through to find
    an empty chain in the options pass."""
    if not item.get("active", True):
        return "inactive"
    desc = item.get("description") or ""
    security = desc.rsplit(" - ", 1)[-1].strip() if " - " in desc else ""
    for kind, pattern in _TASTY_TYPE_WORDS:
        if pattern.search(security):
            return kind
    if not item.get("option-tick-sizes"):
        return "not-optionable"
    return None


def errors_text(src: Sources) -> str:
    """'schwab: …; tastytrade: …' for a message, or '' if nothing failed."""
    return "; ".join(f"{n}: {'; '.join(m)}" for n, m in src.errors.items())
