"""主窗口：菜单、工具栏、布局、状态栏，以及所有用户操作的编排。

职责边界：
- 界面状态（当前页、缩放、当前工具、查找结果）由本模块持有；
- 文档内容的所有修改都通过 ``PdfDocument`` 的 API（内含撤销栈）完成；
- 任何可能抛异常的操作用户入口都在这里捕获并弹出中文提示。
"""

from __future__ import annotations

import os
import time

import pymupdf
from PySide6.QtCore import (
    QEvent,
    QEventLoop,
    QEasingCurve,
    QPointF,
    QRectF,
    QSettings,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
)
from PySide6.QtGui import QAction, QActionGroup, QCloseEvent, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QTabBar,
    QTabWidget,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from pdf_editor import APP_AUTHOR, APP_BRAND_LINE, APP_NAME, APP_ORG, APP_VERSION
from pdf_editor.core import annotations
from pdf_editor.core import docx_convert
from pdf_editor.core import overlays
from pdf_editor.core import text_edit
from pdf_editor.core import watermark as watermark_core
from pdf_editor.core.annotations import AnnotationInfo, hex_to_rgb
from pdf_editor.core.document import (
    PdfDocument,
    PdfError,
    PdfPageRangeError,
    PdfPasswordError,
    PdfPasswordRequired,
    parse_page_ranges,
)
from pdf_editor.core.export import (
    compress_document,
    export_pages_as_images,
    extract_pages,
    split_document,
    split_every,
)
from pdf_editor.core.search import SearchHit, search_document
from pdf_editor.ui import dialogs
from pdf_editor.ui import icons
from pdf_editor.ui import reading
from pdf_editor.ui import theme
from pdf_editor.ui.page_view import MARGIN, PageView, ZOOM_MAX, ZOOM_MIN
from pdf_editor.ui.layer_panel import LayerPanel
from pdf_editor.ui.note_popup import NotePopup
from pdf_editor.ui.property_panel import PropertyPanel
from pdf_editor.ui.thumbnail_panel import ThumbnailPanel
from pdf_editor.ui.tool_panel import AnnotationPanel, ToolOptionsPanel

RECENT_LIMIT = 8
DEFAULT_WIDTH = 1360
DEFAULT_HEIGHT = 860

# 仅阅读模式：鼠标静止后自动隐藏悬浮条与光标的时间、悬浮条距底边距离、顶部进度条高度
READING_IDLE_MS = 2200
READING_BAR_MARGIN = 22
READING_BAR_ANIM_MS = 190            # 悬浮条滑出 / 滑回的动画时长
READING_BAR_SLIDE_OUT = 14           # 滑出隐藏时多滑出窗口底边的距离（圆角 / 边框完全出屏）
READING_WAKE_DISTANCE_PX = 80.0      # 悬浮条隐藏后鼠标需移动超过该距离才重新唤醒（防轻微游动误触发）
READING_SCROLL_SWITCH_PX = 18.0      # 反向滚动累计超过该位移才切换悬浮条状态（防触控板惯性抖动）
READING_PROGRESS_HEIGHT = 3
READING_HINT_MS = 3600
READING_TOGGLE_GUARD_S = 0.35
READING_HINT_TEXT = (
    "仅阅读模式 · Esc 或 F11 退出 · 按住拖动平移 · 滚轮或双指滑动翻页 · "
    "捏合或 Ctrl+滚轮缩放 · 空格翻屏"
)
EDITABLE_TOOLS = ("select", "text", "edit_text", "highlight", "ink", "shape", "smart_pen", "image", "note")


class MainWindow(QMainWindow):
    """PDF 编辑器主窗口。"""

    def __init__(self) -> None:
        super().__init__()
        # 多标签文档：当前文档统一通过 self.document 属性访问（兼容全部既有代码）
        self._documents: list[PdfDocument] = [PdfDocument()]
        self._doc_index: int = 0
        self._doc_states: list[dict] = [{}]
        self._tab_syncing: bool = False
        self._settings = QSettings(APP_ORG, APP_NAME)
        self._recent: list[str] = self._load_recent()

        self._zoom: float = 1.0
        self._current_page: int = 0
        self._tool: str = "select"
        self._last_dir: str = str(self._settings.value("last_dir", "") or "")
        self._syncing: bool = False

        # 查找状态
        self._search_term: str = ""
        self._search_hits: list[SearchHit] = []
        self._search_index: int = -1

        # 选择工具：当前选中的可移动对象（内容流文字/图片 + 本软件批注）
        self._selected_objects: list[overlays.MovableObject] = []
        # 是否正处于“拖动对象”的实时编辑过程中
        self._live_drag_active: bool = False
        self._live_drag_changed: bool = False
        # 拖动吸附：按“起始位置 + 累计位移”计算吸附（绝对），保证拖出再拖回能精确回到原位
        self._drag_start_objects: list[overlays.MovableObject] = []
        self._drag_total_dx: float = 0.0
        self._drag_total_dy: float = 0.0
        self._drag_applied_dx: float = 0.0
        self._drag_applied_dy: float = 0.0
        # 拖动原有文字 / 图片：开始时先在原地转成 overlay 对象（记录转换前的选区用于
        # 取消 / 拖回原位时还原，且整次手势只占一步撤销）
        self._drag_origin_objects: list[overlays.MovableObject] = []
        self._drag_adopted_source: bool = False
        # 拖角缩放状态：一次手势只占一步撤销；拖回起始尺寸 / Esc 恢复原字节
        self._live_resize_active: bool = False
        self._live_resize_changed: bool = False
        self._resize_start_object: overlays.MovableObject | None = None
        self._resize_origin_target: overlays.MovableObject | None = None
        self._resize_origin_objects: list[overlays.MovableObject] = []
        self._resize_start_rect: tuple[float, float, float, float] | None = None
        self._resize_corner: str = "se"
        self._resize_total_dx: float = 0.0
        self._resize_total_dy: float = 0.0
        self._resize_adopted_source: bool = False
        # 拖动吸附阈值（pt）
        self._snap_threshold: float = overlays.SNAP_THRESHOLD

        # 仅阅读模式状态：是否处于阅读模式、退出前状态快照、是否由本模式切入全屏、阅读配色
        self._reading_mode: bool = False
        self._reading_fs_applied: bool = False
        self._reading_prev: dict = {}
        self._reading_fit_mode: str | None = None   # 阅读模式下的自适应缩放：width / page / None
        self._reading_toggle_guard: float = 0.0     # 防止按住 F11 自动重复导致刚退出又进入
        self._reading_theme: str = self._load_reading_theme()

        self._tool_actions: dict[str, QAction] = {}
        self._doc_actions: list[QAction] = []

        self.resize(DEFAULT_WIDTH, DEFAULT_HEIGHT)
        self.setMinimumSize(1024, 640)
        self.setWindowTitle(APP_NAME)
        self.setAcceptDrops(True)

        self._build_ui()
        self._build_actions()
        self._build_menus()
        self._build_toolbar()
        self._build_status_bar()
        self._connect_signals()
        self._rebuild_recent_views()
        self._update_ui_state()
        self._show_welcome()

    @property
    def document(self) -> PdfDocument:
        """当前标签页的文档（多标签；无任何打开文档时返回一个未打开的占位文档）。"""
        if not self._documents:
            self._documents = [PdfDocument()]
            self._doc_states = [{}]
            self._doc_index = 0
        if self._doc_index < 0 or self._doc_index >= len(self._documents):
            self._doc_index = max(0, len(self._documents) - 1)
        return self._documents[self._doc_index]

    # ==================================================================
    # 界面搭建
    # ==================================================================
    def _build_ui(self) -> None:
        """搭建主区域：缩略图 | 页面视图/欢迎页 | 工具选项+批注。"""
        self._thumbnails = ThumbnailPanel()

        self._page_view = PageView()
        self._welcome = self._build_welcome()
        self._center = QStackedWidget()
        self._center.addWidget(self._welcome)
        self._center.addWidget(self._page_view)

        # 多文档标签栏（放在中间视图上方：不改动 _splitter 的三栏结构）
        self._tab_bar = QTabBar()
        self._tab_bar.setExpanding(False)
        self._tab_bar.setTabsClosable(True)
        self._tab_bar.setMovable(False)
        self._tab_bar.setDrawBase(True)
        self._tab_bar.setElideMode(Qt.ElideRight)
        self._tab_bar.setUsesScrollButtons(True)
        self._tab_bar.setMinimumHeight(28)
        self._tab_bar.setToolTip("多标签：可同时打开多个 PDF，点击标签切换，点 × 关闭")
        self._tab_bar.currentChanged.connect(self._on_tab_changed)
        self._tab_bar.tabCloseRequested.connect(self._on_tab_close_requested)
        self._tab_bar.hide()
        self._center_wrap = QWidget()
        center_layout = QVBoxLayout(self._center_wrap)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(0)
        center_layout.addWidget(self._tab_bar)
        center_layout.addWidget(self._center, 1)
        self._note_popup = NotePopup(self._center_wrap)

        self._tools = ToolOptionsPanel()
        self._layers = LayerPanel()
        self._properties = PropertyPanel()
        self._annotations = AnnotationPanel()

        lower_tabs = QTabWidget()
        lower_tabs.addTab(self._layers, "对象图层")
        lower_tabs.addTab(self._properties, "属性")
        lower_tabs.addTab(self._annotations, "批注")

        right_panel = QSplitter(Qt.Vertical)
        right_panel.addWidget(self._tools)
        right_panel.addWidget(lower_tabs)
        right_panel.setStretchFactor(0, 3)
        right_panel.setStretchFactor(1, 2)
        right_panel.setSizes([480, 420])
        right_panel.setChildrenCollapsible(False)
        self._right_panel = right_panel

        self._splitter = QSplitter(Qt.Horizontal)
        self._splitter.addWidget(self._thumbnails)
        self._splitter.addWidget(self._center_wrap)
        self._splitter.addWidget(right_panel)
        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setStretchFactor(2, 0)
        self._splitter.setSizes([220, 840, 300])
        self._splitter.setChildrenCollapsible(False)
        for index in range(self._splitter.count()):
            self._splitter.handle(index).setCursor(Qt.SplitHCursor)

        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._splitter)
        self.setCentralWidget(container)
        self._build_reading_chrome()

    def _build_reading_chrome(self) -> None:
        """创建仅阅读模式的悬浮控件（底部控制条 / 顶部进度条 / 进入提示）。"""
        self._reading_bar = reading.ReadingBar(self)
        self._reading_progress = reading.ReadingProgress(self)
        self._reading_hint = reading.ReadingHint(self)
        for widget in (self._reading_bar, self._reading_progress, self._reading_hint):
            widget.hide()
        self._reading_idle_timer = QTimer(self)
        self._reading_idle_timer.setSingleShot(True)
        self._reading_idle_timer.timeout.connect(self._on_reading_idle)
        # 悬浮条滑出 / 滑回动画：slide=1 完全显示，slide=0 完全滑出窗口底边
        self._reading_bar_slide: float = 1.0
        self._reading_bar_target_visible: bool = False
        self._reading_bar_anim = QVariantAnimation(self)
        self._reading_bar_anim.setDuration(READING_BAR_ANIM_MS)
        self._reading_bar_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._reading_bar_anim.valueChanged.connect(self._on_reading_bar_slide_changed)
        self._reading_bar_anim.finished.connect(self._on_reading_bar_slide_finished)
        # 滚动方向状态：+1 向下阅读（悬浮条隐退）/ -1 向上返回（悬浮条滑回）
        self._reading_scroll_last_dir: int = 0
        self._reading_scroll_opposite: float = 0.0
        # 悬浮条隐藏后的鼠标唤醒基准位置：移动距离超过阈值才重新升起悬浮条
        self._reading_move_anchor: QPointF | None = None

    def _build_welcome(self) -> QWidget:
        """空状态欢迎页：应用名、打开按钮、拖拽与快捷键提示、最近文件。"""
        page = QWidget()
        page.setObjectName("welcomePage")
        page.setStyleSheet(f"#welcomePage {{ background: {theme.BG_CANVAS}; }}")
        outer = QVBoxLayout(page)
        outer.setContentsMargins(40, 40, 40, 40)
        outer.addStretch(1)

        card = QFrame()
        card.setObjectName("welcomeCard")
        card.setMaximumWidth(620)
        card.setMinimumWidth(520)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(40, 34, 40, 34)
        card_layout.setSpacing(14)

        title = QLabel(APP_NAME)
        title.setObjectName("welcomeTitle")
        title.setAlignment(Qt.AlignCenter)
        subtitle = QLabel("免费 · 离线 · 无 VIP 限制的 Windows PDF 基础编辑器")
        subtitle.setObjectName("welcomeSubtitle")
        subtitle.setAlignment(Qt.AlignCenter)

        brand = QLabel(APP_BRAND_LINE)
        brand.setObjectName("welcomeBrand")
        brand.setAlignment(Qt.AlignCenter)
        brand.setToolTip(f"作者：{APP_AUTHOR}")

        open_button = QPushButton("打开 PDF 文件")
        open_button.setObjectName("primaryButton")
        open_button.setMinimumHeight(38)
        open_button.setCursor(Qt.PointingHandCursor)
        open_button.setToolTip("打开一个 PDF 文件（快捷键 Ctrl+O）")
        open_button.clicked.connect(self.open_file_dialog)

        drag_hint = QLabel("也可以把 PDF 或 DOCX 文件直接拖拽到本窗口中打开（DOCX 自动转为 PDF）")
        drag_hint.setObjectName("welcomeSubtitle")
        drag_hint.setAlignment(Qt.AlignCenter)

        shortcut_hint = QLabel(
            "快捷键：Ctrl+O 打开　Ctrl+S 保存　Ctrl+Z 撤销　Ctrl+Y 重做<br/>"
            "Ctrl+F 查找　Ctrl+滚轮 缩放　Ctrl+0 适应页面　Ctrl+1 适应宽度　Esc 取消当前工具<br/>"
            "F11 仅阅读模式（全屏沉浸阅读，Esc 或 F11 退出）"
        )
        shortcut_hint.setObjectName("welcomeHint")
        shortcut_hint.setAlignment(Qt.AlignCenter)
        shortcut_hint.setTextFormat(Qt.RichText)

        card_layout.addWidget(title)
        card_layout.addWidget(subtitle)
        card_layout.addWidget(brand, 0, Qt.AlignHCenter)
        card_layout.addSpacing(6)
        card_layout.addWidget(open_button)
        card_layout.addWidget(drag_hint)
        card_layout.addSpacing(4)
        card_layout.addWidget(shortcut_hint)

        self._welcome_recent_title = QLabel("最近打开")
        self._welcome_recent_title.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-weight: 600;")
        self._welcome_recent = QListWidget()
        self._welcome_recent.setMaximumHeight(160)
        self._welcome_recent.itemClicked.connect(self._on_welcome_recent_clicked)
        card_layout.addWidget(self._welcome_recent_title)
        card_layout.addWidget(self._welcome_recent)

        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(card)
        row.addStretch(1)
        outer.addLayout(row)
        footer = QLabel(f"{APP_BRAND_LINE} · 作者：{APP_AUTHOR} · {APP_NAME} v{APP_VERSION}")
        footer.setObjectName("welcomeFooter")
        footer.setAlignment(Qt.AlignCenter)
        outer.addSpacing(10)
        outer.addWidget(footer, 0, Qt.AlignHCenter)
        outer.addStretch(1)
        return page

    def _make_action(self, text: str, icon_name: str | None = None, shortcut: str | None = None,
                     tip: str | None = None, checkable: bool = False, handler=None,
                     register: bool = True, icon_text: str | None = None) -> QAction:
        """创建一个 QAction 并绑定图标、快捷键、提示与回调。

        Args:
            text: 菜单中显示的完整文字。
            icon_text: 工具栏中使用的短文字（不传则与 ``text`` 相同）。
        """
        action = QAction(text, self)
        if icon_name:
            action.setIcon(icons.get_icon(icon_name))
        if icon_text:
            action.setIconText(icon_text)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        action.setToolTip(tip or text)
        action.setStatusTip(tip or text)
        action.setCheckable(checkable)
        if handler is not None:
            action.triggered.connect(lambda _checked=False, h=handler: h())
        if register:
            self._doc_actions.append(action)
        return action

    def _build_actions(self) -> None:
        """创建全部菜单 / 工具栏动作。"""
        self.act_new = self._make_action("新建空白文档", "new", "Ctrl+N", "新建一个只含空白页的 PDF 文档",
                                         handler=self.new_document, register=False)
        self.act_open = self._make_action("打开…", "open", "Ctrl+O", "打开 PDF 文件（Ctrl+O）", handler=self.open_file_dialog, register=False)
        self.act_close_tab = self._make_action("关闭当前标签页", None, "Ctrl+W", "关闭当前标签页（Ctrl+W）",
                                               handler=self.close_current_tab, register=False)
        self.act_save = self._make_action("保存", "save", "Ctrl+S", "保存到当前文件（Ctrl+S）", handler=self.save)
        self.act_save_as = self._make_action("另存为…", "save_as", "Ctrl+Shift+S", "另存为新文件（Ctrl+Shift+S）", handler=self.save_as, icon_text="另存")
        self.act_export = self._make_action("导出为图片…", "export", None, "把页面导出为 PNG/JPG 图片", handler=self.export_images, icon_text="导图")
        self.act_compress = self._make_action("压缩 PDF…", "compress", None, "清理无用对象并压缩，另存为新文件", handler=self.compress_pdf, icon_text="压缩")
        self.act_props = self._make_action("文档属性", "properties", None, "查看页数、大小、标题、PDF 版本等信息", handler=self.show_properties, icon_text="属性")
        self.act_exit = self._make_action("退出", None, "Ctrl+Q", "退出程序", handler=self.close, register=False)

        self.act_undo = self._make_action("撤销", "undo", "Ctrl+Z", "撤销上一步操作（Ctrl+Z）", handler=self.undo, register=False)
        self.act_redo = self._make_action("重做", "redo", "Ctrl+Y", "重做被撤销的操作（Ctrl+Y / Ctrl+Shift+Z）", handler=self.redo, register=False)
        self.act_redo.setShortcuts([QKeySequence("Ctrl+Y"), QKeySequence("Ctrl+Shift+Z")])

        # 工具（互斥）
        self._tool_group = QActionGroup(self)
        self._tool_group.setExclusive(True)
        tool_defs = [
            ("select", "选择", "select",
             "选择/浏览模式：点击选中对象、按住拖动移动、空白处拖出选框多选、Delete 删除（Esc）"),
            ("text", "文字", "text", "文字工具：在页面上点击或拖拽后输入文字"),
            ("highlight", "高亮", "highlight", "高亮工具：拖动选择文字区域添加高亮"),
            ("ink", "画笔", "ink", "画笔工具：按住拖动绘制手绘墨迹"),
            ("shape", "形状", "shape", "形状工具：拖动绘制矩形/椭圆/直线/箭头"),
            ("smart_pen", "智能笔", "smart_pen", "智能笔（文具）：随手画，自动修正为标准直线 / 圆 / 矩形 / 箭头"),
            ("image", "图片", "image", "图片工具：点击或拖拽放置图片 / 电子签名"),
            ("note", "便签", "note", "便签工具：在页面上点击放置便签批注"),
            ("edit_text", "改文字", "edit_text", "编辑原有文字：点击页面上的文字行进行修改"),
        ]
        for key, text, icon_name, tip in tool_defs:
            action = self._make_action(text, icon_name, None, tip, checkable=True,
                                       handler=lambda k=key: self._set_tool(k), register=False)
            self._tool_group.addAction(action)
            self._tool_actions[key] = action
        self._tool_actions["select"].setChecked(True)

        self.act_watermark = self._make_action("水印", "watermark", None, "文字 / 图片水印设置", checkable=True,
                                               handler=lambda: self._set_tool("watermark"), register=False)
        self.act_search = self._make_action("查找", "search", "Ctrl+F", "查找文字（Ctrl+F）", handler=self.focus_search, register=False)
        self.act_highlight_hits = self._make_action("高亮全部查找结果", "highlight", None, "为当前所有查找命中一键添加高亮", handler=self.highlight_search_results)

        self.act_rotate_left = self._make_action("向左旋转 90°", "rotate_left", None, "把选中页（或当前页）左旋 90°", handler=lambda: self.rotate_pages(-90), icon_text="左旋")
        self.act_rotate_right = self._make_action("向右旋转 90°", "rotate_right", None, "把选中页（或当前页）右旋 90°", handler=lambda: self.rotate_pages(90), icon_text="右旋")
        self.act_delete_page = self._make_action("删除页面", "delete", None, "删除选中页（至少保留 1 页）", handler=self.delete_pages, icon_text="删除")
        self.act_move_up = self._make_action("页面上移", "move_up", None, "把选中页整体上移一页", handler=lambda: self.move_pages(-1), icon_text="上移")
        self.act_move_down = self._make_action("页面下移", "move_down", None, "把选中页整体下移一页", handler=lambda: self.move_pages(1), icon_text="下移")
        self.act_duplicate = self._make_action("复制页面", "duplicate", None, "复制选中页（副本紧跟原页之后）", handler=self.duplicate_pages, icon_text="复制")
        self.act_extract = self._make_action("提取选中页…", "extract", None, "把选中页另存为新的 PDF", handler=self.extract_selected, icon_text="提取")
        self.act_split = self._make_action("拆分 PDF…", "split", None, "按页码范围或每 N 页拆分为多个文件", handler=self.split_pdf, icon_text="拆分")
        self.act_merge = self._make_action("合并 / 插入 PDF…", "merge", None, "把其它 PDF 追加到末尾或插入到指定位置", handler=self.merge_pdf, icon_text="合并")
        self.act_select_all_pages = self._make_action("全选页面", None, "Ctrl+A", "选中缩略图中的所有页面", handler=self._thumbnails.select_all, register=False)

        self.act_zoom_in = self._make_action("放大", "zoom_in", "Ctrl+=", "放大（Ctrl+= 或 Ctrl+滚轮）", handler=self.zoom_in, register=False)
        self.act_zoom_out = self._make_action("缩小", "zoom_out", "Ctrl+-", "缩小（Ctrl+- 或 Ctrl+滚轮）", handler=self.zoom_out, register=False)
        self.act_fit_width = self._make_action("适应宽度", "fit_width", "Ctrl+1", "缩放到页面宽度与窗口匹配", handler=self.fit_width, register=False, icon_text="适宽")
        self.act_fit_page = self._make_action("适应页面", "fit_page", "Ctrl+0", "整页显示（完整适应窗口）", handler=self.fit_page, register=False, icon_text="适页")
        self.act_actual_size = self._make_action("实际大小", "actual_size", "Ctrl+2", "按 100% 显示", handler=self.actual_size, register=False, icon_text="实大")
        self.act_reading = self._make_action(
            "仅阅读模式", "read", "F11",
            "仅阅读模式：全屏沉浸阅读，隐藏全部面板，只读防误触（F11 / Esc 退出）",
            checkable=True, handler=self.toggle_reading_mode, icon_text="阅读",
        )
        self.act_toggle_thumbs = self._make_action("显示缩略图", "thumbs", "F4", "显示 / 隐藏左侧缩略图面板", checkable=True,
                                                  handler=self.toggle_thumbnails, register=False, icon_text="缩略图")
        self.act_toggle_thumbs.setChecked(True)
        self.act_prev_page = self._make_action("上一页", "move_up", "PgUp", "上一页", handler=lambda: self.goto_page(self._current_page - 1), register=False)
        self.act_next_page = self._make_action("下一页", "move_down", "PgDown", "下一页", handler=lambda: self.goto_page(self._current_page + 1), register=False)

        self.act_shortcuts = self._make_action("快捷键…", None, "F1", "查看快捷键", handler=self.show_shortcuts, register=False)
        self.act_about = self._make_action("关于…", None, None, f"关于本软件（{APP_BRAND_LINE}）", handler=self.show_about, register=False)

        # 默认禁用（没有文档时）
        for action in self._doc_actions:
            action.setEnabled(False)
        self.act_toggle_thumbs.setEnabled(True)

    def _build_menus(self) -> None:
        """构建菜单栏。"""
        bar = self.menuBar()

        file_menu = bar.addMenu("文件(&F)")
        file_menu.addAction(self.act_new)
        file_menu.addAction(self.act_open)
        file_menu.addAction(self.act_close_tab)
        self._recent_menu = file_menu.addMenu("最近打开")
        file_menu.addSeparator()
        file_menu.addAction(self.act_save)
        file_menu.addAction(self.act_save_as)
        file_menu.addSeparator()
        file_menu.addAction(self.act_export)
        file_menu.addAction(self.act_compress)
        file_menu.addSeparator()
        file_menu.addAction(self.act_props)
        file_menu.addSeparator()
        file_menu.addAction(self.act_exit)

        edit_menu = bar.addMenu("编辑(&E)")
        edit_menu.addAction(self.act_undo)
        edit_menu.addAction(self.act_redo)
        edit_menu.addSeparator()
        for key in ("select", "text", "edit_text", "highlight", "ink", "shape", "smart_pen", "image", "note"):
            edit_menu.addAction(self._tool_actions[key])
        edit_menu.addSeparator()
        edit_menu.addAction(self.act_search)
        edit_menu.addAction(self.act_highlight_hits)
        edit_menu.addSeparator()
        edit_menu.addAction(self.act_watermark)

        page_menu = bar.addMenu("页面(&P)")
        page_menu.addAction(self.act_rotate_left)
        page_menu.addAction(self.act_rotate_right)
        page_menu.addSeparator()
        page_menu.addAction(self.act_move_up)
        page_menu.addAction(self.act_move_down)
        page_menu.addAction(self.act_duplicate)
        page_menu.addAction(self.act_delete_page)
        page_menu.addSeparator()
        page_menu.addAction(self.act_extract)
        page_menu.addAction(self.act_split)
        page_menu.addAction(self.act_merge)
        page_menu.addSeparator()
        page_menu.addAction(self.act_select_all_pages)

        view_menu = bar.addMenu("视图(&V)")
        view_menu.addAction(self.act_reading)
        view_menu.addSeparator()
        view_menu.addAction(self.act_zoom_in)
        view_menu.addAction(self.act_zoom_out)
        view_menu.addSeparator()
        view_menu.addAction(self.act_fit_width)
        view_menu.addAction(self.act_fit_page)
        view_menu.addAction(self.act_actual_size)
        view_menu.addSeparator()
        view_menu.addAction(self.act_prev_page)
        view_menu.addAction(self.act_next_page)
        view_menu.addSeparator()
        view_menu.addAction(self.act_toggle_thumbs)

        help_menu = bar.addMenu("帮助(&H)")
        brand_action = help_menu.addAction(APP_BRAND_LINE)
        brand_action.setEnabled(False)
        help_menu.addSeparator()
        help_menu.addAction(self.act_shortcuts)
        help_menu.addAction(self.act_about)

    def _create_toolbar(self, name: str) -> QToolBar:
        """创建一个统一样式的工具栏行。"""
        toolbar = QToolBar(name)
        toolbar.setMovable(False)
        toolbar.setFloatable(False)
        toolbar.setIconSize(QSize(20, 20))
        toolbar.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        return toolbar

    def _build_toolbar(self) -> None:
        """构建两行工具栏：第一行文件/编辑/页面，第二行工具/导出页面/视图。"""
        primary = self._create_toolbar("文件与编辑")
        for action in (self.act_open, self.act_save, self.act_save_as, self.act_export, self.act_compress):
            primary.addAction(action)
        primary.addSeparator()
        for action in (self.act_undo, self.act_redo):
            primary.addAction(action)
        primary.addSeparator()
        for action in (self.act_rotate_left, self.act_rotate_right, self.act_move_up, self.act_move_down,
                       self.act_duplicate, self.act_delete_page):
            primary.addAction(action)
        primary.addSeparator()
        for action in (self.act_toggle_thumbs, self.act_search):
            primary.addAction(action)

        secondary = self._create_toolbar("工具与视图")
        for key in ("select", "text", "edit_text", "highlight", "ink", "shape", "smart_pen", "image", "note"):
            secondary.addAction(self._tool_actions[key])
        secondary.addAction(self.act_watermark)
        secondary.addSeparator()
        for action in (self.act_extract, self.act_split, self.act_merge):
            secondary.addAction(action)
        secondary.addSeparator()
        for action in (self.act_zoom_out, self.act_zoom_in, self.act_fit_width, self.act_fit_page,
                       self.act_actual_size):
            secondary.addAction(action)
        secondary.addSeparator()
        secondary.addAction(self.act_reading)

        self.addToolBar(Qt.TopToolBarArea, primary)
        self.addToolBarBreak(Qt.TopToolBarArea)
        self.addToolBar(Qt.TopToolBarArea, secondary)
        self._toolbars = [primary, secondary]

    def _build_status_bar(self) -> None:
        """构建状态栏：页码输入 / 总页数 / 缩放比例 / 提示。"""
        bar = QStatusBar()
        self.setStatusBar(bar)

        self._char_count_label = QLabel("总字数 0 · 框选字数 0")
        self._char_count_label.setObjectName("charCountLabel")
        self._char_count_label.setToolTip("左下角字数统计：整篇文档总字数 与 当前选中对象的文字字数")
        bar.addWidget(self._char_count_label)

        bar.addWidget(QLabel("当前页"))
        self._page_spin = QSpinBox()
        self._page_spin.setRange(1, 1)
        self._page_spin.setFixedWidth(64)
        self._page_spin.setAlignment(Qt.AlignCenter)
        self._page_spin.setToolTip("输入页码后回车可跳转")
        self._page_spin.setKeyboardTracking(False)
        self._page_spin.valueChanged.connect(self._on_page_spin_changed)
        bar.addWidget(self._page_spin)
        self._page_total_label = QLabel("/ 共 0 页")
        bar.addWidget(self._page_total_label)

        self._zoom_label = QLabel("缩放 100%")
        self._zoom_label.setMinimumWidth(90)
        self._zoom_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bar.addPermanentWidget(self._zoom_label)

        self._status_label = QLabel("就绪")
        self._status_label.setMinimumWidth(220)
        bar.addPermanentWidget(self._status_label)

        self._brand_label = QLabel(APP_BRAND_LINE)
        self._brand_label.setObjectName("brandLabel")
        self._brand_label.setToolTip(f"{APP_NAME} · 作者：{APP_AUTHOR} · {APP_BRAND_LINE}")
        bar.addPermanentWidget(self._brand_label)

    def _connect_signals(self) -> None:
        """连接各子控件信号。"""
        self._thumbnails.pageClicked.connect(self._on_thumb_clicked)
        self._thumbnails.selectionChanged.connect(self._on_thumb_selection_changed)
        self._thumbnails.pagesReordered.connect(self._on_pages_reordered)

        self._page_view.currentPageChanged.connect(self._on_current_page_changed)
        self._page_view.pageClicked.connect(self._on_canvas_page_clicked)
        self._page_view.zoomRequested.connect(self._on_zoom_requested)
        self._page_view.textRequested.connect(self._on_text_requested)
        self._page_view.highlightRequested.connect(self._on_highlight_requested)
        self._page_view.inkRequested.connect(self._on_ink_requested)
        self._page_view.shapeRequested.connect(self._on_shape_requested)
        self._page_view.imageRequested.connect(self._on_image_requested)
        self._page_view.noteRequested.connect(self._on_note_requested)
        self._page_view.noteClicked.connect(self._on_note_clicked)
        self._page_view.blankDoubleClicked.connect(self._on_blank_double_clicked)
        self._page_view.smartShapeRequested.connect(self._on_smart_shape_requested)
        self._page_view.editTextRequested.connect(self._on_edit_text_requested)
        self._page_view.editSourceTextRequested.connect(self._on_edit_source_text_requested)
        self._page_view.editOverlayTextRequested.connect(self._on_edit_overlay_text_requested)
        self._page_view.cancelRequested.connect(lambda: self._set_tool("select"))
        # 选择工具：对象点选 / 框选 / 拖动 / 缩放 / 删除 / 微调
        self._page_view.objectClicked.connect(self._on_object_clicked)
        self._page_view.selectionCleared.connect(self._on_canvas_selection_cleared)
        self._page_view.rubberBandSelected.connect(self._on_rubber_band_selected)
        self._page_view.objectDragStarted.connect(self._on_object_drag_started)
        self._page_view.objectDragMoved.connect(self._on_object_drag_moved)
        self._page_view.objectDragFinished.connect(self._on_object_drag_finished)
        self._page_view.objectDragCancelled.connect(self._on_object_drag_cancelled)
        self._page_view.objectResizeStarted.connect(self._on_object_resize_started)
        self._page_view.objectResizeMoved.connect(self._on_object_resize_moved)
        self._page_view.objectResizeFinished.connect(self._on_object_resize_finished)
        self._page_view.objectResizeCancelled.connect(self._on_object_resize_cancelled)
        self._page_view.deleteSelectionRequested.connect(self._delete_selected_objects)
        self._page_view.nudgeRequested.connect(self._nudge_selected_objects)

        self._tools.settingsChanged.connect(self._on_tool_settings_changed)
        self._tools.watermarkRequested.connect(self._on_watermark_requested)
        self._tools.searchRequested.connect(self._on_search_requested)
        self._tools.searchNextRequested.connect(self._on_search_next)
        self._tools.searchPrevRequested.connect(self._on_search_prev)
        self._tools.imageChosen.connect(self._on_image_chosen)
        self._tools.alignRequested.connect(self._on_align_requested)
        self._tools.distributeRequested.connect(self._on_distribute_requested)

        self._annotations.jumpRequested.connect(self._on_annotation_jump)
        self._annotations.deleteRequested.connect(self._on_annotation_delete)
        self._note_popup.replySubmitted.connect(self._on_note_reply_submitted)
        self._note_popup.deleteRequested.connect(self._on_note_delete_requested)

        self._layers.objectSelected.connect(self._on_layer_object_selected)
        self._layers.visibilityToggled.connect(self._on_layer_visibility)
        self._layers.lockToggled.connect(self._on_layer_lock)
        self._layers.moveUpRequested.connect(self._on_layer_move_up)
        self._layers.moveDownRequested.connect(self._on_layer_move_down)

        self._properties.applyRequested.connect(self._on_property_apply)

        # 仅阅读模式：画布锚点缩放 / 双击适宽整页 / 底部悬浮条 / 顶部进度条
        self._page_view.zoomAtRequested.connect(self._on_zoom_at_requested)
        self._page_view.doubleClicked.connect(self._on_reading_double_clicked)
        self._page_view.scrollIntent.connect(self._on_reading_scroll_intent)
        self._page_view.verticalScrollBar().valueChanged.connect(self._update_reading_progress)
        bar = self._reading_bar
        bar.prevPageRequested.connect(self._on_reading_prev_page)
        bar.nextPageRequested.connect(self._on_reading_next_page)
        bar.zoomInRequested.connect(self.zoom_in)
        bar.zoomOutRequested.connect(self.zoom_out)
        bar.fitWidthRequested.connect(self.fit_width)
        bar.fitPageRequested.connect(self.fit_page)
        bar.themeChanged.connect(self._on_reading_theme_changed)
        bar.searchSubmitted.connect(self._on_reading_search_submit)
        bar.searchNextRequested.connect(self._on_search_next)
        bar.searchPrevRequested.connect(self._on_search_prev)
        bar.exitRequested.connect(self.exit_reading_mode)
        bar.geometryHintChanged.connect(self._position_reading_chrome)

    # ==================================================================
    # 最近文件
    # ==================================================================
    def _load_recent(self) -> list[str]:
        """从 QSettings 读取最近文件列表。"""
        value = self._settings.value("recent_files", [])
        if isinstance(value, str):
            value = [value]
        if not value:
            return []
        result: list[str] = []
        for item in value:
            text = str(item)
            if text:
                result.append(text)
        return result[:RECENT_LIMIT]

    def _add_recent(self, path: str) -> None:
        """把文件加入最近打开列表并持久化。"""
        absolute = os.path.abspath(path)
        key = os.path.normcase(absolute)
        self._recent = [p for p in self._recent if os.path.normcase(p) != key]
        self._recent.insert(0, absolute)
        self._recent = self._recent[:RECENT_LIMIT]
        self._settings.setValue("recent_files", self._recent)
        self._rebuild_recent_views()

    def _existing_recent(self) -> list[str]:
        """返回仍存在于磁盘上的最近文件（不存在的自动忽略）。"""
        return [p for p in self._recent if os.path.isfile(p)]

    @staticmethod
    def _shorten_path(path: str) -> str:
        """把长路径缩短为 “文件名 — 上一级/上两级目录” 形式。"""
        folder = os.path.dirname(path)
        parts = [part for part in folder.replace("\\", "/").split("/") if part]
        tail = "/".join(parts[-2:]) if parts else ""
        return f"{os.path.basename(path)}　—　{tail}"

    def _rebuild_recent_views(self) -> None:
        """刷新“最近打开”菜单与欢迎页列表。"""
        existing = self._existing_recent()
        self._recent_menu.clear()
        if not existing:
            empty = QAction("（暂无最近文件）", self)
            empty.setEnabled(False)
            self._recent_menu.addAction(empty)
        else:
            for path in existing:
                action = QAction(self._shorten_path(path), self)
                action.setToolTip(path)
                action.triggered.connect(
                    lambda _checked=False, p=path: self.open_path(
                        p, new_tab=self.document.is_open
                    )
                )
                self._recent_menu.addAction(action)

        self._welcome_recent.clear()
        for path in existing:
            item = QListWidgetItem(self._shorten_path(path))
            item.setData(Qt.UserRole, path)
            item.setToolTip(path)
            self._welcome_recent.addItem(item)
        has_recent = bool(existing)
        self._welcome_recent_title.setVisible(has_recent)
        self._welcome_recent.setVisible(has_recent)

    def _on_welcome_recent_clicked(self, item: QListWidgetItem) -> None:
        """点击欢迎页最近文件条目。"""
        path = item.data(Qt.UserRole)
        if path:
            self.open_path(str(path), new_tab=self.document.is_open)

    # ==================================================================
    # 多文档标签页
    # ==================================================================
    def _save_tab_state(self) -> None:
        """保存当前文档标签页的视图状态（页码 / 缩放 / 选区 / 查找）。"""
        if not hasattr(self, "_doc_states"):
            return
        while len(self._doc_states) < len(self._documents):
            self._doc_states.append({})
        idx = self._doc_index
        if 0 <= idx < len(self._doc_states):
            self._doc_states[idx] = {
                "page": int(self._current_page),
                "zoom": float(self._zoom),
                "selected": list(self._selected_objects),
                "search_term": str(self._search_term),
            }

    def _sync_tab_bar(self) -> None:
        """按当前打开的文档重建标签栏（标题 / 当前标签 / 显隐）。"""
        if not hasattr(self, "_tab_bar"):
            return
        self._tab_syncing = True
        try:
            self._tab_bar.blockSignals(True)
            while self._tab_bar.count() > 0:
                self._tab_bar.removeTab(0)
            for index, doc in enumerate(self._documents):
                if not doc.is_open:
                    continue
                title = doc.file_name + (" *" if doc.is_dirty else "")
                tab = self._tab_bar.addTab(title)
                self._tab_bar.setTabToolTip(tab, getattr(doc, "path", "") or doc.file_name)
                if index == self._doc_index:
                    self._tab_bar.setCurrentIndex(tab)
            self._tab_bar.blockSignals(False)
        finally:
            self._tab_syncing = False
        self._update_tab_bar_visibility()

    def _sync_tab_titles(self) -> None:
        """轻量更新标签文字（文件名 + 未保存星号），不重建标签。"""
        if not hasattr(self, "_tab_bar"):
            return
        self._tab_syncing = True
        try:
            self._tab_bar.blockSignals(True)
            tab = 0
            for index, doc in enumerate(self._documents):
                if not doc.is_open:
                    continue
                if tab < self._tab_bar.count():
                    self._tab_bar.setTabText(tab, doc.file_name + (" *" if doc.is_dirty else ""))
                if index == self._doc_index and tab < self._tab_bar.count():
                    if self._tab_bar.currentIndex() != tab:
                        self._tab_bar.setCurrentIndex(tab)
                tab += 1
            self._tab_bar.blockSignals(False)
        finally:
            self._tab_syncing = False
        self._update_tab_bar_visibility()

    def _update_tab_bar_visibility(self) -> None:
        """标签栏只在有打开的文档且不处于仅阅读模式时显示。"""
        if not hasattr(self, "_tab_bar"):
            return
        has_tabs = any(doc.is_open for doc in getattr(self, "_documents", []))
        self._tab_bar.setVisible(bool(has_tabs and not getattr(self, "_reading_mode", False)))

    def _on_tab_changed(self, index: int) -> None:
        """用户点击标签：切换到对应文档。"""
        if self._tab_syncing or index < 0:
            return
        self._switch_to_doc(index)

    def _on_tab_close_requested(self, index: int) -> None:
        """用户点击标签 ×：确认保存后关闭该标签。"""
        self._close_doc_at(index)

    def _switch_to_doc(self, index: int) -> bool:
        """切换到指定文档标签（保存当前视图状态并恢复目标状态）。"""
        if index < 0 or index >= len(self._documents) or index == self._doc_index:
            return False
        self._save_tab_state()
        self._doc_index = index
        if hasattr(self, "_note_popup") and self._note_popup.isVisible():
            self._note_popup.close_popup()
        doc = self.document
        self._selected_objects = []
        self._reset_search()
        if not doc.is_open:
            self._page_view.set_document(None)
            self._thumbnails.set_document(None)
            self._show_welcome()
            self._update_ui_state()
            self._sync_tab_titles()
            return True
        state = self._doc_states[index] if index < len(self._doc_states) else {}
        self._current_page = max(0, min(int(state.get("page", 0) or 0), max(0, doc.page_count - 1)))
        self._zoom = float(state.get("zoom", 1.0) or 1.0)
        self._enter_document_view(keep_zoom=True)
        selected = state.get("selected") or []
        if selected:
            self._apply_object_selection(list(selected))
            self._refresh_selection_rects()
        self._page_view.goto_page(self._current_page)
        self._set_status(f"已切换到：{doc.file_name}")
        self._sync_tab_titles()
        return True

    def _close_doc_at(self, index: int) -> bool:
        """关闭指定标签页文档（当前未保存修改会先询问保存）。"""
        if index < 0 or index >= len(self._documents):
            return False
        if index != self._doc_index:
            self._switch_to_doc(index)
        if not self._confirm_discard():
            return False
        if hasattr(self, "_note_popup") and self._note_popup.isVisible():
            self._note_popup.close_popup()
        doc = self.document
        try:
            doc.close()
        except Exception:  # noqa: BLE001
            pass
        self._documents.pop(index)
        if index < len(self._doc_states):
            self._doc_states.pop(index)
        self._selected_objects = []
        self._page_view.set_selection_marks([])
        self._reset_search()
        if not self._documents:
            self._documents = [PdfDocument()]
            self._doc_states = [{}]
            self._doc_index = 0
            self._page_view.set_document(None)
            self._thumbnails.set_document(None)
            self._annotations.set_annotations([])
            self._show_welcome()
            self._update_ui_state()
            self._sync_tab_bar()
            return True
        self._doc_index = min(index, len(self._documents) - 1)
        state = self._doc_states[self._doc_index]
        self._current_page = int(state.get("page", 0) or 0)
        self._zoom = float(state.get("zoom", 1.0) or 1.0)
        if self.document.is_open:
            self._enter_document_view(keep_zoom=True)
            self._page_view.goto_page(self._current_page)
        else:
            self._show_welcome()
            self._update_ui_state()
        self._sync_tab_bar()
        self._set_status(f"已关闭标签页，当前：{self.document.file_name}" if self.document.is_open else "请打开一个 PDF 文件")
        return True

    def close_current_tab(self) -> None:
        """关闭当前标签页。"""
        self._close_doc_at(self._doc_index)

    def _open_input_many(self, paths: list[str]) -> None:
        """依次打开多个文件：已有打开的文档时全部新开标签页（多开，不覆盖当前文档）。

        仅当当前没有打开任何文档时，第一个文件才填入占位标签页，其余文件仍各开新标签。
        """
        cleaned = [p for p in paths if p]
        if not cleaned:
            return
        for index, path in enumerate(cleaned):
            if index == 0 and not self.document.is_open:
                self.open_input_file(path, confirm=False)
            else:
                self.open_input_file(path, confirm=False, new_tab=True)

    # ==================================================================
    # 界面状态
    # ==================================================================
    def _show_welcome(self) -> None:
        """显示欢迎页（无文档时）。"""
        self._center.setCurrentWidget(self._welcome)
        if hasattr(self, "_note_popup") and self._note_popup.isVisible():
            self._note_popup.close_popup()

    def _update_ui_state(self) -> None:
        """根据文档状态刷新标题、按钮可用性与状态栏。"""
        opened = self.document.is_open
        for action in self._doc_actions:
            action.setEnabled(opened)
        self.act_undo.setEnabled(self.document.can_undo)
        self.act_redo.setEnabled(self.document.can_redo)
        self.act_select_all_pages.setEnabled(opened)

        if opened:
            dirty_mark = "* " if self.document.is_dirty else ""
            self.setWindowTitle(f"{dirty_mark}{self.document.file_name} — {APP_NAME}")
            count = self.document.page_count
            self._syncing = True
            self._page_spin.setRange(1, max(1, count))
            self._page_spin.setValue(min(max(1, self._current_page + 1), count))
            self._syncing = False
            self._page_total_label.setText(f"/ 共 {count} 页")
        else:
            self.setWindowTitle(APP_NAME)
            self._page_spin.setRange(1, 1)
            self._page_total_label.setText("/ 共 0 页")
        self._sync_tab_titles()
        self._zoom_label.setText(f"缩放 {int(round(self._zoom * 100))}%")
        self._update_reading_bar()
        # 有文档时不在此处覆盖状态栏：各操作处理器会写入“已旋转 / 已删除 / 已添加水印”等
        # 反馈，随后调用 _after_document_changed() → _update_ui_state() 不能把它冲掉。
        if not opened:
            self._update_char_count()
            self._set_status("请打开一个 PDF 文件")

    def _set_status(self, text: str) -> None:
        """设置状态栏提示文字。"""
        self._status_label.setText(text)

    def _after_document_changed(self, keep_zoom: bool = True) -> None:
        """文档内容变化后的统一刷新。"""
        count = self.document.page_count
        if count <= 0:
            self.document.close()
            self._selected_objects = []
            self._page_view.set_selection_marks([])
            if hasattr(self, "_note_popup") and self._note_popup.isVisible():
                self._note_popup.close_popup()
            if len(self._documents) > 1:
                self._documents.pop(self._doc_index)
                if self._doc_index < len(self._doc_states):
                    self._doc_states.pop(self._doc_index)
                self._doc_index = min(self._doc_index, len(self._documents) - 1)
                state = self._doc_states[self._doc_index] if self._doc_index < len(self._doc_states) else {}
                self._current_page = int(state.get("page", 0) or 0)
                self._zoom = float(state.get("zoom", 1.0) or 1.0)
                self._reset_search()
                if self.document.is_open:
                    self._enter_document_view(keep_zoom=True)
                    self._page_view.goto_page(self._current_page)
                else:
                    self._show_welcome()
                    self._update_ui_state()
                self._sync_tab_bar()
                return
            self._thumbnails.set_document(None)
            self._annotations.set_annotations([])
            self._page_view.set_document(None)
            self._show_welcome()
            self._update_ui_state()
            self._sync_tab_bar()
            return
        if self._current_page >= count:
            self._current_page = count - 1
        self._page_view.refresh()
        self._thumbnails.refresh()
        self._thumbnails.set_current_page(self._current_page)
        # 刷新后保留仍然存在的多选（如旋转 / 水印 / 批注编辑后多选不应该丢失）
        selected = [p for p in self._thumbnails.selected_pages() if 0 <= p < count]
        if selected != self._thumbnails.selected_pages():
            self._thumbnails.select_pages(selected)
        self._page_view.set_selected_pages(selected)
        self._refresh_annotations()
        # 文档变化后（旋转 / 撤销 / 删除 / 页重排…）重新对齐选中对象，找不到的自动剔除
        self._refresh_selection_rects()
        self._refresh_layers()
        self._layers.set_selected_keys([obj.key for obj in self._selected_objects])
        self._refresh_properties()
        self._update_char_count()
        self._refresh_note_popup()
        if self._search_term and self._search_hits:
            self._run_search(self._search_term, advance=False)
        else:
            self._page_view.set_search_highlights({}, None)
        self._update_ui_state()

    def _refresh_annotations(self) -> None:
        """刷新批注面板列表。"""
        if not self.document.is_open:
            self._annotations.set_annotations([])
            return
        try:
            items: list[AnnotationInfo] = annotations.list_annotations(self.document.doc)
        except Exception:  # noqa: BLE001 - 读取批注失败不影响主流程
            items = []
        self._annotations.set_annotations(items)

    def _refresh_layers(self) -> None:
        """刷新对象图层面板（当前页对象）。"""
        if not self.document.is_open:
            self._layers.set_objects([])
            return
        try:
            objects = overlays.list_movable_objects(self.document.doc, self._current_page)
        except Exception:  # noqa: BLE001
            objects = []
        self._layers.set_objects(objects)

    def _refresh_properties(self) -> None:
        """按当前选中对象刷新属性面板。"""
        try:
            raw_doc = self.document.doc if self.document.is_open else None
        except Exception:  # noqa: BLE001
            raw_doc = None
        self._properties.set_document(raw_doc)
        self._properties.set_selection(self._selected_objects)

    def _update_char_count(self) -> None:
        """更新左下角字数统计。"""
        if not self.document.is_open:
            self._char_count_label.setText("总字数 0 · 框选字数 0")
            return
        try:
            total = overlays.count_chars(self.document.doc)
            selected = overlays.count_object_chars(self.document.doc, self._selected_objects)
        except Exception:  # noqa: BLE001
            total, selected = 0, 0
        self._char_count_label.setText(f"总字数 {total} · 框选字数 {selected}")

    # ==================================================================
    # 打开 / 关闭 / 保存
    # ==================================================================
    def _confirm_discard(self) -> bool:
        """关闭当前文档前确认是否保存。"""
        if not self.document.is_open or not self.document.is_dirty:
            return True
        choice = dialogs.ask_save_changes(self, self.document.file_name)
        if choice == "save":
            return self.save()
        return choice == "discard"

    def open_file_dialog(self) -> None:
        """弹出文件对话框打开 PDF 或 DOCX（支持多选；已有打开的文档时每个文件都新开标签页）。"""
        start_dir = self._last_dir or os.path.expanduser("~")
        file_filter = (
            "PDF 或 DOCX 文件 (*.pdf *.docx);;PDF 文件 (*.pdf);;Word 文档 (*.docx);;所有文件 (*.*)"
        )
        get_names = getattr(QFileDialog, "getOpenFileNames", None)
        paths: list[str] = []
        if callable(get_names):
            chosen, _filter = get_names(self, "打开 PDF / DOCX 文件", start_dir, file_filter)
            if isinstance(chosen, str):
                paths = [chosen] if chosen else []
            else:
                paths = [p for p in (chosen or []) if p]
        else:
            path, _filter = QFileDialog.getOpenFileName(
                self, "打开 PDF / DOCX 文件", start_dir, file_filter
            )
            paths = [path] if path else []
        if not paths:
            return
        self._open_input_many(paths)

    def new_document(self) -> None:
        """新建空白文档（已有打开的文档时在新标签页中新建）。"""
        added_tab = False
        if self.document.is_open:
            self._save_tab_state()
            self._documents.append(PdfDocument())
            self._doc_states.append({})
            self._doc_index = len(self._documents) - 1
            added_tab = True
        try:
            self.document.new_blank()
        except Exception as exc:  # noqa: BLE001
            if added_tab:
                self._documents.pop()
                self._doc_states.pop()
                self._doc_index = min(self._doc_index, len(self._documents) - 1)
            dialogs.error(self, "新建失败", f"无法新建文档：\n{exc}")
            return
        self._reset_search()
        self._current_page = 0
        self._zoom = 1.0
        self._enter_document_view()
        self._sync_tab_bar()
        self._set_status("已新建空白文档（Ctrl+S 可保存）")

    def _enter_document_view(self, *, keep_zoom: bool = False) -> None:
        """切换到文档视图并初始化各面板（keep_zoom=True 时保留 self._zoom 用于标签切换）。"""
        self._center.setCurrentWidget(self._page_view)
        self._selected_objects = []
        self._page_view.set_selection_marks([])
        self._page_view.set_document(self.document)
        self._thumbnails.set_document(self.document, self._current_page)
        self._page_view.set_current_page(self._current_page)
        if not keep_zoom:
            self._zoom = self._compute_reading_fit_width() if self._reading_mode else self._compute_fit_width()
            self._page_view.set_zoom(self._zoom)
        else:
            self._page_view.set_zoom(self._zoom)
        if self._reading_mode:
            self._reading_fit_mode = "width"
        self._page_view.set_tool(self._canvas_tool(self._tool))
        self._set_tool(self._tool)
        self._refresh_annotations()
        self._refresh_layers()
        self._refresh_properties()
        self._update_char_count()
        self._update_ui_state()
        self._page_view.goto_page(self._current_page)

    def open_path(self, path: str, password: str | None = None, *, confirm: bool = True,
                  new_tab: bool | None = None) -> bool:
        """打开指定路径的 PDF（含密码重试流程）。

        Args:
            path: PDF 路径。
            password: 可选密码（通常不需传，由交互流程收集）。
            confirm: 是否先确认放弃当前未保存修改（上层入口已确认时传 False 避免重复弹窗）。
            new_tab: True 强制在新标签页打开；None / False 替换当前标签页内容（兼容旧行为）。

        Returns:
            是否成功打开。
        """
        if not path:
            return False
        placeholder_open = not self.document.is_open
        if new_tab and not placeholder_open:
            target_doc = PdfDocument()
            target_index = -1
            created_new = True
        else:
            target_doc = self.document
            target_index = self._doc_index
            created_new = False
            if not placeholder_open and confirm and not self._confirm_discard():
                return False
        attempt_password = password
        while True:
            try:
                target_doc.open(path, attempt_password)
                break
            except PdfPasswordRequired:
                dlg = dialogs.PasswordDialog(self, os.path.basename(path))
                if dlg.exec() != QDialog.Accepted:
                    if created_new:
                        target_doc.close()
                    return False
                attempt_password = dlg.password()
            except PdfPasswordError:
                dlg = dialogs.PasswordDialog(self, os.path.basename(path), wrong=True)
                if dlg.exec() != QDialog.Accepted:
                    if created_new:
                        target_doc.close()
                    return False
                attempt_password = dlg.password()
            except PdfError as exc:
                if created_new:
                    target_doc.close()
                dialogs.error(self, "打开失败", str(exc))
                return False
            except Exception as exc:  # noqa: BLE001
                if created_new:
                    target_doc.close()
                dialogs.error(self, "打开失败", f"打开文件时发生意外错误：\n{exc}")
                return False

        self._last_dir = os.path.dirname(os.path.abspath(path))
        self._settings.setValue("last_dir", self._last_dir)
        if created_new:
            self._save_tab_state()
            self._documents.append(target_doc)
            self._doc_states.append({})
            self._doc_index = len(self._documents) - 1
        elif target_index != self._doc_index:
            self._doc_index = target_index
        if hasattr(self, "_note_popup") and self._note_popup.isVisible():
            self._note_popup.close_popup()
        self._reset_search()
        self._current_page = 0
        self._zoom = 1.0
        self._enter_document_view()
        self._sync_tab_bar()
        self._add_recent(path)
        self._set_status(f"已打开：{os.path.basename(path)}（共 {self.document.page_count} 页）")
        return True

    def save(self) -> bool:
        """保存到当前文件；未命名文档转另存为。"""
        if not self.document.is_open:
            return False
        if not self.document.path:
            return self.save_as()
        try:
            written = self.document.save()
        except PdfError as exc:
            dialogs.error(self, "保存失败", str(exc))
            return False
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "保存失败", f"保存时发生意外错误：\n{exc}")
            return False
        self._after_save(written)
        return True

    def save_as(self) -> bool:
        """另存为新的 PDF 文件。"""
        if not self.document.is_open:
            return False
        if self.document.path:
            default = self.document.path
        else:
            default = os.path.join(self._last_dir or os.path.expanduser("~"), self.document.file_name)
        path, _filter = QFileDialog.getSaveFileName(self, "另存为", default, "PDF 文件 (*.pdf)")
        if not path:
            return False
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        try:
            written = self.document.save(path)
        except PdfError as exc:
            dialogs.error(self, "保存失败", str(exc))
            return False
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "保存失败", f"保存时发生意外错误：\n{exc}")
            return False
        self._last_dir = os.path.dirname(written)
        self._settings.setValue("last_dir", self._last_dir)
        self._add_recent(written)
        self._after_save(written)
        return True

    def _after_save(self, path: str) -> None:
        """保存成功后的界面同步。"""
        self._refresh_selection_rects()  # 保存时对象可能被重新编号：重建选区 xref
        self._update_ui_state()
        self._add_recent(path)
        self._set_status(f"已保存：{path}")

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        """退出前逐个确认所有未保存的文档标签。"""
        if self._reading_mode:
            # 先退出仅阅读模式（恢复窗口 / 界面框架 / 全屏），再走保存确认
            self.exit_reading_mode()
        for index, doc in enumerate(list(self._documents)):
            if not doc.is_open or not doc.is_dirty:
                continue
            if index != self._doc_index:
                self._switch_to_doc(index)
            if not self._confirm_discard():
                event.ignore()
                return
        self._settings.setValue("recent_files", self._recent)
        for doc in list(self._documents):
            try:
                doc.close()
            except Exception:  # noqa: BLE001
                pass
        self._documents = [PdfDocument()]
        self._doc_states = [{}]
        self._doc_index = 0
        event.accept()

    # ==================================================================
    # 拖放打开
    # ==================================================================
    def dragEnterEvent(self, event) -> None:  # noqa: N802
        """接受拖入的文件。"""
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        """拖入 PDF 直接打开；拖入 DOCX 先自动转换为 PDF 再打开。"""
        urls = event.mimeData().urls()
        local_files = [
            u.toLocalFile() for u in urls if u.isLocalFile() and u.toLocalFile()
        ]
        supported = [
            path for path in local_files
            if docx_convert.is_pdf_path(path) or docx_convert.is_docx_path(path)
        ]
        if not supported:
            dialogs.warn(self, "无法打开", "请拖入 PDF 或 DOCX 文件（.pdf / .docx）")
            return
        event.acceptProposedAction()
        self._open_input_many(supported)

    def open_input_file(self, path: str, *, confirm: bool = True,
                        new_tab: bool | None = None) -> bool:
        """按扩展名路由打开输入文件：DOCX 先转 PDF，其余按 PDF 打开。

        Args:
            path: 文件路径（.pdf / .docx，大小写不敏感）。
            confirm: 是否要先确认放弃当前未保存修改（由上层入口传 False 避免重复弹窗）。
            new_tab: 是否在新标签页中打开（None 沿用替换当前标签的默认行为）。

        Returns:
            是否成功打开。
        """
        if not path:
            return False
        if docx_convert.is_docx_path(path):
            return self.open_docx_as_pdf(path, confirm=confirm, new_tab=new_tab)
        return self.open_path(path, confirm=confirm, new_tab=new_tab)

    def open_docx_as_pdf(self, path: str, *, confirm: bool = True,
                         new_tab: bool | None = None) -> bool:
        """把 DOCX 自动转换为 PDF 后打开（同步转换，带等待光标与状态栏反馈）。

        规则：
        - 转换前先确认放弃当前未保存修改（用户取消时不产生任何转换产物、不切换文档）；
        - 转换产物默认在 DOCX 同目录 ``<stem>.pdf``，不覆盖用户已有 PDF（自动顺延编号），
          但可覆盖本软件此前从 DOCX 转换生成的同名 PDF；同目录不可写时回退到
          ``%LOCALAPPDATA%/AyachiPDF/converted/``，状态栏提示实际路径；
        - 转换失败给出中文错误对话框，不崩溃。

        Args:
            path: 源 DOCX 路径。
            confirm: 是否转换前确认放弃未保存修改。

        Returns:
            是否成功转换并打开。
        """
        source = str(path or "")
        if not source or not os.path.isfile(source):
            dialogs.error(self, "DOCX 转换失败", f"找不到 DOCX 文件：\n{source or path}")
            return False
        if confirm and not self._confirm_discard():
            return False
        name = os.path.basename(source)
        self._set_status(f"正在将 {name} 转换为 PDF…")
        pdf_path = ""
        failure = ""
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            # 让状态栏文字先绘制出来（排除用户输入事件，避免转换途中又被拖入 / 点击重入）
            QApplication.processEvents(QEventLoop.ExcludeUserInputEvents)
            pdf_path = docx_convert.convert_docx_to_pdf(source)
        except docx_convert.DocxConvertError as exc:
            failure = str(exc)
        except Exception as exc:  # noqa: BLE001 - 转换链路任意异常都转成中文提示，不让程序崩
            failure = f"转换 {name} 时发生意外错误：\n{exc}"
        finally:
            QApplication.restoreOverrideCursor()
        if not pdf_path:
            self._set_status(f"DOCX 转换失败：{name}")
            dialogs.error(self, "DOCX 转换失败", failure or f"无法转换 {name}，请确认文件未损坏。")
            return False
        if not self.open_path(pdf_path, confirm=False, new_tab=new_tab):
            self._set_status(f"已转换 {name} 为 PDF：{pdf_path}")
            return False
        self._set_status(
            f"已将 {name} 转为 PDF 并打开：{pdf_path}（共 {self.document.page_count} 页）"
        )
        return True

    # ==================================================================
    # 键盘：Esc 取消工具 / 选择工具下的删除与微调
    # ==================================================================
    def keyPressEvent(self, event) -> None:  # noqa: N802
        """ESC 取消当前工具（回到浏览模式）；选择工具下 Delete 删除、方向键 / WASD 微调。"""
        key = event.key()
        if key == Qt.Key_Escape and self._tool != "select":
            if self._live_drag_active:
                self._abort_live_drag()
            if self._live_resize_active:
                self._abort_live_resize()
            self._set_tool("select")
            self._set_status("已返回浏览模式")
            event.accept()
            return
        if key == Qt.Key_Escape and self._selected_objects and not self._live_drag_active and not self._live_resize_active:
            self._apply_object_selection([])
            event.accept()
            return
        if (self._tool == "select" and self._selected_objects
                and not self._live_drag_active and not self._live_resize_active):
            if key in (Qt.Key_Delete, Qt.Key_Backspace):
                self._delete_selected_objects()
                event.accept()
                return
            step = 10.0 if (event.modifiers() & Qt.ShiftModifier) else 1.0
            dx = dy = 0.0
            if key in (Qt.Key_Left, Qt.Key_A):
                dx = -step
            elif key in (Qt.Key_Right, Qt.Key_D):
                dx = step
            elif key in (Qt.Key_Up, Qt.Key_W):
                dy = -step
            elif key in (Qt.Key_Down, Qt.Key_S):
                dy = step
            if dx or dy:
                self._nudge_selected_objects(dx, dy)
                event.accept()
                return
        super().keyPressEvent(event)

    # ==================================================================
    # 视图：页码、缩放
    # ==================================================================
    def _on_thumb_clicked(self, page_index: int) -> None:
        """点击缩略图 → 跳转到该页。"""
        self.goto_page(page_index)

    def _on_thumb_selection_changed(self, pages: list[int]) -> None:
        """缩略图选择变化 → 同步画布选中态。"""
        self._page_view.set_selected_pages(pages)
        if pages:
            self._set_status(f"已选择 {len(pages)} 页：{self._format_pages(pages)}")

    def _on_pages_reordered(self, order: list[int]) -> None:
        """缩略图拖拽重排 → 应用新顺序。"""
        try:
            self.document.reorder_pages(order)
        except PdfError as exc:
            dialogs.error(self, "重排失败", str(exc))
            self._thumbnails.set_document(self.document, self._current_page)
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "重排失败", f"重排页面时出错：\n{exc}")
            self._thumbnails.set_document(self.document, self._current_page)
            return
        self._set_status("页面顺序已调整（可用 Ctrl+Z 撤销）")
        self._after_document_changed()

    def _on_current_page_changed(self, page_index: int) -> None:
        """滚动导致当前页变化。"""
        self._current_page = max(0, page_index)
        self._syncing = True
        self._page_spin.setValue(self._current_page + 1)
        self._syncing = False
        self._thumbnails.set_current_page(self._current_page)
        self._refresh_layers()
        self._update_reading_bar()

    def _on_canvas_page_clicked(self, page_index: int) -> None:
        """浏览模式 / 阅读模式点击页面 → 把该页设为当前页。"""
        if self._reading_mode:
            # 点击页面把键盘焦点从悬浮条查找框还给页面（不打断阅读）
            self._page_view.setFocus()
        if page_index < 0:
            return
        self._page_view.set_current_page(page_index)

    def _on_page_spin_changed(self, value: int) -> None:
        """状态栏页码输入框变化 → 跳转。"""
        if self._syncing or not self.document.is_open:
            return
        self.goto_page(value - 1)

    def goto_page(self, page_index: int) -> None:
        """跳转到指定页（越界自动裁剪）。

        显式跳转（缩略图点击、页码框、上一页/下一页、批注跳转）后把缩略图
        选中态收敛为当前页；内部刷新（旋转 / 水印 / 移动）只调用
        ``set_current_page()``，不会动用户的多选。
        """
        if not self.document.is_open:
            return
        count = self.document.page_count
        page_index = max(0, min(int(page_index), count - 1))
        self._current_page = page_index
        self._page_view.goto_page(page_index)
        self._thumbnails.set_current_page(page_index)
        if self._thumbnails.selected_pages() != [page_index]:
            self._thumbnails.select_pages([page_index])
            self._page_view.set_selected_pages([page_index])
        self._refresh_layers()

    def _on_zoom_requested(self, delta: int) -> None:
        """Ctrl+滚轮缩放请求（非阅读模式：按当前页相对位置锚定）。"""
        if not self.document.is_open:
            return
        factor = 1.15 if delta > 0 else 1.0 / 1.15
        self._set_zoom(self._zoom * factor)

    def _on_zoom_at_requested(self, factor: float, anchor) -> None:
        """以视口内锚点缩放（阅读模式 Ctrl+滚轮 / 触控板捏合）。"""
        if not self.document.is_open:
            return
        self._set_zoom(self._zoom * float(factor), anchor=anchor)

    def _set_zoom(self, zoom: float, anchor=None, keep_fit: bool = False) -> None:
        """设置缩放比例并刷新显示。

        Args:
            zoom: 目标缩放倍数。
            anchor: 可选视口内锚点（阅读模式以光标 / 视口中心为锚缩放）。
            keep_fit: 保留阅读模式的自适应缩放状态（窗口尺寸变化重新适配时用）。
        """
        if not self.document.is_open:
            return
        value = max(ZOOM_MIN, min(ZOOM_MAX, float(zoom)))
        self._zoom = value
        if anchor is not None:
            self._page_view.set_zoom(value, anchor=anchor)
        else:
            self._page_view.set_zoom(value)
        self._zoom_label.setText(f"缩放 {int(round(value * 100))}%")
        if self._reading_mode and not keep_fit:
            self._reading_fit_mode = None
        if hasattr(self, "_reading_bar"):
            self._reading_bar.set_zoom(int(round(value * 100)))

    def _viewport_center(self) -> QPointF:
        """页面视图视口中心（视口坐标）。"""
        viewport = self._page_view.viewport()
        return QPointF(viewport.width() / 2.0, viewport.height() / 2.0)

    def _zoom_step(self, factor: float) -> None:
        """按倍数缩放：阅读模式下以视口中心为锚点，常规模式保持原行为。"""
        if self._reading_mode:
            self._set_zoom(self._zoom * factor, anchor=self._viewport_center())
        else:
            self._set_zoom(self._zoom * factor)

    def zoom_in(self) -> None:
        """放大一级。"""
        self._zoom_step(1.25)

    def zoom_out(self) -> None:
        """缩小一级。"""
        self._zoom_step(1.0 / 1.25)

    def _compute_fit_width(self) -> float:
        """计算“适应宽度”的缩放倍数。"""
        if not self.document.is_open:
            return 1.0
        try:
            width, _height = self.document.page_size(self._current_page)
        except PdfError:
            return 1.0
        available = max(120.0, self._page_view.viewport_width() - 2 * MARGIN - 18)
        return max(ZOOM_MIN, min(ZOOM_MAX, available / max(1.0, width)))

    def _reading_viewport_size(self) -> tuple[float, float]:
        """仅阅读模式（无侧栏 / 工具栏）下页面视图可用宽高的估算。

        进入阅读模式 / 切入全屏的瞬间布局可能尚未完成，直接用窗口客户区尺寸估算，
        避免“适应宽度”按旧视口宽度算出偏小的缩放。
        """
        return (max(160.0, float(self.width()) - 12.0), max(160.0, float(self.height())))

    def _compute_reading_fit_width(self) -> float:
        """阅读模式“适应宽度”缩放（按全窗宽估算）。"""
        if not self.document.is_open:
            return 1.0
        try:
            width, _height = self.document.page_size(self._current_page)
        except PdfError:
            return 1.0
        available_w, _available_h = self._reading_viewport_size()
        available = max(120.0, available_w - 2 * MARGIN - 18.0)
        return max(ZOOM_MIN, min(ZOOM_MAX, available / max(1.0, width)))

    def _compute_reading_fit_page(self) -> float:
        """阅读模式“整页适应”缩放（按全窗尺寸估算）。"""
        if not self.document.is_open:
            return 1.0
        try:
            width, height = self.document.page_size(self._current_page)
        except PdfError:
            return 1.0
        available_w, available_h = self._reading_viewport_size()
        fit_w = max(120.0, available_w - 2 * MARGIN - 18.0) / max(1.0, width)
        # 高度方向视口即窗口客户区，只留标准页边距（+2px 余量避免贴边），上下留白对称
        fit_h = max(120.0, available_h - 2 * MARGIN - 2.0) / max(1.0, height)
        return max(ZOOM_MIN, min(ZOOM_MAX, min(fit_w, fit_h)))

    def fit_width(self) -> None:
        """适应宽度。"""
        if not self.document.is_open:
            return
        if self._reading_mode:
            self._set_zoom(self._compute_reading_fit_width())
            self._reading_fit_mode = "width"
            self._page_view.align_page(self._current_page)
        else:
            self._set_zoom(self._compute_fit_width())
            self._page_view.goto_page(self._current_page)
        self._set_status("已适应宽度")

    def fit_page(self) -> None:
        """适应页面（整页可见）。"""
        if not self.document.is_open:
            return
        if self._reading_mode:
            self._set_zoom(self._compute_reading_fit_page())
            self._reading_fit_mode = "page"
            self._page_view.align_page(self._current_page)
            self._set_status("已适应页面")
            return
        try:
            width, height = self.document.page_size(self._current_page)
        except PdfError:
            return
        available_w = max(120.0, self._page_view.viewport_width() - 2 * MARGIN - 18)
        available_h = max(120.0, self._page_view.page_viewport_height() - 2 * MARGIN - 18)
        self._set_zoom(min(available_w / max(1.0, width), available_h / max(1.0, height)))
        self._page_view.goto_page(self._current_page)
        self._set_status("已适应页面")

    def actual_size(self) -> None:
        """实际大小 100%。"""
        if not self.document.is_open:
            return
        self._set_zoom(1.0)
        if self._reading_mode:
            self._page_view.align_page(self._current_page)
        else:
            self._page_view.goto_page(self._current_page)
        self._set_status("实际大小 100%")

    def toggle_thumbnails(self) -> None:
        """显示 / 隐藏左侧缩略图面板。"""
        if self._reading_mode:
            # 仅阅读模式下面板整体隐藏：还原进入前的勾选状态，退出时再按该状态恢复显示
            self.act_toggle_thumbs.setChecked(bool(self._reading_prev.get("thumbs_checked", True)))
            return
        visible = self.act_toggle_thumbs.isChecked()
        self._thumbnails.setVisible(visible)
        if visible:
            self._thumbnails.setMinimumWidth(180)

    # ==================================================================
    # 仅阅读模式（F11）：隐藏界面框架 + 全屏 + 只读防误触 + 触控板友好手势
    # ==================================================================
    def _load_reading_theme(self) -> str:
        """读取上次使用的阅读配色（未知 / 缺失时回退原色）。"""
        value = str(self._settings.value("reading_theme", reading.DEFAULT_THEME) or "")
        return value if reading.is_valid_theme(value) else reading.DEFAULT_THEME

    def is_reading_mode(self) -> bool:
        """当前是否处于仅阅读模式。"""
        return self._reading_mode

    def toggle_reading_mode(self) -> None:
        """F11 / 工具栏按钮 / 菜单：进入或退出仅阅读模式。"""
        if self._reading_mode:
            self.exit_reading_mode()
            return
        if time.monotonic() - self._reading_toggle_guard < READING_TOGGLE_GUARD_S:
            # 按住 F11 的按键自动重复：刚退出后立刻又触发进入，直接忽略并还原勾选
            self.act_reading.setChecked(False)
            return
        if not self.document.is_open:
            self.act_reading.setChecked(False)
            self._set_status("请先打开一个 PDF 文件")
            return
        if not self.enter_reading_mode():
            self.act_reading.setChecked(False)

    def enter_reading_mode(self, *, fullscreen: bool = True) -> bool:
        """进入仅阅读模式。

        效果：隐藏菜单栏 / 工具栏 / 缩略图 / 右侧面板 / 状态栏，画布铺满窗口并保持
        只读（工具强制为阅读工具，不能选中 / 拖动 / 删除 / 编辑对象），默认适应宽度；
        全屏并显示底部悬浮控制条与顶部阅读进度条；启用平滑滚动、触控板平移与锚点缩放。

        Args:
            fullscreen: 是否切入全屏（窗口未显示时自动跳过，便于测试）。

        Returns:
            是否成功进入（未打开文档或已在阅读模式返回 ``False``）。
        """
        if self._reading_mode or not self.document.is_open:
            self.act_reading.setChecked(self._reading_mode)
            return False
        # 先结束任何进行中的编辑手势并清空选区，避免带着选中框进入只读模式
        if self._live_drag_active:
            self._abort_live_drag()
        if self._live_resize_active:
            self._abort_live_resize()
        if self._selected_objects:
            self._apply_object_selection([])
        prev_tool = self._tool if self._tool in EDITABLE_TOOLS else "select"
        self._reading_prev = {
            "tool": prev_tool,
            "zoom": self._zoom,
            "page": self._current_page,
            "splitter": self._splitter.sizes(),
            "thumbs_checked": bool(self.act_toggle_thumbs.isChecked()),
            "maximized": bool(self.isMaximized()),
            "geometry": self.geometry(),
        }
        self._reading_mode = True
        self.act_reading.setChecked(True)
        # 隐藏常规界面框架，把整个窗口留给页面
        if hasattr(self, "_note_popup") and self._note_popup.isVisible():
            self._note_popup.close_popup()
        self._set_regular_chrome_visible(False)
        # 只读阅读工具 + 阅读配色 + 平滑滚动 / 拖动平移
        self._page_view.set_reading(True)
        self._page_view.set_theme(self._reading_theme)
        self._set_tool("read")
        # 阅读模式默认适应宽度（全屏后的 resize 事件会按新窗口宽度再次自适应）
        self._reading_fit_mode = "width"
        self._set_zoom(self._compute_reading_fit_width(), keep_fit=True)
        # 当前页对齐视口：整页能放下时垂直居中，否则页顶留白；全屏 / 自适应重算后保持
        self._page_view.align_page(self._current_page)
        # 全屏沉浸（已全屏或窗口不可见时保持原状）
        self._reading_fs_applied = False
        if fullscreen and self.isVisible() and not self.isFullScreen():
            self.showFullScreen()
            self._reading_fs_applied = True
        # 悬浮控件
        self._reading_bar.set_document_name(self.document.file_name)
        self._reading_bar.set_theme(self._reading_theme)
        self._update_reading_bar()
        self._reading_progress.set_progress(0.0)
        self._reading_scroll_last_dir = 0
        self._reading_scroll_opposite = 0.0
        self._reading_move_anchor = None
        self._set_reading_bar_visible(True, animated=False)
        self._reading_progress.show()
        self._reading_progress.raise_()
        self._position_reading_chrome()
        self._reading_hint.show_message(READING_HINT_TEXT, READING_HINT_MS)
        self._position_reading_chrome()
        self._update_reading_progress()
        # 应用级事件过滤：只读按键拦截 + 鼠标活动感知（自动隐藏悬浮条 / 光标）
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
        self._reading_idle_timer.start(READING_IDLE_MS)
        self._page_view.setFocus()
        self._set_status("仅阅读模式：按 Esc 或 F11 退出")
        return True

    def exit_reading_mode(self) -> None:
        """退出仅阅读模式：恢复窗口框架、工具、缩放与光标。"""
        if not self._reading_mode:
            self.act_reading.setChecked(False)
            return
        self._reading_mode = False
        self._reading_toggle_guard = time.monotonic()
        prev = dict(self._reading_prev or {})
        self._reading_prev = {}
        self._reading_fit_mode = None
        # 停止定时器 / 移除事件过滤 / 隐藏浮层 / 恢复光标
        self._reading_idle_timer.stop()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._reading_hint.dismiss()
        self._reading_progress.hide()
        self._reading_bar_anim.stop()
        self._reading_bar_target_visible = False
        self._reading_bar_slide = 0.0
        self._reading_bar.hide()
        self._reading_scroll_last_dir = 0
        self._reading_scroll_opposite = 0.0
        self._reading_move_anchor = None
        self._page_view.set_cursor_hidden(False)
        self._page_view.set_reading(False)
        self._page_view.set_theme(None)
        # 恢复窗口状态（本模式切入的全屏 → 原来的最大化 / 普通窗口几何）
        if self._reading_fs_applied:
            self._reading_fs_applied = False
            self.showNormal()
            if prev.get("maximized"):
                self.showMaximized()
            else:
                geometry = prev.get("geometry")
                if geometry is not None:
                    self.setGeometry(geometry)
        # 恢复界面框架与分割比例
        self._set_regular_chrome_visible(True)
        sizes = prev.get("splitter")
        if sizes:
            self._splitter.setSizes([int(v) for v in sizes])
        # 恢复进入前的工具与缩放
        self._set_tool(str(prev.get("tool", "select")))
        self._set_zoom(float(prev.get("zoom", 1.0) or 1.0))
        self._page_view.goto_page(self._current_page)
        self.act_reading.setChecked(False)
        self._position_reading_chrome()
        self._page_view.setFocus()
        self._set_status("已退出仅阅读模式")

    def _set_regular_chrome_visible(self, visible: bool) -> None:
        """显示 / 隐藏常规界面框架（菜单栏、工具栏、状态栏、右侧面板、缩略图栏）。"""
        visible = bool(visible)
        self.menuBar().setVisible(visible)
        for toolbar in self._toolbars:
            toolbar.setVisible(visible)
        self.statusBar().setVisible(visible)
        self._right_panel.setVisible(visible)
        self._thumbnails.setVisible(visible and bool(self.act_toggle_thumbs.isChecked()))
        self._update_tab_bar_visibility()

    def _update_reading_bar(self, *_args) -> None:
        """同步底部悬浮条的页码、缩放与文件名。"""
        if not hasattr(self, "_reading_bar"):
            return
        if self.document.is_open:
            self._reading_bar.set_page(self._current_page, self.document.page_count)
            self._reading_bar.set_document_name(self.document.file_name)
        else:
            self._reading_bar.set_page(0, 0)
        self._reading_bar.set_zoom(int(round(self._zoom * 100)))

    def _update_reading_progress(self, *_args) -> None:
        """按垂直滚动位置刷新顶部阅读进度条（仅阅读模式）。"""
        if not hasattr(self, "_reading_progress") or not self._reading_mode:
            return
        if not self.document.is_open:
            return
        vbar = self._page_view.verticalScrollBar()
        maximum = vbar.maximum()
        progress = 1.0 if maximum <= 0 else max(0.0, min(1.0, vbar.value() / float(maximum)))
        self._reading_progress.set_progress(progress)

    def _position_reading_chrome(self, *_args) -> None:
        """把进度条 / 悬浮条 / 提示条摆到窗口的合适位置（居中于底部 / 顶部）。"""
        if not hasattr(self, "_reading_bar"):
            return
        width = max(1, self.width())
        height = max(1, self.height())
        self._reading_progress.setGeometry(0, 0, width, READING_PROGRESS_HEIGHT)
        self._position_reading_bar()
        self._reading_hint.adjustSize()
        hint_w = self._reading_hint.width()
        self._reading_hint.move(max(6, (width - hint_w) // 2), 28)

    def _position_reading_bar(self) -> None:
        """按当前滑出进度 ``_reading_bar_slide`` 摆放底部悬浮条（0=窗口底边外，1=底部居中显示）。"""
        width = max(1, self.width())
        height = max(1, self.height())
        self._reading_bar.adjustSize()
        bar_w = self._reading_bar.width()
        bar_h = self._reading_bar.height()
        x = max(6, (width - bar_w) // 2)
        shown_y = max(6, height - bar_h - READING_BAR_MARGIN)
        hidden_y = height + READING_BAR_SLIDE_OUT
        if hidden_y <= shown_y:  # 窗口极矮时兜底：至少向下滑出一个像素
            hidden_y = shown_y + 1
        slide = max(0.0, min(1.0, float(self._reading_bar_slide)))
        y = int(round(shown_y + (hidden_y - shown_y) * (1.0 - slide)))
        self._reading_bar.move(x, y)

    def _on_reading_bar_slide_changed(self, value) -> None:
        """悬浮条滑出 / 滑回动画逐帧更新位置。"""
        try:
            self._reading_bar_slide = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return
        self._position_reading_bar()

    def _on_reading_bar_slide_finished(self) -> None:
        """动画结束：滑出完毕隐藏控件，滑回到位保持置顶。"""
        if not hasattr(self, "_reading_bar"):
            return
        if not self._reading_bar_target_visible:
            self._reading_bar_slide = 0.0
            self._reading_bar.hide()
            return
        self._reading_bar_slide = 1.0
        self._position_reading_bar()
        self._reading_bar.raise_()

    def _set_reading_bar_visible(self, visible: bool, animated: bool = True) -> None:
        """控制悬浮条：``visible=True`` 滑入并置顶，``False`` 向下滑出后隐藏。"""
        if not hasattr(self, "_reading_bar"):
            return
        visible = bool(visible)
        self._reading_bar_target_visible = visible
        if not visible:
            # 悬浮条隐藏后重新建立唤醒基准：鼠标需明显移动超过阈值才再次升起
            self._reading_move_anchor = None
        anim = self._reading_bar_anim
        anim.stop()
        target = 1.0 if visible else 0.0
        if visible:
            if not self._reading_bar.isVisible():
                self._position_reading_bar()
                self._reading_bar.show()
            self._reading_bar.raise_()
        if not animated or not self.isVisible():
            self._reading_bar_slide = target
            self._position_reading_bar()
            if visible:
                self._reading_bar.show()
                self._reading_bar.raise_()
            else:
                self._reading_bar.hide()
            return
        current = max(0.0, min(1.0, float(self._reading_bar_slide)))
        if abs(current - target) < 1e-3:
            if visible:
                self._reading_bar.raise_()
            else:
                self._reading_bar.hide()
            return
        anim.setDuration(max(80, int(READING_BAR_ANIM_MS * min(1.0, abs(target - current) + 0.25))))
        anim.setStartValue(current)
        anim.setEndValue(target)
        anim.start()

    def _finish_reading_bar_animation(self) -> None:
        """立即结束悬浮条动画并落到目标状态（供窗口关闭 / 测试稳定使用）。"""
        if not hasattr(self, "_reading_bar"):
            return
        self._reading_bar_anim.stop()
        self._on_reading_bar_slide_finished()

    def _show_reading_bar(self, animated: bool = True) -> None:
        """显示底部悬浮条（默认从下方滑入）并保持置顶。"""
        self._set_reading_bar_visible(True, animated=animated)

    def _on_reading_activity(self) -> None:
        """鼠标活动：滑出悬浮条、恢复光标并重新计时自动隐藏。"""
        if not self._reading_mode:
            return
        self._show_reading_bar()
        self._page_view.set_cursor_hidden(False)
        self._reading_idle_timer.start(READING_IDLE_MS)

    def _on_reading_idle(self) -> None:
        """鼠标静止超时：悬浮条向下滑出并隐藏光标（查找框聚焦 / 悬停悬浮条 / 弹出菜单时保持显示）。"""
        if not self._reading_mode:
            return
        if (
            self._reading_bar.search_has_focus()
            or self._reading_bar.underMouse()
            or QApplication.activePopupWidget() is not None
        ):
            self._reading_idle_timer.start(READING_IDLE_MS)
            return
        if self._reading_bar_target_visible or self._reading_bar.isVisible():
            self._set_reading_bar_visible(False, animated=True)
        self._page_view.set_cursor_hidden(True)

    def _on_reading_scroll_intent(self, dx: float, dy: float) -> None:
        """阅读模式滚动方向：向下阅读时悬浮条向下滑出隐退，向上返回时滑回。"""
        if not self._reading_mode:
            return
        if abs(dy) < 0.25:
            return
        direction = 1 if dy > 0 else -1
        if direction != self._reading_scroll_last_dir:
            if self._reading_scroll_last_dir != 0:
                self._reading_scroll_opposite += abs(float(dy))
                if self._reading_scroll_opposite < READING_SCROLL_SWITCH_PX:
                    return
            self._reading_scroll_last_dir = direction
            self._reading_scroll_opposite = 0.0
        else:
            self._reading_scroll_opposite = 0.0
        if direction > 0:
            # 往下阅读：悬浮条向下滑出，不挡视野（空闲计时继续，静止后光标也隐藏）
            if self._reading_bar_target_visible or self._reading_bar.isVisible():
                self._set_reading_bar_visible(False, animated=True)
            if self._reading_idle_timer.isActive():
                self._reading_idle_timer.start(READING_IDLE_MS)
        else:
            # 往上返回：悬浮条向上滑回，恢复光标并刷新空闲计时
            self._show_reading_bar()
            self._page_view.set_cursor_hidden(False)
            self._reading_idle_timer.start(READING_IDLE_MS)

    def _on_reading_theme_changed(self, key: str) -> None:
        """悬浮条切换页面配色：应用并记住（下次进入阅读模式沿用）。"""
        theme_obj = reading.get_theme(key)
        self._reading_theme = theme_obj.key
        self._settings.setValue("reading_theme", self._reading_theme)
        if self._reading_mode:
            self._page_view.set_theme(self._reading_theme)
            self._reading_bar.set_theme(self._reading_theme)
        self._page_view.setFocus()

    def _on_reading_prev_page(self) -> None:
        """悬浮条上一页按钮。"""
        self.goto_page(self._current_page - 1)

    def _on_reading_next_page(self) -> None:
        """悬浮条下一页按钮。"""
        self.goto_page(self._current_page + 1)

    def _on_reading_double_clicked(self) -> None:
        """阅读模式双击页面：在“适应宽度 / 整页”间切换（当前已是整页时回到适应宽度）。"""
        if not self._reading_mode:
            return
        if self._reading_fit_mode == "width":
            self.fit_page()
        else:
            self.fit_width()

    def _reading_scroll_screen(self, direction: int) -> None:
        """阅读模式翻一屏（正数向下，负数向上），平滑滚动 86% 视口高度。"""
        viewport_height = self._page_view.page_viewport_height()
        step = max(80, int(viewport_height * 0.86))
        self._page_view.scroll_smooth_by(0.0, float(direction * step))

    def _handle_reading_key(self, event, watched=None) -> bool:
        """阅读模式键盘处理：返回 ``True`` 表示已消费（不再向下传递）。

        映射：
        - Esc 退出阅读（查找框内先清空查找）；F11 退出阅读；
        - Ctrl+F 聚焦悬浮条查找框；空格 / PageDown / PageUp 平滑翻屏（Shift+空格向上）；
        - Home / End 首页 / 末页；← → 上一页 / 下一页（放大可横向滚动时改为横向平滑滚动）；
        - ↑ ↓ 小幅平滑滚动；+ / - 以视口中心缩放；Ctrl+0/1/2 整页 / 适宽 / 100%；
        - 只读保护：屏蔽 Ctrl+Z / Ctrl+Y / Delete / Backspace 与可打印字符输入。
        """
        if QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None:
            return False
        key = int(event.key())
        modifiers = event.modifiers()
        ctrl = bool(modifiers & Qt.ControlModifier)
        shift = bool(modifiers & Qt.ShiftModifier)
        alt = bool(modifiers & Qt.AltModifier)
        bar = self._reading_bar
        in_search = bar.owns_search_widget(watched) or bar.search_has_focus()
        if key == Qt.Key_Escape:
            if in_search:
                if bar.search_text():
                    bar.clear_search_text()
                    self._on_search_requested("")
                self._page_view.setFocus()
                return True
            self.exit_reading_mode()
            return True
        if key == Qt.Key_F11:
            if event.isAutoRepeat():
                return True
            self.exit_reading_mode()
            return True
        if in_search:
            # 查找框内的输入 / 回车 / 方向键交给输入框自身处理
            return False
        if ctrl and key == Qt.Key_F:
            self.focus_search()
            return True
        if ctrl and key in (Qt.Key_Z, Qt.Key_Y):
            return True  # 只读：屏蔽撤销 / 重做
        if ctrl and key in (Qt.Key_0, Qt.Key_1, Qt.Key_2):
            if key == Qt.Key_0:
                self.fit_page()
            elif key == Qt.Key_1:
                self.fit_width()
            else:
                self.actual_size()
            return True
        if key in (Qt.Key_Plus, Qt.Key_Equal, Qt.Key_Minus, Qt.Key_Underscore):
            if key in (Qt.Key_Plus, Qt.Key_Equal):
                self.zoom_in()
            else:
                self.zoom_out()
            return True
        if key == Qt.Key_PageDown or (key == Qt.Key_Space and not shift):
            self._reading_scroll_screen(1)
            return True
        if key == Qt.Key_PageUp or (key == Qt.Key_Space and shift):
            self._reading_scroll_screen(-1)
            return True
        if key == Qt.Key_Home:
            self.goto_page(0)
            return True
        if key == Qt.Key_End:
            self.goto_page(self.document.page_count - 1)
            return True
        if key == Qt.Key_Down:
            self._page_view.scroll_smooth_by(0.0, 90.0)
            return True
        if key == Qt.Key_Up:
            self._page_view.scroll_smooth_by(0.0, -90.0)
            return True
        if key in (Qt.Key_Right, Qt.Key_Left):
            direction = 1 if key == Qt.Key_Right else -1
            if self._page_view.horizontalScrollBar().maximum() > 0:
                self._page_view.scroll_smooth_by(direction * 80.0, 0.0)
            else:
                self.goto_page(self._current_page + direction)
            return True
        if key in (Qt.Key_Delete, Qt.Key_Backspace):
            return True  # 只读：屏蔽删除
        if not ctrl and not alt:
            text = event.text() or ""
            if text and text.isprintable():
                return True  # 只读：吞掉普通字符，避免误触隐藏控件的助记键
        return False

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt 命名
        """仅阅读模式的应用级事件过滤：按键只读映射 + 任意鼠标移动唤醒悬浮条。"""
        if not self._reading_mode:
            return super().eventFilter(watched, event)
        event_type = event.type()
        if event_type == QEvent.KeyPress:
            return True if self._handle_reading_key(event, watched) else False
        if event_type == QEvent.MouseMove:
            self._on_reading_mouse_move(event)
            return False
        if event_type == QEvent.MouseButtonPress:
            self._on_reading_activity()
            return False
        return super().eventFilter(watched, event)

    def _on_reading_mouse_move(self, event) -> None:
        """阅读模式鼠标移动：悬浮条已显示时刷新活动；隐藏时需明显移动超过阈值才唤醒。

        v2.0.2：避免鼠标轻微游动（抖动 / 小幅挪动）就让悬浮条反复升起；从悬浮条隐藏时的
        基准位置起移动超过 ``READING_WAKE_DISTANCE_PX`` 才重新升起并恢复光标。
        """
        if not self._reading_mode:
            return
        if self._reading_bar_target_visible:
            self._on_reading_activity()
            return
        try:
            pos = event.globalPosition()
        except AttributeError:
            pos = QPointF(event.pos())
        anchor = self._reading_move_anchor
        if anchor is None:
            self._reading_move_anchor = pos
            return
        dx = pos.x() - anchor.x()
        dy = pos.y() - anchor.y()
        if dx * dx + dy * dy < READING_WAKE_DISTANCE_PX * READING_WAKE_DISTANCE_PX:
            return
        self._reading_move_anchor = pos
        self._on_reading_activity()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """窗口尺寸变化：重新居中阅读浮层；阅读模式下按自适应模式重新适配页面。"""
        super().resizeEvent(event)
        self._position_reading_chrome()
        if hasattr(self, "_note_popup") and self._note_popup.isVisible():
            self._reposition_note_popup()
        if self._reading_mode and self._reading_fit_mode and self.document.is_open:
            QTimer.singleShot(0, self._refit_reading_after_resize)

    def _refit_reading_after_resize(self) -> None:
        """全屏 / 拖动窗口后，按当前自适应模式（适宽 / 整页）重新计算缩放。"""
        if not self._reading_mode or not self.document.is_open:
            return
        mode = self._reading_fit_mode
        if mode == "width":
            zoom = self._compute_reading_fit_width()
        elif mode == "page":
            zoom = self._compute_reading_fit_page()
        else:
            return
        if abs(zoom - self._zoom) < 0.002:
            return
        self._set_zoom(zoom, keep_fit=True)

    # ==================================================================
    # 工具切换
    # ==================================================================
    def _canvas_tool(self, tool: str) -> str:
        """主窗口工具名 → 画布工具名（仅阅读模式强制只读阅读工具）。"""
        if self._reading_mode or tool == "read":
            return "read"
        return tool if tool in EDITABLE_TOOLS else "select"

    def _set_tool(self, tool: str) -> None:
        """切换当前工具（面板页 + 画布鼠标行为）。

        仅阅读模式下禁止切换编辑工具：任何非 ``read`` 请求都收敛为 ``read``（只读防误触）。
        """
        if self._reading_mode and tool != "read":
            tool = "read"
        if self._live_drag_active:
            # 拖动对象过程中切换工具：先放弃这次拖动（回到原位，不留撤销记录）
            self._abort_live_drag()
        if self._live_resize_active:
            # 缩放对象过程中切换工具：放弃这次缩放（恢复原尺寸）
            self._abort_live_resize()
        if tool != "select" and self._selected_objects:
            self._apply_object_selection([])
        self._tool = tool
        self._tools.set_tool(tool)
        canvas_tool = self._canvas_tool(tool)
        shape_kind = "rect"
        if canvas_tool == "shape":
            shape_kind = str(self._tools.settings("shape").get("kind", "rect"))
        smart_mode = "auto"
        if canvas_tool == "smart_pen":
            smart_mode = str(self._tools.settings("smart_pen").get("mode", "auto"))
        if self.document.is_open:
            self._page_view.set_tool(canvas_tool, shape_kind, smart_mode)
        action = self._tool_actions.get(canvas_tool)
        if action is not None and not action.isChecked():
            action.setChecked(True)
        if tool == "watermark":
            self.act_watermark.setChecked(True)
        else:
            self.act_watermark.setChecked(False)
        self._set_status(f"当前工具：{self._tool_title(tool)}")

    @staticmethod
    def _tool_title(tool: str) -> str:
        """工具的中文说明。"""
        titles = {
            "select": "选择/浏览 —— 点击选中文字框/图片/批注，拖动移动，空白处拖出选框多选，Delete 删除（Esc）",
            "text": "文字工具 —— 点击或拖拽出文本框后输入文字",
            "highlight": "高亮工具 —— 拖动选择文字区域",
            "ink": "画笔工具 —— 按住鼠标拖动绘制",
            "shape": "形状工具 —— 拖动绘制矩形/椭圆/直线/箭头",
            "smart_pen": "智能笔（文具）—— 随手画，自动修正为标准直线 / 圆 / 矩形 / 箭头",
            "image": "图片工具 —— 点击按原尺寸放置，或拖拽指定区域",
            "note": "便签工具 —— 在页面上点击放置便签",
            "edit_text": "编辑文字 —— 点击页面上的文字行修改原内容",
            "read": "仅阅读 —— 只读模式：按住拖动平移，滚轮 / 空格翻页，捏合或 Ctrl+滚轮缩放",
            "watermark": "水印设置",
            "search": "查找",
        }
        return titles.get(tool, tool)

    def _on_tool_settings_changed(self) -> None:
        """工具选项变化 → 同步形状类型 / 智能笔模式到画布预览。"""
        if self._tool == "shape" and self.document.is_open:
            self._page_view.set_tool("shape", str(self._tools.settings("shape").get("kind", "rect")))
        elif self._tool == "smart_pen" and self.document.is_open:
            self._page_view.set_tool(
                "smart_pen", "rect",
                str(self._tools.settings("smart_pen").get("mode", "auto")),
            )

    def _on_image_chosen(self, path: str) -> None:
        """用户在选项面板选好了图片 → 自动切到图片工具。"""
        self._tools.set_image_path(path)
        self._set_tool("image")
        self._set_status("图片工具：在页面上单击或拖拽放置图片")

    # ==================================================================
    # 编辑操作（文字 / 高亮 / 手绘 / 形状 / 图片 / 便签）
    # ==================================================================
    def _apply(self, title: str, page_index: int, func) -> bool:
        """在撤销保护下对某一页执行编辑操作。"""
        if not self.document.is_open:
            return False
        try:
            with self.document.edit() as doc:
                if page_index < 0 or page_index >= doc.page_count:
                    raise PdfError("页面不存在（文档结构可能已变化），请重新操作")
                result = func(doc[page_index])
                if result is False:
                    raise PdfError("操作未生效，请调整参数后重试")
        except PdfError as exc:
            dialogs.error(self, title, str(exc))
            return False
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, title, f"操作失败：\n{exc}")
            return False
        return True

    @staticmethod
    def _short_label(text: str, limit: int = 14) -> str:
        """把过长的文本压成单行短标签（用于对象标记里的中文说明）。"""
        flat = " ".join((text or "").split())
        if len(flat) <= limit:
            return flat
        return flat[: limit - 1] + "…"

    def _clamp_rect(self, page_index: int, rect: tuple[float, float, float, float]) -> pymupdf.Rect:
        """把矩形裁剪进页面范围，保证不会画到页面外。"""
        x0, y0, x1, y1 = (float(v) for v in rect)
        left, right = sorted((x0, x1))
        top, bottom = sorted((y0, y1))
        width, height = self.document.page_size(page_index)
        box_width = min(max(12.0, right - left), width)
        box_height = min(max(10.0, bottom - top), height)
        left = min(max(0.0, left), max(0.0, width - box_width))
        top = min(max(0.0, top), max(0.0, height - box_height))
        return pymupdf.Rect(left, top, left + box_width, top + box_height)

    def _insert_text_box(self, page_index: int, box: pymupdf.Rect, text: str,
                         status: str | None = None) -> bool:
        """把文字写入指定文本框位置（写入页面内容流 + 对象标记，一步撤销）。"""
        settings = self._tools.settings("text")

        def do(page: pymupdf.Page) -> bool:
            # 页面坐标（显示）→ 未旋转页面坐标：PyMuPDF 的写入接口使用后者
            base = overlays.to_base_rect(page, box)
            before = overlays.content_xrefs(page)
            ok = annotations.add_text_box(
                page, base, text,
                font_label=str(settings.get("font_label", "微软雅黑")),
                fontsize=float(settings.get("fontsize", 16.0)),
                color=hex_to_rgb(str(settings.get("color", "#1F2328"))),
                align=str(settings.get("align", "left")),
            )
            if not ok:
                return False
            # 给新增内容流写入对象标记（含原文与样式，便于属性面板改字号 / 颜色 / 字体）
            overlays.tag_new_overlay(
                page, before, kind=overlays.OVERLAY_TEXT, rect_base=base,
                label=f"文字：{MainWindow._short_label(text)}",
                text=text,
                font_label=str(settings.get("font_label", "微软雅黑")),
                fontsize=float(settings.get("fontsize", 16.0)),
                color=str(settings.get("color", "#1F2328")),
                bold=False,
                italic=False,
                opacity=1.0,
            )
            return True

        if self._apply("添加文字", page_index, do):
            if self._tool == "text":
                # 文字工具通常只用一次：插入成功后自动切回“选择”，方便直接拖动 / 调整
                self._set_tool("select")
            self._set_status(status or (
                f"已在第 {page_index + 1} 页添加文字（Ctrl+Z 可撤销；可用“选择”工具拖动 / 框选 / 删除）"
            ))
            self._after_document_changed()
            return True
        return False

    def _on_text_requested(self, page_index: int, rect: tuple[float, float, float, float]) -> None:
        """文字工具：弹出输入框并写入页面。"""
        if not self.document.is_open:
            return
        dialog = dialogs.TextInputDialog(
            self, "添加文字",
            "请输入要插入的文字（支持多行与中文）：",
            placeholder="例如：此处为企业补充说明文字",
        )
        if dialog.exec() != QDialog.Accepted:
            return
        text = dialog.text()
        if not text.strip():
            dialogs.warn(self, "提示", "文字内容为空，未插入")
            return
        box = self._clamp_rect(page_index, rect)
        self._insert_text_box(page_index, box, text)

    def _on_blank_double_clicked(self, page_index: int, point: tuple[float, float]) -> None:
        """选择工具双击空白处：弹出输入框，在双击位置添加文字（一步撤销）。"""
        if not self.document.is_open:
            return
        try:
            if page_index < 0 or page_index >= self.document.page_count:
                return
        except Exception:  # noqa: BLE001
            return
        dialog = dialogs.TextInputDialog(
            self, "添加文字",
            "在双击位置添加文字（支持多行与中文）：",
            placeholder="例如：此处补充说明文字",
        )
        if dialog.exec() != QDialog.Accepted:
            return
        text = dialog.text()
        if not text.strip():
            dialogs.warn(self, "提示", "文字内容为空，未插入")
            return
        x, y = float(point[0]), float(point[1])
        box = self._clamp_rect(page_index, (x, y, x + 180.0, y + 60.0))
        self._insert_text_box(
            page_index, box, text,
            status=f"已在第 {page_index + 1} 页双击处添加文字（Ctrl+Z 可撤销）",
        )

    def _on_smart_shape_requested(self, page_index: int, kind: str,
                                  start: tuple[float, float],
                                  end: tuple[float, float]) -> None:
        """智能笔：按识别结果绘制标准直线 / 圆 / 矩形 / 箭头。"""
        if not self.document.is_open:
            return
        settings = self._tools.settings("smart_pen")
        fill_hex = settings.get("fill")

        def do(page: pymupdf.Page) -> bool:
            return annotations.add_shape(
                page, kind,
                overlays.to_base_point(page, start), overlays.to_base_point(page, end),
                stroke=hex_to_rgb(str(settings.get("stroke", "#1F6FEB"))),
                width=float(settings.get("width", 2.0)),
                fill=hex_to_rgb(str(fill_hex)) if fill_hex else None,
                opacity=float(settings.get("opacity", 1.0)),
            )

        labels = {"line": "直线", "arrow": "箭头", "ellipse": "圆", "rect": "矩形"}
        if self._apply("智能笔绘制", page_index, do):
            self._set_status(
                f"智能笔已绘制标准{labels.get(kind, '图形')}（可用“选择”工具拖动 / 删除）"
            )
            self._after_document_changed()

    def _on_highlight_requested(self, page_index: int, rect: tuple[float, float, float, float]) -> None:
        """高亮工具：按行提取文字矩形并添加高亮批注。"""
        if not self.document.is_open:
            return
        settings = self._tools.settings("highlight")
        box = pymupdf.Rect(*rect)

        def do(page: pymupdf.Page) -> bool:
            base = overlays.to_base_rect(page, box)
            quads = annotations.selection_quads(page, base)
            if not quads:
                quads = [base]
            return annotations.add_highlight(
                page, quads,
                color=hex_to_rgb(str(settings.get("color", "#FFE14D"))),
                opacity=float(settings.get("opacity", 0.45)),
            )

        if self._apply("添加高亮", page_index, do):
            self._set_status("已添加高亮批注（可用“选择”工具拖动 / 删除）")
            self._after_document_changed()

    def _on_ink_requested(self, page_index: int, strokes: list) -> None:
        """画笔工具：添加墨迹批注。"""
        if not self.document.is_open:
            return
        settings = self._tools.settings("ink")

        def do(page: pymupdf.Page) -> bool:
            base_strokes = [
                [overlays.to_base_point(page, point) for point in stroke]
                for stroke in strokes
            ]
            return annotations.add_ink(
                page, base_strokes,
                color=hex_to_rgb(str(settings.get("color", "#D93025"))),
                width=float(settings.get("width", 2.0)),
                opacity=float(settings.get("opacity", 1.0)),
            )

        if self._apply("添加手绘", page_index, do):
            self._set_status("已添加手绘墨迹")
            self._after_document_changed()

    def _on_shape_requested(self, page_index: int, kind: str, start: tuple[float, float],
                            end: tuple[float, float]) -> None:
        """形状工具：添加矩形/椭圆/直线/箭头批注。"""
        if not self.document.is_open:
            return
        settings = self._tools.settings("shape")
        fill_hex = settings.get("fill")

        def do(page: pymupdf.Page) -> bool:
            return annotations.add_shape(
                page, kind,
                overlays.to_base_point(page, start), overlays.to_base_point(page, end),
                stroke=hex_to_rgb(str(settings.get("stroke", "#1F6FEB"))),
                width=float(settings.get("width", 2.0)),
                fill=hex_to_rgb(str(fill_hex)) if fill_hex else None,
                opacity=float(settings.get("opacity", 1.0)),
            )

        if self._apply("添加形状", page_index, do):
            self._set_status("已添加形状（可用“选择”工具拖动 / 删除）")
            self._after_document_changed()

    @staticmethod
    def _image_natural_size(path: str) -> tuple[float, float]:
        """按 96dpi 估算图片的自然尺寸（pt）。"""
        try:
            pix = pymupdf.Pixmap(path)
            return pix.width * 72.0 / 96.0, pix.height * 72.0 / 96.0
        except Exception:  # noqa: BLE001
            return 160.0, 120.0

    def _on_image_requested(self, page_index: int, rect: tuple[float, float, float, float]) -> None:
        """图片工具：插入图片 / 电子签名。"""
        if not self.document.is_open:
            return
        path = self._tools.image_path()
        if not path or not os.path.isfile(path):
            path, _filter = QFileDialog.getOpenFileName(
                self, "选择图片", self._last_dir or "", "图片文件 (*.png *.jpg *.jpeg *.bmp *.gif)"
            )
            if not path:
                return
            self._tools.set_image_path(path)
        x0, y0, x1, y1 = (float(v) for v in rect)
        if x1 - x0 < 2 or y1 - y0 < 2:
            # 单击：按原图尺寸放置
            natural_w, natural_h = self._image_natural_size(path)
            x1, y1 = x0 + natural_w, y0 + natural_h
        width, height = self.document.page_size(page_index)
        box = pymupdf.Rect(x0, y0, x1, y1).normalize()
        # 超出页面时等比缩小
        if box.width > width or box.height > height:
            scale = min(width / max(1.0, box.width), height / max(1.0, box.height))
            box = pymupdf.Rect(box.x0, box.y0, box.x0 + box.width * scale, box.y0 + box.height * scale)
        clamped = self._clamp_rect(page_index, (box.x0, box.y0, box.x1, box.y1))

        def do(page: pymupdf.Page) -> bool:
            base = overlays.to_base_rect(page, clamped)
            before = overlays.content_xrefs(page)
            ok = annotations.insert_image_file(page, base, path)
            if not ok:
                return False
            overlays.tag_new_overlay(
                page, before, kind=overlays.OVERLAY_IMAGE, rect_base=base,
                label=f"图片：{MainWindow._short_label(os.path.basename(path))}",
            )
            return True

        if self._apply("插入图片", page_index, do):
            # 图片工具通常只用一次：插入成功后自动切回“选择”，方便直接调整图片位置 / 大小
            self._set_tool("select")
            self._set_status(
                f"已插入图片：{os.path.basename(path)}（Ctrl+Z 可撤销；可用“选择”工具拖动 / 删除）"
            )
            self._after_document_changed()

    def _on_note_requested(self, page_index: int, point: tuple[float, float]) -> None:
        """便签工具：插入便签批注。"""
        if not self.document.is_open:
            return
        settings = self._tools.settings("note")
        text = str(settings.get("text", "")).strip()
        if not text:
            dialog = dialogs.TextInputDialog(self, "添加便签", "请输入便签内容：", placeholder="例如：这里需要复核")
            if dialog.exec() != QDialog.Accepted:
                return
            text = dialog.text().strip()
            if not text:
                dialogs.warn(self, "提示", "便签内容为空，未添加")
                return

        def do(page: pymupdf.Page) -> bool:
            return annotations.add_note(
                page, overlays.to_base_point(page, point), text,
                color=hex_to_rgb(str(settings.get("color", "#FFC73A"))),
            )

        if self._apply("添加便签", page_index, do):
            # 便签工具通常只用一次：添加成功后自动切回“选择”，方便查看 / 移动便签
            self._set_tool("select")
            self._set_status("已添加便签批注（可用“选择”工具拖动 / 删除）")
            self._after_document_changed()

    def _on_edit_text_requested(self, page_index: int, point: tuple[float, float]) -> None:
        """编辑原有文字工具：点击文字行 → 弹窗修改 → 替换该行文字（可撤销）。"""
        if not self.document.is_open:
            return
        try:
            page = self.document.page(page_index)
            # 点击位置（显示坐标）→ 未旋转页面坐标：文字行命中在后者里计算
            # 按自然段命中（同一段的多行作为整体编辑）
            line = text_edit.paragraph_at(page, overlays.to_base_point(page, point), page_index)
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "编辑文字失败", f"读取页面文字时出错：\n{exc}")
            return
        if line is None:
            dialogs.warn(
                self, "未找到可编辑文字",
                "点击位置没有可修改的文字。\n\n"
                "说明：扫描件或图片中的文字无法直接编辑；请点击文字笔画中心再试。",
            )
            return
        suggested = text_edit.suggest_font_label(line.font, line.flags, line.text)
        dialog = dialogs.EditTextDialog(
            self, page_index + 1, line.text,
            font_label=suggested, fontsize=float(line.size),
            color=text_edit.line_color_hex(line),
        )
        if dialog.exec() != QDialog.Accepted:
            return
        options = dialog.options()
        new_text = str(options.get("text", "")).replace("\r\n", "\n").replace("\r", "\n")
        if new_text == line.text:
            self._set_status("文字未修改")
            return

        def do(page: pymupdf.Page) -> bool:
            current = text_edit.paragraph_at(page, overlays.to_base_point(page, point), page_index)
            if current is None:
                current = text_edit.line_at(page, overlays.to_base_point(page, point), page_index)
            if current is None:
                raise PdfError("目标文字已不存在（文档可能已变化），请重新点击要修改的文字")
            return text_edit.replace_text_line(
                page, current, new_text,
                font_label=options.get("font_label"),
                fontsize=options.get("fontsize"),
                color=options.get("color"),
                fit_width=bool(options.get("fit_width", True)),
            )

        if self._apply("编辑文字", page_index, do):
            # 改文字通常只改一次：替换成功后自动切回“选择”，避免继续点击误改其它文字
            self._set_tool("select")
            if new_text.strip():
                self._set_status(f"已修改第 {page_index + 1} 页原有文字（Ctrl+Z 可撤销）")
            else:
                self._set_status(f"已删除第 {page_index + 1} 页该行文字（Ctrl+Z 可撤销）")
            self._after_document_changed()

    def _on_edit_source_text_requested(self, page_index: int, obj) -> None:
        """选择工具：双击原有文字行 → 弹窗修改该行文字（一步撤销）。"""
        if not self.document.is_open or obj is None:
            return
        if obj.source != overlays.SOURCE_TEXT:
            return
        try:
            line = overlays.find_source_text_line(self.document.doc, obj)
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "编辑文字失败", f"读取页面文字时出错：\n{exc}")
            return
        if line is None:
            dialogs.warn(
                self, "未找到可编辑文字",
                "该文字可能已被移动或删除，请重新选择要修改的文字。",
            )
            return
        suggested = text_edit.suggest_font_label(line.font, line.flags, line.text)
        dialog = dialogs.EditTextDialog(
            self, page_index + 1, line.text,
            font_label=suggested, fontsize=float(line.size),
            color=text_edit.line_color_hex(line),
        )
        if dialog.exec() != QDialog.Accepted:
            return
        options = dialog.options()
        new_text = str(options.get("text", "")).replace("\r\n", "\n").replace("\r", "\n")
        if new_text == line.text:
            self._set_status("文字未修改")
            return

        def do(page: pymupdf.Page) -> bool:
            current = overlays.find_source_text_line(self.document.doc, obj)
            if current is None:
                raise PdfError("目标文字已不存在（文档可能已变化），请重新选择要修改的文字")
            return text_edit.replace_text_line(
                page, current, new_text,
                font_label=options.get("font_label"),
                fontsize=options.get("fontsize"),
                color=options.get("color"),
                fit_width=bool(options.get("fit_width", True)),
            )

        if self._apply("编辑文字", page_index, do):
            # 原行文字已变化：旧对象 key 失效，清空选区（避免选中框指向旧文字）
            self._apply_object_selection([])
            if new_text.strip():
                self._set_status(f"已修改第 {page_index + 1} 页原有文字（Ctrl+Z 可撤销）")
            else:
                self._set_status(f"已删除第 {page_index + 1} 页该行文字（Ctrl+Z 可撤销）")
            self._after_document_changed()

    def _on_edit_overlay_text_requested(self, page_index: int, obj) -> None:
        """选择工具：双击新建的文字框 → 弹窗改文字（保留对象 id / 样式，一步撤销）。"""
        if not self.document.is_open or obj is None:
            return
        if obj.source != overlays.SOURCE_OVERLAY or obj.kind != overlays.OVERLAY_TEXT:
            return
        old_text = str(getattr(obj, "text", "") or "")
        if not old_text.strip():
            self._set_status("该文字对象没有可修改的原文")
            return
        dialog = dialogs.EditTextDialog(
            self, page_index + 1, old_text,
            font_label=str(getattr(obj, "font_label", "") or "微软雅黑"),
            fontsize=float(getattr(obj, "fontsize", 0.0) or 14.0),
            color=str(getattr(obj, "color", "") or "#1F2328"),
        )
        if dialog.exec() != QDialog.Accepted:
            return
        options = dialog.options()
        new_text = str(options.get("text", "")).replace("\r\n", "\n").replace("\r", "\n")
        if new_text == old_text:
            self._set_status("文字未修改")
            return
        if not new_text.strip():
            dialogs.warn(self, "编辑文字", "文字内容不能为空（如要移除对象请按 Delete 删除）")
            return

        def do(page: pymupdf.Page) -> bool:
            return overlays.replace_overlay_text(
                self.document.doc, obj, new_text,
                font_label=options.get("font_label"),
                fontsize=options.get("fontsize"),
                color=options.get("color"),
                fit_width=bool(options.get("fit_width", True)),
            )

        if self._apply("编辑文字", page_index, do):
            self._refresh_selection_rects()
            self._set_status(f"已修改文字对象（Ctrl+Z 可撤销）")
            self._after_document_changed()

    # ==================================================================
    # 选择工具：对象点选 / 框选 / 拖动 / 缩放 / 删除 / 微调
    # ==================================================================
    @staticmethod
    def _object_marks(objects: list[overlays.MovableObject]) -> list:
        """把对象列表转换为画布需要的“选中框”标记（页序号, 矩形, 对象 key）。"""
        return [(obj.page_index, obj.rect, obj.key) for obj in objects]

    def _apply_object_selection(self, objects) -> None:
        """更新当前选中的对象（同步画面选中框与状态栏提示）。"""
        self._selected_objects = [obj for obj in (objects or []) if obj is not None]
        self._page_view.set_selection_marks(self._object_marks(self._selected_objects))
        self._layers.set_selected_keys([obj.key for obj in self._selected_objects])
        self._refresh_properties()
        self._update_char_count()
        if not self._selected_objects:
            self._set_status("已取消选择")
            return
        if len(self._selected_objects) == 1:
            obj = self._selected_objects[0]
            if obj.source == overlays.SOURCE_TEXT:
                self._set_status(f"已选中：{obj.label}（按住拖动可移动 · 双击改文字 · 拖角缩放 · Delete 删除）")
            elif obj.source == overlays.SOURCE_IMAGE:
                self._set_status(f"已选中：{obj.label}（按住拖动可移动 · 拖角缩放 · Delete 删除）")
            elif obj.source == overlays.SOURCE_SHAPE:
                self._set_status(f"已选中：{obj.label}（按住拖动可移动 · 拖角缩放 · Delete 删除）")
            elif obj.source == overlays.SOURCE_OVERLAY and obj.kind == overlays.OVERLAY_TEXT:
                self._set_status(
                    f"已选中：{obj.label}（按住拖动可移动 · 双击改文字 · 拖角缩放 · Delete 删除 · WASD/方向键微调）"
                )
            else:
                self._set_status(f"已选中：{obj.label}（按住拖动可移动 · 拖角缩放 · Delete 删除 · WASD/方向键微调）")
            return
        self._set_status(
            f"已选中 {len(self._selected_objects)} 个对象（按住拖动整组移动 · 拖角缩放单个对象 · Delete 一次删除）"
        )

    def _refresh_selection_rects(self) -> None:
        """重新扫描选中对象所在页：同步最新包围盒，并剔除已不存在的对象。"""
        if not self._selected_objects:
            self._page_view.set_selection_marks([])
            return
        if not self.document.is_open:
            return
        try:
            doc = self.document.doc
        except Exception:  # noqa: BLE001
            return
        fresh: dict[tuple, overlays.MovableObject] = {}
        # 选区含原有文字 / 图片时必须扫描“可选择对象全集”，否则原有对象会被当成
        # “已不存在”而从选区剔除（普通 overlay / 批注拖动只扫可移动对象更快）
        need_sources = any(
            obj.source in overlays.ORIG_SOURCES for obj in self._selected_objects
        )
        for page_index in sorted({obj.page_index for obj in self._selected_objects}):
            try:
                if need_sources:
                    page_objects = overlays.list_selectable_objects(doc, page_index)
                else:
                    page_objects = overlays.list_movable_objects(doc, page_index)
                for obj in page_objects:
                    fresh[obj.key] = obj
            except Exception:  # noqa: BLE001 - 单页扫描失败不影响其它页
                continue
        updated = [fresh[obj.key] for obj in self._selected_objects if obj.key in fresh]
        self._selected_objects = updated
        self._page_view.set_selection_marks(self._object_marks(updated))

    def _on_object_clicked(self, page_index: int, obj, extend: bool) -> None:
        """选择工具：点选对象；Shift / Ctrl 加选或减选。"""
        if not self.document.is_open or obj is None:
            return
        current = list(self._selected_objects)
        keys = {item.key for item in current}
        if extend:
            if obj.key in keys:
                current = [item for item in current if item.key != obj.key]
            else:
                current.append(obj)
        elif obj.key not in keys:
            # 点已选中的对象时保持整组选区，便于多选后整组拖动
            current = [obj]
        self._apply_object_selection(current)

    def _on_canvas_selection_cleared(self) -> None:
        """选择工具：点击空白处 → 取消选择（该页仍会被设为当前页）。"""
        if not self._selected_objects:
            return
        self._apply_object_selection([])

    def _on_rubber_band_selected(self, page_index: int, rect, extend: bool) -> None:
        """选择工具：框选 → 选中与选框相交的新建对象 / 批注 / 原有文字与图片（Shift 追加）。"""
        if not self.document.is_open:
            return
        try:
            objects = overlays.list_selectable_objects(self.document.doc, page_index)
        except Exception:  # noqa: BLE001
            objects = []
        hits = overlays.objects_in_rect(objects, rect)
        if extend:
            keys = {item.key for item in self._selected_objects}
            merged = list(self._selected_objects) + [item for item in hits if item.key not in keys]
            self._apply_object_selection(merged)
            return
        self._apply_object_selection(hits)   # 空选框时清空选择

    def _on_object_drag_started(self) -> None:
        """开始拖动选中对象：进入实时编辑（此时还不产生撤销步骤）。"""
        if not self.document.is_open or not self._selected_objects:
            return
        self._drag_origin_objects = []
        self._drag_adopted_source = False
        try:
            started = self.document.begin_live_edit()
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "移动对象失败", f"无法开始拖动：\n{exc}")
            return
        self._live_drag_active = bool(started)
        self._live_drag_changed = False
        self._drag_total_dx = 0.0
        self._drag_total_dy = 0.0
        self._drag_applied_dx = 0.0
        self._drag_applied_dy = 0.0
        # 原有文字 / 图片：先在原地转成 overlay 对象（撤销快照已在转换前拍下，
        # 松手拖回原位 / 取消时直接恢复原文档字节；转换本身不单独产生撤销步）
        if self._live_drag_active and any(
            obj.source in overlays.ORIG_SOURCES for obj in self._selected_objects
        ):
            before = list(self._selected_objects)
            try:
                adopted = self._adopt_source_targets(self.document.doc, before)
            except Exception as exc:  # noqa: BLE001
                # 批量转换失败可能已部分改写文档：取消实时编辑恢复进入时的快照，
                # 放弃本次拖动（不把半改状态提交为撤销步）
                try:
                    self.document.cancel_live_edit()
                except Exception:  # noqa: BLE001
                    pass
                self._live_drag_active = False
                self._drag_origin_objects = []
                self._drag_adopted_source = False
                self._drag_start_objects = []
                self._refresh_selection_rects()
                self._page_view.canvas().update()
                dialogs.error(self, "移动对象失败", f"转换原有对象时发生错误：\n{exc}")
                return
            if adopted and adopted != before:
                self._drag_origin_objects = before
                self._drag_adopted_source = True
                self._selected_objects = adopted
                self._page_view.set_selection_marks(self._object_marks(adopted))
                self._layers.set_selected_keys([obj.key for obj in adopted])
                self._refresh_properties()
                self._update_char_count()
                self.document.touch_live_edit()
        # 冻结拖动起点：吸附用“起点 + 累计位移”的绝对位置计算，保证对称可逆
        self._drag_start_objects = list(self._selected_objects)

    @staticmethod
    def _adopt_source_targets(doc, objects) -> list[overlays.MovableObject]:
        """把列表中的原有对象原地转成 overlay 对象（其他对象原样保留，未转成者剔除）。

        Raises:
            转换失败时向上抛出（文档可能已被部分改写）：调用方必须回滚当前事务
            （``edit()`` 上下文或实时编辑的 ``cancel_live_edit()``）。
        """
        selected = [obj for obj in (objects or []) if obj is not None]
        if not any(obj.source in overlays.ORIG_SOURCES for obj in selected):
            return selected
        mapping = overlays.adopt_source_objects(doc, selected)
        result: list[overlays.MovableObject] = []
        for obj in selected:
            if obj.source in overlays.ORIG_SOURCES:
                new_obj = mapping.get(obj.key)
                if new_obj is not None:
                    result.append(new_obj)
            else:
                result.append(obj)
        return result

    def _drag_returned_to_origin(self) -> bool:
        """本次拖动（含原有对象转换）结束时，所有选中对象是否都回到拖动起点。

        容差 0.2pt：比 ``overlays.MOVE_EPS``（1e-4pt）宽一个数量级以吸收鼠标取整 /
        坐标四舍五入，但不会把 0.3pt 的真实位移误判成“未移动”而回滚。
        """
        if not self._drag_adopted_source or not self._drag_origin_objects:
            return False
        if len(self._drag_origin_objects) != len(self._selected_objects):
            return False
        for before, after in zip(self._drag_origin_objects, self._selected_objects):
            if before.page_index != after.page_index:
                return False
            for old_value, new_value in zip(before.rect, after.rect):
                if abs(float(old_value) - float(new_value)) > 0.2:
                    return False
        return True

    def _restore_drag_origin_selection(self) -> None:
        """取消拖动 / 拖回原位后：把选区还原为拖动开始前的原有对象。"""
        origin = list(self._drag_origin_objects)
        if origin:
            self._selected_objects = origin
        self._refresh_selection_rects()
        self._drag_origin_objects = []
        self._drag_adopted_source = False

    def _on_object_drag_moved(self, dx: float, dy: float) -> None:
        """拖动中：实时平移选中对象（含吸附）并让画布重绘参考线（松手后一步撤销）。

        采用“起始位置 + 累计位移 → 吸附后的绝对位置 → 只补差值”的方式移动，
        使对象位置只取决于当前累计位移；拖出去再拖回原位时不会累积吸附误差。
        """
        if not self._live_drag_active or not self._selected_objects:
            return
        self._drag_total_dx += float(dx)
        self._drag_total_dy += float(dy)
        start_objects = self._drag_start_objects or list(self._selected_objects)
        try:
            snap_dx, snap_dy, guides = overlays.snap_offset(
                self.document.doc, start_objects,
                self._drag_total_dx, self._drag_total_dy, self._snap_threshold,
            )
        except Exception:  # noqa: BLE001 - 吸附失败不影响拖动
            snap_dx, snap_dy, guides = self._drag_total_dx, self._drag_total_dy, []
        move_dx = snap_dx - self._drag_applied_dx
        move_dy = snap_dy - self._drag_applied_dy
        # 与 move_objects 内部一致地先做边界裁剪，再用裁剪后的位移同时用于移动与账本累加：
        # 否则对象撞到页面边界被裁剪后，账本会超前于真实位置，反向拖动时产生永久漂移。
        movable = [
            o for o in self._selected_objects
            if o is not None and not getattr(o, "hidden", False) and not getattr(o, "locked", False)
        ]
        if movable:
            move_dx, move_dy = overlays.clamp_delta(self.document.doc, movable, move_dx, move_dy)
        page_index = self._selected_objects[0].page_index if self._selected_objects else -1
        self._page_view.canvas().set_snap_guides(
            [(page_index, orientation, pos) for orientation, pos in guides] if guides else []
        )
        try:
            moved = overlays.move_objects(self.document.doc, self._selected_objects,
                                          move_dx, move_dy)
        except Exception as exc:  # noqa: BLE001
            self._abort_live_drag()
            dialogs.error(self, "移动对象失败", f"移动对象时发生错误：\n{exc}")
            return
        if moved <= 0:
            return
        self._drag_applied_dx += move_dx
        self._drag_applied_dy += move_dy
        if self.document.touch_live_edit():
            self._live_drag_changed = True
        self._refresh_selection_rects()
        self._page_view.canvas().update()

    def _on_object_drag_finished(self) -> None:
        """松开鼠标：把整次拖动提交为一步撤销。"""
        if not self._live_drag_active:
            return
        self._live_drag_active = False
        if self._drag_returned_to_origin():
            # 原有文字 / 图片被转成 overlay 后又被拖回起点：撤销实时编辑恢复原文档字节，
            # 不以“重写过的同位置新对象”占一步撤销
            try:
                self.document.cancel_live_edit()
            except Exception as exc:  # noqa: BLE001
                dialogs.error(self, "移动对象失败", f"提交移动时发生错误：\n{exc}")
                self._drag_origin_objects = []
                self._drag_adopted_source = False
                self._refresh_selection_rects()
                return
            self._restore_drag_origin_selection()
            self._page_view.canvas().update()
            self._set_status("对象位置未改变")
            return
        self._drag_origin_objects = []
        self._drag_adopted_source = False
        try:
            changed = self.document.commit_live_edit()
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "移动对象失败", f"提交移动时发生错误：\n{exc}")
            self._refresh_selection_rects()
            return
        self._refresh_selection_rects()
        count = len(self._selected_objects)
        if changed:
            self._after_document_changed()
            self._set_status(f"已移动 {count} 个对象（Ctrl+Z 可撤销）")
        else:
            self._page_view.canvas().update()
            self._set_status("对象位置未改变")

    def _on_object_drag_cancelled(self) -> None:
        """拖动中按 Esc：放弃本次移动，对象回到原位（不产生撤销步骤）。"""
        if not self._live_drag_active:
            return
        self._live_drag_active = False
        try:
            self.document.cancel_live_edit()
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "取消移动失败", f"恢复对象位置时发生错误：\n{exc}")
            return
        if self._drag_adopted_source:
            self._restore_drag_origin_selection()
        else:
            self._refresh_selection_rects()
        self._page_view.canvas().update()
        self._set_status("已取消移动，对象回到原位")

    # ==================================================================
    # 选择工具：拖角缩放（一次手势一步撤销；拖回起始尺寸 / Esc 恢复原字节）
    # ==================================================================
    def _find_selected_object(self, key) -> overlays.MovableObject | None:
        """按 key 在当前选区里找对象。"""
        if key is None:
            return None
        for obj in self._selected_objects:
            if obj is not None and obj.key == key:
                return obj
        return None

    @staticmethod
    def _rect_close_to(a, b, tol: float = overlays.RESIZE_EPS) -> bool:
        """两个包围盒是否在容差内相同（用于判定“拖回起始尺寸”）。"""
        if a is None or b is None or len(a) < 4 or len(b) < 4:
            return False
        return all(abs(float(a[i]) - float(b[i])) <= tol for i in range(4))

    def _on_object_resize_started(self, page_index: int, key, corner: str) -> None:
        """开始拖角缩放：进入实时编辑（此时还未产生撤销步骤）。"""
        if not self.document.is_open:
            return
        target = self._find_selected_object(key)
        if target is None:
            return
        try:
            started = self.document.begin_live_edit()
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "缩放对象失败", f"无法开始缩放：\n{exc}")
            return
        if not started:
            return
        self._live_resize_active = True
        self._live_resize_changed = False
        self._resize_corner = corner if corner in overlays.RESIZE_CORNERS else "se"
        self._resize_origin_objects = list(self._selected_objects)
        self._resize_origin_target = target
        self._resize_start_object = target
        self._resize_start_rect = tuple(float(v) for v in target.rect[:4])
        self._resize_total_dx = 0.0
        self._resize_total_dy = 0.0
        self._resize_adopted_source = False

    def _adopt_resize_target(self, target: overlays.MovableObject):
        """把被缩放的原有对象单独原地转成 overlay（其它选中对象保持原样）。"""
        try:
            mapping = overlays.adopt_source_objects(self.document.doc, [target])
        except Exception as exc:  # noqa: BLE001
            self._abort_live_resize()
            dialogs.error(self, "缩放对象失败", f"转换原有对象时发生错误：\n{exc}")
            return False, None
        new_obj = mapping.get(target.key)
        if new_obj is None:
            self._abort_live_resize()
            dialogs.error(self, "缩放对象失败", "转换原有对象失败：未找到转换后的对象")
            return False, None
        self._resize_start_object = new_obj
        self._resize_adopted_source = True
        updated = [new_obj if (o is not None and o.key == target.key) else o
                   for o in self._selected_objects]
        self._selected_objects = updated
        self._page_view.set_selection_marks(self._object_marks(updated))
        self._layers.set_selected_keys([obj.key for obj in updated if obj is not None])
        self._refresh_properties()
        self._update_char_count()
        if self.document.touch_live_edit():
            self._live_resize_changed = True
        return True, new_obj

    def _on_object_resize_moved(self, dx: float, dy: float, shift: bool) -> None:
        """拖动中：按“起始位置 + 累计位移”计算新包围盒并实时缩放（松手才提交一步撤销）。"""
        if not self._live_resize_active or self._resize_start_object is None:
            return
        self._resize_total_dx += float(dx)
        self._resize_total_dy += float(dy)
        start_obj = self._resize_start_object
        start_rect = self._resize_start_rect or tuple(float(v) for v in start_obj.rect[:4])
        page_index = int(start_obj.page_index)
        bounds = None
        try:
            page = self.document.doc[page_index]
            bounds = (0.0, 0.0, float(page.rect.width), float(page.rect.height))
        except Exception:  # noqa: BLE001
            bounds = None
        min_w, min_h = overlays.resize_min_size(start_obj)
        keep_aspect = overlays.resize_keep_aspect(start_obj, bool(shift))
        new_rect = overlays.resize_rect(
            start_rect, self._resize_corner, self._resize_total_dx, self._resize_total_dy,
            min_width=min_w, min_height=min_h, keep_aspect=keep_aspect, bounds=bounds,
        )
        if self._rect_close_to(new_rect, start_rect):
            # 拖回起始尺寸：恢复实时编辑前快照（后续再拖开会重新转换 / 缩放）
            if self._live_resize_changed:
                self._reset_resize_to_origin()
            return
        target = self._resize_start_object
        if target is None:
            return
        if target.source in overlays.ORIG_SOURCES:
            ok, adopted = self._adopt_resize_target(target)
            if not ok or adopted is None:
                return
            target = adopted
        current = self._find_selected_object(target.key)
        if current is None:
            return
        try:
            resized = overlays.resize_object(self.document.doc, current, new_rect)
        except Exception as exc:  # noqa: BLE001
            self._abort_live_resize()
            dialogs.error(self, "缩放对象失败", f"缩放对象时发生错误：\n{exc}")
            return
        if not resized:
            return
        if self.document.touch_live_edit():
            self._live_resize_changed = True
        self._refresh_selection_rects()
        self._page_view.canvas().update()

    def _reset_resize_to_origin(self) -> None:
        """拖回起始尺寸：取消并重新开始实时编辑（文档恢复到手势前字节）。"""
        try:
            self.document.cancel_live_edit()
            self.document.begin_live_edit()
        except Exception:  # noqa: BLE001
            pass
        self._live_resize_changed = False
        if self._resize_adopted_source:
            self._resize_adopted_source = False
            self._selected_objects = list(self._resize_origin_objects)
            if self._resize_origin_target is not None:
                self._resize_start_object = self._resize_origin_target
        self._page_view.set_selection_marks(self._object_marks(self._selected_objects))
        self._refresh_selection_rects()
        self._page_view.canvas().update()

    def _on_object_resize_finished(self) -> None:
        """松开鼠标：把整次缩放提交为一步撤销（尺寸未变化则不占步不置脏）。"""
        if not self._live_resize_active:
            return
        self._live_resize_active = False
        if not self._live_resize_changed:
            try:
                self.document.cancel_live_edit()
            except Exception as exc:  # noqa: BLE001
                dialogs.error(self, "缩放对象失败", f"提交缩放时发生错误：\n{exc}")
            self._cleanup_resize_state(restore_selection=True)
            self._page_view.canvas().update()
            self._set_status("对象尺寸未改变")
            return
        changed = False
        try:
            changed = self.document.commit_live_edit()
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "缩放对象失败", f"提交缩放时发生错误：\n{exc}")
            self._cleanup_resize_state(restore_selection=True)
            self._refresh_selection_rects()
            return
        self._cleanup_resize_state(restore_selection=False)
        self._refresh_selection_rects()
        if changed:
            self._after_document_changed()
            self._set_status("已缩放对象（Ctrl+Z 可撤销）")
        else:
            self._page_view.canvas().update()
            self._set_status("对象尺寸未改变")

    def _on_object_resize_cancelled(self) -> None:
        """缩放中按 Esc：放弃本次缩放，对象恢复到原尺寸（不产生撤销步骤）。"""
        if not self._live_resize_active:
            return
        self._live_resize_active = False
        try:
            self.document.cancel_live_edit()
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "取消缩放失败", f"恢复对象尺寸时发生错误：\n{exc}")
            return
        self._cleanup_resize_state(restore_selection=True)
        self._page_view.canvas().update()
        self._set_status("已取消缩放，对象恢复原尺寸")

    def _cleanup_resize_state(self, restore_selection: bool) -> None:
        """清理缩放手势状态；需要时把选区还原为缩放前的对象。"""
        if restore_selection:
            if self._resize_adopted_source and self._resize_origin_objects:
                self._selected_objects = list(self._resize_origin_objects)
            self._page_view.set_selection_marks(self._object_marks(self._selected_objects))
            self._refresh_selection_rects()
        self._live_resize_changed = False
        self._resize_start_object = None
        self._resize_origin_target = None
        self._resize_origin_objects = []
        self._resize_start_rect = None
        self._resize_corner = "se"
        self._resize_total_dx = 0.0
        self._resize_total_dy = 0.0
        self._resize_adopted_source = False

    def _abort_live_resize(self) -> None:
        """兜底放弃进行中的缩放（切换工具 / 意外错误时调用，不弹窗、不留撤销记录）。"""
        if not self._live_resize_active:
            return
        self._live_resize_active = False
        try:
            self.document.cancel_live_edit()
        except Exception:  # noqa: BLE001
            pass
        canvas = self._page_view.canvas()
        abort = getattr(canvas, "abort_object_gesture", None)
        if callable(abort):
            abort()
        self._cleanup_resize_state(restore_selection=True)
        canvas.update()

    def _abort_live_drag(self) -> None:
        """兜底放弃进行中的拖动（切换工具 / 意外错误时调用，不弹窗、不留撤销记录）。"""
        if not self._live_drag_active:
            return
        self._live_drag_active = False
        try:
            self.document.cancel_live_edit()
        except Exception:  # noqa: BLE001
            pass
        canvas = self._page_view.canvas()
        abort = getattr(canvas, "abort_object_gesture", None)
        if callable(abort):
            abort()
        if self._drag_adopted_source:
            self._restore_drag_origin_selection()
        else:
            self._refresh_selection_rects()
        canvas.update()

    def _delete_selected_objects(self) -> None:
        """选择工具：删除全部选中对象（一次撤销步骤）。"""
        if not self.document.is_open:
            return
        if not self._selected_objects:
            self._set_status("没有选中任何对象：在“选择”工具下点击或框选对象")
            return
        targets = list(self._selected_objects)
        try:
            with self.document.edit() as doc:
                removed = overlays.delete_objects(doc, targets)
                if removed <= 0:
                    raise PdfError("选中的对象已不存在，无法删除")
        except PdfError as exc:
            dialogs.warn(self, "删除对象", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "删除对象失败", f"删除对象时发生错误：\n{exc}")
            return
        self._selected_objects = []
        self._page_view.set_selection_marks([])
        self._after_document_changed()
        self._set_status(f"已删除 {removed} 个对象（Ctrl+Z 可撤销）")

    def _nudge_selected_objects(self, dx: float, dy: float) -> None:
        """选择工具：方向键微调选中对象（1pt / Shift 10pt，走统一撤销与页面边界裁剪）。"""
        if not self.document.is_open or not self._selected_objects:
            return
        targets = list(self._selected_objects)
        try:
            delta = overlays.clamp_delta(self.document.doc, targets, float(dx), float(dy))
        except Exception:  # noqa: BLE001
            delta = (float(dx), float(dy))
        if abs(delta[0]) < overlays.MOVE_EPS and abs(delta[1]) < overlays.MOVE_EPS:
            self._set_status("对象已到页面边界，无法继续移动")
            return
        try:
            with self.document.edit() as doc:
                # 原有文字 / 图片先在同一撤销步内原地转成 overlay 对象，再统一平移
                targets = self._adopt_source_targets(doc, targets)
                moved = overlays.move_objects(doc, targets, delta[0], delta[1]) if targets else 0
                if moved <= 0:
                    raise PdfError("选中的对象已不存在，无法移动")
        except PdfError as exc:
            dialogs.warn(self, "移动对象", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "移动对象失败", f"移动对象时发生错误：\n{exc}")
            return
        # 被微调的原有对象此时已是新 overlay 对象：同步选区，后续可继续微调 / 拖动
        self._selected_objects = list(targets)
        self._refresh_selection_rects()
        self._after_document_changed()
        self._set_status(f"已移动 {len(self._selected_objects)} 个对象（Ctrl+Z 可撤销）")

    # ==================================================================
    # 对齐 / 分布 / 图层 / 属性 / 字数
    # ==================================================================
    def _require_object_selection(self, min_count: int = 1) -> bool:
        """对象操作前置校验：文档已打开且选中足够对象。"""
        if not self.document.is_open:
            dialogs.warn(self, "提示", "请先打开一个 PDF 文件")
            return False
        if len(self._selected_objects) < min_count:
            dialogs.warn(self, "提示", f"请先用“选择”工具框选同页至少 {min_count} 个对象")
            return False
        return True

    def _on_align_requested(self, mode: str) -> None:
        """选择工具面板：对齐多选对象。"""
        if not self._require_object_selection(2):
            return
        targets = list(self._selected_objects)
        try:
            with self.document.edit() as doc:
                moved = overlays.align_objects(doc, targets, mode)
                if moved <= 0:
                    raise PdfError("对齐未生效：请确认选中了同页多个可移动对象")
        except PdfError as exc:
            dialogs.warn(self, "对齐对象", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "对齐失败", f"对齐对象时发生错误：\n{exc}")
            return
        self._set_status(f"已对齐 {len(targets)} 个对象（Ctrl+Z 可撤销）")
        self._after_document_changed()

    def _on_distribute_requested(self, axis: str) -> None:
        """选择工具面板：等间距分布多选对象。"""
        if not self._require_object_selection(3):
            return
        targets = list(self._selected_objects)
        try:
            with self.document.edit() as doc:
                moved = overlays.distribute_objects(doc, targets, axis)
                if moved <= 0:
                    raise PdfError("分布未生效：请确认选中了同页 3 个及以上可移动对象")
        except PdfError as exc:
            dialogs.warn(self, "分布对象", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "分布失败", f"分布对象时发生错误：\n{exc}")
            return
        label = "水平" if axis == "horizontal" else "垂直"
        self._set_status(f"已完成{label}等距分布（Ctrl+Z 可撤销）")
        self._after_document_changed()

    def _on_layer_object_selected(self, obj) -> None:
        """图层列表点选 → 同步主画布选中。"""
        if not self.document.is_open or obj is None:
            return
        self._apply_object_selection([obj])

    def _on_layer_visibility(self, obj, visible: bool) -> None:
        """图层列表勾选显隐。"""
        if not self.document.is_open or obj is None:
            return
        try:
            with self.document.edit() as doc:
                if not overlays.set_object_hidden(doc, obj, not visible):
                    raise PdfError("对象已不存在或无法修改")
        except PdfError as exc:
            dialogs.warn(self, "显隐对象", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "显隐对象失败", f"切换对象可见性时发生错误：\n{exc}")
            return
        self._set_status("已" + ("显示" if visible else "隐藏") + f"对象：{obj.label}")
        self._after_document_changed()

    def _on_layer_lock(self, obj, locked: bool) -> None:
        """图层列表锁定 / 解锁。"""
        if not self.document.is_open or obj is None:
            return
        try:
            with self.document.edit() as doc:
                if not overlays.set_object_locked(doc, obj, locked):
                    raise PdfError("对象已不存在或无法修改")
        except PdfError as exc:
            dialogs.warn(self, "锁定对象", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "锁定对象失败", f"切换对象锁定时发生错误：\n{exc}")
            return
        self._set_status("已" + ("锁定" if locked else "解锁") + f"对象：{obj.label}")
        self._after_document_changed()

    def _on_layer_move_up(self, obj) -> None:
        """图层列表上移一层。"""
        self._reorder_object(obj, 1)

    def _on_layer_move_down(self, obj) -> None:
        """图层列表下移一层。"""
        self._reorder_object(obj, -1)

    def _reorder_object(self, obj, direction: int) -> None:
        """上移 / 下移对象层级。"""
        if not self.document.is_open or obj is None:
            return
        try:
            with self.document.edit() as doc:
                if not overlays.reorder_object(doc, obj, direction):
                    raise PdfError("已是" + ("最上层" if direction > 0 else "最底层") + "，或对象已不存在")
        except PdfError as exc:
            dialogs.warn(self, "调整层级", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "调整层级失败", f"调整对象层级时发生错误：\n{exc}")
            return
        self._set_status("已" + ("上移" if direction > 0 else "下移") + "对象层级（Ctrl+Z 可撤销）")
        self._after_document_changed()

    def _on_property_apply(self, target, payload: dict) -> None:
        """属性面板应用修改。"""
        if not self.document.is_open:
            dialogs.warn(self, "提示", "请先打开一个 PDF 文件")
            return
        multi = isinstance(target, (list, tuple))
        objects = list(target) if multi else [target]
        objects = [obj for obj in objects if obj is not None]
        if not objects:
            return
        # 原有文字 / 原有图片不支持在属性面板改样式：单独选中时给出操作提示，多选时自动跳过
        objects = [obj for obj in objects if obj.source not in overlays.ORIG_SOURCES]
        if not objects:
            dialogs.warn(
                self, "属性不可修改",
                "原有文字 / 原有图片不支持在此修改属性。\n\n"
                "· 原有文字：双击（或“改文字”工具）修改内容；按住拖动可移动位置。\n"
                "· 原有图片：按住拖动可移动位置；Delete 删除。",
            )
            return
        applied = 0
        try:
            with self.document.edit() as doc:
                for obj in objects:
                    if multi:
                        ok = overlays.set_object_opacity(doc, obj, float(payload.get("opacity", 1.0)))
                    elif obj.source == overlays.SOURCE_ANNOT:
                        ok = overlays.set_object_annot_style(
                            doc, obj,
                            stroke=payload.get("stroke"),
                            fill=payload.get("fill"),
                            width=payload.get("width"),
                            opacity=payload.get("opacity"),
                        )
                    elif obj.kind == overlays.OVERLAY_TEXT:
                        ok = True
                        if payload.get("opacity") is not None:
                            ok = overlays.set_object_opacity(doc, obj, float(payload.get("opacity", 1.0)))
                        # 先改透明度（旧 xref），再重写文字（会保留透明度）；旧版无 text 时重写失败
                        style_ok = overlays.set_object_text_style(
                            doc, obj,
                            font_label=payload.get("font_label"),
                            fontsize=payload.get("fontsize"),
                            color=payload.get("color"),
                            bold=payload.get("bold"),
                            italic=payload.get("italic"),
                        )
                        ok = ok or style_ok
                    else:
                        ok = overlays.set_object_opacity(doc, obj, float(payload.get("opacity", 1.0)))
                    if ok:
                        applied += 1
                if applied <= 0:
                    raise PdfError("属性未应用：对象已不存在、旧版文字未保存原文或类型不支持")
        except PdfError as exc:
            dialogs.warn(self, "修改属性", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "修改属性失败", f"修改对象属性时发生错误：\n{exc}")
            return
        self._set_status(f"已更新 {applied} 个对象的属性（Ctrl+Z 可撤销）")
        self._after_document_changed()

    # ==================================================================
    # 水印
    # ==================================================================
    def _resolve_scope(self, payload: dict) -> list[int]:
        """根据水印面板的范围设置解析出页面序号列表。"""
        scope = str(payload.get("scope", "all"))
        count = self.document.page_count
        if scope == "all":
            return list(range(count))
        if scope == "current":
            return [max(0, min(self._current_page, count - 1))]
        groups = parse_page_ranges(str(payload.get("range", "")), count)
        result: list[int] = []
        for group in groups:
            result.extend(group)
        return sorted(set(result))

    def _on_watermark_requested(self, payload: dict) -> None:
        """应用文字 / 图片水印。"""
        if not self.document.is_open:
            dialogs.warn(self, "提示", "请先打开一个 PDF 文件")
            return
        kind = str(payload.get("kind", "text"))
        if kind == "image" and not str(payload.get("image_path", "")):
            dialogs.warn(self, "提示", "请先选择水印图片")
            return
        try:
            page_indices = self._resolve_scope(payload)
        except PdfError as exc:
            dialogs.warn(self, "提示", str(exc))
            return

        touched = 0
        try:
            with self.document.edit() as doc:
                if kind == "text":
                    options = watermark_core.TextWatermark(
                        text=str(payload.get("text", "")),
                        font_label=str(payload.get("font_label", "微软雅黑 粗体")),
                        font_size=float(payload.get("font_size", 48.0)),
                        color=hex_to_rgb(str(payload.get("color", "#FF5C38"))),
                        opacity=float(payload.get("opacity", 0.18)),
                        angle=float(payload.get("angle", -35.0)),
                        tile=bool(payload.get("tile", True)),
                        position=str(payload.get("position", "center")),
                    )
                    touched = watermark_core.add_text_watermark(doc, page_indices, options)
                else:
                    options = watermark_core.ImageWatermark(
                        image_path=str(payload.get("image_path", "")),
                        opacity=float(payload.get("opacity", 0.25)),
                        scale=float(payload.get("scale", 0.45)),
                        position=str(payload.get("position", "center")),
                        tile=bool(payload.get("tile", False)),
                        rotate=int(payload.get("rotate", 0)),
                    )
                    touched = watermark_core.add_image_watermark(doc, page_indices, options)
                if touched <= 0:
                    raise PdfError("没有页面被添加水印，请检查应用范围")
        except ValueError as exc:
            dialogs.warn(self, "水印参数有误", str(exc))
            return
        except PdfError as exc:
            dialogs.error(self, "添加水印失败", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "添加水印失败", f"添加水印时发生意外错误：\n{exc}")
            return

        self._set_status(f"已为 {touched} 页添加水印（Ctrl+Z 可撤销）")
        self._after_document_changed()

    # ==================================================================
    # 撤销 / 重做
    # ==================================================================
    def undo(self) -> None:
        """撤销。"""
        if not self.document.is_open:
            return
        try:
            done = self.document.undo()
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "撤销失败", f"撤销时发生错误：\n{exc}")
            return
        if not done:
            self._set_status("没有可撤销的操作")
            return
        self._set_status("已撤销")
        self._after_document_changed()

    def redo(self) -> None:
        """重做。"""
        if not self.document.is_open:
            return
        try:
            done = self.document.redo()
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "重做失败", f"重做时发生错误：\n{exc}")
            return
        if not done:
            self._set_status("没有可重做的操作")
            return
        self._set_status("已重做")
        self._after_document_changed()

    # ==================================================================
    # 页面管理
    # ==================================================================
    def _page_selection(self) -> list[int]:
        """当前要操作的页面集合：缩略图多选优先，否则当前页。"""
        selected = self._thumbnails.selected_pages()
        if selected:
            return [p for p in selected if 0 <= p < self.document.page_count]
        return [self._current_page]

    @staticmethod
    def _format_pages(pages: list[int]) -> str:
        """把页序号列表格式化为人读文本（1 基）。"""
        numbers = [p + 1 for p in pages]
        if len(numbers) <= 6:
            return "、".join(str(n) for n in numbers)
        return "、".join(str(n) for n in numbers[:6]) + "…"

    def rotate_pages(self, degrees: int) -> None:
        """旋转选中页。"""
        if not self.document.is_open:
            return
        pages = self._page_selection()
        try:
            self.document.rotate_pages(pages, degrees)
        except PdfError as exc:
            dialogs.error(self, "旋转失败", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "旋转失败", f"旋转页面时发生错误：\n{exc}")
            return
        direction = "右" if degrees > 0 else "左"
        self._set_status(f"已向{direction}旋转 {len(pages)} 页")
        self._after_document_changed()

    def delete_pages(self) -> None:
        """删除选中页。"""
        if not self.document.is_open:
            return
        pages = self._page_selection()
        if len(pages) >= self.document.page_count:
            dialogs.warn(self, "无法删除", "不能删除全部页面，文档至少需要保留 1 页。")
            return
        if not dialogs.confirm(self, "删除页面", f"确定要删除第 {self._format_pages(pages)} 页吗？\n（删除后可用 Ctrl+Z 撤销）"):
            return
        try:
            self.document.delete_pages(pages)
        except PdfError as exc:
            dialogs.error(self, "删除失败", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "删除失败", f"删除页面时发生错误：\n{exc}")
            return
        self._thumbnails.select_pages([])
        self._set_status(f"已删除 {len(pages)} 页（Ctrl+Z 可撤销）")
        self._after_document_changed()

    def move_pages(self, delta: int) -> None:
        """上移 / 下移选中页。"""
        if not self.document.is_open or int(delta) == 0:
            return
        pages = sorted(self._page_selection())
        step = -1 if delta < 0 else 1
        try:
            moved = self.document.move_pages(pages, delta)
        except PdfError as exc:
            dialogs.error(self, "移动失败", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "移动失败", f"移动页面时发生错误：\n{exc}")
            return
        if not moved:
            return
        moved = [int(p) for p in moved]
        if moved == pages:
            # 被边界挡住 / 没有页面真正位移：核心层未改动文档，这里只给提示，
            # 不改选中态、不刷新界面、不写“已上移/下移”
            self._set_status("已是第一页，无法继续上移" if delta < 0 else "已是最后一页，无法继续下移")
            return
        # 被移动的页面（含当前页）在移动后跟随到新位置
        mapping = {old: new for old, new in zip(pages, moved)}
        current_moved = self._current_page in mapping
        if current_moved:
            self._current_page = mapping[self._current_page]
        self._after_document_changed()
        # 统一刷新后再设置选中态，避免被 refresh / set_current_page 覆盖
        self._thumbnails.select_pages(moved)
        self._page_view.set_selected_pages(moved)
        self._thumbnails.set_current_page(self._current_page)
        if current_moved:
            self._page_view.goto_page(self._current_page)
        self._set_status("已" + ("上移" if delta < 0 else "下移") + "页面")

    def duplicate_pages(self) -> None:
        """复制选中页。"""
        if not self.document.is_open:
            return
        pages = self._page_selection()
        try:
            self.document.duplicate_pages(pages)
        except PdfError as exc:
            dialogs.error(self, "复制失败", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "复制失败", f"复制页面时发生错误：\n{exc}")
            return
        self._set_status(f"已复制 {len(pages)} 页（Ctrl+Z 可撤销）")
        self._after_document_changed()

    def extract_selected(self) -> None:
        """把选中页另存为新 PDF。"""
        if not self.document.is_open:
            return
        pages = self._page_selection()
        default_dir = self._last_dir or os.path.expanduser("~")
        stem = os.path.splitext(self.document.file_name)[0]
        default = os.path.join(default_dir, f"{stem}_提取.pdf")
        path, _filter = QFileDialog.getSaveFileName(self, "提取选中页", default, "PDF 文件 (*.pdf)")
        if not path:
            return
        try:
            written = extract_pages(self.document.doc, pages, path)
        except PdfError as exc:
            dialogs.error(self, "提取失败", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "提取失败", f"提取页面时发生错误：\n{exc}")
            return
        self._set_status(f"已提取到：{written}")
        dialogs.info(self, "提取完成", f"已提取第 {self._format_pages(pages)} 页到：\n{written}")

    def split_pdf(self) -> None:
        """拆分 PDF。"""
        if not self.document.is_open:
            return
        dialog = dialogs.SplitDialog(self, self.document.page_count)
        dialog.set_output_dir(self._last_dir or os.path.expanduser("~"))
        if dialog.exec() != QDialog.Accepted:
            return
        options = dialog.options()
        stem = os.path.splitext(self.document.file_name)[0]
        try:
            if options["mode"] == "ranges":
                groups = parse_page_ranges(options["ranges"], self.document.page_count)
                outputs = split_document(self.document.doc, groups, options["out_dir"], stem)
            else:
                outputs = split_every(self.document.doc, options["every"], options["out_dir"], stem)
        except PdfError as exc:
            dialogs.error(self, "拆分失败", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "拆分失败", f"拆分时发生错误：\n{exc}")
            return
        listing = "\n".join(outputs[:10]) + ("\n…" if len(outputs) > 10 else "")
        self._set_status(f"已拆分为 {len(outputs)} 个文件")
        dialogs.info(self, "拆分完成", f"已生成 {len(outputs)} 个文件：\n{listing}")

    def merge_pdf(self) -> None:
        """把其它 PDF 合并 / 插入到当前文档。"""
        if not self.document.is_open:
            return
        dialog = dialogs.MergeDialog(self, self.document.page_count, self._current_page)
        if dialog.exec() != QDialog.Accepted:
            return
        options = dialog.options()
        paths = options["paths"]
        position = options["position"]
        try:
            added = self.document.insert_documents(paths, position)
        except PdfError as exc:
            dialogs.error(self, "合并失败", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "合并失败", f"合并时发生错误：\n{exc}")
            return
        self._set_status(f"已合并 {len(paths)} 个文件，共新增 {added} 页")
        self._after_document_changed()

    # ==================================================================
    # 批注面板
    # ==================================================================
    def _reposition_note_popup(self) -> None:
        """把便签小窗定位到中央视图右侧。"""
        if not hasattr(self, "_note_popup") or not hasattr(self, "_center_wrap"):
            return
        self._note_popup.adjustSize()
        width = max(1, self._center_wrap.width())
        top = self._tab_bar.height() if (hasattr(self, "_tab_bar") and self._tab_bar.isVisible()) else 0
        x = max(8, width - self._note_popup.width() - 18)
        y = max(8, top + 14)
        self._note_popup.move(x, y)

    def _on_note_clicked(self, page_index: int, obj) -> None:
        """选择工具点击便签图标：在右侧弹出便签小窗（内容 + 回复）。"""
        if not self.document.is_open or obj is None:
            return
        try:
            items = annotations.list_annotations(self.document.doc)
        except Exception:  # noqa: BLE001
            items = []
        xref = int(getattr(obj, "xref", 0) or 0)
        info = next(
            (i for i in items
             if i.page_index == page_index and i.xref == xref and not i.is_reply),
            None,
        )
        if info is None:
            return
        replies = annotations.note_thread(self.document.doc, page_index, info.xref)
        self._note_popup.show_note(info, replies)
        self._reposition_note_popup()
        self._note_popup.show()
        self._note_popup.raise_()

    def _refresh_note_popup(self) -> None:
        """文档变化后刷新打开中的便签小窗（便签被删则关闭）。"""
        if not hasattr(self, "_note_popup") or not self._note_popup.isVisible():
            return
        info = self._note_popup.current_info()
        if info is None or not self.document.is_open:
            self._note_popup.close_popup()
            return
        try:
            items = annotations.list_annotations(self.document.doc)
        except Exception:  # noqa: BLE001
            items = []
        fresh = next(
            (i for i in items
             if i.page_index == info.page_index and i.xref == info.xref and not i.is_reply),
            None,
        )
        if fresh is None:
            self._note_popup.close_popup()
            return
        replies = annotations.note_thread(self.document.doc, fresh.page_index, fresh.xref)
        self._note_popup.show_note(fresh, replies)
        self._reposition_note_popup()

    def _on_note_reply_submitted(self, page_index: int, note_xref: int, text: str) -> None:
        """便签小窗提交回复：写入 /IRT 回复批注（可撤销）。"""
        if not self.document.is_open or not str(text or "").strip():
            return
        try:
            with self.document.edit() as doc:
                if page_index < 0 or page_index >= doc.page_count:
                    raise PdfError("便签所在页面不存在")
                ok = annotations.add_note_reply(doc[page_index], note_xref, text)
                if not ok:
                    raise PdfError("便签不存在或无法回复，请重新点击便签")
        except PdfError as exc:
            dialogs.warn(self, "回复便签", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "回复便签失败", f"回复便签时发生错误：\n{exc}")
            return
        self._set_status("已回复便签（Ctrl+Z 可撤销）")
        self._after_document_changed()

    def _on_note_delete_requested(self, page_index: int, xref: int, uid: str = "") -> None:
        """便签小窗的删除按钮：删除便签及其全部回复。"""
        self._on_annotation_delete(page_index, xref, uid)

    def _on_annotation_jump(self, page_index: int, _rect) -> None:
        """点击批注 → 跳到对应页。"""
        if not self.document.is_open:
            return
        self.goto_page(page_index)

    def _on_annotation_delete(self, page_index: int, xref: int, uid: str = "") -> None:
        """删除批注（按 xref + 唯一标识 uid 双重校验，防止旧 xref 误删其它批注）。"""
        if not self.document.is_open:
            return
        try:
            with self.document.edit() as doc:
                removed = annotations.delete_annotation(doc, page_index, xref, uid or None)
                if not removed:
                    raise PdfError("未找到该批注，可能已被删除，或该批注来自其它软件无法删除")
        except PdfError as exc:
            dialogs.warn(self, "删除批注", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "删除批注失败", f"删除批注时发生错误：\n{exc}")
            return
        self._set_status("已删除批注（Ctrl+Z 可撤销）")
        self._after_document_changed()

    # ==================================================================
    # 查找
    # ==================================================================
    def focus_search(self) -> None:
        """打开查找面板并聚焦输入框（仅阅读模式下聚焦悬浮条查找框）。"""
        if not self.document.is_open:
            dialogs.warn(self, "提示", "请先打开一个 PDF 文件")
            return
        if self._reading_mode:
            self._show_reading_bar(animated=False)
            self._reading_bar.focus_search()
            self._reading_idle_timer.start(READING_IDLE_MS)
            return
        self._set_tool("search")
        self._tools.focus_search()

    def _reset_search(self) -> None:
        """清空查找状态与高亮。"""
        self._search_term = ""
        self._search_hits = []
        self._search_index = -1
        self._tools.set_search_count(0, 0)
        if hasattr(self, "_page_view"):
            self._page_view.set_search_highlights({}, None)
        if hasattr(self, "_reading_bar"):
            self._reading_bar.set_search_text("")
            self._reading_bar.set_search_count(-1, 0, query="")

    def _sync_reading_search_count(self, query: str | None = None) -> None:
        """把查找计数同步到只阅读悬浮条（无关键词时隐藏计数区）。"""
        if not hasattr(self, "_reading_bar"):
            return
        term = self._search_term if query is None else str(query or "")
        if self._search_hits and self._search_term:
            self._reading_bar.set_search_count(
                self._search_index, len(self._search_hits), self._search_term
            )
        else:
            self._reading_bar.set_search_count(-1, 0, query=term)

    def _on_reading_search_submit(self, text: str, shift: bool) -> None:
        """阅读模式悬浮条查找框回车：新关键词查找；同关键词回车下一处 / Shift+回车上一处。"""
        if not self.document.is_open:
            return
        term = (text or "").strip()
        if not term:
            self._on_search_requested("")
            return
        if term == self._search_term and self._search_hits:
            if shift:
                self._on_search_prev()
            else:
                self._on_search_next()
            return
        self._on_search_requested(term)

    def _on_search_requested(self, term: str) -> None:
        """查找请求（回车 / 输入变化）。"""
        if not self.document.is_open:
            return
        keyword = (term or "").strip()
        if not keyword:
            self._reset_search()
            return
        advance = keyword == self._search_term and bool(self._search_hits)
        self._run_search(keyword, advance=advance)

    def _run_search(self, keyword: str, advance: bool = True) -> None:
        """执行查找并刷新高亮与计数。"""
        try:
            hits = search_document(self.document.doc, keyword)
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"查找出错：{exc}")
            return
        self._search_term = keyword
        self._search_hits = hits
        if not hits:
            self._search_index = -1
            self._page_view.set_search_highlights({}, None)
            self._tools.set_search_count(0, 0)
            self._sync_reading_search_count(keyword)
            self._set_status(f"未找到“{keyword}”")
            return
        if advance:
            self._search_index = (self._search_index + 1) % len(hits)
        else:
            self._search_index = max(0, min(self._search_index, len(hits) - 1))
        self._apply_search_highlight()
        self._set_status(f"查找“{keyword}”：第 {self._search_index + 1} 处 / 共 {len(hits)} 处")

    def _apply_search_highlight(self) -> None:
        """把查找结果绘制到画布并跳转到当前命中。"""
        by_page: dict[int, list[QRectF]] = {}
        for hit in self._search_hits:
            rect = QRectF(hit.rect[0], hit.rect[1], hit.rect[2] - hit.rect[0], hit.rect[3] - hit.rect[1])
            by_page.setdefault(hit.page_index, []).append(rect)
        active = None
        if 0 <= self._search_index < len(self._search_hits):
            hit = self._search_hits[self._search_index]
            active = (hit.page_index, QRectF(hit.rect[0], hit.rect[1], hit.rect[2] - hit.rect[0], hit.rect[3] - hit.rect[1]))
        self._page_view.set_search_highlights(by_page, active)
        self._tools.set_search_count(self._search_index, len(self._search_hits))
        self._sync_reading_search_count()
        if active is not None:
            self._ensure_hit_visible(self._search_hits[self._search_index])

    def _ensure_hit_visible(self, hit: SearchHit) -> None:
        """滚动使当前命中位于视口内。"""
        rects = self._page_view.canvas().page_rects()
        if hit.page_index < 0 or hit.page_index >= len(rects):
            return
        base = rects[hit.page_index]
        zoom = self._page_view.zoom()
        top = base.y() + hit.rect[1] * zoom
        bottom = base.y() + hit.rect[3] * zoom
        vbar = self._page_view.verticalScrollBar()
        view_height = self._page_view.page_viewport_height()
        current = vbar.value()
        if top < current + 30 or bottom > current + view_height - 30:
            vbar.setValue(max(0, int((top + bottom) / 2.0 - view_height / 2.0)))
        if hit.page_index != self._current_page:
            self._current_page = hit.page_index
            self._syncing = True
            self._page_spin.setValue(hit.page_index + 1)
            self._syncing = False
            self._thumbnails.set_current_page(hit.page_index)
            self._page_view.set_current_page(hit.page_index)

    def _on_search_next(self) -> None:
        """下一个命中（循环）。"""
        if not self.document.is_open:
            return
        if not self._search_hits:
            self._on_search_requested(self._tools.search_term())
            return
        self._search_index = (self._search_index + 1) % len(self._search_hits)
        self._apply_search_highlight()
        self._set_status(f"查找“{self._search_term}”：第 {self._search_index + 1} 处 / 共 {len(self._search_hits)} 处")

    def _on_search_prev(self) -> None:
        """上一个命中（循环）。"""
        if not self.document.is_open:
            return
        if not self._search_hits:
            self._on_search_requested(self._tools.search_term())
            return
        self._search_index = (self._search_index - 1) % len(self._search_hits)
        self._apply_search_highlight()
        self._set_status(f"查找“{self._search_term}”：第 {self._search_index + 1} 处 / 共 {len(self._search_hits)} 处")

    def highlight_search_results(self) -> None:
        """把当前所有查找命中一键高亮（单个撤销步骤）。"""
        if not self.document.is_open:
            return
        if not self._search_hits:
            dialogs.warn(self, "提示", "请先用 Ctrl+F 查找关键词")
            return
        settings = self._tools.settings("highlight")
        try:
            with self.document.edit() as doc:
                for hit in self._search_hits:
                    if hit.page_index >= doc.page_count:
                        continue
                    annotations.add_highlight(
                        doc[hit.page_index], [pymupdf.Rect(*hit.rect)],
                        color=hex_to_rgb(str(settings.get("color", "#FFE14D"))),
                        opacity=0.45, content=self._search_term,
                    )
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "高亮失败", f"批量高亮时发生错误：\n{exc}")
            return
        self._set_status(f"已为 {len(self._search_hits)} 处查找结果添加高亮（Ctrl+Z 可撤销）")
        self._after_document_changed()

    # ==================================================================
    # 导出 / 压缩 / 属性
    # ==================================================================
    def export_images(self) -> None:
        """导出页面为图片。"""
        if not self.document.is_open:
            return
        pages = self._thumbnails.selected_pages()
        default_pages = self._format_pages(pages) if pages else ""
        dialog = dialogs.ExportImagesDialog(self, self.document.page_count, default_pages)
        dialog.set_output_dir(self._last_dir or os.path.expanduser("~"))
        if dialog.exec() != QDialog.Accepted:
            return
        options = dialog.options()
        try:
            if options["pages"]:
                groups = parse_page_ranges(options["pages"], self.document.page_count)
                indices: list[int] = []
                for group in groups:
                    indices.extend(group)
            else:
                indices = list(range(self.document.page_count))
        except PdfError as exc:
            dialogs.warn(self, "页码范围有误", str(exc))
            return
        stem = os.path.splitext(self.document.file_name)[0]
        try:
            outputs = export_pages_as_images(
                self.document.doc, indices, options["out_dir"],
                fmt=options["format"], dpi=options["dpi"], prefix=stem,
            )
        except PdfError as exc:
            dialogs.error(self, "导出失败", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "导出失败", f"导出图片时发生错误：\n{exc}")
            return
        self._last_dir = options["out_dir"]
        self._settings.setValue("last_dir", self._last_dir)
        listing = "\n".join(outputs[:8]) + ("\n…" if len(outputs) > 8 else "")
        self._set_status(f"已导出 {len(outputs)} 张图片到 {options['out_dir']}")
        dialogs.info(self, "导出完成", f"已导出 {len(outputs)} 张图片到：\n{options['out_dir']}\n\n{listing}")

    def compress_pdf(self) -> None:
        """压缩 PDF 并另存。"""
        if not self.document.is_open:
            return
        source_size = 0
        if self.document.path and os.path.exists(self.document.path):
            source_size = os.path.getsize(self.document.path)
        if source_size <= 0:
            try:
                source_size = len(self.document.to_bytes())
            except Exception:  # noqa: BLE001
                source_size = 0
        stem = os.path.splitext(self.document.file_name)[0]
        default_path = os.path.join(self._last_dir or os.path.expanduser("~"), f"{stem}_已压缩.pdf")
        dialog = dialogs.CompressDialog(self, default_path, source_size)
        if dialog.exec() != QDialog.Accepted:
            return
        options = dialog.options()
        try:
            result = compress_document(self.document.doc, options["path"], subset_fonts=options["subset_fonts"],
                                       source_size=source_size)
        except PdfError as exc:
            dialogs.error(self, "压缩失败", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "压缩失败", f"压缩时发生错误：\n{exc}")
            return
        self._set_status(f"压缩完成：{dialogs.format_size(result.before_size)} → {dialogs.format_size(result.after_size)}")
        dialogs.info(
            self, "压缩完成",
            f"压缩前：{dialogs.format_size(result.before_size)}\n"
            f"压缩后：{dialogs.format_size(result.after_size)}\n"
            f"压缩率：{result.saved_percent:.1f}%（节省 {dialogs.format_size(result.saved_bytes)}）\n"
            f"页数：{result.page_count} 页\n\n已保存到：\n{result.output_path}",
        )

    def show_properties(self) -> None:
        """显示文档属性。"""
        if not self.document.is_open:
            return
        try:
            doc_info = self.document.info()
        except Exception as exc:  # noqa: BLE001
            dialogs.error(self, "无法读取属性", str(exc))
            return
        dialogs.PropertiesDialog(self, doc_info).exec()

    def show_shortcuts(self) -> None:
        """显示快捷键说明。"""
        dialogs.ShortcutsDialog(self).exec()

    def show_about(self) -> None:
        """显示关于对话框。"""
        dialogs.AboutDialog(self, APP_NAME, APP_VERSION).exec()
