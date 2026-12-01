"""The screener's market-data source: Auto, Schwab only, or tastytrade only.

One choice for the whole screener — every scan pass, Update Universe and the
chart window — kept in QSettings (~/.config/lso-tools/screener.conf) so it
survives restarts. Workers read it when they're created, so a change applies
from the next scan. The modes are core.brokers.SOURCE_MODES; see that module
for what each does.
"""

from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QComboBox, QWidget

_ORG, _APP, _KEY = "lso-tools", "screener", "data_source"

MODES = [
    ("auto",       "Auto — Schwab, then tastytrade",
     "Schwab first; anything Schwab can't fetch (or everything, if its login "
     "has expired) comes from tastytrade."),
    ("schwab",     "Schwab only",
     "Never touches tastytrade — shows what you'd have without it."),
    ("tastytrade", "tastytrade only",
     "Never touches Schwab — shows what you'd have without it."),
]


def current() -> str:
    mode = QSettings(_ORG, _APP).value(_KEY, "auto", type=str)
    return mode if mode in {m for m, _, _ in MODES} else "auto"


def set_current(mode: str) -> None:
    QSettings(_ORG, _APP).setValue(_KEY, mode)


def make_selector(parent: QWidget | None = None) -> QComboBox:
    """A combo box bound to the saved choice."""
    box = QComboBox(parent)
    for mode, label, tip in MODES:
        box.addItem(f"Data: {label}", mode)
        box.setItemData(box.count() - 1, tip, 3)          # Qt.ItemDataRole.ToolTipRole
    box.setCurrentIndex(max(0, box.findData(current())))
    box.setToolTip("Where the screener gets quotes, history and option chains. "
                   "Applies from the next scan.")
    box.currentIndexChanged.connect(lambda i: set_current(box.itemData(i)))
    return box
