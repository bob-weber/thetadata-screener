"""Per-account file storage for the portfolio tracker.

Each brokerage account keeps its own JSON files:

    data/transactions_<acct>.json       — raw broker ledger (source of truth)
    data/my_option_events_<acct>.json   — derived wheel-cycle cash events (Positions tab)
    data/gains_history_<acct>.json      — derived deposits / balances / trades (P&L + Weekly RoR)

``<acct>`` is the TOS account number, sanitised for the filesystem. Several
accounts can therefore coexist side by side; importing a statement routes to its
own account's bucket instead of overwriting another account's history.

Older single-account files (no account in the name) are migrated into a bucket on
first run.
"""

import json
import os
import re
import shutil
from datetime import datetime
from pathlib import Path

from core.paths import DATA_DIR, data_file, ensure_dirs

_EVENTS_PREFIX = "my_option_events_"
_GAINS_PREFIX  = "gains_history_"
_LEDGER_PREFIX = "transactions_"
_SUFFIX        = ".json"

# Pre-existing single-account files, migrated into per-account buckets once.
_LEGACY_EVENTS = data_file("my_option_events.json")
_LEGACY_GAINS  = data_file("gains_history.json")
_LEGACY_CACHES = (data_file("my_option_positions.json"),
                  data_file("my_stock_positions.json"),
                  data_file("my_option_superseded.json"))

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
DEFAULT_ACCT = "default"


def safe_token(acct: str) -> str:
    """Filesystem-safe token for an account id (empty → 'default')."""
    return _UNSAFE.sub("_", (acct or "").strip()) or DEFAULT_ACCT


def events_path(acct: str) -> Path:
    ensure_dirs()
    return data_file(f"{_EVENTS_PREFIX}{safe_token(acct)}{_SUFFIX}")


def gains_path(acct: str) -> Path:
    ensure_dirs()
    return data_file(f"{_GAINS_PREFIX}{safe_token(acct)}{_SUFFIX}")


def ledger_path(acct: str) -> Path:
    ensure_dirs()
    return data_file(f"{_LEDGER_PREFIX}{safe_token(acct)}{_SUFFIX}")


def _account_in(p: Path, prefix: str) -> str:
    """The account id recorded in an account file, falling back to its filename token."""
    try:
        acct = (json.loads(p.read_text()).get("account") or "").strip()
    except Exception:
        acct = ""
    return acct or p.stem[len(prefix):]


def list_accounts() -> list[str]:
    """All known account ids, most-recently-used first."""
    ensure_dirs()
    paths = []
    for prefix in (_LEDGER_PREFIX, _EVENTS_PREFIX):
        paths.extend(DATA_DIR.glob(f"{prefix}*{_SUFFIX}"))
    paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    out, seen = [], set()
    for p in paths:
        prefix = _LEDGER_PREFIX if p.name.startswith(_LEDGER_PREFIX) else _EVENTS_PREFIX
        acct = _account_in(p, prefix)
        if acct and acct not in seen:
            seen.add(acct)
            out.append(acct)
    return out


def write_json(path: Path, data) -> None:
    """Write ``data`` to ``path`` all or nothing.

    The account files are the only copy of the imported history. Writing in
    place means a crash or full disk mid-write leaves a truncated file, which
    then loads as an empty account — and the next import overwrites it. Writing
    beside it and swapping it in leaves the old file whole on any failure.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


def keep_unreadable(path: Path) -> Path:
    """Copy a file that won't parse aside before anything can overwrite it."""
    backup = path.with_name(f"{path.name}.unreadable-{datetime.now():%Y%m%d-%H%M%S}")
    shutil.copy2(path, backup)
    return backup


def _set_aside(path: Path) -> None:
    """Rename a legacy file out of the way instead of deleting it."""
    path.rename(path.with_name(f"{path.name}.migrated-{datetime.now():%Y%m%d-%H%M%S}"))


def migrate_legacy() -> None:
    """Move pre-existing single-account files into per-account buckets (once)."""
    from core.paths import migrate_layout
    migrate_layout()
    if not _LEGACY_EVENTS.exists():
        return
    try:
        acct = (json.loads(_LEGACY_EVENTS.read_text()).get("account") or "").strip()
    except Exception:
        acct = ""
    acct = acct or DEFAULT_ACCT

    # A per-account file that already exists wins, but the legacy one is kept
    # (renamed), not deleted: it may hold history the bucket doesn't.
    dest = events_path(acct)
    if dest.exists():
        _set_aside(_LEGACY_EVENTS)
    else:
        _LEGACY_EVENTS.rename(dest)

    # The gains file has no account of its own; it belongs to the same account.
    if _LEGACY_GAINS.exists():
        gdest = gains_path(acct)
        if gdest.exists():
            _set_aside(_LEGACY_GAINS)
        else:
            _LEGACY_GAINS.rename(gdest)

    # Lifecycle caches are rebuilt from events; drop the legacy copies.
    for p in _LEGACY_CACHES:
        p.unlink(missing_ok=True)
