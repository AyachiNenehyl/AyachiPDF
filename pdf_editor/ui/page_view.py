"""连续页面视图：滚动、缩放、懒渲染缓存与鼠标工具路由。

结构：
- ``_PagesCanvas``  实际绘制所有页面的 QWidget（自己管理页面几何、像素缓存与鼠标手势）；
- ``PageView``      外层 QScrollArea，对主窗口暴露干净的接口与信号。

坐标约定：
- 画布坐标 = 逻辑像素（已乘 zoom，不含 dpr）；
- 页面坐标 = PDF pt（原点为页面左上角，已包含页内旋转，通过 page.rect 计算）。
"""

from __future__ import annotations

import math
from collections import OrderedDict

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QScrollArea, QWidget

from pdf_editor.core import overlays
from pdf_editor.core import smart_pen
from pdf_editor.core import text_edit
from pdf_editor.core.document import PdfDocument
from pdf_editor.ui import reading, theme

ZOOM_MIN = 0.25
ZOOM_MAX = 10.0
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
TOOL_SMART_PEN = "smart_pen"
TOOL_READ = "read"

# 仅阅读模式：平滑滚动 / 触控板参数
SMOOTH_INTERVAL_MS = 16        # 约 60fps 的缓动步进
SMOOTH_EASE = 0.34             # 每步向目标靠近的比例（指数缓出）
SMOOTH_SNAP = 1.0              # 剩余距离不超过该值直接到位（像素）
SMOOTH_STEP_EPS = 0.75         # 单步位移不足 1px 时直接收敛，避免取整原地踏步
WHEEL_STEP = 112.0             # 鼠标滚轮一格滚动的逻辑像素（触控板按比例换算）

# 页面定位：阅读模式下当前页对齐时，页高于视口时页顶与视口上沿的留白（逻辑像素）
READING_PAGE_TOP_MARGIN = 10.0

# 高倍缩放（最高 10 倍）内存保护：整页像素图超过该像素数时改为按视口分块裁剪渲染
FULL_RENDER_MAX_PIXELS = 36_000_000
TILE_SIZE = 1024.0             # 分块边长（画布逻辑像素）
TILE_CACHE_LIMIT = 12          # 分块位图缓存数量上限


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
        self._tiles: "OrderedDict[tuple, QPixmap]" = OrderedDict()
        self._current_page: int = 0
        self._selected_pages: set[int] = set()
        self._search_rects: dict[int, list[QRectF]] = {}
        self._active_search: tuple[int, QRectF] | None = None
        self._tool: str = TOOL_SELECT
        self._shape_kind: str = "rect"
        self._smart_mode: str = "auto"
        # 仅阅读模式：页面配色（None = 正常编辑外观）与交互状态
        self._reading: bool = False
        self._reading_theme: reading.ReadingTheme | None = None
        self._cursor_hidden: bool = False
        # 阅读模式拖动平移状态（用全局坐标算位移：画布随滚动移动，画布局部坐标会回弹）
        self._pan_active: bool = False
        self._pan_last_global: QPointF | None = None
        self._pan_moved: bool = False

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
        self._tiles.clear()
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
        self._cache.clear()
        self._tiles.clear()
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
        viewport_height = max(200, self._view.viewport().height())
        widths = [w * zoom for w, _h in sizes]
        content_width = max(viewport_width, max(widths) + 2.0 * MARGIN)
        rects: list[QRectF] = []
        y = MARGIN
        for (w, h), pw in zip(sizes, widths):
            ph = h * zoom
            x = (content_width - pw) / 2.0
            rects.append(QRectF(x, y, pw, ph))
            y += ph + PAGE_GAP
        # 画布至少铺满视口：阅读配色（如夜间深色）时页面外空白也统一着色，不露浅色底
        content_height = max(1.0, y - PAGE_GAP + MARGIN)
        if self._reading and content_height < viewport_height:
            # 阅读模式：整篇内容不足一屏时垂直居中（短文档 / 单页不再贴顶，上下留白对称）
            shift = (viewport_height - content_height) / 2.0
            for rect in rects:
                rect.translate(0.0, shift)
            total_height = float(viewport_height)
        else:
            total_height = max(float(viewport_height), content_height)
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

    def set_tool(self, tool: str, shape_kind: str = "rect", smart_mode: str = "auto") -> None:
        """切换当前工具（决定鼠标行为与光标形状）。"""
        self._tool = tool
        self._shape_kind = shape_kind
        self._smart_mode = smart_mode or "auto"
        self._shift_down = False
        self._set_hover("none")
        self._reset_drag()
        self._reset_object_gesture()
        self._apply_tool_cursor()
        self.update()

    # ------------------------------------------------------------------
    # 仅阅读模式：页面配色 / 平移光标 / 触控板手势
    # ------------------------------------------------------------------
    def set_reading(self, enabled: bool) -> None:
        """进入 / 退出阅读交互（只影响手势与光标，不改变文档）。"""
        self._reading = bool(enabled)
        self._reset_pan()
        if not enabled:
            self._cursor_hidden = False
        if self._doc is not None and self._doc.is_open and self._rects:
            self.relayout()
        self._apply_tool_cursor()
        self.update()

    def set_reading_theme(self, name: str | None) -> None:
        """设置阅读页面配色（``None`` 恢复常规编辑外观）；配色变化需重建像素缓存。"""
        theme_obj = reading.get_theme(name) if name else None
        if theme_obj == self._reading_theme:
            return
        self._reading_theme = theme_obj
        self._cache.clear()
        self._tiles.clear()
        self._cache_revision = -1
        self.update()

    def reading_theme(self) -> reading.ReadingTheme | None:
        """当前阅读配色（非阅读模式为 ``None``）。"""
        return self._reading_theme

    def set_cursor_hidden(self, hidden: bool) -> None:
        """阅读模式鼠标静止后隐藏光标，移动时恢复（不改变工具语义）。"""
        hidden = bool(hidden)
        if hidden == self._cursor_hidden:
            return
        self._cursor_hidden = hidden
        self._apply_tool_cursor()

    def _apply_tool_cursor(self) -> None:
        """按当前工具 / 平移 / 隐藏光标状态设置画布光标。"""
        if self._cursor_hidden:
            self.setCursor(Qt.BlankCursor)
            return
        if self._tool == TOOL_READ:
            self.setCursor(Qt.ClosedHandCursor if self._pan_active else Qt.OpenHandCursor)
        elif self._tool == TOOL_SELECT:
            self.setCursor(Qt.ArrowCursor)
        else:
            self.setCursor(Qt.CrossCursor)

    def _reset_pan(self) -> None:
        """清空拖动平移状态。"""
        self._pan_active = False
        self._pan_last_global = None
        self._pan_moved = False

    def pan_active(self) -> bool:
        """当前是否正按住拖动平移（阅读工具）。"""
        return self._pan_active

    def _start_pan(self, event) -> None:
        """开始按住平移（左键 / 中键）。"""
        self._pan_active = True
        self._pan_moved = False
        self._pan_last_global = QPointF(event.globalPosition())
        self._apply_tool_cursor()

    def _move_pan(self, event) -> None:
        """拖动中：按全局坐标位移平移视图（内容跟随光标）。"""
        if not self._pan_active or self._pan_last_global is None:
            return
        current = event.globalPosition()
        dx = current.x() - self._pan_last_global.x()
        dy = current.y() - self._pan_last_global.y()
        self._pan_last_global = QPointF(current)
        if abs(dx) < 0.01 and abs(dy) < 0.01:
            return
        self._pan_moved = True
        self._view.pan_by(-dx, -dy)

    def _finish_pan(self) -> None:
        """结束平移，恢复手形光标。"""
        self._pan_active = False
        self._pan_last_global = None
        self._apply_tool_cursor()

    def _viewport_anchor(self, global_pos: QPointF) -> QPointF:
        """把全局坐标换成视口内锚点；不在视口内时退回视口中心。"""
        viewport = self._view.viewport()
        try:
            point = viewport.mapFromGlobal(global_pos.toPoint())
        except Exception:  # noqa: BLE001 - 极端环境下坐标映射失败按中心处理
            point = None
        if point is not None and viewport.rect().contains(point):
            return QPointF(point)
        return QPointF(viewport.width() / 2.0, viewport.height() / 2.0)

    def handle_native_gesture(self, event) -> bool:
        """处理触控板原生手势：双指捏合缩放 / 智能缩放切换适宽与整页。

        Returns:
            是否已处理（消费该事件）。
        """
        if self._tool != TOOL_READ:
            return False
        gesture_type = event.gestureType()
        if gesture_type == Qt.ZoomNativeGesture:
            delta = float(event.value())
            factor = max(0.5, min(2.0, 1.0 + delta))
            anchor = self._viewport_anchor(QPointF(event.globalPosition()))
            self.zoom_gesture(factor, anchor)
            return True
        if gesture_type == Qt.SmartZoomNativeGesture:
            self._view.doubleClicked.emit()
            return True
        if gesture_type in (Qt.BeginNativeGesture, Qt.EndNativeGesture):
            return True
        return False

    def zoom_gesture(self, factor: float, anchor: QPointF | None = None) -> None:
        """以视口内锚点缩放（``factor`` > 1 放大）。"""
        self._view.zoom_at_requested(float(factor), anchor)

    def event(self, event) -> bool:  # noqa: N802 - Qt 命名
        """阅读工具下接收触控板原生手势（捏合缩放 / 智能缩放）。"""
        if event.type() == QEvent.NativeGesture and self._tool == TOOL_READ:
            if self.handle_native_gesture(event):
                return True
        return super().event(event)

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
        self._reset_pan()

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
        """取某页的已渲染像素图，未命中缓存则现渲染。

        缓存命中前校验位图逻辑尺寸 / DPR 是否与当前页面矩形一致：任何绕过
        ``set_zoom``（或布局尺寸变化）留下的低倍旧位图都会被视为未命中并丢弃，
        按当前显示尺寸重新渲染，避免把低分辨率位图拉伸后文字发糊。
        """
        if self._doc is None or not self._doc.is_open:
            return None
        revision = self._doc.revision
        if revision != self._cache_revision:
            self._cache.clear()
            self._cache_revision = revision
        rect = self._rects[index] if 0 <= index < len(self._rects) else None
        cached = self._cache.get(index)
        if cached is not None:
            if self._pixmap_fits(cached, rect):
                self._cache.move_to_end(index)
                return cached
            # 旧位图分辨率与当前显示尺寸 / DPR 不符：丢弃，下面按当前尺寸重渲染
            self._cache.pop(index, None)
        try:
            pix = self._doc.render_page(index, self._zoom_for_rect(index, rect), self._dpr)
        except Exception:  # noqa: BLE001 - 单页渲染失败时显示占位
            return None
        image = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()
        if self._reading_theme is not None and self._reading_theme.invert:
            # 夜间阅读配色：渲染后整页反色（白纸黑字 → 黑纸白字），再在绘制时叠正片叠底色
            image.invertPixels(QImage.InvertMode.InvertRgb)
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(self._dpr)
        self._cache[index] = pixmap
        while len(self._cache) > CACHE_LIMIT:
            self._cache.popitem(last=False)
        return pixmap

    def _pixmap_fits(self, pixmap: QPixmap, rect: QRectF | None) -> bool:
        """缓存位图的逻辑尺寸与 DPR 是否仍匹配页面矩形（否则视为过期低清位图）。"""
        if rect is None:
            return True
        pdpr = float(pixmap.devicePixelRatio() or 1.0)
        if abs(pdpr - float(self._dpr)) > 1e-3:
            return False
        if pixmap.width() <= 0 or pixmap.height() <= 0:
            return False
        return (
            abs(pixmap.width() / pdpr - rect.width()) <= 1.5
            and abs(pixmap.height() / pdpr - rect.height()) <= 1.5
        )

    def _zoom_for_rect(self, index: int, rect: QRectF | None) -> float:
        """渲染用缩放：以页面矩形的实际尺寸为准，布局与 ``_zoom`` 错位时也不会低清拉伸。"""
        zoom = max(1e-6, float(self._zoom))
        if rect is None or rect.width() <= 0.0:
            return zoom
        sizes = self._page_sizes()
        if 0 <= index < len(sizes) and sizes[index][0] > 1e-6:
            layout_zoom = rect.width() / sizes[index][0]
            if abs(layout_zoom - zoom) > 1e-3:
                return max(1e-6, layout_zoom)
        return zoom

    def _full_pixmap_pixels(self, rect: QRectF) -> float:
        """整页像素图在设备像素下的总像素数（判断是否超出整页渲染预算）。"""
        dpr = max(1.0, float(self._dpr))
        return max(1.0, rect.width() * dpr) * max(1.0, rect.height() * dpr)

    def _tile_pixmap(self, index: int, rect: QRectF, col: int, row: int):
        """渲染并缓存某页的一个分块（高倍缩放时只渲染可见区域，避免整页超大位图）。

        Returns:
            ``(QPixmap, 画布逻辑矩形)``；文档不可用或渲染失败返回 ``None``。
        """
        if self._doc is None or not self._doc.is_open:
            return None
        zoom = self._zoom_for_rect(index, rect)
        dpr = float(self._dpr)
        x0 = rect.left() + col * TILE_SIZE
        y0 = rect.top() + row * TILE_SIZE
        x1 = min(rect.right(), x0 + TILE_SIZE)
        y1 = min(rect.bottom(), y0 + TILE_SIZE)
        if x1 <= x0 or y1 <= y0:
            return None
        theme_key = self._reading_theme.key if self._reading_theme is not None else ""
        key = (self._doc.revision, index, round(zoom, 5), round(dpr, 3), col, row, theme_key)
        cached = self._tiles.get(key)
        if cached is not None:
            self._tiles.move_to_end(key)
            return cached, QRectF(x0, y0, x1 - x0, y1 - y0)
        # 分块在显示坐标系（已含页内旋转）中的裁剪矩形（pt）
        clip = ((x0 - rect.left()) / zoom, (y0 - rect.top()) / zoom,
                (x1 - rect.left()) / zoom, (y1 - rect.top()) / zoom)
        try:
            pix = self._doc.render_page(index, zoom, dpr, clip=clip)
        except Exception:  # noqa: BLE001 - 单块渲染失败时跳过该块
            return None
        if pix.width <= 0 or pix.height <= 0:
            return None
        image = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()
        if self._reading_theme is not None and self._reading_theme.invert:
            image.invertPixels(QImage.InvertMode.InvertRgb)
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(dpr)
        self._tiles[key] = pixmap
        while len(self._tiles) > TILE_CACHE_LIMIT:
            self._tiles.popitem(last=False)
        return pixmap, QRectF(x0, y0, x1 - x0, y1 - y0)

    def _paint_tiles(self, painter: QPainter, index: int, rect: QRectF, visible: QRectF) -> bool:
        """按分块绘制高倍页面（只渲染可见块）；返回是否成功绘制至少一块。"""
        vis = rect.intersected(visible)
        if vis.isEmpty():
            return False
        cols = max(1, int(math.ceil(rect.width() / TILE_SIZE)))
        rows = max(1, int(math.ceil(rect.height() / TILE_SIZE)))
        col0 = max(0, min(cols - 1, int((vis.left() - rect.left()) // TILE_SIZE)))
        col1 = max(0, min(cols - 1, int((vis.right() - rect.left() - 0.01) // TILE_SIZE)))
        row0 = max(0, min(rows - 1, int((vis.top() - rect.top()) // TILE_SIZE)))
        row1 = max(0, min(rows - 1, int((vis.bottom() - rect.top() - 0.01) // TILE_SIZE)))
        drawn = False
        for row in range(row0, row1 + 1):
            for col in range(col0, col1 + 1):
                item = self._tile_pixmap(index, rect, col, row)
                if item is None:
                    continue
                pixmap, tile_rect = item
                painter.drawPixmap(tile_rect, pixmap, QRectF(pixmap.rect()))
                drawn = True
        return drawn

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
            self._tiles.clear()
            self._cache_revision = -1
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        if self._reading_theme is not None:
            painter.fillRect(event.rect(), QColor(self._reading_theme.canvas_bg))
        else:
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
            if self._full_pixmap_pixels(rect) > FULL_RENDER_MAX_PIXELS:
                # 高倍缩放：整页位图过大，改为只渲染可见分块（10 倍缩放依然清晰且不吃爆内存）
                drawn = self._paint_tiles(painter, index, rect, visible)
            else:
                pixmap = self._pixmap_for(index)
                if pixmap is not None:
                    painter.drawPixmap(rect, pixmap, QRectF(pixmap.rect()))
                    drawn = True
                else:
                    drawn = False
            if drawn:
                if self._reading_theme is not None and self._reading_theme.tint:
                    # 护眼 / 豆沙绿 / 夜间：在页面区域叠一层正片叠底色调（不影响文字对比度）
                    painter.save()
                    painter.setCompositionMode(QPainter.CompositionMode_Multiply)
                    painter.fillRect(rect, QColor(self._reading_theme.tint))
                    painter.restore()
            else:
                painter.fillRect(rect, QColor("#FFFFFF"))
                painter.setPen(QColor(theme.TEXT_MUTED))
                painter.drawText(rect, Qt.AlignCenter, f"第 {index + 1} 页")

            # 查找高亮
            for hit in self._search_rects.get(index, []):
                painter.fillRect(self._to_canvas(index, hit), theme.SEARCH_HIT)
            if self._active_search is not None and self._active_search[0] == index:
                painter.fillRect(self._to_canvas(index, self._active_search[1]), theme.SEARCH_ACTIVE)

            # 页面边框：阅读配色下统一用柔和边框（不画当前页橙框 / 多选蓝框，避免干扰阅读）
            if self._reading_theme is not None:
                pen = QPen(QColor(self._reading_theme.border))
                pen.setWidthF(1.0)
            else:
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

    @staticmethod
    def _draw_preview_arrow_head(painter: QPainter, a: QPointF, b: QPointF) -> None:
        """在预览直线上绘制箭头头部（仅用于智能笔箭头预览）。"""
        angle = math.atan2(b.y() - a.y(), b.x() - a.x())
        head = 9.0
        for delta in (math.radians(150), math.radians(-150)):
            painter.drawLine(
                b,
                QPointF(b.x() + head * math.cos(angle + delta),
                        b.y() + head * math.sin(angle + delta)),
            )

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
        if tool == TOOL_SMART_PEN:
            pen = QPen(preview_color, 1.5, Qt.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            preview = smart_pen.recognize_stroke(list(self._ink_points), self._smart_mode)
            if preview is not None:
                kind, p0, p1 = preview
                page_rect = self._rects[self._drag_page]
                a = QPointF(page_rect.x() + p0[0] * self._zoom, page_rect.y() + p0[1] * self._zoom)
                b = QPointF(page_rect.x() + p1[0] * self._zoom, page_rect.y() + p1[1] * self._zoom)
                box = QRectF(a, b).normalized()
                if kind == "ellipse":
                    painter.drawEllipse(box)
                elif kind in ("line", "arrow"):
                    painter.drawLine(a, b)
                    if kind == "arrow":
                        self._draw_preview_arrow_head(painter, a, b)
                else:
                    painter.drawRect(box)
            else:
                painter.drawLine(start, cur)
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
        if self._doc is None or not self._doc.is_open:
            super().mousePressEvent(event)
            return
        if self._tool == TOOL_READ:
            # 仅阅读：左键 / 中键按住拖动平移；不选中、不编辑任何对象
            pos = event.position()
            page_index, _px, _py = self._page_at(pos)
            if event.button() == Qt.LeftButton:
                self._view.pageClicked.emit(page_index if page_index >= 0 else -1)
            if event.button() in (Qt.LeftButton, Qt.MiddleButton):
                self._start_pan(event)
                return
            super().mousePressEvent(event)
            return
        if event.button() != Qt.LeftButton:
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

        仅阅读模式下双击不触发任何编辑：请求在“适应宽度 / 整页”之间切换。
        """
        if (
            event.button() == Qt.LeftButton
            and self._tool == TOOL_READ
            and self._doc is not None
            and self._doc.is_open
        ):
            self._reset_pan()
            self._apply_tool_cursor()
            self._view.doubleClicked.emit()
            return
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
                # 双击真正的空白处（不命中任何对象 / 文字）→ 请求添加文字
                try:
                    hit_any = overlays.hit_test(
                        self._movable_objects(page_index), (px, py)
                    ) is not None
                except Exception:  # noqa: BLE001
                    hit_any = False
                self._reset_object_gesture()
                self._update_select_cursor(event.position())
                if not hit_any:
                    self._view.blankDoubleClicked.emit(page_index, (px, py))
                return
            # 页面外空白：不触发编辑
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
        if self._tool == TOOL_READ:
            if self._pan_active:
                self._move_pan(event)
            return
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
        if self._tool in (TOOL_INK, TOOL_SMART_PEN):
            last = self._ink_points[-1]
            dx = self._drag_cur_pdf[0] - last[0]
            dy = self._drag_cur_pdf[1] - last[1]
            if (dx * dx + dy * dy) ** 0.5 > 1.2 / max(self._zoom, 0.25):
                self._ink_points.append(self._drag_cur_pdf)
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        """松开左键：按工具提交相应请求；选择工具下结束拖动或提交框选。"""
        if self._tool == TOOL_READ:
            if self._pan_active and event.button() in (Qt.LeftButton, Qt.MiddleButton):
                self._finish_pan()
                return
            super().mouseReleaseEvent(event)
            return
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
        if tool == TOOL_SMART_PEN:
            points = list(self._ink_points)
            self._reset_drag()
            result = smart_pen.recognize_stroke(points, self._smart_mode)
            if result is not None:
                kind, p0, p1 = result
                self._view.smartShapeRequested.emit(page_index, kind, p0, p1)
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
            if (
                getattr(hit, "kind", "") == "note"
                and getattr(hit, "source", "") == overlays.SOURCE_ANNOT
            ):
                self._view.noteClicked.emit(page_index, hit)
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
    noteClicked = Signal(int, object)          # 选择工具点击便签图标 (页, MovableObject)
    blankDoubleClicked = Signal(int, object)   # 选择工具双击空白 (页, (x, y))
    smartShapeRequested = Signal(int, str, object, object)  # 智能笔识别结果 (页, 形状, 起点, 终点)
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
    # 仅阅读模式：以视口锚点缩放（触控板捏合 / Ctrl+滚轮）/ 双击切换适宽整页
    zoomAtRequested = Signal(float, object)          # (缩放倍数, 视口内锚点 QPointF)
    doubleClicked = Signal()
    scrollIntent = Signal(float, float)              # 阅读模式用户滚动 / 平移意图 (dx, dy 逻辑像素；dy>0 向下)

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
        # 页面定位：记忆“对齐到视口的页”，视口 / 缩放变化时保持居中（用户滚动后清除）
        self._align_page: int | None = None
        # 仅阅读模式：平滑滚动（阅读模式启用）与平移余量
        self._reading: bool = False
        self._smooth_enabled: bool = False
        self._smooth_active: bool = False
        self._smooth_updating: bool = False
        self._smooth_target_x: float = 0.0
        self._smooth_target_y: float = 0.0
        self._pan_rem_x: float = 0.0
        self._pan_rem_y: float = 0.0
        self._smooth_timer = QTimer(self)
        self._smooth_timer.setInterval(SMOOTH_INTERVAL_MS)
        self._smooth_timer.timeout.connect(self._smooth_step)
        self.verticalScrollBar().valueChanged.connect(self._on_scroll)
        self._canvas.setObjectName("pagesCanvas")

    # ------------------------------------------------------------------
    def set_document(self, doc: PdfDocument | None) -> None:
        """设置文档并回到顶部。"""
        self._cancel_smooth()
        self._pan_rem_x = 0.0
        self._pan_rem_y = 0.0
        self._doc = doc
        self._align_page = None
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
        """视口尺寸变化 → 重新布局（保持页面居中 / 已对齐的当前页）。"""
        # 基类 resizeEvent 调整滚动范围时会夹紧滚动条并触发 valueChanged（被当作
        # “外部滚动”清除对齐记忆）；对齐记忆属于用户意图，应在 resize 后恢复。
        align_page = self._align_page
        super().resizeEvent(event)
        if self._doc is not None and self._doc.is_open:
            self._cancel_smooth()
            if align_page is not None:
                self._align_page = align_page
                self._canvas.relayout()
                self._apply_alignment()
                return
            page_index = self._current_page
            ratio = self._relative_offset(page_index)
            self._canvas.relayout()

            def _restore() -> None:
                if self._align_page is None:
                    self._restore_offset(page_index, ratio)

            QTimer.singleShot(0, _restore)

    # ------------------------------------------------------------------
    def set_zoom(self, zoom: float, anchor: QPointF | None = None) -> None:
        """设置缩放倍数。

        Args:
            zoom: 目标缩放倍数。
            anchor: 可选视口内锚点（逻辑像素）。传入时保持锚点下的页面位置不动
                （触控板捏合 / Ctrl+滚轮 / 键盘缩放）；不传时保持当前页内相对偏移
                （原有行为，窗口缩放按钮与适应类操作沿用）。
        """
        zoom = max(ZOOM_MIN, min(ZOOM_MAX, float(zoom)))
        if abs(zoom - self._zoom) < 1e-6:
            return
        self._cancel_smooth()
        if anchor is not None:
            # 用户以光标为锚缩放：解除页面对齐记忆，保持锚点下内容不动
            self._align_page = None
            self._zoom_anchored(zoom, QPointF(anchor))
            return
        if self._align_page is not None:
            # 正处于“对齐到当前页”状态（进入阅读模式 / 全屏 / 自适应重算）：缩放后重新对齐
            self._zoom = zoom
            self._canvas.set_zoom(zoom)
            self._apply_alignment()
            return
        page_index = self._current_page
        ratio = self._relative_offset(page_index)
        self._zoom = zoom
        self._canvas.set_zoom(zoom)

        def _restore() -> None:
            # 缩放后若已改为“对齐当前页”（如刚进入阅读模式），不再用旧偏移覆盖
            if self._align_page is None:
                self._restore_offset(page_index, ratio)

        QTimer.singleShot(0, _restore)

    def _zoom_anchored(self, zoom: float, anchor: QPointF) -> None:
        """以视口内 ``anchor`` 为锚点缩放：锚点下的页内位置缩放后仍在同一视口位置。"""
        hbar = self.horizontalScrollBar()
        vbar = self.verticalScrollBar()
        canvas_pt = QPointF(hbar.value() + anchor.x(), vbar.value() + anchor.y())
        page_index, px, py = self._canvas._page_at(canvas_pt)
        fallback_page = self._current_page
        fallback_ratio = self._relative_offset(fallback_page)
        self._zoom = zoom
        self._canvas.set_zoom(zoom)
        rects = self._canvas.page_rects()
        self._restoring = True
        try:
            if 0 <= page_index < len(rects):
                rect = rects[page_index]
                target_x = rect.x() + px * zoom - anchor.x()
                target_y = rect.y() + py * zoom - anchor.y()
                hbar.setValue(int(round(target_x)))
                vbar.setValue(int(round(target_y)))
            elif 0 <= fallback_page < len(rects):
                rect = rects[fallback_page]
                vbar.setValue(max(0, int(rect.top() + rect.height() * fallback_ratio)))
        finally:
            self._restoring = False
        self._sync_current_from_scroll()

    # ------------------------------------------------------------------
    # 仅阅读模式：平滑滚动 / 平移 / 配色 / 触控板手势
    # ------------------------------------------------------------------
    def align_page(self, index: int) -> None:
        """把指定页对齐到视口并记住：整页放得下时垂直居中，否则页顶留出少量边距。

        记住后若视口尺寸或缩放变化（全屏切换 / 拖动窗口 / 自适应重算）会再次对齐该页，
        直到用户滚动、平移、翻页或锚点缩放。
        """
        self._align_page = int(index)
        self._apply_alignment()

    def clear_page_alignment(self) -> None:
        """取消页面对齐记忆（用户自由滚动 / 缩放后不再强制贴齐）。"""
        self._align_page = None

    def _apply_alignment(self) -> None:
        """按当前布局把记住的页对齐到视口。"""
        if self._align_page is None:
            return
        rects = self._canvas.page_rects()
        if not rects:
            return
        index = max(0, min(self._align_page, len(rects) - 1))
        rect = rects[index]
        viewport = self.viewport()
        vp_w = float(max(1, viewport.width()))
        vp_h = float(max(1, viewport.height()))
        self._cancel_smooth()
        if rect.height() + 2.0 * MARGIN <= vp_h:
            # 整页能完整显示：垂直居中（短页 / 整页模式 / 单页文档）
            target_y = rect.center().y() - vp_h / 2.0
        else:
            # 页高于视口：页顶留出少量边距（不贴屏幕边）
            target_y = rect.top() - READING_PAGE_TOP_MARGIN
        target_x = rect.center().x() - vp_w / 2.0
        self._restoring = True
        try:
            self.horizontalScrollBar().setValue(max(0, int(round(target_x))))
            self.verticalScrollBar().setValue(max(0, int(round(target_y))))
        finally:
            self._restoring = False
        self._set_current(index)

    def set_reading(self, enabled: bool) -> None:
        """进入 / 退出阅读交互：启用平滑滚动与拖动平移，清掉残余惯性。"""
        self._reading = bool(enabled)
        self._smooth_enabled = bool(enabled)
        if not enabled:
            self._align_page = None
        self._cancel_smooth()
        self._pan_rem_x = 0.0
        self._pan_rem_y = 0.0
        self._canvas.set_reading(enabled)

    def is_reading(self) -> bool:
        """是否处于阅读交互（平滑滚动 / 拖动平移）。"""
        return self._reading

    def set_theme(self, name: str | None) -> None:
        """设置阅读页面配色（``None`` 恢复原色 / 常规编辑外观）。"""
        self._canvas.set_reading_theme(name)

    def set_cursor_hidden(self, hidden: bool) -> None:
        """阅读模式鼠标静止后隐藏 / 恢复光标。"""
        self._canvas.set_cursor_hidden(hidden)

    def pan_by(self, dx: float, dy: float) -> None:
        """按逻辑像素平移视图（拖动平移；带小数累积，慢速拖动不丢像素）。"""
        self._align_page = None
        self._cancel_smooth()
        if self._reading and (dx or dy):
            self.scrollIntent.emit(float(dx), float(dy))
        hbar = self.horizontalScrollBar()
        vbar = self.verticalScrollBar()
        self._pan_rem_x += float(dx)
        self._pan_rem_y += float(dy)
        step_x = int(self._pan_rem_x)
        step_y = int(self._pan_rem_y)
        if step_x:
            self._pan_rem_x -= step_x
            hbar.setValue(hbar.value() + step_x)
        if step_y:
            self._pan_rem_y -= step_y
            vbar.setValue(vbar.value() + step_y)

    def scroll_smooth_by(self, dx: float, dy: float) -> None:
        """平滑滚动一段距离（逻辑像素）；非阅读模式直接跳转。"""
        if not dx and not dy:
            return
        self._align_page = None
        if self._reading:
            # 通知主窗口滚动方向（悬浮条据此随阅读方向滑出 / 滑回）
            self.scrollIntent.emit(float(dx), float(dy))
        hbar = self.horizontalScrollBar()
        vbar = self.verticalScrollBar()
        if not self._smooth_enabled:
            hbar.setValue(hbar.value() + int(round(dx)))
            vbar.setValue(vbar.value() + int(round(dy)))
            return
        base_x = self._smooth_target_x if self._smooth_active else float(hbar.value())
        base_y = self._smooth_target_y if self._smooth_active else float(vbar.value())
        self._smooth_target_x = max(
            float(hbar.minimum()), min(float(hbar.maximum()), base_x + float(dx))
        )
        self._smooth_target_y = max(
            float(vbar.minimum()), min(float(vbar.maximum()), base_y + float(dy))
        )
        self._smooth_active = True
        if not self._smooth_timer.isActive():
            self._smooth_timer.start()

    def is_smooth_scrolling(self) -> bool:
        """当前是否有进行中的平滑滚动。"""
        return self._smooth_active

    def smooth_target(self) -> tuple[float, float]:
        """平滑滚动目标位置 ``(x, y)``（滚动条值）。"""
        return self._smooth_target_x, self._smooth_target_y

    def _cancel_smooth(self) -> None:
        """立即停止平滑滚动（保留当前滚动条位置）。"""
        self._smooth_timer.stop()
        self._smooth_active = False

    @staticmethod
    def _approach(current: float, target: float) -> tuple[float, bool]:
        """指数缓出的一步：返回 (新位置, 是否已到位)。"""
        delta = target - current
        if abs(delta) <= SMOOTH_SNAP:
            return target, True
        nxt = current + delta * SMOOTH_EASE
        if abs(nxt - current) < SMOOTH_STEP_EPS:
            return target, True
        return nxt, False

    def _smooth_step(self) -> None:
        """定时步进：向目标位置缓动，到位后自动停止。"""
        if not self._smooth_active:
            self._smooth_timer.stop()
            return
        hbar = self.horizontalScrollBar()
        vbar = self.verticalScrollBar()
        cur_x = float(hbar.value())
        cur_y = float(vbar.value())
        new_x, done_x = self._approach(cur_x, self._smooth_target_x)
        new_y, done_y = self._approach(cur_y, self._smooth_target_y)
        self._smooth_updating = True
        try:
            if int(round(new_x)) != int(round(cur_x)):
                hbar.setValue(int(round(new_x)))
            if int(round(new_y)) != int(round(cur_y)):
                vbar.setValue(int(round(new_y)))
        finally:
            self._smooth_updating = False
        if done_x and done_y:
            self._smooth_active = False
            self._smooth_timer.stop()

    def zoom_at_requested(self, factor: float, anchor: QPointF | None = None) -> None:
        """请求以视口内锚点缩放（触控板捏合 / Ctrl+滚轮）；未给锚点时用视口中心。"""
        if anchor is None:
            viewport = self.viewport()
            anchor = QPointF(viewport.width() / 2.0, viewport.height() / 2.0)
        self.zoomAtRequested.emit(float(factor), QPointF(anchor))

    def _event_viewport_anchor(self, event) -> QPointF:
        """取滚轮事件位置的视口内锚点；不在视口内时退回视口中心。"""
        viewport = self.viewport()
        try:
            point = viewport.mapFromGlobal(event.globalPosition().toPoint())
        except Exception:  # noqa: BLE001 - 坐标映射失败按中心处理
            point = None
        if point is not None and viewport.rect().contains(point):
            return QPointF(point)
        return QPointF(viewport.width() / 2.0, viewport.height() / 2.0)

    @staticmethod
    def _wheel_delta_to_pixels(angle: QPoint, pixel: QPoint, shift: bool) -> tuple[float, float]:
        """滚轮增量 → 像素位移：触控板优先用像素增量，普通滚轮按格换算；Shift 转横向。"""
        # Qt 约定：angleDelta / pixelDelta 正向为“向上/向左滚动”，
        # 而滚动条数值增大才是向下/向右滚动，故此处取反换算为内容位移。
        if not pixel.isNull():
            dx = -float(pixel.x())
            dy = -float(pixel.y())
        else:
            dx = -angle.x() / 120.0 * WHEEL_STEP
            dy = -angle.y() / 120.0 * WHEEL_STEP
        if shift and abs(dx) < 1e-6:
            dx, dy = dy, 0.0
        return dx, dy

    @staticmethod
    def _zoom_factor_for_delta(delta: int) -> float:
        """Ctrl+滚轮 / 捏合缩放增量 → 缩放倍数（高精度小增量按比例缩小步长）。"""
        magnitude = max(0.05, min(1.0, abs(float(delta)) / 120.0))
        step = 0.14 * magnitude
        return 1.0 + step if delta > 0 else 1.0 / (1.0 + step)

    def event(self, event) -> bool:  # noqa: N802 - Qt 命名
        """阅读模式下兜底接收触控板原生手势（事件落在滚动区域本身时）。"""
        if event.type() == QEvent.NativeGesture and self._reading:
            if self._canvas.handle_native_gesture(event):
                return True
        return super().event(event)

    def set_tool(self, tool: str, shape_kind: str = "rect", smart_mode: str = "auto") -> None:
        """切换鼠标工具。"""
        self._canvas.set_tool(tool, shape_kind, smart_mode)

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
        """滚动到指定页：阅读模式整页居中 / 页顶留白对齐，常规模式滚到页顶部。"""
        rects = self._canvas.page_rects()
        if not rects:
            return
        index = max(0, min(index, len(rects) - 1))
        if self._reading:
            self.align_page(index)
            return
        self._align_page = None
        self._cancel_smooth()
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
        """滚动条变化 → 计算当前页（外部改动滚动条时中断阅读惯性滚动）。"""
        if self._restoring:
            return
        if self._smooth_active and not self._smooth_updating:
            self._cancel_smooth()
        elif not self._smooth_updating:
            # 外部直接改变滚动条（拖动滚动条 / 键盘滚动等）：解除页面对齐记忆
            self._align_page = None
        self._sync_current_from_scroll()

    def _sync_current_from_scroll(self) -> None:
        """按当前滚动位置更新当前页。"""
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
        """滚轮 / 触控板：Ctrl+滚轮以光标为锚缩放；阅读模式下平滑滚动。

        阅读模式的增补体验：
        - 触控板双指滑动（``pixelDelta``）与高精度滚轮按实际位移平滑滚动；
        - 两指斜向 / 横向滑动同时滚动水平与垂直方向，Shift+滚轮转为横向滚动；
        - Ctrl+滚轮 / 触控板捏合缩放时保持光标下的页面位置不动（见 :meth:`set_zoom`）。
        """
        if event.modifiers() & Qt.ControlModifier:
            if self._smooth_enabled:
                pixel = event.pixelDelta()
                angle = event.angleDelta()
                delta = pixel.y() if (not pixel.isNull() and pixel.y()) else angle.y()
                if delta:
                    anchor = self._event_viewport_anchor(event)
                    self.zoomAtRequested.emit(self._zoom_factor_for_delta(delta), anchor)
            else:
                delta = event.angleDelta().y()
                if delta:
                    self.zoomRequested.emit(1 if delta > 0 else -1)
            event.accept()
            return
        if self._smooth_enabled:
            modifiers = event.modifiers()
            dx, dy = self._wheel_delta_to_pixels(
                event.angleDelta(), event.pixelDelta(), bool(modifiers & Qt.ShiftModifier)
            )
            if dx or dy:
                self.scroll_smooth_by(dx, dy)
            event.accept()
            return
        super().wheelEvent(event)
