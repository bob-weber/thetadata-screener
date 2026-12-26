"""Regression tests for the portfolio tracker (Positions, P&L Chart, Weekly RoR).

Run:  gui-env/bin/python -m unittest discover tests

Everything runs on a made-up TOS statement written to a temporary directory,
which is also the working directory for the duration — the account files the
app reads and writes live under data/ relative to it, so the real ones are never
touched. Each case here is a bug that shipped once.
"""
import csv
import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QSettings                                     # noqa: E402
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox   # noqa: E402

from gui import gains_tab as g                                         # noqa: E402
from gui import positions_tab as p                                     # noqa: E402
from gui.sharebook import ShareBook                                    # noqa: E402

ACCT = "11111111SCHW (TEST)"
OPENING = 10_000.00
DEPOSIT = 5_000.00          # arrives with no row of its own, as TOS exports do

# (date, type, description, misc fee, commission, amount or None, cash moved in
#  from outside just before this row). Balances are computed from these.
ROWS = [
    ("1/5/26",  "TRD", "SOLD -2 XYZ 100 (Weeklys) 9 JAN 26 12.5 PUT @.50 CBOE",              -0.02, -1.30, 100.00, 0),
    ("1/8/26",  "TRD", "SOLD -2 DIAGONAL XYZ 100 (Weeklys) 16 JAN 26/9 JAN 26 13/12.5 PUT @.20 CBOE", -0.04, 0, 40.00, 0),
    ("1/12/26", "TRD", "BOT +10 TUV @20.00",                                                  0, 0, -200.00, 0),
    ("1/16/26", "EXP", "BOT 200.0 XYZ UPON XYZ CORP",                                         0, 0, -2600.00, DEPOSIT),
    # Identical fills, different fees: only the second pays the commission.
    ("1/20/26", "TRD", "SOLD -1 XYZ 100 (Weeklys) 30 JAN 26 14 CALL @.30 CBOE",               -0.01, 0, 30.00, 0),
    ("1/20/26", "TRD", "SOLD -1 XYZ 100 (Weeklys) 30 JAN 26 14 CALL @.30 CBOE",               -0.01, -0.65, 30.00, 0),
    # A roll filled at $0.00: blank AMOUNT, fees still paid.
    ("1/22/26", "TRD", "SOLD -1 CALENDAR XYZ 100 (Weeklys) 6 FEB 26/30 JAN 26 14 CALL @.00 CBOE", -0.03, 0, None, 0),
    # A vertical used as a roll: buys back the 14 call, sells the 14.5.
    ("2/2/26",  "TRD", "BOT +1 VERTICAL XYZ 100 (Weeklys) 6 FEB 26 14/14.5 CALL @.10 CBOE",   -0.02, 0, -10.00, 0),
    ("2/10/26", "TRD", "BOT +100 ABC @50.00",                                                 0, 0, -5000.00, 0),
    ("2/11/26", "TRD", "SOLD -1 ABC 100 (Weeklys) 20 MAR 26 52 CALL @1.00 CBOE",              -0.01, 0, 100.00, 0),
    ("2/15/26", "TRD", "BOT +1 LMN 100 19 JAN 29 20 CALL @3.00 CBOE",                         -0.01, -0.65, -300.00, 0),
    # Called away: the share count is signed on the statement.
    ("3/20/26", "EXP", "SOLD -100.0 ABC UPON ABC INC",                                        -0.26, 0, 5200.00, 0),
]
# Holdings on the statement date: XYZ assigned; QRS moved in from another
# account (never bought here); TUV moved out (bought here, no longer listed);
# ABC called away.
EQUITIES = [("XYZ", "XYZ CORP", "+200", "13.00"), ("QRS", "QRS INC", "+50", "10.00")]


def _statement() -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([f"Account Statement for {ACCT} since 1/1/26 through 3/31/26"])
    w.writerow([])
    w.writerow(["Cash Balance"])
    w.writerow(["DATE", "TIME", "TYPE", "REF #", "DESCRIPTION", "Misc Fees",
                "Commissions & Fees", "AMOUNT", "BALANCE"])
    bal = OPENING
    for i, (d, typ, desc, misc, comm, amt, ext) in enumerate(ROWS):
        bal += ext + (amt or 0) + misc + comm
        w.writerow([d, "10:00:00", typ, f'="{1000 + i}"', desc,
                    f"{misc:.2f}" if misc else "", f"{comm:.2f}" if comm else "",
                    f"{amt:.2f}" if amt is not None else "", f"{bal:,.2f}"])
    w.writerow(["", "", "", "", "TOTAL", "", "", "", f"{bal:,.2f}"])
    w.writerow([])
    w.writerow(["Equities"])
    w.writerow(["Symbol", "Description", "Qty", "Trade Price"])
    for row in EQUITIES:
        w.writerow(row)
    w.writerow(["", "OVERALL TOTALS", "", ""])
    w.writerow([])
    return out.getvalue()


def _fees(rows=ROWS) -> float:
    return round(sum(misc + comm for _, _, _, misc, comm, _, _ in rows), 2)


class _InTempDir(unittest.TestCase):
    """Run each test from a fresh directory holding the made-up statement."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix="lso-portfolio-test-")
        os.chdir(self.tmp)
        # The import/export dialogs remember their folders in QSettings; keep
        # that in the temp dir too, not the user's ~/.config.
        QSettings.setPath(QSettings.Format.NativeFormat,
                          QSettings.Scope.UserScope, self.tmp)
        self.stmt = Path(self.tmp) / "statement.csv"
        self.stmt.write_text(_statement())

    def tearDown(self):
        os.chdir(self._cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rows(self):
        return list(csv.reader(io.StringIO(self.stmt.read_text())))

    def _positions(self):
        """Positions rows as the app builds them, by symbol and status."""
        rows = self._rows()
        stks = p._parse_equities(rows)
        holdings = {"asof": p._parse_statement_end(rows).strftime("%m/%d/%Y"),
                    "equities": {h["symbol"]: {"shares": float(h["shares"]),
                                               "price": float(h["cost_basis"])}
                                 for h in stks}}
        events = p._collect_cash_events(rows)
        return p._reconstruct_wheels(events, p._build_rad_outcomes(rows), holdings)

    def _import_positions(self):
        """Import through the Positions tab, as the button does."""
        p.PortfolioTab._refresh_market_prices = lambda self: None   # no network
        QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (str(self.stmt), ""))
        QMessageBox.warning = staticmethod(lambda *a, **k: None)
        tab = p.PortfolioTab()
        tab.import_csv()
        return tab


class StatementParsing(_InTempDir):
    def setUp(self):
        super().setUp()
        self.parsed = g.parse_statement(self.stmt)

    def test_reads_every_trade(self):
        # d51b832 chained the trade branches onto the balance capture and
        # read none at all.
        self.assertEqual(len(self.parsed["opt_trades"]), 8)
        self.assertEqual(len(self.parsed["stk_trades"]), 4)

    def test_fees_come_from_their_own_columns(self):
        trades = self.parsed["opt_trades"] + self.parsed["stk_trades"]
        self.assertAlmostEqual(sum(t["fees"] for t in trades), _fees(), places=2)

    def test_zero_dollar_fill_kept_for_its_fees(self):
        zero = [t for t in self.parsed["opt_trades"] if "@.00" in t["desc"]]
        self.assertEqual(len(zero), 1)
        self.assertEqual(zero[0]["amount"], 0.0)
        self.assertAlmostEqual(zero[0]["fees"], -0.03)

    def test_called_away_sale_is_parsed_despite_its_sign(self):
        sold = [t for t in self.parsed["stk_trades"] if t["action"] == "SOLD"]
        self.assertEqual([(t["symbol"], t["shares"]) for t in sold], [("ABC", 100.0)])

    def test_opening_balance_and_daily_balances(self):
        self.assertEqual(self.parsed["opening"], {"date": "2026-01-05", "balance": OPENING})
        last = self.parsed["balances"][-1]
        expected = OPENING + DEPOSIT + sum((a or 0) + m + c for _, _, _, m, c, a, _ in ROWS)
        self.assertEqual(last["date"], "2026-03-20")
        self.assertAlmostEqual(last["balance"], expected, places=2)

    def test_reimport_adds_nothing_and_keeps_each_fills_fees(self):
        data = g._blank_history()
        g.merge_statement(data, self.parsed)
        added = g.merge_statement(data, g.parse_statement(self.stmt))
        self.assertEqual(added["opt_trades"] + added["stk_trades"], 0)
        twins = sorted(t["fees"] for t in data["opt_trades"] if "30 JAN 26 14 CALL @.30" in t["desc"])
        self.assertEqual(twins, [-0.66, -0.01])

    def test_reimport_repairs_twins_stored_with_the_first_fills_fees(self):
        data = g._blank_history()
        g.merge_statement(data, self.parsed)
        for t in data["opt_trades"]:
            if "30 JAN 26 14 CALL @.30" in t["desc"]:
                t["fees"] = -0.01                      # how the old merge stored them
        g.merge_statement(data, g.parse_statement(self.stmt))
        twins = sorted(t["fees"] for t in data["opt_trades"] if "30 JAN 26 14 CALL @.30" in t["desc"])
        self.assertEqual(twins, [-0.66, -0.01])

    def test_vertical_reads_as_a_roll_to_the_new_strike(self):
        leg = g._parse_opt_leg("BOT +1 VERTICAL XYZ 100 (Weeklys) 6 FEB 26 14/14.5 CALL @.10 CBOE")
        self.assertEqual((leg["action"], leg["strike"], leg["close_strike"], leg["is_roll"]),
                         ("SOLD", 14.5, 14.0, True))


class PnlChart(_InTempDir):
    def setUp(self):
        super().setUp()
        self._import_positions()                  # saves holdings for transfers
        self.data = g._blank_history()
        g.merge_statement(self.data, g.parse_statement(self.stmt))
        self.view = g.prepared(self.data, ACCT)
        self.series = g.reconstruct(self.view, with_unrealized=False)

    def test_realized_includes_fees_and_the_called_away_sale(self):
        options = sum((a or 0) + m + c for _, _, d, m, c, a, _ in ROWS if " 100 " in d)
        stock = 5200.00 - 0.26 - 5000.00            # ABC: sold − fee − cost
        self.assertAlmostEqual(self.series["realized"][-1], options + stock, places=2)
        self.assertAlmostEqual(self.series["fees"][-1], -_fees(), places=2)

    def test_capital_is_opening_plus_unlisted_deposit_plus_transfers_at_cost(self):
        moved = 50 * 10.00 - 10 * 20.00             # QRS in, TUV out
        self.assertAlmostEqual(self.series["deposits"][-1], OPENING + DEPOSIT + moved, places=2)

    def test_transfers_move_shares_without_realizing(self):
        by_day = g._stock_realized_by_date(self.view)
        self.assertEqual({str(d): round(v, 2) for d, v in by_day.items()},
                         {"2026-03-20": 199.74, "2026-01-12": 0.0})

    def test_same_day_assignment_is_the_sale_basis(self):
        # LSO SPXU: assigned at 42.50 and sold the same trade date. The ledger
        # lists the sale first, so a date-only walk realized the whole proceeds.
        trades = [
            {"date": "2026-05-04", "action": "SOLD", "symbol": "SPXU",
             "shares": 100.0, "amount": 4174.11, "fees": 0.0,
             "time": "2026-05-04T14:17:43+0000"},
            {"date": "2026-05-04", "action": "BOT", "symbol": "SPXU",
             "shares": 100.0, "amount": -4250.0, "fees": 0.0,
             "time": "2026-05-02T09:10:43+0000", "assigned": True},
        ]
        data = g._blank_history()
        data["stk_trades"] = trades
        view = g.prepared(data, None)
        by_day = g._stock_realized_by_date(view)
        self.assertEqual(round(by_day[date(2026, 5, 4)], 2), -75.89)

        # No clock: the sale still must not run ahead of the assignment.
        for trade in trades:
            trade.pop("time", None)
        data["stk_trades"] = trades
        view = g.prepared(data, None)
        by_day = g._stock_realized_by_date(view)
        self.assertEqual(round(by_day[date(2026, 5, 4)], 2), -75.89)

    def test_weekly_relative_range_counts_back_from_the_last_trade(self):
        wk = g._weekly_allocated_ror(self.view, 7, None, None)
        self.assertLessEqual(wk["weeks"][-1].date(), date(2026, 3, 20))

    def test_range_figures_count_from_the_start_of_the_range(self):
        tab = g.GainsTab()
        tab._range_sel, tab._range_from, tab._range_to = "custom", "2026-02-01", "2026-03-31"
        win = tab._filtered_series(self.series)
        i = self.series["dates"].index(win["dates"][0])
        for k in ("realized", "total", "fees"):
            self.assertAlmostEqual(win[k][-1], self.series[k][-1] - self.series[k][i - 1], places=2)
        self.assertEqual(win["deposits"][-1], self.series["deposits"][-1])


class Positions(_InTempDir):
    def setUp(self):
        super().setUp()
        self.rows = self._positions()

    def _one(self, sym, status=None):
        hits = [r for r in self.rows if r["symbol"] == sym and r["status"] != "Blended"
                and (status is None or r["status"] == status)]
        self.assertEqual(len(hits), 1, [(r["symbol"], r["status"]) for r in hits])
        return hits[0]

    def test_diagonal_roll_then_assignment_carries_all_put_premium(self):
        r = self._one("XYZ")
        self.assertEqual(r["opened"], "01/05/2026")            # the 12.5 put, not the roll
        self.assertEqual(r["assn_price"], "13.00")
        put_net = (100.00 - 1.32) + (40.00 - 0.04)
        self.assertEqual(r["cost_basis"], f"{13 - put_net / 200:.2f}")

    def test_recovery_subtracts_call_premium_and_expired_calls_read_as_such(self):
        r = self._one("XYZ")
        call_net = (30 - 0.01) + (30 - 0.66) + (0 - 0.03) + (-10 - 0.02)
        basis = 13 - ((100.00 - 1.32) + (40.00 - 0.04)) / 200
        self.assertEqual(r["recovery"], f"{basis - call_net / 200:.2f}")
        self.assertEqual(r["expiration"], "uncovered")
        self.assertIn("Call expired", r["lifecycle"])
        self.assertEqual((r["qty"], r["unit"]), ("200", "shares"))

    def test_long_call_is_its_own_row(self):
        r = self._one("LMN")
        self.assertEqual((r["status"], r["strike"], r["qty"], r["unit"]), ("Open", "20", "1", "contract"))
        self.assertEqual(r["cost_basis"], "3.01")              # (300 + 0.66) / 100
        self.assertEqual(r["recovery"], "23.01")

    def test_transferred_in_and_out(self):
        self.assertIn("Transferred in", self._one("QRS")["lifecycle"])
        moved = self._one("TUV")
        self.assertEqual((moved["status"], moved["cost_basis"]), ("Transferred", "+0.00"))

    def test_called_away_outright_purchase(self):
        r = self._one("ABC")
        self.assertEqual(r["status"], "Called away")
        self.assertEqual(r["cost_basis"], f"{100 - 0.01 + 5200 - 0.26 - 5000:+,.2f}")

    def test_import_keeps_each_fills_fees_and_reimport_adds_nothing(self):
        tab = self._import_positions()
        n = len(tab._events)
        twins = sorted(e["fees"] for e in tab._events
                       if e["kind"] == "opt" and e["otype"] == "CALL" and e["exp"] == "01/30/2026"
                       and not e.get("roll"))
        self.assertEqual(twins, [0.01, 0.66])
        tab.import_csv()
        self.assertEqual(len(tab._events), n)

    def test_long_call_exercise_becomes_the_shares(self):
        ev = [{"sym": "LMN", "date": "02/15/2026", "kind": "opt", "otype": "CALL",
               "amount": -300.0, "fees": 0.66, "strike": "20", "exp": "01/19/2029",
               "qty": 1, "action": "BOT", "roll": False},
              {"sym": "LMN", "date": "03/01/2026", "kind": "stock", "action": "BOT",
               "shares": 100.0, "amount": -2000.0, "fees": 0.0, "assigned": True}]
        hold = {"asof": "03/31/2026", "equities": {"LMN": {"shares": 100, "price": 20}}}
        rows = p._reconstruct_wheels(ev, {}, hold)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["lifecycle"], "Long call → Exercised → Holding")
        self.assertEqual((r["assn_price"], r["cost_basis"]), ("20.00", "23.01"))

    def test_roll_into_an_open_strike_keeps_the_old_premium(self):
        # LSO ASTS: the 54s rolled up to the 55s while the 55s were still open.
        # The close and the open are separate ledger legs.
        ev = [
            {"sym": "ASTS", "date": "10/05/2026", "kind": "opt", "otype": "PUT",
             "amount": 210.0, "fees": 0.06, "strike": "54", "exp": "12/31/2099",
             "qty": 5, "action": "SOLD", "roll": False},
            {"sym": "ASTS", "date": "10/05/2026", "kind": "opt", "otype": "PUT",
             "amount": 325.0, "fees": 0.07, "strike": "55", "exp": "12/31/2099",
             "qty": 5, "action": "SOLD", "roll": False},
            {"sym": "ASTS", "date": "10/14/2026", "kind": "opt", "otype": "PUT",
             "amount": -5925.0, "fees": 0.06, "strike": "54", "exp": "12/31/2099",
             "qty": 5, "action": "BOT", "roll": False},
            {"sym": "ASTS", "date": "10/14/2026", "kind": "opt", "otype": "PUT",
             "amount": 6875.0, "fees": 0.20, "strike": "55", "exp": "12/31/2099",
             "qty": 5, "action": "SOLD", "roll": False},
        ]
        rows = [r for r in p._reconstruct_wheels(ev, {}) if r["status"] != "Blended"]
        self.assertEqual([(r["status"], r["strike"], r["qty"], r["premium"]) for r in rows],
                         [("Open", "55", "10", "1485.00")])

    def test_partial_diagonal_leaves_the_rest_at_the_old_strike(self):
        ev = [{"sym": "X", "date": "06/01/2026", "kind": "opt", "otype": "PUT",
               "amount": 400.0, "fees": 0.0, "strike": "130", "exp": "12/18/2026",
               "qty": 4, "action": "SOLD", "roll": False},
              {"sym": "X", "date": "06/05/2026", "kind": "opt", "otype": "PUT",
               "amount": 50.0, "fees": 0.0, "strike": "140", "exp": "12/31/2027",
               "qty": 2, "action": "SOLD", "roll": True, "close_strike": "130",
               "close_exp": "12/18/2026"}]
        live = {r["strike"]: r["qty"] for r in p._reconstruct_wheels(ev, {})
                if r["status"] == "Open"}
        self.assertEqual(live, {"130": "2", "140": "2"})

    def test_sort_key_orders_dates_across_a_year_end(self):
        a = p._row_sort_key({"status": "Closed", "symbol": "X", "opened": "12/15/2026"})
        b = p._row_sort_key({"status": "Closed", "symbol": "X", "opened": "01/05/2027"})
        self.assertLess(a, b)

    def test_otm_pct_is_price_denominated(self):
        # MU 955 put at 746.80: (746.80-955)/746.80 = -27.9% (ITM).
        self.assertAlmostEqual(p._otm_pct("P", 955, 746.80), -27.877, places=2)
        self.assertEqual(p._fmt_otm({"_itm_side": "P", "strike": "955"}, 746.80),
                         "-27.9%")
        # INTC 50 put at 52.17 is OTM.
        self.assertEqual(p._fmt_otm({"_itm_side": "P", "strike": "50"}, 52.17),
                         "4.2%")
        self.assertEqual(p._fmt_otm({"_itm_side": "C", "strike": "20/22"}, 21),
                         "-4.8%/4.8%")
        self.assertEqual(p._fmt_otm({"_itm_side": "", "strike": "50"}, 52.17), "")
        self.assertEqual(p._fmt_otm({"_itm_side": "P", "strike": "50"}, None), "…")

        opens = [r for r in self.rows if r["status"] == "Open"]
        self.assertTrue(opens)
        self.assertTrue(all(r.get("_itm_side") in ("P", "C") for r in opens))
        blended = [r for r in self.rows if r["status"] == "Blended"]
        self.assertTrue(all(not r.get("_itm_side") for r in blended))

    def test_grouped_sort_keeps_a_tickers_rows_together(self):
        live = [r for r in self.rows if r["status"] in ("Open", "Holding", "Blended")]
        for field in ("expiration", "capital", "premium", "symbol"):
            for desc in (False, True):
                syms = [r["symbol"] for grp in p._grouped_order(live, field, desc, {}) for r in grp]
                runs = [s for i, s in enumerate(syms) if i == 0 or syms[i - 1] != s]
                self.assertEqual(len(runs), len(set(runs)), (field, desc, syms))


def _put(d, q, exp, amt, strike="50", action="SOLD", roll=False, close_exp=None):
    e = {"sym": "Q", "date": d, "kind": "opt", "otype": "PUT", "amount": amt,
         "fees": 0.0, "strike": strike, "exp": exp, "qty": q, "action": action,
         "roll": roll}
    if close_exp:
        e["close_exp"] = close_exp
    return e


class PutQuantities(unittest.TestCase):
    """Contract counts the Positions tab must get right without a statement row."""

    def test_blended_ror_combines_profit_capital_and_weighted_days(self):
        rows = [
            {"symbol": "ASTS", "status": "Holding", "qty": "1000",
             "unit": "shares", "premium": "10685.00", "fees": "3.71",
             "assn_price": "55.00", "weekly_ror": "0.99%",
             "_basis": 46.09, "_recovery": 44.32, "_shares": 1000.0,
             "_capital": 55000.0, "_pnl": 10681.29, "_days_ror": 137},
            {"symbol": "ASTS", "status": "Open", "qty": "2",
             "unit": "contracts", "premium": "550.00", "fees": "0.25",
             "assn_price": "", "weekly_ror": "1.58%",
             "_basis": 24.25, "_recovery": 24.25, "_shares": 200.0,
             "_capital": 5400.0, "_pnl": 549.75, "_days_ror": 45},
        ]
        blended = p._blended_rows(rows)
        self.assertEqual(len(blended), 1)
        self.assertEqual(blended[0]["weekly_ror"], "1.01%")

    def _open(self, events):
        return [(r["opened"], r["qty"], r["_capital"]) for r in p._reconstruct_wheels(events, {})
                if r["status"] == "Open"]

    def test_expired_position_is_not_reopened_by_a_later_sale(self):
        # IRA RIOT 18: August's lot expired (no row); October's sale is new.
        rows = p._reconstruct_wheels([_put("08/17/2026", 44, "08/21/2026", 836.0),
                                      _put("10/05/2026", 21, "12/31/2099", 400.0)], {})
        by_status = {r["status"]: (r["opened"], r["premium"]) for r in rows}
        self.assertEqual(by_status["Open"], ("10/05/2026", "400.00"))
        self.assertEqual(by_status["Expired"], ("08/17/2026", "836.00"))

    def test_partial_calendar_roll_keeps_the_contracts_left_behind(self):
        ev = [_put("12/01/2099", 10, "12/11/2099", 500.0),
              _put("12/03/2099", 5, "12/18/2099", 50.0, roll=True, close_exp="12/11/2099")]
        self.assertEqual(self._open(ev), [("12/01/2099", "10", 50000.0)])
        ev.append(_put("12/04/2099", 5, "12/11/2099", -100.0, action="BOT"))
        self.assertEqual(self._open(ev), [("12/01/2099", "5", 25000.0)])

    def test_contracts_at_two_expirations_all_count(self):
        ev = [_put("12/01/2099", 10, "12/11/2099", 500.0), _put("12/02/2099", 5, "12/18/2099", 300.0)]
        self.assertEqual(self._open(ev), [("12/01/2099", "15", 75000.0)])

    def test_second_assignment_at_a_strike_goes_to_its_own_put(self):
        stock = lambda d: {"sym": "Q", "date": d, "kind": "stock", "action": "BOT",
                           "shares": 100.0, "amount": -5000.0, "fees": 0.0, "assigned": True}
        rows = p._reconstruct_wheels([_put("01/05/2026", 1, "01/09/2026", 100.0), stock("01/10/2026"),
                                      _put("01/12/2026", 1, "01/23/2026", 120.0), stock("01/24/2026")], {})
        self.assertEqual([(r["status"], r["qty"], r["premium"]) for r in rows],
                         [("Holding", "200", "220.00")])

    def test_held_shares_show_the_calls_strike_not_the_puts(self):
        # LSO CHWY: assigned on the 22 put, covered by a call rolled to 20.
        stock = {"sym": "Q", "date": "01/10/2026", "kind": "stock", "action": "BOT",
                 "shares": 100.0, "amount": -2200.0, "fees": 0.0, "assigned": True}
        call = {**_put("01/12/2026", 1, "12/31/2099", 50.0, strike="20"), "otype": "CALL"}
        rows = p._reconstruct_wheels([_put("01/05/2026", 1, "01/09/2026", 100.0, strike="22"),
                                      stock, call], {})
        self.assertEqual([(r["status"], r["strike"], r["expiration"], r["assn_price"])
                          for r in rows], [("Holding", "20", "12/31/2099", "22.00")])


def _call(d, q, exp, amt, strike, action="SOLD", close_strike=None, close_exp=None):
    e = {**_put(d, q, exp, amt, strike=strike, action=action,
                roll=bool(close_exp), close_exp=close_exp), "otype": "CALL"}
    if close_strike:
        e["close_strike"] = close_strike
    return e


def _open_call_legs(events) -> dict[tuple, int]:
    """Open calls per (strike, exp), worked out from the events alone — not
    through the cycle routing under test, so the two can disagree."""
    legs: dict[tuple, int] = {}
    for e in events:
        if e.get("otype") != "CALL":
            continue
        if e.get("roll") and e.get("close_exp"):
            old = (e.get("close_strike") or e["strike"], e["close_exp"])
            legs[old] = legs.get(old, 0) - e["qty"]
        leg = (e["strike"], e["exp"])
        legs[leg] = legs.get(leg, 0) + (e["qty"] if e["action"] == "SOLD" else -e["qty"])
    today = date.today()
    return {l: q for l, q in legs.items() if q > 0 and p._parse_mdy(l[1]) >= today}


class HeldSharesShowTheirCall(unittest.TestCase):
    """A Holding row's Strike and Expiration must name the same open call.

    Each column was right by its own definition while the row as a whole was
    wrong: Expiration moved to the covering call and Strike stayed on the
    assigned put, so LSO CHWY (22 put, call rolled to 20) read as a 22 call.
    A line-by-line review passed it. This checks the pair, not the columns.
    """

    SCENARIOS = {
        "one call": [_call("01/12/2026", 2, "12/17/2099", 60.0, "23")],
        "rolled to a new strike": [
            _call("01/12/2026", 2, "12/17/2099", 60.0, "23"),
            _call("01/20/2026", 2, "12/31/2099", 40.0, "20",
                  close_strike="23", close_exp="12/17/2099")],
        "two expirations": [_call("01/12/2026", 1, "12/31/2099", 30.0, "24"),
                            _call("01/12/2026", 1, "12/17/2099", 30.0, "23")],
        "two strikes, one expiration": [_call("01/12/2026", 1, "12/17/2099", 30.0, "21"),
                                        _call("01/12/2026", 1, "12/17/2099", 30.0, "20")],
        "bought back": [_call("01/12/2026", 2, "12/17/2099", 60.0, "23"),
                        _call("01/15/2026", 2, "12/17/2099", -20.0, "23", action="BOT")],
    }

    def test_strike_and_expiration_name_one_open_call(self):
        assigned = [_put("01/05/2026", 2, "01/09/2026", 100.0, strike="22"),
                    {"sym": "Q", "date": "01/10/2026", "kind": "stock", "action": "BOT",
                     "shares": 200.0, "amount": -4400.0, "fees": 0.0, "assigned": True}]
        for name, calls in self.SCENARIOS.items():
            with self.subTest(name):
                events = assigned + calls
                [row] = [r for r in p._reconstruct_wheels(events, {})
                         if r["status"] == "Holding"]
                legs = _open_call_legs(events)
                if not legs:
                    self.assertEqual(row["expiration"], "uncovered")
                    continue
                nearest = min(legs, key=lambda l: p._parse_mdy(l[1]))[1]
                strikes = sorted((k for k, x in legs if x == nearest), key=float)
                self.assertEqual((row["strike"], row["expiration"]),
                                 ("/".join(strikes), nearest))
                self.assertEqual(row["assn_price"], "22.00")


class SameStrikeCallExpirationsSplit(unittest.TestCase):
    """One strike at two expirations is two holding lines, not the nearer date.

    LSO RUN: 2,000 shares covered by 18 of the 9 call expiring 01/08 and 2 of
    the 9 call expiring 01/15. One nearest-expiration row hid the later calls.
    """

    def test_same_strike_at_two_expirations_keeps_each_calls_premium(self):
        events = [
            _put("01/05/2026", 20, "01/09/2026", 2000.0, strike="11"),
            {"sym": "Q", "date": "01/10/2026", "kind": "stock", "action": "BOT",
             "shares": 2000.0, "amount": -22000.0, "fees": 0.0, "assigned": True},
            _call("01/12/2026", 18, "01/08/2099", 180.0, "9"),
            _call("01/12/2026", 2, "01/15/2099", 44.0, "9"),
        ]
        rows = [r for r in p._reconstruct_wheels(events, {})
                if r["status"] == "Holding"]
        self.assertEqual(
            [(r["qty"], r["strike"], r["expiration"], r["premium"]) for r in rows],
            [("1800", "9", "01/08/2099", "1980.00"),
             ("200", "9", "01/15/2099", "244.00")])
        self.assertEqual(sum(float(r["qty"]) for r in rows), 2000.0)
        self.assertAlmostEqual(sum(float(r["premium"]) for r in rows), 2224.00)
        # Put premium is split by shares; each line keeps its own call credit.
        self.assertEqual(rows[0]["cost_basis"], rows[1]["cost_basis"])
        self.assertNotEqual(rows[0]["recovery"], rows[1]["recovery"])


class CallsSpanningTwoLots(unittest.TestCase):
    """One call order can cover shares from two assignments.

    IRA INTC: 600 shares from the 98 puts, 200 from the 90s, 8 calls written
    and rolled as one order. Each order went whole to one lot, so the 200
    read "Call expired → uncovered" while all 8 calls were open on 70s.
    """

    def test_order_is_split_by_the_contracts_each_lot_holds(self):
        def _assigned(d, sh, k):
            return {"sym": "Q", "date": d, "kind": "stock", "action": "BOT",
                    "shares": float(sh), "amount": -sh * float(k), "fees": 0.0,
                    "assigned": True}
        events = [
            _put("01/05/2026", 6, "01/09/2026", 600.0, strike="98"),
            _put("01/06/2026", 2, "01/09/2026", 200.0, strike="90"),
            _assigned("01/10/2026", 600, "98"),
            _assigned("01/10/2026", 200, "90"),
            # More than the 600 can cover: 6 go there, 1 to the 200.
            _call("01/12/2026", 7, "01/16/2026", 70.0, "69"),
            _call("01/12/2026", 1, "01/16/2026", 10.0, "69"),
            # New calls after those expire; the 2 match the 200 exactly.
            _call("01/20/2026", 2, "01/23/2026", 20.0, "64"),
            _call("01/20/2026", 6, "01/23/2026", 60.0, "64"),
            # A roll in partial fills: the last one spans both lots.
            _call("01/21/2026", 1, "01/30/2026", 4.0, "67", close_strike="64", close_exp="01/23/2026"),
            _call("01/21/2026", 3, "01/30/2026", 12.0, "67", close_strike="64", close_exp="01/23/2026"),
            _call("01/21/2026", 4, "01/30/2026", 16.0, "67", close_strike="64", close_exp="01/23/2026"),
            # Then all 8 roll as one order.
            _call("01/22/2026", 8, "12/31/2099", 80.0, "70", close_strike="67", close_exp="01/30/2026"),
        ]
        rows = {r["qty"]: r for r in p._reconstruct_wheels(events, {})
                if r["status"] == "Holding"}
        self.assertEqual(set(rows), {"600", "200"})
        for r in rows.values():
            self.assertEqual((r["strike"], r["expiration"]), ("70", "12/31/2099"),
                             r["lifecycle"])
        # Every dollar of premium lands on one lot or the other, split by contracts.
        total = 600.0 + 200.0 + 70 + 10 + 20 + 60 + 4 + 12 + 16 + 80
        self.assertAlmostEqual(sum(float(r["premium"]) for r in rows.values()), total)
        self.assertAlmostEqual(float(rows["200"]["premium"]),
                               200.0         # its put
                               + 10 + 10     # 1 of the 7-lot 69s, and the 1-lot
                               + 20          # the 2-lot 64s
                               + 8           # 2 of the 4-lot fill
                               + 20)         # 2 of the 8-lot roll


def _timed_call(day, action, qty, strike, exp, amount, **extra):
    event = {"sym": "Q", "date": day, "kind": "opt", "otype": "CALL",
             "amount": amount, "fees": 0.0, "strike": strike, "exp": exp,
             "qty": qty, "action": action, "roll": False}
    event.update(extra)
    return event


class CallRollStaysOnItsLot(unittest.TestCase):
    """A ledger roll is a sale and a buyback. Both belong on the lot that held the calls.

    The sale is stored first. At that moment every lot is still covered, so the
    old rebuild gave the new calls to one lot and the buyback to the lot that
    actually held the old calls.
    """

    def _assigned(self, day, shares, strike):
        return {"sym": "Q", "date": day, "kind": "stock", "action": "BOT",
                "shares": float(shares), "amount": -shares * float(strike),
                "fees": 0.0, "assigned": True}

    def test_sale_listed_before_the_buyback_follows_the_lot_that_held_the_calls(self):
        events = [
            _put("01/05/2026", 6, "01/09/2026", 600.0, strike="13"),
            _put("01/06/2026", 20, "01/09/2026", 2000.0, strike="11"),
            self._assigned("01/10/2026", 600, "13"),
            self._assigned("01/10/2026", 2000, "11"),
            _timed_call("01/12/2026", "SOLD", 6, "11", "12/31/2099", 918.0,
                        time="2026-01-12T15:00:00+0000", effect="OPENING", orderId="1"),
            _timed_call("01/20/2026", "SOLD", 20, "7.5", "01/23/2026", 120.0,
                        time="2026-01-20T15:00:00+0000", effect="OPENING", orderId="2"),
            # Sale stored before the buyback, as the broker ledger lists it.
            _timed_call("01/21/2026", "SOLD", 20, "8", "12/31/2099", 320.0,
                        time="2026-01-21T15:00:00+0000", effect="OPENING", orderId="3"),
            _timed_call("01/21/2026", "BOT", 20, "7.5", "01/23/2026", -160.0,
                        time="2026-01-21T15:00:00+0000", effect="CLOSING", orderId="3"),
        ]
        rows = {r["qty"]: r for r in p._reconstruct_wheels(events, {})
                if r["status"] == "Holding"}
        self.assertEqual((rows["600"]["strike"], rows["600"]["expiration"]),
                         ("11", "12/31/2099"))
        self.assertEqual((rows["2000"]["strike"], rows["2000"]["expiration"]),
                         ("8", "12/31/2099"))
        self.assertAlmostEqual(float(rows["600"]["premium"]), 600.0 + 918.0)
        self.assertAlmostEqual(float(rows["2000"]["premium"]),
                               2000.0 + 120.0 + 320.0 - 160.0)

    def test_small_sale_fills_stay_with_the_lots_the_buyback_closed(self):
        events = [
            _put("01/05/2026", 4, "01/09/2026", 400.0, strike="9"),
            _put("01/06/2026", 10, "01/09/2026", 1000.0, strike="5"),
            self._assigned("01/10/2026", 400, "9"),
            self._assigned("01/10/2026", 1000, "5"),
            _timed_call("01/12/2026", "SOLD", 4, "2.5", "01/16/2026", 24.0,
                        time="2026-01-12T15:00:00+0000", effect="OPENING", orderId="1"),
            _timed_call("01/13/2026", "SOLD", 10, "2.5", "01/16/2026", 50.0,
                        time="2026-01-13T15:00:00+0000", effect="OPENING", orderId="2"),
            # Each sale fill is smaller than either lot. Room on the first lot
            # must not pull a fill that closed the other lot's calls.
            _timed_call("01/16/2026", "SOLD", 2, "3", "12/31/2099", 4.0,
                        time="2026-01-16T15:00:00+0000", effect="OPENING", orderId="3"),
            _timed_call("01/16/2026", "BOT", 2, "2.5", "01/16/2026", -4.0,
                        time="2026-01-16T15:00:00+0000", effect="CLOSING", orderId="3"),
            _timed_call("01/16/2026", "SOLD", 2, "3", "12/31/2099", 4.0,
                        time="2026-01-16T15:00:00+0000", effect="OPENING", orderId="3"),
            _timed_call("01/16/2026", "BOT", 2, "2.5", "01/16/2026", -4.0,
                        time="2026-01-16T15:00:00+0000", effect="CLOSING", orderId="3"),
            _timed_call("01/16/2026", "SOLD", 2, "3", "12/31/2099", 4.0,
                        time="2026-01-16T15:00:00+0000", effect="OPENING", orderId="3"),
            _timed_call("01/16/2026", "BOT", 2, "2.5", "01/16/2026", -4.0,
                        time="2026-01-16T15:00:00+0000", effect="CLOSING", orderId="3"),
            _timed_call("01/16/2026", "SOLD", 2, "3", "12/31/2099", 4.0,
                        time="2026-01-16T15:00:00+0000", effect="OPENING", orderId="3"),
            _timed_call("01/16/2026", "BOT", 2, "2.5", "01/16/2026", -4.0,
                        time="2026-01-16T15:00:00+0000", effect="CLOSING", orderId="3"),
            _timed_call("01/16/2026", "SOLD", 2, "3", "12/31/2099", 4.0,
                        time="2026-01-16T15:00:00+0000", effect="OPENING", orderId="3"),
            _timed_call("01/16/2026", "BOT", 2, "2.5", "01/16/2026", -4.0,
                        time="2026-01-16T15:00:00+0000", effect="CLOSING", orderId="3"),
            _timed_call("01/16/2026", "SOLD", 2, "3", "12/31/2099", 4.0,
                        time="2026-01-16T15:00:00+0000", effect="OPENING", orderId="3"),
            _timed_call("01/16/2026", "BOT", 2, "2.5", "01/16/2026", -4.0,
                        time="2026-01-16T15:00:00+0000", effect="CLOSING", orderId="3"),
            _timed_call("01/16/2026", "SOLD", 2, "3", "12/31/2099", 4.0,
                        time="2026-01-16T15:00:00+0000", effect="OPENING", orderId="3"),
            _timed_call("01/16/2026", "BOT", 2, "2.5", "01/16/2026", -4.0,
                        time="2026-01-16T15:00:00+0000", effect="CLOSING", orderId="3"),
        ]
        rows = {r["qty"]: r for r in p._reconstruct_wheels(events, {})
                if r["status"] == "Holding"}
        self.assertEqual(rows["400"]["expiration"], "12/31/2099")
        self.assertEqual(rows["1000"]["expiration"], "12/31/2099")
        # 4 contracts closed on the 400 and 10 on the 1000. Each roll nets to zero.
        self.assertAlmostEqual(float(rows["400"]["premium"]), 400.0 + 24.0)
        self.assertAlmostEqual(float(rows["1000"]["premium"]), 1000.0 + 50.0)


class Storage(_InTempDir):
    def test_vertical_and_its_split_legs_count_once(self):
        rows = list(csv.reader(io.StringIO(
            "Cash Balance\nDATE,TIME,TYPE,REF #,DESCRIPTION,Misc Fees,Commissions & Fees,AMOUNT,BALANCE\n"
            "6/22/26,10:00:00,TRD,=\"1\",BOT +3 VERTICAL DVN 100 (Weeklys) 26 JUN 26 43/43.5 CALL @.26 CBOE,-0.09,,-78.00,100\n"
            "6/22/26,10:00:00,TRD,=\"2\",BOT +3 DVN 100 (Weeklys) 26 JUN 26 43 CALL @1.40 CBOE,-0.05,,-420.00,100\n"
            "6/22/26,10:00:00,TRD,=\"3\",SOLD -3 DVN 100 (Weeklys) 26 JUN 26 43.5 CALL @1.14 CBOE,-0.04,,342.00,100\n")))
        events = p._collect_cash_events(rows)
        self.assertEqual(p._drop_split_roll_duplicates(events), 2)
        self.assertEqual(len(events), 1)

    def test_split_roll_fills_are_dropped_against_the_combined_row(self):
        roll = {"sym": "WULF", "date": "11/04/2026", "kind": "opt", "otype": "PUT",
                "amount": 360.0, "fees": 0.0, "strike": "14", "exp": "11/27/2026",
                "qty": 40, "action": "SOLD", "roll": True, "close_exp": "11/20/2026"}
        legs = [
            {"sym": "WULF", "date": "11/04/2026", "kind": "opt", "otype": "PUT",
             "amount": -530.0, "fees": 0.0, "strike": "14", "exp": "11/20/2026",
             "qty": 2, "action": "BOT", "roll": False},
            {"sym": "WULF", "date": "11/04/2026", "kind": "opt", "otype": "PUT",
             "amount": -6360.0, "fees": 0.0, "strike": "14", "exp": "11/20/2026",
             "qty": 24, "action": "BOT", "roll": False},
            {"sym": "WULF", "date": "11/04/2026", "kind": "opt", "otype": "PUT",
             "amount": -3710.0, "fees": 0.0, "strike": "14", "exp": "11/20/2026",
             "qty": 14, "action": "BOT", "roll": False},
            {"sym": "WULF", "date": "11/04/2026", "kind": "opt", "otype": "PUT",
             "amount": 10960.0, "fees": 0.0, "strike": "14", "exp": "11/27/2026",
             "qty": 40, "action": "SOLD", "roll": False},
        ]
        # 10960 - 530 - 6360 - 3710 = 360, the roll's net credit.
        events = [roll, *legs]
        self.assertEqual(p._drop_split_roll_duplicates(events), 4)
        self.assertEqual(events, [roll])

    def test_unreadable_account_file_is_kept_before_anything_overwrites_it(self):
        from gui.account_store import events_path
        path = events_path(ACCT)
        path.write_text('{"events": [ truncated')
        QMessageBox.warning = staticmethod(lambda *a, **k: None)
        tab = p.PortfolioTab()
        tab._read_events(ACCT)
        kept = list(path.parent.glob(path.name + ".unreadable-*"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_text(), '{"events": [ truncated')

    def test_saves_replace_the_file_whole(self):
        from gui.account_store import write_json
        target = Path(self.tmp) / "x.json"
        write_json(target, {"a": 1})
        self.assertEqual(target.read_text().replace(" ", "").replace("\n", ""), '{"a":1}')
        self.assertEqual(list(Path(self.tmp).glob("x.json.tmp")), [])

    def test_legacy_file_is_set_aside_not_deleted(self):
        from gui import account_store as a
        a.events_path("default").write_text('{"events": []}')
        a._LEGACY_EVENTS.write_text('{"events": [1]}')
        a.migrate_legacy()
        self.assertFalse(a._LEGACY_EVENTS.exists())
        self.assertEqual(len(list(a._LEGACY_EVENTS.parent.glob(
            "my_option_events.json.migrated-*"))), 1)


class OvernightPosting(_InTempDir):
    def test_row_dated_after_the_header_is_in_the_snapshot_not_a_transfer(self):
        # TOS posts Friday's assignments dated Saturday, inside a statement
        # "through" Friday whose Equities already reflect them. SERV's 1,000
        # assigned shares came out twice: once invented as a transfer-in to
        # match Equities, once from the assignment itself. Here ABC's
        # called-away row (3/20) falls after a "through 3/19" header.
        self.stmt.write_text(_statement().replace("through 3/31/26", "through 3/19/26", 1))
        tab = self._import_positions()
        self.assertEqual(tab._holdings["asof"], "03/20/2026")
        rows = p._reconstruct_wheels(tab._events, tab._outcomes, tab._holdings)
        abc = [(r["status"], r["lifecycle"]) for r in rows
               if r["symbol"] == "ABC" and r["status"] != "Blended"]
        self.assertEqual(len(abc), 1, abc)
        self.assertEqual(abc[0][0], "Called away")

        # A snapshot saved before the fix still carries the header date.
        stale = dict(tab._holdings, asof="03/19/2026")
        rows = p._reconstruct_wheels(tab._events, tab._outcomes, stale)
        self.assertEqual(len([r for r in rows if r["symbol"] == "ABC"
                              and r["status"] != "Blended"]), 1)


class ChatExport(_InTempDir):
    def _export(self, tab, accounts):
        out = Path(self.tmp) / "export.csv"
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (str(out), ""))
        tab.export_for_chat(accounts)
        return list(csv.reader(io.StringIO(out.read_text())))

    def test_exports_every_ticked_account_not_just_the_one_on_screen(self):
        from gui.account_store import events_path
        tab = self._import_positions()
        other = "22222222SCHW (OTHER)"
        events_path(other).write_text(events_path(ACCT).read_text())

        one = self._export(tab, [ACCT])
        both = self._export(tab, [ACCT, other])

        self.assertEqual(one[0][0], "Positions")
        self.assertEqual(both[0][0], "Positions")
        self.assertEqual(one[2][0], "Account")
        self.assertEqual(both[2][:2], ["Account", "Symbol"])
        live = [r for r in one if len(r) == 14 and r[0] == ACCT]
        self.assertTrue(live)
        both_live = [r for r in both if len(r) == 14 and r[0] in (ACCT, other)]
        self.assertEqual({r[0] for r in both_live}, {ACCT, other})
        self.assertEqual(len(both_live), 2 * len(live))
        single = next(float(r[2]) for r in one
                      if len(r) == 4 and r[0] == ACCT and r[3] == "at risk")
        combined = next(float(r[2]) for r in both
                        if len(r) == 4 and r[0].startswith("all ")
                        and r[3] == "at risk")
        self.assertAlmostEqual(combined, 2 * single, delta=1)   # written as whole $


class TransactionsExport(_InTempDir):
    def _export(self, tab, accounts):
        out = Path(self.tmp) / "transactions.csv"
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (str(out), ""))
        tab.export_transactions(accounts)
        return list(csv.reader(io.StringIO(out.read_text())))

    def test_writes_stored_rows_for_the_ticked_accounts(self):
        from gui.ledger import append_transactions
        from gui.schwab_import import account_label as schwab_label
        from gui.tasty_import import account_label as tasty_label

        schwab = schwab_label("54307060")
        tasty = tasty_label("5WJ53303", "LSO")
        other = schwab_label("11112222")
        append_transactions(schwab, "schwab", _SCHWAB_TXNS)
        append_transactions(tasty, "tastytrade", _TT_TXNS)
        append_transactions(other, "schwab", _SCHWAB_TXNS[:1])

        p.PortfolioTab._refresh_market_prices = lambda self: None
        tab = p.PortfolioTab()
        rows = self._export(tab, [schwab, tasty])

        self.assertEqual(rows[0][0], "Transactions")
        self.assertEqual(rows[2][:3], ["Account", "Source", "activityId"])
        self.assertIn("transferItems", rows[2])
        self.assertIn("transaction-type", rows[2])
        data = [r for r in rows[3:] if r and r[0] in (schwab, tasty, other)]
        self.assertEqual({r[0] for r in data}, {schwab, tasty})
        self.assertEqual(sum(1 for r in data if r[0] == schwab), len(_SCHWAB_TXNS))
        self.assertEqual(sum(1 for r in data if r[0] == tasty), len(_TT_TXNS))

        header = rows[2]
        schwab_row = next(r for r in data if r[0] == schwab)
        stored = dict(zip(header, schwab_row))
        self.assertEqual(stored["Source"], "schwab")
        self.assertEqual(stored["activityId"], str(_SCHWAB_TXNS[0]["activityId"]))
        self.assertEqual(stored["description"], _SCHWAB_TXNS[0]["description"])
        self.assertEqual(json.loads(stored["transferItems"]),
                         _SCHWAB_TXNS[0]["transferItems"])

        tasty_row = next(r for r in data if r[0] == tasty)
        stored_tt = dict(zip(header, tasty_row))
        self.assertEqual(stored_tt["Source"], "tastytrade")
        self.assertEqual(stored_tt["id"], str(_TT_TXNS[0]["id"]))
        self.assertEqual(stored_tt["transaction-type"], "Trade")
        self.assertEqual(stored_tt["activityId"], "")

    def test_positions_export_still_writes_live_rows(self):
        tab = self._import_positions()
        out = Path(self.tmp) / "positions.csv"
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (str(out), ""))
        tab.export_for_chat([ACCT])
        rows = list(csv.reader(io.StringIO(out.read_text())))
        self.assertEqual(rows[0][0], "Positions")
        self.assertEqual(rows[2][:2], ["Account", "Symbol"])
        self.assertTrue(any(r and r[0] == ACCT for r in rows[3:]))


class ShareBookTests(unittest.TestCase):
    def test_average_cost_realization(self):
        b = ShareBook()
        b.buy("A", 100, -1000)
        b.buy("A", 100, -2000)
        realized, removed = b.sell("A", 100, 1800)
        self.assertEqual((realized, removed), (300.0, 1500.0))
        self.assertEqual(b.held(), [("A", 100.0, 1500.0)])

    def test_transfer_realizes_nothing_even_without_basis(self):
        b = ShareBook()
        self.assertEqual(b.sell("A", 10, 500, transfer=True), (0.0, 0.0))
        self.assertEqual(b.sell("A", 10, 500), (500, 0.0))


# tastytrade API transaction shapes (dasherized keys), matching a real sync.
_TT_TXNS = [
    {
        "id": 1,
        "transaction-type": "Trade",
        "transaction-sub-type": "Sell to Open",
        "action": "Sell to Open",
        "symbol": "MRVL  261211P00130000",
        "instrument-type": "Equity Option",
        "description": "Sold 1 MRVL 12/11/26 Put 130.00 @ 1.41",
        "value": "141.0",
        "value-effect": "Credit",
        "quantity": "1.0",
        "commission": "1.0",
        "clearing-fees": "0.1",
        "regulatory-fees": "0.03",
        "underlying-symbol": "MRVL",
        "expiration-date": "2026-12-11",
        "strike-price": "130",
        "call-or-put": "PUT",
        "transaction-date": "2026-12-07",
        "executed-at": "2026-12-07T15:39:54.916Z",
    },
    {
        "id": 2,
        "transaction-type": "Money Movement",
        "transaction-sub-type": "Deposit",
        "description": "ACH DEPOSIT",
        "value": "5000.0",
        "value-effect": "Credit",
        "quantity": "0",
        "transaction-date": "2026-12-07",
        "executed-at": "2026-12-07T22:00:00.000Z",
    },
    {
        "id": 3,
        "transaction-type": "Receive Deliver",
        "transaction-sub-type": "Expiration",
        "action": "Buy to Close",
        "symbol": "MRVL  261211P00130000",
        "instrument-type": "Equity Option",
        "description": "Removal of 1.0 MRVL 12/11/26 Put 130.00 due to expiration.",
        "value": "0.0",
        "value-effect": "None",
        "quantity": "1.0",
        "underlying-symbol": "MRVL",
        "transaction-date": "2026-12-11",
        "executed-at": "2026-12-11T21:15:00.000Z",
    },
]


class TastyImport(_InTempDir):
    def test_events_from_put_cycle(self):
        from gui.tasty_import import events_from_transactions, gains_from_transactions
        events, outcomes = events_from_transactions(_TT_TXNS)
        self.assertEqual(len(events), 1)
        e = events[0]
        self.assertEqual(
            (e["sym"], e["action"], e["otype"], e["strike"], e["exp"], e["qty"]),
            ("MRVL", "SOLD", "PUT", "130", "12/11/2026", 1))
        self.assertAlmostEqual(e["amount"], 141.0)
        self.assertAlmostEqual(e["fees"], 1.13)
        self.assertEqual(outcomes[("MRVL", "12/11/2026", "130", "PUT")], "Expired")

        gains = gains_from_transactions(_TT_TXNS)
        self.assertEqual(len(gains["deposits"]), 1)
        self.assertAlmostEqual(gains["deposits"][0]["amount"], 5000.0)
        self.assertEqual(len(gains["opt_trades"]), 1)

    def test_weekly_ror_reads_tastytrade_descriptions(self):
        # Weekly RoR used to return None because it only parsed TOS descriptions.
        leg = g._parse_opt_leg("Sold 1 MRVL 12/11/26 Put 130.00 @ 1.41")
        self.assertIsNotNone(leg)
        self.assertEqual(
            (leg["action"], leg["symbol"], leg["strike"], leg["type"], leg["qty"]),
            ("SOLD", "MRVL", 130.0, "PUT", 1))
        self.assertEqual(leg["exp"], date(2026, 12, 11))

        gains = {
            "deposits": [{"date": "2026-12-07", "amount": 5000.0, "ref": ""}],
            "balances": [], "stk_trades": [], "opening": None,
            "opt_trades": [{
                "date": "2026-12-07", "amount": 141.0, "fees": 1.13,
                "desc": "Sold 1 MRVL 12/11/26 Put 130.00 @ 1.41",
            }],
        }
        wk = g._weekly_allocated_ror(gains, None, None, None)
        self.assertIsNotNone(wk)
        self.assertTrue(wk["weeks"])
        self.assertAlmostEqual(sum(wk["realized"]), 141.0, places=2)

    def test_sync_merges_into_tt_account(self):
        from gui.tasty_import import (account_label, events_from_transactions,
                                      gains_from_transactions)
        from core.tastytrade_client import TastyClient
        from tests.fakes import FakeTastySession, CREDS

        p.PortfolioTab._refresh_market_prices = lambda self: None
        tab = p.PortfolioTab()
        events, outcomes = events_from_transactions(_TT_TXNS)
        label = account_label("5WJ53303", "LSO")
        note = tab.import_tasty_bundle({
            "label": label, "number": "5WJ53303", "nickname": "LSO",
            "events": events, "outcomes": outcomes,
            "gains": gains_from_transactions(_TT_TXNS),
            "holdings": {"asof": "12/12/2026", "equities": {}},
            "available_cash": 15139.87,
            "tx_count": len(_TT_TXNS),
        })
        self.assertIn("1 new event", note)
        self.assertIn("Available cash $15,140", note)
        self.assertEqual(tab._account, "TT LSO")
        self.assertAlmostEqual(tab.available_cash(), 15139.87)
        rows = p._reconstruct_wheels(tab._events, tab._outcomes, tab._holdings)
        put = next(r for r in rows if r["symbol"] == "MRVL")
        self.assertEqual(put["status"], "Expired")

        # Re-sync is a no-op for events already stored.
        note2 = tab.import_tasty_bundle({
            "label": label, "number": "5WJ53303", "nickname": "LSO",
            "events": events, "outcomes": outcomes,
            "gains": gains_from_transactions(_TT_TXNS),
            "holdings": {"asof": "12/12/2026", "equities": {}},
            "available_cash": 15139.87,
            "tx_count": len(_TT_TXNS),
        })
        self.assertIn("0 new event", note2)

        # Client.transactions pages through the fake session; balances too.
        session = FakeTastySession(
            positions={"5WJ53303": []},
            transactions={"5WJ53303": _TT_TXNS},
            balances={"5WJ53303": {
                "available-trading-funds": "0.0",
                "derivative-buying-power": "15139.87",
                "cash-balance": "15139.87",
            }},
            accounts=[{"account-number": "5WJ53303", "nickname": "LSO"}],
        )
        client = TastyClient(CREDS, session=session)
        got = client.transactions("5WJ53303")
        self.assertEqual(len(got), 3)
        from gui.tasty_import import fetch_account_bundle
        bundle = fetch_account_bundle(client, "5WJ53303", "LSO")
        self.assertAlmostEqual(bundle["available_cash"], 15139.87)


# Schwab API transaction shapes (Trader API transferItems).
_SCHWAB_TXNS = [
    {
        "activityId": 1000003,
        "time": "2026-12-07T15:39:54+0000",
        "tradeDate": "2026-12-07T15:39:54+0000",
        "type": "TRADE",
        "status": "VALID",
        "description": "SOLD -1 MRVL 100 11 DEC 26 130 PUT @1.41",
        "netAmount": 139.87,
        "transferItems": [
            {
                "instrument": {
                    "assetType": "OPTION",
                    "symbol": "MRVL  261211P00130000",
                    "underlyingSymbol": "MRVL",
                    "putCall": "PUT",
                    "strikePrice": 130.0,
                    "expirationDate": "2026-12-11T21:00:00.000Z",
                },
                "amount": -1.0,
                "cost": 141.0,
                "price": 1.41,
                "positionEffect": "OPENING",
            },
            {"feeType": "COMMISSION", "cost": -1.0, "amount": 1},
            {"feeType": "OPT_REG_FEE", "cost": -0.13, "amount": 1},
        ],
    },
    {
        "activityId": 1000004,
        "time": "2026-12-07T22:00:00+0000",
        "tradeDate": "2026-12-07T22:00:00+0000",
        "type": "ACH_RECEIPT",
        "status": "VALID",
        "description": "ACH DEPOSIT",
        "netAmount": 5000.0,
        "transferItems": [],
    },
    {
        "activityId": 1000005,
        "time": "2026-12-11T21:15:00+0000",
        "tradeDate": "2026-12-11T21:15:00+0000",
        "type": "RECEIVE_AND_DELIVER",
        "status": "VALID",
        "description": "REMOVED -1 MRVL 100 11 DEC 26 130 PUT DUE TO EXPIRATION",
        "netAmount": 0.0,
        "transferItems": [
            {
                "instrument": {
                    "assetType": "OPTION",
                    "symbol": "MRVL  261211P00130000",
                    "underlyingSymbol": "MRVL",
                    "putCall": "PUT",
                    "strikePrice": 130.0,
                    "expirationDate": "2026-12-11T21:00:00.000Z",
                },
                "amount": 1.0,
                "cost": 0.0,
                "positionEffect": "CLOSING",
            },
        ],
    },
]


class SchwabImport(_InTempDir):
    def test_events_from_put_cycle(self):
        from gui.schwab_import import (account_label, events_from_transactions,
                                       gains_from_transactions)
        self.assertEqual(account_label("54307060"), "54307060SCHW (LSO)")
        events, outcomes = events_from_transactions(_SCHWAB_TXNS)
        self.assertEqual(len(events), 1)
        e = events[0]
        self.assertEqual(
            (e["sym"], e["action"], e["otype"], e["strike"], e["exp"], e["qty"]),
            ("MRVL", "SOLD", "PUT", "130", "12/11/2026", 1))
        self.assertAlmostEqual(e["amount"], 141.0)
        self.assertAlmostEqual(e["fees"], 1.13)
        self.assertEqual(outcomes[("MRVL", "12/11/2026", "130", "PUT")], "Expired")

        gains = gains_from_transactions(_SCHWAB_TXNS)
        self.assertEqual(len(gains["deposits"]), 1)
        self.assertAlmostEqual(gains["deposits"][0]["amount"], 5000.0)
        self.assertEqual(len(gains["opt_trades"]), 1)
        self.assertEqual(gains["opt_trades"][0]["sym"], "MRVL")

    def test_sync_merges_into_schwab_account(self):
        from gui.schwab_import import (account_label, events_from_transactions,
                                       gains_from_transactions)
        p.PortfolioTab._refresh_market_prices = lambda self: None
        tab = p.PortfolioTab()
        events, outcomes = events_from_transactions(_SCHWAB_TXNS)
        label = account_label("54307060")
        note = tab.import_sync_bundle({
            "label": label, "number": "54307060",
            "events": events, "outcomes": outcomes,
            "gains": gains_from_transactions(_SCHWAB_TXNS),
            "holdings": {"asof": "12/12/2026", "equities": {}},
            "available_cash": 6691.34,
            "tx_count": len(_SCHWAB_TXNS),
        }, source="Schwab")
        self.assertIn("1 new event", note)
        self.assertIn("Available cash $6,691", note)
        self.assertEqual(tab._account, "54307060SCHW (LSO)")
        self.assertAlmostEqual(tab.available_cash(), 6691.34)
        rows = p._reconstruct_wheels(tab._events, tab._outcomes, tab._holdings)
        put = next(r for r in rows if r["symbol"] == "MRVL")
        self.assertEqual(put["status"], "Expired")

    def test_sync_end_date_is_current_time_not_midnight(self):
        """A date end is midnight UTC, which drops the whole trading day."""
        from datetime import datetime, timezone
        from gui.schwab_import import fetch_account_bundle

        class _Resp:
            def __init__(self, data):
                self._data = data
            def raise_for_status(self):
                pass
            def json(self):
                return self._data

        class _Client:
            class Account:
                class Fields:
                    POSITIONS = "positions"
            def __init__(self):
                self.end_date = "unset"
            def get_transactions(self, account_hash, start_date=None, end_date=None):
                self.end_date = end_date
                return _Resp([])
            def get_account(self, account_hash, fields=None):
                return _Resp({"securitiesAccount": {
                    "positions": [], "currentBalances": {}}})

        client = _Client()
        before = datetime.now(timezone.utc)
        fetch_account_bundle(client, "54307060", "hash")
        after = datetime.now(timezone.utc)
        self.assertIsInstance(client.end_date, datetime)
        self.assertGreaterEqual(client.end_date, before)
        self.assertLessEqual(client.end_date, after)

    def test_available_cash_field_priority(self):
        from core.schwab_client import available_cash_from_balances
        # Margin CSP BP beats generic availableFunds.
        self.assertAlmostEqual(
            available_cash_from_balances({
                "buyingPowerNonMarginableTrade": 120725.68,
                "availableFunds": 999999.0,
                "cashBalance": 290725.68,
            }),
            120725.68)
        # Cash account uses cashAvailableForTrading.
        self.assertAlmostEqual(
            available_cash_from_balances({
                "cashAvailableForTrading": 6691.34,
                "cashBalance": 209791.34,
                "totalCash": 209791.34,
            }),
            6691.34)

        from gui.tasty_import import available_cash_from_balances as tt_cash
        # ATF can be 0 while derivative BP still has room for new puts.
        self.assertAlmostEqual(
            tt_cash({
                "available-trading-funds": "0.0",
                "derivative-buying-power": "15139.87",
                "cash-balance": "15139.87",
            }),
            15139.87)

    def test_assignment_marks_the_earlier_share_trade(self):
        from gui.schwab_import import events_from_transactions
        items = [
            {
                "time": "2026-11-05T15:00:00+0000",
                "tradeDate": "2026-11-05T15:00:00+0000",
                "type": "TRADE", "status": "VALID",
                "description": "SOLD PUT",
                "transferItems": [{
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "KTOS  261204P00043000",
                        "underlyingSymbol": "KTOS", "putCall": "PUT",
                        "strikePrice": 43.0,
                        "expirationDate": "2026-12-04T21:00:00.000Z",
                    },
                    "amount": -4.0, "cost": 1696.0, "positionEffect": "OPENING",
                }],
            },
            {
                "time": "2026-11-19T07:41:31+0000",
                "tradeDate": "2026-11-19T05:00:00+0000",
                "type": "TRADE", "status": "VALID",
                "description": "KRATOS DEFENSE",
                "transferItems": [{
                    "instrument": {"assetType": "EQUITY", "symbol": "KTOS"},
                    "amount": 400.0, "cost": -17200.0, "positionEffect": "OPENING",
                }],
            },
            {
                "time": "2026-11-19T07:52:25+0000",
                # tradeDate is a later midnight stamp; pairing must use time.
                "tradeDate": "2026-11-20T05:00:00+0000",
                "type": "RECEIVE_AND_DELIVER", "status": "VALID",
                "description": "Removed due to Assignment PUT KRATOS $43 EXP 12/04/26",
                "transferItems": [{
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "KTOS  261204P00043000",
                        "underlyingSymbol": "KTOS", "putCall": "PUT",
                        "strikePrice": 43.0,
                        "expirationDate": "2026-12-04T21:00:00.000Z",
                    },
                    "amount": 4.0, "cost": 0.0, "positionEffect": "CLOSING",
                }],
            },
        ]
        events, outcomes = events_from_transactions(items)
        buy = next(e for e in events if e["kind"] == "stock")
        self.assertTrue(buy["assigned"])
        self.assertEqual(buy["assign_exp"], "12/04/2026")
        self.assertEqual(outcomes[("KTOS", "12/04/2026", "43", "PUT")], "Assigned")
        rows = p._reconstruct_wheels(events, outcomes, None)
        hold = next(r for r in rows if r["symbol"] == "KTOS" and r["status"] == "Holding")
        self.assertEqual(hold["premium"], "1696.00")
        self.assertTrue(hold["lifecycle"].startswith("Put → Assigned"))
        self.assertFalse(any(r["status"] == "Assigned" for r in rows))

    def test_expiration_does_not_mark_a_share_trade(self):
        from gui.schwab_import import events_from_transactions
        items = [
            {
                "time": "2026-11-19T07:41:31+0000",
                "tradeDate": "2026-11-19T05:00:00+0000",
                "type": "TRADE", "status": "VALID",
                "description": "KRATOS DEFENSE",
                "transferItems": [{
                    "instrument": {"assetType": "EQUITY", "symbol": "KTOS"},
                    "amount": 400.0, "cost": -17200.0, "positionEffect": "OPENING",
                }],
            },
            {
                "time": "2026-11-19T07:52:25+0000",
                "tradeDate": "2026-11-19T05:00:00+0000",
                "type": "RECEIVE_AND_DELIVER", "status": "VALID",
                "description": "Removed due to Expiration PUT KRATOS $43 EXP 12/04/26",
                "transferItems": [{
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "KTOS  261204P00043000",
                        "underlyingSymbol": "KTOS", "putCall": "PUT",
                        "strikePrice": 43.0,
                        "expirationDate": "2026-12-04T21:00:00.000Z",
                    },
                    "amount": 4.0, "cost": 0.0, "positionEffect": "CLOSING",
                }],
            },
        ]
        events, _ = events_from_transactions(items)
        buy = next(e for e in events if e["kind"] == "stock")
        self.assertFalse(buy["assigned"])

    def test_two_matching_share_trades_stay_unmarked(self):
        from gui.schwab_import import events_from_transactions
        buy = {
            "type": "TRADE", "status": "VALID", "description": "KRATOS DEFENSE",
            "transferItems": [{
                "instrument": {"assetType": "EQUITY", "symbol": "KTOS"},
                "amount": 400.0, "cost": -17200.0, "positionEffect": "OPENING",
            }],
        }
        items = [
            dict(buy, time="2026-11-19T07:40:00+0000",
                 tradeDate="2026-11-19T05:00:00+0000"),
            dict(buy, time="2026-11-19T07:41:31+0000",
                 tradeDate="2026-11-19T05:00:00+0000"),
            {
                "time": "2026-11-19T07:52:25+0000",
                "tradeDate": "2026-11-19T05:00:00+0000",
                "type": "RECEIVE_AND_DELIVER", "status": "VALID",
                "description": "Removed due to Assignment PUT KRATOS $43 EXP 12/04/26",
                "transferItems": [{
                    "instrument": {
                        "assetType": "OPTION",
                        "symbol": "KTOS  261204P00043000",
                        "underlyingSymbol": "KTOS", "putCall": "PUT",
                        "strikePrice": 43.0,
                        "expirationDate": "2026-12-04T21:00:00.000Z",
                    },
                    "amount": 4.0, "cost": 0.0, "positionEffect": "CLOSING",
                }],
            },
        ]
        events, _ = events_from_transactions(items)
        buys = [e for e in events if e["kind"] == "stock"]
        self.assertEqual(len(buys), 2)
        self.assertTrue(all(not e["assigned"] for e in buys))


def _timed_put(sym, day, action, qty, strike, exp, amount, **extra):
    event = {"sym": sym, "date": day, "kind": "opt", "otype": "PUT",
             "amount": amount, "fees": 0.0, "strike": strike, "exp": exp,
             "qty": qty, "action": action, "roll": False}
    event.update(extra)
    return event


class PutRollPairing(_InTempDir):
    def test_schwab_keeps_time_effect_and_order(self):
        from gui.schwab_import import events_from_transactions
        item = {
            "time": "2026-12-14T20:10:33+0000",
            "tradeDate": "2026-12-14T05:00:00+0000",
            "orderId": 55,
            "type": "TRADE", "status": "VALID",
            "transferItems": [{
                "instrument": {
                    "assetType": "OPTION", "symbol": "ASTS  261224P00027000",
                    "underlyingSymbol": "ASTS", "putCall": "PUT",
                    "strikePrice": 27.0, "expirationDate": "2026-12-24T21:00:00.000Z",
                },
                "amount": 2.0, "cost": -788.0, "positionEffect": "CLOSING",
            }],
        }
        events, _ = events_from_transactions([item])
        self.assertEqual(events[0]["time"], "2026-12-14T20:10:33+0000")
        self.assertEqual(events[0]["effect"], "CLOSING")
        self.assertEqual(events[0]["orderId"], "55")
        self.assertEqual(events[0]["date"], "12/14/2026")

    def test_tastytrade_keeps_executed_at(self):
        from gui.tasty_import import events_from_transactions
        events, _ = events_from_transactions(_TT_TXNS)
        self.assertEqual(events[0]["time"], "2026-12-07T15:39:54.916Z")
        self.assertEqual(events[0]["effect"], "OPENING")

    def test_open_then_close_keeps_the_later_expiration(self):
        events = [
            _timed_put("RIOT", "12/15/2026", "SOLD", 8, "18", "12/31/2026", 1832.0,
                 time="2026-12-15T17:50:36+0000", effect="OPENING", orderId="1"),
            _timed_put("RIOT", "12/15/2026", "BOT", 8, "18", "12/18/2026", -1528.0,
                 time="2026-12-15T17:50:36+0000", effect="CLOSING", orderId="1"),
        ]
        rows = p._reconstruct_wheels(events, {}, None)
        live = next(r for r in rows if r["symbol"] == "RIOT" and r["status"] == "Open")
        self.assertEqual(live["expiration"], "12/31/2026")
        self.assertEqual(live["qty"], "8")

    def test_split_closes_add_up_and_share_the_order(self):
        events = [
            _timed_put("RIOT", "12/14/2026", "BOT", 1, "18", "12/18/2026", -188.0,
                 time="2026-12-14T20:12:39+0000", effect="CLOSING", orderId="9"),
            _timed_put("RIOT", "12/14/2026", "SOLD", 21, "18", "12/24/2026", 4347.0,
                 time="2026-12-14T20:12:40+0000", effect="OPENING", orderId="9"),
            _timed_put("RIOT", "12/14/2026", "BOT", 20, "18", "12/18/2026", -3760.0,
                 time="2026-12-14T20:12:39+0000", effect="CLOSING", orderId="9"),
        ]
        # Seed the short that the roll closes.
        events.insert(0, _timed_put("RIOT", "12/11/2026", "SOLD", 21, "18", "12/18/2026", 4000.0))
        rows = p._reconstruct_wheels(events, {}, None)
        live = next(r for r in rows if r["symbol"] == "RIOT" and r["status"] == "Open")
        self.assertEqual(live["expiration"], "12/24/2026")
        self.assertEqual(live["qty"], "21")

    def test_two_strikes_more_than_a_second_apart_stay_separate(self):
        events = [
            _timed_put("RIOT", "12/11/2026", "SOLD", 8, "18", "12/18/2026", 1000.0),
            _timed_put("RIOT", "12/11/2026", "SOLD", 7, "19", "12/24/2026", 1000.0),
            _timed_put("RIOT", "12/15/2026", "SOLD", 8, "18", "12/31/2026", 1832.0,
                 time="2026-12-15T17:50:36+0000", effect="OPENING", orderId="18"),
            _timed_put("RIOT", "12/15/2026", "BOT", 8, "18", "12/18/2026", -1528.0,
                 time="2026-12-15T17:50:36+0000", effect="CLOSING", orderId="18"),
            _timed_put("RIOT", "12/15/2026", "SOLD", 7, "19", "01/08/2027", 2275.0,
                 time="2026-12-15T17:55:35+0000", effect="OPENING", orderId="19"),
            _timed_put("RIOT", "12/15/2026", "BOT", 7, "19", "12/24/2026", -2086.0,
                 time="2026-12-15T17:55:35+0000", effect="CLOSING", orderId="19"),
        ]
        rows = [r for r in p._reconstruct_wheels(events, {}, None)
                if r["symbol"] == "RIOT" and r["status"] == "Open"]
        by_strike = {r["strike"]: r for r in rows}
        self.assertEqual(by_strike["18"]["expiration"], "12/31/2026")
        self.assertEqual(by_strike["18"]["qty"], "8")
        self.assertEqual(by_strike["19"]["expiration"], "01/08/2027")
        self.assertEqual(by_strike["19"]["qty"], "7")

    def test_same_contract_round_trip_stays_closed(self):
        events = [
            _timed_put("SOUN", "10/19/2026", "SOLD", 5, "4.5", "10/23/2026", 25.0,
                 time="2026-10-19T15:00:00+0000", effect="OPENING", orderId="3"),
            _timed_put("SOUN", "10/19/2026", "BOT", 5, "4.5", "10/23/2026", -25.0,
                 time="2026-10-19T15:00:01+0000", effect="CLOSING", orderId="4"),
        ]
        rows = p._reconstruct_wheels(events, {}, None)
        put = next(r for r in rows if r["symbol"] == "SOUN")
        self.assertEqual(put["status"], "Closed")

    def test_date_only_book_still_rebuilds(self):
        events = [
            _timed_put("ASTS", "11/16/2026", "SOLD", 2, "27", "12/24/2026", 500.0),
            _timed_put("ASTS", "12/14/2026", "SOLD", 2, "27", "12/31/2026", 854.0),
            _timed_put("ASTS", "12/14/2026", "BOT", 2, "27", "12/24/2026", -788.0),
        ]
        rows = p._reconstruct_wheels(events, {}, None)
        live = next(r for r in rows if r["symbol"] == "ASTS" and r["status"] == "Open")
        # No clock and no order id: the old same-day order still applies.
        self.assertEqual(live["expiration"], "12/24/2026")

    def test_resync_fills_in_time_on_a_stored_event(self):
        p.PortfolioTab._refresh_market_prices = lambda self: None
        tab = p.PortfolioTab()
        stored = _timed_put("ASTS", "12/14/2026", "SOLD", 2, "27", "12/31/2026", 854.0)
        tab._account = ACCT
        tab._events = [stored]
        tab._outcomes = {}
        fresh = dict(stored, time="2026-12-14T20:10:33+0000",
                     effect="OPENING", orderId="7")
        tab._merge_events(ACCT, [fresh], {})
        self.assertEqual(tab._events[0]["time"], "2026-12-14T20:10:33+0000")
        self.assertEqual(tab._events[0]["orderId"], "7")
        self.assertEqual(len(tab._events), 1)


class ShareCountFixes(_InTempDir):
    def test_receive_and_deliver_close_is_a_sale(self):
        from gui.schwab_import import events_from_transactions
        events, _ = events_from_transactions([{
            "activityId": 1,
            "time": "2026-06-10T16:13:14+0000",
            "tradeDate": "2026-06-10T16:13:14+0000",
            "type": "RECEIVE_AND_DELIVER",
            "status": "VALID",
            "description": "JOURNAL",
            "netAmount": 0.0,
            "transferItems": [{
                "instrument": {"assetType": "EQUITY", "symbol": "IBM"},
                "amount": -20.0,
                "cost": 0.0,
                "positionEffect": "CLOSING",
            }],
        }])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["action"], "SOLD")
        self.assertEqual(events[0]["shares"], 20.0)

    def test_date_only_assignment_does_not_stay_beside_the_later_trade(self):
        assignment = {"sym": "RUN", "date": "11/24/2026", "kind": "stock",
                      "action": "BOT", "shares": 2000.0, "amount": -22000.0,
                      "fees": 0.0, "assigned": True}
        trade = {"sym": "RUN", "date": "11/25/2026", "kind": "stock",
                 "action": "BOT", "shares": 2000.0, "amount": -22000.0,
                 "fees": 0.0, "assigned": False,
                 "time": "2026-11-25T06:59:38+0000"}
        events = [assignment, trade]
        self.assertEqual(p._drop_duplicate_assignments(events), 1)
        self.assertEqual(events, [trade])
        self.assertTrue(trade["assigned"])

    def test_transfer_out_reduces_every_lot_that_left(self):
        events = [
            {"sym": "SOUN", "date": "06/05/2026", "kind": "stock", "action": "BOT",
             "shares": 500.0, "amount": -3950.0, "fees": 0.0, "assigned": False},
            {"sym": "SOUN", "date": "06/10/2026", "kind": "stock", "action": "BOT",
             "shares": 500.0, "amount": 0.0, "fees": 0.0, "assigned": False},
            {"sym": "SOUN", "date": "06/10/2026", "kind": "stock", "action": "BOT",
             "shares": 500.0, "amount": 0.0, "fees": 0.0, "assigned": False},
        ]
        holdings = {"asof": "06/30/2026", "equities": {}}
        rows = p._reconstruct_wheels(events, {}, holdings)
        held = sum(float(r["qty"]) for r in rows
                   if r["symbol"] == "SOUN" and r["status"] == "Holding")
        self.assertEqual(held, 0.0)

    def test_same_day_journal_keeps_shares_the_later_buy_replaced(self):
        events = [
            {"sym": "SERV", "date": "05/18/2026", "kind": "stock", "action": "BOT",
             "shares": 400.0, "amount": -3206.0, "fees": 0.0, "assigned": False,
             "time": "2026-05-18T14:44:53+0000"},
            {"sym": "SERV", "date": "06/10/2026", "kind": "stock", "action": "SOLD",
             "shares": 400.0, "amount": 0.0, "fees": 0.0, "assigned": False,
             "time": "2026-06-10T16:15:24+0000"},
            {"sym": "SERV", "date": "06/10/2026", "kind": "stock", "action": "SOLD",
             "shares": 400.0, "amount": 0.0, "fees": 0.0, "assigned": False,
             "time": "2026-06-10T06:52:22+0000"},
            {"sym": "SERV", "date": "06/10/2026", "kind": "stock", "action": "BOT",
             "shares": 400.0, "amount": 0.0, "fees": 0.0, "assigned": False,
             "time": "2026-06-10T06:52:22+0000"},
            {"sym": "SERV", "date": "09/28/2026", "kind": "stock", "action": "BOT",
             "shares": 400.0, "amount": -3600.0, "fees": 0.0, "assigned": False,
             "time": "2026-09-26T07:59:46+0000"},
            {"sym": "SERV", "date": "11/23/2026", "kind": "stock", "action": "BOT",
             "shares": 1000.0, "amount": -5000.0, "fees": 0.0, "assigned": False,
             "time": "2026-11-21T08:03:44+0000"},
        ]
        holdings = {"asof": "12/22/2026",
                    "equities": {"SERV": {"shares": 1400.0, "price": 3.78}}}
        rows = p._reconstruct_wheels(events, {}, holdings)
        held = sum(float(r["qty"]) for r in rows
                   if r["symbol"] == "SERV" and r["status"] == "Holding")
        self.assertEqual(held, 1400.0)

    def test_internal_journal_keeps_the_assignment_cost(self):
        events = [
            {"sym": "DVN", "date": "05/26/2026", "kind": "opt", "otype": "PUT",
             "amount": 58.0, "fees": 0.0, "strike": "46.5", "exp": "05/29/2026",
             "qty": 3, "action": "SOLD", "roll": False},
            {"sym": "DVN", "date": "05/29/2026", "kind": "stock", "action": "BOT",
             "shares": 300.0, "amount": -13950.0, "fees": 0.0, "assigned": True,
             "time": "2026-05-29T08:00:40+0000"},
            {"sym": "DVN", "date": "06/10/2026", "kind": "stock", "action": "SOLD",
             "shares": 300.0, "amount": 0.0, "fees": 0.0, "assigned": False,
             "time": "2026-06-10T06:52:22+0000"},
            {"sym": "DVN", "date": "06/10/2026", "kind": "stock", "action": "BOT",
             "shares": 300.0, "amount": 0.0, "fees": 0.0, "assigned": False,
             "time": "2026-06-10T06:52:22+0000"},
        ]
        holdings = {"asof": "12/22/2026",
                    "equities": {"DVN": {"shares": 300.0, "price": 45.93}}}
        rows = p._reconstruct_wheels(
            events, {("DVN", "05/29/2026", "46.5", "PUT"): "Assigned"}, holdings)
        row = next(r for r in rows if r["symbol"] == "DVN" and r["status"] == "Holding")
        self.assertEqual(row["qty"], "300")
        self.assertEqual(row["assn_price"], "46.50")
        self.assertTrue(row["weekly_ror"])
        self.assertEqual(events[2]["amount"], 0.0)

    def test_account_journal_carries_the_sending_cost(self):
        sender = "11111111SCHW (LSO)"
        receiver = "22222222SCHW (Stocks)"
        lso = [
            {"sym": "IBM", "date": "05/18/2026", "kind": "stock", "action": "BOT",
             "shares": 20.0, "amount": -4430.0, "fees": 0.0, "assigned": False,
             "time": "2026-05-18T14:11:32+0000"},
            {"sym": "IBM", "date": "06/10/2026", "kind": "stock", "action": "SOLD",
             "shares": 20.0, "amount": 0.0, "fees": 0.0, "assigned": False,
             "time": "2026-06-10T06:52:22+0000"},
            {"sym": "IBM", "date": "06/10/2026", "kind": "stock", "action": "BOT",
             "shares": 20.0, "amount": 0.0, "fees": 0.0, "assigned": False,
             "time": "2026-06-10T06:52:22+0000"},
            {"sym": "IBM", "date": "06/10/2026", "kind": "stock", "action": "SOLD",
             "shares": 20.0, "amount": 0.0, "fees": 0.0, "assigned": False,
             "time": "2026-06-10T16:13:14+0000"},
        ]
        stocks = [
            {"sym": "IBM", "date": "06/10/2026", "kind": "stock", "action": "BOT",
             "shares": 20.0, "amount": 0.0, "fees": 0.0, "assigned": False,
             "time": "2026-06-10T16:13:15+0000"},
        ]
        Path("data").mkdir()
        for acct, events, shares in (
                (sender, lso, 0.0), (receiver, stocks, 20.0)):
            equities = {} if shares == 0 else {"IBM": {"shares": shares, "price": 221.5}}
            p.events_path(acct).write_text(json.dumps({
                "account": acct, "events": events, "outcomes": {},
                "holdings": {"asof": "12/22/2026", "equities": equities},
            }))
        rows = p._reconstruct_wheels(
            stocks, {}, {"asof": "12/22/2026",
                         "equities": {"IBM": {"shares": 20.0, "price": 221.5}}})
        row = next(r for r in rows if r["symbol"] == "IBM" and r["status"] == "Holding")
        self.assertEqual(row["qty"], "20")
        self.assertEqual(row["assn_price"], "221.50")
        self.assertTrue(row["weekly_ror"])
        gone = p._reconstruct_wheels(
            lso, {}, {"asof": "12/22/2026", "equities": {}})
        held = sum(float(r["qty"]) for r in gone
                   if r["symbol"] == "IBM" and r["status"] == "Holding")
        self.assertEqual(held, 0.0)

    def test_tastytrade_option_transfer_moves_the_long_call(self):
        from gui.tasty_import import events_from_transactions
        bought, _ = events_from_transactions([{
            "transaction-type": "Trade", "transaction-sub-type": "Buy to Open",
            "instrument-type": "Equity Option", "action": "Buy to Open",
            "symbol": "NVDA  290119C00135000", "underlying-symbol": "NVDA",
            "quantity": "1", "executed-at": "2026-12-17T16:35:15.966Z",
            "value": "4230", "value-effect": "Debit",
        }])
        left, _ = events_from_transactions([{
            "transaction-type": "Receive Deliver",
            "transaction-sub-type": "Sell to Open",
            "instrument-type": "Equity Option", "action": "Sell to Open",
            "symbol": "NVDA  290119C00135000", "underlying-symbol": "NVDA",
            "quantity": "1", "executed-at": "2026-12-21T22:00:00.000Z",
            "value": "0", "value-effect": "None",
            "description": "Transferred 1.0 Short NVDA 01/19/29 Call 135.00",
        }])
        arrived, _ = events_from_transactions([{
            "transaction-type": "Receive Deliver",
            "transaction-sub-type": "Buy to Open",
            "instrument-type": "Equity Option", "action": "Buy to Open",
            "symbol": "NVDA  290119C00135000", "underlying-symbol": "NVDA",
            "quantity": "1", "executed-at": "2026-12-21T22:00:00.000Z",
            "value": "0", "value-effect": "None",
            "description": "Transferred 1.0 Long NVDA 01/19/29 Call 135.00",
        }])
        self.assertEqual(left[0]["action"], "SOLD")
        self.assertEqual(arrived[0]["action"], "BOT")
        sender = "11111111TT (TT LSO)"
        receiver = "22222222TT (TT Stocks)"
        Path("data").mkdir()
        for acct, events in ((sender, bought + left), (receiver, arrived)):
            p.events_path(acct).write_text(json.dumps({
                "account": acct, "events": events, "outcomes": {},
            }))
        gone = p._reconstruct_wheels(bought + left, {}, None)
        self.assertFalse(any(r["symbol"] == "NVDA" and r["status"] == "Open" for r in gone))
        closed = next(r for r in gone if r["symbol"] == "NVDA")
        self.assertEqual(closed["premium"], "0.00")
        kept = p._reconstruct_wheels(arrived, {}, None)
        row = next(r for r in kept if r["symbol"] == "NVDA")
        self.assertEqual((row["status"], row["qty"]), ("Open", "1"))
        self.assertEqual(row["cost_basis"], "42.30")
        self.assertEqual(row["premium"], "-4230.00")
        self.assertEqual(row["recovery"], "177.30")
        self.assertEqual(row["_capital"], 4230.0)
        self.assertEqual(arrived[0]["amount"], 0.0)


class TransactionLedger(_InTempDir):
    def test_append_keeps_the_raw_row_and_drops_a_repeat_id(self):
        from gui.ledger import append_transactions, load_ledger
        from gui.schwab_import import account_label

        label = account_label("54307060")
        dividend = {
            "activityId": 1000006,
            "time": "2026-12-15T12:00:00+0000",
            "type": "DIVIDEND_OR_INTEREST",
            "description": "QUALIFIED DIVIDEND",
            "netAmount": 12.34,
            "accountNumber": "54307060",
            "transferItems": [],
        }
        added, skipped, total = append_transactions(
            label, "schwab", [*_SCHWAB_TXNS, dividend])
        self.assertEqual((added, skipped, total), (4, 0, 4))
        stored = load_ledger(label)["transactions"]
        self.assertEqual(stored[0], _SCHWAB_TXNS[0])
        self.assertEqual(stored[-1]["type"], "DIVIDEND_OR_INTEREST")
        self.assertEqual(stored[-1]["activityId"], 1000006)

        added, skipped, total = append_transactions(
            label, "schwab", [*_SCHWAB_TXNS, dividend])
        self.assertEqual((added, skipped, total), (0, 0, 4))
        self.assertEqual(load_ledger(label)["transactions"], stored)

    def test_tasty_ledger_keys_on_id_and_keeps_the_api_shape(self):
        from gui.ledger import append_transactions, load_ledger
        from gui.tasty_import import account_label

        label = account_label("5WJ53303", "LSO")
        added, skipped, total = append_transactions(label, "tastytrade", _TT_TXNS)
        self.assertEqual((added, skipped, total), (3, 0, 3))
        stored = load_ledger(label)["transactions"]
        self.assertEqual(stored[0]["transaction-type"], "Trade")
        self.assertEqual(stored[0]["id"], 1)
        added, _, total = append_transactions(label, "tastytrade", _TT_TXNS)
        self.assertEqual((added, total), (0, 3))

    def test_sync_rebuilds_positions_from_the_ledger(self):
        from gui.ledger import load_ledger
        from gui.schwab_import import (account_label, events_from_transactions,
                                       gains_from_transactions)
        from gui.gains_tab import load_account_history

        p.PortfolioTab._refresh_market_prices = lambda self: None
        tab = p.PortfolioTab()
        events, outcomes = events_from_transactions(_SCHWAB_TXNS)
        label = account_label("54307060")
        note = tab.import_sync_bundle({
            "label": label, "number": "54307060", "source": "schwab",
            "transactions": _SCHWAB_TXNS,
            "events": events, "outcomes": outcomes,
            "gains": gains_from_transactions(_SCHWAB_TXNS),
            "holdings": {"asof": "12/12/2026", "equities": {}},
            "available_cash": 6691.34,
            "tx_count": len(_SCHWAB_TXNS),
        }, source="Schwab")
        self.assertIn("appended 3 new transaction", note)
        self.assertEqual(len(load_ledger(label)["transactions"]), 3)
        self.assertEqual(load_ledger(label)["transactions"][0]["activityId"], 1000003)
        rows = p._reconstruct_wheels(tab._events, tab._outcomes, tab._holdings)
        put = next(r for r in rows if r["symbol"] == "MRVL")
        self.assertEqual(put["status"], "Expired")
        gains = load_account_history(label)
        self.assertEqual(len(gains["opt_trades"]), 1)
        self.assertAlmostEqual(gains["deposits"][0]["amount"], 5000.0)

        note2 = tab.import_sync_bundle({
            "label": label, "source": "schwab",
            "transactions": _SCHWAB_TXNS,
            "holdings": {"asof": "12/12/2026", "equities": {}},
            "available_cash": 6691.34,
            "tx_count": len(_SCHWAB_TXNS),
        }, source="Schwab")
        self.assertIn("appended 0 new transaction", note2)
        self.assertEqual(len(load_ledger(label)["transactions"]), 3)

    def test_ledger_wins_over_a_stale_events_file(self):
        from gui.account_store import events_path
        from gui.ledger import append_transactions, update_snapshot
        from gui.schwab_import import account_label

        label = account_label("54307060")
        append_transactions(label, "schwab", _SCHWAB_TXNS)
        update_snapshot(label, {"asof": "12/12/2026", "equities": {}}, 100.0)
        events_path(label).write_text(json.dumps({
            "account": label,
            "events": [{"sym": "ZZZ", "date": "01/01/2026", "kind": "stock",
                        "action": "BOT", "shares": 1, "amount": -1,
                        "fees": 0, "assigned": False}],
            "outcomes": {},
            "holdings": {},
        }))
        tab = p.PortfolioTab()
        tab.load_account(label)
        self.assertEqual([e["sym"] for e in tab._events], ["MRVL"])
        self.assertAlmostEqual(tab.available_cash(), 100.0)

    def test_schwab_sync_asks_for_the_full_window(self):
        from datetime import date, datetime, timedelta, timezone
        from core.schwab_client import TRANSACTIONS_MAX_DAYS
        from gui.schwab_import import fetch_account_bundle

        class _Resp:
            def __init__(self, data):
                self._data = data
            def raise_for_status(self):
                pass
            def json(self):
                return self._data

        class _Client:
            class Account:
                class Fields:
                    POSITIONS = "positions"
            def __init__(self):
                self.start_date = None
                self.end_date = None
            def get_transactions(self, account_hash, start_date=None, end_date=None):
                self.start_date = start_date
                self.end_date = end_date
                return _Resp([])
            def get_account(self, account_hash, fields=None):
                return _Resp({"securitiesAccount": {
                    "positions": [], "currentBalances": {}}})

        client = _Client()
        recent = [{"date": date.today().strftime("%m/%d/%Y"),
                   "time": "2026-12-22T15:00:00+0000", "roll": False}]
        before = datetime.now(timezone.utc)
        bundle = fetch_account_bundle(client, "54307060", "hash", recent)
        after = datetime.now(timezone.utc)
        self.assertIsInstance(client.start_date, datetime)
        self.assertIsInstance(client.end_date, datetime)
        self.assertLessEqual(
            client.end_date - client.start_date,
            timedelta(days=TRANSACTIONS_MAX_DAYS))
        self.assertGreaterEqual(client.end_date, before)
        self.assertLessEqual(client.end_date, after)
        self.assertEqual(bundle["transactions"], [])
        self.assertEqual(bundle["source"], "schwab")
        self.assertIsNone(bundle["warning"])

    def test_later_schwab_sync_starts_at_the_last_sync(self):
        from datetime import datetime, timedelta, timezone
        from gui.ledger import append_transactions, format_sync_time, ingest_sync
        from gui.schwab_import import account_label, fetch_account_bundle

        class _Resp:
            def __init__(self, data):
                self._data = data
            def raise_for_status(self):
                pass
            def json(self):
                return self._data

        class _Client:
            class Account:
                class Fields:
                    POSITIONS = "positions"
            def __init__(self):
                self.start_date = None
            def get_transactions(self, account_hash, start_date=None, end_date=None):
                self.start_date = start_date
                return _Resp([])
            def get_account(self, account_hash, fields=None):
                return _Resp({"securitiesAccount": {
                    "positions": [], "currentBalances": {}}})

        label = account_label("54307060")
        stamp = format_sync_time(datetime.now(timezone.utc) - timedelta(hours=3))
        append_transactions(label, "schwab", _SCHWAB_TXNS)
        ingest_sync(label, "schwab", [], {"asof": "12/22/2026", "equities": {}},
                    None, synced_at=stamp)
        client = _Client()
        bundle = fetch_account_bundle(client, "54307060", "hash")
        self.assertEqual(bundle["sync_start"], stamp)
        self.assertEqual(client.start_date, datetime.fromisoformat(stamp))
        self.assertIsNone(bundle["warning"])

    def test_schwab_sync_warns_when_the_last_sync_is_over_a_year_old(self):
        from datetime import datetime, timedelta, timezone
        from core.schwab_client import TRANSACTIONS_MAX_DAYS
        from gui.ledger import append_transactions, format_sync_time, ingest_sync
        from gui.schwab_import import account_label, fetch_account_bundle

        class _Resp:
            def __init__(self, data):
                self._data = data
            def raise_for_status(self):
                pass
            def json(self):
                return self._data

        class _Client:
            class Account:
                class Fields:
                    POSITIONS = "positions"
            def __init__(self):
                self.start_date = None
                self.end_date = None
            def get_transactions(self, account_hash, start_date=None, end_date=None):
                self.start_date = start_date
                self.end_date = end_date
                return _Resp([])
            def get_account(self, account_hash, fields=None):
                return _Resp({"securitiesAccount": {
                    "positions": [], "currentBalances": {}}})

        label = account_label("54307060")
        old = format_sync_time(datetime.now(timezone.utc) - timedelta(days=400))
        append_transactions(label, "schwab", [])
        ingest_sync(label, "schwab", [], {"equities": {}}, None, synced_at=old)
        client = _Client()
        bundle = fetch_account_bundle(client, "54307060", "hash")
        self.assertIn("more than a year", bundle["warning"])
        self.assertLessEqual(
            client.end_date - client.start_date,
            timedelta(days=TRANSACTIONS_MAX_DAYS))
        self.assertGreater(client.start_date, datetime.fromisoformat(old))

        p.PortfolioTab._refresh_market_prices = lambda self: None
        tab = p.PortfolioTab()
        note = tab.import_sync_bundle(bundle, source="Schwab")
        self.assertIn("more than a year", note)


if __name__ == "__main__":
    unittest.main()
