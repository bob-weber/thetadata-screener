from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QMainWindow, QTabWidget

from . import data_source

from .stock_tab   import StockScannerTab
from .options_tab import OptionsScannerTab
from .lso_tab     import LsoAnalysisTab


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LSO Stock Screener")
        self.resize(1100, 780)

        stock_tab   = StockScannerTab()
        options_tab = OptionsScannerTab()
        lso_tab     = LsoAnalysisTab()

        stock_tab.scan_finished.connect(options_tab.refresh_scanner_status)
        options_tab.scan_finished.connect(lso_tab.refresh_options_status)

        tabs = QTabWidget()
        tabs.addTab(stock_tab,   "Stock Scanner")
        tabs.addTab(options_tab, "Options Scanner")
        tabs.addTab(lso_tab,     "LSO Analysis")
        # One data-source choice for every tab and the chart window.
        tabs.setCornerWidget(data_source.make_selector(tabs), Qt.Corner.TopRightCorner)
        self.setCentralWidget(tabs)
