"""Convert Schwab API transactions / positions into the portfolio event model.

Mirrors ``gui.tasty_import`` for the Schwab Trader API ledger
(``get_transactions``). Account labels match TOS statement imports
(``54307060SCHW (LSO)``) so a sync merges into the same buckets.

Schwab only returns the last ~60 days of transactions — older history still
comes from a TOS Account Statement CSV; after that, Sync keeps the book current.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from core import schwab_client
from core.brokers import ACCOUNT_NAMES
from core.tastytrade_client import occ_symbol

_OCC_RE = re.compile(
    r"^([A-Z0-9.]{1,6})\s*(\d{6})([CP])(\d{8})\s*$"
)

_DEPOSIT_TYPES = {
    "ACH_RECEIPT", "CASH_RECEIPT", "WIRE_IN", "ELECTRONIC_FUND",
}
_WITHDRAWAL_TYPES = {
    "ACH_DISBURSEMENT", "CASH_DISBURSEMENT", "WIRE_OUT",
}


def account_label(number: str) -> str:
    """Same shape TOS statements use: ``54307060SCHW (LSO)``."""
    name = ACCOUNT_NAMES.get(str(number)[-3:])
    return f"{number}SCHW ({name})" if name else f"{number}SCHW"


def _money(v) -> float:
    if v is None or v == "" or v == "--":
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _tx_date(item: dict) -> date | None:
    for key in ("tradeDate", "time", "settlementDate"):
        raw = item.get(key) or ""
        if not raw:
            continue
        try:
            # 2026-12-07T15:39:54+0000 / .000Z
            cleaned = str(raw).replace("Z", "+00:00")
            if re.search(r"[+-]\d{4}$", cleaned):
                cleaned = cleaned[:-2] + ":" + cleaned[-2:]
            return datetime.fromisoformat(cleaned).date()
        except ValueError:
            try:
                return date.fromisoformat(str(raw)[:10])
            except ValueError:
                continue
    return None


def _mdy(d: date) -> str:
    return f"{d.month:02d}/{d.day:02d}/{d.year}"


def _norm_strike(s) -> str:
    try:
        return str(float(s)).rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return str(s).strip()


def _occ_parts(symbol: str) -> tuple[str, str, str, str] | None:
    sym = occ_symbol(symbol) or (symbol or "").strip()
    m = _OCC_RE.match(sym)
    if not m:
        return None
    root, ymd, cp, strike_raw = m.groups()
    yy, mm, dd = int(ymd[0:2]), int(ymd[2:4]), int(ymd[4:6])
    try:
        strike = str(int(strike_raw) / 1000).rstrip("0").rstrip(".")
    except ValueError:
        strike = strike_raw
    return root, f"{mm:02d}/{dd:02d}/{2000 + yy}", strike, ("CALL" if cp == "C" else "PUT")


def _opt_contract(inst: dict) -> tuple[str, str, str, str] | None:
    """(sym, exp MM/DD/YYYY, strike, PUT|CALL) from instrument or OCC symbol."""
    occ = _occ_parts(inst.get("symbol") or "")
    root = (inst.get("underlyingSymbol") or (occ[0] if occ else "") or "").upper()
    strike = inst.get("strikePrice")
    strike = _norm_strike(strike) if strike not in (None, "") else (occ[2] if occ else "")
    cp = (inst.get("putCall") or "").upper()
    otype = "CALL" if cp.startswith("C") else ("PUT" if cp.startswith("P")
                                                else (occ[3] if occ else ""))
    exp_raw = inst.get("expirationDate") or ""
    if exp_raw:
        try:
            d = date.fromisoformat(str(exp_raw)[:10])
            exp = _mdy(d)
        except ValueError:
            exp = occ[1] if occ else ""
    else:
        exp = occ[1] if occ else ""
    if not (root and exp and strike and otype):
        return None
    return root, exp, strike, otype


def _transfer_fees(items: list[dict]) -> float:
    total = 0.0
    for ti in items:
        if not ti.get("feeType"):
            continue
        # Fee legs use cost and/or amount; both are signed charges.
        total += abs(_money(ti.get("cost") if ti.get("cost") is not None
                            else ti.get("amount")))
    return round(total, 2)


def _security_legs(items: list[dict]) -> list[dict]:
    return [ti for ti in items
            if (ti.get("instrument") or {}).get("assetType") in ("OPTION", "EQUITY",
                                                                 "COLLECTIVE_INVESTMENT")]


def events_from_transactions(items: list[dict]
                             ) -> tuple[list[dict], dict[tuple, str]]:
    """Map Schwab ledger items → (cash events, RAD-style outcomes)."""
    events: list[dict] = []
    outcomes: dict[tuple, str] = {}

    for item in items:
        if (item.get("status") or "VALID").upper() not in ("VALID", "UNKNOWN", ""):
            continue
        tx_type = (item.get("type") or "").upper()
        d = _tx_date(item)
        if d is None:
            continue
        date_str = _mdy(d)
        desc = item.get("description") or ""
        desc_u = desc.upper()
        transfer_items = item.get("transferItems") or []
        fees = _transfer_fees(transfer_items)

        if tx_type == "RECEIVE_AND_DELIVER":
            for ti in _security_legs(transfer_items):
                inst = ti.get("instrument") or {}
                asset = inst.get("assetType")
                qty = abs(_money(ti.get("amount")))
                cost = _money(ti.get("cost"))
                if asset == "OPTION":
                    contract = _opt_contract(inst)
                    if not contract:
                        continue
                    sym, exp, strike, otype = contract
                    if "ASSIGN" in desc_u:
                        outcomes[(sym, exp, strike, otype)] = "Assigned"
                    else:
                        # Expiration / removal of a short option.
                        outcomes[(sym, exp, strike, otype)] = "Expired"
                elif asset in ("EQUITY", "COLLECTIVE_INVESTMENT") and qty:
                    sym = (inst.get("symbol") or "").upper()
                    if not sym:
                        continue
                    assigned = "ASSIGN" in desc_u or "EXERCISE" in desc_u
                    events.append({
                        "sym": sym, "date": date_str, "kind": "stock",
                        "action": "BOT" if cost <= 0 or _money(ti.get("amount")) > 0 else "SOLD",
                        "shares": qty, "amount": round(cost, 2), "fees": fees,
                        "assigned": assigned,
                    })
                    fees = 0.0  # only attach fees once
            continue

        if tx_type != "TRADE":
            continue

        for ti in _security_legs(transfer_items):
            inst = ti.get("instrument") or {}
            asset = inst.get("assetType")
            qty_signed = _money(ti.get("amount"))
            qty = abs(qty_signed)
            cost = round(_money(ti.get("cost")), 2)
            if asset == "OPTION" and qty:
                contract = _opt_contract(inst)
                if not contract:
                    continue
                sym, exp, strike, otype = contract
                action = "SOLD" if qty_signed < 0 else "BOT"
                events.append({
                    "sym": sym, "date": date_str, "kind": "opt",
                    "otype": otype, "amount": cost, "fees": fees,
                    "strike": strike, "exp": exp, "qty": int(qty),
                    "action": action, "roll": False,
                })
                fees = 0.0
            elif asset in ("EQUITY", "COLLECTIVE_INVESTMENT") and qty:
                sym = (inst.get("symbol") or "").upper()
                if not sym:
                    continue
                action = "SOLD" if qty_signed < 0 else "BOT"
                events.append({
                    "sym": sym, "date": date_str, "kind": "stock",
                    "action": action, "shares": qty, "amount": cost,
                    "fees": fees, "assigned": False,
                })
                fees = 0.0

    return events, outcomes


def gains_from_transactions(items: list[dict]) -> dict:
    """Map Schwab ledger items → gains_tab.parse_statement shape."""
    deposits: list[dict] = []
    opt_trades: list[dict] = []
    stk_trades: list[dict] = []

    for item in items:
        if (item.get("status") or "VALID").upper() not in ("VALID", "UNKNOWN", ""):
            continue
        tx_type = (item.get("type") or "").upper()
        d = _tx_date(item)
        if d is None:
            continue
        diso = d.isoformat()
        net = round(_money(item.get("netAmount")), 2)
        transfer_items = item.get("transferItems") or []
        fees = _transfer_fees(transfer_items)
        desc = item.get("description") or ""
        activity_id = str(item.get("activityId") or "")

        if tx_type in _DEPOSIT_TYPES and abs(net) > 0.005:
            deposits.append({"ref": activity_id, "date": diso, "amount": abs(net)})
            continue
        if tx_type in _WITHDRAWAL_TYPES and abs(net) > 0.005:
            deposits.append({"ref": activity_id, "date": diso, "amount": -abs(net)})
            continue

        if tx_type == "TRADE":
            for ti in _security_legs(transfer_items):
                inst = ti.get("instrument") or {}
                asset = inst.get("assetType")
                qty_signed = _money(ti.get("amount"))
                qty = abs(qty_signed)
                cost = round(_money(ti.get("cost")), 2)
                if asset == "OPTION" and qty:
                    contract = _opt_contract(inst)
                    action = "SOLD" if qty_signed < 0 else "BOT"
                    trade = {"date": diso, "amount": cost, "fees": fees, "desc": desc}
                    if contract:
                        sym, exp, strike, otype = contract
                        exp_d = date(int(exp[6:10]), int(exp[0:2]), int(exp[3:5]))
                        # TOS-like / TT-like desc so Weekly RoR parses even without
                        # structured fields on older merges.
                        trade["desc"] = (
                            f"{'Sold' if action == 'SOLD' else 'Bought'} {int(qty)} "
                            f"{sym} {exp_d.strftime('%m/%d/%y')} {otype.title()} "
                            f"{strike}")
                        trade.update({
                            "sym": sym, "exp": exp_d.isoformat(),
                            "strike": float(strike), "otype": otype,
                            "action": action, "qty": int(qty), "roll": False,
                        })
                    opt_trades.append(trade)
                    fees = 0.0
                elif asset in ("EQUITY", "COLLECTIVE_INVESTMENT") and qty:
                    sym = (inst.get("symbol") or "").upper()
                    if sym:
                        stk_trades.append({
                            "date": diso,
                            "action": "SOLD" if qty_signed < 0 else "BOT",
                            "symbol": sym, "shares": qty, "amount": cost,
                            "fees": fees, "desc": desc,
                        })
                        fees = 0.0

        if tx_type == "RECEIVE_AND_DELIVER":
            for ti in _security_legs(transfer_items):
                inst = ti.get("instrument") or {}
                if inst.get("assetType") not in ("EQUITY", "COLLECTIVE_INVESTMENT"):
                    continue
                qty_signed = _money(ti.get("amount"))
                qty = abs(qty_signed)
                sym = (inst.get("symbol") or "").upper()
                if not (sym and qty):
                    continue
                stk_trades.append({
                    "date": diso,
                    "action": "BOT" if qty_signed > 0 else "SOLD",
                    "symbol": sym, "shares": qty,
                    "amount": round(_money(ti.get("cost")), 2),
                    "fees": fees, "desc": desc,
                })
                fees = 0.0

    return {"deposits": deposits, "balances": [],
            "opt_trades": opt_trades, "stk_trades": stk_trades,
            "opening": None}


def holdings_from_equities(equities: list[dict],
                           asof: date | None = None) -> dict:
    asof = asof or date.today()
    return {
        "asof": asof.strftime("%m/%d/%Y"),
        "equities": {e["symbol"]: {"shares": float(e["shares"]),
                                   "price": float(e.get("price") or 0)}
                     for e in equities if e.get("symbol")},
    }


def sync_start_date(existing_events: list[dict]) -> date:
    """Start of the pull window, clamped to Schwab's ~60-day limit."""
    today = date.today()
    earliest_allowed = today - timedelta(days=schwab_client.TRANSACTIONS_MAX_DAYS - 1)
    dates = []
    for e in existing_events or []:
        raw = e.get("date") or ""
        parts = raw.split("/")
        if len(parts) != 3:
            continue
        try:
            m, d, y = (int(x) for x in parts)
            if y < 100:
                y += 2000
            dates.append(date(y, m, d))
        except ValueError:
            pass
    if dates:
        # Overlap a couple of weeks so mid-window fills aren't missed.
        start = max(dates) - timedelta(days=14)
        return max(start, earliest_allowed)
    return earliest_allowed


def list_accounts(client) -> list[dict]:
    """[{number, hash, label}] for Sync Schwab checkboxes."""
    out = []
    for a in schwab_client.account_numbers(client):
        out.append({
            "number": a["number"],
            "hash": a["hash"],
            "label": account_label(a["number"]),
        })
    return out


def fetch_account_bundle(client, number: str, account_hash: str,
                         existing_events: list[dict] | None = None
                         ) -> dict:
    """Pull transactions + equity positions for one Schwab account."""
    start = sync_start_date(existing_events or [])
    end = date.today()
    items = schwab_client.transactions(
        client, account_hash, start_date=start, end_date=end)
    events, outcomes = events_from_transactions(items)
    gains = gains_from_transactions(items)
    snap = schwab_client.account_snapshot(client, account_hash)
    holdings = holdings_from_equities(snap["equities"])
    return {
        "label": account_label(number),
        "number": number,
        "hash": account_hash,
        "events": events,
        "outcomes": outcomes,
        "gains": gains,
        "holdings": holdings,
        "available_cash": snap.get("available_cash"),
        "tx_count": len(items),
    }
