"""仅阅读模式界面组件：阅读配色、底部悬浮控制条、顶部进度条与进入提示。

分工：
- ``theme.py``        全局浅色主题与 QSS（本模块深色悬浮控件的样式也写在全局 QSS 中）；
- ``page_view.py``    画布按 :class:`ReadingTheme` 叠加页面配色（护眼 / 豆沙绿 / 夜间反色）；
- ``main_window.py``  负责进入 / 退出仅阅读模式、隐藏并恢复界面框架、键盘与手势联动；
- 本模块只放纯界面零件与配色定义，不反向依赖主窗口，便于单独测试。
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QToolButton,
    QWidget,
)

from pdf_editor.ui import icons, theme

# 悬浮控制条上的图标颜色（深色底上用浅色线条）
BAR_ICON_COLOR = "#E9ECF1"
BAR_ICON_SIZE = 18
BAR_TITLE_MAX_WIDTH = 148
BAR_IDLE_RESCHEDULE_MS = 100


@dataclass(frozen=True)
class ReadingTheme:
    """阅读页面配色定义。

    Attributes:
        key: 配置 / 信号中使用的稳定键名。
        label: 界面下拉框里显示的中文名。
        canvas_bg: 页面外画布背景色。
        tint: 叠在页面上的正片叠底颜色（``None`` 表示不叠加，原色白纸）。
        invert: 渲染后是否反色（夜间模式：白纸黑字变黑纸白字）。
        border: 页面边框色。
    """

    key: str
    label: str
    canvas_bg: str
    tint: str | None
    invert: bool
    border: str


READING_THEMES: tuple[ReadingTheme, ...] = (
    ReadingTheme("paper", "原色", "#E9EBEF", None, False, "#C4C9D2"),
    ReadingTheme("sepia", "护眼", "#D8CBB0", "#F6E7C8", False, "#C0B08E"),
    ReadingTheme("green", "豆沙绿", "#C3D4C0", "#DCECDB", False, "#9FB79C"),
    ReadingTheme("night", "夜间", "#14161A", "#D2D7E0", True, "#3A3F4A"),
)
DEFAULT_THEME = "paper"
THEME_KEYS = frozenset(item.key for item in READING_THEMES)
_THEME_MAP = {item.key: item for item in READING_THEMES}


def get_theme(name: str | None) -> ReadingTheme:
    """按 key 取阅读配色；未知 / 空值回退原色。"""
    return _THEME_MAP.get(str(name or ""), _THEME_MAP[DEFAULT_THEME])


def is_valid_theme(name: str | None) -> bool:
    """是否为受支持的阅读配色 key。"""
    return str(name or "") in _THEME_MAP


class _SearchEdit(QLineEdit):
    """阅读模式悬浮条里的查找输入框：回车提交（Shift+回车表示上一处）。"""

    submitted = Signal(str, bool)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.submitted.emit(self.text(), bool(event.modifiers() & Qt.ShiftModifier))
            event.accept()
            return
        super().keyPressEvent(event)


class ReadingBar(QFrame):
    """底部悬浮控制条（仅阅读模式显示；鼠标静止时由主窗口自动隐藏）。

    控件全部使用 ``Qt.NoFocus``（查找框除外），点击按钮不会把键盘焦点从页面抢走。
    """

    prevPageRequested = Signal()
    nextPageRequested = Signal()
    zoomInRequested = Signal()
    zoomOutRequested = Signal()
    fitWidthRequested = Signal()
    fitPageRequested = Signal()
    themeChanged = Signal(str)
    searchSubmitted = Signal(str, bool)     # (关键词, 是否 Shift = 上一处)
    searchNextRequested = Signal()
    searchPrevRequested = Signal()
    exitRequested = Signal()
    geometryHintChanged = Signal()           # 内容宽度变化（主窗口重新居中定位）

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("readingBar")
        self.setFrameShape(QFrame.NoFrame)
        self.setFocusPolicy(Qt.NoFocus)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self._theme_key = DEFAULT_THEME
        self._build_ui()

    # ------------------------------------------------------------------
    # 构建
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        """搭建：文件名 | 翻页 | 缩放 | 查找 | 配色 | 退出。"""
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 7, 12, 7)
        layout.setSpacing(3)

        # 文件名（过长省略，悬停看全名）
        self._title_label = QLabel("")
        self._title_label.setObjectName("readingBarTitle")
        self._title_label.setMaximumWidth(BAR_TITLE_MAX_WIDTH)
        self._title_label.hide()
        layout.addWidget(self._title_label)
        layout.addWidget(self._separator())

        # 翻页
        self._prev_btn = self._button("move_up", "", "上一页（← / PageUp）")
        self._prev_btn.clicked.connect(self.prevPageRequested)
        self._page_label = QLabel("1 / 1")
        self._page_label.setObjectName("readingBarPage")
        self._page_label.setAlignment(Qt.AlignCenter)
        self._page_label.setMinimumWidth(62)
        self._page_label.setToolTip("当前页 / 总页数（← → 翻页，Home / End 首末页）")
        self._next_btn = self._button("move_down", "", "下一页（→ / PageDown）")
        self._next_btn.clicked.connect(self.nextPageRequested)
        layout.addWidget(self._prev_btn)
        layout.addWidget(self._page_label)
        layout.addWidget(self._next_btn)
        layout.addWidget(self._separator())

        # 缩放
        self._zoom_out_btn = self._button("zoom_out", "", "缩小（- 或 Ctrl+滚轮）")
        self._zoom_out_btn.clicked.connect(self.zoomOutRequested)
        self._zoom_label = QLabel("100%")
        self._zoom_label.setObjectName("readingBarZoom")
        self._zoom_label.setAlignment(Qt.AlignCenter)
        self._zoom_label.setMinimumWidth(46)
        self._zoom_label.setToolTip("当前缩放比例")
        self._zoom_in_btn = self._button("zoom_in", "", "放大（+ 或 Ctrl+滚轮）")
        self._zoom_in_btn.clicked.connect(self.zoomInRequested)
        self._fit_width_btn = self._button(None, "适宽", "适应窗口宽度（Ctrl+1）")
        self._fit_width_btn.clicked.connect(self.fitWidthRequested)
        self._fit_page_btn = self._button(None, "整页", "整页适应窗口（Ctrl+0）")
        self._fit_page_btn.clicked.connect(self.fitPageRequested)
        for widget in (
            self._zoom_out_btn, self._zoom_label, self._zoom_in_btn,
            self._fit_width_btn, self._fit_page_btn,
        ):
            layout.addWidget(widget)
        layout.addWidget(self._separator())

        # 查找
        self._search_edit = _SearchEdit(self)
        self._search_edit.setObjectName("readingBarSearch")
        self._search_edit.setPlaceholderText("查找…")
        self._search_edit.setFixedWidth(104)
        self._search_edit.setToolTip("输入关键词后回车查找；再回车下一处，Shift+回车上一处；Esc 清空")
        self._search_edit.submitted.connect(self.searchSubmitted)
        layout.addWidget(self._search_edit)
        self._search_count = QLabel("")
        self._search_count.setObjectName("readingBarCount")
        self._search_count.setAlignment(Qt.AlignCenter)
        self._search_count.setMinimumWidth(44)
        self._search_count.hide()
        self._search_prev_btn = self._button("move_up", "", "上一处（Shift+回车）")
        self._search_prev_btn.clicked.connect(self.searchPrevRequested)
        self._search_prev_btn.hide()
        self._search_next_btn = self._button("move_down", "", "下一处（回车）")
        self._search_next_btn.clicked.connect(self.searchNextRequested)
        self._search_next_btn.hide()
        layout.addWidget(self._search_count)
        layout.addWidget(self._search_prev_btn)
        layout.addWidget(self._search_next_btn)
        layout.addWidget(self._separator())

        # 页面配色
        self._theme_combo = QComboBox(self)
        self._theme_combo.setObjectName("readingBarTheme")
        for item in READING_THEMES:
            self._theme_combo.addItem(item.label, item.key)
        self._theme_combo.setToolTip("页面配色：原色 / 护眼 / 豆沙绿 / 夜间")
        self._theme_combo.setFocusPolicy(Qt.NoFocus)
        self._theme_combo.setFixedWidth(84)
        self._theme_combo.setMaxVisibleItems(len(READING_THEMES))
        self._theme_combo.currentIndexChanged.connect(self._on_theme_index_changed)
        layout.addWidget(self._theme_combo)
        layout.addWidget(self._separator())

        # 退出
        self._exit_btn = self._button(None, "退出阅读", "退出仅阅读模式（Esc / F11）")
        self._exit_btn.clicked.connect(self.exitRequested)
        layout.addWidget(self._exit_btn)

    def _button(self, icon_name: str | None, text: str, tip: str) -> QToolButton:
        """创建统一风格的悬浮条按钮（不抢焦点）。"""
        button = QToolButton(self)
        button.setFocusPolicy(Qt.NoFocus)
        button.setCursor(Qt.PointingHandCursor)
        button.setToolTip(tip)
        button.setAutoRaise(True)
        if icon_name:
            button.setIcon(icons.get_icon(icon_name, BAR_ICON_COLOR, BAR_ICON_SIZE))
            button.setIconSize(QSize(BAR_ICON_SIZE, BAR_ICON_SIZE))
        if text:
            button.setText(text)
        if icon_name and text:
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        elif icon_name:
            button.setToolButtonStyle(Qt.ToolButtonIconOnly)
        else:
            button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        return button

    def _separator(self) -> QFrame:
        """悬浮条里的细竖分隔线。"""
        line = QFrame(self)
        line.setObjectName("readingBarSep")
        line.setFrameShape(QFrame.NoFrame)
        line.setFixedSize(1, 20)
        line.setAttribute(Qt.WA_StyledBackground, True)
        return line

    # ------------------------------------------------------------------
    # 状态刷新
    # ------------------------------------------------------------------
    def set_document_name(self, name: str) -> None:
        """显示当前文件名（过长中间省略）。"""
        full = str(name or "")
        metrics = QFontMetrics(self._title_label.font())
        self._title_label.setText(metrics.elidedText(full, Qt.ElideMiddle, BAR_TITLE_MAX_WIDTH))
        self._title_label.setToolTip(full)
        visible = bool(full)
        if self._title_label.isVisible() != visible:
            self._title_label.setVisible(visible)
        self.geometryHintChanged.emit()

    def set_page(self, page_index: int, page_count: int) -> None:
        """刷新页码（``page_index`` 为 0 基）。"""
        total = max(1, int(page_count))
        current = max(1, min(total, int(page_index) + 1))
        self._page_label.setText(f"{current} / {total}")

    def set_zoom(self, percent: int) -> None:
        """刷新缩放百分比文字。"""
        self._zoom_label.setText(f"{int(percent)}%")

    def set_theme(self, key: str) -> None:
        """同步配色下拉框（不重发 themeChanged）。"""
        key = key if is_valid_theme(key) else DEFAULT_THEME
        self._theme_key = key
        index = self._theme_combo.findData(key)
        if index >= 0 and index != self._theme_combo.currentIndex():
            self._theme_combo.blockSignals(True)
            self._theme_combo.setCurrentIndex(index)
            self._theme_combo.blockSignals(False)

    def current_theme(self) -> str:
        """当前下拉框选中的配色 key。"""
        return self._theme_key

    def set_search_count(self, current: int, total: int, query: str = "") -> None:
        """刷新查找计数；没有关键词时隐藏计数与上下按钮。"""
        has_query = bool(str(query or "").strip())
        if not has_query:
            self._search_count.hide()
            self._search_prev_btn.hide()
            self._search_next_btn.hide()
        else:
            if total <= 0:
                self._search_count.setText("未找到")
            else:
                self._search_count.setText(f"{max(0, current) + 1}/{total}")
            self._search_count.show()
            self._search_prev_btn.setVisible(total > 0)
            self._search_next_btn.setVisible(total > 0)
        self.geometryHintChanged.emit()

    # ------------------------------------------------------------------
    # 查找框
    # ------------------------------------------------------------------
    def search_text(self) -> str:
        """查找框当前文本。"""
        return self._search_edit.text()

    def set_search_text(self, text: str) -> None:
        """设置查找框文本（不触发提交）。"""
        self._search_edit.setText(str(text or ""))

    def clear_search_text(self) -> None:
        """清空查找框。"""
        if self._search_edit.text():
            self._search_edit.clear()

    def focus_search(self) -> None:
        """聚焦查找框并全选已有内容。"""
        self._search_edit.setFocus(Qt.ShortcutFocusReason)
        self._search_edit.selectAll()

    def search_has_focus(self) -> bool:
        """键盘焦点是否在查找框（或其内部子控件）上。"""
        focused = QApplication.focusWidget()
        if focused is None:
            return False
        return focused is self._search_edit or self._search_edit.isAncestorOf(focused)

    def owns_search_widget(self, widget: object) -> bool:
        """``widget`` 是否为查找框本身或其后代（事件过滤判断按键归属用）。"""
        if widget is self._search_edit:
            return True
        return isinstance(widget, QWidget) and self._search_edit.isAncestorOf(widget)

    def _on_theme_index_changed(self, index: int) -> None:
        """下拉框切换配色。"""
        key = self._theme_combo.itemData(index)
        if key:
            self._theme_key = str(key)
            self.themeChanged.emit(str(key))


class ReadingProgress(QWidget):
    """窗口最顶部的细进度条（阅读进度 = 垂直滚动位置百分比）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._progress = 0.0
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)

    def progress(self) -> float:
        """当前进度（0~1）。"""
        return self._progress

    def set_progress(self, value: float) -> None:
        """设置进度（0~1），变化时重绘。"""
        value = max(0.0, min(1.0, float(value)))
        if abs(value - self._progress) > 1e-4:
            self._progress = value
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 42))
        fill_width = int(round(self.width() * self._progress))
        if fill_width > 0:
            painter.fillRect(QRectF(0, 0, fill_width, self.height()), QColor(theme.PRIMARY))
        painter.end()


class ReadingHint(QLabel):
    """进入阅读模式时短暂出现的居中提示条（数秒后自动消失）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("readingHint")
        self.setAlignment(Qt.AlignCenter)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def show_message(self, text: str, duration_ms: int = 3600) -> None:
        """显示提示文字并在 ``duration_ms`` 后自动隐藏。"""
        self.setText(str(text))
        self.setVisible(False)
        self.adjustSize()
        self.show()
        self.raise_()
        if duration_ms > 0:
            self._timer.start(int(duration_ms))
        else:
            self._timer.stop()

    def dismiss(self) -> None:
        """立即隐藏提示。"""
        self._timer.stop()
        self.hide()
