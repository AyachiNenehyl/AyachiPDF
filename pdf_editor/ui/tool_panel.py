"""右侧面板：工具选项面板（随工具切换）与批注面板。"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from pdf_editor.core.annotations import AnnotationInfo, FONT_CHOICES
from pdf_editor.ui import theme

# 工具名 -> 面板标题
TOOL_TITLES = {
    # 既有 GUI 测试固定校验“浏览 / 选择”这一标题，因此保持不变；
    # 新增的拖动 / 框选 / 删除说明写在面板内的提示标签里。
    "select": "浏览 / 选择",
    "text": "文字工具",
    "highlight": "高亮工具",
    "ink": "画笔工具",
    "shape": "形状工具",
    "smart_pen": "智能笔（文具）",
    "image": "图片 / 签名",
    "note": "便签工具",
    "edit_text": "编辑文字（改字）",
    "watermark": "水印",
    "search": "查找",
}

# 水印位置选项（值 -> 中文）
POSITION_OPTIONS = [
    ("居中", "center"),
    ("左上", "top_left"),
    ("右上", "top_right"),
    ("左下", "bottom_left"),
    ("右下", "bottom_right"),
    ("平铺", "tile"),
]

SCOPE_OPTIONS = [("全部页", "all"), ("当前页", "current"), ("指定范围", "range")]

SHAPE_OPTIONS = [("矩形", "rect"), ("椭圆", "ellipse"), ("直线", "line"), ("箭头", "arrow")]

SMART_PEN_OPTIONS = [
    ("自动识别（直线 / 圆 / 矩形）", "auto"),
    ("标准直线（吸附 0°/45°/90°）", "line"),
    ("标准圆", "circle"),
    ("标准矩形 / 正方形", "rect"),
    ("标准箭头", "arrow"),
]

ALIGN_OPTIONS = [("左对齐", "left"), ("居中", "center"), ("右对齐", "right")]


class ColorButton(QPushButton):
    """颜色选择按钮：显示当前颜色色块，点击弹出调色板。"""

    colorChanged = Signal(str)

    def __init__(self, color: str = "#FF5C38", parent: QWidget | None = None, title: str = "选择颜色") -> None:
        super().__init__(parent)
        self._title = title
        self._color = color
        self.setFixedHeight(28)
        self.setMinimumWidth(76)
        self.setCursor(Qt.PointingHandCursor)
        self.clicked.connect(self._pick)
        self._refresh_style()

    def color_hex(self) -> str:
        """当前颜色（#RRGGBB）。"""
        return self._color

    def set_color_hex(self, value: str) -> None:
        """设置当前颜色。"""
        if value.startswith("#") and len(value) in (4, 7):
            self._color = value
            self._refresh_style()

    def _refresh_style(self) -> None:
        """更新按钮外观。"""
        self.setText(self._color.upper())
        text_color = "#FFFFFF" if QColor(self._color).lightness() < 140 else "#1F2328"
        self.setStyleSheet(
            f"QPushButton {{ background: {self._color}; color: {text_color}; "
            f"border: 1px solid {theme.BORDER}; border-radius: 6px; padding: 4px 8px; }}"
            f"QPushButton:hover {{ border: 1px solid {theme.PRIMARY}; }}"
        )

    def _pick(self) -> None:
        """弹出颜色选择对话框。"""
        color = QColorDialog.getColor(QColor(self._color), self, self._title)
        if color.isValid():
            self.set_color_hex(color.name())
            self.colorChanged.emit(self._color)


def _row(label_text: str, widget: QWidget) -> QWidget:
    """构造“标签 + 控件”的一行。"""
    holder = QWidget()
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    label = QLabel(label_text)
    label.setFixedWidth(66)
    label.setStyleSheet(f"color: {theme.TEXT_MUTED};")
    layout.addWidget(label)
    layout.addWidget(widget, 1)
    return holder


def _hint(text: str) -> QLabel:
    """灰色提示文字。"""
    label = QLabel(text)
    label.setObjectName("hintLabel")
    label.setWordWrap(True)
    return label


class ToolOptionsPanel(QWidget):
    """随当前工具切换的选项面板。"""

    settingsChanged = Signal()
    watermarkRequested = Signal(dict)
    searchRequested = Signal(str)
    searchNextRequested = Signal()
    searchPrevRequested = Signal()
    imageChosen = Signal(str)
    alignRequested = Signal(str)       # 对齐方式：left/center_h/right/top/center_v/bottom
    distributeRequested = Signal(str)  # 分布方向：horizontal/vertical

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._current_tool = "select"
        self._image_path = ""
        self._stack = QStackedWidget()
        self._pages: dict[str, QWidget] = {}

        header = QFrame()
        header.setObjectName("panelTitleBar")
        header.setFixedHeight(36)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(10, 0, 10, 0)
        self._title_label = QLabel("工具选项")
        self._title_label.setStyleSheet(f"font-weight: 600; color: {theme.TEXT};")
        header_layout.addWidget(self._title_label)
        header_layout.addStretch(1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(header)
        layout.addWidget(self._stack, 1)

        self._build_select_page()
        self._build_text_page()
        self._build_highlight_page()
        self._build_ink_page()
        self._build_shape_page()
        self._build_smart_pen_page()
        self._build_image_page()
        self._build_note_page()
        self._build_edit_text_page()
        self._build_watermark_page()
        self._build_search_page()
        self.set_tool("select")

    # ------------------------------------------------------------------
    # 页面构建
    # ------------------------------------------------------------------
    def _add_page(self, key: str, widget: QWidget) -> None:
        """把某个工具页加入堆叠面板（内部再包一层滚动区域）。"""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setWidget(widget)
        self._pages[key] = scroll
        self._stack.addWidget(scroll)

    def _build_select_page(self) -> None:
        """选择 / 浏览模式说明：对象点选、拖动、框选与删除。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)
        layout.addWidget(_hint("选择 / 浏览模式：可点选并拖动本软件插入的文字框、图片、本软件批注与文档原有的文字 / 图片 / 图形（矩形、表格、线条）"))

        object_box = QGroupBox("选中对象后的操作")
        object_box_layout = QVBoxLayout(object_box)
        object_box_layout.setSpacing(6)
        for text in (
            "左键点击对象即可选中（统一橙色边框 + 四角白色手柄）",
            "Shift / Ctrl + 点击：加选或减选",
            "在已选中的对象上按住左键拖动：实时移动；可多选后整组移动",
            "拖住已选中对象的四角手柄：缩放该对象（对角固定；多选时只缩放被拖的那一个）",
            "常规对象默认自由缩放，Shift 等比；图片默认等比，Shift 自由",
            "在空白处按住左键拖出选框：框选相交的对象（Shift / Ctrl 为追加）",
            "双击文字对象：修改文字（原有文字行 / 新建文字框都支持）",
            "Delete / Backspace：一次删除所有选中对象（Ctrl+Z 可撤销）",
            "WASD / 方向键：微调 1pt；Shift + WASD / 方向键：每次 10pt（页面不滚动）",
            "拖动或缩放过程中按 Esc：取消本次操作，对象回到原位 / 原尺寸",
            "点击页面空白处：取消选择，同时把该页设为当前页",
        ):
            object_box_layout.addWidget(_hint("· " + text))
        layout.addWidget(object_box)

        box = QGroupBox("常用操作")
        box_layout = QVBoxLayout(box)
        box_layout.setSpacing(6)
        for text in (
            "按住 Ctrl 滚动鼠标滚轮：缩放页面",
            "在左侧缩略图中 Ctrl / Shift 多选页面后，可批量旋转、删除、移动",
            "拖拽缩略图可调整页面顺序",
            "ESC：取消当前工具，回到浏览模式",
            "Ctrl+Z / Ctrl+Y：撤销 / 重做",
        ):
            label = _hint("· " + text)
            box_layout.addWidget(label)
        layout.addWidget(box)

        align_box = QGroupBox("对齐与分布（多选后使用）")
        align_layout = QVBoxLayout(align_box)
        align_layout.setSpacing(6)
        align_row1 = QHBoxLayout()
        align_row2 = QHBoxLayout()
        align_row3 = QHBoxLayout()
        align_defs = [
            ("左对齐", "left"), ("水平居中", "center_h"), ("右对齐", "right"),
        ]
        align_defs2 = [
            ("顶对齐", "top"), ("垂直居中", "center_v"), ("底对齐", "bottom"),
        ]
        for text, mode in align_defs:
            btn = QPushButton(text)
            btn.setToolTip(f"多选对象后按选区包围盒{text}")
            btn.clicked.connect(lambda _checked=False, m=mode: self.alignRequested.emit(m))
            align_row1.addWidget(btn)
        for text, mode in align_defs2:
            btn = QPushButton(text)
            btn.setToolTip(f"多选对象后按选区包围盒{text}")
            btn.clicked.connect(lambda _checked=False, m=mode: self.alignRequested.emit(m))
            align_row2.addWidget(btn)
        dist_h = QPushButton("水平等距分布")
        dist_h.clicked.connect(lambda _checked=False: self.distributeRequested.emit("horizontal"))
        dist_v = QPushButton("垂直等距分布")
        dist_v.clicked.connect(lambda _checked=False: self.distributeRequested.emit("vertical"))
        align_row3.addWidget(dist_h)
        align_row3.addWidget(dist_v)
        align_layout.addLayout(align_row1)
        align_layout.addLayout(align_row2)
        align_layout.addLayout(align_row3)
        align_layout.addWidget(_hint("需先框选同页 2 个及以上对象；等距分布需 3 个及以上。"))
        layout.addWidget(align_box)

        layout.addWidget(_hint("限制：文档原有的文字、图片与其它软件写入的批注不可选中、移动或删除；"
                               "选中的对象始终限制在页面范围内。"))
        layout.addStretch(1)
        self._add_page("select", page)

    def _build_text_page(self) -> None:
        """文字工具选项。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        self._text_font = QComboBox()
        for label, _files in FONT_CHOICES:
            self._text_font.addItem(label)
        self._text_size = QSpinBox()
        self._text_size.setRange(6, 200)
        self._text_size.setValue(16)
        self._text_size.setSuffix(" pt")
        self._text_color = ColorButton("#1F2328")
        self._text_align = QComboBox()
        for label, value in ALIGN_OPTIONS:
            self._text_align.addItem(label, value)

        for widget in (self._text_font, self._text_size, self._text_color, self._text_align):
            if isinstance(widget, QComboBox):
                widget.currentIndexChanged.connect(lambda _index: self.settingsChanged.emit())
            elif isinstance(widget, QSpinBox):
                widget.valueChanged.connect(lambda _value: self.settingsChanged.emit())
            else:
                widget.colorChanged.connect(lambda _color: self.settingsChanged.emit())

        layout.addWidget(_row("字体", self._text_font))
        layout.addWidget(_row("字号", self._text_size))
        layout.addWidget(_row("颜色", self._text_color))
        layout.addWidget(_row("对齐", self._text_align))
        layout.addWidget(_hint("在页面上点击或拖拽出文本框区域，然后在弹出的输入框中输入文字，支持多行与中文。"))
        layout.addWidget(_hint("提示：文字会写入页面内容，保存后其它 PDF 阅读器同样可见，可用 Ctrl+Z 撤销。"))
        layout.addStretch(1)
        self._add_page("text", page)

    def _build_highlight_page(self) -> None:
        """高亮工具选项。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        self._highlight_color = ColorButton("#FFE14D", title="选择高亮颜色")
        self._highlight_preset = QComboBox()
        presets = [("黄色", "#FFE14D"), ("绿色", "#A8E6A1"), ("蓝色", "#A8CFFF"), ("粉色", "#FFB6C1"), ("橙色", "#FFC78A")]
        for label, value in presets:
            self._highlight_preset.addItem(f"{label}（{value}）", value)
        self._highlight_preset.currentIndexChanged.connect(self._on_highlight_preset)

        layout.addWidget(_row("颜色", self._highlight_color))
        layout.addWidget(_row("预设", self._highlight_preset))
        layout.addWidget(_hint("高亮工具：在页面上拖动选择文字区域，自动按行生成高亮批注。"))
        layout.addWidget(_hint("查找结果选中后，可用工具栏“高亮所选查找结果”一键批量加高亮。"))
        layout.addStretch(1)
        self._add_page("highlight", page)

    def _on_highlight_preset(self, _index: int) -> None:
        """预设颜色变化时同步颜色按钮。"""
        value = self._highlight_preset.currentData()
        if value:
            self._highlight_color.set_color_hex(str(value))
            self.settingsChanged.emit()

    def _build_ink_page(self) -> None:
        """画笔工具选项。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        self._ink_color = ColorButton("#D93025", title="选择画笔颜色")
        self._ink_width = QSlider(Qt.Horizontal)
        self._ink_width.setRange(1, 20)
        self._ink_width.setValue(2)
        self._ink_value = QLabel("2 pt")
        self._ink_value.setFixedWidth(44)
        self._ink_width.valueChanged.connect(self._on_ink_width)
        width_holder = QWidget()
        width_layout = QHBoxLayout(width_holder)
        width_layout.setContentsMargins(0, 0, 0, 0)
        width_layout.addWidget(self._ink_width, 1)
        width_layout.addWidget(self._ink_value)

        layout.addWidget(_row("颜色", self._ink_color))
        layout.addWidget(_row("粗细", width_holder))
        layout.addWidget(_hint("按住鼠标左键在页面上拖动即可手绘墨迹，松开鼠标完成一笔。"))
        layout.addWidget(_hint("手绘结果是 PDF 墨迹批注，可在“批注”面板删除。"))
        layout.addStretch(1)
        self._add_page("ink", page)

    def _on_ink_width(self, value: int) -> None:
        """更新粗细显示。"""
        self._ink_value.setText(f"{value} pt")
        self.settingsChanged.emit()

    def _build_shape_page(self) -> None:
        """形状工具选项。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        self._shape_kind = QComboBox()
        for label, value in SHAPE_OPTIONS:
            self._shape_kind.addItem(label, value)
        self._shape_kind.currentIndexChanged.connect(lambda _index: self.settingsChanged.emit())

        self._shape_stroke = ColorButton("#1F6FEB", title="选择描边颜色")
        self._shape_width = QSlider(Qt.Horizontal)
        self._shape_width.setRange(1, 20)
        self._shape_width.setValue(2)
        self._shape_value = QLabel("2 pt")
        self._shape_value.setFixedWidth(44)
        self._shape_width.valueChanged.connect(self._on_shape_width)
        width_holder = QWidget()
        width_layout = QHBoxLayout(width_holder)
        width_layout.setContentsMargins(0, 0, 0, 0)
        width_layout.addWidget(self._shape_width, 1)
        width_layout.addWidget(self._shape_value)

        self._shape_fill_enabled = QCheckBox("启用填充")
        self._shape_fill = ColorButton("#BFE0FF", title="选择填充颜色")
        self._shape_fill.setEnabled(False)
        self._shape_fill_enabled.toggled.connect(self._on_shape_fill_toggle)

        layout.addWidget(_row("形状", self._shape_kind))
        layout.addWidget(_row("描边颜色", self._shape_stroke))
        layout.addWidget(_row("线宽", width_holder))
        layout.addWidget(_row("填充", self._shape_fill))
        layout.addWidget(self._shape_fill_enabled)
        layout.addWidget(_hint("在页面上拖动绘制形状：矩形/椭圆按拖拽范围生成，直线/箭头以起点和终点为准。"))
        layout.addStretch(1)
        self._add_page("shape", page)

    def _on_shape_width(self, value: int) -> None:
        """更新线宽显示。"""
        self._shape_value.setText(f"{value} pt")
        self.settingsChanged.emit()

    def _on_shape_fill_toggle(self, checked: bool) -> None:
        """填充开关。"""
        self._shape_fill.setEnabled(checked)
        self.settingsChanged.emit()

    def _build_smart_pen_page(self) -> None:
        """智能笔（文具）工具选项：自动识别 / 标准直线 / 圆 / 矩形 / 箭头。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        self._smart_mode = QComboBox()
        for label, value in SMART_PEN_OPTIONS:
            self._smart_mode.addItem(label, value)
        self._smart_mode.currentIndexChanged.connect(lambda _index: self.settingsChanged.emit())

        self._smart_stroke = ColorButton("#1F6FEB", title="选择智能笔颜色")
        self._smart_width = QSlider(Qt.Horizontal)
        self._smart_width.setRange(1, 20)
        self._smart_width.setValue(2)
        self._smart_value = QLabel("2 pt")
        self._smart_value.setFixedWidth(44)
        self._smart_width.valueChanged.connect(self._on_smart_width)
        holder = QWidget()
        width_layout = QHBoxLayout(holder)
        width_layout.setContentsMargins(0, 0, 0, 0)
        width_layout.addWidget(self._smart_width, 1)
        width_layout.addWidget(self._smart_value)

        self._smart_fill_enabled = QCheckBox("启用填充")
        self._smart_fill = ColorButton("#BFE0FF", title="选择填充颜色")
        self._smart_fill.setEnabled(False)
        self._smart_fill_enabled.toggled.connect(self._on_smart_fill_toggle)
        self._smart_stroke.colorChanged.connect(lambda _color: self.settingsChanged.emit())
        self._smart_fill.colorChanged.connect(lambda _color: self.settingsChanged.emit())

        layout.addWidget(_row("模式", self._smart_mode))
        layout.addWidget(_row("颜色", self._smart_stroke))
        layout.addWidget(_row("线宽", holder))
        layout.addWidget(_row("填充", self._smart_fill))
        layout.addWidget(self._smart_fill_enabled)
        layout.addWidget(_hint("智能笔（文具）：按住拖动随手画，松手后自动修正为标准图案。"))
        layout.addWidget(_hint("自动识别会把手绘轨迹判断为直线 / 圆 / 矩形；也可在“模式”中直接指定要画的标准图形。"))
        layout.addWidget(_hint("直线与箭头会吸附到最近的 0°/45°/90°/135° 方向；圆与矩形保持标准宽高比（正圆 / 正方形）。"))
        layout.addStretch(1)
        self._add_page("smart_pen", page)

    def _on_smart_width(self, value: int) -> None:
        """更新智能笔线宽显示。"""
        self._smart_value.setText(f"{value} pt")
        self.settingsChanged.emit()

    def _on_smart_fill_toggle(self, checked: bool) -> None:
        """智能笔填充开关。"""
        self._smart_fill.setEnabled(checked)
        self.settingsChanged.emit()

    def _build_image_page(self) -> None:
        """图片 / 签名工具选项。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        self._image_button = QPushButton("选择图片…")
        self._image_button.clicked.connect(self._choose_image)
        self._image_label = _hint("尚未选择图片")
        self._image_preview = QLabel()
        self._image_preview.setAlignment(Qt.AlignCenter)
        self._image_preview.setMinimumHeight(120)
        self._image_preview.setStyleSheet(
            f"border: 1px dashed {theme.BORDER}; border-radius: 6px; background: #FAFBFC;"
        )

        layout.addWidget(self._image_button)
        layout.addWidget(self._image_label)
        layout.addWidget(self._image_preview)
        layout.addWidget(_hint("选择 PNG/JPG 图片（电子签名、印章等，透明背景会被保留）。"))
        layout.addWidget(_hint("在页面上单击：按图片原始尺寸放置；拖拽：缩放到拖出的矩形区域。"))
        layout.addWidget(_hint("图片直接写入页面内容，可用 Ctrl+Z 撤销。"))
        layout.addStretch(1)
        self._add_page("image", page)

    def _choose_image(self) -> None:
        """选择图片文件。"""
        path, _filter = QFileDialog.getOpenFileName(
            self, "选择图片", self._image_path or "", "图片文件 (*.png *.jpg *.jpeg *.bmp *.gif)"
        )
        if not path:
            return
        self.set_image_path(path)
        self.imageChosen.emit(path)

    def set_image_path(self, path: str) -> None:
        """设置当前图片路径并刷新预览。"""
        self._image_path = path or ""
        if not self._image_path or not os.path.isfile(self._image_path):
            self._image_label.setText("尚未选择图片")
            self._image_preview.setPixmap(QPixmap())
            return
        self._image_label.setText(os.path.basename(self._image_path))
        pixmap = QPixmap(self._image_path)
        if pixmap.isNull():
            self._image_preview.setPixmap(QPixmap())
            return
        scaled = pixmap.scaled(200, 140, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self._image_preview.setPixmap(scaled)

    def image_path(self) -> str:
        """当前图片路径。"""
        return self._image_path

    def _build_note_page(self) -> None:
        """便签工具选项。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        self._note_text = QPlainTextEdit()
        self._note_text.setPlaceholderText("输入便签内容（留空则每次点击时再输入）")
        self._note_text.setFixedHeight(110)
        self._note_color = ColorButton("#FFC73A", title="选择便签颜色")
        layout.addWidget(QLabel("便签内容"))
        layout.addWidget(self._note_text)
        layout.addWidget(_row("颜色", self._note_color))
        layout.addWidget(_hint("在页面上单击即可放置便签图标（Sticky Note），双击图标可在其它阅读器中查看内容。"))
        layout.addWidget(_hint("便签是 PDF 批注，可在“批注”面板删除。"))
        layout.addStretch(1)
        self._add_page("note", page)

    def _build_edit_text_page(self) -> None:
        """编辑原有文字工具选项。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)
        layout.addWidget(_hint("修改 PDF 原有文字：在页面上单击要改的那一行文字，弹出对话框后输入新内容并应用。"))
        layout.addWidget(_hint("按行替换：保留原有颜色与基线位置，字体风格/字号/颜色可在弹窗中调整；内容过长会自动缩小字号避免超出页边。"))
        layout.addWidget(_hint("把内容清空后应用可删除该行文字；页面底图、表格线、图片不受影响。"))
        layout.addWidget(_hint("提示：扫描件或图片中的文字无法直接编辑；修改后可用 Ctrl+Z 撤销、Ctrl+Y 重做。"))
        layout.addStretch(1)
        self._add_page("edit_text", page)

    def _build_watermark_page(self) -> None:
        """水印选项（文字 / 图片）。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        tabs = QTabWidget()
        tabs.addTab(self._build_watermark_text_tab(), "文字水印")
        tabs.addTab(self._build_watermark_image_tab(), "图片水印")
        layout.addWidget(tabs)
        self._add_page("watermark", page)

    @staticmethod
    def _build_scope_row() -> tuple[QWidget, QComboBox, QLineEdit]:
        """构造“应用范围”一行。"""
        holder = QWidget()
        layout = QHBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        combo = QComboBox()
        for label, value in SCOPE_OPTIONS:
            combo.addItem(label, value)
        edit = QLineEdit()
        edit.setPlaceholderText("如 1-3,5")
        edit.setEnabled(False)
        combo.currentIndexChanged.connect(lambda _i: edit.setEnabled(combo.currentData() == "range"))
        layout.addWidget(combo, 1)
        layout.addWidget(edit, 1)
        return holder, combo, edit

    def _build_watermark_text_tab(self) -> QWidget:
        """文字水印参数页。"""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(10, 12, 10, 12)
        layout.setSpacing(8)

        self._wm_text = QLineEdit("内部资料 禁止外传")
        self._wm_text.setPlaceholderText("请输入水印文字（支持中文）")
        self._wm_font = QComboBox()
        for label, _files in FONT_CHOICES:
            self._wm_font.addItem(label)
        self._wm_font.setCurrentIndex(1)
        self._wm_size = QSpinBox()
        self._wm_size.setRange(8, 240)
        self._wm_size.setValue(48)
        self._wm_size.setSuffix(" pt")
        self._wm_color = ColorButton("#FF5C38", title="选择水印颜色")

        self._wm_opacity = QSlider(Qt.Horizontal)
        self._wm_opacity.setRange(3, 100)
        self._wm_opacity.setValue(18)
        self._wm_opacity_value = QLabel("18%")
        self._wm_opacity_value.setFixedWidth(44)
        self._wm_opacity.valueChanged.connect(lambda v: self._wm_opacity_value.setText(f"{v}%"))
        opacity_holder = QWidget()
        opacity_layout = QHBoxLayout(opacity_holder)
        opacity_layout.setContentsMargins(0, 0, 0, 0)
        opacity_layout.addWidget(self._wm_opacity, 1)
        opacity_layout.addWidget(self._wm_opacity_value)

        self._wm_angle = QSpinBox()
        self._wm_angle.setRange(-90, 90)
        self._wm_angle.setValue(-35)
        self._wm_angle.setSingleStep(5)
        self._wm_angle.setSuffix(" °")

        self._wm_position = QComboBox()
        for label, value in POSITION_OPTIONS:
            self._wm_position.addItem(label, value)

        scope_row, self._wm_scope, self._wm_range = self._build_scope_row()

        layout.addWidget(_row("水印文字", self._wm_text))
        layout.addWidget(_row("字体", self._wm_font))
        layout.addWidget(_row("字号", self._wm_size))
        layout.addWidget(_row("颜色", self._wm_color))
        layout.addWidget(_row("透明度", opacity_holder))
        layout.addWidget(_row("旋转角度", self._wm_angle))
        layout.addWidget(_row("位置", self._wm_position))
        layout.addWidget(_row("应用范围", scope_row))

        apply_btn = QPushButton("应用到文档")
        apply_btn.setObjectName("primaryButton")
        apply_btn.clicked.connect(lambda: self._emit_watermark("text"))
        layout.addWidget(apply_btn)
        layout.addWidget(_hint("选择“平铺”时旋转角度同样生效；水印是矢量文字，清晰且可在保存后保留。"))
        layout.addStretch(1)
        return tab

    def _build_watermark_image_tab(self) -> QWidget:
        """图片水印参数页。"""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(10, 12, 10, 12)
        layout.setSpacing(8)

        self._wm_image_path = ""
        row = QHBoxLayout()
        self._wm_image_button = QPushButton("选择水印图片…")
        self._wm_image_button.clicked.connect(self._choose_watermark_image)
        self._wm_image_label = _hint("尚未选择图片")
        row.addWidget(self._wm_image_button)
        row.addWidget(self._wm_image_label, 1)

        self._wm_image_scale = QSlider(Qt.Horizontal)
        self._wm_image_scale.setRange(10, 90)
        self._wm_image_scale.setValue(45)
        self._wm_image_scale_value = QLabel("45%")
        self._wm_image_scale_value.setFixedWidth(44)
        self._wm_image_scale.valueChanged.connect(lambda v: self._wm_image_scale_value.setText(f"{v}%"))
        scale_holder = QWidget()
        scale_layout = QHBoxLayout(scale_holder)
        scale_layout.setContentsMargins(0, 0, 0, 0)
        scale_layout.addWidget(self._wm_image_scale, 1)
        scale_layout.addWidget(self._wm_image_scale_value)

        self._wm_image_opacity = QSlider(Qt.Horizontal)
        self._wm_image_opacity.setRange(3, 100)
        self._wm_image_opacity.setValue(25)
        self._wm_image_opacity_value = QLabel("25%")
        self._wm_image_opacity_value.setFixedWidth(44)
        self._wm_image_opacity.valueChanged.connect(lambda v: self._wm_image_opacity_value.setText(f"{v}%"))
        img_opacity_holder = QWidget()
        img_opacity_layout = QHBoxLayout(img_opacity_holder)
        img_opacity_layout.setContentsMargins(0, 0, 0, 0)
        img_opacity_layout.addWidget(self._wm_image_opacity, 1)
        img_opacity_layout.addWidget(self._wm_image_opacity_value)

        self._wm_image_position = QComboBox()
        for label, value in POSITION_OPTIONS:
            self._wm_image_position.addItem(label, value)
        self._wm_image_tile = QCheckBox("平铺到整页")
        self._wm_image_tile.toggled.connect(lambda on: self._wm_image_position.setEnabled(not on))
        self._wm_image_rotate = QComboBox()
        for value in ("0", "90", "180", "270"):
            self._wm_image_rotate.addItem(f"{value} °", int(value))
        scope_row, self._wm_image_scope, self._wm_image_range = self._build_scope_row()

        layout.addLayout(row)
        layout.addWidget(_row("缩放比例", scale_holder))
        layout.addWidget(_row("透明度", img_opacity_holder))
        layout.addWidget(_row("位置", self._wm_image_position))
        layout.addWidget(self._wm_image_tile)
        layout.addWidget(_row("旋转", self._wm_image_rotate))
        layout.addWidget(_row("应用范围", scope_row))

        apply_btn = QPushButton("应用到文档")
        apply_btn.setObjectName("primaryButton")
        apply_btn.clicked.connect(lambda: self._emit_watermark("image"))
        layout.addWidget(apply_btn)
        layout.addWidget(_hint("图片水印会保留透明通道，并按设置的透明度混合到页面。"))
        layout.addStretch(1)
        return tab

    def _choose_watermark_image(self) -> None:
        """选择水印图片。"""
        path, _filter = QFileDialog.getOpenFileName(
            self, "选择水印图片", self._wm_image_path or "", "图片文件 (*.png *.jpg *.jpeg *.bmp)"
        )
        if path:
            self._wm_image_path = path
            self._wm_image_label.setText(os.path.basename(path))

    def _emit_watermark(self, kind: str) -> None:
        """收集水印参数并发出信号。"""
        if kind == "text":
            position = str(self._wm_position.currentData())
            payload = {
                "kind": "text",
                "text": self._wm_text.text(),
                "font_label": self._wm_font.currentText(),
                "font_size": float(self._wm_size.value()),
                "color": self._wm_color.color_hex(),
                "opacity": self._wm_opacity.value() / 100.0,
                "angle": float(self._wm_angle.value()),
                "tile": position == "tile",
                "position": position,
                "scope": str(self._wm_scope.currentData()),
                "range": self._wm_range.text().strip(),
            }
        else:
            position = str(self._wm_image_position.currentData())
            payload = {
                "kind": "image",
                "image_path": self._wm_image_path,
                "opacity": self._wm_image_opacity.value() / 100.0,
                "scale": self._wm_image_scale.value() / 100.0,
                "rotate": int(self._wm_image_rotate.currentData()),
                "tile": bool(self._wm_image_tile.isChecked()) or position == "tile",
                "position": position,
                "scope": str(self._wm_image_scope.currentData()),
                "range": self._wm_image_range.text().strip(),
            }
        self.watermarkRequested.emit(payload)

    def _build_search_page(self) -> None:
        """查找面板。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("输入要查找的文字，回车开始查找")
        self._search_edit.returnPressed.connect(self._emit_search)
        self._search_edit.textEdited.connect(self._on_search_edited)
        layout.addWidget(self._search_edit)

        btn_row = QHBoxLayout()
        prev_btn = QPushButton("上一个")
        prev_btn.clicked.connect(self.searchPrevRequested.emit)
        next_btn = QPushButton("下一个")
        next_btn.setObjectName("primaryButton")
        next_btn.clicked.connect(self.searchNextRequested.emit)
        btn_row.addWidget(prev_btn)
        btn_row.addWidget(next_btn)
        layout.addLayout(btn_row)

        self._search_count = QLabel("未查找")
        self._search_count.setStyleSheet(f"color: {theme.TEXT_MUTED};")
        layout.addWidget(self._search_count)
        layout.addWidget(_hint("回车：查找并跳到下一个命中；在页面空白处按 ESC 可退出查找工具。"))
        layout.addStretch(1)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(320)
        self._search_timer.timeout.connect(self._emit_search)
        self._add_page("search", page)

    def _on_search_edited(self, _text: str) -> None:
        """输入变化后延迟触发查找。"""
        self._search_timer.start()

    def _emit_search(self) -> None:
        """发出查找请求。"""
        self._search_timer.stop()
        self.searchRequested.emit(self._search_edit.text())

    def search_term(self) -> str:
        """当前查找关键词。"""
        return self._search_edit.text()

    def focus_search(self) -> None:
        """聚焦到查找输入框并选中已有文字。"""
        self._search_edit.setFocus()
        self._search_edit.selectAll()

    def set_search_count(self, current: int, total: int) -> None:
        """更新查找计数显示。"""
        if total <= 0:
            self._search_count.setText("未找到匹配内容")
        else:
            self._search_count.setText(f"第 {max(0, current) + 1} 处 / 共 {total} 处")

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def set_tool(self, tool: str) -> None:
        """切换面板显示的工具页。"""
        key = tool if tool in self._pages else "select"
        self._current_tool = key
        self._stack.setCurrentWidget(self._pages[key])
        self._title_label.setText(TOOL_TITLES.get(key, "工具选项"))

    def current_tool(self) -> str:
        """当前工具名。"""
        return self._current_tool

    def settings(self, tool: str | None = None) -> dict:
        """返回指定工具（默认当前工具）的选项值。"""
        key = tool or self._current_tool
        if key == "text":
            return {
                "font_label": self._text_font.currentText(),
                "fontsize": float(self._text_size.value()),
                "color": self._text_color.color_hex(),
                "align": str(self._text_align.currentData()),
            }
        if key == "highlight":
            return {"color": self._highlight_color.color_hex(), "opacity": 0.45}
        if key == "ink":
            return {"color": self._ink_color.color_hex(), "width": float(self._ink_width.value()), "opacity": 1.0}
        if key == "shape":
            fill = self._shape_fill.color_hex() if self._shape_fill_enabled.isChecked() else None
            return {
                "kind": str(self._shape_kind.currentData()),
                "stroke": self._shape_stroke.color_hex(),
                "width": float(self._shape_width.value()),
                "fill": fill,
                "opacity": 1.0,
            }
        if key == "image":
            return {"path": self._image_path}
        if key == "smart_pen":
            fill = self._smart_fill.color_hex() if self._smart_fill_enabled.isChecked() else None
            return {
                "mode": str(self._smart_mode.currentData()),
                "stroke": self._smart_stroke.color_hex(),
                "width": float(self._smart_width.value()),
                "fill": fill,
                "opacity": 1.0,
            }
        if key == "note":
            return {"text": self._note_text.toPlainText().strip(), "color": self._note_color.color_hex()}
        return {}


class AnnotationPanel(QWidget):
    """批注面板：列出文档中的批注，可跳转与删除。"""

    jumpRequested = Signal(int, object)     # (页序号, 矩形元组)
    deleteRequested = Signal(int, int, str)  # (页序号, xref, 唯一标识 uid)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[AnnotationInfo] = []

        header = QFrame()
        header.setObjectName("panelTitleBar")
        header.setFixedHeight(36)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(10, 0, 10, 0)
        self._title = QLabel("批注")
        self._title.setStyleSheet(f"font-weight: 600; color: {theme.TEXT};")
        header_layout.addWidget(self._title)
        header_layout.addStretch(1)

        self._list = QListWidget()
        self._list.setMinimumHeight(170)  # 默认至少显示 6 行批注
        self._list.setToolTip("单击批注可跳转到所在页面；选中后可点下方按钮删除")
        self._list.itemClicked.connect(self._on_item_clicked)
        self._list.currentRowChanged.connect(self._on_row_changed)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(8, 6, 8, 8)
        self._delete_btn = QPushButton("删除所选批注")
        self._delete_btn.setEnabled(False)
        self._delete_btn.setToolTip("删除列表中选中的本软件批注（删除后可用 Ctrl+Z 撤销）")
        self._delete_btn.clicked.connect(self._delete_current)
        btn_row.addWidget(self._delete_btn)
        btn_row.addStretch(1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(header)
        layout.addWidget(self._list, 1)
        layout.addLayout(btn_row)

    def set_annotations(self, items: list[AnnotationInfo]) -> None:
        """刷新批注列表。"""
        self._items = list(items)
        self._list.blockSignals(True)
        self._list.clear()
        for info in self._items:
            prefix = f"第 {info.page_index + 1} 页"
            origin = "" if info.ours else "（其它来源）"
            item = QListWidgetItem(f"{prefix} · {info.kind} · {info.summary}{origin}")
            item.setToolTip(f"{prefix}　{info.kind}\n{info.content or info.summary}")
            self._list.addItem(item)
        self._list.blockSignals(False)
        self._title.setText(f"批注（{len(self._items)}）")
        self._delete_btn.setEnabled(False)

    def count(self) -> int:
        """批注条数。"""
        return len(self._items)

    def _row_deletable(self, row: int) -> bool:
        """该行是否可删除（仅本软件写入的批注支持在面板删除）。"""
        return 0 <= row < len(self._items) and self._items[row].ours

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        """点击批注 → 请求跳转。"""
        row = self._list.row(item)
        if 0 <= row < len(self._items):
            info = self._items[row]
            self.jumpRequested.emit(info.page_index, None)
            self._delete_btn.setEnabled(self._row_deletable(row))

    def _on_row_changed(self, row: int) -> None:
        """选中行变化时更新按钮可用状态。"""
        self._delete_btn.setEnabled(self._row_deletable(row))

    def _delete_current(self) -> None:
        """删除当前选中的批注（携带页序号、xref 与唯一标识 uid）。"""
        row = self._list.currentRow()
        if not self._row_deletable(row):
            return
        info = self._items[row]
        self.deleteRequested.emit(info.page_index, info.xref, info.uid)
