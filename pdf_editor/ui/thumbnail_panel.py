"""左侧缩略图面板：每页缩略图 + 页码，支持多选、点击跳转与拖拽重排。

第 2 轮增强（拖拽重排 + 让位动画）：
- 列表仍基于 ``QListWidget``（保留 ``_list`` 的既有接口与测试兼容性）；
- 拖拽由自定义事件处理接管（不再使用 Qt 内置 InternalMove）：
  按下并移动超过阈值后进入拖拽状态，被拖磁贴半透明跟随鼠标；
  根据被拖磁贴中心计算目标插入缝，其它磁贴用缓动动画（含错峰延迟）
  滑向新槽位——把上方页面往下拖时，下方页面依次上移填补空隙；
- 拖到列表上下边缘自动滚动，按 Esc 取消拖拽恢复原位；
- 松开鼠标后发出 ``pagesReordered(新顺序)``，主窗口负责真正重排文档。
"""

from __future__ import annotations

import time

from PySide6.QtCore import QItemSelectionModel, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pdf_editor.core.document import PdfDocument
from pdf_editor.ui import theme

THUMB_WIDTH = 148
THUMB_MAX_HEIGHT = 200
BATCH_SIZE = 2

DRAG_THRESHOLD = 6
ANIM_DURATION_MS = 170
STAGGER_MS = 18
TIMER_MS = 16
EDGE_SCROLL_MARGIN = 28
EDGE_SCROLL_STEP = 14


class _ThumbListWidget(QListWidget):
    """只负责显示与选择；拖拽手势转发给 ThumbnailPanel 的动画控制器。"""

    def __init__(self, panel: "ThumbnailPanel") -> None:
        super().__init__(panel)
        self._panel = panel
        self._press_pos: QPoint | None = None
        self._press_row: int = -1

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint()
            index = self.indexAt(pos)
            self._press_pos = pos
            self._press_row = index.row() if index.isValid() else -1
        else:
            self._press_pos = None
            self._press_row = -1
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if (self._press_pos is not None and self._press_row >= 0
                and (event.buttons() & Qt.LeftButton)):
            cur = event.position().toPoint()
            if not self._panel._drag_active:
                if (cur - self._press_pos).manhattanLength() >= max(
                    QApplication.startDragDistance(), DRAG_THRESHOLD
                ):
                    self._panel._begin_drag(self._press_row, self._press_pos, cur)
            if self._panel._drag_active:
                self._panel._update_drag(cur)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._panel._drag_active:
            self._panel._finish_drag(event.position().toPoint())
            self._press_pos = None
            self._press_row = -1
            event.accept()
            return
        self._press_pos = None
        self._press_row = -1
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape and self._panel._drag_active:
            self._panel._cancel_drag()
            event.accept()
            return
        super().keyPressEvent(event)


class _ReorderOverlay(QWidget):
    """拖拽期间覆盖在列表视口上的绘制层（自绘磁贴 + 位移动画）。"""

    def __init__(self, panel: "ThumbnailPanel") -> None:
        super().__init__(panel._list.viewport())
        self._panel = panel
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.hide()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        self._panel._paint_drag_overlay(painter)
        painter.end()


class ThumbnailPanel(QWidget):
    """页面缩略图列表。

    信号：
        pageClicked(int)      —— 用户点击某页（主窗口负责跳转）
        selectionChanged(list) —— 选中的页序号集合变化
        pagesReordered(list)   —— 拖拽后的新顺序（元素为原页序号）
    """

    pageClicked = Signal(int)
    selectionChanged = Signal(list)
    pagesReordered = Signal(list)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._doc: PdfDocument | None = None
        self._pending: list[int] = []
        self._items: dict[int, QListWidgetItem] = {}
        self._timer = QTimer(self)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._render_batch)

        # --- 拖拽 / 让位动画状态 ---
        self._drag_active: bool = False
        self._drag_row: int = -1
        self._drag_page: int = -1
        self._drag_grab_dy: float = 0.0
        self._drag_cursor: QPoint = QPoint()
        self._drag_target_order: list[int] = []
        self._tile_offsets: dict[int, float] = {}
        self._tile_last_targets: dict[int, float] = {}
        self._tile_anims: dict[int, tuple[float, float, int, int]] = {}
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(TIMER_MS)
        self._anim_timer.timeout.connect(self._on_anim_tick)

        header = QFrame()
        header.setObjectName("panelTitleBar")
        header.setFixedHeight(36)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(10, 0, 10, 0)
        title = QLabel("页面缩略图")
        title.setStyleSheet(f"font-weight: 600; color: {theme.TEXT};")
        hint = QLabel("拖拽页面可重排")
        hint.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 9pt;")
        header_layout.addWidget(title)
        header_layout.addStretch(1)
        header_layout.addWidget(hint)

        self._list = _ThumbListWidget(self)
        self._list.setViewMode(QListWidget.IconMode)
        self._list.setFlow(QListWidget.TopToBottom)
        self._list.setWrapping(False)
        self._list.setMovement(QListWidget.Static)
        self._list.setResizeMode(QListWidget.Adjust)
        self._list.setIconSize(QSize(THUMB_WIDTH, THUMB_MAX_HEIGHT))
        self._list.setGridSize(QSize(THUMB_WIDTH + 22, THUMB_MAX_HEIGHT + 40))
        self._list.setSpacing(4)
        self._list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self._list.setWordWrap(True)
        # 拖拽改由 _ThumbListWidget + 自绘覆盖层实现（禁用 Qt 内置拖放）
        self._list.setDragEnabled(False)
        self._list.setAcceptDrops(False)
        self._list.setDropIndicatorShown(False)
        self._list.setDragDropMode(QAbstractItemView.NoDragDrop)
        self._list.setDefaultDropAction(Qt.MoveAction)
        self._list.setMouseTracking(True)
        self._list.itemClicked.connect(self._on_item_clicked)
        self._list.itemSelectionChanged.connect(self._on_selection_changed)
        self._list.model().rowsMoved.connect(self._on_rows_moved)

        self._overlay = _ReorderOverlay(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(header)
        layout.addWidget(self._list, 1)

    # ------------------------------------------------------------------
    def set_document(self, doc: PdfDocument | None, current_page: int = 0) -> None:
        """重建整个缩略图列表（文档结构变化后调用）。"""
        self._cancel_drag()
        self._doc = doc
        self._pending.clear()
        self._timer.stop()
        self._items.clear()
        self._list.blockSignals(True)
        self._list.clear()
        if doc is not None and doc.is_open:
            for index in range(doc.page_count):
                item = QListWidgetItem(f"第 {index + 1} 页")
                item.setData(Qt.UserRole, index)
                item.setTextAlignment(Qt.AlignHCenter)
                item.setSizeHint(QSize(THUMB_WIDTH + 22, THUMB_MAX_HEIGHT + 40))
                item.setToolTip(f"第 {index + 1} 页\n单击跳转，Ctrl/Shift 可多选，拖拽可重排（拖到上下边缘自动滚动，Esc 取消）")
                self._list.addItem(item)
                self._items[index] = item
                self._pending.append(index)
        self._list.blockSignals(False)
        if self._pending:
            self._timer.start()
        self.set_current_page(current_page)

    def refresh(self) -> None:
        """页内内容变化：重新渲染所有缩略图（保留当前页）。"""
        current = self.current_page()
        selected = self.selected_pages()
        self.set_document(self._doc, current)
        self.select_pages(selected)

    def current_page(self) -> int:
        """当前高亮的页序号。"""
        row = self._list.currentRow()
        return max(0, row)

    def set_current_page(self, index: int) -> None:
        """更新“当前页”指示（不改变用户的多选状态）。

        只移动当前索引（``QItemSelectionModel.NoUpdate``）并把该项滚动到可见区域，
        不会清空或改变已选中的页面集合。
        """
        count = self._list.count()
        if count == 0:
            return
        index = max(0, min(index, count - 1))
        model_index = self._list.model().index(index, 0)
        selection = self._list.selectionModel()
        if selection is None:
            return
        self._list.blockSignals(True)
        selection.setCurrentIndex(model_index, QItemSelectionModel.NoUpdate)
        self._list.blockSignals(False)
        item = self._list.item(index)
        if item is not None:
            self._list.scrollToItem(item, QAbstractItemView.EnsureVisible)

    def selected_pages(self) -> list[int]:
        """返回当前选中的页序号（升序）。"""
        result: list[int] = []
        for item in self._list.selectedItems():
            data = item.data(Qt.UserRole)
            if data is not None:
                result.append(int(data))
        return sorted(result)

    def select_pages(self, pages: list[int]) -> None:
        """按页序号选中若干项（空列表表示不选）。"""
        self._list.blockSignals(True)
        self._list.clearSelection()
        for index in pages:
            item = self._items.get(int(index))
            if item is not None:
                item.setSelected(True)
        self._list.blockSignals(False)

    def select_all(self) -> None:
        """全选所有页面。"""
        self._list.selectAll()

    # ------------------------------------------------------------------
    def _render_thumb(self, index: int) -> QIcon | None:
        """渲染单页缩略图（带细边框）。"""
        if self._doc is None or not self._doc.is_open:
            return None
        try:
            width_pt, height_pt = self._doc.page_size(index)
        except Exception:  # noqa: BLE001
            return None
        if width_pt <= 1 or height_pt <= 1:
            return None
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        zoom = THUMB_WIDTH / width_pt
        if height_pt * zoom > THUMB_MAX_HEIGHT:
            zoom = THUMB_MAX_HEIGHT / height_pt
        try:
            pix = self._doc.render_page(index, zoom, dpr)
        except Exception:  # noqa: BLE001
            return None
        image = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(dpr)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing, False)
        pen = QPen(QColor("#B4BBC7"))
        pen.setWidthF(1.0)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        logical_w = pix.width / dpr
        logical_h = pix.height / dpr
        painter.drawRect(0, 0, int(logical_w) - 1, int(logical_h) - 1)
        painter.end()
        return QIcon(pixmap)

    def _render_batch(self) -> None:
        """定时分批渲染缩略图，避免一次性卡住界面。"""
        rendered = 0
        while self._pending and rendered < BATCH_SIZE:
            index = self._pending.pop(0)
            item = self._items.get(index)
            if item is None:
                continue
            icon = self._render_thumb(index)
            if icon is not None:
                item.setIcon(icon)
            rendered += 1
        if not self._pending:
            self._timer.stop()

    # ------------------------------------------------------------------
    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        """点击缩略图 → 发出跳转信号。"""
        data = item.data(Qt.UserRole)
        if data is not None:
            self.pageClicked.emit(int(data))

    def _on_selection_changed(self) -> None:
        """选中项变化 → 发出选择信号。"""
        self.selectionChanged.emit(self.selected_pages())

    def _on_rows_moved(self, *_args) -> None:
        """拖拽排序完成 → 根据条目携带的原始页序号计算新顺序。"""
        if self._doc is None or not self._doc.is_open:
            return
        order: list[int] = []
        for row in range(self._list.count()):
            item = self._list.item(row)
            if item is None:
                return
            data = item.data(Qt.UserRole)
            if data is None:
                return
            order.append(int(data))
        if len(order) != self._doc.page_count or sorted(order) != list(range(self._doc.page_count)):
            return
        self.pagesReordered.emit(order)

    # ==================================================================
    # 拖拽重排 + 让位动画
    # ==================================================================
    def _now_ms(self) -> int:
        """单调毫秒时钟。"""
        return int(time.monotonic() * 1000)

    def _tile_rect(self, row: int) -> QRect:
        """某行磁贴在列表视口坐标系中的原始矩形。"""
        item = self._list.item(row)
        if item is None:
            return QRect()
        return self._list.visualItemRect(item)

    def _tile_metrics(self) -> tuple[float, float, float]:
        """返回 (首行顶部 y, 行间距 pitch, 磁贴高度)。"""
        count = self._list.count()
        if count <= 0:
            return 0.0, 1.0, 1.0
        first = self._tile_rect(0)
        tile_h = float(max(1, first.height()))
        if count >= 2:
            second = self._tile_rect(1)
            pitch = float(second.top() - first.top())
            if pitch <= 1.0:
                pitch = float(max(1, self._list.gridSize().height()))
        else:
            pitch = float(max(1, self._list.gridSize().height() or tile_h))
        return float(first.top()), pitch, tile_h

    def is_dragging(self) -> bool:
        """当前是否处于拖拽重排状态。"""
        return self._drag_active

    def drag_preview_order(self) -> list[int]:
        """拖拽中的目标顺序（元素为原页序号）；未拖拽时返回当前顺序。"""
        if not self._drag_active:
            return list(range(self._list.count()))
        return [int(self._list.item(row).data(Qt.UserRole)) for row in self._drag_target_order]

    def drag_offsets(self) -> dict[int, float]:
        """拖拽中各磁贴相对原位的 y 偏移（供测试/调试观察让位动画）。"""
        return dict(self._tile_offsets)

    def _begin_drag(self, row: int, press_pos: QPoint, cur_pos: QPoint) -> None:
        """达到拖拽阈值：进入拖拽状态并显示自绘动画层。"""
        if self._doc is None or not self._doc.is_open:
            return
        count = self._list.count()
        if count <= 1 or not (0 <= row < count):
            return
        item = self._list.item(row)
        if item is None:
            return
        rect = self._tile_rect(row)
        self._drag_active = True
        self._drag_row = row
        self._drag_page = int(item.data(Qt.UserRole))
        self._drag_grab_dy = float(press_pos.y() - rect.top())
        self._drag_cursor = QPoint(cur_pos)
        self._tile_offsets = {r: 0.0 for r in range(count)}
        self._tile_last_targets = {r: 0.0 for r in range(count)}
        self._tile_anims = {}
        self._drag_target_order = list(range(count))
        viewport = self._list.viewport()
        self._overlay.setGeometry(viewport.rect())
        self._overlay.raise_()
        self._overlay.show()
        self._overlay.update()
        self._update_drag(cur_pos)

    def _update_drag(self, pos: QPoint) -> None:
        """鼠标移动：更新被拖磁贴位置、目标插入缝与让位动画目标。"""
        if not self._drag_active:
            return
        count = self._list.count()
        if count <= 0:
            self._cancel_drag()
            return
        self._drag_cursor = QPoint(pos)
        top0, pitch, tile_h = self._tile_metrics()
        dragged_center = float(pos.y()) - self._drag_grab_dy + tile_h / 2.0
        drag_row = self._drag_row
        remaining = [r for r in range(count) if r != drag_row]
        # 计算插入位置：剩余磁贴原始中心在拖动中心上方的数量
        insert_at = 0
        for r in remaining:
            center = top0 + r * pitch + tile_h / 2.0
            if center < dragged_center:
                insert_at += 1
            else:
                break
        new_order = remaining[:insert_at] + [drag_row] + remaining[insert_at:]
        changed = new_order != self._drag_target_order
        self._drag_target_order = new_order
        if changed or not self._tile_last_targets:
            now = self._now_ms()
            for slot, r in enumerate(new_order):
                if r == drag_row:
                    continue
                target = float((slot - r) * pitch)
                previous = self._tile_last_targets.get(r, 0.0)
                if abs(target - previous) < 0.5:
                    continue
                current = self._tile_offsets.get(r, 0.0)
                # 距离空位越近的磁贴越先开始移动，形成“依次填补”的错峰效果
                delay = STAGGER_MS * min(abs(slot - insert_at), 4)
                self._tile_anims[r] = (current, target, now + delay, ANIM_DURATION_MS)
                self._tile_last_targets[r] = target
            if changed:
                self._anim_timer.start()
        viewport = self._list.viewport()
        self._overlay.setGeometry(viewport.rect())
        self._overlay.raise_()
        self._overlay.update()
        self._maybe_auto_scroll()

    def _maybe_auto_scroll(self) -> None:
        """拖到视口上下边缘时自动滚动列表。"""
        if not self._drag_active:
            return
        viewport = self._list.viewport()
        bar = self._list.verticalScrollBar()
        y = self._drag_cursor.y()
        if y < EDGE_SCROLL_MARGIN:
            bar.setValue(max(bar.minimum(), bar.value() - EDGE_SCROLL_STEP))
        elif y > viewport.height() - EDGE_SCROLL_MARGIN:
            bar.setValue(min(bar.maximum(), bar.value() + EDGE_SCROLL_STEP))

    def _on_anim_tick(self) -> None:
        """动画帧：插值磁贴偏移并重绘；无动画且无需滚动时停表。"""
        if not self._drag_active:
            self._anim_timer.stop()
            return
        was_near_edge = False
        viewport = self._list.viewport()
        y = self._drag_cursor.y()
        if y < EDGE_SCROLL_MARGIN or y > viewport.height() - EDGE_SCROLL_MARGIN:
            was_near_edge = True
            # 滚动后鼠标在内容中的位置变化，重新计算目标空位（内部会执行边缘滚动）
            self._update_drag(self._drag_cursor)
        now = self._now_ms()
        animating = False
        for r in list(self._tile_anims.keys()):
            start_from, target, start_ms, duration = self._tile_anims[r]
            if now < start_ms:
                animating = True
                continue
            progress = min(1.0, (now - start_ms) / max(1, duration))
            eased = 1.0 - (1.0 - progress) ** 3
            self._tile_offsets[r] = start_from + (target - start_from) * eased
            if progress >= 1.0:
                self._tile_offsets[r] = target
                del self._tile_anims[r]
            else:
                animating = True
        self._overlay.setGeometry(viewport.rect())
        self._overlay.raise_()
        self._overlay.update()
        if animating or was_near_edge:
            self._anim_timer.start()
        else:
            self._anim_timer.stop()

    def _finish_drag(self, _pos: QPoint) -> None:
        """松开鼠标：按目标顺序发出重排信号并结束拖拽状态。"""
        if not self._drag_active:
            return
        order: list[int] = []
        for row in self._drag_target_order:
            item = self._list.item(row)
            if item is None:
                self._cancel_drag()
                return
            data = item.data(Qt.UserRole)
            if data is None:
                self._cancel_drag()
                return
            order.append(int(data))
        self._end_drag_visuals()
        count = self._list.count()
        if (len(order) == count and sorted(order) == list(range(count))
                and order != list(range(count))):
            self.pagesReordered.emit(order)

    def _cancel_drag(self) -> None:
        """取消拖拽（Esc / 文档重建）：不发出重排信号。"""
        if not self._drag_active:
            return
        self._end_drag_visuals()

    def _end_drag_visuals(self) -> None:
        """清理拖拽与动画状态并隐藏覆盖层。"""
        self._anim_timer.stop()
        self._drag_active = False
        self._drag_row = -1
        self._drag_page = -1
        self._tile_anims.clear()
        self._tile_offsets.clear()
        self._tile_last_targets.clear()
        self._drag_target_order = []
        self._overlay.hide()

    # ------------------------------------------------------------------
    def _paint_tile(self, painter: QPainter, rect: QRect, item: QListWidgetItem,
                    row: int, *, dragging: bool = False) -> None:
        """绘制单个缩略图磁贴（选中/当前页/被拖状态）。"""
        painter.save()
        box = QRectF(rect).adjusted(2.5, 2.5, -2.5, -2.5)
        selected = item.isSelected()
        current = row == self.current_page()
        if dragging:
            painter.setOpacity(0.88)
            painter.setBrush(QColor("#FFFFFF"))
            pen = QPen(QColor(theme.PRIMARY), 2.0)
        elif selected:
            painter.setBrush(QColor(theme.PRIMARY_LIGHT))
            pen = QPen(QColor("#FFC9B9"), 1.5)
        elif current:
            painter.setBrush(QColor("#FFFFFF"))
            pen = QPen(QColor(theme.PRIMARY), 1.2)
        else:
            painter.setBrush(QColor("#FFFFFF"))
            pen = QPen(QColor(theme.BORDER), 1.0)
        painter.setPen(pen)
        painter.drawRoundedRect(box, 6, 6)

        # 缩略图
        icon = item.icon()
        icon_rect = QRectF(rect).adjusted(8, 8, -8, -28)
        if not icon.isNull():
            icon.paint(painter, icon_rect.toRect(), Qt.AlignCenter)
        else:
            painter.setPen(QColor(theme.TEXT_MUTED))
            painter.drawText(icon_rect, Qt.AlignCenter, item.text())

        # 页码标签
        label = item.text()
        font = QFont(painter.font())
        font.setPointSize(9)
        font.setBold(bool(selected or current or dragging))
        painter.setFont(font)
        if dragging or selected:
            painter.setPen(QColor(theme.PRIMARY_DARK))
        else:
            painter.setPen(QColor(theme.TEXT))
        label_rect = QRectF(rect).adjusted(4, rect.height() - 26, -4, -4)
        painter.drawText(label_rect, Qt.AlignCenter, label)
        painter.restore()

    def _paint_drag_overlay(self, painter: QPainter) -> None:
        """绘制拖拽覆盖层：占位虚线框 + 让位中的其它磁贴 + 跟随鼠标的被拖磁贴。"""
        if not self._drag_active:
            return
        painter.fillRect(self._overlay.rect(), QColor(theme.BG_PANEL))
        count = self._list.count()
        if count <= 0:
            return
        top0, pitch, tile_h = self._tile_metrics()
        drag_row = self._drag_row
        # 目标槽位占位框
        target_dragged_slot = self._drag_target_order.index(drag_row) if drag_row in self._drag_target_order else drag_row
        placeholder = QRectF(4.0, top0 + target_dragged_slot * pitch + 3.0,
                             float(self._list.viewport().width() - 8), tile_h - 6.0)
        pen = QPen(QColor(theme.PRIMARY), 1.5, Qt.DashLine)
        painter.setPen(pen)
        fill = QColor(theme.PRIMARY_LIGHT)
        fill.setAlpha(150)
        painter.setBrush(fill)
        painter.drawRoundedRect(placeholder, 6, 6)

        first = self._tile_rect(0)
        tile_w = float(first.width())
        x = float(first.left())
        for row in range(count):
            item = self._list.item(row)
            if item is None:
                continue
            orig = self._tile_rect(row)
            if row == drag_row:
                dragged_top = float(self._drag_cursor.y()) - self._drag_grab_dy
                rect = QRect(int(x), int(round(dragged_top)), int(tile_w), orig.height())
                self._paint_tile(painter, rect, item, row, dragging=True)
            else:
                offset = float(self._tile_offsets.get(row, 0.0))
                if abs(offset) < 0.5:
                    offset = 0.0
                rect = QRect(orig.left(), int(round(orig.top() + offset)), orig.width(), orig.height())
                self._paint_tile(painter, rect, item, row)
