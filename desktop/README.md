# Desktop launchers

Freedesktop `.desktop` entries for pinning the GUI apps (LSO Screener,
LSO Returns) to the taskbar/app menu on Linux.

## Install

```bash
cp desktop/*.desktop ~/.local/share/applications/
update-desktop-database ~/.local/share/applications/
```

Then find "LSO Screener" / "LSO Returns" in the app menu and pin to the taskbar.

LSO Returns (`gui/portfolio_window.py`) uses `Path=` at the repo root, so it
reads the account history files there.

## Notes

- **Absolute paths**: `Exec`, `Path`, and `Icon` are hard-coded to the repo
  root. Edit them if the repo moves or you're on another machine.
- **`Path=` is required.** The launchers chdir to the repo root, then read
  `creds/` (Schwab token, tastytrade grant) and `data/` (account history, scan
  caches, ticker lists). Without `Path=` a taskbar launch starts in `$HOME`
  before that chdir, and a missing launcher Path can still confuse the desktop
  environment. Keep `Path=` pointed at the repo root.
- **`StartupWMClass`** matches `app.setDesktopFileName(...)` in `run_screener.py`
  / `run_lso_returns.py` so the running window binds to the pinned icon instead of
  a generic Python icon.
