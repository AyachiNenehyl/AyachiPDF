"""对象图层面板：列出当前页可编辑对象，支持点选 / 显隐 / 锁定 / 上移下移。

仅负责界面与信号，真正的 PDF 修改由主窗口调用 ``core.overlays`` 完成。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from pdf_editor.core import overlays
from pdf_editor.ui import theme


class LayerPanel(QWidget):
    """列出某页所有可编辑对象（overlay + 本软件批注）。"""

    objectSelected = Signal(object)        # 点击某行：同步主画布选中
    visibilityToggled = Signal(object, bool)   # (对象, 是否可见)
    lockToggled = Signal(object, bool)         # (对象, 是否锁定)
    moveUpRequested = Signal(object)           # 上移层级
    moveDownRequested = Signal(object)         # 下移层级

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._objects: list[overlays.MovableObject] = []
        self._current_obj: overlays.MovableObject | None = None
        self._selected_keys: set[tuple] = set()

        header = QFrame()
        header.setObjectName("panelTitleBar")
        header.setFixedHeight(36)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(10, 0, 10, 0)
        self._title = QLabel("对象图层")
        self._title.setStyleSheet(f"font-weight: 600; color: {theme.TEXT};")
        header_layout.addWidget(self._title)
        header_layout.addStretch(1)

        self._list = QListWidget()
        self._list.setMinimumHeight(140)
        self._list.setToolTip("点击对象同步选中主画布；勾选控制可见与锁定")
        self._list.itemClicked.connect(self._on_item_clicked)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(8, 6, 8, 8)
        self._up_btn = QPushButton("上移")
        self._up_btn.setToolTip("把所选对象上移一层（Ctrl+Z 可撤销）")
        self._down_btn = QPushButton("下移")
        self._down_btn.setToolTip("把所选对象下移一层（Ctrl+Z 可撤销）")
        self._up_btn.clicked.connect(self._move_up)
        self._down_btn.clicked.connect(self._move_down)
        btn_row.addWidget(self._up_btn)
        btn_row.addWidget(self._down_btn)
        btn_row.addStretch(1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(header)
        layout.addWidget(self._list, 1)
        layout.addLayout(btn_row)

        self.set_objects([])

    # ------------------------------------------------------------------
    def set_objects(self, objects: list[overlays.MovableObject]) -> None:
        """刷新当前页对象列表（保留仍然存在的选中高亮）。"""
        self._objects = [obj for obj in (objects or []) if obj is not None]
        keys = {obj.key for obj in self._objects}
        if self._current_obj is not None and self._current_obj.key not in keys:
            self._current_obj = None
        self._list.blockSignals(True)
        self._list.clear()
        for obj in self._objects:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, obj.key)
            row = self._build_row(obj)
            self._list.addItem(item)
            self._list.setItemWidget(item, row)
            item.setSelected(obj.key in self._selected_keys)
        self._list.blockSignals(False)
        self._title.setText(f"对象图层（{len(self._objects)}）")
        self._up_btn.setEnabled(self._current_obj is not None)
        self._down_btn.setEnabled(self._current_obj is not None)

    def set_selected_keys(self, keys) -> None:
        """按对象 key 集合高亮列表行（由主窗口在选择变化后调用）。"""
        self._selected_keys = {tuple(k) for k in (keys or [])}
        for row in range(self._list.count()):
            item = self._list.item(row)
            obj = self._object_for_row(row)
            if obj is None:
                continue
            self._list.blockSignals(True)
            item.setSelected(obj.key in self._selected_keys)
            self._list.blockSignals(False)

    def count(self) -> int:
        """当前页对象数量。"""
        return len(self._objects)

    # ------------------------------------------------------------------
    def _object_for_row(self, row: int) -> overlays.MovableObject | None:
        """按行号取对象。"""
        if 0 <= row < len(self._objects):
            return self._objects[row]
        return None

    def _build_row(self, obj: overlays.MovableObject) -> QWidget:
        """构建一行：可见勾选 + 锁定勾选 + 名称。"""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(6)

        visible = QCheckBox()
        visible.setToolTip("显示 / 隐藏")
        visible.setChecked(not obj.hidden)
        visible.blockSignals(True)
        visible.toggled.connect(lambda checked, o=obj: self.visibilityToggled.emit(o, checked))
        visible.blockSignals(False)

        locked = QCheckBox()
        locked.setToolTip("锁定后不可拖动 / 删除")
        locked.setChecked(obj.locked)
        locked.blockSignals(True)
        locked.toggled.connect(lambda checked, o=obj: self.lockToggled.emit(o, checked))
        locked.blockSignals(False)

        name = QLabel(self._row_label(obj))
        name.setStyleSheet(f"color: {theme.TEXT};")
        name.setToolTip(self._row_tooltip(obj))

        layout.addWidget(visible)
        layout.addWidget(locked)
        layout.addWidget(name, 1)
        return row

    @staticmethod
    def _row_label(obj: overlays.MovableObject) -> str:
        """行内显示名。"""
        prefix = "图" if obj.kind == overlays.OVERLAY_IMAGE else (
            "文" if obj.kind == overlays.OVERLAY_TEXT else "批"
        )
        return f"[{prefix}] {obj.label}"

    @staticmethod
    def _row_tooltip(obj: overlays.MovableObject) -> str:
        """行悬浮提示。"""
        source = "内容流" if obj.source == overlays.SOURCE_OVERLAY else "批注"
        return f"类型：{obj.kind}\n来源：{source}\n标识：{obj.ident or '—'}"

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        """点击行 → 请求主画布同步选中。"""
        row = self._list.row(item)
        obj = self._object_for_row(row)
        if obj is None:
            return
        self._current_obj = obj
        self._up_btn.setEnabled(True)
        self._down_btn.setEnabled(True)
        self.objectSelected.emit(obj)

    def _move_up(self) -> None:
        """上移一层。"""
        if self._current_obj is not None:
            self.moveUpRequested.emit(self._current_obj)

    def _move_down(self) -> None:
        """下移一层。"""
        if self._current_obj is not None:
            self.moveDownRequested.emit(self._current_obj)
