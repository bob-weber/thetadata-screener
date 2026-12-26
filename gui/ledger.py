"""Append-only raw broker transaction ledgers.

Each account keeps one file:

    data/transactions_<acct>.json

Schwab records stay in the Trader API shape. tastytrade records stay in the
REST shape. A later sync appends only ids it has not stored: Schwab
``activityId``, tastytrade ``id``. Existing records are not rewritten.

Holdings and available cash sit beside the transaction list. They are the
latest broker snapshot, not transactions.

Positions and returns are derived from this file with the existing mappers.
The reshaped events and gains files are caches of that derivation.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from .account_store import ledger_path, write_json

SCHWAB = "schwab"
TASTYTRADE = "tastytrade"

# Schwab rejects a span longer than this. A later sync that is older than the
# limit warns and asks only for the allowed window.
SCHWAB_MAX_AGE = timedelta(days=364)
YEAR = timedelta(days=365)


def has_ledger(acct: str) -> bool:
    return bool(acct) and ledger_path(acct).exists()


def load_ledger(acct: str) -> dict:
    """The stored ledger. Raises if the file is missing or unreadable."""
    data = json.loads(ledger_path(acct).read_text())
    data.setdefault("transactions", [])
    data.setdefault("holdings", {})
    return data


def parse_sync_time(raw) -> datetime | None:
    """A stored last-sync timestamp, or None."""
    if not raw:
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


def last_sync(acct: str) -> datetime | None:
    """When this account last finished a successful ledger sync."""
    if not has_ledger(acct):
        return None
    try:
        return parse_sync_time(load_ledger(acct).get("last_sync"))
    except Exception:
        return None


def format_sync_time(when: datetime) -> str:
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def schwab_sync_window(since: datetime | None, end: datetime
                       ) -> tuple[datetime, str | None]:
    """Start and optional warning for one Schwab transaction pull.

    The first sync, with no timestamp, asks for the longest window Schwab
    accepts. A later sync asks from the stored timestamp. A timestamp older
    than that limit warns and starts at the limit, so the request is not one
    Schwab will reject.
    """
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    end = end.astimezone(timezone.utc)
    floor = end - SCHWAB_MAX_AGE
    if since is None:
        return floor, None
    since = parse_sync_time(format_sync_time(since)) or since
    if since < floor:
        return floor, (
            "Last sync is more than a year ago. Schwab cannot return more "
            "than 364 days, so this sync asked only for that window.")
    if since > end:
        since = end
    return since, None


def tasty_sync_window(since: datetime | None, end: datetime
                      ) -> tuple[str | None, str | None]:
    """tastytrade start date (YYYY-MM-DD) and optional warning.

    No timestamp pulls the full ledger. A later sync starts on the UTC date
    of the timestamp, which is as narrow as that API's start date allows.
    """
    if since is None:
        return None, None
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    warning = None
    if end.astimezone(timezone.utc) - since > YEAR:
        warning = (
            "Last sync is more than a year ago. This sync still asked "
            "tastytrade for transactions since that timestamp.")
    return since.astimezone(timezone.utc).date().isoformat(), warning


def transaction_id(source: str, item: dict) -> str | None:
    """Stable broker id, or None when the row has none."""
    if source == SCHWAB:
        raw = item.get("activityId")
    elif source == TASTYTRADE:
        raw = item.get("id")
    else:
        return None
    if raw in (None, ""):
        return None
    return str(raw)


def _blank(acct: str, source: str) -> dict:
    return {
        "account": acct,
        "source": source,
        "transactions": [],
        "holdings": {},
    }


def append_transactions(acct: str, source: str, items: list[dict]
                        ) -> tuple[int, int, int]:
    """Append unseen broker rows. Returns (added, skipped without id, stored).

    A row already stored under the same id is left as it was first written.
    """
    if source not in (SCHWAB, TASTYTRADE):
        raise ValueError(f"unknown ledger source {source}")
    path = ledger_path(acct)
    if path.exists():
        data = load_ledger(acct)
        stored_source = data.get("source") or source
        if stored_source != source:
            raise ValueError(
                f"{acct} ledger is {stored_source}, not {source}")
        data["source"] = stored_source
    else:
        data = _blank(acct, source)

    seen = {transaction_id(source, item)
            for item in data["transactions"]}
    seen.discard(None)
    added = 0
    skipped = 0
    for item in items or []:
        tid = transaction_id(source, item)
        if tid is None:
            skipped += 1
            continue
        if tid in seen:
            continue
        data["transactions"].append(deepcopy(item))
        seen.add(tid)
        added += 1
    data["account"] = acct
    write_json(path, data)
    return added, skipped, len(data["transactions"])


def update_snapshot(acct: str, holdings: dict | None,
                    available_cash: float | None) -> None:
    """Replace the holdings and cash snapshot. Transactions stay as stored."""
    data = load_ledger(acct)
    if holdings and holdings.get("equities") is not None:
        data["holdings"] = holdings
    if available_cash is None:
        data.pop("available_cash", None)
    else:
        data["available_cash"] = float(available_cash)
    write_json(ledger_path(acct), data)


def _mappers(source: str):
    if source == TASTYTRADE:
        from .tasty_import import events_from_transactions, gains_from_transactions
    else:
        from .schwab_import import events_from_transactions, gains_from_transactions
    return events_from_transactions, gains_from_transactions


def derive_screens(acct: str) -> tuple[list[dict], dict, dict, float | None]:
    """(events, outcomes, holdings, available_cash) derived from the ledger."""
    data = load_ledger(acct)
    events_from, _gains_from = _mappers(data.get("source") or SCHWAB)
    events, outcomes = events_from(data.get("transactions") or [])
    cash = data.get("available_cash")
    try:
        available_cash = None if cash is None else float(cash)
    except (TypeError, ValueError):
        available_cash = None
    return events, outcomes, data.get("holdings") or {}, available_cash


def derive_gains(acct: str) -> dict:
    """Gains-tab history derived from the ledger."""
    data = load_ledger(acct)
    _events_from, gains_from = _mappers(data.get("source") or SCHWAB)
    return gains_from(data.get("transactions") or [])


def ingest_sync(acct: str, source: str, items: list[dict],
                holdings: dict | None, available_cash,
                synced_at: str | None = None) -> tuple[int, int, int]:
    """Append new rows, then refresh the snapshot. Returns append counts."""
    added, skipped, total = append_transactions(acct, source, items)
    cash = available_cash
    if cash is not None:
        try:
            cash = float(cash)
        except (TypeError, ValueError):
            cash = None
    update_snapshot(acct, holdings, cash)
    if synced_at:
        data = load_ledger(acct)
        data["last_sync"] = synced_at
        write_json(ledger_path(acct), data)
    return added, skipped, total
