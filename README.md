# LSO Tools

PyQt6 desktop apps and command-line tools for running a wheel strategy
(selling cash-secured puts, then covered calls if assigned):

- **LSO Stock Screener** — scans for candidates, prices their option chains, and
  grades each contract for wheel suitability.
- **LSO Returns** — syncs Schwab and tastytrade accounts (or imports a
  Thinkorswim statement) and tracks realized P&L, wheel cycles and weekly return
  on allocated capital.

Market data comes from Schwab and/or tastytrade over HTTPS. There is no local
terminal or daemon to run.

---

## Programs

Run these from the repo root with the virtualenv Python.

| Program | What it does |
|---|---|
| `run_screener.py` | Opens the LSO Stock Screener: Stock Scanner, Options Scanner, LSO Analysis. |
| `run_lso_returns.py` | Opens LSO Returns: positions, P&L, and weekly RoR. |
| `lso_position_sync.py` | Pulls current Schwab and tastytrade positions into `data/positions.json`. Watch list for briefs and roll checks. `--source auto\|schwab\|tastytrade`, `--stdout`. |
| `quotes_snapshot.py` | Quotes the given tickers, held stocks, option underlyings, and open short options. Writes `data/quotes_snapshot.json`. Reads `data/positions.json` when that file exists. `--source`, `-c` extra contracts, `--stdout`. |
| `python -m core.schwab_client login` | One-time Schwab browser login. Writes `creds/schwab_token.json`. Refresh about weekly. |
| `python -m core.tastytrade_client` | tastytrade smoke test: account endings, nicknames, position counts. Needs `creds/tastytrade_creds.txt`. |
| `python -m core.litigation_review TICKER ...` | Refreshes `litigation.json` from SEC filings for the named symbols and prints the entries. |
| `python -m unittest discover tests` | Runs the test suite. Tests use a temp working directory, so real `data/` and `creds/` files are left alone. |

Desktop launchers for the two GUI apps live in [`desktop/`](desktop/). See
the README there. They hard-code absolute paths, so edit them if the repo moves.

```bash
gui-env/bin/python run_screener.py
gui-env/bin/python run_lso_returns.py
gui-env/bin/python lso_position_sync.py
gui-env/bin/python quotes_snapshot.py
gui-env/bin/python -m core.schwab_client login
gui-env/bin/python -m core.tastytrade_client
gui-env/bin/python -m core.litigation_review MU UPST
gui-env/bin/python -m unittest discover tests
```

---

## File structure

Launchers and CLI tools chdir to the repo root, then read and write relative
paths. Working files live in `data/` and `creds/`. Those two folders are
gitignored. A first run moves leftover root working files into them.

```
lso-tools/
  README.md
  CLAUDE.md
  docs/grading.md
  durable-tags.json
  litigation.json
  schwab_creds.txt.example
  tastytrade_creds.txt.example
  run_screener.py
  run_lso_returns.py
  lso_position_sync.py
  quotes_snapshot.py
  candlestick-chart.png
  bar-chart-increasing.png
  core/
  gui/
  tests/
  desktop/
  data/          gitignored working files
  creds/         gitignored logins
  gui-env/       gitignored virtualenv
```

### Root

| Path | What it is |
|---|---|
| `README.md` | This file. |
| `CLAUDE.md` | Architecture notes for contributors. |
| `docs/grading.md` | How a contract is graded. |
| `durable-tags.json` | Hand-maintained risk tags, checked in. |
| `litigation.json` | Dated litigation cache, checked in. |
| `schwab_creds.txt.example` | Template for `creds/schwab_creds.txt`. |
| `tastytrade_creds.txt.example` | Template for `creds/tastytrade_creds.txt`. |
| `candlestick-chart.png` | Screener window icon. |
| `bar-chart-increasing.png` | LSO Returns window icon. |

### `core/` — shared library

| Path | What it is |
|---|---|
| `core/paths.py` | `data/` and `creds/` paths, repo chdir, leftover-file migrate. |
| `core/brokers.py` | Schwab and/or tastytrade quotes, positions, chains, in one shape. |
| `core/schwab_client.py` | Schwab API client and login. |
| `core/tastytrade_client.py` | tastytrade REST client. |
| `core/dxlink.py` | tastytrade DXLink price history. |
| `core/screener.py` | Universe build, price screen, technical filter, options filter. |
| `core/lso_analyzer.py` | LSO scores, grades, tags, litigation flags. |
| `core/litigation_review.py` | SEC filing review that fills `litigation.json`. |

### `gui/` — desktop UI

| Path | What it is |
|---|---|
| `gui/main_window.py` | Screener window and its three tabs. |
| `gui/stock_tab.py` | Stock Scanner. |
| `gui/options_tab.py` | Options Scanner. |
| `gui/lso_tab.py` | LSO Analysis. |
| `gui/workers.py` | Background scan threads. |
| `gui/data_source.py` | Auto / Schwab only / tastytrade only selector. |
| `gui/chart_window.py` | Price, Bollinger, RSI chart. |
| `gui/column_help.py` | Column and cell help text. |
| `gui/claude_dialog.py` | Export-for-Claude dialog. |
| `gui/portfolio_window.py` | Portfolio window, Sync accounts, Help. |
| `gui/positions_tab.py` | Positions and Closed tabs. |
| `gui/gains_tab.py` | P&L Chart and Weekly RoR. |
| `gui/account_store.py` | Per-account JSON files under `data/`. |
| `gui/ledger.py` | Append-only raw broker ledgers; positions and returns are derived from them. |
| `gui/schwab_import.py` | Schwab transactions → portfolio events. |
| `gui/tasty_import.py` | tastytrade transactions → portfolio events. |
| `gui/sharebook.py` | Average-cost share tracker. |
| `gui/filedialogs.py` | File dialogs that remember the last folder. |
| `gui/collapsible.py` | Collapsible group boxes. |
| `gui/sizing.py` | Labels that wrap instead of stretching the window. |

### `tests/`, `desktop/`

| Path | What it is |
|---|---|
| `tests/test_portfolio.py` | Portfolio statement, fees, capital, transfers, rolls. |
| `tests/test_screener.py` | Screener passes, universe, LSO grading, litigation. |
| `tests/test_quotes_snapshot.py` | Short-put roll targets. |
| `tests/test_brokers.py` | Broker quotes, positions, `--source` modes. |
| `tests/test_dxlink.py` | DXLink handshake and candle fetch. |
| `tests/test_paths.py` | `data/` / `creds/` migrate. |
| `tests/fakes.py` | Stub Schwab client and tastytrade session. |
| `desktop/lso-screener.desktop` | Launcher for `run_screener.py`. |
| `desktop/lso-returns.desktop` | Launcher for `run_lso_returns.py`. |
| `desktop/README.md` | How to install the launchers. |

### `data/` — working files (gitignored)

| Path | What it is |
|---|---|
| `data/my_option_events_<account>.json` | Wheel-cycle cash events, per account. |
| `data/gains_history_<account>.json` | Accumulated statement history, per account. |
| `data/positions.json` | Current Schwab + tastytrade book from `lso_position_sync.py`. |
| `data/quotes_snapshot.json` | Quotes and open shorts from `quotes_snapshot.py`. |
| `data/universe.json` | Saved scan universe. |
| `data/universe_dropped.json` | Universe rejects and the reason per symbol. |
| `data/watchlist.txt` | Optional ticker list, scanned through Import List. |
| `data/my_positions.txt` | Specify Stocks list. |
| `data/reject_list.txt` | Never-scan list for the Options Scanner. |
| `data/favorites.txt` | Tickers you've traded before and like. |
| `data/price_screen_cache.json` | Pass 1 results. |
| `data/tech_candidates_cache.json` | Pass 2 results. |
| `data/options_results_cache.json` | Options Scanner results. |
| `data/history_store_cache.json` | Per-symbol daily closes. |
| `data/weeklies_cache.json` | Weekly-options flags. |
| `data/iv_history_cache.json` | Near-ATM IV history. |
| `data/edgar_cik_cache.json` | SEC ticker → CIK map. |

To open LSO Returns on another computer, copy `data/`. Copy `creds/`
only if that machine should log in to Schwab or tastytrade.

### `creds/` — logins (gitignored)

| Path | What it is |
|---|---|
| `creds/schwab_creds.txt` | Schwab app key and secret. |
| `creds/schwab_token.json` | Cached Schwab OAuth token. Refresh about every 7 days. |
| `creds/tastytrade_creds.txt` | tastytrade personal OAuth grant, read scope. |

---

## Requirements

| | |
|---|---|
| **Python 3.12+** | 3.14 is what it's developed against |
| **Schwab developer account** | A registered app with **Market Data Production** access, from [developer.schwab.com](https://developer.schwab.com) |
| **tastytrade developer account** | Optional. A personal OAuth grant with the `read` scope, from [developer.tastytrade.com](https://developer.tastytrade.com) |

The Schwab token has account access as well as market data:
`lso_position_sync.py` and **Sync accounts** read positions and transactions
through the Accounts API. Nothing in the code places, replaces or cancels
orders. Treat `creds/schwab_token.json` as a trading credential.

## Setup

```bash
git clone <your-remote> lso-tools
cd lso-tools

python3 -m venv gui-env
gui-env/bin/pip install PyQt6 schwab-py yfinance pandas numpy matplotlib requests
```

Then create the credentials files:

```bash
mkdir -p creds
cp schwab_creds.txt.example creds/schwab_creds.txt
# fill in app_key and app_secret from your Schwab app

cp tastytrade_creds.txt.example creds/tastytrade_creds.txt
# fill in client_secret and refresh_token from your tastytrade grant
```

`creds/` is gitignored and never committed. The Schwab callback URL defaults
to `https://127.0.0.1`, which must match the one registered on your Schwab app.

### One-time Schwab login

```bash
gui-env/bin/python -m core.schwab_client login
```

This opens a browser; you approve, and Schwab redirects to a `https://127.0.0.1/...`
address that will fail to load — that's expected. Copy the **full URL from the
address bar** (it carries the `?code=...`) and paste it back at the prompt.

That writes `creds/schwab_token.json`. The access token refreshes itself;
the refresh token lasts about **7 days**, so expect to re-run this weekly. The
app says so plainly when it has lapsed.

tastytrade has no browser login. The personal grant's refresh token is
exchanged for an access token on each run.

## Running

```bash
gui-env/bin/python run_screener.py      # LSO Stock Screener
gui-env/bin/python run_lso_returns.py   # LSO Returns
```

---

## The screener

Three tabs, run left to right. Each writes a cache the next one reads.

### 1. Stock Scanner

Pick a **ticker source**:

- **Universe** — screens everything. Pass 1 filters the universe to a
  price range with batched quotes; Pass 2 pulls 180 days of history and
  measures RSI and BB%. Names outside the thresholds stay visible, greyed out,
  and do not go on to the Options Scanner.
- **Import List** — scans the tickers in a text file you pick.
- **Specify Stocks** — scans only the tickers in the one-line box
  (`data/my_positions.txt`). The price range and the RSI/BB% thresholds are
  *measured but not applied*, so every name comes back with its indicators
  whatever they say.

The universe is built from the SEC EDGAR listing, validated against the
selected broker, and saved to `data/universe.json`. Refresh it with **Update
Universe** when listings change — not routinely. A `data/watchlist.txt` file,
if present, is scanned only through **Import List**.

### 2. Options Scanner

Fetches live option chains for the stock scan's candidates and keeps strikes
whose **premium %** falls in your band. Premium % is measured against the capital
the trade ties up: premium ÷ strike for a put, ÷ share price for a covered call.

The **Reject List** here (`data/reject_list.txt`) drops symbols before any chain is
fetched, whichever ticker source produced them.

### 3. LSO Analysis

Grades each contract A–F for wheel suitability, combining company fundamentals
from yfinance with the contract's own numbers. **Every factor, its bands and the
reasoning behind it is documented in [`docs/grading.md`](docs/grading.md).**

The Notes column is the full derivation of each grade, in the order applied.
Right-click any column header — or any cell — for an explanation of that column.

**Export for Claude** copies the whole table as markdown; clicking a ticker opens
a price / Bollinger / RSI chart.

---

## LSO Returns

**Sync accounts** pulls transaction history and available cash from Schwab
and/or tastytrade for the accounts you tick. Schwab's API only covers the last
364 days, so keep an older TOS CSV import as the base, then re-sync. You can
also import a Thinkorswim **Account Statement** CSV (Positions tab → Import).
It reads the `Cash Balance` section for every option and stock trade, matches
fees, and reconstructs wheel cycles: put sold → rolled → expired, or assigned →
covered calls → shares sold.

Statements can overlap freely. Imports merge by multiplicity, so re-importing the
same file adds nothing while a statement covering new days tops up only what's
missing — and partial fills of one order are kept as the separate fills they are.

Tabs cover open positions and cycles, cumulative realized/unrealized P&L, and
weekly return on allocated capital. The **Help** menu explains how each figure is
derived. **Export for Chat** uses the same account ticks as Sync. Export
positions writes the live rows. Export transactions writes the stored ledger
rows. Each export is one CSV, and every row names its account.

One quirk worth knowing: a long-range statement export omits the `RAD` rows that
mark expiration and assignment, so settled cycles are inferred from their
expiration date instead. An assignment always attaches stock, which is what
distinguishes the two cases.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Schwab login expired" | Re-run `gui-env/bin/python -m core.schwab_client login` — the 7-day refresh token lapsed |
| Options Scanner says to run the Stock Scanner first | It reads `data/tech_candidates_cache.json`; run a stock scan |
| A scan slows mid-run | The broker rate-limited it; the limiter backs off and recovers on its own, and the log says so |
| `No module named PyQt6` | Run with `gui-env/bin/python`, not the system Python |
| IV/HV or the indicators are blank | The symbol needs ~20 daily closes; a very new listing won't have them |
| A launcher starts the app with no data | `Path=` is missing from the `.desktop` file — working files are relative to the repo root |

## For contributors

[`CLAUDE.md`](CLAUDE.md) describes the architecture: the screener pipeline, the
core library, and how the GUI tabs pass data. [`docs/grading.md`](docs/grading.md)
is the grading model. Keep both current alongside the code — the grading doc in
particular is the only place the scoring rationale is written down.
