"""用 QPainter 自绘的简洁线性图标（不使用 emoji / 外部图片资源）。

用法::

    button.setIcon(get_icon("rotate_left"))
"""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

DEFAULT_COLOR = "#4B5563"
_icon_cache: dict[tuple[str, str, int], QIcon] = {}


def _pen(painter: QPainter, color: str, width: float = 1.9) -> QPen:
    """构造统一风格的画笔。"""
    pen = QPen(QColor(color))
    pen.setWidthF(width)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    return pen


def _arrow_head(painter: QPainter, tip: QPointF, direction: float, size: float = 4.0) -> None:
    """以 tip 为尖端、按给定弧度方向画一个箭头。"""
    for delta in (math.radians(150), math.radians(-150)):
        end = QPointF(tip.x() + size * math.cos(direction + delta),
                      tip.y() + size * math.sin(direction + delta))
        painter.drawLine(tip, end)


def _draw_open(p: QPainter) -> None:
    path = QPainterPath()
    path.moveTo(3, 7)
    path.lineTo(9.5, 7)
    path.lineTo(11.5, 9)
    path.lineTo(21, 9)
    path.lineTo(21, 19)
    path.lineTo(3, 19)
    path.closeSubpath()
    p.drawPath(path)


def _draw_save(p: QPainter) -> None:
    path = QPainterPath()
    path.moveTo(4, 4)
    path.lineTo(16, 4)
    path.lineTo(20, 8)
    path.lineTo(20, 20)
    path.lineTo(4, 20)
    path.closeSubpath()
    p.drawPath(path)
    p.drawRect(QRectF(8, 4, 7, 5))
    p.drawRect(QRectF(7, 13, 10, 7))


def _draw_save_as(p: QPainter) -> None:
    _draw_save(p)
    p.drawLine(QPointF(12, 11), QPointF(20, 3))
    _arrow_head(p, QPointF(20, 3), math.radians(-45), 3.4)


def _draw_export(p: QPainter) -> None:
    p.drawRect(QRectF(4, 12, 12, 8))
    p.drawLine(QPointF(10, 14), QPointF(10, 4))
    p.drawLine(QPointF(10, 4), QPointF(16, 4))
    p.drawLine(QPointF(13, 4), QPointF(20, 4))
    _arrow_head(p, QPointF(20, 4), 0, 3.4)


def _draw_compress(p: QPainter) -> None:
    p.drawLine(QPointF(4, 5), QPointF(20, 5))
    p.drawLine(QPointF(4, 19), QPointF(20, 19))
    p.drawLine(QPointF(12, 8), QPointF(12, 16))
    _arrow_head(p, QPointF(12, 8), math.radians(-90), 3.2)
    _arrow_head(p, QPointF(12, 16), math.radians(90), 3.2)


def _draw_undo(p: QPainter) -> None:
    path = QPainterPath()
    path.moveTo(9, 7)
    path.cubicTo(16, 5, 21, 9, 20, 14)
    path.cubicTo(19, 18, 14, 20, 9, 19)
    p.drawPath(path)
    p.drawLine(QPointF(9, 7), QPointF(12, 4))
    p.drawLine(QPointF(9, 7), QPointF(12, 10))


def _draw_redo(p: QPainter) -> None:
    path = QPainterPath()
    path.moveTo(15, 7)
    path.cubicTo(8, 5, 3, 9, 4, 14)
    path.cubicTo(5, 18, 10, 20, 15, 19)
    p.drawPath(path)
    p.drawLine(QPointF(15, 7), QPointF(12, 4))
    p.drawLine(QPointF(15, 7), QPointF(12, 10))


def _draw_rotate_left(p: QPainter) -> None:
    p.drawArc(QRectF(4, 5, 16, 16), 40 * 16, 250 * 16)
    _arrow_head(p, QPointF(5.2, 15.5), math.radians(100), 3.6)


def _draw_rotate_right(p: QPainter) -> None:
    p.drawArc(QRectF(4, 5, 16, 16), -110 * 16, 250 * 16)
    _arrow_head(p, QPointF(18.8, 15.5), math.radians(80), 3.6)


def _draw_delete(p: QPainter) -> None:
    p.drawLine(QPointF(4, 7), QPointF(20, 7))
    p.drawLine(QPointF(9, 7), QPointF(9, 4.5))
    p.drawLine(QPointF(9, 4.5), QPointF(15, 4.5))
    p.drawLine(QPointF(15, 4.5), QPointF(15, 7))
    p.drawRect(QRectF(6, 7, 12, 13))
    p.drawLine(QPointF(10, 10.5), QPointF(10, 17))
    p.drawLine(QPointF(14, 10.5), QPointF(14, 17))


def _draw_move_up(p: QPainter) -> None:
    p.drawLine(QPointF(12, 19), QPointF(12, 6))
    _arrow_head(p, QPointF(12, 5.5), math.radians(-90), 4.4)
    p.drawLine(QPointF(6, 20), QPointF(18, 20))


def _draw_move_down(p: QPainter) -> None:
    p.drawLine(QPointF(12, 5), QPointF(12, 18))
    _arrow_head(p, QPointF(12, 18.5), math.radians(90), 4.4)
    p.drawLine(QPointF(6, 4), QPointF(18, 4))


def _draw_duplicate(p: QPainter) -> None:
    p.drawRect(QRectF(4, 4, 11, 14))
    p.drawRect(QRectF(9, 7, 11, 13))


def _draw_extract(p: QPainter) -> None:
    p.drawRect(QRectF(4, 4, 12, 16))
    p.drawLine(QPointF(10, 12), QPointF(20, 12))
    _arrow_head(p, QPointF(20, 12), 0, 3.4)


def _draw_split(p: QPainter) -> None:
    p.drawRect(QRectF(3, 5, 7, 14))
    p.drawRect(QRectF(14, 5, 7, 14))
    p.drawLine(QPointF(12, 4), QPointF(12, 20))


def _draw_merge(p: QPainter) -> None:
    p.drawRect(QRectF(3, 5, 7, 14))
    p.drawRect(QRectF(14, 5, 7, 14))
    p.drawLine(QPointF(10.5, 12), QPointF(13.5, 12))


def _draw_insert(p: QPainter) -> None:
    p.drawRect(QRectF(4, 4, 13, 16))
    p.drawLine(QPointF(17.5, 12), QPointF(17.5, 12))
    p.drawLine(QPointF(18, 8), QPointF(18, 16))
    p.drawLine(QPointF(14, 12), QPointF(22, 12))


def _draw_text(p: QPainter) -> None:
    p.drawLine(QPointF(5, 6), QPointF(19, 6))
    p.drawLine(QPointF(12, 6), QPointF(12, 19))
    p.drawLine(QPointF(9, 19), QPointF(15, 19))


def _draw_edit_text(p: QPainter) -> None:
    """编辑文字：字母 T + 右下角铅笔。"""
    p.drawLine(QPointF(4, 5.5), QPointF(15, 5.5))
    p.drawLine(QPointF(9.5, 5.5), QPointF(9.5, 17))
    p.drawLine(QPointF(7, 17), QPointF(12, 17))
    p.drawLine(QPointF(13.5, 19), QPointF(20, 12.5))
    p.drawLine(QPointF(18.6, 11.1), QPointF(21.4, 13.9))
    p.drawLine(QPointF(13.5, 19), QPointF(12.8, 19.7))
    p.drawLine(QPointF(12.8, 19.7), QPointF(13.3, 20.7))
    p.drawLine(QPointF(13.3, 20.7), QPointF(14.2, 19.7))


def _draw_highlight(p: QPainter) -> None:
    path = QPainterPath()
    path.moveTo(5, 17)
    path.lineTo(9, 7)
    path.lineTo(16, 5)
    path.lineTo(19, 9)
    path.lineTo(14, 18)
    path.lineTo(9, 19)
    path.closeSubpath()
    p.drawPath(path)


def _draw_ink(p: QPainter) -> None:
    p.drawLine(QPointF(5, 19), QPointF(16, 6))
    p.drawLine(QPointF(16, 6), QPointF(19, 8))
    p.drawLine(QPointF(5, 19), QPointF(4, 21))
    p.drawLine(QPointF(4, 21), QPointF(7, 21))


def _draw_shape(p: QPainter) -> None:
    p.drawRect(QRectF(3, 4, 11, 11))
    p.drawEllipse(QRectF(11, 10, 10, 10))


def _draw_smart_pen(p: QPainter) -> None:
    # 一支笔 + 自动修正的星点 / 圆
    p.drawLine(QPointF(4, 20), QPointF(13, 9))
    p.drawLine(QPointF(13, 9), QPointF(16, 11))
    p.drawLine(QPointF(4, 20), QPointF(3, 22))
    p.drawLine(QPointF(3, 22), QPointF(6, 21))
    p.drawEllipse(QRectF(13.5, 4, 7, 7))
    p.drawLine(QPointF(15, 14), QPointF(21, 14))
    p.drawLine(QPointF(18, 11), QPointF(18, 17))


def _draw_image(p: QPainter) -> None:
    p.drawRect(QRectF(3, 5, 18, 14))
    path = QPainterPath()
    path.moveTo(5, 17)
    path.lineTo(10, 11)
    path.lineTo(14, 15)
    path.lineTo(17, 12)
    path.lineTo(20, 17)
    p.drawPath(path)
    p.drawEllipse(QRectF(15, 7, 3, 3))


def _draw_note(p: QPainter) -> None:
    path = QPainterPath()
    path.moveTo(5, 4)
    path.lineTo(19, 4)
    path.lineTo(19, 14)
    path.lineTo(14, 20)
    path.lineTo(5, 20)
    path.closeSubpath()
    p.drawPath(path)
    p.drawLine(QPointF(19, 14), QPointF(14, 14))
    p.drawLine(QPointF(14, 14), QPointF(14, 20))
    p.drawLine(QPointF(8, 9), QPointF(16, 9))
    p.drawLine(QPointF(8, 12.5), QPointF(13, 12.5))


def _draw_watermark(p: QPainter) -> None:
    p.drawLine(QPointF(4, 17), QPointF(13, 5))
    p.drawLine(QPointF(8, 20), QPointF(17, 8))
    p.drawLine(QPointF(13, 21), QPointF(20, 11))


def _draw_search(p: QPainter) -> None:
    p.drawEllipse(QRectF(4, 4, 11, 11))
    p.drawLine(QPointF(14, 14), QPointF(20, 20))


def _draw_zoom_in(p: QPainter) -> None:
    p.drawEllipse(QRectF(4, 4, 11, 11))
    p.drawLine(QPointF(14, 14), QPointF(20, 20))
    p.drawLine(QPointF(6.5, 9.5), QPointF(12.5, 9.5))
    p.drawLine(QPointF(9.5, 6.5), QPointF(9.5, 12.5))


def _draw_zoom_out(p: QPainter) -> None:
    p.drawEllipse(QRectF(4, 4, 11, 11))
    p.drawLine(QPointF(14, 14), QPointF(20, 20))
    p.drawLine(QPointF(6.5, 9.5), QPointF(12.5, 9.5))


def _draw_fit_width(p: QPainter) -> None:
    p.drawRect(QRectF(3, 6, 18, 12))
    p.drawLine(QPointF(6, 12), QPointF(18, 12))
    _arrow_head(p, QPointF(6, 12), math.radians(180), 3.2)
    _arrow_head(p, QPointF(18, 12), 0, 3.2)


def _draw_fit_page(p: QPainter) -> None:
    p.drawRect(QRectF(5, 3, 14, 18))
    p.drawLine(QPointF(8, 8), QPointF(16, 8))
    p.drawLine(QPointF(8, 16), QPointF(16, 16))
    p.drawLine(QPointF(8, 8), QPointF(8, 12))
    p.drawLine(QPointF(16, 16), QPointF(16, 12))


def _draw_actual_size(p: QPainter) -> None:
    p.drawRect(QRectF(4, 4, 16, 16))
    font = p.font()
    font.setPixelSize(9)
    font.setBold(True)
    p.setFont(font)
    p.drawText(QRectF(4, 4, 16, 16), Qt.AlignCenter, "1:1")


def _draw_thumbs(p: QPainter) -> None:
    for row in range(2):
        for col in range(2):
            p.drawRect(QRectF(4 + col * 9, 4 + row * 9, 7, 8))


def _draw_properties(p: QPainter) -> None:
    p.drawRect(QRectF(5, 3, 14, 18))
    p.drawLine(QPointF(8, 8), QPointF(16, 8))
    p.drawLine(QPointF(8, 12), QPointF(16, 12))
    p.drawLine(QPointF(8, 16), QPointF(13, 16))


def _draw_select(p: QPainter) -> None:
    path = QPainterPath()
    path.moveTo(6, 3)
    path.lineTo(6, 19)
    path.lineTo(10, 15)
    path.lineTo(13, 21)
    path.lineTo(15.5, 20)
    path.lineTo(12.5, 14)
    path.lineTo(18, 14)
    path.closeSubpath()
    p.drawPath(path)


def _draw_menu(p: QPainter) -> None:
    for y in (6.5, 12.0, 17.5):
        p.drawLine(QPointF(4, y), QPointF(20, y))


def _draw_watermark_image(p: QPainter) -> None:
    p.drawRect(QRectF(3, 5, 18, 14))
    p.drawEllipse(QRectF(7, 9, 4, 4))
    p.drawLine(QPointF(11, 15), QPointF(15, 11))


def _draw_panel_toggle(p: QPainter) -> None:
    p.drawRect(QRectF(3, 4, 18, 16))
    p.drawLine(QPointF(9, 4), QPointF(9, 20))


def _draw_read(p: QPainter) -> None:
    """仅阅读模式：眼睛轮廓 + 瞳孔。"""
    path = QPainterPath()
    path.moveTo(2.5, 12)
    path.quadTo(12, 3.6, 21.5, 12)
    path.quadTo(12, 20.4, 2.5, 12)
    p.drawPath(path)
    p.drawEllipse(QRectF(8.7, 8.7, 6.6, 6.6))


def _draw_new(p: QPainter) -> None:
    path = QPainterPath()
    path.moveTo(5, 3)
    path.lineTo(14, 3)
    path.lineTo(19, 8)
    path.lineTo(19, 21)
    path.lineTo(5, 21)
    path.closeSubpath()
    p.drawPath(path)
    p.drawLine(QPointF(14, 3), QPointF(14, 8))
    p.drawLine(QPointF(14, 8), QPointF(19, 8))
    p.drawLine(QPointF(12, 12), QPointF(12, 18))
    p.drawLine(QPointF(9, 15), QPointF(15, 15))


_DRAWERS = {
    "open": _draw_open,
    "save": _draw_save,
    "save_as": _draw_save_as,
    "export": _draw_export,
    "compress": _draw_compress,
    "undo": _draw_undo,
    "redo": _draw_redo,
    "rotate_left": _draw_rotate_left,
    "rotate_right": _draw_rotate_right,
    "delete": _draw_delete,
    "move_up": _draw_move_up,
    "move_down": _draw_move_down,
    "duplicate": _draw_duplicate,
    "extract": _draw_extract,
    "split": _draw_split,
    "merge": _draw_merge,
    "insert": _draw_insert,
    "text": _draw_text,
    "edit_text": _draw_edit_text,
    "highlight": _draw_highlight,
    "ink": _draw_ink,
    "shape": _draw_shape,
    "smart_pen": _draw_smart_pen,
    "image": _draw_image,
    "note": _draw_note,
    "watermark": _draw_watermark,
    "search": _draw_search,
    "zoom_in": _draw_zoom_in,
    "zoom_out": _draw_zoom_out,
    "fit_width": _draw_fit_width,
    "fit_page": _draw_fit_page,
    "actual_size": _draw_actual_size,
    "thumbs": _draw_thumbs,
    "properties": _draw_properties,
    "select": _draw_select,
    "read": _draw_read,
    "menu": _draw_menu,
    "panel_toggle": _draw_panel_toggle,
    "new": _draw_new,
    "watermark_image": _draw_watermark_image,
}


def get_icon(name: str, color: str = DEFAULT_COLOR, size: int = 20) -> QIcon:
    """按名称生成（并缓存）一个线性图标。

    Args:
        name: 图标名，需存在于内部绘制表。
        color: 线条颜色。
        size: 逻辑边长（像素）；内部按 2 倍分辨率绘制以保证高分屏清晰。

    Returns:
        QIcon 对象；名称未知时返回空图标。
    """
    key = (name, color, int(size))
    cached = _icon_cache.get(key)
    if cached is not None:
        return cached
    drawer = _DRAWERS.get(name)
    if drawer is None:
        icon = QIcon()
        _icon_cache[key] = icon
        return icon

    scale = 2
    pixmap = QPixmap(int(size) * scale, int(size) * scale)
    pixmap.fill(Qt.transparent)
    pixmap.setDevicePixelRatio(float(scale))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.scale(size / 24.0, size / 24.0)
    _pen(painter, color)
    drawer(painter)
    painter.end()

    icon = QIcon(pixmap)
    _icon_cache[key] = icon
    return icon
