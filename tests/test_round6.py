"""第 6 轮测试：WPS 式橙框 / 四角手柄缩放、WASD 微调、原有矢量图形可编辑。

覆盖 6 大类：

1. 缩放几何纯函数：``corner_points`` / ``resize_rect`` / ``resize_min_size`` /
   ``resize_keep_aspect`` / ``handle_hit_test``（对角固定、最小尺寸、边界、等比）；
2. 缩放落地：overlay 文字重排、overlay 图片矩阵缩放、overlay 图形重绘、批注几何改写、
   ``replace_overlay_text``；
3. 多选：只缩放被拖动的目标、多选原有对象时只转换目标、选区保持；
4. 交互（GUI）：橙框 / 手柄像素、悬停优先级与光标、按下优先级、最小位移阈值、
   一步撤销、拖回起点不占步、Esc 取消、切换工具中止、双击改字与双击非文字不触发；
5. WASD / 方向键与滚动条：1pt / Shift 10pt、三处焦点均拦截、页面不滚动、无选区保留滚动；
6. 原有矢量图形：并查集分组、名称 / ident、被 overlay / 批注覆盖排除、点选 / 框选 /
   移动 / 删除 / 缩放 / adopt / 撤销 / 失败回滚。

所有样例文件均在 ``workdir`` 或内存中新建 / 修改，不污染 ``samples/``。
GUI 模态对话框均由 ``conftest.hooks`` 桩替代。
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import time

import pymupdf
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QImage, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from helpers import SAMPLE_ZH, STAMP_PNG
from pdf_editor.core import annotations, overlays
from pdf_editor.core.annotations import add_text_box
from pdf_editor.core.document import PdfDocument
from pdf_editor.core.overlays import MovableObject
from pdf_editor.ui import page_view


# ======================================================================
# 通用辅助
# ======================================================================
def _rect_close(a, b, tol: float = 0.8) -> bool:
    def vals(r):
        if hasattr(r, "x0"):
            return (r.x0, r.y0, r.x1, r.y1)
        return tuple(r)[:4]

    return all(abs(float(x) - float(y)) <= tol for x, y in zip(vals(a), vals(b)))


def _clamp_rect(r) -> tuple[float, float, float, float]:
    return tuple(round(float(v), 1) for v in tuple(r)[:4])


def _nonwhite(page: pymupdf.Page, rect, dpi: int = 72, threshold: int = 245) -> int:
    """统计区域内非白像素数。"""
    pix = page.get_pixmap(clip=pymupdf.Rect(rect), dpi=dpi, alpha=False)
    samples, n = pix.samples, pix.n
    count = 0
    for i in range(0, len(samples), n):
        if samples[i] < threshold or samples[i + 1] < threshold or samples[i + 2] < threshold:
            count += 1
    return count


def _pixel_mad(a: bytes, b: bytes) -> float:
    if len(a) != len(b) or not a:
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def _pixels_over(a: bytes, b: bytes, threshold: int = 24) -> int:
    """逐像素统计任一通道差超过 ``threshold`` 的像素数。"""
    assert len(a) == len(b)
    return sum(
        1 for i in range(0, len(a), 3)
        if max(abs(a[i] - b[i]), abs(a[i + 1] - b[i + 1]), abs(a[i + 2] - b[i + 2])) > threshold
    )


def _display_point_bbox(values: list[float], page_height: float = 842.0) -> tuple[float, float, float, float]:
    """PDF 用户空间点数组（[x y ...]）→ 页面显示坐标包围盒。"""
    xs = [values[i] for i in range(0, len(values) - 1, 2)]
    ys = [page_height - values[i + 1] for i in range(0, len(values) - 1, 2)]
    return min(xs), min(ys), max(xs), max(ys)


def _assert_points_affine_scaled(before: list[float], after: list[float],
                                 page_height: float = 842.0, tol: float = 0.25) -> None:
    """断言两组 PDF 点满足同一仿射缩放（各轴独立线性映射，不扭曲/不丢点）。"""
    assert len(after) == len(before)
    sb = _display_point_bbox(before, page_height)
    sa = _display_point_bbox(after, page_height)
    sw = max(1e-6, sb[2] - sb[0])
    sh = max(1e-6, sb[3] - sb[1])
    dw = sa[2] - sa[0]
    dh = sa[3] - sa[1]
    for i in range(0, len(before), 2):
        expected_x = sa[0] + ((before[i] - sb[0]) / sw) * dw
        before_y_display = page_height - before[i + 1]
        expected_y_display = sa[1] + ((before_y_display - sb[1]) / sh) * dh
        assert after[i] == pytest.approx(expected_x, abs=tol), \
            f"x 未按仿射缩放：{after[i]} vs {expected_x}"
        assert page_height - after[i + 1] == pytest.approx(expected_y_display, abs=tol), \
            f"y 未按仿射缩放：{page_height - after[i + 1]} vs {expected_y_display}"


def _dark_pixels(page: pymupdf.Page, rect, dpi: int = 72, threshold: int = 90) -> int:
    """统计区域内三通道都低于阈值的深色像素数（用于检测黑色描边）。"""
    pix = page.get_pixmap(clip=pymupdf.Rect(rect), dpi=dpi, alpha=False)
    samples, n = pix.samples, pix.n
    return sum(
        1 for i in range(0, len(samples), n)
        if samples[i] < threshold and samples[i + 1] < threshold and samples[i + 2] < threshold
    )


def _pdf_numbers(doc: pymupdf.Document, xref: int, key: str) -> list[float]:
    kind, value = doc.xref_get_key(int(xref), key)
    assert kind == "array", f"/{key} 不是数组：{kind}"
    return [float(t) for t in re.findall(r"-?\d+(?:\.\d+)?", str(value))]


def _make_overlay_text(page: pymupdf.Page, box, text: str, *, font_label: str = "微软雅黑",
                       fontsize: float = 14.0, color: str = "#1F2328", bold: bool = False,
                       italic: bool = False, opacity: float = 1.0, hidden: bool = False,
                       locked: bool = False, label: str | None = None) -> str:
    """写入一个带完整标记的 overlay 文字对象（含可选状态字段）。"""
    box = pymupdf.Rect(box)
    before = overlays.content_xrefs(page)
    assert add_text_box(page, box, text, font_label=font_label, fontsize=fontsize,
                        color=annotations.hex_to_rgb(color), bold=bold), f"文字写入失败：{text!r}"
    oid = overlays.tag_new_overlay(
        page, before, kind=overlays.OVERLAY_TEXT, rect_base=box,
        label=label if label is not None else f"文字：{text}", text=text,
        font_label=font_label, fontsize=fontsize, color=color, bold=bold, italic=italic,
        opacity=opacity, hidden=hidden, locked=locked,
    )
    assert oid, "overlay 文字标记写入失败"
    return oid


def _make_overlay_image(page: pymupdf.Page, box, *, label: str = "图片：stamp",
                        opacity: float = 1.0) -> str:
    box = pymupdf.Rect(box)
    before = overlays.content_xrefs(page)
    assert annotations.insert_image_file(page, box, STAMP_PNG), "图片写入失败"
    oid = overlays.tag_new_overlay(
        page, before, kind=overlays.OVERLAY_IMAGE, rect_base=box, label=label, opacity=opacity,
    )
    assert oid, "overlay 图片标记写入失败"
    return oid


def _new_doc(width: float = 595.0, height: float = 842.0) -> tuple[pymupdf.Document, pymupdf.Page]:
    doc = pymupdf.open()
    page = doc.new_page(width=width, height=height)
    return doc, page


def _make_round6_pdf(workdir, name: str = "round6.pdf") -> str:
    """生成含原有文字 / 图片 / 3 组矢量图形（矩形、表格、页脚线）的测试 PDF。"""
    path = os.path.join(workdir, name)
    doc, page = _new_doc()
    page.insert_text((60, 100), "原有文字一", fontname="china-s", fontsize=16,
                     color=(0.1, 0.1, 0.1))
    page.insert_text((60, 150), "Second line Original 123", fontname="helv", fontsize=15,
                     color=(0.2, 0.2, 0.2))
    page.insert_image(pymupdf.Rect(300, 300, 420, 380), filename=STAMP_PNG)
    # 组 1：独立填充矩形（线宽 1.5pt）
    page.draw_rect(pymupdf.Rect(60, 500, 200, 540), color=(0.8, 0.1, 0.1),
                   fill=(0.95, 0.85, 0.85), width=1.5)
    # 组 2：表格（外框 + 2 条内部横线）+ 表格内文字
    page.draw_rect(pymupdf.Rect(60, 600, 400, 700), color=(0.1, 0.1, 0.1), width=1.2)
    page.draw_line((60, 633), (400, 633), color=(0.1, 0.1, 0.1), width=0.8)
    page.draw_line((60, 666), (400, 666), color=(0.1, 0.1, 0.1), width=0.8)
    page.insert_text((80, 628), "表格内文字", fontname="china-s", fontsize=10,
                     color=(0.1, 0.1, 0.1))
    # 组 3：零高页脚横线
    page.draw_line((60, 780), (400, 780), color=(0.1, 0.1, 0.1), width=0.8)
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def _make_overlay_pdf(workdir, name: str = "overlay_r6.pdf") -> str:
    """预置 overlay 文字 / 图片 / 高亮批注 / 原有图形的保存 PDF（打开即干净）。"""
    path = os.path.join(workdir, name)
    doc, page = _new_doc()
    _make_overlay_text(page, (90, 100, 270, 160), "可编辑文字")
    _make_overlay_image(page, (300, 100, 420, 180))
    annotations.add_highlight(page, [pymupdf.Rect(300, 260, 420, 300)], content="")
    page.draw_rect(pymupdf.Rect(60, 300, 200, 360), color=(0.2, 0.5, 0.8), width=1.5)
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def _source_shapes(doc: pymupdf.Document, page_index: int = 0) -> list[MovableObject]:
    return [o for o in overlays.list_source_objects(doc, page_index)
            if o.source == overlays.SOURCE_SHAPE]


def _objects_of_kind(doc: pymupdf.Document, kind: str, page_index: int = 0) -> list[MovableObject]:
    return [o for o in overlays.list_movable_objects(doc, page_index) if o.kind == kind]


def _overlay_shapes(doc: pymupdf.Document, page_index: int = 0) -> list[MovableObject]:
    """本软件 overlay 图形对象（含从原有图形转换来的）。"""
    return [o for o in overlays.list_movable_objects(doc, page_index)
            if o.kind == overlays.OVERLAY_SHAPE]


def _shape_boxes(doc: pymupdf.Document, page_index: int = 0) -> list[tuple[float, float, float, float]]:
    """页面所有矢量图形的包围盒（排除批注外观），按 (y0, x0) 排序；用于检测幽灵/重复图形。"""
    try:
        page = doc[page_index]
    except Exception:  # noqa: BLE001
        return []
    annot_rects = overlays._page_annot_rects(page)
    boxes: list[tuple[float, float, float, float]] = []
    try:
        raw = list(page.get_drawings() or [])
    except Exception:  # noqa: BLE001
        raw = []
    for drawing in raw:
        if not isinstance(drawing, dict) or not (drawing.get("items") or []):
            continue
        box = overlays._drawing_bbox(drawing)
        if box is None:
            continue
        if annot_rects and overlays._covered_by(box, annot_rects, ratio=0.8):
            continue
        boxes.append((round(float(box.x0), 1), round(float(box.y0), 1),
                      round(float(box.x1), 1), round(float(box.y1), 1)))
    boxes.sort(key=lambda b: (b[1], b[0]))
    return boxes


def _overlay_shape_boxes(doc: pymupdf.Document, page_index: int = 0) -> list[tuple[float, float, float, float]]:
    """本软件 overlay 图形对象的 rect（保留两位，按 (y0, x0) 排序）。"""
    boxes = [tuple(round(float(v), 1) for v in o.rect) for o in _overlay_shapes(doc, page_index)]
    boxes.sort(key=lambda b: (b[1], b[0]))
    return boxes


def _make_obj(kind: str, rect=(0, 0, 10, 10), *, source=overlays.SOURCE_OVERLAY,
              key=("k", 0, "0"), hidden: bool = False, locked: bool = False) -> MovableObject:
    return MovableObject(
        key=key, page_index=0, kind=kind, label=kind, rect=tuple(float(v) for v in rect),
        source=source, ident=str(key[2]), hidden=hidden, locked=locked,
    )


# ======================================================================
# 1. 缩放几何纯函数
# ======================================================================
class TestResizeGeometry:
    @pytest.mark.parametrize(
        "corner,dx,dy,expected",
        [
            ("se", 30, 20, (10, 20, 110, 80)),
            ("nw", -20, -10, (-10, 10, 80, 60)),
            ("ne", 25, -15, (10, 5, 105, 60)),
            ("sw", -25, 35, (-15, 20, 80, 95)),
        ],
        ids=["se", "nw", "ne", "sw"],
    )
    def test_resize_rect_anchors_opposite_corner(self, corner, dx, dy, expected):
        got = overlays.resize_rect((10, 20, 80, 60), corner, dx, dy)
        assert got == pytest.approx(expected)

    def test_resize_rect_clamps_to_custom_min_size_when_dragged_past_opposite(self):
        # 文字对象最小 10x10：向右上猛拖过对角只钳制到 10x10，不翻转
        got = overlays.resize_rect((10, 20, 80, 60), "se", -100, -100,
                                   min_width=10, min_height=10)
        assert got == pytest.approx((10, 20, 20, 30))
        # 其它对象最小 6x6
        got6 = overlays.resize_rect((10, 20, 80, 60), "nw", 200, 200,
                                    min_width=6, min_height=6)
        assert got6 == pytest.approx((80 - 6, 60 - 6, 80, 60))

    def test_resize_rect_keep_aspect_dominant_axis_min_scale_and_bounds(self):
        base = (10, 20, 110, 70)  # 100 x 50
        # 横向相对位移更大：按横向缩放 1.5 倍
        got = overlays.resize_rect(base, "se", 50, 10, keep_aspect=True)
        assert got == pytest.approx((10, 20, 160, 95))
        # 纵向相对位移更大：按纵向缩放 1.5 倍（结果相同）
        got2 = overlays.resize_rect(base, "se", 10, 25, keep_aspect=True)
        assert got2 == pytest.approx((10, 20, 160, 95))
        # 最小尺寸限制：100x50 最小 10x10 → 最小比例 max(0.1, 0.2)=0.2 → 20x10
        got_min = overlays.resize_rect(base, "se", -300, -300, min_width=10, min_height=10,
                                       keep_aspect=True)
        assert got_min == pytest.approx((10, 20, 30, 30))
        # 边界限制：右下最多到 (200,150) → 可用 190x130，等比最大比例 min(1.9, 2.6)=1.9
        # → 190x95 → (10, 20, 200, 115)
        got_bound = overlays.resize_rect(base, "se", 400, 400, keep_aspect=True,
                                         bounds=(0, 0, 200, 150))
        assert got_bound == pytest.approx((10, 20, 200, 115))
        # 等比时若一边顶到边界，按可用空间最小比例钳制
        got_bound2 = overlays.resize_rect(base, "se", 400, 400, keep_aspect=True,
                                          bounds=(0, 0, 100, 150))
        assert got_bound2[2] <= 100 + 1e-6 and got_bound2[3] <= 150 + 1e-6
        assert (got_bound2[2] - got_bound2[0]) / 100 == pytest.approx(
            (got_bound2[3] - got_bound2[1]) / 50, rel=1e-6)

    def test_resize_rect_free_axes_and_bounds(self):
        # 自由缩放：只改被拖动的两条边
        got = overlays.resize_rect((10, 20, 110, 70), "se", -40, 200)
        assert got == pytest.approx((10, 20, 70, 270))
        # 边界：右下不能超出页面
        got2 = overlays.resize_rect((50, 50, 150, 100), "se", 500, 500,
                                    bounds=(0, 0, 200, 150))
        assert got2 == pytest.approx((50, 50, 200, 150))
        # 边界：左上不能超出页面
        got3 = overlays.resize_rect((50, 50, 150, 100), "nw", -500, -500,
                                    bounds=(0, 0, 200, 150))
        assert got3 == pytest.approx((0, 0, 150, 100))

    def test_resize_min_size_and_keep_aspect_flags(self):
        # 最小尺寸：文字 10x10，其余 6x6
        assert overlays.resize_min_size(_make_obj("text")) == (10.0, 10.0)
        for kind in ("image", "shape", "highlight", "ink", "rect", "ellipse", "line", "note"):
            assert overlays.resize_min_size(_make_obj(kind)) == (6.0, 6.0)
        assert overlays.resize_min_size(None) == (6.0, 6.0)
        # 等比语义：图片默认等比（Shift 自由）；其它默认自由（Shift 等比）
        image = _make_obj("image")
        assert overlays.resize_keep_aspect(image, False) is True
        assert overlays.resize_keep_aspect(image, True) is False
        for kind in ("text", "shape", "highlight", "rect"):
            obj = _make_obj(kind)
            assert overlays.resize_keep_aspect(obj, False) is False
            assert overlays.resize_keep_aspect(obj, True) is True
        assert overlays.resize_keep_aspect(None, False) is False

    def test_handle_hit_test_nearest_corner_tolerance_multiselect_and_page_filter(self):
        a = _make_obj("text", (10, 20, 110, 70), key=("k", 0, "a"))
        b = _make_obj("image", (99, 49, 150, 90), key=("k", 0, "b"))
        # 单对象：角附近命中，内部/远离不命中
        assert overlays.handle_hit_test([a], (108, 67)) == (a.key, "se")
        assert overlays.handle_hit_test([a], (100, 10), tolerance=8.0) is None
        assert overlays.handle_hit_test([a], (60, 45)) is None
        # 超过容差不命中
        assert overlays.handle_hit_test([a], (100, 20), tolerance=8.0) is None
        # 多选：取最近的手柄（点更靠近 b 的 nw）
        hit = overlays.handle_hit_test([a, b], (99.2, 49.3), tolerance=8.0)
        assert hit == (b.key, "nw")
        # 另一位置更靠近 a 的 ne
        hit2 = overlays.handle_hit_test([a, b], (110.5, 69.5), tolerance=8.0)
        assert hit2 == (a.key, "se")
        # 页过滤：只看其它页的对象时返回 None
        assert overlays.handle_hit_test([a, b], (108, 67), page_index=1) is None
        assert overlays.handle_hit_test([a, b], (108, 67), page_index=0) == (a.key, "se")

    def test_round6_constants(self):
        assert overlays.SOURCE_SHAPE == "origshape"
        assert overlays.OVERLAY_SHAPE == "shape"
        assert overlays.SOURCE_SHAPE in overlays.ORIG_SOURCES
        assert overlays.MIN_TEXT_WIDTH == 10.0 and overlays.MIN_TEXT_HEIGHT == 10.0
        assert overlays.MIN_SHAPE_WIDTH == 6.0 and overlays.MIN_SHAPE_HEIGHT == 6.0
        assert overlays.RESIZE_CORNERS == ("nw", "ne", "se", "sw")
        assert overlays.SHAPE_GROUP_TOLERANCE == pytest.approx(1.0)
        # 选择框颜色 / 手柄尺寸常量（WPS 风格统一橙框）
        assert page_view.SELECT_BORDER.name().upper() == "#FF8C00"
        assert page_view.SELECT_BORDER_WIDTH == 2.0
        assert page_view.SELECT_HANDLE_SIZE == 8.0
        assert page_view.SELECT_MIN_STEP == 3.0
        assert page_view.NUDGE_STEP == 1.0 and page_view.NUDGE_STEP_LARGE == 10.0
        assert 8.0 <= page_view.SELECT_HANDLE_TOLERANCE <= 10.0


# ======================================================================
# 2. 缩放落地（核心层）
# ======================================================================
class TestResizeCore:
    def test_resize_overlay_text_reflows_and_preserves_all_metadata(self):
        doc, page = _new_doc()
        try:
            _make_overlay_text(page, (90, 100, 270, 160), "测试文字ABC", font_label="微软雅黑",
                               fontsize=16, color="#1a1a1a", bold=True, italic=True,
                               opacity=0.6, hidden=True, locked=True, label="文字：测试文字ABC")
            obj = overlays.list_movable_objects(doc, 0)[0]
            new_rect = (100, 120, 320, 200)
            assert overlays.resize_object(doc, obj, new_rect) is True
            objects = overlays.list_movable_objects(doc, 0)
            assert len(objects) == 1
            after = objects[0]
            assert after.key == obj.key and after.ident == obj.ident
            assert after.source == overlays.SOURCE_OVERLAY and after.kind == overlays.OVERLAY_TEXT
            assert _rect_close(after.rect, new_rect, 0.2)
            assert after.text == "测试文字ABC"
            assert after.font_label == "微软雅黑"
            assert float(after.fontsize) == pytest.approx(16.0)
            assert after.color == "#1a1a1a"
            assert after.bold is True and after.italic is True
            assert float(after.opacity) == pytest.approx(0.6)
            assert after.hidden is True and after.locked is True
            assert after.label == "文字：测试文字ABC"
            info, _body = overlays.split_stream(doc.xref_stream(after.xref))
            assert info["id"] == obj.ident and info["bbox"] == [100.0, 120.0, 320.0, 200.0]
            assert len(overlays.content_xrefs(page)) == 1, "缩放文字后只应保留一个新内容流"
            props = overlays.get_object_properties(doc, after)
            assert props["kind"] == "text" and props["text"] == "测试文字ABC"
            assert float(props["opacity"]) == pytest.approx(0.6)
        finally:
            doc.close()

    def test_resize_overlay_text_new_rect_visible_and_old_position_emptied(self):
        doc, page = _new_doc()
        try:
            _make_overlay_text(page, (60, 80, 240, 140), "移动缩放ABC")
            obj = overlays.list_movable_objects(doc, 0)[0]
            old_rect = tuple(obj.rect)
            new_rect = (300, 300, 480, 370)
            assert overlays.resize_object(doc, obj, new_rect) is True
            assert len(overlays.content_xrefs(page)) == 1
            assert _nonwhite(page, old_rect) == 0, "原位置不应残留旧文字"
            assert _nonwhite(page, new_rect) > 100, "新位置应有重排后的文字"
            after = overlays.list_movable_objects(doc, 0)[0]
            assert _rect_close(after.rect, new_rect, 0.2)
            assert "移动缩放ABC" in page.get_text()
            assert page.get_text().count("移动缩放ABC") == 1
        finally:
            doc.close()

    def test_resize_overlay_image_keeps_pixels_mask_and_metadata(self):
        doc, page = _new_doc()
        try:
            _make_overlay_image(page, (300, 300, 420, 380), label="图片：stamp", opacity=0.5)
            obj = _objects_of_kind(doc, overlays.OVERLAY_IMAGE)[0]
            old_rect = tuple(obj.rect)
            infos_before = page.get_image_info(xrefs=True)
            assert len(infos_before) == 1 and infos_before[0].get("has-mask")
            img_xref = int(infos_before[0]["xref"])
            raw_before = doc.xref_stream_raw(img_xref)
            new_rect = (330, 320, 500, 430)
            assert overlays.resize_object(doc, obj, new_rect) is True
            after = _objects_of_kind(doc, overlays.OVERLAY_IMAGE)[0]
            assert after.key == obj.key and after.ident == obj.ident
            assert _rect_close(after.rect, new_rect, 0.2)
            assert float(after.opacity) == pytest.approx(0.5)
            # 原 page 对象保留旧内容缓存，重新加载后再取图片信息
            page = doc.reload_page(page)
            infos_after = page.get_image_info(xrefs=True)
            assert len(infos_after) == 1
            assert _rect_close(infos_after[0]["bbox"], new_rect, 0.5)
            assert int(infos_after[0]["xref"]) == img_xref, "缩放图片不应改变像素 XObject"
            assert doc.xref_stream_raw(img_xref) == raw_before, "原图像素数据应完全保留"
            assert infos_after[0].get("has-mask"), "缩放后应保留透明蒙版 /SMask"
            assert _nonwhite(page, new_rect) > 100
            # 旧位置中不与新矩形重叠的左侧条带应已无图像（旧图已移除）
            assert _nonwhite(page, (300, 300, 328, 380)) == 0
            info, _body = overlays.split_stream(doc.xref_stream(after.xref))
            assert info["bbox"] == [330.0, 320.0, 500.0, 430.0]
            assert _rect_close(info["bbox"], new_rect, 0.2)
        finally:
            doc.close()

    def test_resize_overlay_shape_scales_geometry_preserves_width_and_shape_data(self):
        doc, page = _new_doc()
        try:
            page.draw_rect(pymupdf.Rect(60, 500, 200, 540), color=(0.8, 0.1, 0.1),
                           fill=(0.95, 0.85, 0.85), width=1.5)
            shape = _source_shapes(doc)[0]
            assert overlays.move_objects(doc, [shape], 40, 30) == 1
            moved = overlays.list_movable_objects(doc, 0)[0]
            assert moved.kind == overlays.OVERLAY_SHAPE and moved.source == overlays.SOURCE_OVERLAY
            info_before, _ = overlays.split_stream(doc.xref_stream(moved.xref))
            drawings_before = info_before["shape"]["drawings"]
            new_rect = (130, 560, 330, 650)
            assert overlays.resize_object(doc, moved, new_rect) is True
            after = overlays.list_movable_objects(doc, 0)[0]
            assert after.key == moved.key and after.kind == overlays.OVERLAY_SHAPE
            assert _rect_close(after.rect, new_rect, 0.2)
            drawings = page.get_drawings()
            assert len(drawings) == 1
            assert _rect_close(drawings[0]["rect"], new_rect, 0.5)
            assert float(drawings[0]["width"]) == pytest.approx(1.5, abs=0.05)
            info_after, _ = overlays.split_stream(doc.xref_stream(after.xref))
            assert info_after["shape"]["drawings"] == drawings_before, "缩放应复用归一化图形数据"
            assert _nonwhite(page, new_rect) > 100
            xrefs = [int(x) for x in overlays.content_xrefs(page)]
            assert int(after.xref) in xrefs
            assert int(moved.xref) not in xrefs, "缩放后旧 overlay 流应被移除"
            assert len(page.get_drawings()) == 1
        finally:
            doc.close()

    def test_resize_object_rejects_non_overlay_sources_note_invalid_and_tiny_text(self):
        doc, page = _new_doc()
        try:
            page.insert_text((60, 100), "原有文字一", fontname="china-s", fontsize=16)
            page.insert_image(pymupdf.Rect(300, 300, 420, 380), filename=STAMP_PNG)
            page.draw_rect(pymupdf.Rect(60, 500, 200, 540), color=(0, 0, 0), width=1.5)
            annotations.add_note(page, (350, 500), "便签")
            _make_overlay_text(page, (90, 200, 270, 260), "可编辑文字")
            src_objs = overlays.list_source_objects(doc, 0)
            for obj in src_objs:
                assert overlays.resize_object(doc, obj, (10, 10, 120, 120)) is False, \
                    f"原有对象不应直接缩放：{obj.source}"
            note = _objects_of_kind(doc, "note")[0]
            before_note = tuple(note.rect)
            assert overlays.resize_object(doc, note, (300, 300, 450, 450)) is False
            assert _rect_close(_objects_of_kind(doc, "note")[0].rect, before_note, 0.1)
            overlay = _objects_of_kind(doc, overlays.OVERLAY_TEXT)[0]
            before_overlay = tuple(overlay.rect)
            assert overlays.resize_object(doc, overlay, (90, 200, 90, 260)) is False
            assert overlays.resize_object(doc, overlay, (0, 0, 0, 0)) is False
            assert overlays.resize_object(doc, None, (10, 10, 50, 50)) is False
            # 文字框缩到无法容纳当前文字（10x10 放不下 14pt 文本）：保持原状，不破坏内容
            assert overlays.resize_object(doc, overlay, (90, 200, 100, 210)) is False
            assert _rect_close(_objects_of_kind(doc, overlays.OVERLAY_TEXT)[0].rect,
                               before_overlay, 0.1)
        finally:
            doc.close()

    def test_resize_annot_square_and_circle_follow_new_rect(self):
        doc, page = _new_doc()
        try:
            assert annotations.add_shape(page, "rect", (100, 100), (200, 160), width=1.5)
            assert annotations.add_shape(page, "ellipse", (100, 200), (200, 260), width=1.5)
            objs = overlays.list_movable_objects(doc, 0)
            assert [o.kind for o in objs] == ["rect", "ellipse"]
            new_boxes = [(89, 89, 231, 181), (89, 189, 231, 281)]
            for obj, new_box in zip(objs, new_boxes):
                assert overlays.resize_object(doc, obj, new_box) is True
            after = overlays.list_movable_objects(doc, 0)
            assert [o.key for o in after] == [o.key for o in objs]
            for obj, new_box in zip(after, new_boxes):
                assert _rect_close(obj.rect, new_box, 2.0), \
                    f"{obj.kind} 缩放后矩形不对：{obj.rect} vs {new_box}"
            # 批注 rect 含线宽外扩约 1pt：取区域时把边框包含进来
            assert _nonwhite(page, (82, 82, 238, 188)) > 100
            assert _nonwhite(page, (82, 182, 238, 288)) > 100
        finally:
            doc.close()

    def test_resize_annot_line_and_arrow_scale_endpoints(self):
        doc, page = _new_doc()
        try:
            assert annotations.add_shape(page, "line", (100, 300), (200, 340), width=1.5)
            assert annotations.add_shape(page, "arrow", (100, 400), (200, 440), width=1.5)
            objs = overlays.list_movable_objects(doc, 0)
            assert len(objs) == 2
            for obj in objs:
                annot = overlays._annot_on_page(page, int(obj.xref))
                assert annot is not None
                line_before = _pdf_numbers(doc, obj.xref, "L")
                assert len(line_before) == 4
                line_before = _pdf_numbers(doc, obj.xref, "L")
                assert len(line_before) == 4
                new_rect = pymupdf.Rect(obj.rect[0] - 10, obj.rect[1] - 10,
                                        obj.rect[2] + 30, obj.rect[3] + 20)
                assert overlays.resize_object(doc, obj, tuple(new_rect)) is True
                after = [o for o in overlays.list_movable_objects(doc, 0)
                         if o.key == obj.key][0]
                after_rect = pymupdf.Rect(after.rect).normalize()
                # 缩放后 /Rect 紧贴目标框（不再因外观 padding 内缩）
                assert _rect_close(after_rect, new_rect, 0.8), \
                    f"{obj.label} 缩放后 Rect 未紧贴新框：{after_rect} vs {new_rect}"
                line_after = _pdf_numbers(doc, obj.xref, "L")
                assert len(line_after) == 4
                # 端点按同一位似缩放变换（各轴线性，不旋转 / 不翻转）
                _assert_points_affine_scaled(line_before, line_after)
                # 端点落在新 /Rect 内（含少量线宽余量）
                x0, y0, x1, y1 = _display_point_bbox(line_after)
                assert x0 >= after_rect.x0 - 1.0 and x1 <= after_rect.x1 + 1.0
                assert y0 >= after_rect.y0 - 1.0 and y1 <= after_rect.y1 + 1.0
                assert (x1 - x0) > (line_before[2] - line_before[0]) - 0.5
        finally:
            doc.close()

    def test_resize_annot_highlight_scales_quadpoints(self):
        doc, page = _new_doc()
        try:
            assert annotations.add_highlight(page, [pymupdf.Rect(100, 480, 240, 505)], content="")
            obj = _objects_of_kind(doc, "highlight")[0]
            quads_before = _pdf_numbers(doc, obj.xref, "QuadPoints")
            assert len(quads_before) >= 8
            new_rect = pymupdf.Rect(obj.rect[0] - 10, obj.rect[1] - 10,
                                    obj.rect[2] + 30, obj.rect[3] + 20)
            assert overlays.resize_object(doc, obj, tuple(new_rect)) is True
            quads_after = _pdf_numbers(doc, obj.xref, "QuadPoints")
            assert len(quads_after) == len(quads_before)
            _assert_points_affine_scaled(quads_before, quads_after)
            after = _objects_of_kind(doc, "highlight")[0]
            assert after.key == obj.key
            # 高亮外观 padding 已补偿：最终 /Rect 紧贴目标框（旧实现内缩约 2.6pt）
            assert _rect_close(after.rect, new_rect, 0.8), \
                f"高亮缩放后 Rect 未紧贴目标框：{after.rect} vs {new_rect}"
            assert pymupdf.Rect(after.rect).width > pymupdf.Rect(obj.rect).width
            assert _nonwhite(page, tuple(new_rect)) > 0
        finally:
            doc.close()

    def test_resize_annot_ink_scales_points(self):
        doc, page = _new_doc()
        try:
            assert annotations.add_ink(page, [[(100, 600), (140, 620), (180, 600)]], width=2.0)
            obj = _objects_of_kind(doc, "ink")[0]
            ink_before = _pdf_numbers(doc, obj.xref, "InkList")
            assert len(ink_before) >= 6
            new_rect = pymupdf.Rect(obj.rect[0] - 10, obj.rect[1] - 10,
                                    obj.rect[2] + 30, obj.rect[3] + 20)
            assert overlays.resize_object(doc, obj, tuple(new_rect)) is True
            ink_after = _pdf_numbers(doc, obj.xref, "InkList")
            assert len(ink_after) == len(ink_before)
            _assert_points_affine_scaled(ink_before, ink_after)
            after = _objects_of_kind(doc, "ink")[0]
            assert after.key == obj.key
            assert pymupdf.Rect(after.rect).width > pymupdf.Rect(obj.rect).width
            assert _rect_close(after.rect, new_rect, 0.8), \
                f"手绘缩放后 Rect 未紧贴目标框：{after.rect} vs {new_rect}"
            assert _nonwhite(page, tuple(after.rect)) > 0
        finally:
            doc.close()

    def test_replace_overlay_text_preserves_identity_metadata_and_removes_old_text(self):
        doc, page = _new_doc()
        try:
            _make_overlay_text(page, (90, 100, 270, 160), "旧文字ABC", font_label="微软雅黑",
                               fontsize=16, color="#1a1a1a", bold=True, italic=True,
                               opacity=0.8, locked=True, label="文字：旧文字ABC")
            obj = _objects_of_kind(doc, overlays.OVERLAY_TEXT)[0]
            assert overlays.replace_overlay_text(doc, obj, "新的文字XYZ") is True
            objs = overlays.list_movable_objects(doc, 0)
            assert len(objs) == 1
            after = objs[0]
            assert after.key == obj.key and after.ident == obj.ident
            assert after.text == "新的文字XYZ"
            assert after.label == "文字：旧文字ABC"  # label 保持
            assert after.font_label == "微软雅黑"
            assert float(after.fontsize) == pytest.approx(16.0)
            assert after.color == "#1a1a1a"
            assert after.bold is True and after.italic is True
            assert float(after.opacity) == pytest.approx(0.8)
            assert after.locked is True and after.hidden is False
            assert _rect_close(after.rect, (90, 100, 270, 160), 0.2)
            assert len(overlays.content_xrefs(page)) == 1
            text = page.get_text()
            assert "新的文字XYZ" in text and "旧文字ABC" not in text
            assert _nonwhite(page, after.rect) > 100
        finally:
            doc.close()

    def test_replace_overlay_text_with_new_style_updates_metadata(self):
        doc, page = _new_doc()
        try:
            _make_overlay_text(page, (90, 100, 320, 160), "改样式文字", font_label="微软雅黑",
                               fontsize=14, color="#1F2328", bold=True, italic=False)
            obj = _objects_of_kind(doc, overlays.OVERLAY_TEXT)[0]
            assert overlays.replace_overlay_text(
                doc, obj, "改成黑体字", font_label="黑体", fontsize=20, color="#c00000"
            ) is True
            after = _objects_of_kind(doc, overlays.OVERLAY_TEXT)[0]
            assert after.key == obj.key
            assert after.text == "改成黑体字"
            assert after.font_label == "黑体"
            assert float(after.fontsize) == pytest.approx(20.0)
            assert after.color == "#c00000"
            assert after.bold is True and after.italic is False  # 未指定的样式保持不变
            props = overlays.get_object_properties(doc, after)
            assert props["font_label"] == "黑体"
            assert float(props["fontsize"]) == pytest.approx(20.0)
            assert str(props["color"]) == "#c00000"
            assert "改成黑体字" in page.get_text()
        finally:
            doc.close()

    def test_replace_overlay_text_multiline_fit_width_false_grows_height(self):
        doc, page = _new_doc()
        try:
            _make_overlay_text(page, (80, 600, 260, 660), "第一行", fontsize=14)
            obj = _objects_of_kind(doc, overlays.OVERLAY_TEXT)[0]
            assert overlays.replace_overlay_text(
                doc, obj, "第一行\n第二行\n第三行", fit_width=False, fontsize=14
            ) is True
            after = _objects_of_kind(doc, overlays.OVERLAY_TEXT)[0]
            expected_height = 3 * 14 * 1.45 + 2.0
            assert pymupdf.Rect(after.rect).width == pytest.approx(180.0, abs=0.3)
            assert pymupdf.Rect(after.rect).height == pytest.approx(expected_height, abs=0.3)
            assert after.text == "第一行\n第二行\n第三行"
            assert after.key == obj.key
            # fit_width=True（默认）：保持原包围盒高度不变
            _make_overlay_text(page, (80, 100, 260, 160), "单行原文字", fontsize=14)
            obj2 = [o for o in _objects_of_kind(doc, overlays.OVERLAY_TEXT)
                    if o.text == "单行原文字"][0]
            assert overlays.replace_overlay_text(doc, obj2, "两行\n新文字", fit_width=True) is True
            after2 = [o for o in _objects_of_kind(doc, overlays.OVERLAY_TEXT)
                      if o.text == "两行\n新文字"][0]
            assert pymupdf.Rect(after2.rect).height == pytest.approx(60.0, abs=0.3)
        finally:
            doc.close()

    def test_replace_overlay_text_rejects_empty_nontext_and_non_overlay(self):
        doc, page = _new_doc()
        try:
            _make_overlay_text(page, (90, 100, 270, 160), "文字对象")
            _make_overlay_image(page, (300, 100, 420, 180))
            annotations.add_shape(page, "rect", (100, 300), (200, 360), width=1.5)
            text_obj = _objects_of_kind(doc, overlays.OVERLAY_TEXT)[0]
            image_obj = _objects_of_kind(doc, overlays.OVERLAY_IMAGE)[0]
            annot_obj = _objects_of_kind(doc, "rect")[0]
            streams_before = overlays.content_xrefs(page)
            pix_before = bytes(page.get_pixmap(dpi=72, alpha=False).samples)
            assert overlays.replace_overlay_text(doc, text_obj, "") is False
            assert overlays.replace_overlay_text(doc, text_obj, "   \n  ") is False
            assert overlays.replace_overlay_text(doc, image_obj, "覆盖图片") is False
            assert overlays.replace_overlay_text(doc, annot_obj, "覆盖批注") is False
            assert overlays.replace_overlay_text(doc, None, "无对象") is False
            assert overlays.content_xrefs(page) == streams_before
            assert bytes(page.get_pixmap(dpi=72, alpha=False).samples) == pix_before
            assert _objects_of_kind(doc, overlays.OVERLAY_TEXT)[0].text == "文字对象"
        finally:
            doc.close()


# ======================================================================
# 3. 多选：只缩放被拖动的目标
# ======================================================================
class TestMultiSelectCore:
    def test_resize_and_adopt_only_target_leave_other_objects_untouched(self):
        doc, page = _new_doc()
        try:
            page.insert_text((60, 100), "原有文字甲", fontname="china-s", fontsize=16)
            page.insert_text((60, 160), "原有文字乙", fontname="china-s", fontsize=16)
            page.draw_rect(pymupdf.Rect(60, 500, 200, 540), color=(0, 0, 0), width=1.5)
            _make_overlay_text(page, (90, 300, 270, 360), "新文字甲")
            _make_overlay_text(page, (320, 300, 500, 360), "新文字乙")

            # 1) 两个 overlay：只缩放第一个，第二个不动
            overlays_list = _objects_of_kind(doc, overlays.OVERLAY_TEXT)
            first = [o for o in overlays_list if o.text == "新文字甲"][0]
            second = [o for o in overlays_list if o.text == "新文字乙"][0]
            assert overlays.resize_object(doc, first, (90, 300, 350, 400)) is True
            fresh = _objects_of_kind(doc, overlays.OVERLAY_TEXT)
            assert _rect_close([o for o in fresh if o.text == "新文字甲"][0].rect,
                               (90, 300, 350, 400), 0.3)
            assert _rect_close([o for o in fresh if o.text == "新文字乙"][0].rect,
                               second.rect, 0.1)
            assert len(fresh) == 2

            # 2) 两个原有文字：adopt 只转第一个，第二个仍是原有对象且位置不变
            src_texts = [o for o in overlays.list_source_objects(doc, 0)
                         if o.source == overlays.SOURCE_TEXT]
            assert len(src_texts) == 2
            target = src_texts[0]
            other = src_texts[1]
            mapping = overlays.adopt_source_objects(doc, [target])
            assert set(mapping) == {target.key}
            new_overlay = mapping[target.key]
            assert new_overlay.source == overlays.SOURCE_OVERLAY
            assert _rect_close(new_overlay.rect, target.rect, 0.8)
            remaining = overlays.list_source_objects(doc, 0)
            remaining_texts = [o for o in remaining if o.source == overlays.SOURCE_TEXT]
            assert {o.key for o in remaining_texts} == {other.key}
            assert _rect_close(remaining_texts[0].rect, other.rect, 0.4)
            assert "原有文字甲" in mapping[target.key].text
            assert page.search_for("原有文字乙"), "未选中的原有文字不应消失"
            assert len(overlays.content_xrefs(page)) > 0
        finally:
            doc.close()


# ======================================================================
# GUI 基础辅助
# ======================================================================
def canvas_point(window, page_index: int, x_pt: float, y_pt: float) -> QPoint:
    canvas = window._page_view.canvas()
    rects = canvas.page_rects()
    assert page_index < len(rects), "页面尚未完成布局"
    rect = rects[page_index]
    zoom = window._page_view.zoom()
    return QPoint(int(round(rect.x() + x_pt * zoom)), int(round(rect.y() + y_pt * zoom)))


def _drain_events(rounds: int = 2, pause: float = 0.005) -> None:
    app = QApplication.instance()
    if app is None:
        return
    for _ in range(rounds):
        app.processEvents()
        time.sleep(pause)
    app.processEvents()


def press_point(canvas, point: QPoint, modifier=Qt.NoModifier) -> None:
    QTest.mousePress(canvas, Qt.LeftButton, modifier, point)
    QApplication.processEvents()


def move_point(canvas, point: QPoint) -> None:
    QTest.mouseMove(canvas, point)
    QApplication.processEvents()


def hover_point(canvas, point: QPoint) -> None:
    """悬停移动：直接投递无按键 MouseMove（离屏运行时 QTest.mouseMove 不产生移动事件）。"""
    event = QMouseEvent(
        QEvent.MouseMove, QPointF(point), QPointF(canvas.mapToGlobal(point)),
        Qt.NoButton, Qt.NoButton, Qt.NoModifier,
    )
    QApplication.sendEvent(canvas, event)
    QApplication.processEvents()


def release_point(canvas, point: QPoint, modifier=Qt.NoModifier) -> None:
    QTest.mouseRelease(canvas, Qt.LeftButton, modifier, point)
    QApplication.processEvents()


def click_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    canvas = window._page_view.canvas()
    point = canvas_point(window, page_index, x, y)
    press_point(canvas, point, modifier)
    release_point(canvas, point, modifier)


def drag_points(canvas, start: QPoint, end: QPoint, steps: int = 6) -> None:
    _drain_events()
    press_point(canvas, start)
    for i in range(1, steps + 1):
        move_point(canvas, QPoint(
            int(round(start.x() + (end.x() - start.x()) * i / steps)),
            int(round(start.y() + (end.y() - start.y()) * i / steps)),
        ))
    release_point(canvas, end)


def _drag_corner(window, obj: MovableObject, corner: str, dx: float, dy: float,
                 steps: int = 6) -> None:
    canvas = window._page_view.canvas()
    x0, y0, x1, y1 = (float(v) for v in obj.rect)
    cx, cy = {"nw": (x0, y0), "ne": (x1, y0), "se": (x1, y1), "sw": (x0, y1)}[corner]
    start = canvas_point(window, obj.page_index, cx, cy)
    end = canvas_point(window, obj.page_index, cx + dx, cy + dy)
    drag_points(canvas, start, end, steps=steps)


def key_click(widget, key, modifier=Qt.NoModifier) -> None:
    QTest.keyClick(widget, key, modifier)
    QApplication.processEvents()


def open_path(qapp, window, path: str) -> bool:
    ok = window.open_path(path)
    qapp.processEvents()
    return ok


def select_tool(window, qapp) -> None:
    window._set_tool("select")
    qapp.processEvents()


def insert_text_tool(window, hooks, qapp, x: float, y: float, text: str) -> None:
    hooks.text_input = text
    window._set_tool("text")
    qapp.processEvents()
    click_canvas(window, 0, x, y)
    qapp.processEvents()


def marks_of(window) -> list[tuple[int, tuple[float, float, float, float]]]:
    result = []
    for page_index, rect in window._page_view.canvas().selection_marks():
        result.append((page_index, (rect.x(), rect.y(), rect.right(), rect.bottom())))
    return result


def _orange_near(pixmap, cx: float, cy: float, radius: float = 10.0) -> bool:
    """高 DPI 截图中，给定逻辑坐标附近是否存在橙色（#FF8C00 系）像素。"""
    dpr = float(pixmap.devicePixelRatio() or 1.0)
    image = pixmap.toImage().convertToFormat(QImage.Format_RGB888)
    raw = bytes(image.constBits())
    stride = image.bytesPerLine()
    width, height = image.width(), image.height()
    px, py, rad = int(round(cx * dpr)), int(round(cy * dpr)), int(round(radius * dpr))
    for y in range(max(0, py - rad), min(height, py + rad + 1)):
        base = y * stride
        for x in range(max(0, px - rad), min(width, px + rad + 1)):
            i = base + x * 3
            r, g, b = raw[i], raw[i + 1], raw[i + 2]
            if r >= 195 and g <= 175 and b <= 150 and r - g >= 55:
                return True
    return False


# ======================================================================
# 4. 交互（GUI）
# ======================================================================
class TestSelectionInteractionGui:
    def test_set_selection_marks_accepts_three_tuple_two_tuple_and_skips_invalid(self, qapp, window):
        canvas = window._page_view.canvas()
        key = ("overlay", 0, "key1")
        canvas.set_selection_marks([(0, (10, 20, 110, 80), key), ("bad",), (0, None)])
        marks = canvas.selection_marks()
        assert len(marks) == 1
        page_index, rect = marks[0]
        assert page_index == 0
        assert rect.x() == pytest.approx(10) and rect.y() == pytest.approx(20)
        assert rect.width() == pytest.approx(100) and rect.height() == pytest.approx(60)
        assert canvas.selection_keys() == [key]
        # 旧式二元组仍可用（key 为 None）
        canvas.set_selection_marks([(0, (1, 2, 31, 42))])
        marks2 = window._page_view.selection_marks()
        assert len(marks2) == 1 and marks2[0][1].width() == pytest.approx(30)
        assert canvas.selection_keys() == [None]
        canvas.set_selection_marks([])
        assert canvas.selection_marks() == [] and canvas.selection_keys() == []
        assert window._page_view.hover_state()["kind"] == "none"

    def test_single_selection_status_orange_border_and_corner_handles_pixels(
        self, qapp, window, workdir
    ):
        assert open_path(qapp, window, _make_overlay_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 130)
        assert len(window._selected_objects) == 1
        obj = window._selected_objects[0]
        assert obj.kind == overlays.OVERLAY_TEXT
        status = window._status_label.text()
        assert "已选中：文字：可编辑文字" in status
        assert "拖角缩放" in status and "WASD/方向键微调" in status and "Delete 删除" in status
        marks = marks_of(window)
        assert len(marks) == 1 and _rect_close(marks[0][1], obj.rect, 0.5)
        assert window._page_view.canvas().selection_keys() == [obj.key]
        assert window.document.is_dirty is False

        canvas = window._page_view.canvas()
        qapp.processEvents()
        pr = canvas.page_rects()[0]
        zoom = window._page_view.zoom()
        x0, y0, x1, y1 = (float(v) for v in obj.rect)
        cx0, cy0 = pr.x() + x0 * zoom, pr.y() + y0 * zoom
        cx1, cy1 = pr.x() + x1 * zoom, pr.y() + y1 * zoom
        pad = 14
        region = QRect(int(cx0) - pad, int(cy0) - pad,
                       int(cx1 - cx0) + 2 * pad, int(cy1 - cy0) + 2 * pad)
        pix = canvas.grab(region)
        for corner, (px, py) in {
            "nw": (cx0, cy0), "ne": (cx1, cy0), "se": (cx1, cy1), "sw": (cx0, cy1),
        }.items():
            assert _orange_near(pix, px - region.x(), py - region.y(), radius=10.0), \
                f"{corner} 角未画出手柄/橙框"
        # 四边中点附近也应有橙框
        assert _orange_near(pix, (cx0 + cx1) / 2 - region.x(), cy0 - region.y(), radius=4.0)
        assert _orange_near(pix, (cx0 + cx1) / 2 - region.x(), cy1 - region.y(), radius=4.0)

    def test_hover_priority_handle_over_object_over_blank_and_cursor_shapes(
        self, qapp, window, workdir
    ):
        assert open_path(qapp, window, _make_overlay_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 130)
        obj = window._selected_objects[0]
        assert obj.kind == overlays.OVERLAY_TEXT
        canvas = window._page_view.canvas()
        x0, y0, x1, y1 = (float(v) for v in obj.rect)

        # 1) 选中对象的四角手柄：悬停优先手柄，光标区分对角方向
        for corner, (px, py), shape in (
            ("nw", (x0, y0), Qt.SizeFDiagCursor),
            ("se", (x1, y1), Qt.SizeFDiagCursor),
            ("ne", (x1, y0), Qt.SizeBDiagCursor),
            ("sw", (x0, y1), Qt.SizeBDiagCursor),
        ):
            hover_point(canvas, canvas_point(window, 0, px, py))
            state = canvas.hover_state()
            assert state == {"kind": "handle", "page": 0, "key": obj.key, "corner": corner}
            assert window._page_view.hover_state()["kind"] == "handle"
            assert canvas.cursor().shape() == shape, f"{corner} 光标形状不对"

        # 2) 对象内部（非手柄）：对象悬停 + 移动光标
        hover_point(canvas, canvas_point(window, 0, (x0 + x1) / 2, (y0 + y1) / 2))
        state = window._page_view.hover_state()
        assert state["kind"] == "object" and state["key"] == obj.key and state["corner"] == ""
        assert canvas.cursor().shape() == Qt.SizeAllCursor

        # 3) 空白处：默认箭头
        hover_point(canvas, canvas_point(window, 0, 520, 600))
        state = canvas.hover_state()
        assert state["kind"] == "none" and state["key"] is None
        assert canvas.cursor().shape() == Qt.ArrowCursor

        # 4) 未选中对象上悬停同样给出移动光标，但不改变选区/文档
        key_click(canvas, Qt.Key_Escape)
        assert window._selected_objects == []
        hover_point(canvas, canvas_point(window, 0, 360, 140))  # 图片中心
        state = canvas.hover_state()
        assert state["kind"] == "object" and state["key"][0] == overlays.SOURCE_OVERLAY
        assert canvas.cursor().shape() == Qt.SizeAllCursor
        assert window.document.is_dirty is False
        hover_point(canvas, canvas_point(window, 0, 520, 600))
        assert canvas.hover_state()["kind"] == "none"
        assert canvas.cursor().shape() == Qt.ArrowCursor

    def test_resize_se_and_nw_corners_anchor_opposite_corner_single_undo_each(
        self, qapp, window, workdir
    ):
        assert open_path(qapp, window, _make_overlay_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 130)
        obj = window._selected_objects[0]
        original = tuple(float(v) for v in obj.rect)
        assert _rect_close(original, (90, 100, 270, 160), 0.6)
        canvas = window._page_view.canvas()
        bytes_before = bytes(window.document.render_page(0, 1.0).samples)

        # 1) 拖右下角 +50/+30：左上角固定，一次手势一步撤销
        _drag_corner(window, obj, "se", 50, 30, steps=6)
        assert window.document.undo_depth == 1, "一次缩放只应产生一步撤销"
        assert window.document.is_dirty is True
        assert "已缩放对象（Ctrl+Z 可撤销）" in window._status_label.text()
        after = window._selected_objects[0]
        assert len(window._selected_objects) == 1 and after.key == obj.key
        assert _rect_close(after.rect, (90, 100, 320, 190), 1.8), \
            f"se 缩放结果不对：{after.rect}"
        assert after.rect[0] == pytest.approx(original[0], abs=0.8)
        assert after.rect[1] == pytest.approx(original[1], abs=0.8)
        assert marks_of(window)[0][1] == pytest.approx(tuple(after.rect), abs=0.5)

        # 2) 拖左上角 -30/-20：右下角固定
        _drag_corner(window, after, "nw", -30, -20, steps=6)
        assert window.document.undo_depth == 2
        after2 = window._selected_objects[0]
        assert _rect_close(after2.rect, (60, 80, 320, 190), 2.2), \
            f"nw 缩放结果不对：{after2.rect}"
        assert after2.rect[2] == pytest.approx(after.rect[2], abs=0.8)
        assert after2.rect[3] == pytest.approx(after.rect[3], abs=0.8)

        # 3) 两次撤销：回到最初矩形与原始渲染字节
        window.act_undo.trigger()
        qapp.processEvents()
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 0
        assert bytes(window.document.render_page(0, 1.0).samples) == bytes_before
        one = [o for o in overlays.list_movable_objects(window.document.doc, 0)
               if o.kind == overlays.OVERLAY_TEXT][0]
        assert _rect_close(one.rect, original, 0.5)
        assert canvas.selection_marks(), "撤销后选区应仍跟随最新对象"
        assert window.document.is_dirty is False

    def test_resize_image_aspect_by_default_and_free_with_shift(self, qapp, window, workdir):
        assert open_path(qapp, window, _make_overlay_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 360, 140)  # 图片中心
        assert len(window._selected_objects) == 1
        image = window._selected_objects[0]
        assert image.kind == overlays.OVERLAY_IMAGE
        original = tuple(float(v) for v in image.rect)
        assert _rect_close(original, (300, 100, 420, 180), 0.6)
        ratio = (original[2] - original[0]) / (original[3] - original[1])

        # 默认等比：右下 +60/+10 → 以相对更大的横向为准放大 1.5 倍（180x120）
        _drag_corner(window, image, "se", 60, 10, steps=6)
        assert window.document.undo_depth == 1
        resized = window._selected_objects[0]
        r = tuple(float(v) for v in resized.rect)
        assert (r[2] - r[0]) == pytest.approx(180.0, abs=4.0)
        assert (r[3] - r[1]) == pytest.approx(120.0, abs=4.0)
        assert (r[2] - r[0]) / (r[3] - r[1]) == pytest.approx(ratio, rel=0.03)
        assert r[0] == pytest.approx(original[0], abs=1.0)
        assert r[1] == pytest.approx(original[1], abs=1.0)

        # 撤销后按住 Shift 拖同一角：图片改为自由缩放（不等比）
        window.act_undo.trigger()
        qapp.processEvents()
        image2 = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                  if o.kind == overlays.OVERLAY_IMAGE][0]
        assert _rect_close(image2.rect, original, 0.5)
        select_tool(window, qapp)
        click_canvas(window, 0, 360, 140)
        canvas = window._page_view.canvas()
        selected = window._selected_objects[0]
        QTest.keyPress(canvas, Qt.Key_Shift)
        QApplication.processEvents()
        _drag_corner(window, selected, "se", 60, 10, steps=6)
        QTest.keyRelease(canvas, Qt.Key_Shift)
        QApplication.processEvents()
        # 撤销后撤销栈为空，再做一次新编辑 → 深度为 1
        assert window.document.undo_depth == 1
        free = window._selected_objects[0]
        fr = tuple(float(v) for v in free.rect)
        assert (fr[2] - fr[0]) == pytest.approx(180.0, abs=4.0)
        assert (fr[3] - fr[1]) == pytest.approx(90.0, abs=4.0)
        assert (fr[2] - fr[0]) / (fr[3] - fr[1]) != pytest.approx(ratio, rel=0.05)

    def test_drag_corner_back_to_start_no_undo_step_and_not_dirty(self, qapp, window, workdir):
        assert open_path(qapp, window, _make_overlay_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 130)
        obj = window._selected_objects[0]
        original = tuple(float(v) for v in obj.rect)
        canvas = window._page_view.canvas()
        bytes_before = bytes(window.document.render_page(0, 1.0).samples)
        x0, y0, x1, y1 = original
        start = canvas_point(window, 0, x1, y1)
        out = canvas_point(window, 0, x1 + 60, y1 + 40)
        _drain_events()
        press_point(canvas, start)
        for i in range(1, 5):
            move_point(canvas, QPoint(int(start.x() + (out.x() - start.x()) * i / 4),
                                      int(start.y() + (out.y() - start.y()) * i / 4)))
        # 拖出后再沿原路回到起点像素
        for i in range(3, -1, -1):
            move_point(canvas, QPoint(int(start.x() + (out.x() - start.x()) * i / 4),
                                      int(start.y() + (out.y() - start.y()) * i / 4)))
        release_point(canvas, start)

        assert window.document.is_dirty is False, "拖回起始尺寸不应让文档变脏"
        assert window.document.undo_depth == 0, "拖回起始尺寸不应产生撤销步"
        assert bytes(window.document.render_page(0, 1.0).samples) == bytes_before
        one = [o for o in overlays.list_movable_objects(window.document.doc, 0)
               if o.kind == overlays.OVERLAY_TEXT][0]
        assert _rect_close(one.rect, original, 0.4)
        assert len(window._selected_objects) == 1
        assert _rect_close(window._selected_objects[0].rect, original, 0.4)
        assert "对象尺寸未改变" in window._status_label.text()

    def test_drag_corner_below_min_step_does_nothing(self, qapp, window, workdir):
        assert open_path(qapp, window, _make_overlay_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 130)
        obj = window._selected_objects[0]
        original = tuple(float(v) for v in obj.rect)
        canvas = window._page_view.canvas()
        bytes_before = bytes(window.document.render_page(0, 1.0).samples)
        start = canvas_point(window, 0, original[2], original[3])
        _drain_events()
        press_point(canvas, start)
        move_point(canvas, QPoint(start.x() + 2, start.y() + 2))  # 小于 SELECT_MIN_STEP=3
        release_point(canvas, QPoint(start.x() + 2, start.y() + 2))
        assert window.document.undo_depth == 0
        assert window.document.is_dirty is False
        assert bytes(window.document.render_page(0, 1.0).samples) == bytes_before
        assert _rect_close(window._selected_objects[0].rect, original, 0.3)
        assert window._selected_objects[0].key == obj.key

    def test_esc_cancels_resize_restores_rect_bytes_and_selection(self, qapp, window, workdir):
        assert open_path(qapp, window, _make_overlay_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 130)
        obj = window._selected_objects[0]
        original = tuple(float(v) for v in obj.rect)
        canvas = window._page_view.canvas()
        bytes_before = bytes(window.document.render_page(0, 1.0).samples)
        start = canvas_point(window, 0, original[2], original[3])
        end = canvas_point(window, 0, original[2] + 50, original[3] + 30)
        _drain_events()
        press_point(canvas, start)
        for i in range(1, 5):
            move_point(canvas, QPoint(int(start.x() + (end.x() - start.x()) * i / 4),
                                      int(start.y() + (end.y() - start.y()) * i / 4)))
        key_click(canvas, Qt.Key_Escape)
        release_point(canvas, end)

        assert "已取消缩放，对象恢复原尺寸" in window._status_label.text()
        assert window.document.undo_depth == 0
        assert window.document.is_dirty is False
        assert bytes(window.document.render_page(0, 1.0).samples) == bytes_before
        one = [o for o in overlays.list_movable_objects(window.document.doc, 0)
               if o.kind == overlays.OVERLAY_TEXT][0]
        assert _rect_close(one.rect, original, 0.4)
        assert len(window._selected_objects) == 1
        assert _rect_close(window._selected_objects[0].rect, original, 0.4)
        assert len(marks_of(window)) == 1

    def test_switching_tool_during_resize_aborts_without_undo(self, qapp, window, workdir):
        assert open_path(qapp, window, _make_overlay_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 130)
        obj = window._selected_objects[0]
        original = tuple(float(v) for v in obj.rect)
        canvas = window._page_view.canvas()
        bytes_before = bytes(window.document.render_page(0, 1.0).samples)
        start = canvas_point(window, 0, original[2], original[3])
        end = canvas_point(window, 0, original[2] + 50, original[3] + 30)
        _drain_events()
        press_point(canvas, start)
        for i in range(1, 5):
            move_point(canvas, QPoint(int(start.x() + (end.x() - start.x()) * i / 4),
                                      int(start.y() + (end.y() - start.y()) * i / 4)))
        assert window._live_resize_active is True
        window._set_tool("highlight")
        qapp.processEvents()
        release_point(canvas, end)

        assert window._live_resize_active is False
        assert window.document.undo_depth == 0
        assert window.document.is_dirty is False
        assert bytes(window.document.render_page(0, 1.0).samples) == bytes_before
        one = [o for o in overlays.list_movable_objects(window.document.doc, 0)
               if o.kind == overlays.OVERLAY_TEXT][0]
        assert _rect_close(one.rect, original, 0.4)

    def test_double_click_overlay_text_opens_dialog_replaces_text_and_undo(
        self, qapp, window, hooks, workdir
    ):
        assert open_path(qapp, window, _make_overlay_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 130)
        obj = window._selected_objects[0]
        assert obj.text == "可编辑文字"
        original_rect = tuple(float(v) for v in obj.rect)
        bytes_before = bytes(window.document.render_page(0, 1.0).samples)

        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "修改后的新文字"}
        canvas = window._page_view.canvas()
        QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier,
                          canvas_point(window, 0, 180, 130))
        qapp.processEvents()

        assert hooks.edit_text_calls, "双击 overlay 文字应打开改文字对话框"
        call = hooks.edit_text_calls[0]
        assert call["old_text"] == "可编辑文字"
        assert call["page_no"] == 1
        assert call["font_label"] == "微软雅黑"
        assert float(call["fontsize"]) == pytest.approx(14.0)
        assert window.document.undo_depth == 1
        assert window.document.is_dirty is True
        assert "已修改文字对象（Ctrl+Z 可撤销）" in window._status_label.text()
        after = _objects_of_kind(window.document.doc, overlays.OVERLAY_TEXT)
        assert len(after) == 1 and after[0].text == "修改后的新文字"
        assert after[0].key == obj.key, "改字应保留对象 id / 选中"
        assert _rect_close(after[0].rect, original_rect, 0.5)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].text == "修改后的新文字"
        page = window.document.doc[0]
        text = page.get_text()
        assert "修改后的新文字" in text and "可编辑文字" not in text
        # 图片、批注、原有图形不受影响
        assert len(_objects_of_kind(window.document.doc, overlays.OVERLAY_IMAGE)) == 1
        assert len(_objects_of_kind(window.document.doc, "highlight")) == 1
        assert page.get_image_info(xrefs=True)

        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 0 and window.document.is_dirty is False
        assert bytes(window.document.render_page(0, 1.0).samples) == bytes_before
        restored = _objects_of_kind(window.document.doc, overlays.OVERLAY_TEXT)[0]
        assert restored.text == "可编辑文字"

    def test_double_click_overlay_text_unchanged_empty_or_cancelled_clean(
        self, qapp, window, hooks, workdir
    ):
        assert open_path(qapp, window, _make_overlay_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 130)
        canvas = window._page_view.canvas()
        point = canvas_point(window, 0, 180, 130)

        # 1) 未修改：提示文字未修改，不产生撤销
        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "可编辑文字"}
        QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier, point)
        qapp.processEvents()
        assert hooks.edit_text_calls
        assert "文字未修改" in window._status_label.text()
        assert window.document.undo_depth == 0 and window.document.is_dirty is False

        # 2) 空文字：警告，不修改文档
        hooks.warns.clear()
        hooks.edit_text_options = {"text": "   "}
        QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier, point)
        qapp.processEvents()
        assert any(title == "编辑文字" and "不能为空" in text for title, text in hooks.warns)
        assert window.document.undo_depth == 0 and window.document.is_dirty is False
        assert _objects_of_kind(window.document.doc, overlays.OVERLAY_TEXT)[0].text == "可编辑文字"

        # 3) 取消对话框：无任何改动
        hooks.edit_text_options = None
        QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier, point)
        qapp.processEvents()
        assert window.document.undo_depth == 0 and window.document.is_dirty is False
        assert _objects_of_kind(window.document.doc, overlays.OVERLAY_TEXT)[0].text == "可编辑文字"

    def test_double_click_image_annot_or_source_shape_does_not_open_edit_dialog(
        self, qapp, window, hooks, workdir
    ):
        assert open_path(qapp, window, _make_overlay_pdf(workdir))
        select_tool(window, qapp)
        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "不应该被写入"}
        canvas = window._page_view.canvas()
        for x, y in ((360, 140), (360, 280), (130, 300)):
            QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier,
                              canvas_point(window, 0, x, y))
            qapp.processEvents()
        assert hooks.edit_text_calls == [], "双击图片 / 批注 / 图形不应触发改文字"
        assert window.document.undo_depth == 0
        assert window.document.is_dirty is False
        assert _objects_of_kind(window.document.doc, overlays.OVERLAY_TEXT)[0].text == "可编辑文字"


# ======================================================================
# 5. WASD / 方向键与滚动条（GUI）
# ======================================================================
def _prepare_nudge_window(qapp, window, hooks) -> MovableObject:
    assert open_path(qapp, window, SAMPLE_ZH)
    insert_text_tool(window, hooks, qapp, 90, 620, "微调文字")
    select_tool(window, qapp)
    click_canvas(window, 0, 180, 650)
    assert len(window._selected_objects) == 1
    return window._selected_objects[0]


class TestNudgeAndScrollGui:
    def test_wasd_and_arrow_keys_move_1pt_each_direction(self, qapp, window, hooks):
        obj = _prepare_nudge_window(qapp, window, hooks)
        canvas = window._page_view.canvas()
        rect = tuple(float(v) for v in obj.rect)
        assert _rect_close(rect, (90, 620, 270, 680), 1.0)
        depth = window.document.undo_depth
        keys = [
            ("W", Qt.Key_W, (0.0, -1.0)), ("A", Qt.Key_A, (-1.0, 0.0)),
            ("S", Qt.Key_S, (0.0, 1.0)), ("D", Qt.Key_D, (1.0, 0.0)),
            ("Left", Qt.Key_Left, (-1.0, 0.0)), ("Up", Qt.Key_Up, (0.0, -1.0)),
            ("Right", Qt.Key_Right, (1.0, 0.0)), ("Down", Qt.Key_Down, (0.0, 1.0)),
        ]
        for index, (name, key, (dx, dy)) in enumerate(keys):
            before = tuple(float(v) for v in window._selected_objects[0].rect)
            key_click(canvas, key)
            after = tuple(float(v) for v in window._selected_objects[0].rect)
            assert after == pytest.approx(
                (before[0] + dx, before[1] + dy, before[2] + dx, before[3] + dy), abs=0.15
            ), f"{name} 微调位移不对：{after} vs {before}"
            assert window.document.undo_depth == depth + index + 1
        assert len(window._selected_objects) == 1
        assert window.document.is_dirty is True

    def test_shift_plus_wasd_or_arrows_move_10pt(self, qapp, window, hooks):
        _prepare_nudge_window(qapp, window, hooks)
        canvas = window._page_view.canvas()
        depth = window.document.undo_depth
        keys = [
            (Qt.Key_D, 1.0, 0.0), (Qt.Key_A, -1.0, 0.0),
            (Qt.Key_S, 0.0, 1.0), (Qt.Key_W, 0.0, -1.0),
            (Qt.Key_Right, 1.0, 0.0), (Qt.Key_Up, 0.0, -1.0),
        ]
        for index, (key, ux, uy) in enumerate(keys):
            before = tuple(float(v) for v in window._selected_objects[0].rect)
            key_click(canvas, key, Qt.ShiftModifier)
            after = tuple(float(v) for v in window._selected_objects[0].rect)
            assert after == pytest.approx(
                (before[0] + ux * 10, before[1] + uy * 10,
                 before[2] + ux * 10, before[3] + uy * 10), abs=0.2
            ), f"Shift+{key} 应移动 10pt：{after} vs {before}"
            assert window.document.undo_depth == depth + index + 1

    @pytest.mark.parametrize("target_name", ["canvas", "page_view", "window"])
    def test_nudge_is_intercepted_for_each_focus_widget_and_page_does_not_scroll(
        self, qapp, window, hooks, target_name
    ):
        _prepare_nudge_window(qapp, window, hooks)
        canvas = window._page_view.canvas()
        bar = window._page_view.verticalScrollBar()
        assert bar.maximum() > 10, "样例页应可滚动，才能验证不滚动"
        bar.setValue(min(30, bar.maximum()))
        qapp.processEvents()
        scroll_before = bar.value()
        target = {"canvas": canvas, "page_view": window._page_view, "window": window}[target_name]
        for key, ux, uy in (
            (Qt.Key_D, 1.0, 0.0), (Qt.Key_Right, 1.0, 0.0),
            (Qt.Key_S, 0.0, 1.0), (Qt.Key_Down, 0.0, 1.0),
            (Qt.Key_A, -1.0, 0.0), (Qt.Key_W, 0.0, -1.0),
        ):
            before = tuple(float(v) for v in window._selected_objects[0].rect)
            key_click(target, key)
            after = tuple(float(v) for v in window._selected_objects[0].rect)
            assert after == pytest.approx(
                (before[0] + ux, before[1] + uy, before[2] + ux, before[3] + uy), abs=0.2
            ), f"焦点 {target_name} 下 {key} 未微调"
            assert bar.value() == scroll_before, f"焦点 {target_name} 下页面发生了滚动"

    def test_without_selection_arrow_key_still_scrolls_page(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        select_tool(window, qapp)
        assert window._selected_objects == []
        bar = window._page_view.verticalScrollBar()
        assert bar.maximum() > 10
        bar.setValue(0)
        qapp.processEvents()
        assert bar.value() == 0
        key_click(window._page_view, Qt.Key_Down)
        assert bar.value() > 0, "无选区时方向键应正常滚动页面"
        moved = bar.value()
        key_click(window._page_view, Qt.Key_Up)
        assert bar.value() < moved, "无选区时上方向键应滚回"

    def test_delete_and_backspace_delete_selected_object(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text_tool(window, hooks, qapp, 90, 620, "待删除文字")
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 650)
        canvas = window._page_view.canvas()
        assert len(window._selected_objects) == 1
        key_click(canvas, Qt.Key_Backspace)
        assert "已删除 1 个对象" in window._status_label.text()
        assert window._selected_objects == []
        assert _objects_of_kind(window.document.doc, overlays.OVERLAY_TEXT) == []
        assert window.document.undo_depth == 2  # 插入 + 删除

        window.act_undo.trigger()
        qapp.processEvents()
        assert len(_objects_of_kind(window.document.doc, overlays.OVERLAY_TEXT)) == 1
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 650)
        assert len(window._selected_objects) == 1
        key_click(canvas, Qt.Key_Delete)
        assert _objects_of_kind(window.document.doc, overlays.OVERLAY_TEXT) == []
        assert window.document.undo_depth == 2


# ======================================================================
# 6. 原有矢量图形（核心层 + GUI）
# ======================================================================
class TestOriginalShapesCore:
    def test_sample_zh_shape_groups_labels_bboxes_ident(self):
        doc = pymupdf.open(SAMPLE_ZH)
        try:
            shapes = _source_shapes(doc, 0)
            assert [o.label for o in shapes] == [
                "原有图形：矩形", "原有图形：表格", "原有图形：线条",
            ]
            assert _rect_close(shapes[0].rect, (0, 0, 595.3, 64.0), 0.6)
            assert _rect_close(shapes[1].rect, (36, 350, 560, 500), 0.6)
            assert _rect_close(shapes[2].rect, (36, 780, 560, 780), 0.6)
            for shape in shapes:
                assert shape.source == overlays.SOURCE_SHAPE
                assert shape.kind == overlays.OVERLAY_SHAPE
                assert shape.xref == 0 and shape.page_index == 0
                assert re.fullmatch(r"s:\d+\.\d:\d+\.\d:\d+", shape.ident), shape.ident
                assert shape.key == (overlays.SOURCE_SHAPE, 0, shape.ident)
            # 表格组：1 个外框 + 4 条内部横线合并成一个对象
            groups = overlays._page_shape_groups(doc[0])
            table = [g for g in groups if _rect_close(g[0], (36, 350, 560, 500), 0.6)]
            assert len(table) == 1 and len(table[0][1]) == 5
            # 重复扫描 ident 稳定
            again = _source_shapes(doc, 0)
            assert [o.key for o in again] == [o.key for o in shapes]
            # 原有文字 / 图片逻辑不受影响（形状追加在最后）
            src = overlays.list_source_objects(doc, 0)
            assert src[:len(src) - 3] and all(
                o.source in (overlays.SOURCE_TEXT, overlays.SOURCE_IMAGE)
                for o in src[:len(src) - 3]
            )
        finally:
            doc.close()

    def test_shape_grouping_merges_touching_splits_distant_and_keeps_zero_height_line(self):
        doc, page = _new_doc()
        try:
            page.draw_rect(pymupdf.Rect(50, 50, 100, 90), color=(0, 0, 0), width=1.0)
            page.draw_rect(pymupdf.Rect(100.5, 50, 150, 90), color=(0, 0, 0), width=1.0)
            page.draw_rect(pymupdf.Rect(160, 50, 200, 90), color=(0, 0, 0), width=1.0)
            page.draw_line((50, 130), (200, 130), color=(0, 0, 0), width=0.8)
            groups = overlays._page_shape_groups(page)
            assert len(groups) == 3
            merged_box, merged_drawings = groups[0]
            assert _rect_close(merged_box, (50, 50, 150, 90), 0.2)
            assert len(merged_drawings) == 2
            shapes = _source_shapes(doc)
            assert [o.label for o in shapes] == [
                "原有图形：矩形组合", "原有图形：矩形", "原有图形：线条",
            ]
            line = shapes[2]
            assert line.rect[1] == pytest.approx(line.rect[3], abs=0.01), "零高线段应保持"
            # 框选：零高线段也能被区间重叠命中；不相交的带不包含它
            band_hit = overlays.objects_in_rect(shapes, (40, 100, 500, 130))
            assert {o.key for o in band_hit} == {line.key}
            band_miss = overlays.objects_in_rect(shapes, (40, 100, 500, 129.5))
            assert band_miss == []
        finally:
            doc.close()

    def test_overlay_and_annotation_covered_groups_are_excluded(self, workdir):
        # 1) 被本软件 overlay 覆盖 ≥0.6 的图形组不重复列出
        doc = pymupdf.open(_make_round6_pdf(workdir))
        try:
            assert [o.label for o in _source_shapes(doc)] == [
                "原有图形：矩形", "原有图形：表格", "原有图形：线条",
            ]
            _make_overlay_text(doc[0], (58, 498, 202, 542), "覆盖", fontsize=10)
            shapes_after = _source_shapes(doc)
            assert [o.label for o in shapes_after] == ["原有图形：表格", "原有图形：线条"], \
                "被 overlay 覆盖的矩形组不应再列为原有图形"
            groups_before = overlays._page_shape_groups(doc[0])
            assert len(groups_before) == 3
            # 2) 批注外观不混入原有图形（也不作为独立分组列出）
            assert annotations.add_highlight(doc[0], [pymupdf.Rect(70, 610, 180, 630)], content="")
            shapes_with_annot = _source_shapes(doc)
            assert [o.label for o in shapes_with_annot] == ["原有图形：表格", "原有图形：线条"]
            groups_after = overlays._page_shape_groups(doc[0])
            assert len(groups_after) == len(groups_before) == 3, "批注外观不应产生新的图形分组"
            table_group = [g for g in groups_after
                           if _rect_close(g[0], (60, 600, 400, 700), 1.0)]
            assert len(table_group) == 1 and len(table_group[0][1]) == 3, \
                "批注外观不应被并进表格组（表格仍是外框 + 2 条横线）"
        finally:
            doc.close()
        # 3) 预置保存文档：高亮批注的外观不会多出一个“原有图形”
        doc2 = pymupdf.open(_make_overlay_pdf(workdir))
        try:
            shapes = _source_shapes(doc2)
            assert [o.label for o in shapes] == ["原有图形：矩形"]
            assert _rect_close(shapes[0].rect, (60, 300, 200, 360), 0.5)
            assert len(_objects_of_kind(doc2, "highlight")) == 1
        finally:
            doc2.close()

    def test_hit_test_priority_overlay_over_original_and_smallest_area(self):
        shape = _make_obj("shape", (50, 50, 300, 300), source=overlays.SOURCE_SHAPE,
                          key=("s", 0, "shape"))
        text = _make_obj("text", (80, 80, 180, 100), source=overlays.SOURCE_TEXT,
                         key=("t", 0, "text"))
        overlay = _make_obj("text", (90, 85, 170, 99), key=("o", 0, "overlay"))
        # 叠放：overlay 优先于原有对象
        assert overlays.hit_test([shape, text, overlay], (120, 92)) is overlay
        # 无 overlay 时：原有对象中取面积最小者（文字行优先于大矩形图形）
        assert overlays.hit_test([shape, text], (120, 92)) is text
        # 点只落在图形内：命中图形；空白不命中
        assert overlays.hit_test([shape, text], (250, 250)) is shape
        assert overlays.hit_test([shape, text], (550, 550)) is None
        # 隐藏对象不参与命中
        hidden_overlay = _make_obj("text", (90, 85, 170, 99), key=("o", 0, "hidden"),
                                   hidden=True)
        assert overlays.hit_test([shape, text, hidden_overlay], (120, 92)) is text

    def test_move_source_shape_removes_original_creates_overlay_and_keeps_table_text(self):
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595, height=842)
            page.draw_rect(pymupdf.Rect(60, 500, 200, 540), color=(0.8, 0.1, 0.1),
                           fill=(0.95, 0.85, 0.85), width=1.5)
            page.draw_rect(pymupdf.Rect(60, 600, 400, 700), color=(0.1, 0.1, 0.1), width=1.2)
            page.insert_text((80, 628), "表格内文字", fontname="china-s", fontsize=10)
            shape = [o for o in _source_shapes(doc) if "矩形" in o.label][0]
            assert overlays.move_objects(doc, [shape], 30, 40) == 1
            overlay = overlays.list_movable_objects(doc, 0)[0]
            assert overlay.kind == overlays.OVERLAY_SHAPE
            assert overlay.source == overlays.SOURCE_OVERLAY
            assert _rect_close(overlay.rect, (90, 540, 230, 580), 0.4)
            info, _ = overlays.split_stream(doc.xref_stream(overlay.xref))
            assert info["kind"] == overlays.OVERLAY_SHAPE
            assert "shape" in info and len(info["shape"]["drawings"]) == 1
            item = info["shape"]["drawings"][0]["items"][0]
            assert item[0] == "re" and all(0.0 <= float(v) <= 1.0 for v in item[1:5])
            # 旧位置图形已被移除、新位置有绘制；原图形组不再作为原有图形列出
            drawings = page.get_drawings()
            assert not any(_rect_close(d["rect"], (60, 500, 200, 540), 1.0) for d in drawings)
            assert any(_rect_close(d["rect"], (90, 540, 230, 580), 1.0) for d in drawings)
            remaining_shapes = _source_shapes(doc)
            assert all(not _rect_close(o.rect, (60, 500, 200, 540), 1.0)
                       for o in remaining_shapes)
            assert len(remaining_shapes) == 1
            assert _rect_close(remaining_shapes[0].rect, (60, 600, 400, 700), 0.5)
            assert _nonwhite(page, (90, 540, 230, 580)) > 100
            # 其它原有图形与表格内文字不受影响
            assert page.search_for("表格内文字"), "移动图形不应删除表格内文字"
            assert any(_rect_close(d["rect"], (60, 600, 400, 700), 1.0) for d in drawings)
        finally:
            doc.close()

    def test_delete_source_shape_removes_only_target_group_and_undo_restores(self, workdir):
        path = _make_round6_pdf(workdir)
        doc = PdfDocument()
        doc.open(path)
        try:
            before_bytes = doc.to_bytes()
            shapes = _source_shapes(doc.doc)
            assert len(shapes) == 3
            table = shapes[1]
            assert "表格" in table.label
            with doc.edit() as d:
                assert overlays.delete_objects(d, [table]) == 1
            page = doc.doc[0]
            assert _source_shapes(doc.doc)[0].key == shapes[0].key
            assert len(_source_shapes(doc.doc)) == 2
            assert not any(_rect_close(d["rect"], (60, 600, 400, 700), 1.0)
                           for d in page.get_drawings()), "表格图形应被移除"
            assert page.search_for("表格内文字"), "表格内文字不随图形删除"
            assert page.search_for("原有文字一"), "其它原有内容不受影响"
            assert page.get_image_info(xrefs=True), "原有图片不受影响"
            # 一次撤销回到删除前（字节完全一致、图形组恢复、ident 稳定）
            assert doc.undo() is True
            assert doc.to_bytes() == before_bytes
            restored = _source_shapes(doc.doc)
            assert [o.key for o in restored] == [o.key for o in shapes]
        finally:
            doc.close()

    def test_adopt_shapes_in_place_render_identical_and_undo(self, workdir):
        path = _make_round6_pdf(workdir)
        doc = PdfDocument()
        doc.open(path)
        try:
            before_pix = bytes(doc.render_page(0, 1.0).samples)
            before_bytes = doc.to_bytes()
            shapes = _source_shapes(doc.doc)
            with doc.edit() as d:
                mapping = overlays.adopt_source_objects(d, shapes)
            assert set(mapping) == {o.key for o in shapes}
            assert doc.undo_depth == 1
            overlays_after = [o for o in overlays.list_movable_objects(doc.doc, 0)
                              if o.kind == overlays.OVERLAY_SHAPE]
            assert len(overlays_after) == 3
            assert all(o.source == overlays.SOURCE_OVERLAY for o in overlays_after)
            assert _source_shapes(doc.doc) == []
            for old, new in zip(shapes, mapping.values()):
                assert _rect_close(new.rect, old.rect, 0.8)
                info, _ = overlays.split_stream(doc.doc.xref_stream(new.xref))
                assert "shape" in info and info["shape"]["drawings"]
            after_pix = bytes(doc.render_page(0, 1.0).samples)
            assert _pixel_mad(before_pix, after_pix) <= 0.05, \
                "转换图形后渲染应逐像素基本一致（不得多出描边 / 盖住文字）"
            assert _pixels_over(before_pix, after_pix, 24) == 0
            # 原有文字 / 图片仍可列出且内容仍在
            remaining = overlays.list_source_objects(doc.doc, 0)
            assert remaining and all(o.source != overlays.SOURCE_SHAPE for o in remaining)
            assert doc.doc[0].search_for("表格内文字")
            # 撤销：恢复原始字节与三组原有图形
            assert doc.undo() is True
            assert doc.to_bytes() == before_bytes
            assert [o.key for o in _source_shapes(doc.doc)] == [o.key for o in shapes]
        finally:
            doc.close()

    def test_resize_overlay_shape_scales_geometry_keeps_width_and_table_text(self, workdir):
        path = _make_round6_pdf(workdir)
        doc = PdfDocument()
        doc.open(path)
        try:
            shapes = _source_shapes(doc.doc)
            table = [o for o in shapes if "表格" in o.label][0]
            text_before = [pymupdf.Rect(r) for r in doc.doc[0].search_for("表格内文字")]
            assert len(text_before) == 1
            # 先把表格图形移成 overlay（原位 adopt），再缩放
            with doc.edit() as d:
                mapping = overlays.adopt_source_objects(d, [table])
            overlay = mapping[table.key]
            assert overlay.kind == overlays.OVERLAY_SHAPE
            info_before, _ = overlays.split_stream(doc.doc.xref_stream(overlay.xref))
            shape_data_before = info_before["shape"]["drawings"]
            text_after_move = [pymupdf.Rect(r) for r in doc.doc[0].search_for("表格内文字")]
            assert tuple(text_after_move[0]) == pytest.approx(tuple(text_before[0]), abs=0.5)

            new_rect = (40, 570, 460, 740)
            with doc.edit() as d:
                assert overlays.resize_object(d, overlay, new_rect) is True
            resized = [o for o in overlays.list_movable_objects(doc.doc, 0)
                       if o.kind == overlays.OVERLAY_SHAPE][0]
            assert _rect_close(resized.rect, new_rect, 0.5)
            drawings = doc.doc[0].get_drawings()
            nx0, ny0, nx1, ny1 = new_rect
            table_drawings = [
                d for d in drawings
                if d["rect"].x0 >= nx0 - 5 and d["rect"].y0 >= ny0 - 5
                and d["rect"].x1 <= nx1 + 5 and d["rect"].y1 <= ny1 + 5
            ]
            assert len(table_drawings) == 3, "缩放后的表格应在新包围盒内重绘（外框 + 2 条横线）"
            widths = sorted(round(float(d["width"]), 2) for d in table_drawings)
            assert widths == [0.8, 0.8, 1.2], f"线宽应保持原样：{widths}"
            info_after, _ = overlays.split_stream(doc.doc.xref_stream(resized.xref))
            assert info_after["shape"]["drawings"] == shape_data_before
            # 表格内文字不随图形缩放
            text_after = [pymupdf.Rect(r) for r in doc.doc[0].search_for("表格内文字")]
            assert len(text_after) == 1
            assert tuple(text_after[0]) == pytest.approx(tuple(text_before[0]), abs=0.6), \
                "表格文字不应随图形缩放"
            assert _nonwhite(doc.doc[0], new_rect) > 100
            # 其它图形组（矩形 / 页脚线）仍作为原有图形存在
            assert len(_source_shapes(doc.doc)) == 2
        finally:
            doc.close()

    def test_batch_adopt_sample_shapes_fast_and_pixel_stable(self, workdir):
        path = os.path.join(workdir, "sample_shapes.pdf")
        shutil.copyfile(SAMPLE_ZH, path)
        doc = PdfDocument()
        doc.open(path)
        try:
            before_pix = bytes(doc.render_page(0, 1.0).samples)
            shapes = _source_shapes(doc.doc)
            assert len(shapes) == 3
            started = time.perf_counter()
            with doc.edit() as d:
                mapping = overlays.adopt_source_objects(d, shapes)
            elapsed = time.perf_counter() - started
            assert len(mapping) == 3
            assert elapsed < 2.0, f"整页 3 组图形批量 adopt 过慢：{elapsed:.3f}s"
            after_pix = bytes(doc.render_page(0, 1.0).samples)
            assert _pixel_mad(before_pix, after_pix) <= 0.05, \
                "整页 adopt 后渲染应逐像素一致（含仅填充色块不得多出黑描边、不得盖住标题文字）"
            assert _pixels_over(before_pix, after_pix, 24) == 0
            assert _source_shapes(doc.doc) == []
            assert doc.undo_depth == 1
        finally:
            doc.close()

    def test_fill_only_shape_redraw_keeps_fill_type_and_no_stroke(self):
        """仅填充（无描边）的原有图形：adopt / 移动 / 缩放后 type 仍为 f、无黑描边、像素一致。"""
        doc, page = _new_doc()
        try:
            page.draw_rect(pymupdf.Rect(60, 100, 300, 180), color=None, fill=(1.0, 0.36, 0.22))
            before_pix = bytes(page.get_pixmap(dpi=72, alpha=False).samples)
            original = page.get_drawings()[0]
            assert original["type"] == "f" and original.get("color") is None
            shape = _source_shapes(doc)[0]

            # 1) adopt（原地转换）：类型 / 填充 / 像素均保持不变，无黑描边
            assert overlays.adopt_source_objects(doc, [shape])
            drawings = page.get_drawings()
            assert len(drawings) == 1
            assert drawings[0]["type"] == "f", f"仅填充图形重绘后变成了 {drawings[0]['type']}"
            assert drawings[0].get("color") is None, "仅填充图形不应被加描边颜色"
            assert drawings[0].get("width") in (None, 0, 0.0), \
                f"仅填充图形不应带描边宽度：{drawings[0].get('width')}"
            fill = drawings[0].get("fill")
            assert fill is not None and fill[0] == pytest.approx(1.0, abs=0.02) \
                and fill[1] == pytest.approx(0.36, abs=0.02) and fill[2] == pytest.approx(0.22, abs=0.02)
            after_adopt = bytes(page.get_pixmap(dpi=72, alpha=False).samples)
            assert _pixel_mad(before_pix, after_adopt) <= 0.05
            assert _pixels_over(before_pix, after_adopt, 24) == 0
            assert _dark_pixels(page, (60, 100, 300, 180)) == 0, "仅填充图形出现黑色描边"

            # 2) 移动：旧位置清空、新位置仍为纯填充（无黑描边）
            overlay = _objects_of_kind(doc, overlays.OVERLAY_SHAPE)[0]
            assert overlays.move_objects(doc, [overlay], 40, 30) == 1
            moved = _objects_of_kind(doc, overlays.OVERLAY_SHAPE)[0]
            assert _rect_close(moved.rect, (100, 130, 340, 210), 0.6)
            moved_drawings = page.get_drawings()
            assert len(moved_drawings) == 1
            assert moved_drawings[0]["type"] == "f" and moved_drawings[0].get("color") is None
            # 移动后：旧位置中不与新矩形重叠的条带应已清空
            assert _nonwhite(page, (60, 100, 96, 180)) == 0, "移动后旧位置仍残留图形"
            assert _nonwhite(page, (60, 100, 300, 126)) == 0, "移动后旧位置仍残留图形"
            assert _nonwhite(page, (100, 130, 340, 210)) > 100
            assert _dark_pixels(page, (100, 130, 340, 210)) == 0, "移动后出现黑色描边"

            # 3) 缩放：仍为纯填充，线宽不出现，填充色保持
            assert overlays.resize_object(doc, moved, (120, 150, 460, 270)) is True
            resized_drawings = page.get_drawings()
            assert len(resized_drawings) == 1
            assert resized_drawings[0]["type"] == "f"
            assert resized_drawings[0].get("color") is None
            assert _rect_close(resized_drawings[0]["rect"], (120, 150, 460, 270), 0.8)
            resized_fill = resized_drawings[0].get("fill")
            assert resized_fill is not None and resized_fill[0] == pytest.approx(1.0, abs=0.02)
            assert _nonwhite(page, (120, 150, 460, 270)) > 100
            assert _dark_pixels(page, (120, 150, 460, 270)) == 0, "缩放后出现黑色描边"
        finally:
            doc.close()

    def test_shape_redaction_protection_failure_rolls_back_document(
        self, workdir, monkeypatch
    ):
        path = _make_round6_pdf(workdir)
        doc = PdfDocument()
        doc.open(path)
        try:
            before_pix = bytes(doc.render_page(0, 1.0).samples)
            before_bytes = doc.to_bytes()
            shapes = _source_shapes(doc.doc)

            @contextlib.contextmanager
            def _boom(_doc, _page):
                raise RuntimeError("模拟 protect_marked_streams 失败")
                yield  # pragma: no cover

            monkeypatch.setattr(overlays.pdfres, "protect_marked_streams", _boom)
            with pytest.raises(RuntimeError):
                with doc.edit() as d:
                    overlays.move_objects(d, [shapes[0]], 30, 30)
            assert doc.to_bytes() == before_bytes
            assert bytes(doc.render_page(0, 1.0).samples) == before_pix
            assert [o.key for o in _source_shapes(doc.doc)] == [o.key for o in shapes]
            assert doc.undo_depth == 0
            assert doc.is_dirty is False
        finally:
            doc.close()

    # ---- BUG-2 回归：多选原有图形批量 move / align / distribute 不得出现幽灵图形 ----
    def test_move_multiple_source_shapes_landing_adjacent_keeps_both_no_ghost(self):
        doc, page = _new_doc()
        try:
            page.draw_rect(pymupdf.Rect(60, 100, 200, 160), color=(0.8, 0.1, 0.1), width=1.2)
            page.draw_rect(pymupdf.Rect(60, 200, 200, 260), color=(0.1, 0.1, 0.8), width=1.2)
            shapes = _source_shapes(doc)
            assert len(shapes) == 2
            assert overlays.move_objects(doc, shapes, 0.0, 40.0) == 2
            expected = [(60.0, 140.0, 200.0, 200.0), (60.0, 240.0, 200.0, 300.0)]
            assert _shape_boxes(doc) == expected, \
                f"移动后出现重复 / 多余图形：{_shape_boxes(doc)}"
            assert _overlay_shape_boxes(doc) == expected
            # 重绘出的 overlay 图形不得再被当成“原有图形”（否则并组 → 幽灵）
            assert _source_shapes(doc) == []
            assert overlays._page_shape_groups(doc[0]) == []
            selectable = overlays.list_selectable_objects(doc, 0)
            assert [o for o in selectable if o.source == overlays.SOURCE_SHAPE] == []
            assert sorted(tuple(round(float(v), 1) for v in o.rect)
                          for o in selectable if o.kind == overlays.OVERLAY_SHAPE) == expected
            # 旧位置（不与新位置重叠的条带）已无残留；新位置描边仍可见（空心矩形描边在边缘）
            page = doc[0]
            assert _nonwhite(page, (62, 102, 198, 138)) == 0
            assert _nonwhite(page, (62, 202, 198, 238)) == 0
            assert _nonwhite(page, (60, 138, 200, 202)) > 100
            assert _nonwhite(page, (60, 238, 200, 302)) > 100
        finally:
            doc.close()

    def test_align_two_source_shapes_keeps_each_group_intact_no_ghost(self):
        doc, page = _new_doc()
        try:
            page.draw_rect(pymupdf.Rect(60, 100, 200, 160), color=(0.8, 0.1, 0.1), width=1.2)
            page.draw_rect(pymupdf.Rect(120, 180, 260, 240), color=(0.1, 0.1, 0.8), width=1.2)
            shapes = _source_shapes(doc)
            assert len(shapes) == 2
            assert overlays.align_objects(doc, shapes, "center_v") == 2
            expected = [(60.0, 140.0, 200.0, 200.0), (120.0, 140.0, 260.0, 200.0)]
            assert _shape_boxes(doc) == expected, \
                f"对齐后图形被重复绘制 / 丢失：{_shape_boxes(doc)}"
            assert _overlay_shape_boxes(doc) == expected
            assert _source_shapes(doc) == []
            # 旧位置上方 / 下方条带（新位置之外）已无残留
            page = doc[0]
            assert _nonwhite(page, (58, 102, 202, 136)) == 0
            assert _nonwhite(page, (118, 204, 262, 238)) == 0
            assert _nonwhite(page, (62, 142, 258, 198)) > 100
        finally:
            doc.close()

    def test_distribute_source_shapes_keeps_all_three_groups_no_ghost(self):
        doc, page = _new_doc()
        try:
            for x0, color in ((40, (0.8, 0.1, 0.1)), (140, (0.1, 0.1, 0.8)),
                              (420, (0.1, 0.7, 0.1))):
                page.draw_rect(pymupdf.Rect(x0, 100, x0 + 60, 160), color=color, width=1.2)
            shapes = _source_shapes(doc)
            assert len(shapes) == 3
            assert overlays.distribute_objects(doc, shapes, "horizontal") == 1
            expected = [(40.0, 100.0, 100.0, 160.0), (230.0, 100.0, 290.0, 160.0),
                        (420.0, 100.0, 480.0, 160.0)]
            assert _shape_boxes(doc) == expected, f"分布后图形不对：{_shape_boxes(doc)}"
            # 分布只移动中间图形（首尾不动）：只有被移动的中间图形转成 overlay，
            # 首尾两个仍是“原有图形”（位置未变，仍可继续选中）。
            assert _overlay_shape_boxes(doc) == [(230.0, 100.0, 290.0, 160.0)]
            assert len(_source_shapes(doc)) == 2
            selectable = overlays.list_selectable_objects(doc, 0)
            assert [o for o in selectable if o.source == overlays.SOURCE_SHAPE] == \
                [o for o in _source_shapes(doc)]
        finally:
            doc.close()

    def test_adjacent_overlay_shapes_move_align_resize_delete_undo_and_reopen(self, workdir):
        path = os.path.join(workdir, "adjacent_shapes.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 100, 200, 160), color=(0.8, 0.1, 0.1), width=1.2)
        page.draw_rect(pymupdf.Rect(60, 200, 200, 260), color=(0.1, 0.1, 0.8), width=1.2)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            shapes = _source_shapes(doc.doc)
            assert len(shapes) == 2
            with doc.edit() as d:
                assert overlays.move_objects(d, shapes, 0.0, 40.0) == 2
            assert _shape_boxes(doc.doc) == [(60.0, 140.0, 200.0, 200.0),
                                             (60.0, 240.0, 200.0, 300.0)]
            # 1) 相邻后再分别移动其中一个
            movables = _overlay_shapes(doc.doc)
            movables.sort(key=lambda o: o.rect[1])
            with doc.edit() as d:
                assert overlays.move_objects(d, [movables[1]], 30.0, 0.0) == 1
            assert _shape_boxes(doc.doc) == [(60.0, 140.0, 200.0, 200.0),
                                             (90.0, 240.0, 230.0, 300.0)]
            # 2) 对齐（右对齐 → 两图形右边缘重合、各自仍独立）
            with doc.edit() as d:
                assert overlays.align_objects(d, _overlay_shapes(doc.doc), "right") == 1
            assert _shape_boxes(doc.doc) == [(90.0, 140.0, 230.0, 200.0),
                                             (90.0, 240.0, 230.0, 300.0)]
            # 3) 缩放其中一个
            target = sorted(_overlay_shapes(doc.doc), key=lambda o: o.rect[1])[0]
            with doc.edit() as d:
                assert overlays.resize_object(d, target, (90, 140, 270, 220)) is True
            assert _shape_boxes(doc.doc) == [(90.0, 140.0, 270.0, 220.0),
                                             (90.0, 240.0, 230.0, 300.0)]
            # 4) 删除其中一个 → 只剩另一个
            first = sorted(_overlay_shapes(doc.doc), key=lambda o: o.rect[1])[0]
            with doc.edit() as d:
                assert overlays.delete_objects(d, [first]) == 1
            assert _shape_boxes(doc.doc) == [(90.0, 240.0, 230.0, 300.0)]
            # 5) 撤销一步恢复两个
            assert doc.undo() is True
            assert _shape_boxes(doc.doc) == [(90.0, 140.0, 270.0, 220.0),
                                             (90.0, 240.0, 230.0, 300.0)]
            assert _source_shapes(doc.doc) == []
            # 6) 保存重开：仍是两个 overlay 图形，无幽灵、无重复原有图形
            out = os.path.join(workdir, "adjacent_shapes_saved.pdf")
            doc.save(out)
            doc.close()
            doc2 = PdfDocument()
            doc2.open(out)
            try:
                assert _shape_boxes(doc2.doc) == [(90.0, 140.0, 270.0, 220.0),
                                                  (90.0, 240.0, 230.0, 300.0)]
                movables = _overlay_shapes(doc2.doc)
                assert len(movables) == 2
                assert sorted(tuple(round(float(v), 1) for v in o.rect)
                              for o in movables) == [(90.0, 140.0, 270.0, 220.0),
                                                     (90.0, 240.0, 230.0, 300.0)]
                assert _source_shapes(doc2.doc) == []
            finally:
                doc2.close()
        finally:
            if doc.is_open:
                doc.close()

    def test_overlay_shape_stream_drawings_excluded_but_adjacent_source_group_kept(self):
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595, height=842)
            page.draw_rect(pymupdf.Rect(60, 100, 200, 160), color=(0.8, 0.1, 0.1), width=1.2)
            shape = _source_shapes(doc)[0]
            assert overlays.adopt_source_objects(doc, [shape]), "原位转换应成功"
            assert _source_shapes(doc) == [], "overlay 图形流不应被列为原有图形"
            assert overlays._page_shape_groups(doc[0]) == []
            # 再画一个与 overlay 图形相切（间距 1pt ≤ 分组容差）的原有矩形：
            # 只应列出这一个原有图形，组包围盒不得把 overlay 图形并进来。
            doc[0].draw_rect(pymupdf.Rect(60, 161, 200, 221), color=(0.1, 0.1, 0.8), width=1.2)
            remaining = _source_shapes(doc)
            assert len(remaining) == 1, f"相邻原有图形应单独成组：{remaining}"
            assert _rect_close(remaining[0].rect, (60, 161, 200, 221), 0.5)
            groups = overlays._page_shape_groups(doc[0])
            assert len(groups) == 1 and _rect_close(groups[0][0], (60, 161, 200, 221), 0.5)
            assert len(groups[0][1]) == 1, "overlay 图形不得混入原有图形分组"
        finally:
            doc.close()


    def test_full_page_white_background_excluded_from_source_shapes(self):
        """整页白底（DOCX 转 PDF 常见）不应被列为原有图形，也不进入图形组数据。"""
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595, height=842)
            page.draw_rect(page.rect, color=None, fill=(1, 1, 1))  # 整页白底
            page.draw_rect(pymupdf.Rect(60, 100, 400, 300), color=(0.1, 0.1, 0.1), width=1.0)
            page.draw_line((60, 160), (400, 160), color=(0.1, 0.1, 0.1), width=0.8)
            page.insert_text((80, 140), "表格内文字", fontname="china-s", fontsize=12,
                             color=(0, 0, 0))
            groups = overlays._page_shape_groups(page)
            assert len(groups) == 1, f"应只有表格一组图形：{[(tuple(g), len(d)) for g, d in groups]}"
            group_box, drawings = groups[0]
            assert _rect_close(group_box, (60, 100, 400, 300), 0.6), "组包围盒不应被整页白底撑成整页"
            assert not any(
                d.get("color") is None and tuple(d.get("fill") or ()) == (1.0, 1.0, 1.0)
                for d in drawings
            ), "整页白底不应进入图形组数据"
            shapes = _source_shapes(doc)
            assert len(shapes) == 1
            assert _rect_close(shapes[0].rect, (60, 100, 400, 300), 0.6)
            # 整页只有白底时应没有任何“原有图形”可选
            only_bg = pymupdf.open()
            try:
                bg_page = only_bg.new_page(width=595, height=842)
                bg_page.draw_rect(bg_page.rect, color=None, fill=(1, 1, 1))
                bg_page.insert_text((80, 140), "只有背景", fontname="china-s", fontsize=12,
                                    color=(0, 0, 0))
                assert _source_shapes(only_bg) == []
            finally:
                only_bg.close()
        finally:
            doc.close()

    def test_adopt_then_resize_table_shape_keeps_text_visible_and_layer(self):
        """表格图形 adopt 后缩放：不得把白底/表格重绘到顶层盖住原有文字。

        旧行为：缩放重绘把新内容流追加到页面末尾（最顶层）且保留了整页白底，
        拖角放大后文字被按新包围盒重画的白色背景整片盖住（文字提取正常但看不见）。
        """
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595, height=842)
            page.draw_rect(page.rect, color=None, fill=(1, 1, 1))  # 整页白底
            page.draw_rect(pymupdf.Rect(60, 100, 400, 300), color=(0.1, 0.1, 0.1), width=1.0)
            page.draw_line((60, 160), (400, 160), color=(0.1, 0.1, 0.1), width=0.8)
            page.draw_line((220, 100), (220, 300), color=(0.1, 0.1, 0.1), width=0.8)
            page.insert_text((80, 136), "表格内文字ABC", fontname="china-s", fontsize=13,
                             color=(0, 0, 0))
            text_box = pymupdf.Rect(76, 112, 215, 142)
            before_ink = _nonwhite(page, text_box)
            assert before_ink > 80, "初始文字应可见"

            shape = _source_shapes(doc)[0]
            mapping = overlays.adopt_source_objects(doc, [shape])
            adopted = mapping[shape.key]
            page = doc[0]
            assert _nonwhite(page, text_box) > 80, "adopt 后文字应仍可见"

            # 拖右下角放大（表格线按新包围盒展开；旧 bug 下白色背景盖住正文区域）
            assert overlays.resize_object(doc, adopted, (60, 100, 480, 400)) is True
            page = doc[0]
            assert _nonwhite(page, text_box) == before_ink, \
                "缩放表格图形后原有文字被覆盖 / 消失"
            assert len(page.search_for("表格内文字ABC")) == 1
            # 缩放重绘保持原有层级：图形流仍在页面内容流最前面（底层）
            resized = [o for o in overlays.list_movable_objects(doc, 0)
                       if o.kind == overlays.OVERLAY_SHAPE][0]
            contents = [int(x) for x in page.get_contents()]
            assert contents.index(int(resized.xref)) == 0, \
                f"缩放后图形层级跳到顶层：{contents}"
            info, _ = overlays.split_stream(doc.xref_stream(int(resized.xref)))
            assert not any(overlays._is_normalized_background_drawing(d)
                           for d in info["shape"]["drawings"]), "缩放后的图形标记不应保留白底"
        finally:
            doc.close()

    def test_move_original_shape_with_white_bg_does_not_cover_text(self):
        """直接拖动带整页白底的原有图形到文字上方：白底不得跟随图形遮住文字。"""
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595, height=842)
            page.draw_rect(page.rect, color=None, fill=(1, 1, 1))
            page.draw_rect(pymupdf.Rect(60, 100, 400, 220), color=(0.1, 0.1, 0.1), width=1.0)
            page.draw_line((60, 160), (400, 160), color=(0.1, 0.1, 0.1), width=0.8)
            page.insert_text((80, 260), "下方文字XYZ", fontname="china-s", fontsize=14,
                             color=(0.05, 0.05, 0.05))
            text_box = pymupdf.Rect(76, 240, 215, 270)
            before_ink = _nonwhite(page, text_box)
            assert before_ink > 80
            shape = _source_shapes(doc)[0]
            # 向下移动 160pt：图形框（含内部横线）罩到文字区域上方；文字区域在两条横线之间
            assert overlays.move_objects(doc, [shape], 0.0, 160.0) == 1
            page = doc[0]
            assert _nonwhite(page, text_box) >= before_ink, \
                "拖动带白底的原有图形后文字被白色背景盖住"
            assert len(page.search_for("下方文字XYZ")) == 1
        finally:
            doc.close()

    def test_resize_legacy_shape_drops_saved_white_background(self):
        """兼容旧版已保存的损坏图形：标记里的整页白底在再次缩放时被剔除并恢复文字。"""
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595, height=842)
            page.draw_rect(page.rect, color=None, fill=(1, 1, 1))
            page.draw_rect(pymupdf.Rect(60, 100, 400, 300), color=(0.1, 0.1, 0.1), width=1.0)
            page.draw_line((60, 160), (400, 160), color=(0.1, 0.1, 0.1), width=0.8)
            page.insert_text((80, 136), "旧文档文字", fontname="china-s", fontsize=13,
                             color=(0, 0, 0))
            raw = list(page.get_drawings())
            full = pymupdf.Rect(0, 0, 595, 842)
            # 复现旧版保存结果：归一化数据里包含整页白底，重绘流追加在页面末尾（顶层）
            assert overlays._redraw_shape_group(doc, page, raw, full, full, label="图形")
            page = doc[0]
            ovs = [o for o in overlays.list_movable_objects(doc, 0)
                   if o.kind == overlays.OVERLAY_SHAPE]
            assert len(ovs) == 1
            info, _ = overlays.split_stream(doc.xref_stream(int(ovs[0].xref)))
            assert any(overlays._is_normalized_background_drawing(d)
                       for d in info["shape"]["drawings"])
            text_box = pymupdf.Rect(76, 112, 210, 142)
            assert _nonwhite(page, text_box) == 0, "旧版白底应复现盖住文字的现象"
            # 再次缩放该图形：自动剔除白底并按原层级重绘，文字恢复可见
            assert overlays.resize_object(doc, ovs[0], (0, 0, 595, 842)) is True
            page = doc[0]
            assert _nonwhite(page, text_box) > 80, "旧文档再次缩放后文字仍被白底遮挡"
            assert len(page.search_for("旧文档文字")) == 1
            refreshed = [o for o in overlays.list_movable_objects(doc, 0)
                         if o.kind == overlays.OVERLAY_SHAPE][0]
            info2, _ = overlays.split_stream(doc.xref_stream(int(refreshed.xref)))
            assert not any(overlays._is_normalized_background_drawing(d)
                           for d in info2["shape"]["drawings"])
        finally:
            doc.close()


class TestOriginalShapesGui:
    def test_click_select_shape_status_properties_layers_and_hit_priority(
        self, qapp, window, workdir
    ):
        assert open_path(qapp, window, _make_round6_pdf(workdir))
        select_tool(window, qapp)
        assert window._layers.count() == 0

        # 表格内文字仍优先命中文字行（原有对象中取面积最小者）
        click_canvas(window, 0, 100, 624)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].source == overlays.SOURCE_TEXT
        assert "表格内文字" in window._selected_objects[0].text

        # 点击表格单元格内部空白：不再选中整组表格（需求4）
        click_canvas(window, 0, 350, 650)
        assert window._selected_objects == []
        assert window._layers.count() == 0

        # 点击表格线条：选中整组“原有图形：表格”
        click_canvas(window, 0, 350, 633)
        assert len(window._selected_objects) == 1
        shape = window._selected_objects[0]
        assert shape.source == overlays.SOURCE_SHAPE and shape.kind == overlays.OVERLAY_SHAPE
        assert shape.label == "原有图形：表格"
        assert _rect_close(shape.rect, (60, 600, 400, 700), 0.6)
        status = window._status_label.text()
        assert "已选中：原有图形：表格" in status
        assert "拖角缩放" in status and "Delete 删除" in status
        assert window._properties._title.text() == "属性：原有图形：表格"
        hints = " ".join(
            label.text() for label in window._properties.findChildren(type(window._properties._title))
            if label.text()
        )
        assert "原有图形对象" in hints
        assert "图形内的文字不随图形缩放" in hints
        assert window._layers.count() == 0, "图层面板不应列出原有图形"
        marks = marks_of(window)
        assert len(marks) == 1 and _rect_close(marks[0][1], shape.rect, 0.5)
        assert window.document.is_dirty is False

    def test_drag_original_shape_moves_becomes_overlay_and_undo(
        self, qapp, window, workdir
    ):
        assert open_path(qapp, window, _make_round6_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 350, 633)
        shape = window._selected_objects[0]
        assert shape.source == overlays.SOURCE_SHAPE and "表格" in shape.label
        original_rect = tuple(float(v) for v in shape.rect)
        bytes_before = bytes(window.document.render_page(0, 1.0).samples)

        # 拖动整个表格：+60/+50（表格 bbox 到 460,750 页内）
        canvas = window._page_view.canvas()
        start = canvas_point(window, 0, 350, 633)
        end = canvas_point(window, 0, 410, 683)
        _drain_events()
        press_point(canvas, start)
        for i in range(1, 7):
            move_point(canvas, QPoint(int(start.x() + (end.x() - start.x()) * i / 6),
                                      int(start.y() + (end.y() - start.y()) * i / 6)))
        release_point(canvas, end)

        assert window.document.undo_depth == 1, "拖动原有图形只应产生一步撤销"
        assert window.document.is_dirty is True
        assert "已移动 1 个对象" in window._status_label.text()
        assert len(window._selected_objects) == 1
        moved = window._selected_objects[0]
        assert moved.source == overlays.SOURCE_OVERLAY and moved.kind == overlays.OVERLAY_SHAPE
        expected = (original_rect[0] + 60, original_rect[1] + 50,
                    original_rect[2] + 60, original_rect[3] + 50)
        assert _rect_close(moved.rect, expected, 2.5), f"图形拖动位置不对：{moved.rect}"
        movables = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                    if o.kind == overlays.OVERLAY_SHAPE]
        assert len(movables) == 1
        assert len(_source_shapes(window.document.doc)) == 2
        # 表格内文字未随图形移动
        matches = window.document.doc[0].search_for("表格内文字")
        assert len(matches) == 1
        assert pymupdf.Rect(matches[0]).x0 == pytest.approx(80.0, abs=1.5)
        assert pymupdf.Rect(matches[0]).y0 == pytest.approx(618.0, abs=1.5)

        # 撤销恢复原字节、原有图形重新列出
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 0
        assert window.document.is_dirty is False
        assert bytes(window.document.render_page(0, 1.0).samples) == bytes_before
        assert _source_shapes(window.document.doc) and len(_source_shapes(window.document.doc)) == 3
        assert window._selected_objects == [] or (
            window._selected_objects[0].source == overlays.SOURCE_SHAPE
        )

    def test_resize_original_shape_adopts_target_and_scales_via_gui(
        self, qapp, window, workdir
    ):
        assert open_path(qapp, window, _make_round6_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 130, 520)  # 填充矩形中心
        shape = window._selected_objects[0]
        assert shape.source == overlays.SOURCE_SHAPE and "矩形" in shape.label
        original_rect = tuple(float(v) for v in shape.rect)
        assert _rect_close(original_rect, (60, 500, 200, 540), 0.6)
        bytes_before = bytes(window.document.render_page(0, 1.0).samples)

        _drag_corner(window, shape, "se", 40, 30, steps=6)
        assert window.document.undo_depth == 1, "转换 + 缩放应在一步撤销内"
        assert window.document.is_dirty is True
        assert "已缩放对象（Ctrl+Z 可撤销）" in window._status_label.text()
        assert len(window._selected_objects) == 1
        resized = window._selected_objects[0]
        assert resized.source == overlays.SOURCE_OVERLAY and resized.kind == overlays.OVERLAY_SHAPE
        assert _rect_close(resized.rect, (60, 500, 240, 570), 2.2), \
            f"图形缩放结果不对：{resized.rect}"
        assert "原有图形：矩形" not in [o.label for o in _source_shapes(window.document.doc)]
        assert len(_source_shapes(window.document.doc)) == 2
        assert _objects_of_kind(window.document.doc, overlays.OVERLAY_SHAPE)
        assert _nonwhite(window.document.doc[0], (60, 500, 240, 570)) > 100

        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 0
        assert window.document.is_dirty is False
        assert bytes(window.document.render_page(0, 1.0).samples) == bytes_before
        restored = _source_shapes(window.document.doc)
        assert len(restored) == 3
        assert any(_rect_close(o.rect, original_rect, 0.6) for o in restored)

    def test_esc_during_original_shape_resize_restores_source_and_selection(
        self, qapp, window, workdir
    ):
        assert open_path(qapp, window, _make_round6_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 130, 520)
        shape = window._selected_objects[0]
        original_key = shape.key
        original_rect = tuple(float(v) for v in shape.rect)
        bytes_before = bytes(window.document.render_page(0, 1.0).samples)
        canvas = window._page_view.canvas()
        start = canvas_point(window, 0, original_rect[2], original_rect[3])
        end = canvas_point(window, 0, original_rect[2] + 40, original_rect[3] + 30)
        _drain_events()
        press_point(canvas, start)
        for i in range(1, 5):
            move_point(canvas, QPoint(int(start.x() + (end.x() - start.x()) * i / 4),
                                      int(start.y() + (end.y() - start.y()) * i / 4)))
        assert window._live_resize_active is True
        key_click(canvas, Qt.Key_Escape)
        release_point(canvas, end)

        assert "已取消缩放，对象恢复原尺寸" in window._status_label.text()
        assert window.document.undo_depth == 0
        assert window.document.is_dirty is False
        assert bytes(window.document.render_page(0, 1.0).samples) == bytes_before
        assert _objects_of_kind(window.document.doc, overlays.OVERLAY_SHAPE) == []
        restored = _source_shapes(window.document.doc)
        assert len(restored) == 3 and any(o.key == original_key for o in restored)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].source == overlays.SOURCE_SHAPE
        assert window._selected_objects[0].key == original_key
        assert _rect_close(window._selected_objects[0].rect, original_rect, 0.6)

    def test_delete_original_shape_via_gui_and_undo(self, qapp, window, workdir):
        assert open_path(qapp, window, _make_round6_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 350, 633)
        shape = window._selected_objects[0]
        assert shape.source == overlays.SOURCE_SHAPE and "表格" in shape.label
        bytes_before = bytes(window.document.render_page(0, 1.0).samples)
        canvas = window._page_view.canvas()
        key_click(canvas, Qt.Key_Delete)
        assert "已删除 1 个对象" in window._status_label.text()
        assert window.document.undo_depth == 1
        assert window.document.is_dirty is True
        assert window._selected_objects == []
        assert len(_source_shapes(window.document.doc)) == 2
        assert not any(_rect_close(d["rect"], (60, 600, 400, 700), 1.0)
                       for d in window.document.doc[0].get_drawings())
        # 表格内文字与其他原有内容保留
        assert window.document.doc[0].search_for("表格内文字")
        assert window.document.doc[0].search_for("原有文字一")
        assert window.document.doc[0].get_image_info(xrefs=True)
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 0
        assert window.document.is_dirty is False
        assert bytes(window.document.render_page(0, 1.0).samples) == bytes_before
        assert len(_source_shapes(window.document.doc)) == 3
