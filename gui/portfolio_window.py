from datetime import datetime

from PyQt6.QtWidgets import (
    QMainWindow, QTabWidget, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QComboBox, QDateEdit, QMessageBox,
    QDialog, QTextBrowser, QDialogButtonBox, QToolButton, QMenu,
    QWidgetAction, QCheckBox, QPlainTextEdit,
)
from PyQt6.QtCore import QDate, QSettings, QThread, pyqtSignal
from PyQt6.QtGui import QFont

from . import account_store
from .positions_tab import PortfolioTab
from .gains_tab     import GainsTab, WeeklyRorTab, _RANGE_OPTIONS
from .tasty_import  import account_label as tt_account_label
from .tasty_import  import fetch_account_bundle as tt_fetch_bundle
from .schwab_import import list_accounts as schwab_list_accounts
from .schwab_import import fetch_account_bundle as schwab_fetch_bundle


class _AccountsListWorker(QThread):
    """List Schwab + tastytrade accounts off the UI thread."""
    finished_ok = pyqtSignal(dict)   # {schwab: [...], tastytrade: [...], errors: [...]}

    def run(self):
        out = {"schwab": [], "tastytrade": [], "errors": []}

        try:
            from core import schwab_client
            if not schwab_client.SCHWAB_TOKEN_FILE.exists():
                out["errors"].append(
                    "Schwab: no token — run gui-env/bin/python -m core.schwab_client login")
            else:
                client = schwab_client.get_client(interactive=False)
                out["schwab"] = [
                    {**a, "source": "schwab"} for a in schwab_list_accounts(client)]
        except Exception as e:
            from core.schwab_client import is_auth_error
            if is_auth_error(e):
                out["errors"].append(
                    "Schwab: login expired — run gui-env/bin/python -m core.schwab_client login")
            else:
                out["errors"].append(f"Schwab: {e}")

        try:
            from core.tastytrade_client import TASTY_CREDS_FILE, get_client
            if not TASTY_CREDS_FILE.exists():
                out["errors"].append(
                    f"tastytrade: {TASTY_CREDS_FILE} not found")
            else:
                client = get_client()
                out["tastytrade"] = [
                    {"number": a["number"], "nickname": a["nickname"],
                     "label": tt_account_label(a["number"], a["nickname"]),
                     "source": "tastytrade"}
                    for a in client.accounts()]
        except Exception as e:
            out["errors"].append(f"tastytrade: {e}")

        self.finished_ok.emit(out)


class _SyncWorker(QThread):
    """Fetch + convert transactions for ticked Schwab and/or tastytrade accounts."""
    progress = pyqtSignal(str)
    finished_ok = pyqtSignal(list)   # [{bundle, source}, ...]
    failed = pyqtSignal(str)

    def __init__(self, accounts: list[dict], existing_events: dict[str, list]):
        super().__init__()
        self._accounts = accounts
        self._existing = existing_events

    def run(self):
        try:
            results = []
            schwab = [a for a in self._accounts if a.get("source") == "schwab"]
            tasty = [a for a in self._accounts if a.get("source") == "tastytrade"]

            if schwab:
                from core import schwab_client
                client = schwab_client.get_client(interactive=False)
                for acct in schwab:
                    self.progress.emit(f"Syncing {acct['label']}…")
                    bundle = schwab_fetch_bundle(
                        client, acct["number"], acct["hash"],
                        self._existing.get(acct["label"], []))
                    results.append({"bundle": bundle, "source": "Schwab"})

            if tasty:
                from core.tastytrade_client import get_client
                client = get_client()
                for acct in tasty:
                    self.progress.emit(f"Syncing {acct['label']}…")
                    bundle = tt_fetch_bundle(
                        client, acct["number"], acct.get("nickname") or "",
                        self._existing.get(acct["label"], []))
                    results.append({"bundle": bundle, "source": "tastytrade"})

            self.finished_ok.emit(results)
        except Exception as e:
            try:
                from core.schwab_client import is_auth_error
                auth = is_auth_error(e)
            except Exception:
                auth = False
            if auth:
                self.failed.emit(
                    "Schwab login expired — run: "
                    "gui-env/bin/python -m core.schwab_client login")
            else:
                self.failed.emit(str(e))


_HELP_HTML = """
<h2>Portfolio Tracker — Calculations &amp; Methodology</h2>

<p><b>Data source.</b> <b>Sync accounts</b> pulls transaction history and
available cash for new trades from Schwab and/or tastytrade for the accounts
you tick. Each sync appends new broker transactions, keyed by Schwab
<code>activityId</code> or tastytrade <code>id</code>, to
<code>data/transactions_&lt;acct&gt;.json</code>. The first sync pulls the
history the account needs, inside Schwab's 364-day limit. Later syncs ask
only for transactions since that account's last successful sync. If that
gap is over a year, the sync warns and does not ask Schwab for a window it
will reject. Positions and returns are computed from that ledger. tastytrade accounts are labelled
<code>TT &lt;nickname&gt;</code>; Schwab labels look like
<code>54307060SCHW (LSO)</code>.</p>

<p><b>Export for Chat.</b> Tick the accounts, then export positions or
transactions. Positions writes the live rows and tag exposure. Transactions
writes the stored ledger rows. Both write one CSV, and every row names its
account. The transactions export reads the stored ledger and does not sync.</p>

<p><b>Multiple accounts.</b> Each statement is routed to its own account's files
by the account number in the statement header, so several accounts accumulate
history side by side. Pick the account to view with the <b>Account</b> selector
in the top bar; <b>Available cash</b> next to it is free cash for new CSPs from
the last sync (Schwab cash-available / non-marginable BP; tastytrade derivative
buying power). Importing a statement switches to (or creates) that account.
<b>Clear Account</b> erases only the selected account's history. History grows
across years as you import — you don't need to keep the CSVs.</p>

<h3>Global Range (top bar)</h3>
<p>One control drives every tab: <b>1 Week, 3 Weeks, 3 Months, 1 Year, All Time,
Custom</b>. Relative ranges count back from the most recent data point (not
today). Custom uses the From/To dates. On the Positions tab, active
(Open/Holding) positions are always shown regardless of range.</p>

<h3>Positions tab</h3>
<p>One row per <i>live</i> wheel cycle (Put → Assigned → Covered Call → …),
reconstructed from the statement. Rows are always <b>grouped by ticker</b>: one
Symbol/Market cell spans each ticker's rows, and sorting on any column orders
the rows within each ticker and the tickers by their leading row (Blended stays
at the bottom of its group). Finished cycles — expired, closed, sold or
called away — move to the <b>Closed</b> tab, which shows their P&amp;L and is
filtered by the Range selector on the date each cycle opened. P&amp;L and RoR include all premiums plus the stock outcome,
net of fees. A roll — including one that changes strike — stays on the same
line, so a put rolled 12.5 → 13 and then assigned carries both strikes' premium.</p>
<p><b>OTM %</b> is how far the live option strike sits out of the money, as a
percent of the Market price: a put is (price − strike) ÷ price, a call is
(strike − price) ÷ price. In the money is negative. Uncovered share
rows and Blended rows leave it blank.</p>
<p><b>Target prices</b> (per share, net of fees):</p>
<ul>
<li><b>Assn/Buy Price</b> — what the shares cost: the strike for assigned
shares, the average purchase price for shares bought outright (averaged if
taken on in parts). Holding rows only.</li>
<li><b>Cost Basis</b> — Assn Price less the <i>put</i> premium. For an open put
it is the price you'd pay if assigned now.</li>
<li><b>Recovery</b> — Cost Basis less the <i>covered-call</i> premium: the exit
price at which the whole cycle breaks even. A call struck below it locks in a
loss if called away.</li>
<li><b>Blended</b> rows weight each live line by its shares (open puts counted
as if assigned); Assn/Buy Price there blends only shares actually held. Long
options are left out — their prices aren't share prices. Avg Weekly RoR adds
the lines' profit and capital, then uses the capital-weighted average of each
line's own open-to-expiration days.</li>
</ul>
<p><b>Qty / Unit.</b> Rows holding shares count shares; option rows count
contracts (a bought-back put shows the most it had open). A Blended row counts
contracts when every line is an option, otherwise shares — open puts as the
shares they'd bring if assigned, the same count its basis is averaged over.
When no call is open on held shares, Lifecycle says how the last one ended
(<i>Call expired</i> or <i>Call closed</i>).</p>
<p><b>Positions that don't start with a put</b>:</p>
<ul>
<li><b>Shares bought outright</b> are a long stock line; covered calls written
on them join it.</li>
<li><b>Long options</b> (a bought call or put, e.g. a LEAP) are their own line.
Premium is the net cash paid and received — the purchase is a realized debit,
the sale a realized credit. While open, Capital is what you paid, Cost Basis is
the option's cost per share, and Recovery is the underlying price at which it's
worth that at expiration (strike + cost for a call, strike − cost for a put).</li>
<li><b>Holdings from the statement.</b> Each import saves the statement's
Equities list (only a newer statement replaces it). Shares it lists that the
imported trades never bought are shown as <i>Transferred in</i> at the
statement's average cost, with no Weeks Held or RoR since the real purchase date
is unknown. Shares the trades bought that it no longer lists were moved to
another account: they close as <i>Transferred</i>, at cost, with no gain or loss.
Until an account has imported a statement with this version, shares bought
outright aren't shown for it.</li>
</ul>

<h3>P&amp;L Chart tab</h3>
<ul>
<li><b>Realized P&amp;L</b> = option premium cash flows + stock gains/losses
(average-cost basis), recognized on the trade/sale date (cash basis).</li>
<li><b>Fees</b> = commissions and misc fees from the statement's fee columns,
already subtracted from Realized and Total; shown so you can check them.</li>
<li><b>Total P&amp;L</b> = realized + unrealized. Unrealized marks open share
holdings to market using yfinance closes.</li>
<li><b>Net Deposits</b> is the capital that came into the account from outside:
each day's cash balance (from the statement's running BALANCE column) less all
trade cash to date — premiums, stock bought and sold, fees. That catches every
deposit, withdrawal, rollover and cash transfer, which TOS often leaves out of
the statement as rows (a full-history export omits them all). Shares moved
between accounts count at cost: in where they arrive, out where they leave.
Interest and dividends, being small and unlisted, land here too.</li>
<li>Net Deposits is the blue base; gain/loss bars stack on top (green/red).
Untick <i>Show deposits</i> to plot P&amp;L from a zero baseline so it autoscales.</li>
<li><b>RoR %</b> in the titles = P&amp;L ÷ net deposits.</li>
<li><b>With a range selected</b>, Realized, Total and Fees (and their bars) count
from the start of the range — what that window earned and paid — while Net
Deposits stays the account's capital at each date, so RoR is the window's gain
on the capital in the account.</li>
<li>The date axis is the union of all event dates (balance, trade, deposit), so a
trading day plots even if its end-of-day balance row hasn't posted yet.</li>
</ul>

<h3>Weekly RoR tab</h3>
<p>Return on the capital actually <b>deployed in option trades</b> — not total
account capital. Each bar is one week; the bar height is that week's RoR %, and
the number on top is the capital allocated that week.</p>
<p><b>Realized (numerator), per week:</b></p>
<ul>
<li><b>Option premium</b> is <i>accrued</i> — each leg's premium is spread evenly
across the business days it is open (trade date → to-open expiration; for rolls,
the further/to-open expiration). A week's premium is the sum of those daily
slices. So a put rolled out two weeks spreads its premium across those days, and
premium can accrue into future weeks until expiration.</li>
<li><b>Stock gain/loss</b> from selling assigned shares (average-cost basis) is
booked in full on the <b>day of sale</b> (not accrued).</li>
</ul>
<p><b>Allocated capital (denominator), per week:</b> the collateral of open
<b>short puts</b> (strike × 100 × contracts) averaged over the days a position is
open. Long stock positions and covered-call collateral are <i>not</i> counted.</p>
<p><b>Weekly RoR</b> = weekly realized ÷ weekly allocated. The tab shows two
stacked charts sharing the week axis: the <b>top</b> plots realized gain/loss in
dollars, the <b>bottom</b> plots RoR % on allocated capital (each RoR bar is
labelled with that week's allocated capital).</p>
<p><b>Bar colours:</b> past weeks are realized (green = gain, red = loss); the
<span style="color:#f0ad4e"><b>current week</b></span> is amber (the boundary);
weeks after it are <span style="color:#caa800"><b>projected</b></span> (yellow) —
premium still accruing on positions held now, so allocation tapers off into the
future as those positions expire.</p>
<p>Reconciliation: summed across all weeks, realized equals the P&amp;L Chart's
realized total — accrual only changes <i>which week</i> premium lands in.</p>

<h3>Assumptions &amp; limitations</h3>
<ul>
<li>Accrual uses <b>business days</b> (Mon–Fri); market holidays are ignored.</li>
<li>Weekly allocated counts <b>short-put collateral only</b>. A week with a stock
sale but no open puts has $0 allocated, so its RoR shows 0 % even though the
realized dollars still count in the totals.</li>
<li>Unrealized P&amp;L depends on yfinance returning quotes for open symbols; if it
returns nothing, Total P&amp;L will equal Realized.</li>
</ul>
"""


class PortfolioWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LSO Returns")
        self.resize(1100, 780)

        account_store.migrate_legacy()

        self._positions_tab = PortfolioTab()
        self._gains_tab     = GainsTab()
        self._weekly_tab    = WeeklyRorTab()

        # ── Shared top bar ────────────────────────────────────────────────────
        # Sync accounts: one menu, Schwab + tastytrade checkboxes, then Sync.
        sync_btn = QToolButton()
        sync_btn.setText("Sync accounts ▾")
        sync_btn.setToolTip(
            "Pull transaction history from Schwab and/or tastytrade for the "
            "ticked accounts. Schwab covers the last 364 days.")
        sync_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._sync_menu = QMenu(sync_btn)
        self._sync_menu.aboutToShow.connect(self._build_sync_menu)
        sync_btn.setMenu(self._sync_menu)
        self._sync_checks: list[QCheckBox] = []
        self._schwab_accounts: list[dict] = []
        self._tasty_accounts: list[dict] = []
        self._list_worker = None
        self._sync_worker = None
        self._list_errors: list[str] = []
        self._activity_log: list[str] = []
        self._log_view: QPlainTextEdit | None = None

        export_btn   = QToolButton()
        export_btn.setText("Export for Chat ▾")
        export_btn.setToolTip("Write live positions or stored transactions for "
                              "the ticked accounts to a CSV file, ready to "
                              "upload to a chat.")
        export_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._export_menu = QMenu(export_btn)
        self._export_menu.aboutToShow.connect(self._build_export_menu)
        export_btn.setMenu(self._export_menu)
        self._export_checks: list[QCheckBox] = []
        clear_btn    = QPushButton("Clear Account")
        account_lbl  = QLabel("Account:")
        account_lbl.setStyleSheet("font-weight: bold;")
        self._account_combo = QComboBox()
        self._account_combo.setMinimumWidth(140)
        self._account_combo.currentIndexChanged.connect(self._on_account_selected)
        self._cash_lbl = QLabel("")
        self._cash_lbl.setToolTip(
            "Cash available for new trades (CSPs / cash buys), "
            "from the last Sync accounts pull.")
        self._cash_lbl.setStyleSheet("color: #2a6;")
        status_lbl   = QLabel("")

        # Global time/range control — drives both the Positions table and chart.
        self._range_combo = QComboBox()
        for label, val in _RANGE_OPTIONS:
            self._range_combo.addItem(label, val)
        self._range_combo.setCurrentText("All Time")

        self._custom_box = QWidget()
        cbl = QHBoxLayout(self._custom_box)
        cbl.setContentsMargins(0, 0, 0, 0)
        self._date_from = QDateEdit()
        self._date_to   = QDateEdit()
        for de in (self._date_from, self._date_to):
            de.setCalendarPopup(True)
            de.setDisplayFormat("yyyy-MM-dd")
        cbl.addWidget(QLabel("From:"))
        cbl.addWidget(self._date_from)
        cbl.addWidget(QLabel("To:"))
        cbl.addWidget(self._date_to)
        self._custom_box.setVisible(False)

        self._range_combo.currentIndexChanged.connect(self._emit_range)
        self._date_from.dateChanged.connect(self._emit_range)
        self._date_to.dateChanged.connect(self._emit_range)

        clear_btn.clicked.connect(self._clear_account)

        self._status_lbl = status_lbl
        # Detail lines go to Help → Activity Log; the bar stays short.
        self._positions_tab.status_changed.connect(self._on_status_msg)
        self._positions_tab.csv_imported.connect(self._on_imported)
        self._positions_tab.sync_finished.connect(self._on_broker_synced)

        bar = QHBoxLayout()
        bar.addWidget(sync_btn)
        bar.addWidget(export_btn)
        bar.addWidget(clear_btn)
        bar.addSpacing(12)
        bar.addWidget(QLabel("Range:"))
        bar.addWidget(self._range_combo)
        bar.addWidget(self._custom_box)
        bar.addSpacing(16)
        bar.addWidget(account_lbl)
        bar.addWidget(self._account_combo)
        bar.addWidget(self._cash_lbl)
        bar.addStretch()
        bar.addWidget(status_lbl)

        gains_tab     = self._gains_tab
        positions_tab = self._positions_tab

        tabs = QTabWidget()
        tabs.addTab(positions_tab,    "Positions")
        closed_idx = tabs.addTab(positions_tab.closed_widget(), "Closed")
        positions_tab.closed_count_changed.connect(
            lambda n: tabs.setTabText(closed_idx, f"Closed ({n})"))
        tabs.addTab(gains_tab,        "P&L Chart")
        tabs.addTab(self._weekly_tab, "Weekly RoR")

        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)
        layout.addLayout(bar)
        layout.addWidget(tabs, 1)
        self.setCentralWidget(root)

        help_menu = self.menuBar().addMenu("&Help")
        help_menu.addAction("Activity Log", self._show_activity_log)
        help_menu.addAction("Calculations && Methodology", self._show_help)

        self._refresh_accounts()   # populate combo + load the initial account
        self._init_custom_dates()  # the account's data span; empty before the load
        self._emit_range()        # apply the default ("All Time") to every tab

    def _append_log(self, msg: str):
        """Timestamp a line into the session activity log (Help → Activity Log)."""
        msg = (msg or "").strip()
        if not msg:
            return
        line = f"{datetime.now():%H:%M:%S}  {msg}"
        self._activity_log.append(line)
        if self._log_view is not None:
            self._log_view.appendPlainText(line)

    def _set_status(self, msg: str, *, log: bool = True):
        """Update the top-bar status; optionally mirror to the activity log."""
        if log:
            self._append_log(msg)
        self._status_lbl.setText(msg)

    def _on_status_msg(self, msg: str):
        """Positions-tab notes: always log; only short ones stay on the bar."""
        self._append_log(msg)
        # Per-account sync detail is logged; the bar gets a one-line summary
        # from _on_sync_done instead.
        if " row(s) → " in msg:
            return
        self._status_lbl.setText(msg)

    def _show_activity_log(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Activity Log")
        dlg.resize(720, 420)
        lay = QVBoxLayout(dlg)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        font = QFont("monospace")
        font.setStyleHint(QFont.StyleHint.TypeWriter)
        view.setFont(font)
        view.setPlainText("\n".join(self._activity_log) or "(No activity yet.)")
        if self._activity_log:
            cursor = view.textCursor()
            cursor.movePosition(cursor.MoveOperation.End)
            view.setTextCursor(cursor)
        lay.addWidget(view)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        clear_btn = buttons.addButton("Clear", QDialogButtonBox.ButtonRole.ActionRole)
        clear_btn.clicked.connect(lambda: self._clear_activity_log(view))
        buttons.rejected.connect(dlg.reject)
        buttons.accepted.connect(dlg.accept)
        lay.addWidget(buttons)
        self._log_view = view
        try:
            dlg.exec()
        finally:
            self._log_view = None

    def _clear_activity_log(self, view: QPlainTextEdit):
        self._activity_log.clear()
        view.setPlainText("(No activity yet.)")

    def _show_help(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Calculations & Methodology")
        dlg.resize(720, 640)
        lay = QVBoxLayout(dlg)
        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.setHtml(_HELP_HTML)
        lay.addWidget(browser)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dlg.reject)
        buttons.accepted.connect(dlg.accept)
        lay.addWidget(buttons)
        dlg.exec()

    def _emit_range(self):
        sel = self._range_combo.currentData()
        self._custom_box.setVisible(sel == "custom")
        lo = self._date_from.date().toString("yyyy-MM-dd")
        hi = self._date_to.date().toString("yyyy-MM-dd")
        self._positions_tab.apply_range(sel, lo, hi)
        self._gains_tab.apply_range(sel, lo, hi)
        self._weekly_tab.apply_range(sel, lo, hi)

    def _init_custom_dates(self):
        """Default the From/To pickers to the full span of imported data."""
        lo, hi = self._gains_tab.data_date_bounds()
        for de, iso in ((self._date_from, lo), (self._date_to, hi)):
            de.blockSignals(True)
            if iso:
                de.setDate(QDate.fromString(iso, "yyyy-MM-dd"))
            de.blockSignals(False)

    def _on_data_changed(self):
        """After a CSV import: refresh custom-date bounds and re-apply the range."""
        if self._range_combo.currentData() != "custom":
            self._init_custom_dates()
        self._emit_range()

    # ── Export for Chat ───────────────────────────────────────────────────────
    def _build_export_menu(self):
        """List every account as a checkbox, then an Export action.

        Checkboxes (not checkable actions) so the menu stays open while you
        tick several. The ticked set is remembered across runs; with nothing
        remembered, the account on screen starts ticked.
        """
        menu = self._export_menu
        menu.clear()
        self._export_checks = []
        accounts = account_store.list_accounts()
        if not accounts:
            menu.addAction("No accounts synced yet").setEnabled(False)
            return

        saved = QSettings("lso-tools", "portfolio").value(
            "export_accounts", [], type=list)
        chosen = set(saved) & set(accounts) or {self._account_combo.currentData()}
        for acct in accounts:
            box = QCheckBox(acct)
            box.setChecked(acct in chosen)
            box.setStyleSheet("QCheckBox { padding: 3px 12px; }")
            box.toggled.connect(self._save_export_choice)
            act = QWidgetAction(menu)
            act.setDefaultWidget(box)
            menu.addAction(act)
            self._export_checks.append(box)

        menu.addSeparator()
        menu.addAction("Export positions…", self._export_selected)
        menu.addAction("Export transactions…", self._export_transactions_selected)

    def _ticked_accounts(self) -> list[str]:
        return [b.text() for b in self._export_checks if b.isChecked()]

    def _save_export_choice(self):
        # Saved on every tick, so closing the menu without exporting keeps it.
        QSettings("lso-tools", "portfolio").setValue(
            "export_accounts", self._ticked_accounts())

    def _export_selected(self):
        accounts = self._ticked_accounts()
        if not accounts:
            QMessageBox.information(self, "Export for Chat",
                                    "Tick at least one account to export.")
            return
        self._positions_tab.export_for_chat(accounts)

    def _export_transactions_selected(self):
        accounts = self._ticked_accounts()
        if not accounts:
            QMessageBox.information(self, "Export for Chat",
                                    "Tick at least one account to export.")
            return
        self._positions_tab.export_transactions(accounts)

    # ── Account selection ─────────────────────────────────────────────────────
    def _activate_account(self, acct: str):
        """Point every tab at one account's stored history (empty string → none)."""
        self._positions_tab.load_account(acct)
        self._gains_tab.load_account(acct)
        self._weekly_tab.load_account(acct)

    def _refresh_accounts(self, active: str | None = None):
        """Repopulate the account combo and activate ``active`` (auto-pick if gone).

        active=None keeps the current selection; otherwise the named account is
        selected, falling back to the first known account (or none)."""
        accounts = account_store.list_accounts()
        if active is None:
            active = self._account_combo.currentData() or ""
        if active not in accounts:
            active = accounts[0] if accounts else ""

        self._account_combo.blockSignals(True)
        self._account_combo.clear()
        for a in accounts:
            self._account_combo.addItem(a, a)
        idx = self._account_combo.findData(active)
        if idx >= 0:
            self._account_combo.setCurrentIndex(idx)
        self._account_combo.blockSignals(False)
        self._account_combo.setEnabled(bool(accounts))

        self._activate_account(active)
        self._refresh_cash_label()

    def _refresh_cash_label(self):
        """Show available cash for the account currently on screen."""
        if not self._account_combo.currentData():
            self._cash_lbl.setText("")
            return
        cash = self._positions_tab.available_cash()
        if cash is None:
            self._cash_lbl.setText("Available cash: — (Sync to refresh)")
            self._cash_lbl.setStyleSheet("color: #888;")
        else:
            self._cash_lbl.setText(f"Available cash: ${cash:,.0f}")
            self._cash_lbl.setStyleSheet("color: #2a6; font-weight: bold;")

    def _on_account_selected(self):
        self._activate_account(self._account_combo.currentData() or "")
        self._refresh_cash_label()
        self._on_data_changed()

    def _on_imported(self, path: str, account: str):
        """A statement was imported into ``account`` from the Positions tab."""
        self._gains_tab.process_csv(path, account)
        self._refresh_accounts(active=account)
        self._on_data_changed()

    def _on_broker_synced(self, account: str, gains: object):
        """Merge gains history for one synced broker account."""
        if isinstance(gains, dict):
            self._gains_tab.merge_parsed(account, gains)

    # ── Sync accounts (Schwab + tastytrade) ───────────────────────────────────
    def _load_cached_accounts(self):
        """Restore last broker account lists from QSettings."""
        if not self._schwab_accounts:
            for raw in QSettings("lso-tools", "portfolio").value(
                    "schwab_accounts", [], type=list):
                parts = str(raw).split("|", 2)
                if len(parts) == 3:
                    self._schwab_accounts.append({
                        "number": parts[0], "hash": parts[1], "label": parts[2],
                        "source": "schwab"})
        if not self._tasty_accounts:
            for raw in QSettings("lso-tools", "portfolio").value(
                    "tasty_accounts", [], type=list):
                parts = str(raw).split("|", 2)
                if len(parts) == 3:
                    self._tasty_accounts.append({
                        "number": parts[0], "nickname": parts[1],
                        "label": parts[2], "source": "tastytrade"})

    def _build_sync_menu(self):
        """Checkbox list of every Schwab + tastytrade account, then Sync."""
        menu = self._sync_menu
        menu.clear()
        self._sync_checks = []
        self._load_cached_accounts()

        if not self._schwab_accounts and not self._tasty_accounts:
            menu.addAction("Fetching accounts…").setEnabled(False)
            self._start_account_list()
            return

        chosen = set(QSettings("lso-tools", "portfolio").value(
            "sync_accounts", [], type=list))
        if not chosen:
            chosen = ({a["label"] for a in self._schwab_accounts}
                      | {a["label"] for a in self._tasty_accounts})

        def _add_group(title: str, accounts: list[dict]):
            if not accounts:
                return
            hdr = menu.addAction(title)
            hdr.setEnabled(False)
            for acct in accounts:
                tip = f"{acct['source']} {acct['number']}"
                box = QCheckBox(acct["label"])
                box.setToolTip(tip)
                box.setChecked(acct["label"] in chosen)
                box.setProperty("sync_source", acct["source"])
                box.setProperty("sync_number", acct["number"])
                box.setProperty("sync_hash", acct.get("hash") or "")
                box.setProperty("sync_nickname", acct.get("nickname") or "")
                box.setStyleSheet("QCheckBox { padding: 3px 12px; }")
                box.toggled.connect(self._save_sync_choice)
                act = QWidgetAction(menu)
                act.setDefaultWidget(box)
                menu.addAction(act)
                self._sync_checks.append(box)

        _add_group("Schwab", self._schwab_accounts)
        _add_group("tastytrade", self._tasty_accounts)

        if self._list_errors:
            menu.addSeparator()
            for err in self._list_errors:
                menu.addAction(err[:72]).setEnabled(False)

        menu.addSeparator()
        menu.addAction("Refresh account list", self._start_account_list)
        menu.addAction("Sync…", self._sync_selected)

    def _ticked_sync_accounts(self) -> list[dict]:
        out = []
        for box in self._sync_checks:
            if not box.isChecked():
                continue
            out.append({
                "source": box.property("sync_source"),
                "number": box.property("sync_number"),
                "hash": box.property("sync_hash") or "",
                "nickname": box.property("sync_nickname") or "",
                "label": box.text(),
            })
        return out

    def _save_sync_choice(self):
        QSettings("lso-tools", "portfolio").setValue(
            "sync_accounts",
            [a["label"] for a in self._ticked_sync_accounts()])

    def _start_account_list(self):
        if self._list_worker and self._list_worker.isRunning():
            return
        self._set_status("Fetching accounts…")
        self._list_worker = _AccountsListWorker()
        self._list_worker.finished_ok.connect(self._on_accounts_listed)
        self._list_worker.start()

    def _on_accounts_listed(self, payload: dict):
        self._schwab_accounts = payload.get("schwab") or []
        self._tasty_accounts = payload.get("tastytrade") or []
        self._list_errors = payload.get("errors") or []
        QSettings("lso-tools", "portfolio").setValue(
            "schwab_accounts",
            [f"{a['number']}|{a['hash']}|{a['label']}"
             for a in self._schwab_accounts])
        QSettings("lso-tools", "portfolio").setValue(
            "tasty_accounts",
            [f"{a['number']}|{a.get('nickname', '')}|{a['label']}"
             for a in self._tasty_accounts])
        n = len(self._schwab_accounts) + len(self._tasty_accounts)
        msg = f"{n} account(s) available to sync."
        if self._list_errors:
            for err in self._list_errors:
                self._append_log(err)
            msg += f" ({len(self._list_errors)} warning(s) — see Help → Activity Log)"
        self._set_status(msg)
        if self._sync_menu.isVisible():
            self._build_sync_menu()

    def _sync_selected(self):
        accounts = self._ticked_sync_accounts()
        if not accounts:
            QMessageBox.information(self, "Sync accounts",
                                    "Tick at least one account to sync.")
            return
        if self._sync_worker and self._sync_worker.isRunning():
            QMessageBox.information(self, "Sync accounts",
                                    "A sync is already running.")
            return

        self._set_status(f"Syncing {len(accounts)} account(s)…")
        self._sync_worker = _SyncWorker(accounts, {})
        self._sync_worker.progress.connect(
            lambda m: self._set_status(m, log=False))
        self._sync_worker.finished_ok.connect(self._on_sync_done)
        self._sync_worker.failed.connect(self._on_sync_failed)
        self._sync_worker.start()

    def _on_sync_done(self, results: list):
        last = ""
        warnings = []
        for row in results:
            bundle = row["bundle"]
            # import_sync_bundle emits status_changed → Activity Log only.
            self._positions_tab.import_sync_bundle(
                bundle, source=row["source"])
            if bundle.get("warning"):
                warnings.append(bundle["warning"])
            last = bundle["label"]
        if last:
            self._refresh_accounts(active=last)
            self._on_data_changed()
        else:
            self._refresh_cash_label()
        n = len(results)
        self._set_status(
            f"Synced {n} account(s)." if n else "Sync complete.")
        if warnings:
            QMessageBox.warning(self, "Sync accounts", "\n".join(dict.fromkeys(warnings)))

    def _on_sync_failed(self, msg: str):
        self._set_status(f"Sync failed: {msg}")
        QMessageBox.warning(self, "Sync accounts", msg)

    def _clear_account(self):
        acct = self._account_combo.currentData()
        if not acct:
            return
        reply = QMessageBox.question(
            self, "Clear Account",
            f"Erase all stored history for account {acct}?\n\nThis cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._activate_account(acct)        # ensure tabs point at this account
        self._positions_tab.clear_all()     # delete its events file
        self._gains_tab.clear_history()     # delete its gains file
        self._refresh_accounts(active="")   # drop it, switch to a remaining account
        self._on_data_changed()
