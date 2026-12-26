"""属性面板：对选中对象显示 / 编辑字号、颜色、加粗斜体、旋转、透明度、边框填充。

仅负责界面与信号，真正写 PDF 由主窗口调用 ``core.overlays`` 完成。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from pdf_editor.core import overlays
from pdf_editor.core.annotations import FONT_CHOICES
from pdf_editor.ui import theme
from pdf_editor.ui.tool_panel import ColorButton


def _hint(text: str) -> QLabel:
    """灰色提示文字。"""
    label = QLabel(text)
    label.setObjectName("hintLabel")
    label.setWordWrap(True)
    return label


def _row(label_text: str, widget: QWidget) -> QWidget:
    """构造“标签 + 控件”一行。"""
    holder = QWidget()
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    label = QLabel(label_text)
    label.setFixedWidth(56)
    label.setStyleSheet(f"color: {theme.TEXT_MUTED};")
    layout.addWidget(label)
    layout.addWidget(widget, 1)
    return holder


def _opacity_holder(slider: QSlider, value_label: QLabel) -> QWidget:
    """构造“滑杆 + 百分比”组合。"""
    holder = QWidget()
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(slider, 1)
    layout.addWidget(value_label)
    return holder


class PropertyPanel(QWidget):
    """属性面板：根据当前选中对象动态重建编辑表单。"""

    applyRequested = Signal(object, dict)   # (对象, 待应用的属性 dict)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._obj: overlays.MovableObject | None = None
        self._objects: list[overlays.MovableObject] = []
        self._doc = None  # 底层 pymupdf.Document（读取批注属性用）

        header = QFrame()
        header.setObjectName("panelTitleBar")
        header.setFixedHeight(36)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(10, 0, 10, 0)
        self._title = QLabel("属性")
        self._title.setStyleSheet(f"font-weight: 600; color: {theme.TEXT};")
        header_layout.addWidget(self._title)
        header_layout.addStretch(1)

        self._body = QWidget()
        self._form = QVBoxLayout(self._body)
        self._form.setContentsMargins(14, 14, 14, 14)
        self._form.setSpacing(10)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(header)
        outer.addWidget(self._body, 1)

        self._clear_form()
        self.set_selection([])

    def set_document(self, doc) -> None:
        """设置底层文档对象（用于读取批注属性；可传 None）。"""
        self._doc = doc

    # ------------------------------------------------------------------
    def set_selection(self, objects) -> None:
        """按当前选中对象重建表单。"""
        self._objects = [obj for obj in (objects or []) if obj is not None]
        self._obj = self._objects[0] if len(self._objects) == 1 else None
        self._clear_form()
        if not self._objects:
            self._form.addWidget(_hint("未选中对象。用“选择”工具点击或框选对象后，可在此编辑其属性。"))
            self._form.addStretch(1)
            self._title.setText("属性")
            return
        if len(self._objects) > 1:
            self._build_multi_form()
            self._title.setText("属性（多个对象）")
            return
        obj = self._obj
        assert obj is not None
        if obj.source in overlays.ORIG_SOURCES:
            self._build_source_form(obj)
            self._title.setText(f"属性：{obj.label}")
            return
        if obj.source == overlays.SOURCE_ANNOT:
            self._build_annot_form(obj)
        elif obj.kind == overlays.OVERLAY_TEXT:
            self._build_text_form(obj)
        else:
            self._build_image_form(obj)
        self._title.setText(f"属性：{obj.label}")

    # ------------------------------------------------------------------
    def _clear_form(self) -> None:
        """清空表单。"""
        while self._form.count():
            item = self._form.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _build_apply_button(self) -> None:
        """在表单底部加“应用”按钮。"""
        btn = QPushButton("应用到对象")
        btn.setObjectName("primaryButton")
        btn.clicked.connect(self._emit_apply)
        self._form.addWidget(btn)
        self._form.addStretch(1)

    def _opacity_widget(self, initial: float) -> tuple[QSlider, QLabel]:
        """透明度滑杆（5~100%）。"""
        slider = QSlider(Qt.Horizontal)
        slider.setRange(5, 100)
        slider.setValue(max(5, min(100, int(round(float(initial) * 100)))))
        value_label = QLabel(f"{slider.value()}%")
        value_label.setFixedWidth(44)
        slider.valueChanged.connect(lambda v: value_label.setText(f"{v}%"))
        return slider, value_label

    # ------------------------------------------------------------------
    # 单个对象表单
    # ------------------------------------------------------------------
    def _build_text_form(self, obj: overlays.MovableObject) -> None:
        """文字 overlay：字体 / 字号 / 颜色 / 加粗 / 斜体 / 透明度。"""
        props = overlays.get_object_properties(self._doc, obj)
        self._font = QComboBox()
        for label, _files in FONT_CHOICES:
            self._font.addItem(label)
        index = self._font.findText(str(props.get("font_label", "微软雅黑")))
        self._font.setCurrentIndex(index if index >= 0 else 0)

        self._fontsize = QSpinBox()
        self._fontsize.setRange(4, 300)
        self._fontsize.setValue(int(round(float(props.get("fontsize", 14.0)))))
        self._fontsize.setSuffix(" pt")

        self._color = ColorButton(str(props.get("color", "#1F2328")), title="选择文字颜色")
        self._bold = QCheckBox("加粗")
        self._bold.setChecked(bool(props.get("bold", False)))
        self._italic = QCheckBox("斜体")
        self._italic.setChecked(bool(props.get("italic", False)))

        self._opacity, self._opacity_label = self._opacity_widget(float(props.get("opacity", 1.0)))

        self._form.addWidget(_hint("文字对象：修改字号 / 颜色 / 加粗 / 斜体后会重写该文本框内容。"))
        self._form.addWidget(_row("字体", self._font))
        self._form.addWidget(_row("字号", self._fontsize))
        self._form.addWidget(_row("颜色", self._color))
        bold_row = QWidget()
        bold_layout = QHBoxLayout(bold_row)
        bold_layout.setContentsMargins(0, 0, 0, 0)
        bold_layout.addWidget(self._bold)
        bold_layout.addWidget(self._italic)
        bold_layout.addStretch(1)
        self._form.addWidget(_row("样式", bold_row))
        self._form.addWidget(_row("透明度", _opacity_holder(self._opacity, self._opacity_label)))
        if not (props.get("text")):
            self._form.addWidget(_hint("该对象是旧版本创建的文字，未保存原文，无法修改字体样式。"))
        self._build_apply_button()

    def _build_annot_form(self, obj: overlays.MovableObject) -> None:
        """形状 / 批注：描边 / 填充 / 线宽 / 透明度。"""
        # 用真实文档读取批注属性（仅 UI 展示需要；主窗口会重新写回）
        props = overlays.get_object_properties(self._doc, obj)
        self._stroke = ColorButton(str(props.get("stroke") or "#1F6FEB"), title="选择描边颜色")
        self._fill_enabled = QCheckBox("启用填充")
        self._fill = ColorButton(str(props.get("fill") or "#BFE0FF"), title="选择填充颜色")
        self._fill_enabled.setChecked(bool(props.get("fill")))
        self._fill.setEnabled(self._fill_enabled.isChecked())
        self._fill_enabled.toggled.connect(self._fill.setEnabled)

        self._width = QSpinBox()
        self._width.setRange(0, 100)
        self._width.setValue(int(round(float(props.get("width", 1.0)))))
        self._width.setSuffix(" pt")

        self._opacity, self._opacity_label = self._opacity_widget(float(props.get("opacity", 1.0)))

        self._form.addWidget(_hint(f"批注（{obj.kind}）：修改描边 / 填充 / 线宽 / 透明度。"))
        self._form.addWidget(_row("描边", self._stroke))
        self._form.addWidget(_row("填充", self._fill))
        self._form.addWidget(self._fill_enabled)
        self._form.addWidget(_row("线宽", self._width))
        self._form.addWidget(_row("透明度", _opacity_holder(self._opacity, self._opacity_label)))
        self._build_apply_button()

    def _build_image_form(self, obj: overlays.MovableObject) -> None:
        """图片 overlay：透明度。"""
        props = overlays.get_object_properties(self._doc, obj)
        self._opacity, self._opacity_label = self._opacity_widget(float(props.get("opacity", 1.0)))
        self._form.addWidget(_hint("图片对象：仅支持修改透明度。"))
        self._form.addWidget(_row("透明度", _opacity_holder(self._opacity, self._opacity_label)))
        self._build_apply_button()

    def _build_source_form(self, obj: overlays.MovableObject) -> None:
        """原有内容对象（原有文字 / 原有图片 / 原有图形）：仅展示操作提示，不提供样式表单。"""
        if obj.source == overlays.SOURCE_TEXT:
            tip = (
                "原有文字对象：按住拖动可移动位置（移动后成为可继续拖动的文字对象）；"
                "双击或使用“改文字”工具可修改内容；Delete 删除。\n"
                "字体 / 字号 / 颜色沿用原文自动匹配，不支持在此修改。"
            )
        elif obj.source == overlays.SOURCE_SHAPE:
            tip = (
                "原有图形对象（矩形 / 表格 / 线条等）：按住拖动可移动位置（移动后成为可继续拖动的图形对象）；"
                "拖四角手柄可缩放，Delete 删除。\n"
                "图形内的文字不随图形缩放；线宽 / 颜色沿原样重绘，不支持在此修改样式。"
            )
        else:
            tip = (
                "原有图片对象：按住拖动可移动位置（移动后成为可继续拖动的图片对象）；"
                "Delete 删除。不支持在此修改样式。"
            )
        self._form.addWidget(_hint(tip))
        self._form.addStretch(1)

    def _build_multi_form(self) -> None:
        """多选：仅支持统一设置透明度。"""
        self._opacity, self._opacity_label = self._opacity_widget(1.0)
        tip = f"已选中 {len(self._objects)} 个对象。多选时仅支持统一修改透明度。"
        if any(obj.source in overlays.ORIG_SOURCES for obj in self._objects):
            tip += "（原有文字 / 原有图片不支持修改透明度，应用时自动跳过）"
        if any(obj.source == overlays.SOURCE_SHAPE for obj in self._objects):
            tip += "原有图形不支持在属性面板修改样式，应用时自动跳过。"
        self._form.addWidget(_hint(tip))
        self._form.addWidget(_row("透明度", _opacity_holder(self._opacity, self._opacity_label)))
        self._build_apply_button()

    # ------------------------------------------------------------------
    def _emit_apply(self) -> None:
        """收集表单值并发出应用信号。"""
        if not self._objects:
            return
        if len(self._objects) == 1 and self._objects[0].source in overlays.ORIG_SOURCES:
            return  # 原有文字 / 图片只展示提示，没有可应用的样式表单
        if len(self._objects) > 1:
            payload = {"opacity": self._opacity.value() / 100.0}
            self.applyRequested.emit(self._objects, payload)
            return
        obj = self._obj
        if obj is None:
            return
        if obj.source == overlays.SOURCE_ANNOT:
            payload = {
                "stroke": self._stroke.color_hex(),
                "fill": self._fill.color_hex() if self._fill_enabled.isChecked() else "",
                "width": float(self._width.value()),
                "opacity": self._opacity.value() / 100.0,
            }
        elif obj.kind == overlays.OVERLAY_TEXT:
            payload = {
                "font_label": self._font.currentText(),
                "fontsize": float(self._fontsize.value()),
                "color": self._color.color_hex(),
                "bold": self._bold.isChecked(),
                "italic": self._italic.isChecked(),
                "opacity": self._opacity.value() / 100.0,
            }
        else:
            payload = {"opacity": self._opacity.value() / 100.0}
        self.applyRequested.emit(obj, payload)
