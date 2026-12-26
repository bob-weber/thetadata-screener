"""Convert Schwab API transactions / positions into the portfolio event model.

Mirrors ``gui.tasty_import`` for the Schwab Trader API ledger
(``get_transactions``). Account labels match TOS statement imports
(``54307060SCHW (LSO)``) so a sync merges into the same buckets.

Schwab returns transactions for up to 364 days — 365 is rejected. The first
sync asks for that window, measured back from the UTC end time. A later sync
asks only from the account's last successful sync timestamp.

A put assignment arrives as a share buy at the strike, then a
``Removed due to Assignment`` row. Those two are paired on ticker, size,
strike, and ``time``, so the shares stay on the put cycle.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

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


def _parse_stamp(raw) -> datetime | None:
    """A Schwab timestamp. ``tradeDate`` is often a midnight stamp on another day."""
    if not raw:
        return None
    text = str(raw).strip().replace("Z", "+00:00")
    if re.search(r"[+-]\d{4}$", text):
        text = text[:-2] + ":" + text[-2:]
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.combine(date.fromisoformat(text[:10]),
                                    datetime.min.time(), tzinfo=timezone.utc)
        except ValueError:
            return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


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


def _item_time(item: dict) -> datetime | None:
    """The fill clock. Assignment pairing uses this, not ``tradeDate``."""
    return _parse_stamp(item.get("time"))


# Schwab posts the share trade first and the assignment removal a few minutes
# later. On the stored books the longest unique gap is 34 minutes.
_ASSIGN_WINDOW = timedelta(minutes=60)


def _mdy(d: date) -> str:
    return f"{d.month:02d}/{d.day:02d}/{d.year}"


def _fill_fields(item: dict, transfer_item: dict) -> dict:
    """Clock, open/close, and order id the wheel rebuild uses to pair a roll.

    ``time`` is the fill clock. ``tradeDate`` is sometimes a second earlier or a
    midnight stamp, so it is only the fallback. Missing fields are omitted so a
    book written before this still loads.
    """
    extra = {}
    raw_time = item.get("time") or item.get("tradeDate")
    if raw_time:
        extra["time"] = str(raw_time)
    effect = (transfer_item.get("positionEffect") or "").strip().upper()
    if effect:
        extra["effect"] = effect
    order_id = item.get("orderId")
    if order_id not in (None, ""):
        extra["orderId"] = str(order_id)
    return extra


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
                    # Quantity sign is the direction. A journal close has cost 0
                    # and a negative share count; treating cost <= 0 as a buy
                    # stored those closes as $0 purchases.
                    events.append({
                        "sym": sym, "date": date_str, "kind": "stock",
                        "action": "SOLD" if _money(ti.get("amount")) < 0 else "BOT",
                        "shares": qty, "amount": round(cost, 2), "fees": fees,
                        "assigned": assigned,
                        **_fill_fields(item, ti),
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
                    **_fill_fields(item, ti),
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
                    **_fill_fields(item, ti),
                })
                fees = 0.0

    _mark_assignment_trades(items, events)
    return events, outcomes


def _mark_assignment_trades(items: list[dict], events: list[dict]) -> None:
    """Mark the share trade that belongs to each assignment removal.

    Schwab records a put assignment as a share buy at the strike, then a
    ``RECEIVE_AND_DELIVER`` row ``Removed due to Assignment``. The two share
    no order id. Pair them on ticker, share count, strike, and ``time``.
    An expiration removal is left alone. No match, or more than one unused
    trade, leaves the share trade unmarked.
    """
    removals = []
    for item in items:
        if (item.get("status") or "VALID").upper() not in ("VALID", "UNKNOWN", ""):
            continue
        if (item.get("type") or "").upper() != "RECEIVE_AND_DELIVER":
            continue
        desc = (item.get("description") or "").upper()
        if "REMOVED DUE TO ASSIGNMENT" not in desc:
            continue
        when = _item_time(item)
        if when is None:
            continue
        for ti in _security_legs(item.get("transferItems") or []):
            inst = ti.get("instrument") or {}
            if inst.get("assetType") != "OPTION":
                continue
            contract = _opt_contract(inst)
            qty = abs(_money(ti.get("amount")))
            if not contract or not qty:
                continue
            sym, exp, strike, otype = contract
            removals.append({
                "when": when, "sym": sym, "exp": exp, "strike": strike,
                "otype": otype, "shares": qty * 100,
            })
    removals.sort(key=lambda row: row["when"])

    trades = []
    for event in events:
        if event.get("kind") != "stock" or event.get("assigned"):
            continue
        when = _parse_stamp(event.get("time"))
        shares = float(event.get("shares") or 0)
        if when is None or not shares:
            continue
        price = abs(float(event.get("amount") or 0)) / shares
        trades.append({"event": event, "when": when, "price": price, "used": False})

    for removal in removals:
        want_action = "BOT" if removal["otype"] == "PUT" else "SOLD"
        matches = []
        for trade in trades:
            if trade["used"]:
                continue
            event = trade["event"]
            if event.get("sym") != removal["sym"]:
                continue
            if event.get("action") != want_action:
                continue
            if abs(float(event.get("shares") or 0) - removal["shares"]) > 0.001:
                continue
            if abs(trade["price"] - float(removal["strike"])) > 0.001:
                continue
            delta = removal["when"] - trade["when"]
            if delta <= timedelta(0) or delta > _ASSIGN_WINDOW:
                continue
            matches.append(trade)
        if len(matches) != 1:
            continue
        trade = matches[0]
        trade["used"] = True
        trade["event"]["assigned"] = True
        trade["event"]["assign_exp"] = removal["exp"]
        trade["event"]["assign_strike"] = removal["strike"]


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
                        trade = {
                            "date": diso,
                            "action": "SOLD" if qty_signed < 0 else "BOT",
                            "symbol": sym, "shares": qty, "amount": cost,
                            "fees": fees, "desc": desc,
                        }
                        raw_time = item.get("time") or item.get("tradeDate")
                        if raw_time:
                            trade["time"] = str(raw_time)
                        stk_trades.append(trade)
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
                trade = {
                    "date": diso,
                    "action": "BOT" if qty_signed > 0 else "SOLD",
                    "symbol": sym, "shares": qty,
                    "amount": round(_money(ti.get("cost")), 2),
                    "fees": fees, "desc": desc,
                }
                raw_time = item.get("time") or item.get("tradeDate")
                if raw_time:
                    trade["time"] = str(raw_time)
                stk_trades.append(trade)
                fees = 0.0

    _mark_gains_assignments(items, stk_trades)
    return {"deposits": deposits, "balances": [],
            "opt_trades": opt_trades, "stk_trades": stk_trades,
            "opening": None}


def _mark_gains_assignments(items: list[dict], stk_trades: list[dict]) -> None:
    """Mark the gains-tab share buy that belongs to each put assignment."""
    events = []
    for trade in stk_trades:
        events.append({
            "kind": "stock", "sym": trade["symbol"], "action": trade["action"],
            "shares": trade["shares"], "amount": trade["amount"],
            "time": trade.get("time"), "assigned": False, "_trade": trade,
        })
    _mark_assignment_trades(items, events)
    for event in events:
        if event.get("assigned"):
            event["_trade"]["assigned"] = True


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
    """Start of the pull window, clamped to Schwab's 364-day limit.

    A book that still has a broker trade with only a date is pulled from the
    start of that window, so a sync can fill in the time, open/close, and
    order id. Combined TOS roll rows stay date-only and do not force that
    full pull on every later sync.
    """
    today = date.today()
    earliest_allowed = today - timedelta(days=schwab_client.TRANSACTIONS_MAX_DAYS)
    events = existing_events or []
    if any(not e.get("roll") and not e.get("time") for e in events):
        return earliest_allowed
    dates = []
    for e in events:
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
    """Pull new ledger rows + equity positions for one Schwab account.

    ``existing_events`` is unused. With no last-sync timestamp, the pull is
    the longest window Schwab accepts, measured back from the UTC end time.
    A later sync starts at that timestamp. The end is the current UTC time
    so the current session is included.
    """
    del existing_events
    from .ledger import format_sync_time, last_sync, schwab_sync_window

    label = account_label(number)
    end = datetime.now(timezone.utc)
    start, warning = schwab_sync_window(last_sync(label), end)
    items = schwab_client.transactions(
        client, account_hash, start_date=start, end_date=end)
    events, outcomes = events_from_transactions(items)
    gains = gains_from_transactions(items)
    snap = schwab_client.account_snapshot(client, account_hash)
    holdings = holdings_from_equities(snap["equities"])
    return {
        "label": label,
        "number": number,
        "hash": account_hash,
        "source": "schwab",
        "transactions": items,
        "events": events,
        "outcomes": outcomes,
        "gains": gains,
        "holdings": holdings,
        "available_cash": snap.get("available_cash"),
        "tx_count": len(items),
        "synced_at": format_sync_time(end),
        "sync_start": format_sync_time(start),
        "warning": warning,
    }
