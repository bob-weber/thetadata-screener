#!/usr/bin/env python3
"""Pull current Schwab and tastytrade positions into data/positions.json.

The file is a watch list for market briefs and roll checks: held stocks and
every equity option, labelled by account. quotes_snapshot.py reads it so a
roll check can quote chains from whichever broker is logged in, including
tastytrade chains for Schwab positions.

    <venv python> lso_position_sync.py
    <venv python> lso_position_sync.py --source tastytrade
    <venv python> lso_position_sync.py --stdout

Never prompts for login. Schwab uses the cached token; tastytrade uses
creds/tastytrade_creds.txt when it exists. --source schwab / tastytrade talks to
that broker alone.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from core.brokers import (  # noqa: E402
    POSITIONS_FILE, SOURCE_MODES, book_payload, fetch_book, open_sources)


def main() -> int:
    from core.paths import chdir_repo
    chdir_repo()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-o", "--out", default=str(POSITIONS_FILE),
                    help="output file (default: data/positions.json)")
    ap.add_argument("--stdout", action="store_true", help="print the JSON instead")
    ap.add_argument("--source", choices=SOURCE_MODES, default="auto",
                    help="auto (default): both brokers; schwab / tastytrade: "
                         "that broker only")
    args = ap.parse_args()

    src = open_sources(args.source)
    if not src.live() and not src.errors:
        print("No creds/tastytrade_creds.txt — --source tastytrade needs it "
              "(see tastytrade_creds.txt.example).", file=sys.stderr)
        return 1
    if not src.live():
        print("No broker logged in: "
              + "; ".join(f"{n}: {'; '.join(m)}" for n, m in src.errors.items()),
              file=sys.stderr)
        return 2 if src.schwab_login_expired else 1

    stocks, options = fetch_book(src)
    payload = book_payload(stocks, options, source_mode=args.source,
                           errors=src.errors)
    text = json.dumps(payload, indent=1)
    if args.stdout:
        print(text)
    else:
        from core.paths import prepare
        out = prepare(args.out)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(text)
        os.replace(tmp, out)
        accts = sorted({s["account"] for s in stocks} | {o["account"] for o in options})
        print(f"Wrote {args.out}: {len(stocks)} stock lot(s), "
              f"{len(options)} option(s) ({', '.join(accts) or 'none'})"
              + "".join(f", {n.upper()} FAILED" for n in src.errors),
              file=sys.stderr)
    if not stocks and not options and src.errors:
        return 2 if src.schwab_login_expired else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
