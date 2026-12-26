import calendar
import csv
import io
import json
import re
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal, QThread
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QGroupBox,
    QTableWidget, QTableWidgetItem,
    QHeaderView, QLabel, QMessageBox,
    QAbstractItemView, QApplication,
)

from core.lso_analyzer import tags_for

from .filedialogs import open_path, save_path
from .account_store import (DEFAULT_ACCT, events_path, keep_unreadable,
                            ledger_path, list_accounts, write_json)
from .ledger import derive_screens, has_ledger, ingest_sync, load_ledger
from .sharebook import ShareBook

POSITIONS_FILE   = Path("data/my_option_positions.json")     # legacy cache, rebuilt from events
STOCKS_FILE      = Path("data/my_stock_positions.json")       # legacy cache, rebuilt from events
SUPERSEDED_FILE  = Path("data/my_option_superseded.json")     # legacy (pre-lifecycle), cleaned up

# ── Options column layout ──────────────────────────────────────────────────────
# (field, header, kind)   kind: "edit" = stored & editable, "calc" = computed,
#                                "hidden" = stored but not shown (used for calc)
_OPT_COLUMNS = [
    ("symbol",     "Symbol",            "edit"),
    ("market",     "Market",            "calc"),   # live underlying price (yfinance)
    ("opened",     "Opened",            "edit"),
    ("lifecycle",  "Lifecycle",         "edit"),   # Put → Assigned → Sold, etc.
    ("qty",        "Qty",               "edit"),
    ("unit",       "Unit",              "calc"),   # what Qty counts: contracts or shares
    ("strike",     "Strike",            "edit"),
    ("otm",        "OTM %",             "calc"),   # how far the strike is OTM vs Market; ITM is negative
    ("capital",    "Capital",           "calc"),   # at risk now; live rows only
    ("capital_pct","% of Book",         "calc"),
    ("premium",    "Premium ($)",       "edit"),   # total option premium collected (puts + calls)
    ("expiration", "Expiration",        "edit"),
    ("status",     "Status",            "edit"),
    ("weeks_held", "Weeks Held",        "calc"),
    ("fees",       "Fees",              "edit"),
    ("weekly_ror", "Avg Weekly RoR",    "calc"),
    # Target prices for a position that is (or may become) shares:
    #   Assn Price — what the shares cost at assignment (avg strike paid)
    #   Cost Basis — assignment price less the put premium
    #   Recovery   — cost basis less the call premium: the break-even exit price
    ("assn_price", "Assn/Buy Price",    "calc"),
    ("cost_basis", "Cost Basis",        "calc"),
    ("recovery",   "Recovery",          "calc"),
    # Last, so the stretched final column absorbs variable-length tag lists.
    ("tags",       "Tags",              "calc"),   # durable-tags.json risk tags
]
_OPT_FIELDS = [c[0] for c in _OPT_COLUMNS]

# Closed tab: finished cycles only. Market price, capital and the target prices
# describe a position you still hold, so they are left off; the same cost_basis
# field carries total P&L for a completed row.
_CLOSED_COLUMNS = [
    ("symbol",     "Symbol"),
    ("opened",     "Opened"),
    ("lifecycle",  "Lifecycle"),
    ("qty",        "Qty"),
    ("unit",       "Unit"),
    ("strike",     "Strike"),
    ("premium",    "Premium ($)"),
    ("expiration", "Ended"),
    ("status",     "Status"),
    ("weeks_held", "Weeks Held"),
    ("fees",       "Fees"),
    ("weekly_ror", "Avg Weekly RoR"),
    ("cost_basis", "P&L"),
    ("tags",       "Tags"),
]
_CLOSED_FIELDS = [c[0] for c in _CLOSED_COLUMNS]
_C_STATUS_COL  = _CLOSED_FIELDS.index("status")
_O_HDRS     = [c[1] for c in _OPT_COLUMNS]
_OPT_HIDDEN_COLS = [i for i, c in enumerate(_OPT_COLUMNS) if c[2] == "hidden"]

def _oc(field: str) -> int:
    return _OPT_FIELDS.index(field)

_O_SYM_COL       = _oc("symbol")
_O_MARKET_COL    = _oc("market")
_O_LIFECYCLE_COL = _oc("lifecycle")
_O_STRIKE_COL    = _oc("strike")
_O_OTM_COL       = _oc("otm")
_O_CB_COL        = _oc("cost_basis")
_O_OPENED_COL    = _oc("opened")
_O_EXP_COL       = _oc("expiration")
_O_STATUS_COL    = _oc("status")
_O_WEEKS_COL     = _oc("weeks_held")
_O_ROR_COL       = _oc("weekly_ror")
_O_PREMIUM_COL   = _oc("premium")

# Live statuses share a rank so a symbol's puts, shares/calls and summary row
# read as one group; _LIVE_LEG_SORT then orders them within the symbol.
_STATUS_SORT = {"Open": 0, "Holding": 0, "Blended": 0, "Closed": 2,
                "Called away": 3, "Assigned": 4, "Sold": 5, "Transferred": 5,
                "Expired": 6}
_LIVE_LEG_SORT = {"Open": 0, "Holding": 1, "Blended": 2}


def _row_sort_key(r: dict) -> tuple:
    """Wheel-cycle progression, then ticker, then a live symbol's legs in order."""
    status = r.get("status", "")
    # "opened" is MM/DD/YYYY; as a string 01/05/2027 sorts before 12/15/2026.
    return (_STATUS_SORT.get(status, 99), r.get("symbol", ""),
            _LIVE_LEG_SORT.get(status, 0),
            _parse_mdy(r.get("opened", "")) or date.min)


class _StatusItem(QTableWidgetItem):
    """Table item that sorts Status by wheel-cycle progression, not alphabetically.

    Carries the whole row key rather than just the status: Qt's sort is stable,
    so ties would otherwise fall back on whatever column was sorted last, and
    clicking the header could not put a symbol's legs back together.
    """
    def __init__(self, text: str, sort_key: tuple):
        super().__init__(text)
        self.sort_key = sort_key

    def __lt__(self, other):
        if isinstance(other, _StatusItem):
            return self.sort_key < other.sort_key
        return super().__lt__(other)


class _SymbolItem(QTableWidgetItem):
    """Closed-tab Symbol cell: sorts by ticker, then oldest cycle first.

    Sorting on the ticker text alone leaves a symbol's rows in whatever order
    the previous sort left them. Within one ticker the order stays oldest first
    whichever way the column is sorted: Qt sorts descending by swapping the
    comparison, so the within-ticker part is swapped back. (The Positions table
    doesn't use Qt sorting at all — see _grouped_order.)
    """
    def __init__(self, text: str, row: dict):
        super().__init__(text)
        opened = _parse_mdy(row.get("opened", ""))
        self.ticker  = row.get("symbol", "")
        # Blended's "— blended —" has no date; it sorts by its leg rank alone.
        self.leg_key = (_LIVE_LEG_SORT.get(row.get("status", ""), 0),
                        opened or date.min)

    def __lt__(self, other):
        if not isinstance(other, _SymbolItem):
            return super().__lt__(other)
        if self.ticker != other.ticker:
            return self.ticker < other.ticker
        table = self.tableWidget()
        desc = (table is not None and table.horizontalHeader().sortIndicatorOrder()
                == Qt.SortOrder.DescendingOrder)
        if desc:
            return other.leg_key < self.leg_key
        return self.leg_key < other.leg_key


def _sort_value(field: str, row: dict, prices: dict):
    """Comparable value of one cell for the grouped live sort; None = blank.

    Cells are display strings ('$28,800', '7.8%', '+12.00', '08/14/2026'), so
    they are read back as dates or numbers where they parse; text sorts after
    numbers and case-blind. '—' and empty cells are blank and always go last.
    """
    if field == "market":
        price = prices.get(row.get("symbol", ""))
        return (0, float(price)) if isinstance(price, (int, float)) else None
    if field == "otm":
        price = prices.get(row.get("symbol", ""))
        text = _fmt_otm(row, price)
        if not text or text == "…":
            return None
        try:
            return (0, float(text.split("/")[0].replace("%", "")))
        except ValueError:
            return None
    if field == "status":
        return (0, _LIVE_LEG_SORT.get(row.get("status", ""), 0))
    raw = str(row.get(field, "")).strip()
    if not raw or raw.startswith("—"):
        return None
    d = _parse_mdy(raw)
    if d is not None:
        return (0, d.toordinal())
    try:
        return (0, float(raw.replace("$", "").replace(",", "")
                         .replace("%", "").replace("+", "")))
    except ValueError:
        return (1, raw.lower())


def _grouped_order(rows: list[dict], field: str, desc: bool,
                   prices: dict) -> list[list[dict]]:
    """Live rows as ticker groups, sorted on ``field`` without splitting a ticker.

    Within a group the legs sort on the column (blanks last) and Blended stays
    at the bottom — it summarises the rows above it. Groups order by their
    leading row, so sorting on Expiration puts the ticker with the nearest
    expiration first; tickers break ties, and a group with no value goes last.
    Sorting on Symbol itself orders the groups by ticker and keeps each one's
    legs in their natural order (puts → shares → Blended, oldest first).
    """
    groups: dict[str, list[dict]] = {}
    for r in sorted(rows, key=_row_sort_key):
        groups.setdefault(r.get("symbol", ""), []).append(r)

    keyed = []
    for sym, g in groups.items():
        legs    = [r for r in g if r.get("status") != "Blended"]
        blended = [r for r in g if r.get("status") == "Blended"]
        if field == "symbol":
            keyed.append(((0, sym.lower()), sym, legs + blended))
            continue
        vals    = [(r, _sort_value(field, r, prices)) for r in legs]
        present = [rv for rv in vals if rv[1] is not None]
        present.sort(key=lambda rv: rv[1], reverse=desc)
        missing = [r for r, v in vals if v is None]
        head    = present[0][1] if present else None
        keyed.append((head, sym, [r for r, _ in present] + missing + blended))

    with_val = [k for k in keyed if k[0] is not None]
    no_val   = sorted((k for k in keyed if k[0] is None), key=lambda k: k[1])
    # Two stable passes: ticker always ascending as the tie-break, then value.
    with_val.sort(key=lambda k: k[1])
    with_val.sort(key=lambda k: k[0], reverse=desc)
    return [k[2] for k in with_val + no_val]


def _fmt_price(price) -> str:
    """Format a live underlying price; '…' means a fetch is still pending."""
    if price is None:
        return "…"
    try:
        return f"${float(price):,.2f}"
    except (TypeError, ValueError):
        return "…"


def _otm_pct(side: str, strike, price) -> float | None:
    """Price-denominated OTM%: put (price−strike)/price, call (strike−price)/price.

    Positive means out of the money; in the money is negative.
    """
    try:
        k = float(strike)
        px = float(price)
    except (TypeError, ValueError):
        return None
    if px == 0:
        return None
    if side == "P":
        return (px - k) / px * 100
    if side == "C":
        return (k - px) / px * 100
    return None


def _fmt_otm(row: dict, price) -> str:
    """OTM % for a live option row; blank when the row has no option strike."""
    side = row.get("_itm_side") or ""
    raw = str(row.get("strike") or "").strip()
    if not side or not raw or raw.startswith("—"):
        return ""
    if price is None:
        return "…"
    parts = []
    for bit in raw.split("/"):
        pct = _otm_pct(side, bit, price)
        if pct is None:
            return ""
        parts.append(f"{pct:.1f}%")
    return "/".join(parts)


class _PriceWorker(QThread):
    """Fetch current underlying prices via yfinance off the UI thread."""
    done = pyqtSignal(int, dict)   # (generation, {symbol: price})

    def __init__(self, symbols: list[str], generation: int):
        super().__init__()
        self._symbols    = symbols
        self._generation = generation

    def run(self):
        from core.screener import fetch_stock_prices
        try:
            rows = fetch_stock_prices(self._symbols)
        except Exception:
            rows = []
        self.done.emit(self._generation, {r["symbol"]: r["price"] for r in rows})


class PortfolioTab(QWidget):
    csv_imported    = pyqtSignal(str, str)   # (file path, account) after a successful import
    # Broker sync finished for one account: (account label, gains_tab dict)
    tasty_synced    = pyqtSignal(str, object)  # alias kept; prefer sync_finished
    sync_finished   = pyqtSignal(str, object)
    account_changed = pyqtSignal(str)        # account label text
    closed_count_changed = pyqtSignal(int)   # rows on the Closed tab, for its title
    status_changed  = pyqtSignal(str)        # status bar text

    def __init__(self):
        super().__init__()
        self._events, self._outcomes, self._account = [], {}, ""
        self._holdings: dict = {}   # newest statement's Equities snapshot
        self._available_cash: float | None = None  # last sync's free cash for trades
        self._exposure   = {}     # last _annotate_tags_and_capital() result
        self._range_sel  = None   # None → all time; int → days back; "custom"
        self._range_from = None   # ISO date string when custom
        self._range_to   = None
        self._price_cache   = {}    # {symbol: price} for the session
        self._price_workers = []    # keep refs so running threads aren't GC'd mid-run
        self._price_gen     = 0     # bumped per fetch; stale results are ignored
        self._setup_ui()

        # Wait out any in-flight price fetch on exit so a still-running QThread
        # isn't destroyed mid-run (which aborts the process).
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._stop_price_workers)

    def _stop_price_workers(self):
        for w in list(self._price_workers):
            w.wait(3000)

    def _read_events(self, acct: str) -> tuple[list[dict], dict]:
        """Load one account's events/outcomes (empty if it has none yet).

        A raw ledger is the source of truth when it exists. The events file
        is the fallback for an account that has only a statement import.
        """
        if has_ledger(acct):
            path = ledger_path(acct)
            try:
                events, outcomes, self._holdings, self._available_cash = (
                    load_account_book(acct))
                return events, outcomes
            except Exception as e:
                backup = keep_unreadable(path)
                QMessageBox.warning(
                    self, "Account file unreadable",
                    f"{path.name} could not be read ({e}).\n\nA copy was saved as "
                    f"{backup.name}. The account is shown empty; syncing the "
                    "account rebuilds it.")
                self._holdings = {}
                self._available_cash = None
                return [], {}
        path = events_path(acct)
        if path.exists():
            try:
                events, outcomes, self._holdings, self._available_cash = (
                    _load_account_file(path))
                return events, outcomes
            except Exception as e:
                # An empty account would be saved over this on the next
                # import, losing the history — keep a copy and say so.
                backup = keep_unreadable(path)
                QMessageBox.warning(
                    self, "Account file unreadable",
                    f"{path.name} could not be read ({e}).\n\nA copy was saved as "
                    f"{backup.name}. The account is shown empty; importing a "
                    "full-history statement rebuilds it.")
        self._holdings = {}
        self._available_cash = None
        return [], {}

    def _save_events(self):
        payload = {
            "account":  self._account,
            "events":   self._events,
            "outcomes": {_outcome_key(k): v for k, v in self._outcomes.items()},
            "holdings": self._holdings,
        }
        if self._available_cash is not None:
            payload["available_cash"] = self._available_cash
        write_json(events_path(self._account), payload)

    def available_cash(self) -> float | None:
        """Free cash for new trades from the last broker sync, or None."""
        return self._available_cash

    def load_account(self, acct: str):
        """Switch the active account: load its events and rebuild the table."""
        self._account = acct
        if acct:
            self._events, self._outcomes = self._read_events(acct)
        else:
            self._events, self._outcomes, self._holdings = [], {}, {}
            self._available_cash = None
        self._rebuild_options_table()
        self.account_changed.emit(self._account)

    def apply_range(self, sel, date_from: str | None = None, date_to: str | None = None):
        """Shared time-range filter (sel: None=all, int=days back, 'custom')."""
        # The same range again (an account switch re-applies it right after the
        # load already drew with it) would only redo the work.
        def _key(s, f, t):
            return (s, f, t) if s == "custom" else (s,)
        if _key(sel, date_from, date_to) == _key(self._range_sel, self._range_from, self._range_to):
            return
        self._range_sel  = sel
        self._range_from = date_from
        self._range_to   = date_to
        self._rebuild_options_table()

    def _rebuild_options_table(self):
        from datetime import timedelta
        rows = _reconstruct_wheels(self._events, self._outcomes, self._holdings)

        # Date-range filter — active (Open/Holding) positions always shown.
        # "opened" is MM/DD/YYYY and the bounds are ISO, so compare as ISO:
        # comparing the raw strings put every closed row outside any range.
        sel = self._range_sel
        active = ("Open", "Holding", "Blended")

        def _opened_iso(r):
            d = _parse_mdy(r["opened"])
            return d.isoformat() if d else ""

        if sel == "custom" and self._range_from and self._range_to:
            rows = [r for r in rows
                    if r["status"] in active
                    or self._range_from <= _opened_iso(r) <= self._range_to]
        elif isinstance(sel, int):
            cutoff = (date.today() - timedelta(days=sel)).isoformat()
            rows = [r for r in rows
                    if r["status"] in active or _opened_iso(r) >= cutoff]

        # Exposure is measured on what's on screen — with a range filter active
        # the table is the book you're looking at, and the panel must agree with
        # it. Live positions are never filtered out, so the total is unaffected.
        self._exposure = _annotate_tags_and_capital(rows)
        self._render_exposure()

        rows.sort(key=_row_sort_key)
        live   = [r for r in rows if r["status"] in active]
        closed = [r for r in rows if r["status"] not in active]
        self._live_rows = live
        self._render_live()
        self._fill_table(self._closed_table, _CLOSED_FIELDS, closed, _C_STATUS_COL)
        self.closed_count_changed.emit(len(closed))
        self._refresh_market_prices()

    def _fill_table(self, table, fields, rows, status_col):
        """Refill a Qt-sorted table, keeping whatever sort the user chose.

        Status ascending is the default only until a header is clicked; a
        rebuild (range change, import) re-applies the current indicator.
        """
        header = table.horizontalHeader()
        if header.isSortIndicatorShown() and getattr(table, "_sorted_once", False):
            col, order = header.sortIndicatorSection(), header.sortIndicatorOrder()
        else:
            col, order = status_col, Qt.SortOrder.AscendingOrder
            table._sorted_once = True
        table.setSortingEnabled(False)
        table.blockSignals(True)
        table.setRowCount(0)
        for r in rows:
            self._insert_option_row(r, table, fields)
        table.blockSignals(False)
        header.setSortIndicator(col, order)
        table.setSortingEnabled(True)       # sorts once, on the indicator
        table.resizeColumnsToContents()

    def _render_live(self):
        """Fill the Positions table in grouped order, one Symbol cell per ticker.

        Qt's own sorting is off for this table: it orders rows one at a time
        and cannot keep a ticker's rows together, and it would scatter the row
        spans. The header still shows and flips the indicator; each change
        re-renders from the row dicts.
        """
        table  = self._opt_table
        header = table.horizontalHeader()
        field  = _OPT_FIELDS[header.sortIndicatorSection()]
        desc   = header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
        groups = _grouped_order(self._live_rows, field, desc, self._price_cache)

        table.blockSignals(True)
        table.clearSpans()
        table.setRowCount(0)
        for g in groups:
            start = table.rowCount()
            for r in g:
                self._insert_option_row(r, table, _OPT_FIELDS)
            if len(g) > 1:
                # Every row keeps its own Symbol/Market item (export and the
                # price refresh read them per row); the span shows the first.
                for col in (_O_SYM_COL, _O_MARKET_COL):
                    table.setSpan(start, col, len(g), 1)
            for col in (_O_SYM_COL, _O_MARKET_COL):
                it = table.item(start, col)
                if it is not None:
                    it.setTextAlignment((Qt.AlignmentFlag.AlignLeft if col == _O_SYM_COL
                                         else Qt.AlignmentFlag.AlignRight)
                                        | Qt.AlignmentFlag.AlignVCenter)
            sym_it = table.item(start, _O_SYM_COL)
            if sym_it is not None:
                f = sym_it.font()
                f.setBold(True)
                sym_it.setFont(f)
        table.blockSignals(False)
        table.resizeColumnsToContents()

    def _on_live_sort_changed(self, _section: int, _order):
        self._render_live()

    def closed_widget(self) -> QWidget:
        """The Closed tab's page. Owned here, since both tables come from one
        reconstruction; the window only decides where it is shown."""
        return self._closed_page

    # ── Tag exposure ──────────────────────────────────────────────────────────

    def _render_exposure(self):
        exp = self._exposure or {}
        total = exp.get("total", 0.0)
        if not total:
            self._exposure_label.setText(
                "<i>No live positions — nothing at risk to concentrate.</i>")
            return

        # A symbol can carry several tags, so its capital counts under each and
        # the percentages deliberately sum past 100%. Said outright, because a
        # column of percentages that doesn't add up otherwise reads as a bug.
        parts = []
        for tag, cap, pct in exp.get("by_tag", []):
            colour = "#8a0000" if pct >= 30 else ("#8a3300" if pct >= 20 else "#333333")
            parts.append(
                f"<span style='color:{colour}'><b>{tag}</b> "
                f"${cap:,.0f} ({pct:.1f}%)</span>"
            )
        html = (f"<b>${total:,.0f}</b> at risk across "
                f"{len(exp.get('by_symbol', []))} symbols &nbsp;·&nbsp; "
                + " &nbsp;|&nbsp; ".join(parts))
        if exp.get("untagged"):
            html += ("<br><span style='color:#8a3300'>Not in durable-tags.json: "
                     + ", ".join(exp["untagged"]) + "</span>")
        html += ("<br><span style='color:grey;font-size:11px'>Tags overlap, so "
                 "these sum past 100% — each is the share of capital carrying "
                 "that tag.</span>")
        self._exposure_label.setText(html)

    def export_for_chat(self, accounts: list[str] | None = None):
        """Write live positions + tag exposure to a CSV, for uploading to a chat.

        ``accounts`` picks which accounts go in (default: the one on screen).
        One Positions table and one Tag Exposure table cover every ticked
        account; each row names its account. % of Book stays measured against
        that account alone. With more than one account, a final Tag Exposure
        section covers them all together.
        """
        accounts = [a for a in (accounts or [self._account]) if a]
        if not accounts:
            QMessageBox.information(self, "Export", "No account to export.")
            return

        # Opens where the last export went — shared by every account.
        path = save_path(self, "portfolio", "export_dir", "Export positions for chat",
                         f"positions-{date.today()}.csv",
                         "CSV files (*.csv);;All files (*)")
        if not path:
            return

        books, skipped = [], []
        for acct in accounts:
            if acct == self._account:
                events, outcomes, holdings = self._events, self._outcomes, self._holdings
            else:
                try:
                    events, outcomes, holdings, _ = load_account_book(acct)
                except Exception:
                    skipped.append(acct)       # unreadable; the account view says why
                    continue
            books.append((acct, _reconstruct_wheels(events, outcomes, holdings)))

        try:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                n_live = write_chat_export(fh, books)
        except OSError as e:
            QMessageBox.warning(self, "Export", f"Could not write {path}:\n{e}")
            return

        msg = (f"Exported {n_live} live position(s) and tag exposure from "
               f"{len(books)} account(s) to {path}")
        if skipped:
            msg += f" — skipped unreadable: {', '.join(skipped)}"
        self.status_changed.emit(msg)

    def export_transactions(self, accounts: list[str] | None = None):
        """Write the stored ledger rows for ``accounts`` to one CSV.

        Same account choice as the positions export. Each stored broker row is
        one CSV row, with nested fields written as JSON. The file is read from
        the ledger; it does not sync.
        """
        accounts = [a for a in (accounts or [self._account]) if a]
        if not accounts:
            QMessageBox.information(self, "Export", "No account to export.")
            return

        path = save_path(self, "portfolio", "export_dir",
                         "Export transactions for chat",
                         f"transactions-{date.today()}.csv",
                         "CSV files (*.csv);;All files (*)")
        if not path:
            return

        books, skipped = [], []
        for acct in accounts:
            if not has_ledger(acct):
                skipped.append(acct)
                continue
            try:
                data = load_ledger(acct)
            except Exception:
                skipped.append(acct)
                continue
            books.append((acct, data.get("source") or "",
                          list(data.get("transactions") or [])))

        if not books:
            QMessageBox.information(
                self, "Export",
                "None of the ticked accounts has a stored ledger.")
            return

        try:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                n_rows = write_transactions_export(fh, books)
        except OSError as e:
            QMessageBox.warning(self, "Export", f"Could not write {path}:\n{e}")
            return

        msg = (f"Exported {n_rows} transaction(s) from "
               f"{len(books)} account(s) to {path}")
        if skipped:
            msg += f" — skipped, no ledger: {', '.join(skipped)}"
        self.status_changed.emit(msg)

    # ── Live market prices ──────────────────────────────────────────────────────

    def _refresh_market_prices(self):
        """Fetch current underlying prices (uncached symbols only) in the background."""
        symbols = set()
        for r in range(self._opt_table.rowCount()):
            it = self._opt_table.item(r, _O_SYM_COL)
            if it and it.text().strip():
                symbols.add(it.text().strip().upper())
        missing = sorted(s for s in symbols if s not in self._price_cache)
        if not missing:
            return
        self._price_gen += 1
        worker = _PriceWorker(missing, self._price_gen)
        worker.done.connect(self._on_prices_loaded)
        worker.finished.connect(lambda w=worker: self._price_workers.remove(w)
                                if w in self._price_workers else None)
        self._price_workers.append(worker)
        worker.start()

    def _on_prices_loaded(self, generation: int, prices: dict):
        if generation != self._price_gen:
            return                                  # superseded by a newer fetch
        self._price_cache.update(prices)
        self._render_live()

    # ── UI ────────────────────────────────────────────────────────────────────

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setSpacing(6)

        hint = QLabel(
            "Live wheel cycles (Put → Assigned → … ), one per line; finished ones "
            "are on the Closed tab. RoR includes all premiums net of fees. "
            "Derived from imported TOS statements."
        )
        hint.setStyleSheet("color: grey; font-size: 11px;")
        root.addWidget(hint)

        self._opt_table = self._make_table(_O_HDRS)
        for ci in _OPT_HIDDEN_COLS:
            self._opt_table.setColumnHidden(ci, True)
        # Grouped sort (see _render_live): Qt sorting off, header indicator kept.
        self._live_rows: list[dict] = []
        self._opt_table.setSortingEnabled(False)
        _oh = self._opt_table.horizontalHeader()
        _oh.setSectionsClickable(True)
        _oh.setSortIndicatorShown(True)
        _oh.setSortIndicator(_O_SYM_COL, Qt.SortOrder.AscendingOrder)
        _oh.sortIndicatorChanged.connect(self._on_live_sort_changed)
        root.addWidget(self._opt_table, 1)

        # The Closed tab's page — finished cycles, kept off the live table.
        self._closed_page = QWidget()
        cl = QVBoxLayout(self._closed_page)
        cl.setSpacing(6)
        chint = QLabel(
            "Completed wheel cycles: expired, closed, sold or called away. "
            "P&L is all premiums + stock outcome, net of fees. "
            "Filtered by the Range selector on the date each cycle opened."
        )
        chint.setStyleSheet("color: grey; font-size: 11px;")
        cl.addWidget(chint)
        self._closed_table = self._make_table([c[1] for c in _CLOSED_COLUMNS])
        cl.addWidget(self._closed_table, 1)

        self._exposure_box = QGroupBox("Tag exposure — live positions")
        ebox = QVBoxLayout(self._exposure_box)
        ebox.setContentsMargins(8, 4, 8, 6)
        self._exposure_label = QLabel("—")
        self._exposure_label.setTextFormat(Qt.TextFormat.RichText)
        self._exposure_label.setWordWrap(True)
        ebox.addWidget(self._exposure_label)
        root.addWidget(self._exposure_box)

    # ── shared helpers ────────────────────────────────────────────────────────

    def _make_table(self, headers: list[str]) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setSortingEnabled(True)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        hdr = table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        hdr.setStretchLastSection(True)
        table.verticalHeader().setVisible(False)
        return table

    def _make_item(self, text: str, editable: bool = True) -> QTableWidgetItem:
        item = QTableWidgetItem(text)
        if not editable:
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        return item

    # ── Options rows ──────────────────────────────────────────────────────────

    def _insert_option_row(self, data: dict | None = None, table=None,
                           fields=None) -> int:
        """Insert one derived lifecycle row (all fields supplied; read-only)."""
        table  = table if table is not None else self._opt_table
        fields = fields or _OPT_FIELDS
        row = table.rowCount()
        table.insertRow(row)
        d = data or {}
        for ci, field in enumerate(fields):
            if field == "market":
                price = self._price_cache.get(d.get("symbol", ""))
                item = self._make_item(_fmt_price(price), editable=False)
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            elif field == "otm":
                price = self._price_cache.get(d.get("symbol", ""))
                item = self._make_item(_fmt_otm(d, price), editable=False)
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            elif field == "status":
                val = str(d.get(field, ""))
                item = _StatusItem(val, _row_sort_key(d))
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            elif field == "symbol":
                item = _SymbolItem(str(d.get(field, "")), d)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            else:
                item = self._make_item(str(d.get(field, "")), editable=False)
            table.setItem(row, ci, item)
        return row

    # ── persistence ───────────────────────────────────────────────────────────

    # ── CSV / tastytrade import ───────────────────────────────────────────────

    def _merge_events(self, target: str, new_events: list[dict],
                      new_outcomes: dict, holdings: dict | None = None
                      ) -> tuple[int, int, bool]:
        """Merge events/outcomes into ``target``'s bucket. Returns
        (added_events, upgraded, switched_account)."""
        switched = bool(self._account and target != self._account)
        if target != self._account:
            self._account = target
            self._events, self._outcomes = self._read_events(target)

        by_uid: dict[tuple, list[dict]] = {}
        for e in self._events:
            by_uid.setdefault(_event_uid(e), []).append(e)
        upgraded = 0
        for e in new_events:
            for old in by_uid.get(_event_uid(e), ()):
                missing = [k for k in ("action", "roll", "close_exp",
                                       "time", "effect", "orderId")
                           if k in e and k not in old]
                if missing:
                    old.update({k: e[k] for k in missing})
                    upgraded += 1

        # Accumulate cash events across imports by MAX multiplicity per uid.
        # A statement is complete for its date range, so identical partial fills
        # within one statement are kept, while overlapping statements (which
        # repeat the same fills) don't double-count.
        # Identical fills can still carry different fees (one pays the
        # commission, its twin doesn't), so every fill is kept in order rather
        # than copying the first one — and stored twins take the statement's
        # fees fill for fill, which repairs histories imported before this.
        existing: dict[tuple, list[dict]] = {}
        for e in self._events:
            existing.setdefault(_event_uid(e), []).append(e)
        incoming: dict[tuple, list[dict]] = {}
        for e in new_events:
            incoming.setdefault(_event_uid(e), []).append(e)

        added_evs = 0
        for uid, fills in incoming.items():
            have = existing.get(uid, [])
            for old, new in zip(have, fills):
                if old.get("fees") != new.get("fees"):
                    old["fees"] = new.get("fees", 0.0)
                    upgraded += 1
            for new in fills[len(have):]:
                self._events.append(new)
                added_evs += 1

        # A roll shown as one row here and as two legs in an overlapping
        # statement has different uids, so the merge above keeps both.
        added_evs -= _drop_split_roll_duplicates(self._events)
        added_evs -= _drop_duplicate_assignments(self._events)

        self._outcomes.update(new_outcomes)
        if holdings and holdings.get("equities") is not None:
            asof = _parse_mdy(holdings.get("asof", ""))
            cur = _parse_mdy(self._holdings.get("asof", "")) if self._holdings else None
            if asof and (cur is None or asof >= cur):
                self._holdings = holdings
        self._save_events()
        self._rebuild_options_table()
        return added_evs, upgraded, switched

    def import_csv(self):
        path = open_path(self, "portfolio", "import_dir", "Import TOS Account Statement",
                         "CSV files (*.csv);;All files (*)")
        if not path:
            return

        rows = list(csv.reader(io.StringIO(
            Path(path).read_text(encoding="utf-8-sig", errors="replace"))))
        account      = (_parse_account(rows) or "").strip()
        new_events   = _collect_cash_events(rows)
        new_outcomes = _build_rad_outcomes(rows)
        stks = _parse_equities(rows)

        if not new_events and not stks:
            QMessageBox.warning(self, "Import", "No option or equity positions found.")
            return

        # Route to the statement's own account bucket. Importing a different
        # account's statement loads (or creates) that account and merges into it,
        # never discarding the account we were previously viewing.
        target = account or self._account or DEFAULT_ACCT
        if has_ledger(target):
            self.status_changed.emit(
                f"{target}: the transaction ledger is the source of truth; "
                "a statement import was not applied.")
            return
        asof = _snapshot_asof(rows, new_events)
        holdings = None
        if asof:
            equities = {}
            for h in stks:
                try:
                    equities[h["symbol"]] = {"shares": float(h["shares"]),
                                             "price":  float(h["cost_basis"])}
                except (KeyError, ValueError):
                    continue
            holdings = {"asof": asof.strftime("%m/%d/%Y"), "equities": equities}

        added_evs, upgraded, _switched = self._merge_events(
            target, new_events, new_outcomes, holdings)

        opt_rows = self._opt_table.rowCount() + self._closed_table.rowCount()
        note = (f"{self._account}: imported {added_evs} new event(s) → "
                f"{opt_rows} cycle(s).")
        if upgraded:
            note += f" Upgraded {upgraded} stored event(s)."
        self.status_changed.emit(note)
        self.account_changed.emit(self._account)
        self.csv_imported.emit(path, self._account)

    def import_sync_bundle(self, bundle: dict, *, source: str = "broker") -> str:
        """Store one broker-sync bundle; returns a status note.

        A bundle that carries the raw ``transactions`` list is appended to
        that account's ledger, and the screens are rebuilt from the ledger.
        A bundle without raw rows still merges reshaped events, so an older
        caller keeps working.
        """
        target = bundle["label"]
        if "transactions" in bundle:
            ledger_source = bundle.get("source") or (
                "tastytrade" if source == "tastytrade" else "schwab")
            added, skipped, total = ingest_sync(
                target, ledger_source, bundle.get("transactions") or [],
                bundle.get("holdings"), bundle.get("available_cash"),
                synced_at=bundle.get("synced_at"))
            if target != self._account:
                self._account = target
            self._events, self._outcomes = self._read_events(target)
            self._save_events()
            self._rebuild_options_table()
            opt_rows = self._opt_table.rowCount() + self._closed_table.rowCount()
            note = (f"{target}: appended {added} new transaction(s), "
                    f"{total} stored, {opt_rows} cycle(s).")
            if skipped:
                note += f" Skipped {skipped} row(s) with no id."
            if self._available_cash is not None:
                note += f" Available cash ${self._available_cash:,.0f}."
            if bundle.get("warning"):
                note += " " + bundle["warning"]
            self.status_changed.emit(note)
            self.account_changed.emit(self._account)
            from .ledger import derive_gains
            gains = derive_gains(target)
            self.sync_finished.emit(self._account, gains)
            self.tasty_synced.emit(self._account, gains)
            return note

        added, upgraded, _switched = self._merge_events(
            target, bundle["events"], bundle["outcomes"], bundle.get("holdings"))
        if "available_cash" in bundle:
            cash = bundle["available_cash"]
            try:
                self._available_cash = (
                    None if cash is None else float(cash))
            except (TypeError, ValueError):
                self._available_cash = None
            self._save_events()
        opt_rows = self._opt_table.rowCount() + self._closed_table.rowCount()
        note = (f"{target}: {bundle.get('tx_count', 0)} {source} row(s) → "
                f"{added} new event(s), {opt_rows} cycle(s).")
        if upgraded:
            note += f" Upgraded {upgraded} stored event(s)."
        if self._available_cash is not None:
            note += f" Available cash ${self._available_cash:,.0f}."
        self.status_changed.emit(note)
        self.account_changed.emit(self._account)
        gains = bundle.get("gains") or {}
        self.sync_finished.emit(self._account, gains)
        self.tasty_synced.emit(self._account, gains)  # backwards-compatible
        return note

    def import_tasty_bundle(self, bundle: dict) -> str:
        """Merge one tastytrade sync bundle; returns a status note."""
        return self.import_sync_bundle(bundle, source="tastytrade")

    def _reset_data(self):
        """Wipe the active account's stored events (no confirmation)."""
        self._live_rows = []
        self._opt_table.clearSpans()
        for table in (self._opt_table, self._closed_table):
            table.blockSignals(True)
            table.setRowCount(0)
            table.blockSignals(False)
        self.closed_count_changed.emit(0)
        if self._account:
            events_path(self._account).unlink(missing_ok=True)
            ledger_path(self._account).unlink(missing_ok=True)
        POSITIONS_FILE.unlink(missing_ok=True)
        STOCKS_FILE.unlink(missing_ok=True)
        SUPERSEDED_FILE.unlink(missing_ok=True)
        self._events, self._outcomes, self._holdings = [], {}, {}
        self._available_cash = None
        self._exposure = {}
        self._render_exposure()

    def clear_all(self):
        """Erase the active account's stored history."""
        acct = self._account
        self._reset_data()
        self.status_changed.emit(f"Cleared account {acct}." if acct else "Cleared.")


# ── TOS CSV parsing ───────────────────────────────────────────────────────────

# Month abbreviation → number  (JAN→1 … DEC→12)
_MONTH = {m.upper(): i for i, m in enumerate(calendar.month_abbr) if m}

# Section headers that end the Options block

# Cash Balance TRD description patterns
# Calendar roll: "SOLD -4 CALENDAR GAP 100 (Weeklys) 29 MAY 26/22 MAY 26 22 PUT @.67 CBOE"
_TRD_CAL_RE = re.compile(
    r'(?:SOLD|BOT)\s+\S+\s+CALENDAR\s+([A-Z]{1,10})\s+100'
    r'.*?(\d{1,2}\s+[A-Z]{3}\s+\d{2,4})'   # TO-OPEN expiration
    r'/(\d{1,2}\s+[A-Z]{3}\s+\d{2,4})'      # TO-CLOSE expiration
    r'\s+([\d.]+)\s+(PUT|CALL)',
    re.IGNORECASE,
)
# Diagonal roll — like a calendar but the strike moves too, so it carries a
# to-open and a to-close strike:
# "SOLD -2 DIAGONAL ICE 100 18 DEC 26/31 JUL 26 140/130 CALL @2.00 CBOE"
_TRD_DIAG_RE = re.compile(
    r'(?:SOLD|BOT)\s+\S+\s+DIAGONAL\s+([A-Z]{1,10})\s+100'
    r'.*?(\d{1,2}\s+[A-Z]{3}\s+\d{2,4})'   # TO-OPEN expiration
    r'/(\d{1,2}\s+[A-Z]{3}\s+\d{2,4})'      # TO-CLOSE expiration
    r'\s+([\d.]+)/([\d.]+)\s+(PUT|CALL)',   # TO-OPEN / TO-CLOSE strike
    re.IGNORECASE,
)
# Vertical spread — one expiration, two strikes:
# "BOT +3 VERTICAL DVN 100 (Weeklys) 26 JUN 26 43/43.5 CALL @.26 CBOE"
_TRD_VERT_RE = re.compile(
    r'(?:SOLD|BOT)\s+\S+\s+VERTICAL\s+([A-Z]{1,10})\s+100'
    r'.*?(\d{1,2}\s+[A-Z]{3}\s+\d{2,4})'
    r'\s+([\d.]+)/([\d.]+)\s+(PUT|CALL)',
    re.IGNORECASE,
)
# Single leg: "SOLD -2 KTOS 100 (Weeklys) 22 MAY 26 50 PUT @.71 CBOE"
_TRD_SINGLE_RE = re.compile(
    r'(?:SOLD|BOT)\s+\S+\s+([A-Z]{1,10})\s+100'
    r'.*?(\d{1,2}\s+[A-Z]{3}\s+\d{2,4})'
    r'\s+([\d.]+)\s+(PUT|CALL)',
    re.IGNORECASE,
)


def _parse_mdy(s: str) -> date | None:
    """Parse 'MM/DD/YYYY' (or M/D/YY) → date, or None."""
    parts = s.strip().split("/")
    if len(parts) != 3:
        return None
    try:
        m, d, y = (int(p) for p in parts)
        if y < 100:
            y += 2000
        return date(y, m, d)
    except ValueError:
        return None


def _norm_strike(s: str) -> str:
    """Normalize strike to a canonical string ('22.0' and '22' both → '22')."""
    try:
        return str(float(s.strip())).rstrip("0").rstrip(".")
    except ValueError:
        return s.strip()


def _parse_exp(exp: str) -> str:
    """Convert TOS expiration to MM/DD/YYYY.
    '29 MAY 26' → '05/29/2026'   '5/22/26' → '05/22/2026'
    """
    parts = exp.strip().split()
    if len(parts) == 3:
        day, mon, yr = parts
        mn = _MONTH.get(mon.upper())
        if mn:
            yr_i = int(yr)
            if yr_i < 100:
                yr_i += 2000
            return f"{mn:02d}/{int(day):02d}/{yr_i}"
    slash = exp.split("/")
    if len(slash) == 3 and len(slash[2]) == 2:
        slash[2] = "20" + slash[2]
    return "/".join(slash) if len(slash) == 3 else exp










def _build_rad_outcomes(rows: list[list[str]]) -> dict[tuple, str]:
    """Parse Cash Balance RAD rows → {key: 'Expired' | 'Assigned'}."""
    rad_re = re.compile(
        r'Removed due to (Assignment|Expiration) (PUT|CALL).*?\$([\d.]+) '
        r'EXP (\d{1,2}/\d{1,2}/\d{2}):\s*(?:ASG|EXP):?\s*[\d.]+\s+([A-Z]+)\s+100',
        re.IGNORECASE)
    out: dict[tuple, str] = {}
    in_cb = False
    for row in rows:
        cells = [c.strip().strip('"') for c in row]
        if not cells:
            continue
        if cells[0] == "Cash Balance":
            in_cb = True
            continue
        if cells[0] == "Account Trade History":
            break
        if in_cb and len(cells) > 4 and cells[2] == "RAD":
            m = rad_re.search(cells[4])
            if m:
                outcome, typ, strike, exp, sym = m.groups()
                key = (sym.upper(), _parse_exp(exp), _norm_strike(strike), typ.upper())
                out[key] = "Assigned" if outcome.upper() == "ASSIGNMENT" else "Expired"
    return out


# ── Wheel lifecycle reconstruction ──────────────────────────────────────────────

_OPT_QTY_RE  = re.compile(r'\b(SOLD|BOT)\s+([+-]?\d+)', re.IGNORECASE)
_STK_DESC_RE = re.compile(
    r'(BOT|SOLD)\s+([+-]?\d+(?:\.\d+)?)\s+([A-Z]+)\s+(@|UPON)', re.IGNORECASE)


def _money(s: str) -> float:
    s = s.strip().replace(",", "").replace("$", "")
    if not s:
        return 0.0
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        return -float(s) if neg else float(s)
    except ValueError:
        return 0.0


def _collect_cash_events(rows: list[list[str]]) -> list[dict]:
    """Parse Cash Balance into per-symbol option-premium and stock events (dollars)."""
    events: list[dict] = []
    in_cb = False
    for row in rows:
        cells = [c.strip().strip('"') for c in row]
        if not cells:
            continue
        if cells[0] == "Cash Balance":
            in_cb = True
            continue
        if cells[0] == "Account Trade History":
            break
        if not in_cb or len(cells) < 8:
            continue

        d = _parse_mdy(cells[0])
        if d is None:
            continue
        date_str = f"{d.month:02d}/{d.day:02d}/{d.year}"
        typ    = cells[2]
        desc   = cells[4] if len(cells) > 4 else ""
        fees   = (abs(_money(cells[5])) + abs(_money(cells[6]))) if len(cells) > 6 else 0.0
        amount = _money(cells[7])

        if typ == "TRD" and re.search(r'\b(PUT|CALL)\b', desc, re.IGNORECASE):
            # Specific spread shapes first: the single-leg pattern can't match
            # them (the symbol slot would have to be DIAGONAL/VERTICAL), so
            # without these the row is skipped and its cash never lands.
            close_strike = close_exp = None
            cal  = _TRD_CAL_RE.search(desc)
            diag = None if cal else _TRD_DIAG_RE.search(desc)
            vert = None if (cal or diag) else _TRD_VERT_RE.search(desc)
            m = cal or diag or vert or _TRD_SINGLE_RE.search(desc)
            if not m:
                continue
            if diag:
                sym, exp, close_exp, strike, close_strike, otyp = m.groups()
            elif cal:
                sym, exp, close_exp, strike, otyp = m.groups()
            elif vert:
                sym, exp, strike, close_strike, otyp = m.groups()
            else:
                sym, exp, strike, otyp = m.groups()
            roll = cal or diag           # both close one leg and open another
            qm  = _OPT_QTY_RE.search(desc)
            qty = abs(int(qm.group(2))) if qm else 0
            ev = {
                "sym": sym.upper(), "date": date_str, "kind": "opt",
                "otype": otyp.upper(), "amount": round(amount, 2), "fees": round(fees, 2),
                "strike": _norm_strike(strike), "exp": _parse_exp(exp.strip()), "qty": qty,
                # Direction and roll-ness decide whether a leg opens or closes
                # contracts; without them a buy-to-close reads as another sale.
                "action": qm.group(1).upper() if qm else "SOLD",
                "roll": roll is not None,
            }
            if close_exp is not None:
                ev["close_exp"] = _parse_exp(close_exp.strip())
            # A diagonal also retires a leg at a *different* strike, which lives
            # under its own cycle and would otherwise never learn it was closed.
            if close_strike is not None:
                cs = _norm_strike(close_strike)
                if cs != ev["strike"]:
                    ev["close_strike"] = cs
            events.append(ev)
        elif typ in ("TRD", "EXP"):
            m = _STK_DESC_RE.search(desc)
            if not m:
                continue
            action, sh, sym, how = m.groups()
            events.append({
                "sym": sym.upper(), "date": date_str, "kind": "stock",
                "action": action.upper(), "shares": abs(float(sh)),
                "amount": round(amount, 2), "fees": round(fees, 2),
                "assigned": how.upper() == "UPON",
            })
    return events


def _drop_duplicate_assignments(events: list[dict]) -> int:
    """Drop a date-only assignment buy that repeats a later timed share trade.

    TOS posts the assignment as its own buy, often a day or two before Schwab's
    trade date for the same shares. The uids differ, so a sync keeps both and
    the share count doubles. The timed trade is kept and marked assigned, so
    the put that delivered the shares still closes. Returns how many rows were
    removed.
    """
    drop: set[int] = set()
    used: set[int] = set()
    for i, asn in enumerate(events):
        if (asn.get("kind") != "stock" or asn.get("action") != "BOT"
                or not asn.get("assigned") or asn.get("time")):
            continue
        asn_day = _parse_mdy(asn.get("date", ""))
        if asn_day is None:
            continue
        match = None
        for j, trade in enumerate(events):
            if j in used or j == i or trade.get("kind") != "stock":
                continue
            if trade.get("action") != "BOT" or not trade.get("time"):
                continue
            if trade.get("sym") != asn.get("sym"):
                continue
            if abs(float(trade.get("shares") or 0) - float(asn.get("shares") or 0)) > 0.001:
                continue
            if abs(float(trade.get("amount") or 0) - float(asn.get("amount") or 0)) > 0.02:
                continue
            trade_day = _parse_mdy(trade.get("date", ""))
            if trade_day is None or trade_day < asn_day:
                continue
            if (trade_day - asn_day).days > 3:
                continue
            match = j
            break
        if match is None:
            continue
        drop.add(i)
        used.add(match)
        events[match]["assigned"] = True
    if drop:
        events[:] = [e for i, e in enumerate(events) if i not in drop]
    return len(drop)


def _drop_split_roll_duplicates(events: list[dict]) -> int:
    """Remove leg pairs that repeat a CALENDAR/DIAGONAL event, in place.

    Statements don't agree on how to show a roll: one lists it as a single
    CALENDAR/DIAGONAL row with its net credit, an overlapping one lists the
    same order as its buy-to-close and sell-to-open legs. Their uids differ,
    so both survive the merge and the roll's premium counts twice. Legs are
    dropped only when they match a roll's date, symbol, type, strikes and
    (when the roll recorded it) to-close expiration, their quantities add up
    to the roll's, and their amounts add up to the roll's. Split fills count
    toward that sum. Returns the number of events removed.
    """
    rolls: list[tuple[int, dict]] = []
    legs: list[int] = []
    for i, e in enumerate(events):
        if e.get("kind") != "opt" or "action" not in e:
            continue
        if e.get("roll"):
            rolls.append((i, e))
        elif e.get("close_strike"):
            # A vertical is a roll at one expiration: match it against the
            # same two legs as one, read the way it trades.
            rolls.append((i, _normalize_verticals([e])[0]))
        else:
            legs.append(i)

    def _subsets(indexes: list[int], qty: int) -> list[list[int]]:
        """Unused legs whose quantities add up to ``qty``."""
        usable = [i for i in indexes if i not in drop]
        found: list[list[int]] = []

        def walk(start: int, left: int, chosen: list[int]) -> None:
            if left == 0:
                found.append(list(chosen))
                return
            for pos in range(start, len(usable)):
                q = int(events[usable[pos]].get("qty") or 0)
                if q <= 0 or q > left:
                    continue
                chosen.append(usable[pos])
                walk(pos + 1, left - q, chosen)
                chosen.pop()

        walk(0, qty, [])
        return found

    drop: set[int] = set()
    for _, r in rolls:
        opp = "BOT" if r["action"] == "SOLD" else "SOLD"
        close_strike = r.get("close_strike", r["strike"])
        close_exp = r.get("close_exp")
        opens = [i for i in legs
                 if events[i]["date"] == r["date"] and events[i]["sym"] == r["sym"]
                 and events[i]["otype"] == r["otype"] and events[i]["action"] == r["action"]
                 and events[i]["strike"] == r["strike"] and events[i]["exp"] == r["exp"]]
        closes = [i for i in legs
                  if events[i]["date"] == r["date"] and events[i]["sym"] == r["sym"]
                  and events[i]["otype"] == r["otype"] and events[i]["action"] == opp
                  and events[i]["strike"] == close_strike
                  and (close_exp is None or events[i]["exp"] == close_exp)]
        qty = int(r.get("qty") or 0)
        matched = None
        for open_pick in _subsets(opens, qty):
            for close_pick in _subsets(closes, qty):
                total = sum(events[i]["amount"] for i in open_pick + close_pick)
                if abs(total - r["amount"]) < 0.05:
                    matched = open_pick + close_pick
                    break
            if matched:
                break
        if matched:
            drop.update(matched)

    if drop:
        events[:] = [e for i, e in enumerate(events) if i not in drop]
    return len(drop)


def _parse_equities(rows: list[list[str]]) -> list[dict]:
    """The statement's Equities section: [{symbol, shares, cost_basis}, …].

    One row per holding, with the share count and TOS's average cost per
    share ("Trade Price"). This is the holdings snapshot an import saves.
    """
    out: list[dict] = []
    col: dict[str, int] = {}
    inside = False
    for row in rows:
        cells = [c.strip().strip('"') for c in row]
        if not cells or not any(cells):
            if inside and col:
                break                         # a blank line ends the section
            continue
        if cells[0] == "Equities":
            inside, col = True, {}
            continue
        if not inside:
            continue
        if not col:
            col = {h.strip().lower(): i for i, h in enumerate(cells)}
            continue
        if not cells[0] or "OVERALL" in " ".join(cells).upper():
            continue
        try:
            sym = cells[col["symbol"]].upper()
            shares = float(cells[col["qty"]].lstrip("+").replace(",", ""))
            price = cells[col["trade price"]].replace("$", "").replace(",", "")
        except (KeyError, IndexError, ValueError):
            continue
        if sym and shares > 0:
            out.append({"symbol": sym, "shares": f"{shares:g}", "cost_basis": price})
    return out


def _parse_statement_end(rows: list[list[str]]) -> date | None:
    """The 'through M/D/YY' date in the statement header."""
    for row in rows[:3]:
        if row:
            m = re.search(r'through\s+(\d{1,2}/\d{1,2}/\d{2,4})', row[0])
            if m:
                return _parse_mdy(m.group(1))
    return None


def _snapshot_asof(rows: list[list[str]], events: list[dict]) -> date | None:
    """The date a statement's Equities snapshot is current to.

    Usually the header's "through" date, but TOS processes Friday's expirations
    overnight and posts the assignment dated Saturday — inside a statement
    "through" Friday, whose Equities already hold the shares. Dating the
    snapshot Friday leaves that buy out of the reconciliation, which then
    invents a transfer-in for the very shares the assignment brings (SERV,
    11/20/26: 1,000 shares counted twice). The snapshot covers every row in
    its own statement, so it is current to the latest of them.
    """
    end = _parse_statement_end(rows)
    dates = [d for d in (_parse_mdy(e.get("date", "")) for e in events) if d]
    return max([end] + dates) if end else None


def _parse_account(rows: list[list[str]]) -> str:
    """Extract the account label from the statement header line."""
    for row in rows[:3]:
        if not row:
            continue
        m = re.search(r'Account Statement for (.+?)\s+since', row[0])
        if m:
            return m.group(1).strip()
    return ""


def _event_uid(e: dict) -> tuple:
    if e["kind"] == "opt":
        return (e["sym"], e["date"], "opt", e["otype"], e["strike"], e["exp"],
                e["qty"], e["amount"])
    return (e["sym"], e["date"], "stock", e["action"], e["shares"], e["amount"])


def _outcome_key(k: tuple) -> str:
    return "|".join(k)


def _outcome_unkey(s: str) -> tuple:
    return tuple(s.split("|"))


def _normalize_verticals(events: list[dict]) -> list[dict]:
    """Read a vertical spread row as the roll it is.

    A vertical closes a short at one strike and opens one at another, same
    expiration — a diagonal roll without the change of date. It's stored as
    parsed ("BOT +3 VERTICAL DVN … 43/43.5 CALL": a BOT at 43 naming 43.5),
    which reads backwards: the BOT closes the 43 and the 43.5 is sold. A
    "SOLD" vertical opens its first strike and closes the second, which is
    already the diagonal shape. Both become a roll that sells the new strike
    and closes the old one. Stored events are not changed — the strike is
    part of their merge identity.
    """
    out = []
    for e in events:
        if (e.get("kind") == "opt" and not e.get("roll") and e.get("close_strike")
                and not e.get("close_exp")):
            if e.get("action") == "BOT":
                e = {**e, "action": "SOLD", "strike": e["close_strike"],
                     "close_strike": e["strike"]}
            e = {**e, "roll": True, "close_exp": e["exp"]}
        out.append(e)
    return out


def _reconcile_holdings(events: list[dict], holdings: dict | None) -> list[dict]:
    """The events plus the transfers that square them with the statement."""
    seeded, moved = holdings_adjustments(events, holdings)
    return seeded + events + moved


def holdings_adjustments(events: list[dict], holdings: dict | None
                         ) -> tuple[list[dict], list[dict]]:
    """Transfers that square the share count from the trades with the statement.

    Returns (transfers in, transfers out) as synthetic stock events. Shared
    with the P&L charts, which need the same shares in the same account.

    The trades miss shares in both directions. Shares held from before the
    earliest imported statement (or moved in from another account) have no
    BOT row, so without an opening lot they don't exist here — and neither
    does the position their covered calls belong to. Shares moved out to
    another account have no SOLD row, so they'd be held here forever.

    The newest statement's Equities section lists every holding with its
    average cost. Shares it lists that the trades can't account for become one
    opening lot at the start of the history; shares the trades hold that it
    doesn't list leave on its date as a transfer at average cost — no gain or
    loss, since nothing was sold. The stored events are not changed.
    """
    if not holdings or "equities" not in holdings or not events:
        return [], []                      # no snapshot yet: trades only
    snap = holdings["equities"]
    first = min((_parse_mdy(e["date"]) or date.max) for e in events)
    # Only the newest statement's snapshot is kept, so any row dated after it
    # came from that same statement — TOS posts Friday's assignments dated
    # Saturday, inside a statement "through" Friday — and is already in its
    # Equities. Counting it as later would invent a transfer for those shares
    # and then add them again (SERV, 11/20/26). Snapshots stored before
    # _snapshot_asof() still carry the header date, so it's widened here too.
    last = max((_parse_mdy(e["date"]) or date.min) for e in events)
    asof = _parse_mdy(holdings.get("asof", "")) or date.max
    asof = max(asof, last)
    book = ShareBook()                          # shares and cost from events
    bought: dict[str, list] = {}                # sym → [outright shares, last buy date]
    for e in sorted(events, key=lambda e: (
            _parse_mdy(e["date"]) or date.min,
            _parse_fill_time(e.get("time")) or datetime.min.replace(tzinfo=timezone.utc))):
        if e["kind"] != "stock" or (_parse_mdy(e["date"]) or date.min) > asof:
            continue
        if e["action"] == "BOT" and not e["assigned"]:
            b = bought.setdefault(e["sym"], [0.0, e["date"]])
            b[0] += e["shares"]
            b[1] = e["date"]
        book.apply(e["sym"], e["action"], e["shares"], e["amount"])
    held = {sym: [sh, tc] for sym, sh, tc in book.held()}
    seeded = []
    for sym, h in snap.items():
        shares, price = float(h.get("shares", 0)), float(h.get("price", 0))
        have, have_cost = held.get(sym, [0.0, 0.0])
        missing = shares - have
        if missing <= 0.0001 or price <= 0:
            continue
        # The snapshot's price averages every share held; the lot carries
        # whatever part of that total the known purchases don't.
        lot_cost = shares * price - have_cost
        if lot_cost <= 0:
            lot_cost = missing * price
        seeded.append({"sym": sym, "date": first.strftime("%m/%d/%Y"),
                       "kind": "stock", "action": "BOT", "shares": missing,
                       "amount": -round(lot_cost, 2), "fees": 0.0,
                       "assigned": False, "pre_history": True})
    # When shares left isn't on the statement. Shares bought outright and moved
    # to another account usually go soon after purchase, and leaving them on
    # the books until the statement date would let them claim covered calls
    # written on the shares that stayed — so outright shares leave right after
    # the last outright buy, and only any excess beyond them on the statement
    # date. The amount is filled in at the lot's own cost when it's applied.
    moved = []
    for sym, (have, _) in held.items():
        listed = float((snap.get(sym) or {}).get("shares", 0))
        excess = have - listed
        if excess <= 0.0001 or have <= 0:
            continue
        out_sh, out_date = bought.get(sym, [0.0, None])
        early = min(excess, out_sh)
        for n, d in ((early, out_date), (excess - early, asof.strftime("%m/%d/%Y"))):
            if n > 0.0001 and d:
                moved.append({"sym": sym, "date": d, "kind": "stock",
                              "action": "SOLD", "shares": n, "amount": 0.0,
                              "fees": 0.0, "assigned": False, "transfer_out": True})

    # What each transfer out carried: the average cost of the shares held when
    # it left. (The Positions tab prices it off the lot it leaves instead; the
    # two agree when, as usual, only outright-bought shares were held.)
    book = ShareBook()
    for e in sorted(seeded + events + moved, key=lambda e: _parse_mdy(e["date"]) or date.min):
        if e["kind"] != "stock":
            continue
        _, removed = book.apply(e["sym"], e["action"], e["shares"], e["amount"],
                                bool(e.get("transfer_out")))
        if e.get("transfer_out"):
            e["cost"] = round(removed, 2)
    return seeded, moved


def _parse_fill_time(raw) -> datetime | None:
    """Schwab ``time`` or tastytrade ``executed-at`` → aware datetime, or None."""
    if not raw:
        return None
    text = str(raw).replace("Z", "+00:00")
    if re.search(r"[+-]\d{4}$", text):
        text = text[:-2] + ":" + text[-2:]
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def _put_is_close(event: dict) -> bool:
    effect = (event.get("effect") or "").upper()
    if effect == "CLOSING":
        return True
    if effect == "OPENING":
        return False
    return event.get("action") == "BOT"


def _pairable_put(event: dict) -> bool:
    return (event.get("kind") == "opt" and event.get("otype") == "PUT"
            and not event.get("roll") and "action" in event
            and (event.get("time") or event.get("orderId")))


def _pairable_call(event: dict) -> bool:
    """A short call leg that can belong to a roll stored as separate fills.

    A bought call, or a sale that closes one, is left alone: those are long
    calls, not the covered calls a roll replaces.
    """
    if not (event.get("kind") == "opt" and event.get("otype") == "CALL"
            and not event.get("roll") and "action" in event
            and (event.get("time") or event.get("orderId"))):
        return False
    effect = (event.get("effect") or "").upper()
    action = event.get("action")
    if effect == "OPENING":
        return action == "SOLD"
    if effect == "CLOSING":
        return action == "BOT"
    return action in ("SOLD", "BOT")


def _roll_group_ready(group: list[dict]) -> bool:
    """True when these legs are one roll: quantities match and the contract changes."""
    closes = [e for e in group if _put_is_close(e)]
    opens = [e for e in group if not _put_is_close(e)]
    if not closes or not opens:
        return False
    if sum(int(e.get("qty") or 0) for e in closes) != sum(int(e.get("qty") or 0) for e in opens):
        return False
    close_legs = {(e.get("strike"), e.get("exp")) for e in closes}
    open_legs = {(e.get("strike"), e.get("exp")) for e in opens}
    # Same strike and expiration on both sides is a round trip, not a roll.
    return close_legs != open_legs


def _order_put_roll_legs(evs: list[dict]) -> list[dict]:
    """Apply each paired put close before its open.

    Legs pair on the same ticker when they share an order id, or when their
    fill times are within 1 second. A time window is measured from the first
    leg, so two rolls more than 1 second apart stay separate. Split fills add
    up. Events with only a date are left in place.
    """
    used: set[int] = set()
    groups: list[list[int]] = []

    by_order: dict[str, list[int]] = {}
    for i, event in enumerate(evs):
        if _pairable_put(event) and event.get("orderId"):
            by_order.setdefault(str(event["orderId"]), []).append(i)
    for indexes in by_order.values():
        group = [evs[i] for i in indexes]
        if _roll_group_ready(group):
            groups.append(indexes)
            used.update(indexes)

    timed = []
    for i, event in enumerate(evs):
        if i in used or not _pairable_put(event):
            continue
        stamp = _parse_fill_time(event.get("time"))
        if stamp is not None:
            timed.append((stamp, i))
    timed.sort()
    cursor = 0
    while cursor < len(timed):
        start = timed[cursor][0]
        window = [timed[cursor][1]]
        cursor += 1
        while cursor < len(timed) and (timed[cursor][0] - start).total_seconds() <= 1:
            window.append(timed[cursor][1])
            cursor += 1
        group = [evs[i] for i in window]
        if len(window) > 1 and _roll_group_ready(group):
            groups.append(window)
            used.update(window)

    if not groups:
        return evs

    emit_at = {}
    members = set()
    for indexes in groups:
        ordered = sorted(indexes)
        closes = [i for i in ordered if _put_is_close(evs[i])]
        opens = [i for i in ordered if not _put_is_close(evs[i])]
        emit_at[ordered[0]] = closes + opens
        members.update(ordered)

    out = []
    for i, event in enumerate(evs):
        if i in emit_at:
            out.extend(evs[j] for j in emit_at[i])
        elif i not in members:
            out.append(event)
    return out


def _call_roll_groups(evs: list[dict]) -> list[list[int]]:
    """Index groups of short-call legs that are one roll.

    Same pairing as puts: one order id, or fill times within 1 second.
    """
    used: set[int] = set()
    groups: list[list[int]] = []

    by_order: dict[str, list[int]] = {}
    for i, event in enumerate(evs):
        if _pairable_call(event) and event.get("orderId"):
            by_order.setdefault(str(event["orderId"]), []).append(i)
    for indexes in by_order.values():
        group = [evs[i] for i in indexes]
        if _roll_group_ready(group):
            groups.append(indexes)
            used.update(indexes)

    timed = []
    for i, event in enumerate(evs):
        if i in used or not _pairable_call(event):
            continue
        stamp = _parse_fill_time(event.get("time"))
        if stamp is not None:
            timed.append((stamp, i))
    timed.sort()
    cursor = 0
    while cursor < len(timed):
        start = timed[cursor][0]
        window = [timed[cursor][1]]
        cursor += 1
        while cursor < len(timed) and (timed[cursor][0] - start).total_seconds() <= 1:
            window.append(timed[cursor][1])
            cursor += 1
        group = [evs[i] for i in window]
        if len(window) > 1 and _roll_group_ready(group):
            groups.append(window)
            used.update(window)
    return groups


def _order_call_roll_legs(evs: list[dict]) -> list[dict]:
    """Apply each paired call buyback before the sale that replaces it.

    The sale is often stored first. On that order the lots are still covered,
    so the new calls land on the wrong lot and the later buyback is charged
    to the lot that held the old ones. Closing first frees the lot that held
    those calls. Each leg is marked with its roll so the sale can follow the
    same lots the buyback came off, including when one order spans two lots
    and a fill is smaller than either lot.
    """
    groups = _call_roll_groups(evs)
    if not groups:
        return evs

    emit_at = {}
    members = set()
    for n, indexes in enumerate(groups):
        ordered = sorted(indexes)
        closes = [i for i in ordered if _put_is_close(evs[i])]
        opens = [i for i in ordered if not _put_is_close(evs[i])]
        for i in ordered:
            evs[i]["_call_roll"] = n
        emit_at[ordered[0]] = closes + opens
        members.update(ordered)

    out = []
    for i, event in enumerate(evs):
        if i in emit_at:
            out.extend(evs[j] for j in emit_at[i])
        elif i not in members:
            out.append(event)
    return out


def _take_call_roll_credit(credit: list, qty: int) -> tuple[list[tuple[dict, int]], int]:
    """Contracts of a paired call sale, taken from the lots the buyback closed."""
    out, left = [], qty
    for item in credit:
        if left <= 0:
            break
        take = min(item[1], left)
        if take > 0:
            out.append((item[0], take))
            item[1] -= take
            left -= take
    return out, left


def _zero_stock_journal(event: dict, action: str) -> bool:
    """A share journal Schwab stored at $0: a move, not a purchase or a sale."""
    return (event.get("kind") == "stock" and event.get("action") == action
            and not event.get("assigned") and bool(event.get("time"))
            and abs(float(event.get("amount") or 0)) < 0.005)


def _fill_gap_seconds(left: dict, right: dict) -> float | None:
    a, b = _parse_fill_time(left.get("time")), _parse_fill_time(right.get("time"))
    if a is None or b is None:
        return None
    return abs((a - b).total_seconds())


def _drop_internal_share_journals(events: list[dict]) -> None:
    """Remove a margin-to-cash journal pair, in place.

    Schwab closes the shares on one sub-account and opens the same shares on
    the other, both at $0 and the same second. Rebuilding that as a sale and a
    new buy throws away the lot's cost. The pair nets to nothing, so both legs
    are dropped and the earlier lot stays.
    """
    used: set[int] = set()
    drop: set[int] = set()
    buys = [(i, e) for i, e in enumerate(events) if _zero_stock_journal(e, "BOT")]
    for i, sale in enumerate(events):
        if not _zero_stock_journal(sale, "SOLD"):
            continue
        for j, buy in buys:
            if j in used or buy.get("sym") != sale.get("sym"):
                continue
            if abs(float(buy.get("shares") or 0) - float(sale.get("shares") or 0)) > 0.001:
                continue
            gap = _fill_gap_seconds(sale, buy)
            if gap is None or gap > 1:
                continue
            drop.update((i, j))
            used.add(j)
            break
    if drop:
        events[:] = [e for i, e in enumerate(events) if i not in drop]


def _journal_books() -> dict[str, list[dict]]:
    """Each account's events, with internal share journals already dropped."""
    books: dict[str, list[dict]] = {}
    for acct in list_accounts():
        try:
            raw, _, _, _ = load_account_book(acct)
        except Exception:
            continue
        events = [dict(e) for e in raw]
        _drop_internal_share_journals(events)
        books[acct] = events
    return books


def _stock_events_in_order(events: list[dict]) -> list[dict]:
    stock = [e for e in events if e.get("kind") == "stock"]
    return [e for _, e in sorted(
        enumerate(stock),
        key=lambda item: (
            _parse_mdy(item[1].get("date", "")) or date.min,
            _parse_fill_time(item[1].get("time"))
            or datetime.min.replace(tzinfo=timezone.utc),
            item[0],
        ))]


def _journal_key(event: dict) -> tuple:
    return (event.get("sym"), event.get("action"),
            float(event.get("shares") or 0), event.get("time"))


def _carry_cross_account_journal_costs(events: list[dict]) -> None:
    """Carry a journaled lot's cost onto the account that received the shares.

    An account-to-account journal is a $0 sale in one book and a $0 buy in the
    other, a second or two apart. The sale is a transfer out, and the buy takes
    the cost the shares had in the sending account. Stored events are not
    changed; this runs on the copy the rebuild uses.
    """
    books = _journal_books()
    if len(books) < 2:
        return

    sales = [(acct, e) for acct, evs in books.items()
             for e in evs if _zero_stock_journal(e, "SOLD")]
    buys = [(acct, e) for acct, evs in books.items()
            for e in evs if _zero_stock_journal(e, "BOT")]
    sales.sort(key=lambda item: _parse_fill_time(item[1].get("time"))
               or datetime.min.replace(tzinfo=timezone.utc))

    used: set[int] = set()
    matches: list[tuple[str, dict, str, dict]] = []
    for sale_acct, sale in sales:
        for n, (buy_acct, buy) in enumerate(buys):
            if n in used or buy_acct == sale_acct:
                continue
            if buy.get("sym") != sale.get("sym"):
                continue
            if abs(float(buy.get("shares") or 0) - float(sale.get("shares") or 0)) > 0.001:
                continue
            gap = _fill_gap_seconds(sale, buy)
            if gap is None or gap > 2:
                continue
            used.add(n)
            matches.append((sale_acct, sale, buy_acct, buy))
            break
    if not matches:
        return

    carried: dict[tuple, float] = {}
    transfer_sales: set[tuple] = set()
    for sale_acct, sale, buy_acct, buy in matches:
        book = ShareBook()
        for event in _stock_events_in_order(books[sale_acct]):
            if event is sale:
                break
            key = _journal_key(event)
            if event.get("action") == "BOT" and key in carried:
                book.buy(event["sym"], float(event["shares"]), carried[key])
            else:
                book.apply(event["sym"], event["action"], float(event["shares"]),
                           float(event.get("amount") or 0),
                           bool(event.get("transfer_out")))
        held = book.shares(sale["sym"])
        shares = float(sale["shares"])
        cost = 0.0
        if held > 0:
            total = book.pos[sale["sym"]][1]
            cost = total / held * min(shares, held)
        carried[_journal_key(buy)] = round(cost, 2)
        transfer_sales.add(_journal_key(sale))
        sale["transfer_out"] = True
        buy["amount"] = -round(cost, 2)

    for event in events:
        key = _journal_key(event)
        if key in transfer_sales and _zero_stock_journal(event, "SOLD"):
            event["transfer_out"] = True
        elif key in carried and _zero_stock_journal(event, "BOT"):
            event["amount"] = -carried[key]


def _zero_option_transfer(event: dict, action: str) -> bool:
    """A contract moved at $0: the broker recorded the move, not the cost."""
    return (event.get("kind") == "opt" and event.get("action") == action
            and bool(event.get("time"))
            and abs(float(event.get("amount") or 0)) < 0.005
            and abs(float(event.get("fees") or 0)) < 0.005)


def _option_transfer_key(event: dict) -> tuple:
    try:
        strike = f"{float(event.get('strike')):g}"
    except (TypeError, ValueError):
        strike = str(event.get("strike") or "")
    return (event.get("sym"), event.get("otype"), strike, event.get("exp"),
            event.get("action"), int(event.get("qty") or 0), event.get("time"))


def _same_option(left: dict, right: dict) -> bool:
    return _option_transfer_key({**left, "action": "", "qty": 0, "time": ""})[:4] == \
        _option_transfer_key({**right, "action": "", "qty": 0, "time": ""})[:4]


def _option_events_in_order(events: list[dict], sample: dict) -> list[dict]:
    rows = [e for e in events if e.get("kind") == "opt" and _same_option(e, sample)]
    return [e for _, e in sorted(
        enumerate(rows),
        key=lambda item: (
            _parse_mdy(item[1].get("date", "")) or date.min,
            _parse_fill_time(item[1].get("time"))
            or datetime.min.replace(tzinfo=timezone.utc),
            item[0],
        ))]


def _long_option_cost_before(events: list[dict], sale: dict) -> float:
    """What the open long still cost just before ``sale``, fees included."""
    qty = 0
    cost = 0.0
    for event in _option_events_in_order(events, sale):
        if event is sale or _option_transfer_key(event) == _option_transfer_key(sale):
            break
        n = int(event.get("qty") or 0)
        if event.get("action") == "BOT":
            qty += n
            cost += abs(float(event.get("amount") or 0)) + float(event.get("fees") or 0)
        elif event.get("action") == "SOLD" and qty:
            take = min(n, qty)
            cost *= (qty - take) / qty
            qty -= take
    moved = int(sale.get("qty") or 0)
    if qty <= 0 or moved <= 0:
        return 0.0
    return round(cost * min(moved, qty) / qty, 2)


def _carry_cross_account_option_costs(events: list[dict]) -> None:
    """Carry a transferred contract's cost onto the account that received it.

    A tastytrade account transfer is a $0 sale in one book and a $0 buy in the
    other. The sale closes the sending position at that cost, and the buy
    opens with it. Stored events are not changed.
    """
    books = _journal_books()
    if len(books) < 2:
        return

    sales = [(acct, e) for acct, evs in books.items()
             for e in evs if _zero_option_transfer(e, "SOLD")]
    buys = [(acct, e) for acct, evs in books.items()
            for e in evs if _zero_option_transfer(e, "BOT")]
    sales.sort(key=lambda item: _parse_fill_time(item[1].get("time"))
               or datetime.min.replace(tzinfo=timezone.utc))

    used: set[int] = set()
    carried: dict[tuple, float] = {}
    credited: dict[tuple, float] = {}
    for sale_acct, sale in sales:
        for n, (buy_acct, buy) in enumerate(buys):
            if n in used or buy_acct == sale_acct:
                continue
            if not _same_option(sale, buy):
                continue
            if int(buy.get("qty") or 0) != int(sale.get("qty") or 0):
                continue
            gap = _fill_gap_seconds(sale, buy)
            if gap is None or gap > 2:
                continue
            used.add(n)
            cost = _long_option_cost_before(books[sale_acct], sale)
            if cost <= 0:
                break
            carried[_option_transfer_key(buy)] = cost
            credited[_option_transfer_key(sale)] = cost
            break
    if not carried and not credited:
        return

    for event in events:
        key = _option_transfer_key(event)
        if key in credited and _zero_option_transfer(event, "SOLD"):
            event["amount"] = credited[key]
            event["transfer_out"] = True
        elif key in carried and _zero_option_transfer(event, "BOT"):
            event["amount"] = -carried[key]


def _reconstruct_wheels(events: list[dict], outcomes: dict[tuple, str],
                        holdings: dict | None = None) -> list[dict]:
    """Group per-symbol events into positions → one display row per position.

    Wheel cycles start from a short put; shares bought outright start a long
    stock position (their covered calls join it); a bought option to open is a
    long option position of its own.
    """
    # Work on copies: journal handling rewrites amounts, and the stored book
    # must stay as the sync wrote it.
    events = [dict(e) for e in events]
    _drop_internal_share_journals(events)
    _carry_cross_account_journal_costs(events)
    _carry_cross_account_option_costs(events)
    events = _reconcile_holdings(_normalize_verticals(events), holdings)
    # Shares bought outright are shown only once a statement's holdings have
    # been imported: without them, shares moved to another account look held
    # here forever (no statement row records a transfer), so an account with
    # no snapshot yet keeps the old behaviour and skips outright buys.
    track_bought = bool(holdings and "equities" in holdings)
    by_sym: dict[str, list[dict]] = {}
    for e in events:
        by_sym.setdefault(e["sym"], []).append(e)

    cycles: list[dict] = []
    for sym, evs in by_sym.items():
        # Date first, then fill time. A missing time keeps the file order, so a
        # book that only stored the date rebuilds as it did before.
        evs = [e for _, e in sorted(
            enumerate(evs),
            key=lambda item: (
                _parse_mdy(item[1]["date"]) or date.min,
                _parse_fill_time(item[1].get("time"))
                or datetime.min.replace(tzinfo=timezone.utc),
                item[0],
            ))]
        evs = _order_put_roll_legs(evs)
        evs = _order_call_roll_legs(evs)
        # Lots each paired call buyback closed, so the sale that replaces
        # those calls stays on the same lots.
        call_roll_credit: dict[int, list] = {}
        # Concurrent short puts on one symbol are separate positions with their
        # own strike, open date and premium, so each gets its own cycle keyed by
        # strike. A roll keeps its strike and stays on the same cycle; a roll
        # that changes strike is still the same position moving, so a sale that
        # lands the same day a cycle went flat adopts that cycle under its new
        # strike rather than starting a fresh line.
        live: dict[str, dict] = {}          # strike → open cycle
        mine: list[dict] = []               # this symbol's cycles, in open order

        def _new(key, open_date):
            # premium/fees cover every leg; call_premium/call_fees are the
            # calls' part of them, kept apart because only put premium lowers
            # the cost basis of assigned shares — calls lower the recovery price.
            c = {"sym": sym, "open_date": open_date, "premium": 0.0, "fees": 0.0,
                 "call_premium": 0.0, "call_fees": 0.0,
                 "stock_pnl": 0.0, "stages": [], "put_strike": None, "put_exp": None,
                 "qty_by_exp": {}, "end_date": None, "shares": 0.0, "total_cost": 0.0,
                 "has_option": False, "has_put": False, "open_qty": 0,
                 "roll_group": None, "qty_known": True, "closed_date": None,
                 "live_key": key, "stock_qty": 0, "calls": {},
                 "call_legs": {}}
            live[key] = c
            mine.append(c)
            cycles.append(c)
            return c

        def _retire(key):
            live.pop(key, None)

        def _holder():
            """The cycle carrying the shares (assigned stock and its calls)."""
            for c in live.values():
                if c["shares"] > 0:
                    return c
            return None

        def _holders():
            return [c for c in live.values() if c["shares"] > 0]

        def _open_calls(c, on):
            """Contracts of calls still open on this cycle as of `on`. Expiring
            worthless leaves no event, so a call past its expiration is over."""
            return sum(q for (_, exp), q in c["calls"].items()
                       if q > 0 and (_parse_mdy(exp) or date.max) >= on)

        def _call_split(e) -> list[tuple[dict, int]]:
            """The share cycles a call order belongs to, with contracts for each.

            A call can't say which lot it covers. Closing or rolling one goes to
            the cycles that have that leg open, as many contracts each as they
            hold; a new one goes to the cycle whose free contracts match exactly,
            else one with room for all of it, else it is spread over the free
            contracts. A sale that replaces calls just bought back is not placed
            here: it follows the lots that buyback closed. One order often spans
            lots: with 600 and 200 assigned INTC shares, the 8-lot roll took all
            8 calls onto the 600 and left the 200's two "expiring" — uncovered
            while they were in fact rolled.
            """
            holders = _holders()
            q = e["qty"]
            if len(holders) <= 1:
                return [(holders[0], q)] if holders else []

            def _spread(avail):
                out, left = [], q
                for c, n in avail:
                    take = min(n, left)
                    if take > 0:
                        out.append([c, take])
                        left -= take
                if not out:
                    return [(holders[0], q)]
                out[0][1] += left               # more than the lots account for
                return [tuple(x) for x in out]

            on = _parse_mdy(e["date"]) or date.min
            if e.get("action") == "BOT" or e.get("roll"):
                # A roll's to-close leg says which call it replaces.
                leg = ((e.get("close_strike") or e["strike"], e.get("close_exp"))
                       if e.get("roll") else (e["strike"], e["exp"]))
                have = [(c, c["calls"].get(leg, 0)) for c in holders
                        if c["calls"].get(leg, 0) > 0]
                if have:
                    return _spread(have)
                if e.get("action") == "BOT":
                    return [(holders[0], q)]
            free = [(int(c["shares"] // 100) - _open_calls(c, on), c) for c in holders]
            for f, c in free:
                if f == q:
                    return [(c, q)]
            for f, c in free:
                if f >= q:
                    return [(c, q)]
            return _spread([(c, f) for f, c in free if f > 0])

        def _sale_holder(e):
            """The share cycle a stock sale comes out of. Called away settles at
            the call's strike, which finds the cycle that wrote that call."""
            holders = _holders()
            if len(holders) <= 1 or not e["assigned"] or not e["shares"]:
                return holders[0] if holders else None
            px = e["amount"] / e["shares"]
            wrote = [c for c in holders
                     if any(q > 0 and abs(float(k) - px) < 0.005
                            for (k, _), q in c["calls"].items())]
            return next((c for c in wrote if c["shares"] >= e["shares"]),
                        wrote[0] if wrote else holders[0])

        # Contracts moved by each diagonal put roll, summed over its fills (one
        # order often fills in pieces). Comparing that with what is open at
        # the old strike tells a whole-position roll from a partial one.
        def _diag(e):
            return (e["date"], e["exp"], e["strike"], e.get("close_strike"))
        diag_qty: dict[tuple, int] = {}
        for e in evs:
            if (e["kind"] == "opt" and e.get("otype") == "PUT" and e.get("roll")
                    and e.get("close_strike") and e["close_strike"] != e["strike"]):
                diag_qty[_diag(e)] = diag_qty.get(_diag(e), 0) + e["qty"]
        diag_done: set = set()

        def _expired_before(c, when: str) -> bool:
            """Has every contract still counted open on ``c`` expired before ``when``?"""
            d = _parse_mdy(when) or date.min
            exps = [_parse_mdy(x) for x, q in c["qty_by_exp"].items() if q > 0]
            return bool(exps) and all(x is not None and x < d for x in exps)

        def _short_open(e) -> bool:
            """Is a short contract open on this exact leg (so a BOT closes it)?"""
            leg = (e["strike"], e["exp"])
            if e["otype"] == "CALL":
                return any(c["calls"].get(leg, 0) > 0 for c in mine)
            c = live.get(e["strike"])
            return bool(c and c["qty_by_exp"].get(e["exp"], 0) > 0)

        def _exercise_long_call(e, px):
            """Shares bought UPON exercise of a long call at ``px``, if one is open.

            The call becomes the shares: the row carries on as a holding, at
            the strike, with what the call cost still in its premium — so Cost
            Basis is strike + call cost per share, and Recovery stays honest.
            Part of a position exercised splits off pro rata, the rest stays
            a long call.
            """
            c = next((c for c in live.values()
                      if c.get("long") and c["long"]["type"] == "CALL"
                      and c.get("long_qty", 0) > 0
                      and abs(float(c["long"]["strike"]) - px) < 0.005), None)
            if c is None:
                return None
            n = min(int(e["shares"] // 100), c["long_qty"])
            if n <= 0:
                return None
            if n < c["long_qty"]:
                part = n / c["long_qty"]
                stock = _new(f"{c['live_key']}#ex{e['date']}", c["open_date"])
                stock["has_option"] = True
                stock["stages"]     = list(c["stages"])
                for k in ("premium", "fees"):
                    moved = round(c[k] * part, 2)
                    stock[k] += moved
                    c[k]     -= moved
                c["long_cost"]   = c["long_cost"] * (1 - part)
                c["long_qty"]   -= n
                c["long_bought"] = max(c["long_bought"] - n, c["long_qty"])
            else:
                _retire(c["live_key"])
                c.pop("long")
                stock = c
                stock["live_key"] = f"{c['live_key']}#ex"
                live[stock["live_key"]] = stock
            stock["bought"] = True
            stock["stages"].append("Exercised")
            return stock

        for e in evs:
            if e["kind"] == "opt" and not e.get("roll"):
                # Long options: a buy that closes no short contract opens a
                # long position, and a sale of that same contract closes it.
                lk = f"long#{e['otype']}#{e['strike']}#{e['exp']}"
                if e.get("action") == "SOLD" and lk in live:
                    c = live[lk]
                    c["premium"]  += e["amount"]
                    c["fees"]     += e["fees"]
                    c["long_qty"]  = max(c["long_qty"] - e["qty"], 0)
                    c["stages"].append("Sold")
                    if c["long_qty"] == 0:
                        c["end_date"] = e["date"]
                        _retire(lk)
                    continue
                if e.get("action") == "BOT" and not _short_open(e):
                    c = live.get(lk) or _new(lk, e["date"])
                    c["long"]        = {"type": e["otype"], "strike": e["strike"],
                                        "exp": e["exp"]}
                    c["has_option"]  = True
                    c["premium"]    += e["amount"]
                    c["fees"]       += e["fees"]
                    c["long_qty"]    = c.get("long_qty", 0) + e["qty"]
                    c["long_bought"] = c.get("long_bought", 0) + e["qty"]
                    c["long_cost"]   = c.get("long_cost", 0.0) + abs(e["amount"]) + e["fees"]
                    if not c["stages"]:
                        c["stages"].append(f"Long {e['otype'].lower()}")
                    c["end_date"] = e["exp"]
                    continue
            if e["kind"] == "opt":
                if e["otype"] == "PUT":
                    key    = e["strike"]
                    action = e.get("action")
                    cycle  = live.get(key)
                    if cycle is not None and action == "SOLD" and cycle["open_qty"] == 0:
                        # Flat already: same day means this is the far leg of a
                        # hand-rolled position, a later day means a brand new one.
                        if cycle["closed_date"] != e["date"]:
                            _retire(key)
                            cycle = None
                    if (cycle is not None and action == "SOLD" and cycle["shares"] <= 0
                            and _expired_before(cycle, e["date"])):
                        # Every contract it had open expired before today. Expiring
                        # writes no statement row, so nothing else closes it — and
                        # without this a new sale at the strike weeks later joins
                        # the finished position (IRA RIOT 18: August's expired lot
                        # folded into October's, opened 8/17 with its premium).
                        _retire(key)
                        cycle = None
                    if cycle is None and action == "SOLD":
                        # A cycle that went flat today at another strike is this
                        # position rolled — carry it over under the new strike.
                        rolled = next((c for k, c in live.items()
                                       if c["open_qty"] == 0 and c["shares"] <= 0
                                       and c["closed_date"] == e["date"]), None)
                        # A diagonal roll closes and reopens in one row, so the
                        # old strike is still open here — its to-close leg names
                        # it. Without this the new strike starts a fresh cycle
                        # and the old one's premium never reaches the shares.
                        # Only a roll of the whole position carries the cycle
                        # over; rolling part of it leaves the rest open at the
                        # old strike (handled below) and starts a new line.
                        closing = e.get("close_strike")
                        if (rolled is None and e.get("roll") and closing
                                and closing != key and closing in live
                                and live[closing]["shares"] <= 0
                                and diag_qty.get(_diag(e), 0)
                                    >= live[closing]["open_qty"]):
                            rolled = live[closing]
                        if rolled is not None:
                            _retire(rolled["live_key"])
                            live[key] = rolled
                            rolled["live_key"] = key
                            cycle = rolled
                    if cycle is None:
                        cycle = _new(key, e["date"])
                    elif action == "SOLD":
                        # Ledger rolls arrive as a close and an open, not one
                        # diagonal row. The close has already flattened the old
                        # strike. When that strike's cycle went flat today and
                        # the new strike is already open, the two are one
                        # position: carry the old premium onto this line.
                        donor = next((c for c in live.values()
                                      if c is not cycle and c["open_qty"] == 0
                                      and c["shares"] <= 0
                                      and c["closed_date"] == e["date"]), None)
                        if donor is not None:
                            for field in ("premium", "fees",
                                          "call_premium", "call_fees"):
                                cycle[field] += donor[field]
                            opened = _parse_mdy(donor["open_date"])
                            here = _parse_mdy(cycle["open_date"])
                            if opened and here and opened < here:
                                cycle["open_date"] = donor["open_date"]
                            donor["merged"] = True
                            _retire(donor["live_key"])
                    cycle["has_option"] = True
                    cycle["has_put"]    = True
                    cycle["premium"]   += e["amount"]
                    cycle["fees"]      += e["fees"]
                    cycle["put_strike"] = e["strike"]
                    cycle["put_exp"]    = e["exp"]
                    # Track contracts actually outstanding. A buy-to-close
                    # retires them; a roll replaces the open quantity outright
                    # (its fills share a date and to-open expiration, so they
                    # accumulate within the group rather than each overwriting
                    # the last); a plain sale adds to it.
                    if action is None:
                        cycle["qty_known"] = False      # pre-upgrade event
                    elif (e.get("roll") and action == "SOLD" and e.get("close_exp")
                            and e.get("close_strike", key) == key
                            and cycle["qty_by_exp"].get(e["close_exp"], 0) > 0):
                        # A calendar roll that says which expiration it closed
                        # moves exactly those contracts, so rolling part of a
                        # position leaves the rest where they were.
                        n = min(e["qty"], cycle["qty_by_exp"][e["close_exp"]])
                        cycle["qty_by_exp"][e["close_exp"]] -= n
                        cycle["open_qty"]  += e["qty"] - n
                        cycle["roll_group"] = None
                    elif e.get("roll") and action == "SOLD":
                        # Older events don't record the closed expiration; a
                        # roll then replaces the open count (fills of one roll
                        # share a date and new expiration, and add up).
                        group = (e["date"], e["exp"])
                        base  = cycle["open_qty"] if group == cycle["roll_group"] else 0
                        cycle["open_qty"]   = base + e["qty"]
                        cycle["roll_group"] = group
                    elif action == "SOLD":
                        cycle["open_qty"]  += e["qty"]
                        cycle["roll_group"] = None
                    else:                               # BOT — buy to close
                        cycle["open_qty"]   = max(cycle["open_qty"] - e["qty"], 0)
                        cycle["roll_group"] = None
                    # Flat means closed as of this leg — and reopening clears it.
                    cycle["closed_date"] = e["date"] if cycle["open_qty"] == 0 else None
                    # Most contracts ever open: what a bought-back row reports
                    # once its open count is back to zero.
                    cycle["peak_qty"] = max(cycle.get("peak_qty", 0), cycle["open_qty"])
                    signed = -e["qty"] if action == "BOT" else e["qty"]
                    cycle["qty_by_exp"][e["exp"]] = max(
                        cycle["qty_by_exp"].get(e["exp"], 0) + signed, 0)
                    cycle["stages"].append("Put")
                    cycle["end_date"] = e["exp"]
                    # A diagonal moved this position off another strike; that
                    # cycle is closed by the same row, so retire it rather than
                    # leaving it open forever alongside its own replacement.
                    # A partial diagonal takes only its contracts off the old
                    # strike, once per order however many fills it came in.
                    closed = e.get("close_strike")
                    if closed and closed != key and closed in live:
                        old   = live[closed]
                        moved = diag_qty.get(_diag(e), 0) if e.get("roll") else 0
                        if moved and moved < old["open_qty"]:
                            if _diag(e) not in diag_done:
                                diag_done.add(_diag(e))
                                old["open_qty"] -= moved
                                exp = old["put_exp"]
                                if exp in old["qty_by_exp"]:
                                    old["qty_by_exp"][exp] = max(
                                        old["qty_by_exp"][exp] - moved, 0)
                        else:
                            old["closed_date"] = e["date"]
                            old["open_qty"]    = 0
                            _retire(closed)
                            if old is not cycle and old["shares"] <= 0:
                                # Rolled whole into a position already open at
                                # the new strike (IREN 38.5 → 38 on 10/14): the
                                # two are one position now, so the old premium
                                # lowers its basis instead of reading as profit
                                # booked on a row of its own.
                                for k in ("premium", "fees",
                                          "call_premium", "call_fees"):
                                    cycle[k] += old[k]
                                for leg, slot in old.get("call_legs", {}).items():
                                    dest = _call_leg(cycle, leg)
                                    dest["premium"] += slot["premium"]
                                    dest["fees"] += slot["fees"]
                                od = _parse_mdy(old["open_date"])
                                cd = _parse_mdy(cycle["open_date"])
                                if od and cd and od < cd:
                                    cycle["open_date"] = old["open_date"]
                                old["merged"] = True
                else:
                    # A call belongs to whichever position holds the shares it
                    # covers — split by contracts when one order spans lots;
                    # with none assigned it rides the newest cycle.
                    wheel = [c for c in mine if not c.get("long")]
                    paired = e.get("_call_roll")
                    parts = None
                    if paired is not None and e.get("action") == "SOLD":
                        credit = call_roll_credit.get(paired) or []
                        if sum(n for _, n in credit) >= e["qty"]:
                            parts, _left = _take_call_roll_credit(credit, e["qty"])
                    if not parts:
                        parts = _call_split(e) or [
                            (wheel[-1] if wheel else _new(e["strike"], e["date"]), e["qty"])]
                    if paired is not None and e.get("action") == "BOT":
                        credit = call_roll_credit.setdefault(paired, [])
                        for cycle, n in parts:
                            credit.append([cycle, n])
                    amt_left, fee_left = e["amount"], e["fees"]
                    for i, (cycle, n) in enumerate(parts):
                        if i == len(parts) - 1:     # last part takes the rounding
                            amt, fee = round(amt_left, 2), round(fee_left, 2)
                        else:
                            amt = round(e["amount"] * n / e["qty"], 2)
                            fee = round(e["fees"] * n / e["qty"], 2)
                        amt_left -= amt
                        fee_left -= fee
                        ce = dict(e, qty=n, amount=amt, fees=fee)
                        # Open calls per (strike, exp), so a later close, roll or
                        # called-away sale can find the cycle that wrote them.
                        if ce.get("action") in ("SOLD", "BOT"):
                            leg = (ce["strike"], ce["exp"])
                            replaced = []
                            if ce.get("roll") and ce.get("close_exp"):
                                old = (ce.get("close_strike") or ce["strike"], ce["close_exp"])
                                before = cycle["calls"].get(old, 0)
                                cycle["calls"][old] = max(before - ce["qty"], 0)
                                replaced.append((old, min(ce["qty"], before), before))
                            elif ce.get("roll") and ce.get("action") == "SOLD":
                                # Events stored before close_exp was recorded name
                                # the closing strike at most. Without retiring the
                                # leg it replaced, every rolled call stays "open"
                                # forever (SNPS showed its 11/20 call, rolled away
                                # in September, as the nearest expiration). Take
                                # the open leg at the closing strike that expires
                                # soonest — what a roll out in time replaces. A leg
                                # already past expiration is dead, not the one rolled.
                                k = ce.get("close_strike") or ce["strike"]
                                on = _parse_mdy(ce["date"]) or date.min
                                olds = sorted((l for l, q in cycle["calls"].items()
                                               if q > 0 and l[0] == k and l != leg
                                               and (_parse_mdy(l[1]) or date.max) >= on),
                                              key=lambda l: _parse_mdy(l[1]) or date.max)
                                left = ce["qty"]
                                for old in olds:
                                    if not left:
                                        break
                                    before = cycle["calls"][old]
                                    used = min(before, left)
                                    cycle["calls"][old] -= used
                                    replaced.append((old, used, before))
                                    left -= used
                            signed = -ce["qty"] if ce["action"] == "BOT" else ce["qty"]
                            before_close = cycle["calls"].get(leg, 0)
                            cycle["calls"][leg] = max(before_close + signed, 0)
                            slot = cycle["call_legs"].setdefault(
                                leg, {"premium": 0.0, "fees": 0.0})
                            slot["premium"] += ce["amount"]
                            slot["fees"] += ce["fees"]
                            if ce.get("_call_roll") is not None and ce["action"] == "BOT":
                                pending = cycle.setdefault("_roll_pending", {})
                                item = pending.get(leg)
                                if item is None:
                                    pending[leg] = {"closed": ce["qty"],
                                                    "before": before_close}
                                else:
                                    item["closed"] += ce["qty"]
                            for old, used, before in replaced:
                                _carry_call_cash(cycle, old, leg, used, before)
                            if ce.get("_call_roll") is not None and ce["action"] == "SOLD":
                                _carry_paired_roll(cycle, leg, ce["qty"])
                        cycle["has_option"] = True
                        cycle["premium"]   += ce["amount"]
                        cycle["fees"]      += ce["fees"]
                        cycle["call_premium"] += ce["amount"]
                        cycle["call_fees"]    += ce["fees"]
                        cycle["stages"].append("Call")
                        cycle["end_date"] = ce["exp"]
            else:  # stock
                if e["action"] == "BOT":
                    # An assignment settles at the put's strike, which is how it
                    # finds its way back to the position that produced it.
                    px = abs(e["amount"]) / e["shares"] if e["shares"] else 0.0
                    cycle = None
                    if e["assigned"]:
                        # Prefer the cycle with puts still open at that strike:
                        # an earlier assignment's share cycle keeps the strike
                        # too, and would otherwise take these shares while the
                        # put that was actually exercised stays on the books.
                        at_strike = [c for c in live.values()
                                     if c["put_strike"] and
                                     abs(float(c["put_strike"]) - px) < 0.005]
                        want_exp = e.get("assign_exp")
                        if want_exp:
                            same_exp = [c for c in at_strike
                                        if c.get("put_exp") == want_exp]
                            if same_exp:
                                at_strike = same_exp
                        cycle = next((c for c in at_strike if c.get("open_qty", 0) > 0),
                                     at_strike[0] if at_strike else None)
                        if cycle is None:
                            cycle = _exercise_long_call(e, px)
                        cycle = cycle or _holder()
                    if cycle is None:
                        # Shares bought outright with none already held start
                        # a long stock position; its covered calls join it as
                        # they would assigned shares.
                        cycle = _holder()
                        if cycle is None:
                            if not track_bought:
                                continue
                            cycle = _new(f"stock#{e['date']}#{len(mine)}", e["date"])
                            cycle["bought"]      = True
                            cycle["pre_history"] = bool(e.get("pre_history"))
                    if e["assigned"] and cycle.get("open_qty"):
                        # Assignment retires the contracts it exercised — 300
                        # shares is three of them. Without this the puts stay on
                        # the books after the shares arrive, and the row counts
                        # capital that is no longer at risk.
                        taken = min(int(e["shares"] // 100), cycle["open_qty"])
                        cycle["open_qty"] -= taken
                        exp = cycle["put_exp"]
                        if exp in cycle["qty_by_exp"]:
                            cycle["qty_by_exp"][exp] = max(
                                cycle["qty_by_exp"][exp] - taken, 0)
                        # The shares live under their own key, so a new put
                        # sold at this strike starts a fresh cycle instead of
                        # finding the share holder flat and retiring it.
                        stock_key = f"{cycle['live_key']}#stock"
                        stock = live.get(stock_key)
                        if taken and stock is None and cycle["open_qty"] == 0:
                            # Fully assigned: the whole position is shares now.
                            _retire(cycle["live_key"])
                            cycle["live_key"] = stock_key
                            live[stock_key] = cycle
                        elif taken:
                            # Only part of the position was assigned (or an
                            # earlier part already was), so it is two things at
                            # one strike: the shares (which will carry the
                            # covered calls) and the puts still short. One row
                            # cannot say both — status, expiration and capital
                            # would each have to describe one and lie about the
                            # other — so the shares go to one share cycle and
                            # the puts keep this one. Premium follows the
                            # contracts pro rata: the assigned ones' share
                            # reduces the stock's basis, the rest stays open.
                            share = taken / (taken + cycle["open_qty"])
                            if stock is None:
                                stock = _new(stock_key, e["date"])
                                stock["has_option"] = True
                                stock["has_put"]    = True
                                stock["stages"]     = list(cycle["stages"])
                                stock["open_date"]  = cycle["open_date"]
                            stock["put_strike"] = cycle["put_strike"]
                            stock["put_exp"]    = cycle["put_exp"]
                            moved_prem = round(cycle["premium"] * share, 2)
                            moved_fees = round(cycle["fees"] * share, 2)
                            stock["premium"] += moved_prem
                            stock["fees"]    += moved_fees
                            cycle["premium"] -= moved_prem
                            cycle["fees"]    -= moved_fees
                            for k in ("call_premium", "call_fees"):
                                moved = round(cycle[k] * share, 2)
                                stock[k] += moved
                                cycle[k] -= moved
                            _move_call_leg_share(cycle, stock, share)
                            if cycle["open_qty"] == 0:
                                # The last of the puts joined the shares; this
                                # row has nothing left to describe.
                                _retire(cycle["live_key"])
                                cycle["merged"] = True
                            else:
                                cycle["closed_date"] = None
                            cycle = stock
                    cycle["fees"]       += e["fees"]
                    cycle["shares"]     += e["shares"]
                    cycle["shares_in"]   = cycle.get("shares_in", 0) + e["shares"]
                    cycle["total_cost"] += abs(e["amount"])
                    # Contracts-equivalent of the stock taken on. Retiring the
                    # assigned puts above empties qty_by_exp, so this is what the
                    # row counts once the position is shares rather than options.
                    cycle["stock_qty"]  = cycle.get("stock_qty", 0) + int(e["shares"] // 100)
                    if not (e.get("pre_history") and cycle["stages"]) \
                            and cycle["stages"][-1:] != ["Exercised"]:
                        cycle["stages"].append("Assigned" if e["assigned"] else "Bought")
                else:  # SOLD
                    if e.get("transfer_out"):
                        # Shares that left are not always on one bought lot.
                        # Take them from bought lots first, then from any
                        # other lot still holding the symbol.
                        left = float(e["shares"])
                        holders = sorted(
                            _holders(),
                            key=lambda c: (0 if c.get("bought") else 1))
                        for cycle in holders:
                            if left <= 0.0001:
                                break
                            shares, total_cost = cycle["shares"], cycle["total_cost"]
                            if shares <= 0:
                                continue
                            q = min(left, shares)
                            avg = total_cost / shares
                            cycle["total_cost"] = total_cost - avg * q
                            cycle["shares"] = shares - q
                            cycle["stages"].append("Transferred out")
                            cycle["end_date"] = e["date"]
                            if cycle["shares"] <= 0.0001:
                                cycle["shares"] = 0
                                _retire(cycle["live_key"])
                            left -= q
                        continue
                    cycle = _sale_holder(e)
                    if cycle is None:
                        continue
                    if e["assigned"] and e["shares"]:
                        # The exercised calls are spent.
                        px, left = e["amount"] / e["shares"], int(e["shares"] // 100)
                        for leg, q in cycle["calls"].items():
                            if left and q > 0 and abs(float(leg[0]) - px) < 0.005:
                                used = min(q, left)
                                cycle["calls"][leg] -= used
                                left -= used
                    cycle["fees"] += e["fees"]
                    shares, total_cost = cycle["shares"], cycle["total_cost"]
                    if shares > 0:
                        avg = total_cost / shares
                        q   = min(e["shares"], shares)
                        cycle["stock_pnl"]  += e["amount"] - avg * q
                        cycle["total_cost"]  = total_cost - avg * q
                        cycle["shares"]      = shares - q
                    else:
                        cycle["stock_pnl"] += e["amount"]
                    cycle["stages"].append("Transferred out" if e.get("transfer_out")
                                           else "Called away" if e["assigned"] else "Sold")
                    cycle["end_date"] = e["date"]
                    if cycle["shares"] <= 0:
                        _retire(cycle["live_key"])

    # Only wheel cycles (those with at least one option leg) belong here;
    # pure stock buys/sells live in the Long Stock Positions table.
    rows = []
    for c in cycles:
        if (c["has_option"] or c.get("bought")) and not c.get("merged"):
            rows.extend(_holding_rows(c, outcomes))
    return rows + _blended_rows(rows)


def _unit(unit: str, n: float) -> str:
    """'contracts'/'shares', singular for exactly one."""
    return unit[:-1] if n == 1 else unit


def _long_option_row(c: dict) -> dict:
    """Display row for a bought option (a LEAP, or any long call/put).

    Cash-basis like everything else: the purchase is a realized debit and the
    sale a realized credit, so Premium is their net and the P&L follows. While
    open, Cost Basis is what one contract cost per share (fees in) and
    Recovery is the underlying price at which the option is worth that at
    expiration — strike + cost for a call, strike − cost for a put. Neither is
    a share price, so the row stays out of the symbol's blended basis.
    """
    L       = c["long"]
    strike  = float(L["strike"])
    premium = round(c["premium"], 2)
    fees    = round(c["fees"], 2)
    pnl     = round(premium - fees, 2)
    bought  = c.get("long_bought", 0) or 1
    open_q  = c.get("long_qty", 0)
    cost    = c.get("long_cost", 0.0)
    per_sh  = cost / (bought * 100)
    exp_d   = _parse_mdy(L["exp"])
    today   = date.today()
    if open_q > 0:
        status = "Expired" if exp_d and exp_d < today else "Open"
    else:
        status = "Sold"
    live = status == "Open"

    open_d = _parse_mdy(c["open_date"])
    end_d  = (today if live else
              exp_d if status == "Expired" else _parse_mdy(c["end_date"] or "")) or today
    days   = (end_d - open_d).days if open_d else 0
    ror = ""
    if not live and cost > 0 and days > 0:
        ror = f"{(pnl / cost) * (7 / days) * 100:.2f}%"
    stages = c["stages"] + ([] if c["stages"][-1:] == ["Sold"] else [status])
    capital = cost * open_q / bought if live else cost
    recovery = strike + per_sh if L["type"] == "CALL" else strike - per_sh
    return {
        "symbol":     c["sym"],
        "opened":     c["open_date"],
        "lifecycle":  " → ".join(stages),
        "qty":        str(open_q if live else bought),
        "unit":       _unit("contracts", open_q if live else bought),
        "strike":     L["strike"],
        "premium":    f"{premium:.2f}",
        "expiration": L["exp"] if status != "Sold" else (c["end_date"] or L["exp"]),
        "status":     status,
        "_itm_side":  ("P" if L["type"] == "PUT" else "C") if live else "",
        "weeks_held": f"{days / 7:.1f}" if days >= 0 else "",
        "fees":       f"{fees:.2f}",
        "weekly_ror": ror,
        "assn_price": "",
        "cost_basis": f"{per_sh:.2f}" if live else f"{pnl:+,.2f}",
        "recovery":   f"{recovery:.2f}" if live else "",
        "_basis":     None,
        "_recovery":  None,
        "_shares":    0.0,
        "_capital":   capital,
    }


def _call_leg(cycle: dict, leg: tuple) -> dict:
    return cycle.setdefault("call_legs", {}).setdefault(
        leg, {"premium": 0.0, "fees": 0.0})


def _carry_call_cash(cycle: dict, old: tuple, new: tuple,
                     closed: int, before: int) -> None:
    """Move the closed contracts' call cash from the leg a roll replaced."""
    if closed <= 0 or before <= 0:
        return
    slot = cycle.get("call_legs", {}).get(old)
    if not slot:
        return
    share = min(closed, before) / before
    moved_p = slot["premium"] * share
    moved_f = slot["fees"] * share
    slot["premium"] -= moved_p
    slot["fees"] -= moved_f
    dest = _call_leg(cycle, new)
    dest["premium"] += moved_p
    dest["fees"] += moved_f


def _carry_paired_roll(cycle: dict, new: tuple, qty: int) -> None:
    """Carry a ledger roll's closed-call cash onto the calls that replaced them.

    The buyback is applied first, so the old leg already holds its credit and
    the buyback debit. One roll can sell more than one new expiration; each
    sale takes its share of that closed cash.
    """
    pending = cycle.get("_roll_pending")
    if not pending or qty <= 0:
        return
    left = qty
    for old, item in pending.items():
        if left <= 0:
            break
        if "left_q" not in item:
            slot = cycle.get("call_legs", {}).get(old) or {
                "premium": 0.0, "fees": 0.0}
            share = (item["closed"] / item["before"]) if item["before"] else 0.0
            item["pool_p"] = slot["premium"] * share
            item["pool_f"] = slot["fees"] * share
            item["left_p"] = item["pool_p"]
            item["left_f"] = item["pool_f"]
            item["left_q"] = item["closed"]
            if old in cycle.get("call_legs", {}):
                cycle["call_legs"][old]["premium"] -= item["pool_p"]
                cycle["call_legs"][old]["fees"] -= item["pool_f"]
        take = min(left, item["left_q"])
        if take <= 0:
            continue
        if take == item["left_q"]:
            moved_p, moved_f = item["left_p"], item["left_f"]
        else:
            moved_p = item["pool_p"] * take / item["closed"]
            moved_f = item["pool_f"] * take / item["closed"]
        item["left_p"] -= moved_p
        item["left_f"] -= moved_f
        item["left_q"] -= take
        dest = _call_leg(cycle, new)
        dest["premium"] += moved_p
        dest["fees"] += moved_f
        left -= take
    if all(item.get("left_q", item["closed"]) <= 0 for item in pending.values()):
        cycle.pop("_roll_pending", None)


def _move_call_leg_share(src: dict, dst: dict, share: float) -> None:
    """Move part of each call leg's cash when a partial assignment splits a cycle."""
    for leg, slot in list(src.get("call_legs", {}).items()):
        moved_p = round(slot["premium"] * share, 2)
        moved_f = round(slot["fees"] * share, 2)
        dest = _call_leg(dst, leg)
        dest["premium"] += moved_p
        dest["fees"] += moved_f
        slot["premium"] -= moved_p
        slot["fees"] -= moved_f


def _open_call_legs(c: dict) -> list[tuple]:
    """Open calls on a holding, as (expiration date, strike, expiration, contracts)."""
    today = date.today()
    legs = []
    for (strike, exp), qty in c.get("calls", {}).items():
        when = _parse_mdy(exp)
        if qty > 0 and when and when >= today:
            legs.append((when, strike, exp, int(qty)))
    legs.sort(key=lambda item: (item[0], float(item[1])))
    return legs


def _holding_rows(c: dict, outcomes: dict[tuple, str]) -> list[dict]:
    """One holding row, or one row per call expiration when a strike is split."""
    row = _cycle_to_row(c, outcomes)
    if row.get("status") != "Holding" or c.get("shares", 0) <= 0:
        return [row]
    legs = _open_call_legs(c)
    by_strike: dict[str, set] = {}
    for _, strike, exp, _ in legs:
        by_strike.setdefault(strike, set()).add(exp)
    if not any(len(exps) > 1 for exps in by_strike.values()):
        return [row]
    return _split_holding_calls(c, row, legs)


def _split_holding_calls(c: dict, row: dict, legs: list[tuple]) -> list[dict]:
    """Share lines for each open call expiration, with that line's call premium."""
    shares = float(c["shares"])
    covered = sum(qty * 100 for _, _, _, qty in legs)
    pieces = [(strike, exp, qty * 100, (strike, exp))
              for _, strike, exp, qty in legs]
    leftover = shares - covered
    if leftover > 0.5:
        pieces.append(("", "uncovered", leftover, None))
    # A call count above the shares stays on the lines; the share total does not grow.
    if covered > shares + 0.5 and pieces:
        scale = shares / covered
        pieces = [(k, exp, qty * scale, leg) for k, exp, qty, leg in pieces]

    put_prem = c["premium"] - c.get("call_premium", 0.0)
    put_fees = c["fees"] - c.get("call_fees", 0.0)
    open_keys = {leg for *_, leg in pieces if leg is not None}
    legs_cash = c.get("call_legs") or {}
    open_prem = sum(legs_cash.get(leg, {}).get("premium", 0.0) for leg in open_keys)
    open_fees = sum(legs_cash.get(leg, {}).get("fees", 0.0) for leg in open_keys)
    rest_prem = c.get("call_premium", 0.0) - open_prem
    rest_fees = c.get("call_fees", 0.0) - open_fees

    out = []
    prem_left = round(c["premium"], 2)
    fee_left = round(c["fees"], 2)
    call_left = c.get("call_premium", 0.0)
    call_fee_left = c.get("call_fees", 0.0)
    cost_left = c["total_cost"]
    stock_left = c.get("stock_pnl", 0.0)
    for i, (strike, exp, qty, leg) in enumerate(pieces):
        last = i == len(pieces) - 1
        weight = qty / shares if shares else 0.0
        leg_cash = legs_cash.get(leg, {}) if leg is not None else {}
        if last:
            prem = prem_left
            fees = fee_left
            call_prem = call_left
            call_fees = call_fee_left
            cost = cost_left
            stock_pnl = stock_left
        else:
            call_prem = leg_cash.get("premium", 0.0) + rest_prem * weight
            call_fees = leg_cash.get("fees", 0.0) + rest_fees * weight
            prem = round(put_prem * weight + call_prem, 2)
            fees = round(put_fees * weight + call_fees, 2)
            cost = c["total_cost"] * weight
            stock_pnl = c.get("stock_pnl", 0.0) * weight
            prem_left = round(prem_left - prem, 2)
            fee_left = round(fee_left - fees, 2)
            call_left -= call_prem
            call_fee_left -= call_fees
            cost_left -= cost
            stock_left -= stock_pnl
        line = dict(row)
        line["qty"] = f"{qty:g}"
        line["unit"] = _unit("shares", qty)
        line["strike"] = strike
        line["expiration"] = exp
        line["premium"] = f"{prem:.2f}"
        line["fees"] = f"{fees:.2f}"
        line["_itm_side"] = "C" if exp not in ("", "uncovered") else ""
        assn = cost / qty if qty else 0.0
        put_net = (prem - fees) - (call_prem - call_fees)
        basis = (cost - put_net) / qty if qty else 0.0
        recovery = basis - (call_prem - call_fees) / qty if qty else 0.0
        line["assn_price"] = f"{assn:.2f}"
        line["cost_basis"] = f"{basis:.2f}"
        line["recovery"] = f"{recovery:.2f}"
        line["_basis"] = basis
        line["_recovery"] = recovery
        line["_shares"] = qty
        line["_capital"] = cost
        total_pnl = prem + stock_pnl - fees
        line["_pnl"] = total_pnl
        close_d = _parse_mdy(exp) if exp not in ("", "uncovered") else None
        open_d = _parse_mdy(c["open_date"])
        ror_end = close_d or date.today()
        days_ror = (ror_end - open_d).days if open_d else 0
        line["_days_ror"] = days_ror
        if cost > 0 and days_ror > 0 and not c.get("pre_history"):
            line["weekly_ror"] = (
                f"{(total_pnl / cost) * (7 / days_ror) * 100:.2f}%")
        else:
            line["weekly_ror"] = ""
        out.append(line)
    return out


def _cycle_to_row(c: dict, outcomes: dict[tuple, str]) -> dict:
    if c.get("long"):
        return _long_option_row(c)
    strike = float(c["put_strike"]) if c["put_strike"] else 0.0
    qty    = c["qty_by_exp"].get(c["put_exp"], 0) or c.get("stock_qty", 0)
    # Contracts open at this strike may sit at more than one expiration; a
    # live row counts all that haven't passed, not just the latest.
    if c["shares"] <= 0:
        today = date.today()
        live_qty = sum(q for x, q in c["qty_by_exp"].items()
                       if q > 0 and (_parse_mdy(x) or date.min) >= today)
        if live_qty and live_qty != qty:
            qty = live_qty
    premium    = round(c["premium"], 2)
    fees       = round(c["fees"], 2)
    stock_pnl  = round(c["stock_pnl"], 2)
    total_pnl  = round(premium + stock_pnl - fees, 2)

    # Status
    if c["shares"] > 0:
        status = "Holding"
    elif c["stages"][-1:] == ["Transferred out"]:
        status = "Transferred"
    elif "Sold" in c["stages"]:
        status = "Sold"
    elif "Called away" in c["stages"]:
        status = "Called away"
    elif c.get("has_put") and c.get("qty_known", True) and c.get("open_qty", 0) == 0:
        # Bought back to flat — the contracts are gone, whatever the calendar says.
        status = "Closed"
    else:
        key = (c["sym"], c["put_exp"], c["put_strike"], "PUT")
        status = outcomes.get(key)
        if status is None:
            # No RAD row for this leg. TOS emits those zero-amount "Removed due
            # to Expiration/Assignment" lines on short statement ranges but
            # drops them from a long full-history export, so their absence says
            # nothing about whether the position is still live — falling back to
            # "Open" leaves months of settled cycles sitting in the table. An
            # assignment always attaches stock (a "BOT n SYM UPON" row), which
            # lands this cycle in the Holding/Sold/Called away branches above,
            # so a cycle that reaches here with its expiration behind it kept
            # the premium and closed out.
            exp_d = _parse_mdy(c["put_exp"]) if c["put_exp"] else None
            status = "Expired" if exp_d and exp_d < date.today() else "Open"

    # Lifecycle path (dedup consecutive)
    path = []
    for s in c["stages"]:
        if not path or path[-1] != s:
            path.append(s)
    if path and path[-1] not in ("Sold", "Called away", "Transferred out") and status not in path:
        path.append(status)
    if c.get("pre_history") and path and path[0] == "Bought":
        path[0] = "Transferred in"
    # Share rows count shares; option rows count contracts (a bought-back
    # put reports the most it had open, not the zero it ended at).
    if c.get("shares_in"):
        shown_qty = c["shares"] if c["shares"] > 0 else c["shares_in"]
    else:
        shown_qty = qty or c.get("peak_qty", 0)

    if status == "Holding" and path and path[-1] == "Holding" and "Call" in path:
        # No call open on the shares any more: say how the last one ended,
        # or the row reads as if a call were still written against them.
        calls = c.get("calls", {})
        if calls and not any(q > 0 and (_parse_mdy(exp) or date.max) >= date.today()
                             for (_, exp), q in calls.items()):
            ended = ("Call expired" if any(q > 0 for q in calls.values())
                     else "Call closed")
            i = len(path) - 1 - path[::-1].index("Call")
            path[i] = ended
    lifecycle = " → ".join(path)

    completed = status in ("Sold", "Called away", "Expired", "Closed", "Transferred")

    # Timing. A bought-back cycle ends the day it went flat, not on the
    # expiration its last contract would have run to.
    open_d = _parse_mdy(c["open_date"])
    end_str = c["closed_date"] if status == "Closed" and c.get("closed_date") else c["end_date"]
    close_d = _parse_mdy(end_str) if end_str else None

    # Held shares show the nearest call still open, not the last call written:
    # a call that expires worthless leaves no row on the statement (TOS posts
    # its removal days later, if at all), so its date would sit here as if the
    # shares were still covered. Past its expiration it's over. With no call
    # open the shares are uncovered — capital is still at work through today.
    # The same strike at more than one expiration is split onto its own lines
    # after this row is built.
    # A bought-back cycle ended the day it went flat (the Closed tab's "Ended").
    exp_cell = end_str or ""
    # Strike follows the same leg as Expiration: on held shares that is the
    # call, not the assigned put (whose strike is already Assn Price) — a 22
    # put assigned and then covered by a 20 call read as a 22 call.
    strike_cell = c["put_strike"] or ""
    if status == "Holding":
        today = date.today()
        open_legs = [(d, k) for (k, exp), q in c.get("calls", {}).items()
                     if q > 0 and (d := _parse_mdy(exp)) and d >= today]
        open_exps = sorted(d for d, _ in open_legs)
        if open_exps:
            exp_cell = open_exps[0].strftime("%m/%d/%Y")
            strike_cell = "/".join(sorted({k for d, k in open_legs if d == open_exps[0]},
                                          key=float))
            # Capital stays committed until the last open call expires; the
            # last call *written* may be an earlier one, or already over.
            close_d  = open_exps[-1]
        else:
            exp_cell = "uncovered" if c.get("calls") else ""
            close_d  = None

    # Weeks Held = actual elapsed time (open → today for live, open → close for done)
    held_end  = date.today() if status in ("Open", "Holding") else (close_d or date.today())
    days_held = (held_end - open_d).days if open_d else 0
    weeks     = f"{days_held / 7:.1f}" if days_held >= 0 else ""
    if c.get("pre_history"):
        # The lot's real purchase date predates the statements, so elapsed
        # time — and any rate built on it — would be invented.
        weeks = ""

    # RoR denominator = full capital commitment: open → expiration for live positions,
    # open → close date for completed ones. Capital is locked until expiration, so
    # dividing by only days-held would overstate the annualised rate.
    ror_end  = close_d if completed else (close_d or date.today())
    days_ror = (ror_end - open_d).days if open_d else 0

    # Weekly RoR on deployed capital. Once assigned, the capital at work is the
    # stock held, not the collateral the put reserved — the put is gone, and its
    # contract count can legitimately be zero if it was bought back.
    capital = c["total_cost"] if c["shares"] > 0 else strike * 100 * qty
    ror = ""
    if capital > 0 and days_ror > 0 and not c.get("pre_history"):
        ror = f"{(total_pnl / capital) * (7 / days_ror) * 100:.2f}%"

    # Cost Basis (open/holding) vs Total P&L (completed)
    # basis/shares are also kept numerically so concurrent positions on one
    # symbol can be blended into a summary row.
    #
    # Three target prices for shares:
    #   assn     — the price paid at assignment (average, if assigned in parts)
    #   basis    — assn less the put premium, net of fees: what the shares cost
    #              (also the IRS treatment — put premium reduces stock basis)
    #   recovery — basis less the call premium, net of fees: the exit price that
    #              gets the whole cycle back to even. Fees on the stock legs
    #              themselves sit in fees with the puts, raising basis.
    # An open put shows basis only: it is the price paid if assigned now, and
    # with no shares there are no calls to bring a recovery below it.
    assn = basis = recovery = None
    shares_eq = 0.0
    call_net = c.get("call_premium", 0.0) - c.get("call_fees", 0.0)
    put_net  = (premium - fees) - call_net
    if status == "Holding" and c["shares"] > 0:
        assn      = c["total_cost"] / c["shares"]
        basis     = (c["total_cost"] - put_net) / c["shares"]
        recovery  = basis - call_net / c["shares"]
        shares_eq = c["shares"]
        pnl_cell  = f"{basis:.2f}"
    elif status == "Open" and capital > 0:
        basis     = strike - (premium - fees) / (qty * 100)
        recovery  = basis
        shares_eq = qty * 100
        pnl_cell  = f"{basis:.2f}"
    else:
        pnl_cell = f"{total_pnl:+,.2f}"

    return {
        "symbol":     c["sym"],
        "opened":     "transferred" if c.get("pre_history") else c["open_date"],
        "lifecycle":  lifecycle,
        # Share rows count shares; option rows count contracts.
        "qty":        f"{shown_qty:g}",
        "unit":       _unit("shares" if c.get("shares_in") else "contracts", shown_qty),
        "strike":     strike_cell,
        "premium":    f"{premium:.2f}",
        "expiration": exp_cell,
        "status":     status,
        "_itm_side":  ("C" if status == "Holding" and exp_cell not in ("", "uncovered")
                       else "P" if status == "Open" and strike_cell else ""),
        "weeks_held": weeks,
        "fees":       f"{fees:.2f}",
        "weekly_ror": ror,
        "assn_price": f"{assn:.2f}" if assn is not None else "",
        "cost_basis": pnl_cell,
        # Open puts carry recovery numerically (for the blend) but don't show
        # it: it would only repeat the basis beside it.
        "recovery":   f"{recovery:.2f}" if assn is not None else "",
        "_basis":     basis,
        "_recovery":  recovery,
        "_shares":    shares_eq,
        "_capital":   capital,
        "_pnl":       total_pnl,
        "_days_ror":  days_ror,
    }


def _blended_ror(live: list[dict]) -> str:
    """Avg Weekly RoR for the lines a blended row summarizes.

    Profit and capital are added, then the rate uses the same formula as one
    line: profit ÷ capital × 7 ÷ days. The days are the capital-weighted
    average of each line's own open-to-expiration span, because the lines do
    not share an open date or an expiration.
    """
    capital = 0.0
    pnl = 0.0
    weighted_days = 0.0
    for r in live:
        cap = float(r.get("_capital") or 0.0)
        days = float(r.get("_days_ror") or 0.0)
        if cap <= 0 or days <= 0 or not r.get("weekly_ror"):
            return "—"
        capital += cap
        pnl += float(r.get("_pnl") or 0.0)
        weighted_days += days * cap
    if capital <= 0 or weighted_days <= 0:
        return "—"
    days = weighted_days / capital
    return f"{(pnl / capital) * (7 / days) * 100:.2f}%"


def _blended_rows(rows: list[dict]) -> list[dict]:
    """One summary row per symbol carrying more than one live position.

    Concurrent short puts at different strikes each have their own basis, but
    what they come to together — the price per share you'd end up paying if all
    of them were assigned — appears on none of the individual lines, so it gets
    a row of its own. Assigned stock counts too, weighted by its shares.
    """
    by_sym: dict[str, list[dict]] = {}
    for r in rows:
        if (r["status"] in ("Open", "Holding")
                and r.get("_basis") is not None and r.get("_shares")):
            by_sym.setdefault(r["symbol"], []).append(r)

    out: list[dict] = []
    for sym, live in sorted(by_sym.items()):
        if len(live) < 2:
            continue
        shares = sum(r["_shares"] for r in live)
        value  = sum(r["_basis"] * r["_shares"] for r in live)
        recov  = sum(r["_recovery"] * r["_shares"] for r in live)
        held   = [r for r in live if r.get("assn_price")]
        held_sh = sum(r["_shares"] for r in held)
        assn   = (sum(float(r["assn_price"]) * r["_shares"] for r in held) / held_sh
                  if held_sh else None)
        out.append({
            "symbol":     sym,
            "opened":     "— blended —",
            "lifecycle":  "",
            # All options: contracts. Any shares: the share count the blended
            # basis is averaged over (open puts as the shares they'd bring).
            "qty":        (f"{sum(float(r['qty']) for r in live):g}"
                           if all(r.get("unit", "").startswith("contract") for r in live)
                           else f"{sum(r['_shares'] for r in live):g}"),
            "unit":       ("contracts" if all(r.get("unit", "").startswith("contract")
                                               for r in live) else "shares"),
            "strike":     "—",
            "premium":    f"{sum(float(r['premium']) for r in live):.2f}",
            "expiration": "—",
            "status":     "Blended",
            "weeks_held": "—",
            "fees":       f"{sum(float(r['fees']) for r in live):.2f}",
            "weekly_ror": _blended_ror(live),
            # Assn Price blends only the shares actually held; basis and
            # recovery blend everything, as if the open puts were assigned too.
            "assn_price": f"{assn:.2f}" if assn is not None else "",
            "cost_basis": f"{value / shares:.2f}",
            "recovery":   f"{recov / shares:.2f}",
            # Summary of rows already counted individually — carried for display
            # only. Tag exposure skips Blended so capital isn't counted twice.
            "_capital":   sum(r.get("_capital") or 0.0 for r in live),
        })
    return out


# Statuses that still tie up capital. "Blended" is a per-symbol summary of rows
# already in this set, so it displays capital but never contributes to exposure.
_LIVE_STATUSES = ("Open", "Holding")


def _load_account_file(path: Path) -> tuple[list[dict], dict, dict, float | None]:
    """(events, outcomes, holdings, available_cash) from an account's events file.

    Raises on a missing or unreadable file; the caller decides what that means.
    """
    data = json.loads(path.read_text())
    outcomes = {_outcome_unkey(k): v for k, v in data.get("outcomes", {}).items()}
    events = data.get("events", [])
    _drop_split_roll_duplicates(events)
    _drop_duplicate_assignments(events)
    cash = data.get("available_cash")
    try:
        available_cash = None if cash is None else float(cash)
    except (TypeError, ValueError):
        available_cash = None
    return events, outcomes, data.get("holdings", {}), available_cash


def load_account_book(acct: str) -> tuple[list[dict], dict, dict, float | None]:
    """(events, outcomes, holdings, available_cash) for one account.

    Prefers the raw ledger and derives the reshaped events the screens use.
    Falls back to the events file when no ledger has been stored yet.
    """
    if has_ledger(acct):
        events, outcomes, holdings, cash = derive_screens(acct)
        events = list(events)
        _drop_split_roll_duplicates(events)
        _drop_duplicate_assignments(events)
        return events, outcomes, holdings, cash
    return _load_account_file(events_path(acct))


_EXPORT_HEADER = ["Account", "Symbol", "Qty", "Unit", "Strike", "Capital",
                  "Pct of Book", "Premium", "Expiration", "Status",
                  "Assn/Buy Price", "Basis", "Recovery", "Tags"]
_EXPORT_FIELDS = ["symbol", "qty", "unit", "strike", "capital", "capital_pct",
                  "premium", "expiration", "status", "assn_price",
                  "cost_basis", "recovery", "tags"]
_EXPORT_NUMERIC = {"strike", "capital", "capital_pct", "premium",
                   "assn_price", "cost_basis", "recovery"}


def _export_num(s: str) -> str:
    """'$28,800' / '7.8%' → '28800' / '7.8'; anything else unchanged."""
    return s.replace("$", "").replace(",", "").replace("%", "").strip()


def _write_exposure_rows(w, acct: str, exp: dict) -> None:
    w.writerow([acct, "", f"{exp.get('total', 0.0):.0f}", "at risk"])
    for t, c, pct in exp.get("by_tag", []):
        w.writerow([acct, t, f"{c:.0f}", f"{pct:.1f}"])
    if exp.get("untagged"):
        w.writerow([acct, "Not in durable-tags.json",
                    ", ".join(exp["untagged"]), ""])


def write_chat_export(fh, books: list[tuple[str, list[dict]]]) -> int:
    """Write the "Export for Chat" CSV for ``books`` [(account, rows), …].

    ``rows`` are _reconstruct_wheels() output. Live positions only — exposure
    counts nothing else, so the on-screen range filter can't change them.
    Numbers are written bare (no $, no %, no thousands separators) so they
    arrive as numbers rather than strings. Every data row names its account.
    Returns the live positions written.
    """
    w = csv.writer(fh)
    n_live = 0
    all_live: list[dict] = []
    exposures: list[tuple[str, dict]] = []
    w.writerow(["Positions", str(date.today())])
    w.writerow([])
    w.writerow(_EXPORT_HEADER)
    for acct, rows in books:
        label = acct or "account"
        rows = [dict(r) for r in rows]          # annotation writes into them
        exp = _annotate_tags_and_capital(rows)
        live = sorted((r for r in rows if r["status"] in _LIVE_STATUSES),
                      key=_row_sort_key)
        all_live += live
        n_live += len(live)
        exposures.append((label, exp))
        for r in live:
            w.writerow([label] + [
                _export_num(str(r.get(f, ""))) if f in _EXPORT_NUMERIC
                else str(r.get(f, "")) for f in _EXPORT_FIELDS])

    w.writerow([])
    w.writerow(["Tag Exposure"])
    w.writerow([])
    w.writerow(["Account", "Tag", "Capital", "Pct of Book"])
    for label, exp in exposures:
        _write_exposure_rows(w, label, exp)
    w.writerow([])
    w.writerow(["Note", "Tags overlap, so Pct of Book sums past 100%"])

    if len(books) > 1:
        combined = _annotate_tags_and_capital([dict(r) for r in all_live])
        w.writerow([])
        w.writerow(["Tag Exposure (all " + str(len(books)) + " accounts)"])
        w.writerow([])
        w.writerow(["Account", "Tag", "Capital", "Pct of Book"])
        _write_exposure_rows(
            w, "all " + str(len(books)) + " accounts", combined)
        w.writerow([])
        w.writerow(["Note", "Tags overlap, so Pct of Book sums past 100%"])
    return n_live


# Stored broker field order. Schwab and tastytrade keep their own names, so a
# mixed file has both sets; a cell is blank when that broker did not store it.
_TX_SCHWAB_FIELDS = [
    "activityId", "time", "tradeDate", "settlementDate", "type", "status",
    "description", "netAmount", "orderId", "positionId", "qualifiedDividend",
    "subAccount", "accountNumber", "transferItems",
]
_TX_TASTY_FIELDS = [
    "id", "executed-at", "created-at", "transaction-date", "transaction-type",
    "transaction-sub-type", "action", "symbol", "underlying-symbol",
    "instrument-type", "description", "quantity", "price", "value",
    "value-effect", "net-value", "net-value-effect", "commission",
    "commission-effect", "clearing-fees", "clearing-fees-effect",
    "regulatory-fees", "regulatory-fees-effect",
    "proprietary-index-option-fees", "proprietary-index-option-fees-effect",
    "is-estimated-fee", "currency", "exchange", "destination-venue",
    "order-id", "exec-id", "account-number",
]


def _tx_export_cell(value) -> str:
    """One stored field as CSV text. Nested rows stay JSON."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def _tx_export_fields(books: list[tuple[str, str, list[dict]]]) -> list[str]:
    known = []
    seen = set()
    for name in (*_TX_SCHWAB_FIELDS, *_TX_TASTY_FIELDS):
        if name not in seen:
            known.append(name)
            seen.add(name)
    extra = sorted({
        key for _acct, _source, rows in books for row in rows
        for key in row if key not in seen
    })
    return known + extra


def write_transactions_export(fh, books: list[tuple[str, str, list[dict]]]) -> int:
    """Write stored ledger rows for ``books`` [(account, source, rows), …].

    One file, one row per stored transaction, account named on every row.
    Field names and values are the ones the ledger stored. Returns the rows
    written.
    """
    w = csv.writer(fh)
    fields = _tx_export_fields(books)
    w.writerow(["Transactions", str(date.today())])
    w.writerow([])
    w.writerow(["Account", "Source", *fields])
    n = 0
    for acct, source, rows in books:
        label = acct or "account"
        for row in rows:
            w.writerow([label, source] + [
                _tx_export_cell(row.get(name)) for name in fields])
            n += 1
    return n


def _annotate_tags_and_capital(rows: list[dict]) -> dict:
    """Fill each row's tags / capital / % of book in place; return the exposure.

    Capital is only shown where it is still at risk — a closed cycle's
    collateral has been released, and showing it would inflate every
    concentration read. Returned dict:

        {"total": float,
         "by_tag": [(tag, capital, pct), …]  (largest first),
         "by_symbol": [(symbol, capital, pct, tags), …],
         "untagged": [symbol, …]}
    """
    total = sum(r.get("_capital") or 0.0
                for r in rows if r["status"] in _LIVE_STATUSES)

    by_tag: dict[str, float] = {}
    by_symbol: dict[str, float] = {}
    sym_tags: dict[str, list[str]] = {}
    untagged: set[str] = set()

    for r in rows:
        sym = r["symbol"]
        tags, researched = tags_for(sym)
        sym_tags[sym] = tags
        r["tags"] = ", ".join(tags) if researched else "UNTAGGED"
        if researched and not tags:
            r["tags"] = "—"

        cap = r.get("_capital") or 0.0
        live = r["status"] in _LIVE_STATUSES
        if live or r["status"] == "Blended":
            r["capital"] = f"${cap:,.0f}" if cap else ""
            r["capital_pct"] = f"{cap / total * 100:.1f}%" if (cap and total) else ""
        else:
            r["capital"] = ""
            r["capital_pct"] = ""

        if not live or not cap:
            continue
        by_symbol[sym] = by_symbol.get(sym, 0.0) + cap
        if not researched:
            untagged.add(sym)
        for t in tags:
            by_tag[t] = by_tag.get(t, 0.0) + cap

    def _pct(v):
        return (v / total * 100) if total else 0.0

    return {
        "total": total,
        "by_tag": [(t, v, _pct(v))
                   for t, v in sorted(by_tag.items(), key=lambda kv: -kv[1])],
        "by_symbol": [(s, v, _pct(v), sym_tags.get(s, []))
                      for s, v in sorted(by_symbol.items(), key=lambda kv: -kv[1])],
        "untagged": sorted(untagged),
    }




