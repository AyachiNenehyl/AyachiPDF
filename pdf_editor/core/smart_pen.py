"""智能笔（文具）：把手绘轨迹识别为标准直线 / 圆 / 矩形 / 箭头。

纯逻辑模块，坐标使用页面显示坐标（pt）。所有函数返回
``(kind, (x0, y0), (x1, y1))``：``kind`` 为 ``annotations.add_shape`` 接受的值
（``line`` / ``arrow`` / ``ellipse`` / ``rect``），矩形类形状给出包围框对角点。
"""

from __future__ import annotations

import math
from typing import Sequence

Point = tuple[float, float]

# 直线 / 箭头吸附到最近 0°/45°/90° 的角度容差（弧度，约 12°）
SNAP_ANGLE_TOLERANCE = math.radians(12.0)
MIN_LINE_LEN = 3.0
MIN_BOX_SIZE = 4.0


def _distance(a: Point, b: Point) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _snap_endpoint(start: Point, end: Point) -> tuple[Point, Point]:
    """把起点→终点吸附到最近的 0°/45°/90°/135° 方向（仅在容差内）。"""
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    if length <= 1e-9:
        return start, end
    angle = math.atan2(dy, dx)
    step = math.pi / 4.0
    snapped = round(angle / step) * step
    if abs(angle - snapped) > SNAP_ANGLE_TOLERANCE:
        return start, end
    # 投影到吸附方向上：光标仍在方向线上平滑伸缩
    along = dx * math.cos(snapped) + dy * math.sin(snapped)
    if along < 0:
        snapped += math.pi
        along = -along
    return start, (start[0] + along * math.cos(snapped), start[1] + along * math.sin(snapped))


def _square_box(start: Point, end: Point) -> tuple[Point, Point]:
    """以拖动起点为角点生成正方形包围盒（圆 / 方形的标准形状）。"""
    dx, dy = end[0] - start[0], end[1] - start[1]
    side = max(abs(dx), abs(dy))
    sx = 1.0 if dx >= 0 else -1.0
    sy = 1.0 if dy >= 0 else -1.0
    return start, (start[0] + sx * side, start[1] + sy * side)


def _bbox(points: Sequence[Point]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _path_length(points: Sequence[Point]) -> float:
    return sum(_distance(points[i - 1], points[i]) for i in range(1, len(points)))


def _polygon_area(points: Sequence[Point]) -> float:
    """鞋带公式计算闭合多边形面积（取绝对值）。"""
    if len(points) < 3:
        return 0.0
    total = 0.0
    for i in range(len(points)):
        x0, y0 = points[i - 1]
        x1, y1 = points[i]
        total += x0 * y1 - x1 * y0
    return abs(total) / 2.0


def recognize_stroke(
    points: Sequence[Point], mode: str = "auto"
) -> tuple[str, Point, Point] | None:
    """把轨迹识别为标准图形。

    Args:
        points: 轨迹采样点（至少 2 个点）。
        mode: ``auto`` / ``line`` / ``arrow`` / ``circle`` / ``rect``。

    Returns:
        ``(kind, start, end)``；轨迹太小或无法构成图形时返回 ``None``。
    """
    pts = [(float(p[0]), float(p[1])) for p in (points or [])]
    if len(pts) < 2:
        return None
    start, end = pts[0], pts[-1]
    if mode == "line":
        if _distance(start, end) < MIN_LINE_LEN:
            return None
        s, e = _snap_endpoint(start, end)
        return "line", s, e
    if mode == "arrow":
        if _distance(start, end) < MIN_LINE_LEN:
            return None
        s, e = _snap_endpoint(start, end)
        return "arrow", s, e
    if mode == "circle":
        if abs(end[0] - start[0]) < MIN_BOX_SIZE and abs(end[1] - start[1]) < MIN_BOX_SIZE:
            return None
        s, e = _square_box(start, end)
        if abs(e[0] - s[0]) < MIN_BOX_SIZE:
            return None
        return "ellipse", s, e
    if mode == "rect":
        if abs(end[0] - start[0]) < MIN_BOX_SIZE or abs(end[1] - start[1]) < MIN_BOX_SIZE:
            return None
        s, e = _square_box(start, end)
        return "rect", s, e

    # ---- 自动识别 ----
    x0, y0, x1, y1 = _bbox(pts)
    w, h = x1 - x0, y1 - y0
    if max(w, h) < MIN_BOX_SIZE:
        return None
    displacement = _distance(start, end)
    length = _path_length(pts)
    diag = math.hypot(w, h)
    closed = displacement < max(6.0, 0.28 * max(w, h))
    if not closed:
        # 直线判定：路径长度与首尾位移接近（没有明显弯曲）
        if displacement >= MIN_LINE_LEN and length <= displacement * 1.12 + 2.0:
            s, e = _snap_endpoint(start, end)
            return "line", s, e
        # 明显弯曲但没闭合：退化为连接起止点的直线（保证画出标准图案）
        if displacement >= MIN_LINE_LEN:
            s, e = _snap_endpoint(start, end)
            return "line", s, e
        return None
    # 闭合图形：用圆度区分圆 / 矩形
    area = _polygon_area(pts)
    perimeter = max(length, 1e-6)
    circularity = 4.0 * math.pi * area / (perimeter * perimeter)
    if circularity >= 0.86:
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        # 标准圆：直径取外接框长边，居中放置
        diameter = max(w, h)
        radius = diameter / 2.0
        return "ellipse", (cx - radius, cy - radius), (cx + radius, cy + radius)
    if w < MIN_BOX_SIZE or h < MIN_BOX_SIZE:
        return None
    return "rect", (x0, y0), (x1, y1)
