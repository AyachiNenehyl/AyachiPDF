"""应用主题：配色常量与 QSS 样式表。

风格：浅色、干净、WPS 风格的橙红主色（#FF5C38）。
"""

from __future__ import annotations

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

# 主题色
PRIMARY = "#FF5C38"
PRIMARY_DARK = "#E04A28"
PRIMARY_LIGHT = "#FFF1ED"
BG_WINDOW = "#F4F5F7"
BG_PANEL = "#FFFFFF"
BG_CANVAS = "#E9EBEF"
BORDER = "#D9DCE3"
TEXT = "#1F2328"
TEXT_MUTED = "#6B7280"

# 画布（页面视图）相关颜色
CANVAS_BG = QColor("#E9EBEF")
PAGE_BORDER = QColor("#C4C9D2")
PAGE_CURRENT = QColor(PRIMARY)
PAGE_SELECTED = QColor("#3B82F6")
SEARCH_HIT = QColor(255, 214, 102, 150)
SEARCH_ACTIVE = QColor(255, 92, 56, 170)

UI_FONT_FAMILY = "Microsoft YaHei UI"
FALLBACK_FONT_FAMILIES = ("Microsoft YaHei UI", "Microsoft YaHei", "微软雅黑", "SimHei", "SimSun")
UI_FONT_SIZE = 10


def build_stylesheet() -> str:
    """返回全局 QSS 样式表字符串。"""
    return f"""
    * {{
        outline: none;
    }}
    QWidget {{
        color: {TEXT};
        font-family: "{UI_FONT_FAMILY}", "Microsoft YaHei", "SimHei", sans-serif;
        font-size: {UI_FONT_SIZE}pt;
    }}
    QMainWindow, QDialog {{
        background: {BG_WINDOW};
    }}
    QMenuBar {{
        background: {BG_PANEL};
        border-bottom: 1px solid {BORDER};
        padding: 2px 4px;
    }}
    QMenuBar::item {{
        padding: 5px 10px;
        border-radius: 4px;
        background: transparent;
    }}
    QMenuBar::item:selected {{
        background: {PRIMARY_LIGHT};
        color: {PRIMARY_DARK};
    }}
    QMenu {{
        background: {BG_PANEL};
        border: 1px solid {BORDER};
        padding: 4px;
    }}
    QMenu::item {{
        padding: 6px 28px 6px 14px;
        border-radius: 4px;
    }}
    QMenu::item:selected {{
        background: {PRIMARY_LIGHT};
        color: {PRIMARY_DARK};
    }}
    QMenu::item:disabled {{
        color: #A8ADB8;
    }}
    QMenu::separator {{
        height: 1px;
        background: {BORDER};
        margin: 4px 8px;
    }}
    QToolBar {{
        background: {BG_PANEL};
        border-bottom: 1px solid {BORDER};
        spacing: 2px;
        padding: 4px 6px;
    }}
    QToolBar::separator {{
        width: 1px;
        background: {BORDER};
        margin: 6px 6px;
    }}
    QToolButton {{
        background: transparent;
        border: 1px solid transparent;
        border-radius: 6px;
        padding: 4px 6px;
        color: {TEXT};
    }}
    QToolButton:hover {{
        background: {PRIMARY_LIGHT};
        border-color: #FFD3C7;
    }}
    QToolButton:pressed {{
        background: #FFE1D8;
    }}
    QToolButton:checked {{
        background: {PRIMARY};
        border-color: {PRIMARY};
        color: #FFFFFF;
    }}
    QToolButton:disabled {{
        color: #B4B9C4;
    }}
    QPushButton {{
        background: {BG_PANEL};
        border: 1px solid {BORDER};
        border-radius: 6px;
        padding: 5px 14px;
        min-height: 20px;
    }}
    QPushButton:hover {{
        border-color: {PRIMARY};
        color: {PRIMARY_DARK};
    }}
    QPushButton:pressed {{
        background: {PRIMARY_LIGHT};
    }}
    QPushButton:disabled {{
        color: #B4B9C4;
        border-color: #E6E8EC;
        background: #F7F8FA;
    }}
    QPushButton#primaryButton {{
        background: {PRIMARY};
        border: 1px solid {PRIMARY};
        color: #FFFFFF;
        font-weight: 600;
    }}
    QPushButton#primaryButton:hover {{
        background: {PRIMARY_DARK};
        border-color: {PRIMARY_DARK};
        color: #FFFFFF;
    }}
    QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit, QTextEdit {{
        background: {BG_PANEL};
        border: 1px solid {BORDER};
        border-radius: 5px;
        padding: 4px 6px;
        selection-background-color: {PRIMARY};
        selection-color: #FFFFFF;
    }}
    QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus {{
        border-color: {PRIMARY};
    }}
    QComboBox::drop-down {{
        border: none;
        width: 18px;
    }}
    QComboBox QAbstractItemView {{
        background: {BG_PANEL};
        border: 1px solid {BORDER};
        selection-background-color: {PRIMARY_LIGHT};
        selection-color: {PRIMARY_DARK};
        outline: none;
    }}
    QGroupBox {{
        border: 1px solid {BORDER};
        border-radius: 8px;
        margin-top: 14px;
        padding-top: 8px;
        background: {BG_PANEL};
    }}
    QGroupBox::title {{
        subcontrol-origin: margin;
        subcontrol-position: top left;
        left: 10px;
        padding: 0 4px;
        color: {TEXT_MUTED};
    }}
    QLabel#sectionTitle {{
        color: {TEXT};
        font-weight: 600;
        font-size: 11pt;
    }}
    QLabel#hintLabel {{
        color: {TEXT_MUTED};
        line-height: 150%;
    }}
    QScrollArea {{
        border: none;
        background: {BG_CANVAS};
    }}
    QScrollBar:vertical {{
        background: {BG_CANVAS};
        width: 12px;
        margin: 0;
    }}
    QScrollBar::handle:vertical {{
        background: #BCC2CC;
        border-radius: 6px;
        min-height: 30px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: #9AA3B0;
    }}
    QScrollBar:horizontal {{
        background: {BG_CANVAS};
        height: 12px;
    }}
    QScrollBar::handle:horizontal {{
        background: #BCC2CC;
        border-radius: 6px;
        min-width: 30px;
    }}
    QScrollBar::add-line, QScrollBar::sub-line {{
        width: 0px;
        height: 0px;
    }}
    QScrollBar::add-page, QScrollBar::sub-page {{
        background: transparent;
    }}
    QListWidget {{
        background: {BG_PANEL};
        border: 1px solid {BORDER};
        border-radius: 6px;
        padding: 2px;
    }}
    QListWidget::item {{
        border-radius: 4px;
        padding: 4px;
        color: {TEXT};
    }}
    QListWidget::item:selected {{
        background: {PRIMARY_LIGHT};
        color: {PRIMARY_DARK};
        border: 1px solid #FFC9B9;
    }}
    QListWidget::item:hover {{
        background: #F1F3F7;
    }}
    QTabWidget::pane {{
        border: 1px solid {BORDER};
        border-radius: 6px;
        background: {BG_PANEL};
    }}
    QTabBar::tab {{
        background: transparent;
        padding: 6px 16px;
        border: 1px solid transparent;
        border-top-left-radius: 6px;
        border-top-right-radius: 6px;
        color: {TEXT_MUTED};
    }}
    QTabBar::tab:selected {{
        background: {BG_PANEL};
        border-color: {BORDER};
        color: {PRIMARY_DARK};
        font-weight: 600;
    }}
    QStatusBar {{
        background: {BG_PANEL};
        border-top: 1px solid {BORDER};
    }}
    QStatusBar QLabel {{
        color: {TEXT_MUTED};
    }}
    QSplitter::handle {{
        background: {BORDER};
    }}
    QSplitter::handle:horizontal {{
        width: 1px;
    }}
    QSplitter::handle:vertical {{
        height: 1px;
    }}
    QSlider::groove:horizontal {{
        height: 4px;
        background: #E3E6EC;
        border-radius: 2px;
    }}
    QSlider::sub-page:horizontal {{
        background: {PRIMARY};
        border-radius: 2px;
    }}
    QSlider::handle:horizontal {{
        background: #FFFFFF;
        border: 1px solid {PRIMARY};
        width: 12px;
        height: 12px;
        margin: -5px 0;
        border-radius: 7px;
    }}
    QCheckBox {{
        spacing: 6px;
    }}
    QCheckBox::indicator {{
        width: 16px;
        height: 16px;
        border: 1px solid #C6CBD4;
        border-radius: 3px;
        background: #FFFFFF;
    }}
    QCheckBox::indicator:checked {{
        background: {PRIMARY};
        border-color: {PRIMARY};
    }}
    QToolTip {{
        background: #2B2F36;
        color: #FFFFFF;
        border: none;
        padding: 5px 8px;
    }}
    QFrame#panelTitleBar {{
        background: {BG_PANEL};
        border-bottom: 1px solid {BORDER};
    }}
    QFrame#welcomeCard {{
        background: {BG_PANEL};
        border: 1px solid {BORDER};
        border-radius: 12px;
    }}
    QLabel#welcomeTitle {{
        font-size: 22pt;
        font-weight: 700;
        color: {TEXT};
    }}
    QLabel#welcomeSubtitle {{
        font-size: 11pt;
        color: {TEXT_MUTED};
    }}
    QLabel#welcomeHint {{
        font-size: 10pt;
        color: {TEXT_MUTED};
        line-height: 170%;
    }}
    QLabel#welcomeBrand {{
        font-size: 11pt;
        font-weight: 700;
        color: {PRIMARY_DARK};
        background: {PRIMARY_LIGHT};
        border: 1px solid #FFD3C7;
        border-radius: 12px;
        padding: 5px 16px;
    }}
    QLabel#welcomeFooter {{
        font-size: 9pt;
        color: {TEXT_MUTED};
    }}
    QLabel#brandLabel {{
        color: {PRIMARY_DARK};
        font-weight: 600;
        padding: 0 8px;
    }}
    /* ---------- 仅阅读模式：深色悬浮控制条 / 提示 ---------- */
    QFrame#readingBar {{
        background: rgba(26, 29, 36, 240);
        border: 1px solid rgba(255, 255, 255, 36);
        border-radius: 22px;
    }}
    QFrame#readingBar QLabel {{
        background: transparent;
        color: #E9ECF1;
    }}
    QLabel#readingBarTitle {{
        color: #AEB6C2;
        font-size: 9pt;
    }}
    QLabel#readingBarPage {{
        color: #FFFFFF;
        font-weight: 600;
        font-size: 10.5pt;
    }}
    QLabel#readingBarZoom {{
        color: #DFE4EA;
        font-size: 9.5pt;
    }}
    QLabel#readingBarCount {{
        color: #AEB6C2;
        font-size: 9pt;
    }}
    QFrame#readingBarSep {{
        background: rgba(255, 255, 255, 58);
        border: none;
    }}
    QFrame#readingBar QToolButton {{
        background: transparent;
        border: none;
        border-radius: 8px;
        padding: 5px 8px;
        color: #E9ECF1;
        font-size: 10pt;
    }}
    QFrame#readingBar QToolButton:hover {{
        background: rgba(255, 255, 255, 30);
    }}
    QFrame#readingBar QToolButton:pressed {{
        background: rgba(255, 255, 255, 52);
    }}
    QFrame#readingBar QToolButton:disabled {{
        color: #6B7280;
    }}
    QFrame#readingBar QLineEdit {{
        background: rgba(255, 255, 255, 24);
        border: 1px solid rgba(255, 255, 255, 52);
        border-radius: 9px;
        padding: 4px 8px;
        color: #F2F4F7;
        selection-background-color: {PRIMARY};
        selection-color: #FFFFFF;
    }}
    QFrame#readingBar QLineEdit:focus {{
        border-color: {PRIMARY};
    }}
    QFrame#readingBar QComboBox {{
        background: rgba(255, 255, 255, 24);
        border: 1px solid rgba(255, 255, 255, 52);
        border-radius: 9px;
        padding: 4px 8px;
        color: #F2F4F7;
    }}
    QFrame#readingBar QComboBox:hover {{
        border-color: {PRIMARY};
    }}
    QFrame#readingBar QComboBox::drop-down {{
        border: none;
        width: 16px;
    }}
    QFrame#readingBar QComboBox QAbstractItemView {{
        background: #23262D;
        color: #E9ECF1;
        border: 1px solid #3A3F4A;
        selection-background-color: {PRIMARY};
        selection-color: #FFFFFF;
        outline: none;
    }}
    QLabel#readingHint {{
        background: rgba(26, 29, 36, 236);
        color: #F2F4F7;
        border: 1px solid rgba(255, 255, 255, 36);
        border-radius: 17px;
        padding: 8px 20px;
        font-size: 10pt;
    }}
    """


def apply_theme(app: QApplication) -> None:
    """给应用套用 Fusion 风格、浅色调色板与全局 QSS。"""
    app.setStyle("Fusion")
    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(BG_WINDOW))
    palette.setColor(QPalette.WindowText, QColor(TEXT))
    palette.setColor(QPalette.Base, QColor(BG_PANEL))
    palette.setColor(QPalette.AlternateBase, QColor("#F7F8FA"))
    palette.setColor(QPalette.Text, QColor(TEXT))
    palette.setColor(QPalette.Button, QColor(BG_PANEL))
    palette.setColor(QPalette.ButtonText, QColor(TEXT))
    palette.setColor(QPalette.Highlight, QColor(PRIMARY))
    palette.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
    palette.setColor(QPalette.ToolTipBase, QColor("#2B2F36"))
    palette.setColor(QPalette.ToolTipText, QColor("#FFFFFF"))
    palette.setColor(QPalette.PlaceholderText, QColor("#9AA3B0"))
    app.setPalette(palette)
    app.setStyleSheet(build_stylesheet())

    font = QFont(UI_FONT_FAMILY, UI_FONT_SIZE)
    font.setStyleHint(QFont.SansSerif)
    app.setFont(font)
