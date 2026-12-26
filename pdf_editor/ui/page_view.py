"""连续页面视图：滚动、缩放、懒渲染缓存与鼠标工具路由。

结构：
- ``_PagesCanvas``  实际绘制所有页面的 QWidget（自己管理页面几何、像素缓存与鼠标手势）；
- ``PageView``      外层 QScrollArea，对主窗口暴露干净的接口与信号。

坐标约定：
- 画布坐标 = 逻辑像素（已乘 zoom，不含 dpr）；
- 页面坐标 = PDF pt（原点为页面左上角，已包含页内旋转，通过 page.rect 计算）。
"""

from __future__ import annotations

from collections import OrderedDict

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QScrollArea, QWidget

from pdf_editor.core import overlays
from pdf_editor.core import text_edit
from pdf_editor.core.document import PdfDocument
from pdf_editor.ui import theme

ZOOM_MIN = 0.25
ZOOM_MAX = 4.0
PAGE_GAP = 14.0
MARGIN = 18.0
CACHE_LIMIT = 12

# 选择工具：对象选中框与手柄的绘制参数（统一橙色，屏幕像素宽度不随缩放变化）
SELECT_BORDER = QColor("#FF8C00")
SELECT_BORDER_WIDTH = 2.0
SELECT_BORDER_HOVER_WIDTH = 3.0
SELECT_HANDLE_SIZE = 8.0
SELECT_HANDLE_HOVER_SIZE = 11.0
SELECT_HANDLE_WIDTH = 1.6
SELECT_HANDLE_TOLERANCE = 9.0     # 四角手柄命中容差（逻辑像素，约 8~10px）
SELECT_MIN_STEP = 3.0          # 判定为拖动 / 框选 / 缩放的最小位移（逻辑像素）
NUDGE_STEP = 1.0               # 方向键 / WASD 微调步长（pt）
NUDGE_STEP_LARGE = 10.0        # Shift + 方向键 / WASD 步长（pt）


# 工具名称
TOOL_SELECT = "select"
TOOL_TEXT = "text"
TOOL_HIGHLIGHT = "highlight"
TOOL_INK = "ink"
TOOL_SHAPE = "shape"
TOOL_IMAGE = "image"
TOOL_NOTE = "note"
TOOL_EDIT_TEXT = "edit_text"


class _PagesCanvas(QWidget):
    """绘制并响应鼠标事件的画布（由 PageView 持有）。"""

    def __init__(self, view: "PageView") -> None:
        super().__init__(view)
        self._view = view
        self._doc: PdfDocument | None = None
        self._zoom: float = 1.0
        self._dpr: float = float(self.devicePixelRatioF() or 1.0)
        self._rects: list[QRectF] = []
        self._sizes_cache: list[tuple[float, float]] = []
        self._sizes_revision: int = -1
        self._cache: "OrderedDict[int, QPixmap]" = OrderedDict()
        self._cache_revision: int = -1
        self._current_page: int = 0
        self._selected_pages: set[int] = set()
        self._search_rects: dict[int, list[QRectF]] = {}
        self._active_search: tuple[int, QRectF] | None = None
        self._tool: str = TOOL_SELECT
        self._shape_kind: str = "rect"

        # 拖拽状态
        self._drag_page: int = -1
        self._drag_start_canvas: QPointF | None = None
        self._drag_cur_canvas: QPointF | None = None
        self._drag_start_pdf: tuple[float, float] = (0.0, 0.0)
        self._drag_cur_pdf: tuple[float, float] = (0.0, 0.0)
        self._drag_active: bool = False
        self._ink_points: list[tuple[float, float]] = []

        # 选择工具：可移动对象缓存、选中框（主窗口下发）、拖动 / 框选手势状态
        self._objects_cache: list[overlays.MovableObject] = []
        self._objects_page: int = -1
        self._objects_revision: int = -1
        self._selection_marks: list[tuple[int, QRectF]] = []
        self._selection_keys: list[object] = []
        self._obj_press_canvas: QPointF | None = None
        self._obj_last_canvas: QPointF | None = None
        self._obj_dragging: bool = False
        # 四角手柄缩放状态
        self._resize_press_canvas: QPointF | None = None
        self._resize_last_canvas: QPointF | None = None
        self._resize_dragging: bool = False
        self._resize_page: int = -1
        self._resize_key: object = None
        self._resize_corner: str = ""
        self._shift_down: bool = False
        # 悬停状态（手柄 / 对象 / 无）
        self._hover_kind: str = "none"
        self._hover_page: int = -1
        self._hover_key: object = None
        self._hover_corner: str = ""
        self._rubber_active: bool = False
        self._rubber_start: QPointF | None = None
        self._rubber_cur: QPointF | None = None
        self._rubber_page: int = -1
        self._rubber_extend: bool = False
        self._snap_guides: list[tuple[int, str, float]] = []  # (页, 方向 h/v, 显示坐标)

        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setCursor(Qt.ArrowCursor)

    # ------------------------------------------------------------------
    # 数据与布局
    # ------------------------------------------------------------------
    def set_document(self, doc: PdfDocument | None) -> None:
        """设置文档；文档变化后需调用 relayout()。"""
        self._doc = doc
        self._cache.clear()
        self._cache_revision = -1
        self._sizes_revision = -1
        self._current_page = 0
        self._selected_pages.clear()
        self._search_rects.clear()
        self._active_search = None
        self._objects_cache = []
        self._objects_page = -1
        self._objects_revision = -1
        self._selection_marks = []
        self._selection_keys = []
        self._snap_guides = []
        self._set_hover("none")
        self._reset_object_gesture()
        self.relayout()

    def page_rects(self) -> list[QRectF]:
        """返回每页在画布中的矩形（逻辑像素）。"""
        return list(self._rects)

    def set_zoom(self, zoom: float) -> None:
        """设置缩放并重新布局。"""
        zoom = max(ZOOM_MIN, min(ZOOM_MAX, float(zoom)))
        if abs(zoom - self._zoom) < 1e-6:
            return
        self._zoom = zoom
        self.relayout()

    def zoom(self) -> float:
        """当前缩放倍数。"""
        return self._zoom

    def _page_sizes(self) -> list[tuple[float, float]]:
        """当前文档所有页面的 pt 尺寸（按 revision 缓存）。"""
        if self._doc is None or not self._doc.is_open:
            return []
        revision = self._doc.revision
        if self._sizes_revision != revision or len(self._sizes_cache) != self._doc.page_count:
            self._sizes_cache = self._doc.page_sizes()
            self._sizes_revision = revision
        return self._sizes_cache

    def relayout(self) -> None:
        """按当前缩放与视口宽度重新计算页面位置。"""
        sizes = self._page_sizes()
        if not sizes:
            self._rects = []
            self.setFixedSize(QSize(1, 1))
            self.update()
            return
        zoom = self._zoom
        viewport_width = max(200, self._view.viewport().width())
        widths = [w * zoom for w, _h in sizes]
        content_width = max(viewport_width, max(widths) + 2.0 * MARGIN)
        rects: list[QRectF] = []
        y = MARGIN
        for (w, h), pw in zip(sizes, widths):
            ph = h * zoom
            x = (content_width - pw) / 2.0
            rects.append(QRectF(x, y, pw, ph))
            y += ph + PAGE_GAP
        total_height = max(1.0, y - PAGE_GAP + MARGIN)
        self._rects = rects
        self.setFixedSize(QSize(int(round(content_width)), int(round(total_height))))
        self.update()

    def page_top(self, index: int) -> float:
        """返回指定页在画布中的顶部 y（逻辑像素）。"""
        if 0 <= index < len(self._rects):
            return float(self._rects[index].top())
        return 0.0

    # ------------------------------------------------------------------
    # 状态设置
    # ------------------------------------------------------------------
    def set_current_page(self, index: int) -> None:
        """设置当前页（用于边框高亮）。"""
        if index != self._current_page:
            self._current_page = index
            self.update()

    def set_selected_pages(self, pages: list[int]) -> None:
        """设置多选页面集合。"""
        new_set = {int(p) for p in pages}
        if new_set != self._selected_pages:
            self._selected_pages = new_set
            self.update()

    def set_tool(self, tool: str, shape_kind: str = "rect") -> None:
        """切换当前工具（决定鼠标行为与光标形状）。"""
        self._tool = tool
        self._shape_kind = shape_kind
        self._shift_down = False
        self._set_hover("none")
        self.setCursor(Qt.CrossCursor if tool != TOOL_SELECT else Qt.ArrowCursor)
        self._reset_drag()
        self._reset_object_gesture()
        self.update()

    def set_selection_marks(self, marks: list) -> None:
        """由主窗口下发“选中对象”标记（页序号 + 页面显示坐标矩形 [+ 对象 key]）。

        为兼容旧调用，标记项可以是 ``(页, rect)`` 或 ``(页, rect, key)``；带上 key 时
        悬停 / 按下可判断命中的是哪一个选中对象的手柄。
        """
        converted: list[tuple[int, QRectF]] = []
        keys: list[object] = []
        for item in marks or []:
            try:
                page_index = int(item[0])
                rect = item[1]
                key = item[2] if len(item) >= 3 else None
                x0, y0, x1, y1 = [float(v) for v in tuple(rect)[:4]]
                # 入参是 (x0, y0, x1, y1)：QRectF 的 4 参构造是 (x, y, 宽, 高)，必须换算
                converted.append((page_index, QRectF(x0, y0, x1 - x0, y1 - y0)))
                keys.append(key)
            except Exception:  # noqa: BLE001 - 非法数据忽略，不影响绘制
                continue
        if converted != self._selection_marks or keys != self._selection_keys:
            self._selection_marks = converted
            self._selection_keys = keys
            self.update()

    def selection_marks(self) -> list[tuple[int, QRectF]]:
        """当前画面上的选中框（页序号 + 页面显示坐标矩形）。"""
        return list(self._selection_marks)

    def selection_keys(self) -> list[object]:
        """当前画面上的选中框对应的对象 key（与 :meth:`selection_marks` 一一对应）。"""
        return list(self._selection_keys)

    def hover_state(self) -> dict:
        """当前悬停状态（只读）：``{"kind": "none"|"handle"|"object", "page", "key", "corner"}``。"""
        return {
            "kind": self._hover_kind,
            "page": self._hover_page,
            "key": self._hover_key,
            "corner": self._hover_corner,
        }

    def _set_hover(self, kind: str, page_index: int = -1, key: object = None,
                   corner: str = "") -> None:
        """更新悬停状态（变化时重绘）。"""
        if (kind == self._hover_kind and page_index == self._hover_page
                and key == self._hover_key and corner == self._hover_corner):
            return
        self._hover_kind = kind
        self._hover_page = page_index
        self._hover_key = key
        self._hover_corner = corner
        self.update()

    def set_snap_guides(self, guides: list[tuple[int, str, float]]) -> None:
        """设置吸附参考线（页序号, 方向 h/v, 显示坐标），拖动时由主窗口下发。"""
        normalized: list[tuple[int, str, float]] = []
        for item in guides or []:
            try:
                page_index, orientation, pos = item
                if orientation not in ("h", "v"):
                    continue
                normalized.append((int(page_index), str(orientation), float(pos)))
            except Exception:  # noqa: BLE001
                continue
        if normalized != self._snap_guides:
            self._snap_guides = normalized
            self.update()

    def abort_object_gesture(self) -> None:
        """放弃进行中的对象拖动 / 框选手势（不发出任何信号，用于主窗口兜底）。"""
        self._reset_object_gesture()
        self.update()

    def _reset_object_gesture(self) -> None:
        """清空对象拖动、手柄缩放与框选状态。"""
        self._obj_press_canvas = None
        self._obj_last_canvas = None
        self._obj_dragging = False
        self._resize_press_canvas = None
        self._resize_last_canvas = None
        self._resize_dragging = False
        self._resize_page = -1
        self._resize_key = None
        self._resize_corner = ""
        self._rubber_active = False
        self._rubber_start = None
        self._rubber_cur = None
        self._rubber_page = -1
        self._rubber_extend = False
        self._snap_guides = []

    def _movable_objects(self, page_index: int) -> list[overlays.MovableObject]:
        """当前页的可选中对象（新建对象 + 批注 + 原有文字 / 图片，按文档版本号缓存）。"""
        if self._doc is None or not self._doc.is_open or page_index < 0:
            return []
        revision = self._doc.revision
        if self._objects_page != page_index or self._objects_revision != revision:
            try:
                self._objects_cache = overlays.list_selectable_objects(self._doc.doc, page_index)
            except Exception:  # noqa: BLE001 - 读取失败按“没有对象”处理
                self._objects_cache = []
            self._objects_page = page_index
            self._objects_revision = revision
        return self._objects_cache

    def set_search_highlights(self, rects_by_page: dict[int, list[QRectF]],
                              active: tuple[int, QRectF] | None) -> None:
        """设置查找命中高亮。"""
        self._search_rects = rects_by_page
        self._active_search = active
        self.update()

    # ------------------------------------------------------------------
    # 渲染缓存
    # ------------------------------------------------------------------
    def _pixmap_for(self, index: int) -> QPixmap | None:
        """取某页的已渲染像素图，未命中缓存则现渲染。"""
        if self._doc is None or not self._doc.is_open:
            return None
        revision = self._doc.revision
        if revision != self._cache_revision:
            self._cache.clear()
            self._cache_revision = revision
        cached = self._cache.get(index)
        if cached is not None:
            self._cache.move_to_end(index)
            return cached
        try:
            pix = self._doc.render_page(index, self._zoom, self._dpr)
        except Exception:  # noqa: BLE001 - 单页渲染失败时显示占位
            return None
        image = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(self._dpr)
        self._cache[index] = pixmap
        while len(self._cache) > CACHE_LIMIT:
            self._cache.popitem(last=False)
        return pixmap

    # ------------------------------------------------------------------
    # 绘制
    # ------------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """绘制可见页面、当前页/选中页边框、查找高亮与工具预览。"""
        dpr = float(self.devicePixelRatioF() or 1.0)
        if abs(dpr - self._dpr) > 1e-3:
            # 窗口被拖到另一块缩放比例不同的屏幕上：按新的 dpr 重新渲染
            self._dpr = dpr
            self._cache.clear()
            self._cache_revision = -1
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.fillRect(event.rect(), theme.CANVAS_BG)

        if not self._rects:
            painter.setPen(QColor(theme.TEXT_MUTED))
            painter.drawText(self.rect(), Qt.AlignCenter, "暂无文档")
            painter.end()
            return

        visible = QRectF(event.rect())
        for index, rect in enumerate(self._rects):
            if not rect.intersects(visible):
                continue
            pixmap = self._pixmap_for(index)
            if pixmap is not None:
                painter.drawPixmap(rect, pixmap, QRectF(pixmap.rect()))
            else:
                painter.fillRect(rect, QColor("#FFFFFF"))
                painter.setPen(QColor(theme.TEXT_MUTED))
                painter.drawText(rect, Qt.AlignCenter, f"第 {index + 1} 页")

            # 查找高亮
            for hit in self._search_rects.get(index, []):
                painter.fillRect(self._to_canvas(index, hit), theme.SEARCH_HIT)
            if self._active_search is not None and self._active_search[0] == index:
                painter.fillRect(self._to_canvas(index, self._active_search[1]), theme.SEARCH_ACTIVE)

            # 页面边框
            pen = QPen(theme.PAGE_BORDER)
            pen.setWidthF(1.0)
            if index in self._selected_pages:
                pen = QPen(theme.PAGE_SELECTED)
                pen.setWidthF(2.0)
            if index == self._current_page:
                pen = QPen(theme.PAGE_CURRENT)
                pen.setWidthF(2.0)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(rect.adjusted(-1, -1, 1, 1))

        self._paint_selection(painter)
        self._paint_rubber(painter)
        self._paint_guides(painter)
        self._paint_preview(painter)
        painter.end()

    def _paint_selection(self, painter: QPainter) -> None:
        """绘制选中对象的统一橙色边框（固定 2px）与四角白底橙边手柄（悬停高亮）。"""
        if not self._selection_marks:
            return
        for index, (page_index, rect) in enumerate(self._selection_marks):
            key = self._selection_keys[index] if index < len(self._selection_keys) else None
            box = self._to_canvas(page_index, rect)
            if box.width() <= 0.0 and box.height() <= 0.0:
                continue
            hovered_object = (
                self._hover_kind == "object" and self._hover_key is not None
                and self._hover_key == key
            )
            hovered_handle = self._hover_kind == "handle" and self._hover_key == key
            border_pen = QPen(SELECT_BORDER)
            border_pen.setWidthF(SELECT_BORDER_HOVER_WIDTH if hovered_object else SELECT_BORDER_WIDTH)
            border_pen.setJoinStyle(Qt.MiterJoin)
            border_pen.setCosmetic(True)
            painter.setPen(border_pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(box)
            handle_pen = QPen(SELECT_BORDER)
            handle_pen.setWidthF(SELECT_HANDLE_WIDTH)
            handle_pen.setCosmetic(True)
            corners = (
                ("nw", box.topLeft()), ("ne", box.topRight()),
                ("se", box.bottomRight()), ("sw", box.bottomLeft()),
            )
            for corner, point in corners:
                size = (
                    SELECT_HANDLE_HOVER_SIZE
                    if hovered_handle and self._hover_corner == corner
                    else SELECT_HANDLE_SIZE
                )
                half = size / 2.0
                painter.setPen(handle_pen)
                painter.setBrush(QBrush(QColor("#FFFFFF")))
                painter.drawRect(QRectF(point.x() - half, point.y() - half, size, size))

    def _paint_rubber(self, painter: QPainter) -> None:
        """绘制框选橡皮筋（半透明填充 + 虚线边框）。"""
        if not self._rubber_active:
            return
        if self._rubber_start is None or self._rubber_cur is None:
            return
        box = QRectF(self._rubber_start, self._rubber_cur).normalized()
        pen = QPen(SELECT_BORDER)
        pen.setWidthF(1.4)
        pen.setStyle(Qt.DashLine)
        painter.setPen(pen)
        painter.setBrush(QBrush(QColor(255, 92, 56, 40)))
        painter.drawRect(box)


    def _paint_guides(self, painter: QPainter) -> None:
        """绘制吸附参考线（吸附时的高亮辅助线，紫红色虚线横跨页面）。"""
        if not self._snap_guides:
            return
        pen = QPen(QColor("#E0248B"))
        pen.setWidthF(1.4)
        pen.setStyle(Qt.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        zoom = max(1e-6, self._zoom)
        for page_index, orientation, pos in self._snap_guides:
            if page_index < 0 or page_index >= len(self._rects):
                continue
            base = self._rects[page_index]
            if orientation == "h":
                y = base.y() + pos * zoom
                painter.drawLine(QPointF(base.x(), y), QPointF(base.right(), y))
            else:
                x = base.x() + pos * zoom
                painter.drawLine(QPointF(x, base.y()), QPointF(x, base.bottom()))

    def _paint_preview(self, painter: QPainter) -> None:
        """绘制拖拽过程中的工具预览。"""
        if not self._drag_active or self._drag_page < 0:
            return
        if self._drag_start_canvas is None or self._drag_cur_canvas is None:
            return
        start, cur = self._drag_start_canvas, self._drag_cur_canvas
        tool = self._tool
        preview_color = QColor(theme.PRIMARY)
        preview_color.setAlpha(200)

        if tool == TOOL_INK:
            pen = QPen(preview_color)
            pen.setWidthF(2.0)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            page_rect = self._rects[self._drag_page]
            points = [QPointF(page_rect.x() + x * self._zoom, page_rect.y() + y * self._zoom)
                      for x, y in self._ink_points]
            for i in range(1, len(points)):
                painter.drawLine(points[i - 1], points[i])
            if len(points) == 1:
                painter.drawPoint(points[0])
            return

        rect = QRectF(start, cur).normalized()
        pen = QPen(preview_color, 1.5, Qt.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        if tool == TOOL_SHAPE and self._shape_kind == "ellipse":
            painter.drawEllipse(rect)
        elif tool == TOOL_SHAPE and self._shape_kind in ("line", "arrow"):
            painter.drawLine(start, cur)
        else:
            painter.setBrush(QBrush(QColor(255, 92, 56, 40)))
            painter.drawRect(rect)

    # ------------------------------------------------------------------
    # 坐标换算
    # ------------------------------------------------------------------
    def _to_canvas(self, page_index: int, rect: QRectF) -> QRectF:
        """页面坐标（pt）→ 画布坐标（像素）。"""
        if page_index < 0 or page_index >= len(self._rects):
            return QRectF()
        base = self._rects[page_index]
        zoom = max(1e-6, self._zoom)
        return QRectF(base.x() + rect.x() * zoom, base.y() + rect.y() * zoom,
                      rect.width() * zoom, rect.height() * zoom)

    def _page_at(self, pos: QPointF) -> tuple[int, float, float]:
        """画布坐标 → (页序号, 页内 x, 页内 y)；不在任何页面内时页序号为 -1。"""
        for index, rect in enumerate(self._rects):
            if rect.contains(pos):
                zoom = max(1e-6, self._zoom)
                return index, (pos.x() - rect.x()) / zoom, (pos.y() - rect.y()) / zoom
        return -1, 0.0, 0.0

    def _clamp_to_page(self, page_index: int, x: float, y: float) -> tuple[float, float]:
        """把页面坐标裁剪到页面范围内。"""
        sizes = self._page_sizes()
        if page_index < 0 or page_index >= len(sizes):
            return x, y
        width, height = sizes[page_index]
        return max(0.0, min(width, x)), max(0.0, min(height, y))

    def _reset_drag(self) -> None:
        """清空拖拽状态。"""
        self._drag_active = False
        self._drag_page = -1
        self._drag_start_canvas = None
        self._drag_cur_canvas = None
        self._ink_points = []
        self.update()

    # ------------------------------------------------------------------
    # 鼠标事件
    # ------------------------------------------------------------------
    def mousePressEvent(self, event) -> None:  # noqa: N802
        """按下左键：根据当前工具开始手势或立即提交（便签）。"""
        if event.button() != Qt.LeftButton or self._doc is None or not self._doc.is_open:
            super().mousePressEvent(event)
            return
        pos = event.position()
        page_index, px, py = self._page_at(pos)
        if page_index < 0:
            self._view.pageClicked.emit(-1)
            return

        tool = self._tool
        if tool == TOOL_SELECT:
            self._view.pageClicked.emit(page_index)
            self._select_press(page_index, pos, px, py, event.modifiers())
            return
        if tool == TOOL_NOTE:
            self._view.noteRequested.emit(page_index, (px, py))
            return
        if tool == TOOL_EDIT_TEXT:
            self._view.editTextRequested.emit(page_index, (px, py))
            return

        self._drag_active = True
        self._drag_page = page_index
        self._drag_start_canvas = pos
        self._drag_cur_canvas = pos
        self._drag_start_pdf = self._clamp_to_page(page_index, px, py)
        self._drag_cur_pdf = self._drag_start_pdf
        self._ink_points = [self._drag_start_pdf]
        self.update()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        """双击：选择工具下双击可编辑文字 → 请求“改文字”；其它交回默认处理。

        命中规则（v1.6.0）：
        - 先用 :func:`overlays.hit_text_object` 找点击位置上的文字对象，忽略同位置
          高亮 / 批注 / 图片 / 图形等非文字对象的遮挡优先级；新建文字框优先于原有文字行；
        - 对象列表里没命中文字时，再用 ``text_edit.line_at`` 兜底判断点击点是否实际落在
          可编辑的原有文字行上（例如文字行被批注 / 图形包围盒干扰，或选区对象列表被覆盖）；
        - 空白、纯图片、纯图形、非文字批注双击不弹窗，也不产生撤销步。
        """
        if (
            event.button() == Qt.LeftButton
            and self._tool == TOOL_SELECT
            and self._doc is not None
            and self._doc.is_open
        ):
            page_index, px, py = self._page_at(event.position())
            if page_index >= 0:
                # 双击前先清掉进行中的对象手势（拖动 / 缩放 / 框选），避免误触或留下撤销步
                self._reset_object_gesture()
                hit = overlays.hit_text_object(self._movable_objects(page_index), (px, py))
                if hit is not None:
                    if hit.source == overlays.SOURCE_TEXT:
                        self._view.editSourceTextRequested.emit(page_index, hit)
                    else:
                        self._view.editOverlayTextRequested.emit(page_index, hit)
                    return
                if self._editable_line_at(page_index, px, py) is not None:
                    self._view.editTextRequested.emit(page_index, (px, py))
                    return
            # 其它对象（图片 / 图形 / 批注 / 空白）双击不触发编辑，也不打断拖动
            self._reset_object_gesture()
            self._update_select_cursor(event.position())
            return
        super().mouseDoubleClickEvent(event)

    def _editable_line_at(self, page_index: int, px: float, py: float):
        """点（页面显示坐标）是否落在可编辑的原有文字行上；没有时返回 None。"""
        if self._doc is None or not self._doc.is_open:
            return None
        try:
            page = self._doc.page(page_index)
            # 显示坐标 → 未旋转页面坐标：与“改文字”工具（主窗口 _on_edit_text_requested）一致
            return text_edit.line_at(page, overlays.to_base_point(page, (px, py)), page_index)
        except Exception:  # noqa: BLE001 - 文字提取失败按“没有可编辑文字”处理
            return None

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        """拖动中：更新预览与墨迹点；选择工具下移动选中对象 / 手柄缩放 / 更新框选。"""
        if self._tool == TOOL_SELECT and (
                self._obj_press_canvas is not None
                or self._resize_press_canvas is not None
                or self._rubber_active):
            self._select_move(event.position(), event.modifiers())
            return
        if not self._drag_active or self._drag_page < 0:
            if (self._tool == TOOL_SELECT and self._doc is not None and self._doc.is_open
                    and self._obj_press_canvas is None and self._resize_press_canvas is None):
                self._update_select_cursor(event.position())
            super().mouseMoveEvent(event)
            return
        pos = event.position()
        page_index, px, py = self._page_at(pos)
        if page_index != self._drag_page:
            # 拖出当前页时夹到页面边界，保持手势连续
            px, py = self._clamp_to_page(self._drag_page, px, py)
        self._drag_cur_canvas = pos
        self._drag_cur_pdf = self._clamp_to_page(self._drag_page, px, py)
        if self._tool == TOOL_INK:
            last = self._ink_points[-1]
            dx = self._drag_cur_pdf[0] - last[0]
            dy = self._drag_cur_pdf[1] - last[1]
            if (dx * dx + dy * dy) ** 0.5 > 1.2 / max(self._zoom, 0.25):
                self._ink_points.append(self._drag_cur_pdf)
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        """松开左键：按工具提交相应请求；选择工具下结束拖动或提交框选。"""
        if event.button() == Qt.LeftButton and self._tool == TOOL_SELECT and (
                self._obj_press_canvas is not None
                or self._resize_press_canvas is not None
                or self._rubber_active):
            self._select_release(event.position())
            return
        if event.button() != Qt.LeftButton or not self._drag_active or self._drag_page < 0:
            super().mouseReleaseEvent(event)
            return
        page_index = self._drag_page
        tool = self._tool
        sx, sy = self._drag_start_pdf
        ex, ey = self._drag_cur_pdf
        x0, x1 = sorted((sx, ex))
        y0, y1 = sorted((sy, ey))

        if tool == TOOL_TEXT:
            if x1 - x0 < 12 or y1 - y0 < 10:
                # 单击：给一个默认大小的文本框
                x0, y0 = sx, sy
                x1, y1 = sx + 180.0, sy + 60.0
            self._reset_drag()
            self._view.textRequested.emit(page_index, (x0, y0, x1, y1))
            return
        if tool == TOOL_HIGHLIGHT:
            self._reset_drag()
            if x1 - x0 < 3 or y1 - y0 < 3:
                return
            self._view.highlightRequested.emit(page_index, (x0, y0, x1, y1))
            return
        if tool == TOOL_INK:
            strokes = [list(self._ink_points)] if self._ink_points else []
            self._reset_drag()
            if strokes:
                self._view.inkRequested.emit(page_index, strokes)
            return
        if tool == TOOL_SHAPE:
            self._reset_drag()
            if self._shape_kind in ("line", "arrow"):
                if abs(ex - sx) < 1.5 and abs(ey - sy) < 1.5:
                    return
                self._view.shapeRequested.emit(page_index, self._shape_kind, (sx, sy), (ex, ey))
            else:
                if x1 - x0 < 2 or y1 - y0 < 2:
                    return
                self._view.shapeRequested.emit(page_index, self._shape_kind, (x0, y0), (x1, y1))
            return
        if tool == TOOL_IMAGE:
            self._reset_drag()
            if x1 - x0 < 4 or y1 - y0 < 4:
                # 单击：交给主窗口按原图尺寸放置（用零尺寸矩形表达“点击”）
                self._view.imageRequested.emit(page_index, (sx, sy, sx, sy))
            else:
                self._view.imageRequested.emit(page_index, (x0, y0, x1, y1))
            return
        self._reset_drag()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        """ESC 取消手势；选择工具下 Delete 删除、方向键 / WASD 微调选中对象。"""
        key = event.key()
        if key == Qt.Key_Shift:
            self._shift_down = True
        if key == Qt.Key_Escape:
            if self._resize_dragging:
                # 取消缩放（主窗口负责回滚到缩放前的位置）
                self._resize_press_canvas = None
                self._resize_last_canvas = None
                self._resize_dragging = False
                self._resize_page = -1
                self._resize_key = None
                self._resize_corner = ""
                self._snap_guides = []
                self.update()
                self._view.objectResizeCancelled.emit()
                event.accept()
                return
            if self._obj_dragging:
                # 取消对象拖动（主窗口负责回滚到拖动前的位置）
                self._obj_press_canvas = None
                self._obj_last_canvas = None
                self._obj_dragging = False
                self._snap_guides = []
                self.update()
                self._view.objectDragCancelled.emit()
                event.accept()
                return
            if (self._obj_press_canvas is not None or self._resize_press_canvas is not None
                    or self._rubber_active):
                self._reset_object_gesture()
                self.update()
                event.accept()
                return
            if self._drag_active:
                self._reset_drag()
                self._view.cancelRequested.emit()
                event.accept()
                return
        if self.handle_selection_key(event):
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        """松开 Shift 时清除等比缩放修饰状态。"""
        if event.key() == Qt.Key_Shift:
            self._shift_down = False
        super().keyReleaseEvent(event)

    def handle_selection_key(self, event) -> bool:
        """选择工具下处理删除 / 微调按键（W/A/S/D 与方向键）；消费事件返回 True。

        只有存在选中框（或正在拖动 / 缩放）时才拦截，避免无选区时吃掉滚动按键。
        """
        if self._tool != TOOL_SELECT:
            return False
        if not (self._selection_marks or self._obj_dragging or self._resize_dragging):
            return False
        key = event.key()
        if key in (Qt.Key_Delete, Qt.Key_Backspace):
            self._view.deleteSelectionRequested.emit()
            return True
        step = NUDGE_STEP_LARGE if (event.modifiers() & Qt.ShiftModifier) else NUDGE_STEP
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
            self._view.nudgeRequested.emit(dx, dy)
            return True
        return False

    # ------------------------------------------------------------------
    # 选择工具：对象点选 / 拖动 / 框选
    # ------------------------------------------------------------------
    def _hit_selected_handle(self, pos: QPointF):
        """命中已选对象的四角手柄 → ``(页, key, 角, rect)``；多选取最近者。"""
        if not self._selection_marks:
            return None
        best = None
        best_dist = float("inf")
        for index, (page_index, rect) in enumerate(self._selection_marks):
            key = self._selection_keys[index] if index < len(self._selection_keys) else None
            box = self._to_canvas(page_index, rect)
            corners = (
                ("nw", box.topLeft()), ("ne", box.topRight()),
                ("se", box.bottomRight()), ("sw", box.bottomLeft()),
            )
            for corner, point in corners:
                dist = ((pos.x() - point.x()) ** 2 + (pos.y() - point.y()) ** 2) ** 0.5
                if dist <= SELECT_HANDLE_TOLERANCE and dist < best_dist:
                    best = (page_index, key, corner, rect)
                    best_dist = dist
        return best

    def _select_press(self, page_index: int, pos: QPointF, px: float, py: float,
                      modifiers) -> None:
        """选择工具按下左键：四角手柄 > 对象命中 > 空白框选。

        - 命中已选对象的角手柄：准备从该角缩放（超过阈值后才真正进入缩放）；
        - 否则命中对象：点选并准备整组拖动；
        - 否则：清空选择（未按 Shift/Ctrl）并准备框选。
        """
        handle = self._hit_selected_handle(pos)
        if handle is not None and int(handle[0]) == int(page_index):
            _hpage, hkey, corner, _rect = handle
            self._resize_press_canvas = pos
            self._resize_last_canvas = pos
            self._resize_dragging = False
            self._resize_page = page_index
            self._resize_key = hkey
            self._resize_corner = corner
            return
        extend = bool(modifiers & (Qt.ShiftModifier | Qt.ControlModifier))
        hit = overlays.hit_test(self._movable_objects(page_index), (px, py))
        if hit is not None:
            self._view.objectClicked.emit(page_index, hit, extend)
            self._obj_press_canvas = pos
            self._obj_last_canvas = pos
            self._obj_dragging = False
            return
        if not extend:
            self._view.selectionCleared.emit()
        self._rubber_active = True
        self._rubber_start = pos
        self._rubber_cur = pos
        self._rubber_page = page_index
        self._rubber_extend = extend
        self.update()

    def _select_move(self, pos: QPointF, modifiers=0) -> None:
        """选择工具拖动中：角手柄缩放 / 对象实时移动 / 更新框选矩形。"""
        zoom = max(1e-6, self._zoom)
        if self._resize_press_canvas is not None:
            if not self._resize_dragging:
                offset_x = abs(pos.x() - self._resize_press_canvas.x())
                offset_y = abs(pos.y() - self._resize_press_canvas.y())
                if offset_x < SELECT_MIN_STEP and offset_y < SELECT_MIN_STEP:
                    return
                self._resize_dragging = True
                self._resize_last_canvas = self._resize_press_canvas
                self._view.objectResizeStarted.emit(
                    self._resize_page, self._resize_key, self._resize_corner
                )
            last = self._resize_last_canvas or self._resize_press_canvas
            step_x = (pos.x() - last.x()) / zoom
            step_y = (pos.y() - last.y()) / zoom
            self._resize_last_canvas = pos
            shift = bool(modifiers & Qt.ShiftModifier) or self._shift_down
            if abs(step_x) > 1e-9 or abs(step_y) > 1e-9:
                self._view.objectResizeMoved.emit(step_x, step_y, shift)
            return
        if self._obj_press_canvas is not None:
            if not self._obj_dragging:
                offset_x = abs(pos.x() - self._obj_press_canvas.x())
                offset_y = abs(pos.y() - self._obj_press_canvas.y())
                if offset_x < SELECT_MIN_STEP and offset_y < SELECT_MIN_STEP:
                    return
                self._obj_dragging = True
                self._obj_last_canvas = self._obj_press_canvas
                self._view.objectDragStarted.emit()
            last = self._obj_last_canvas or self._obj_press_canvas
            step_x = (pos.x() - last.x()) / zoom
            step_y = (pos.y() - last.y()) / zoom
            self._obj_last_canvas = pos
            if abs(step_x) > 1e-9 or abs(step_y) > 1e-9:
                self._view.objectDragMoved.emit(step_x, step_y)
            return
        if self._rubber_active:
            self._rubber_cur = pos
            self.update()

    def _select_release(self, pos: QPointF) -> None:
        """选择工具松开左键：结束手柄缩放 / 对象拖动或提交框选。"""
        if self._resize_press_canvas is not None:
            dragging = self._resize_dragging
            self._resize_press_canvas = None
            self._resize_last_canvas = None
            self._resize_dragging = False
            self._resize_page = -1
            self._resize_key = None
            self._resize_corner = ""
            self._snap_guides = []
            self.update()
            if dragging:
                self._view.objectResizeFinished.emit()
            self._update_select_cursor(pos)
            return
        if self._obj_press_canvas is not None:
            dragging = self._obj_dragging
            self._obj_press_canvas = None
            self._obj_last_canvas = None
            self._obj_dragging = False
            self._snap_guides = []
            self.update()
            if dragging:
                self._view.objectDragFinished.emit()
            self._update_select_cursor(pos)
            return
        start = self._rubber_start
        page_index = self._rubber_page
        extend = self._rubber_extend
        self._rubber_active = False
        self._rubber_start = None
        self._rubber_cur = None
        self._rubber_page = -1
        self._rubber_extend = False
        self.update()
        if start is None or page_index < 0 or page_index >= len(self._rects):
            return
        if abs(pos.x() - start.x()) < SELECT_MIN_STEP and abs(pos.y() - start.y()) < SELECT_MIN_STEP:
            return  # 单击空白：选择已在按下时清除，不触发框选
        zoom = max(1e-6, self._zoom)
        base = self._rects[page_index]
        x0 = (min(start.x(), pos.x()) - base.x()) / zoom
        x1 = (max(start.x(), pos.x()) - base.x()) / zoom
        y0 = (min(start.y(), pos.y()) - base.y()) / zoom
        y1 = (max(start.y(), pos.y()) - base.y()) / zoom
        self._view.rubberBandSelected.emit(page_index, (x0, y0, x1, y1), extend)

    def _update_select_cursor(self, pos: QPointF) -> None:
        """选择工具悬停：先四角手柄（缩放光标）→ 再任意对象（移动光标）→ 默认箭头。"""
        page_index, px, py = self._page_at(pos)
        if page_index < 0:
            self._set_hover("none")
            if self.cursor().shape() != Qt.ArrowCursor:
                self.setCursor(Qt.ArrowCursor)
            return
        handle = self._hit_selected_handle(pos)
        if handle is not None:
            _hpage, hkey, corner, _rect = handle
            self._set_hover("handle", page_index, hkey, corner)
            shape = Qt.SizeFDiagCursor if corner in ("nw", "se") else Qt.SizeBDiagCursor
            if self.cursor().shape() != shape:
                self.setCursor(shape)
            return
        hit = overlays.hit_test(self._movable_objects(page_index), (px, py))
        if hit is not None:
            self._set_hover("object", page_index, hit.key, "")
            if self.cursor().shape() != Qt.SizeAllCursor:
                self.setCursor(Qt.SizeAllCursor)
            return
        self._set_hover("none")
        if self.cursor().shape() != Qt.ArrowCursor:
            self.setCursor(Qt.ArrowCursor)


class PageView(QScrollArea):
    """连续滚动的页面视图（含滚动条、缩放锚点与工具信号）。"""

    pageClicked = Signal(int)                  # 选择工具点击页面
    currentPageChanged = Signal(int)           # 滚动导致当前页变化
    zoomRequested = Signal(int)                # Ctrl+滚轮缩放请求（步进）
    textRequested = Signal(int, object)        # (页, (x0,y0,x1,y1))
    highlightRequested = Signal(int, object)
    inkRequested = Signal(int, object)         # (页, [[(x,y),...]])
    shapeRequested = Signal(int, str, object, object)  # (页, 形状, 起点, 终点)
    imageRequested = Signal(int, object)
    noteRequested = Signal(int, object)        # (页, (x, y))
    editTextRequested = Signal(int, object)    # (页, (x, y)) 修改原有文字
    editSourceTextRequested = Signal(int, object)  # (页, MovableObject) 双击原有文字行：改字
    editOverlayTextRequested = Signal(int, object)  # (页, MovableObject) 双击新建文字：改字
    cancelRequested = Signal()                 # 拖拽中按 ESC
    # 选择工具：可移动对象的点选 / 框选 / 拖动 / 缩放 / 删除 / 微调
    objectClicked = Signal(int, object, bool)        # (页, MovableObject, 是否扩展选择)
    selectionCleared = Signal()                      # 点击空白处：清空选择
    rubberBandSelected = Signal(int, object, bool)   # (页, (x0,y0,x1,y1), 是否追加)
    objectDragStarted = Signal()                     # 开始拖动选中对象（进入实时编辑）
    objectDragMoved = Signal(float, float)           # 本次位移增量（显示坐标 pt）
    objectDragFinished = Signal()                    # 松手：提交一次撤销步骤
    objectDragCancelled = Signal()                   # 拖动中按 Esc：回到原位
    objectResizeStarted = Signal(int, object, str)   # (页, key, 角) 开始拖角缩放
    objectResizeMoved = Signal(float, float, bool)   # (dx, dy, 是否等比) 增量（显示坐标 pt）
    objectResizeFinished = Signal()                  # 松手：提交一次撤销步骤
    objectResizeCancelled = Signal()                 # 缩放中按 Esc：回到原尺寸
    deleteSelectionRequested = Signal()              # Delete / Backspace
    nudgeRequested = Signal(float, float)            # 方向键 / WASD 微调（pt）

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(False)
        self.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setFrameShape(QScrollArea.NoFrame)
        self._canvas = _PagesCanvas(self)
        self.setWidget(self._canvas)
        self._doc: PdfDocument | None = None
        self._zoom: float = 1.0
        self._current_page: int = 0
        self._anchor_page: int = 0
        self._restoring: bool = False
        self.verticalScrollBar().valueChanged.connect(self._on_scroll)
        self._canvas.setObjectName("pagesCanvas")

    # ------------------------------------------------------------------
    def set_document(self, doc: PdfDocument | None) -> None:
        """设置文档并回到顶部。"""
        self._doc = doc
        self._current_page = 0
        self._canvas.set_document(doc)
        self._resize_canvas_to_viewport()
        self.verticalScrollBar().setValue(0)
        self.horizontalScrollBar().setValue(0)

    def canvas(self) -> _PagesCanvas:
        """返回内部画布（供主窗口查询页面矩形等）。"""
        return self._canvas

    def zoom(self) -> float:
        """当前缩放倍数。"""
        return self._zoom

    def viewport_width(self) -> int:
        """视口可用宽度（逻辑像素）。"""
        return max(200, self.viewport().width())

    def page_viewport_height(self) -> int:
        """视口可用高度（逻辑像素）。"""
        return max(200, self.viewport().height())

    def refresh(self) -> None:
        """文档内容变化后刷新（清缓存 + 重排 + 重绘）。"""
        top_page = self._current_page
        offset_ratio = self._relative_offset(top_page)
        self._canvas.relayout()
        self._canvas.update()
        QTimer.singleShot(0, lambda: self._restore_offset(top_page, offset_ratio))

    def _relative_offset(self, page_index: int) -> float:
        """当前滚动位置在某页内的相对偏移（0~1）。"""
        rects = self._canvas.page_rects()
        if page_index < 0 or page_index >= len(rects):
            return 0.0
        rect = rects[page_index]
        height = max(1.0, rect.height())
        return max(0.0, min(1.0, (self.verticalScrollBar().value() - rect.top()) / height))

    def _restore_offset(self, page_index: int, ratio: float) -> None:
        """恢复滚动位置到某页的指定相对偏移。"""
        rects = self._canvas.page_rects()
        if page_index < 0 or page_index >= len(rects):
            return
        rect = rects[page_index]
        target = int(rect.top() + rect.height() * ratio)
        self._restoring = True
        self.verticalScrollBar().setValue(max(0, target))
        self._restoring = False

    def _resize_canvas_to_viewport(self) -> None:
        """窗口尺寸变化时重新布局画布。"""
        self._canvas.relayout()

    def resizeEvent(self, event) -> None:  # noqa: N802
        """视口尺寸变化 → 重新布局（保持页面居中）。"""
        super().resizeEvent(event)
        if self._doc is not None and self._doc.is_open:
            page_index = self._current_page
            ratio = self._relative_offset(page_index)
            self._canvas.relayout()
            QTimer.singleShot(0, lambda: self._restore_offset(page_index, ratio))

    # ------------------------------------------------------------------
    def set_zoom(self, zoom: float) -> None:
        """设置缩放倍数（保持当前页位置锚定）。"""
        zoom = max(ZOOM_MIN, min(ZOOM_MAX, float(zoom)))
        if abs(zoom - self._zoom) < 1e-6:
            return
        page_index = self._current_page
        ratio = self._relative_offset(page_index)
        self._zoom = zoom
        self._canvas.set_zoom(zoom)
        QTimer.singleShot(0, lambda: self._restore_offset(page_index, ratio))

    def set_tool(self, tool: str, shape_kind: str = "rect") -> None:
        """切换鼠标工具。"""
        self._canvas.set_tool(tool, shape_kind)

    def set_selected_pages(self, pages: list[int]) -> None:
        """设置多选页面。"""
        self._canvas.set_selected_pages(pages)

    def set_search_highlights(self, rects_by_page: dict[int, list[QRectF]],
                              active: tuple[int, QRectF] | None) -> None:
        """设置查找高亮。"""
        self._canvas.set_search_highlights(rects_by_page, active)

    def set_selection_marks(self, marks: list) -> None:
        """设置“选中对象”标记（页序号 + 页面显示坐标矩形 [+ key]），转发到画布绘制。"""
        self._canvas.set_selection_marks(marks)

    def hover_state(self) -> dict:
        """当前悬停状态（见 ``_PagesCanvas.hover_state``）。"""
        return self._canvas.hover_state()

    def selection_marks(self) -> list[tuple[int, QRectF]]:
        """当前选中框标记（页序号 + 页面显示坐标矩形）。"""
        return self._canvas.selection_marks()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        """选择工具且有选中对象时拦截 WASD / 方向键 / Delete（不滚动页面）。"""
        if self._canvas.handle_selection_key(event):
            event.accept()
            return
        super().keyPressEvent(event)

    def current_page(self) -> int:
        """当前页序号。"""
        return self._current_page

    def set_current_page(self, index: int) -> None:
        """设置当前页（只更新高亮，不改变滚动位置）。"""
        rects = self._canvas.page_rects()
        if not rects:
            return
        self._set_current(max(0, min(int(index), len(rects) - 1)))

    def goto_page(self, index: int) -> None:
        """滚动到指定页顶部。"""
        rects = self._canvas.page_rects()
        if not rects:
            return
        index = max(0, min(index, len(rects) - 1))
        self._restoring = True
        self.verticalScrollBar().setValue(max(0, int(rects[index].top() - MARGIN / 2)))
        self._restoring = False
        self._set_current(index)

    def _set_current(self, index: int) -> None:
        """更新当前页并发出变化信号。"""
        if index == self._current_page:
            self._canvas.set_current_page(index)
            return
        self._current_page = index
        self._canvas.set_current_page(index)
        self.currentPageChanged.emit(index)

    def _on_scroll(self, _value: int) -> None:
        """滚动条变化 → 计算当前页。"""
        if self._restoring:
            return
        rects = self._canvas.page_rects()
        if not rects:
            return
        top = self.verticalScrollBar().value()
        target = len(rects) - 1
        for index, rect in enumerate(rects):
            if rect.bottom() > top + 4:
                target = index
                break
        self._set_current(target)

    # ------------------------------------------------------------------
    def wheelEvent(self, event) -> None:  # noqa: N802
        """Ctrl + 滚轮缩放，其余交给默认滚动。"""
        if event.modifiers() & Qt.ControlModifier:
            delta = event.angleDelta().y()
            if delta:
                self.zoomRequested.emit(1 if delta > 0 else -1)
            event.accept()
            return
        super().wheelEvent(event)
