"""Convert tastytrade transactions / positions into the portfolio event model.

The Positions and Gains tabs already reconstruct wheels and P&L from TOS Cash
Balance events. tastytrade's ledger (API or History → Transactions CSV) carries
the same facts — opens/closes, expirations, assignments, deposits — under
different field names. This module maps them into that shared shape so a sync
merges like a statement import.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from core import tastytrade_client as tt

# Match brokers.fetch_tasty_positions: "TT <nickname>" keeps a tastytrade LSO
# apart from Schwab's account of the same name.
_TT_PREFIX = "TT "


def account_label(number: str, nickname: str = "") -> str:
    nick = (nickname or "").strip()
    return f"{_TT_PREFIX}{nick or '...' + str(number)[-3:]}"


_OCC_RE = re.compile(
    r"^([A-Z0-9.]{1,6})\s*(\d{6})([CP])(\d{8})\s*$"
)


def _money(v) -> float:
    if v is None or v == "" or v == "--":
        return 0.0
    try:
        return float(str(v).replace(",", "").replace("$", ""))
    except ValueError:
        return 0.0


def _signed_value(item: dict) -> float:
    """Cash effect of a transaction: credits positive, debits negative."""
    v = abs(_money(item.get("value")))
    effect = (item.get("value-effect") or item.get("value_effect") or "").strip().lower()
    if effect == "debit":
        return -v
    if effect == "credit":
        return v
    # Net value already signed on some payloads; fall back to raw value.
    net = item.get("net-value")
    if net is not None and net != "":
        nv = _money(net)
        net_effect = (item.get("net-value-effect") or "").strip().lower()
        if net_effect == "debit":
            return -abs(nv)
        if net_effect == "credit":
            return abs(nv)
        return nv
    return _money(item.get("value"))


def _fees(item: dict) -> float:
    parts = [
        item.get("commission"),
        item.get("clearing-fees"),
        item.get("regulatory-fees"),
        item.get("fees"),
    ]
    return round(sum(abs(_money(p)) for p in parts), 2)


def _tx_date(item: dict) -> date | None:
    raw = item.get("transaction-date") or ""
    if raw:
        try:
            return date.fromisoformat(str(raw)[:10])
        except ValueError:
            pass
    executed = item.get("executed-at") or ""
    if executed:
        try:
            return date.fromisoformat(str(executed)[:10])
        except ValueError:
            pass
    return None


def _mdy(d: date) -> str:
    return f"{d.month:02d}/{d.day:02d}/{d.year}"


def _occ_parts(symbol: str) -> tuple[str, str, str, str] | None:
    """OCC → (root, exp MM/DD/YYYY, strike, PUT|CALL) or None."""
    m = _OCC_RE.match((symbol or "").strip())
    if not m:
        return None
    root, ymd, cp, strike_raw = m.groups()
    yy, mm, dd = int(ymd[0:2]), int(ymd[2:4]), int(ymd[4:6])
    year = 2000 + yy
    try:
        strike = str(int(strike_raw) / 1000).rstrip("0").rstrip(".")
    except ValueError:
        strike = strike_raw
    exp = f"{mm:02d}/{dd:02d}/{year}"
    otype = "CALL" if cp == "C" else "PUT"
    return root, exp, strike, otype


def _norm_strike(s: str) -> str:
    try:
        return str(float(str(s).strip())).rstrip("0").rstrip(".")
    except ValueError:
        return str(s).strip()


def _opt_contract(item: dict) -> tuple[str, str, str, str] | None:
    """(sym, exp MM/DD/YYYY, strike, PUT|CALL) from fields or OCC symbol."""
    occ = _occ_parts(item.get("symbol") or "")
    root = (item.get("underlying-symbol") or item.get("root-symbol")
            or (occ[0] if occ else "") or "").strip().upper()
    if not root and occ:
        root = occ[0]

    exp_raw = item.get("expiration-date") or ""
    if exp_raw:
        exp_raw = str(exp_raw).strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}", exp_raw):
            y, m, d = exp_raw[:10].split("-")
            exp = f"{int(m):02d}/{int(d):02d}/{y}"
        else:
            # 12/11/26
            parts = exp_raw.split("/")
            if len(parts) == 3:
                m, d, y = (int(p) for p in parts)
                if y < 100:
                    y += 2000
                exp = f"{m:02d}/{d:02d}/{y}"
            else:
                exp = occ[1] if occ else ""
    else:
        exp = occ[1] if occ else ""

    strike = item.get("strike-price")
    strike = _norm_strike(strike) if strike not in (None, "") else (occ[2] if occ else "")

    cp = (item.get("call-or-put") or "").strip().upper()
    if cp.startswith("C"):
        otype = "CALL"
    elif cp.startswith("P"):
        otype = "PUT"
    else:
        otype = occ[3] if occ else ""

    if not (root and exp and strike and otype):
        return None
    return root, exp, strike, otype


def _opt_action(action: str) -> str:
    a = (action or "").upper().replace(" ", "_").replace("-", "_")
    if "BUY" in a:
        return "BOT"
    if "SELL" in a:
        return "SOLD"
    return "SOLD"


def _opt_effect(action: str) -> str | None:
    """OPENING or CLOSING from tastytrade's 'Sell to Open' / 'Buy to Close'."""
    a = (action or "").upper().replace(" ", "_").replace("-", "_")
    if "CLOSE" in a:
        return "CLOSING"
    if "OPEN" in a:
        return "OPENING"
    return None


def _fill_fields(item: dict, action: str) -> dict:
    """Keep executed-at, and the order id and open/close when the row has them."""
    extra = {}
    executed = item.get("executed-at")
    if executed:
        extra["time"] = str(executed)
    effect = _opt_effect(action)
    if effect:
        extra["effect"] = effect
    order_id = item.get("order-id")
    if order_id not in (None, ""):
        extra["orderId"] = str(order_id)
    return extra


def events_from_transactions(items: list[dict]
                             ) -> tuple[list[dict], dict[tuple, str]]:
    """Map tastytrade ledger items → (cash events, RAD-style outcomes)."""
    events: list[dict] = []
    outcomes: dict[tuple, str] = {}

    for item in items:
        tx_type = (item.get("transaction-type") or item.get("Type") or "").strip()
        sub = (item.get("transaction-sub-type") or item.get("Sub Type") or "").strip()
        d = _tx_date(item)
        if d is None:
            continue
        date_str = _mdy(d)
        instr = (item.get("instrument-type") or "").strip()
        action = item.get("action") or ""
        amount = round(_signed_value(item), 2)
        fees = _fees(item)
        qty = abs(_money(item.get("quantity")))

        if tx_type == "Receive Deliver" and sub.lower() in ("expiration", "assignment"):
            contract = _opt_contract(item)
            if contract:
                sym, exp, strike, otype = contract
                key = (sym, exp, strike, otype)
                outcomes[key] = ("Assigned" if sub.lower() == "assignment"
                                 else "Expired")
            # Assignment of stock also appears as a separate equity Receive Deliver.
            if instr == "Equity" and sub.lower() == "assignment":
                sym = (item.get("symbol") or item.get("underlying-symbol") or "").upper()
                if sym and qty:
                    events.append({
                        "sym": sym, "date": date_str, "kind": "stock",
                        "action": "BOT" if amount <= 0 else "SOLD",
                        "shares": qty, "amount": amount, "fees": fees,
                        "assigned": True,
                    })
            continue

        if tx_type == "Trade" and instr in ("Equity Option", "Equity"):
            if instr == "Equity Option":
                contract = _opt_contract(item)
                if not contract or not qty:
                    continue
                sym, exp, strike, otype = contract
                events.append({
                    "sym": sym, "date": date_str, "kind": "opt",
                    "otype": otype, "amount": amount, "fees": fees,
                    "strike": strike, "exp": exp, "qty": int(qty),
                    "action": _opt_action(action or sub),
                    "roll": False,
                    **_fill_fields(item, action or sub),
                })
            else:
                sym = (item.get("symbol") or "").upper()
                if not sym or not qty:
                    continue
                events.append({
                    "sym": sym, "date": date_str, "kind": "stock",
                    "action": _opt_action(action or sub),
                    "shares": qty, "amount": amount, "fees": fees,
                    "assigned": False,
                    **_fill_fields(item, action or sub),
                })
            continue

        # An option moved between accounts is a Receive Deliver, not a trade.
        # Buy opens or adds the contract; sell closes the one that left.
        if tx_type == "Receive Deliver" and instr == "Equity Option":
            contract = _opt_contract(item)
            if contract and qty:
                sym, exp, strike, otype = contract
                events.append({
                    "sym": sym, "date": date_str, "kind": "opt",
                    "otype": otype, "amount": amount, "fees": fees,
                    "strike": strike, "exp": exp, "qty": int(qty),
                    "action": _opt_action(action or sub),
                    "roll": False,
                    **_fill_fields(item, action or sub),
                })
            continue

        # Equity delivered/removed with an option exercise/assignment sometimes
        # arrives as Receive Deliver without the option sub-types above.
        if tx_type == "Receive Deliver" and instr == "Equity":
            sym = (item.get("symbol") or "").upper()
            if sym and qty:
                events.append({
                    "sym": sym, "date": date_str, "kind": "stock",
                    "action": "BOT" if amount <= 0 else "SOLD",
                    "shares": qty, "amount": amount, "fees": fees,
                    "assigned": "assign" in sub.lower() or "exercise" in sub.lower(),
                })

    return events, outcomes


def gains_from_transactions(items: list[dict]) -> dict:
    """Map tastytrade ledger items → gains_tab.parse_statement shape."""
    deposits: list[dict] = []
    opt_trades: list[dict] = []
    stk_trades: list[dict] = []

    for item in items:
        tx_type = (item.get("transaction-type") or "").strip()
        sub = (item.get("transaction-sub-type") or "").strip()
        d = _tx_date(item)
        if d is None:
            continue
        diso = d.isoformat()
        amount = round(_signed_value(item), 2)
        fees = _fees(item)
        desc = item.get("description") or ""
        instr = (item.get("instrument-type") or "").strip()
        action = item.get("action") or ""
        qty = abs(_money(item.get("quantity")))

        if tx_type == "Money Movement":
            sub_l = sub.lower()
            if sub_l in ("deposit", "withdrawal", "credit", "debit",
                         "balance adjustment", "transfer"):
                if abs(amount) > 0.005:
                    deposits.append({
                        "ref": str(item.get("id") or ""),
                        "date": diso,
                        "amount": amount,
                    })
            continue

        if tx_type == "Trade" and instr == "Equity Option":
            trade = {"date": diso, "amount": amount, "fees": fees, "desc": desc}
            # Structured fields so Weekly RoR doesn't depend on description shape.
            contract = _opt_contract(item)
            if contract:
                sym, exp, strike, otype = contract
                # ISO expiration for unambiguous round-trip in _leg_from_trade.
                exp_d = date(int(exp[6:10]), int(exp[0:2]), int(exp[3:5]))
                trade.update({
                    "sym": sym, "exp": exp_d.isoformat(), "strike": float(strike),
                    "otype": otype, "action": _opt_action(action or sub),
                    "qty": int(qty) if qty else 0, "roll": False,
                })
            opt_trades.append(trade)
            continue

        if tx_type in ("Trade", "Receive Deliver") and instr == "Equity":
            sym = (item.get("symbol") or "").upper()
            if sym and qty:
                action = _opt_action(action or sub)
                trade = {
                    "date": diso, "action": action, "symbol": sym,
                    "shares": qty, "amount": amount, "fees": fees, "desc": desc,
                }
                raw_time = item.get("executed-at") or item.get("transaction-date")
                if raw_time:
                    trade["time"] = str(raw_time)
                if "assignment" in sub.lower() or "assignment" in desc.lower():
                    trade["assigned"] = True
                stk_trades.append(trade)

    return {"deposits": deposits, "balances": [],
            "opt_trades": opt_trades, "stk_trades": stk_trades,
            "opening": None}


def holdings_from_positions(positions: list[dict],
                            asof: date | None = None) -> dict:
    """Equities snapshot in the shape positions_tab stores under holdings."""
    asof = asof or date.today()
    equities: dict = {}
    for p in positions:
        if (p.get("instrument-type") or "") != "Equity":
            continue
        sym = (p.get("symbol") or "").upper()
        if not sym:
            continue
        try:
            shares = float(p.get("quantity") or 0)
        except (TypeError, ValueError):
            continue
        if abs(shares) < 1e-9:
            continue
        try:
            price = float(p.get("average-open-price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        equities[sym] = {"shares": shares, "price": price}
    return {"asof": asof.strftime("%m/%d/%Y"), "equities": equities}


def sync_start_date(existing_events: list[dict]) -> str | None:
    """Overlap window for a re-sync, or None to pull the full ledger."""
    if any(not e.get("time") for e in existing_events or []):
        return None
    dates = []
    for e in existing_events:
        raw = e.get("date") or ""
        parts = raw.split("/")
        if len(parts) == 3:
            try:
                m, d, y = (int(x) for x in parts)
                if y < 100:
                    y += 2000
                dates.append(date(y, m, d))
            except ValueError:
                pass
    if not dates:
        return None
    return (max(dates) - timedelta(days=14)).isoformat()


def available_cash_from_balances(balances: dict) -> float | None:
    """Cash free for new option trades from a tastytrade balances object.

    Prefer ``derivative-buying-power`` (what you can open options with) —
    ``available-trading-funds`` is often $0 on cash/margin LSO accounts that
    still have plenty of BP. Fall back through cash-available / cash-balance.
    """
    if not balances:
        return None
    for key in (
        "derivative-buying-power",
        "available-trading-funds",
        "cash-available-to-withdraw",
        "cash-balance",
    ):
        if key in balances and balances[key] is not None and balances[key] != "":
            try:
                return float(str(balances[key]).replace(",", ""))
            except (TypeError, ValueError):
                continue
    return None


def fetch_account_bundle(client: tt.TastyClient, number: str, nickname: str,
                         existing_events: list[dict] | None = None
                         ) -> dict:
    """Pull new ledger rows + positions for one account and convert them.

    ``existing_events`` is unused. With no last-sync timestamp, the full
    ledger is pulled. A later sync starts on the date of that timestamp.
    """
    del existing_events
    from datetime import datetime, timezone
    from .ledger import format_sync_time, last_sync, tasty_sync_window

    label = account_label(number, nickname)
    end = datetime.now(timezone.utc)
    start, warning = tasty_sync_window(last_sync(label), end)
    items = client.transactions(number, start_date=start)
    events, outcomes = events_from_transactions(items)
    gains = gains_from_transactions(items)
    holdings = holdings_from_positions(client.positions(number))
    available_cash = available_cash_from_balances(client.balances(number))
    return {
        "label": label,
        "number": number,
        "nickname": nickname,
        "source": "tastytrade",
        "transactions": items,
        "events": events,
        "outcomes": outcomes,
        "gains": gains,
        "holdings": holdings,
        "available_cash": available_cash,
        "tx_count": len(items),
        "synced_at": format_sync_time(end),
        "sync_start": start,
        "warning": warning,
    }
