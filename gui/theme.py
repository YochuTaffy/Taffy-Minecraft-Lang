"""Light, low-distraction theme for the player-facing GUI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtGui import QColor, QFontDatabase, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsDropShadowEffect,
    QWidget,
)


PRIMARY = "#2F7D6B"
PRIMARY_HOVER = "#286B5B"
PRIMARY_PRESSED = "#20584B"
PRIMARY_DISABLED = "#A9C9C1"
BACKGROUND = "#F4F7F6"
CARD = "#FFFFFF"
BORDER = "#D9E3E0"
TEXT = "#20312D"
MUTED = "#647872"
DANGER = "#C0392B"
WARNING = "#9A6700"


STYLESHEET = f"""
QMainWindow, QDialog {{
    background: {BACKGROUND};
    color: {TEXT};
}}
QWidget {{
    color: {TEXT};
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 10pt;
}}
QLabel#appTitle {{
    font-size: 22pt;
    font-weight: 700;
    color: #1D3D36;
}}
QLabel#appSubtitle {{
    font-size: 10pt;
    color: {MUTED};
}}
QLabel#sectionStep {{
    font-size: 12pt;
    font-weight: 700;
    color: #214A41;
}}
QLabel#mutedHint {{
    color: {MUTED};
}}
QFrame#card {{
    background: {CARD};
    border: 1px solid {BORDER};
    border-radius: 12px;
}}
QFrame#card QLabel {{
    background: transparent;
    border: none;
}}
QFrame#dropZone {{
    background: #FAFCFC;
    border: 2px dashed #AFC8C1;
    border-radius: 12px;
}}
QFrame#dropZone[dragActive="true"] {{
    background: #E4F3EF;
    border: 2px dashed {PRIMARY};
}}
QFrame#dropZone QLabel {{
    background: transparent;
    border: none;
}}
QLabel#dropZoneTitle {{
    font-size: 13pt;
    font-weight: 600;
    color: #2A4C44;
}}
QLabel#dropZoneHint {{
    color: {MUTED};
}}
QLabel#statusStage {{
    font-size: 13pt;
    font-weight: 700;
    color: #1F5146;
}}
QLabel#statusMetrics {{
    color: {MUTED};
}}
QLabel#recognitionStatus {{
    color: #2D6256;
}}
QLabel#importMessage {{
    color: {WARNING};
    font-weight: 600;
}}
QLabel#outputSummary {{
    color: #425A54;
    font-family: "Consolas", "Microsoft YaHei UI", monospace;
    font-size: 9pt;
}}
QGroupBox {{
    background: {CARD};
    border: 1px solid {BORDER};
    border-radius: 10px;
    margin-top: 12px;
    padding: 10px 8px 8px 8px;
    font-weight: 600;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    color: #355B52;
    background: {CARD};
}}
QPushButton {{
    background: #FFFFFF;
    border: 1px solid #BFD2CC;
    border-radius: 8px;
    padding: 7px 14px;
    min-height: 20px;
    color: #25463F;
    font-weight: 500;
}}
QPushButton:hover {{
    background: #EFF7F5;
    border-color: #7FB1A5;
}}
QPushButton:pressed {{
    background: #DDEFEA;
    border-color: #5B9D8E;
}}
QPushButton:disabled {{
    color: #9BADAA;
    background: #F2F5F4;
    border-color: #DCE5E2;
}}
QPushButton[primary="true"] {{
    background: {PRIMARY};
    border: 1px solid {PRIMARY};
    color: #FFFFFF;
    font-weight: 700;
    padding: 8px 18px;
}}
QPushButton[primary="true"]:hover {{
    background: {PRIMARY_HOVER};
    border-color: {PRIMARY_HOVER};
}}
QPushButton[primary="true"]:pressed {{
    background: {PRIMARY_PRESSED};
    border-color: {PRIMARY_PRESSED};
}}
QPushButton[primary="true"]:disabled {{
    background: {PRIMARY_DISABLED};
    border-color: {PRIMARY_DISABLED};
    color: #F6FBFA;
}}
QPushButton[danger="true"] {{
    color: #9E352A;
    border-color: #E4B9B3;
}}
QPushButton[danger="true"]:hover {{
    background: #FDF0EE;
    border-color: #D7978E;
}}
QPushButton[link="true"] {{
    border: none;
    background: transparent;
    color: {PRIMARY};
    padding: 2px 4px;
    font-weight: 600;
}}
QPushButton[link="true"]:hover {{
    color: {PRIMARY_HOVER};
    background: #EAF4F1;
}}
QToolButton {{
    border: 1px solid {BORDER};
    border-radius: 7px;
    background: #F8FBFA;
    padding: 6px 9px;
    color: #2E574D;
}}
QToolButton:hover {{
    background: #EDF6F3;
    border-color: #B6CEC7;
}}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background: #FFFFFF;
    border: 1px solid #CEDCD8;
    border-radius: 7px;
    padding: 5px 8px;
    min-height: 21px;
    selection-background-color: #BCE0D7;
    selection-color: #17352E;
}}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
    border: 1px solid {PRIMARY};
}}
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {{
    background: #F0F3F2;
    color: #8C9D99;
}}
QComboBox QAbstractItemView {{
    background: #FFFFFF;
    border: 1px solid {BORDER};
    selection-background-color: #DDEFEA;
    selection-color: {TEXT};
}}
QCheckBox {{
    spacing: 7px;
    color: #2B4540;
}}
QCheckBox::indicator {{
    width: 16px;
    height: 16px;
}}
QCheckBox::indicator:unchecked {{
    border: 1px solid #AFC5BF;
    background: #FFFFFF;
    border-radius: 4px;
}}
QCheckBox::indicator:checked {{
    border: 1px solid {PRIMARY};
    background: {PRIMARY};
    border-radius: 4px;
}}
QListWidget, QTableWidget {{
    background: #FFFFFF;
    border: 1px solid {BORDER};
    border-radius: 8px;
    alternate-background-color: #F7FAF9;
    gridline-color: #EDF2F0;
    selection-background-color: #D8EEE8;
    selection-color: #173A32;
}}
QHeaderView::section {{
    background: #EEF5F3;
    color: #3B5A53;
    border: none;
    border-bottom: 1px solid {BORDER};
    padding: 5px 8px;
    font-weight: 600;
}}
QPlainTextEdit {{
    background: #FBFDFD;
    border: 1px solid {BORDER};
    border-radius: 8px;
    padding: 5px;
    color: #2B3D38;
    font-family: "Consolas", "Microsoft YaHei UI", monospace;
    font-size: 9pt;
    selection-background-color: #C5E4DC;
}}
QPlainTextEdit#errorBox {{
    color: #8E2119;
    background: #FFF4F2;
    border: 1px solid #EAC3BD;
}}
QProgressBar {{
    border: 1px solid {BORDER};
    border-radius: 5px;
    background: #EDF3F1;
    text-align: center;
    color: #2B4D45;
    height: 10px;
}}
QProgressBar::chunk {{
    background: {PRIMARY};
    border-radius: 4px;
}}
QScrollArea {{
    background: transparent;
    border: none;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 2px;
}}
QScrollBar::handle:vertical {{
    background: #C3D5D0;
    min-height: 28px;
    border-radius: 4px;
}}
QScrollBar::handle:vertical:hover {{
    background: #9DBDB4;
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0px;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 10px;
    margin: 2px;
}}
QScrollBar::handle:horizontal {{
    background: #C3D5D0;
    min-width: 28px;
    border-radius: 4px;
}}
QSplitter::handle {{
    background: transparent;
    width: 8px;
    height: 8px;
}}
QFrame#divider {{
    background: #E5EEEC;
    max-height: 1px;
    min-height: 1px;
}}
"""


def apply_theme(app: QApplication | None = None) -> None:
    """Apply a deterministic light Fusion palette and stylesheet."""

    app = app or QApplication.instance()
    if app is None:
        return
    # Qt's offscreen platform on Windows may not automatically register the
    # system CJK fonts (the bundled PySide6 has no font directory).  Real
    # desktops already have these fonts; loading them explicitly also makes
    # screenshots/tests render Chinese reliably.
    families = set(QFontDatabase.families())
    if "Microsoft YaHei UI" not in families:
        for font_path in (
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\msyhbd.ttc",
            r"C:\Windows\Fonts\consola.ttf",
        ):
            try:
                if Path(font_path).is_file():
                    QFontDatabase.addApplicationFont(font_path)
            except OSError:
                continue
    app.setStyle("Fusion")
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(BACKGROUND))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(TEXT))
    palette.setColor(QPalette.ColorRole.Base, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#F7FAF9"))
    palette.setColor(QPalette.ColorRole.Text, QColor(TEXT))
    palette.setColor(QPalette.ColorRole.Button, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(TEXT))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(PRIMARY))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor(TEXT))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#8B9F9A"))
    app.setPalette(palette)
    app.setStyleSheet(STYLESHEET)


def add_shadow(widget: QWidget, *, blur: int = 18, y_offset: int = 3, alpha: int = 36) -> None:
    effect = QGraphicsDropShadowEffect(widget)
    effect.setBlurRadius(blur)
    effect.setOffset(0, y_offset)
    effect.setColor(QColor(20, 60, 50, alpha))
    widget.setGraphicsEffect(effect)
