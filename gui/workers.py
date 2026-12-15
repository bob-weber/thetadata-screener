import json
from datetime import date
from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal

from core.screener import otm_pct as screener_otm_pct

from . import data_source
from .account_store import write_json

OPTIONS_RESULTS_CACHE = "data/options_results_cache.json"
_OPT_CACHE_KEYS = ["date", "expiration_date", "right", "side",
                   "premium_pct_min", "premium_pct_max"]


class UniverseWorker(QThread):
    """Refresh the scan universe — SEC EDGAR list validated against the selected broker."""
    log_msg  = pyqtSignal(str)
    progress = pyqtSignal(int, int)
    finished = pyqtSignal(dict)
    error    = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self._source = data_source.current()

    def run(self):
        from core.screener import build_universe, ScreenerError
        try:
            data = build_universe(
                on_log=self.log_msg.emit,
                on_progress=lambda c, t: self.progress.emit(c, t),
                source=self._source,
            )
            self.finished.emit(data)
        except ScreenerError as e:
            self.error.emit(str(e))
        except Exception as e:
            self.error.emit(f"Unexpected error: {e}")


class StockScanWorker(QThread):
    """Combined stock scan — Pass 1 (price screen) then Pass 2 (technical filter).

    Driven by the Stock Scanner's single 'Run Scan' button. Pass 2 only ever sees
    the price-qualified symbols, so out-of-range stocks are never fetched. The
    price-qualified list is handed straight to Pass 2 (no cache round-trip).
    Separate progress/found signals let each table fill during its own pass.
    """
    log_msg        = pyqtSignal(str)
    price_progress = pyqtSignal(int, int)
    tech_progress  = pyqtSignal(int, int)
    price_found    = pyqtSignal(list)
    tech_found     = pyqtSignal(list)
    price_done     = pyqtSignal(list)   # price-qualified rows, when Pass 1 finishes
    finished       = pyqtSignal(list)   # final technical candidates
    stopped        = pyqtSignal()       # user pressed Stop; the last results stand
    error          = pyqtSignal(str)

    def __init__(self, config: dict, watchlist_file: str | None = None):
        super().__init__()
        self._config    = {"source": data_source.current(), **config}
        self._watchlist = watchlist_file
        self._stop      = False

    def stop(self):
        self._stop = True

    def run(self):
        from core.screener import run_price_screen, run_technical_filter, ScreenerError
        try:
            price_qualified = run_price_screen(
                self._config,
                on_log=self.log_msg.emit,
                on_progress=lambda c, t: self.price_progress.emit(c, t),
                on_found=lambda rows: self.price_found.emit(rows),
                stop_flag=lambda: self._stop,
                watchlist_file=self._watchlist,
                use_cache=False,
            )
            # A stopped pass returns nothing, which is not "no symbols in range":
            # say it stopped and leave the tables as they were.
            if self._stop:
                self.stopped.emit()
                return
            self.price_done.emit(price_qualified)
            if not price_qualified:
                self.log_msg.emit("No symbols in price range — skipping technical scan.")
                self.finished.emit([])
                return

            results = run_technical_filter(
                self._config,
                price_qualified,
                on_log=self.log_msg.emit,
                on_progress=lambda c, t: self.tech_progress.emit(c, t),
                on_found=lambda rows: self.tech_found.emit(rows),
                stop_flag=lambda: self._stop,
                use_cache=True,   # reuse per-symbol history store; live price always re-applied
            )
            if self._stop:
                self.stopped.emit()
                return
            self.finished.emit(results)
        except ScreenerError as e:
            self.error.emit(str(e))
        except Exception as e:
            self.error.emit(f"Unexpected error: {e}")


class OptionsWorker(QThread):
    log_msg           = pyqtSignal(str)
    opts_progress     = pyqtSignal(int, int)
    candidates_loaded = pyqtSignal(int)
    finished          = pyqtSignal(list)
    stopped           = pyqtSignal()      # user pressed Stop; cached results stand
    error             = pyqtSignal(str)

    def __init__(self, config: dict, reject: set[str] | None = None):
        super().__init__()
        self._config = {"source": data_source.current(), **config}
        self._reject = {s.upper() for s in reject} if reject else set()
        self._stop   = False

    def stop(self):
        self._stop = True

    def _cache_key(self) -> dict:
        from core.screener import _current_trade_date
        c = self._config
        key = {
            "date":            date.today().isoformat(),
            "trade_date":      _current_trade_date().isoformat(),
            "expiration_date": c.get("expiration_date"),
            "right":           c.get("right", "P"),
            "side":            c.get("side", "sell"),
            "premium_pct_min": c.get("premium_pct_min"),
            "premium_pct_max": c.get("premium_pct_max"),
            "strike_bb_filter": c.get("strike_bb_filter", False),
            "strike_bb_pct":    c.get("strike_bb_pct"),
            "oi_min":           c.get("oi_min", 0),
        }
        return key

    def _load_scanner_candidates(self) -> list[dict] | None:
        cand_path = Path("data/tech_candidates_cache.json")
        if not cand_path.exists():
            self.error.emit("No stock scan results found — run the Stock Scanner first.")
            return None
        try:
            cached = json.loads(cand_path.read_text())
        except Exception as e:
            self.error.emit(f"Could not read stock scan cache: {e}")
            return None
        candidates = cached.get("candidates", [])
        if not candidates:
            self.error.emit("Stock scan returned no candidates — run the Stock Scanner first.")
            return None
        # Every scan reports every price-screened ticker and marks those outside
        # the RSI/BB% thresholds (greyed out in the Stock Scanner). They're
        # reference rows, not candidates, so they never reach an option chain.
        graded = [c for c in candidates if c.get("passes", True)]
        skipped = len(candidates) - len(graded)
        if skipped:
            self.log_msg.emit(
                f"Skipped {skipped} symbol(s) outside the RSI / BB% thresholds.")
        candidates = graded
        if not candidates:
            self.error.emit(
                "No candidates met the RSI / BB% thresholds — widen them in the "
                "Stock Scanner and re-scan.")
            return None

        candidates = self._apply_reject(candidates, "candidate")
        if not candidates:
            self.error.emit("All stock-scan candidates are on the reject list.")
            return None
        scan_date = cached.get("date", "unknown date")
        self.log_msg.emit(f"Loaded {len(candidates)} candidates from stock scan ({scan_date}).")
        self.candidates_loaded.emit(len(candidates))
        return candidates

    def _apply_reject(self, candidates: list[dict], noun: str) -> list[dict]:
        """Drop candidates whose symbol is on the reject list; log how many."""
        if not self._reject:
            return candidates
        kept    = [c for c in candidates if c["symbol"].upper() not in self._reject]
        removed = len(candidates) - len(kept)
        if removed:
            self.log_msg.emit(f"Reject list: excluded {removed} {noun}(s).")
        return kept

    def run(self):
        from core.screener import run_options_filter, ScreenerError

        # ── Load candidates from the stock scan ───────────────────────────
        candidates = self._load_scanner_candidates()
        if candidates is None:
            return

        # ── Run live scan (always; cache is only for startup pre-load) ───────
        key      = self._cache_key()
        opt_path = Path(OPTIONS_RESULTS_CACHE)
        try:
            results = run_options_filter(
                candidates,
                self._config,
                on_log=self.log_msg.emit,
                on_progress=lambda c, t: self.opts_progress.emit(c, t),
                stop_flag=lambda: self._stop,
            )
            if self._stop:
                # A stopped scan returns nothing; writing that would replace the
                # last complete results (and empty the LSO tab after a restart).
                self.stopped.emit()
                return
            write_json(opt_path, {**key, "results": results})
            self.finished.emit(results)
        except ScreenerError as e:
            self.error.emit(str(e))
        except Exception as e:
            self.error.emit(f"Unexpected error: {e}")


class LsoWorker(QThread):
    log_msg    = pyqtSignal(str)
    progress   = pyqtSignal(int, int)
    # (contracts, summary). The summary carries what was dropped: a stopped run
    # returns analysis rows only for the symbols it reached, and the merge below
    # silently discards the rest. Without the count, a truncated table is
    # indistinguishable from a complete one — which is how QBTS went missing.
    finished   = pyqtSignal(list, dict)
    error      = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        from datetime import datetime
        from core.lso_analyzer import analyze_symbols, apply_contract_adjustments

        opt_path = Path(OPTIONS_RESULTS_CACHE)
        if not opt_path.exists():
            self.error.emit("No options results found — run the Options Scanner first.")
            return
        try:
            cached = json.loads(opt_path.read_text())
        except Exception as e:
            self.error.emit(f"Could not read options cache: {e}")
            return

        results   = cached.get("results", [])
        right     = cached.get("right", "P")
        exp_str   = cached.get("expiration_date", "")
        scan_date = cached.get("date", "unknown date")
        if not results:
            self.error.emit("Options scan returned no results — run the Options Scanner first.")
            return

        try:
            expiration = datetime.strptime(exp_str, "%Y-%m-%d").date()
        except Exception:
            self.error.emit(f"Could not parse expiration date: {exp_str!r}")
            return

        symbols = sorted({r["symbol"] for r in results})
        self.log_msg.emit(
            f"Analyzing {len(symbols)} unique symbols for LSO suitability "
            f"(exp {exp_str}, scan from {scan_date}) …"
        )

        # The stock scan is also the source of RSI/BB%, so keep the whole
        # candidate row: an options cache written before those were carried
        # through still grades on them instead of scoring them as absent.
        price_lookup: dict[str, float] = {}
        tech_lookup:  dict[str, dict]  = {}
        try:
            cand_data = json.loads(Path("data/tech_candidates_cache.json").read_text())
            for c in cand_data.get("candidates", []):
                price_lookup[c["symbol"]] = c["price"]
                tech_lookup[c["symbol"]]  = c
        except Exception:
            pass

        analysis = analyze_symbols(
            symbols,
            expiration,
            on_log=self.log_msg.emit,
            on_progress=lambda c, t: self.progress.emit(c, t),
            stop_flag=lambda: self._stop,
        )

        sym_analysis = {r["symbol"]: r for r in analysis}

        merged = []
        skipped_symbols: set[str] = set()
        for contract in results:
            sym        = contract["symbol"]
            strike     = contract.get("strike")
            stock_price = price_lookup.get(sym)
            if sym not in sym_analysis:
                skipped_symbols.add(sym)
                continue
            if strike is not None and stock_price is not None:
                otm_pct = screener_otm_pct(stock_price, strike, right)
            else:
                otm_pct = contract.get("otm_pct")
            tech   = tech_lookup.get(sym, {})
            rsi    = contract.get("rsi")
            bb_pct = contract.get("bb_pct")
            if rsi is None:
                rsi = tech.get("rsi")
            if bb_pct is None:
                bb_pct = tech.get("bb_pct")
            adjusted = apply_contract_adjustments(
                sym_analysis[sym], otm_pct,
                iv=contract.get("iv"),
                cushion_sigma=contract.get("cushion_sigma"),
                iv_hv=contract.get("iv_hv"),
                rsi=rsi,
                bb_pct=bb_pct,
                spread_pct=contract.get("spread_pct"),
                open_interest=contract.get("open_interest"),
            )
            merged.append({
                **adjusted,
                "stock_price": stock_price,
                "strike":      strike,
                # Premium % of share price; older caches stored it as yield_pct.
                "premium":     contract.get("premium_pct", contract.get("yield_pct")),
                "otm_pct":     otm_pct,
                "capital":     round(strike * 100) if strike is not None else None,
            })

        summary = {
            "cached":          len(results),
            "analyzed":        len(merged),
            "skipped":         len(results) - len(merged),
            "skipped_symbols": sorted(skipped_symbols),
            "stopped":         self._stop,
        }
        if summary["skipped"]:
            self.log_msg.emit(
                f"{summary['skipped']} contract(s) skipped — no analysis for "
                f"{len(skipped_symbols)} symbol(s): "
                f"{', '.join(summary['skipped_symbols'])}"
                + (" (run stopped before reaching them)" if self._stop else ""))
        self.finished.emit(merged, summary)
