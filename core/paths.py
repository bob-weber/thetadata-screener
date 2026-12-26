"""Local working files: portfolio data in data/, logins in creds/.

Paths are relative to the working directory. Launchers and CLI entry points
chdir to the repo root first, so data/ and creds/ sit beside the code.
Tests chdir to a temp directory, so they never touch the real files.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DATA_DIR = Path("data")
CREDS_DIR = Path("creds")

_CRED_NAMES = (
    "schwab_creds.txt",
    "schwab_token.json",
    "tastytrade_creds.txt",
)
_DATA_GLOBS = (
    "my_option_events*.json",
    "gains_history*.json",
    "transactions*.json",
    "my_option_positions.json",
    "my_stock_positions.json",
    "my_option_superseded.json",
    "positions.json",
    "quotes_snapshot.json",
    "*_cache.json",
    "universe.json",
    "universe_dropped.json",
    "my_positions.txt",
    "reject_list.txt",
    "watchlist.txt",
    "favorites.txt",
)


def data_file(name: str) -> Path:
    return DATA_DIR / name


def creds_file(name: str) -> Path:
    return CREDS_DIR / name


def ensure_dirs() -> None:
    DATA_DIR.mkdir(exist_ok=True)
    CREDS_DIR.mkdir(exist_ok=True)


def prepare(path) -> Path:
    """Make the parent directory of a data/creds file, then return the path."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def migrate_layout() -> None:
    """Move leftover root working files into data/ and creds/ (once)."""
    ensure_dirs()
    for name in _CRED_NAMES:
        src, dst = Path(name), creds_file(name)
        if src.is_file() and not dst.exists():
            src.rename(dst)
    seen: set[Path] = set()
    for pattern in _DATA_GLOBS:
        for src in Path(".").glob(pattern):
            if not src.is_file() or src in seen:
                continue
            seen.add(src)
            dst = data_file(src.name)
            if not dst.exists():
                src.rename(dst)


def chdir_repo() -> None:
    """Use the repo root as cwd, then migrate any old root files."""
    import os
    os.chdir(REPO_ROOT)
    migrate_layout()
