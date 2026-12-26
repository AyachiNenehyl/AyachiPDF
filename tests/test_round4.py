"""第 4 轮 QA 测试：对齐/分布、吸附参考线、对象图层、属性面板、字数统计（v1.3.0）。

覆盖范围：

- 核心层（``pdf_editor.core.overlays`` + ``PdfDocument``）：
  多选对象的左/水平居中/右/顶/垂直居中/底对齐与水平/垂直等间距分布；
  拖动吸附（对象边缘与中心线）及参考线；对象显隐、锁定、层级上移/下移；
  文字对象字体/字号/颜色/加粗/斜体重写，形状/批注描边/填充/线宽/透明度；
  旧版本标记（无 ``text`` 字段）的优雅降级；文档与对象字数统计。
- GUI 层（真实 Qt 事件 / 面板交互）：对齐/分布入口、对象图层面板显隐/锁定/点选、
  属性面板应用、左下角字数统计标签。

说明：所有模态对话框均由 ``conftest.hooks`` 桩替代，不产生阻塞；文件写入都在 ``workdir``。
"""

from __future__ import annotations

import os

import pymupdf
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from helpers import SAMPLE_ZH, STAMP_PNG, make_numbered_pdf
from pdf_editor.core import annotations, overlays
from pdf_editor.core.document import PdfDocument
from pdf_editor.core.overlays import MovableObject

TEXT_BOX = (90.0, 500.0, 270.0, 560.0)      # 文字工具默认单击放置的文本框
TEXT_LABEL = "拖动我"


# ======================================================================
# 公共辅助
# ======================================================================
def canvas_point(window, page_index: int, x_pt: float, y_pt: float) -> QPoint:
    """把页面坐标（pt，显示坐标）换算为画布控件坐标（像素）。"""
    canvas = window._page_view.canvas()
    rects = canvas.page_rects()
    assert page_index < len(rects), "页面尚未完成布局"
    rect = rects[page_index]
    zoom = window._page_view.zoom()
    return QPoint(int(round(rect.x() + x_pt * zoom)), int(round(rect.y() + y_pt * zoom)))


def press_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    canvas = window._page_view.canvas()
    QTest.mousePress(canvas, Qt.LeftButton, modifier, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def move_canvas(window, page_index: int, x: float, y: float) -> None:
    canvas = window._page_view.canvas()
    QTest.mouseMove(canvas, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def release_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    canvas = window._page_view.canvas()
    QTest.mouseRelease(canvas, Qt.LeftButton, modifier, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def click_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    press_canvas(window, page_index, x, y, modifier)
    release_canvas(window, page_index, x, y, modifier)


def drag_canvas(window, page_index: int, x0: float, y0: float, x1: float, y1: float,
                steps: int = 6) -> None:
    press_canvas(window, page_index, x0, y0)
    for i in range(1, steps + 1):
        move_canvas(window, page_index, x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps)
    release_canvas(window, page_index, x1, y1)


def open_path(qapp, window, path: str) -> bool:
    ok = window.open_path(path)
    qapp.processEvents()
    return ok


def insert_text(window, hooks, qapp, x: float, y: float, text: str = TEXT_LABEL,
                page_index: int = 0) -> None:
    hooks.text_input = text
    window._set_tool("text")
    qapp.processEvents()
    click_canvas(window, page_index, x, y)
    qapp.processEvents()


def select_tool(window, qapp) -> None:
    window._set_tool("select")
    qapp.processEvents()


def objects_of(window, page_index: int = 0) -> list[MovableObject]:
    return overlays.list_movable_objects(window.document.doc, page_index)


def text_object(window, page_index: int = 0) -> MovableObject:
    items = [obj for obj in objects_of(window, page_index) if obj.kind == overlays.OVERLAY_TEXT]
    assert items, "没有找到文字对象"
    return items[0]


# ======================================================================
# 核心层：多对象文档构造
# ======================================================================
def _add_text(page: pymupdf.Page, box: pymupdf.Rect, text: str, *,
              fontsize: float = 12.0, color: str = "#1F2328") -> None:
    """写入一个带完整元数据标记的文字 overlay（供核心层测试使用）。"""
    before = overlays.content_xrefs(page)
    assert annotations.add_text_box(
        page, box, text, font_label="微软雅黑", fontsize=fontsize,
        color=annotations.hex_to_rgb(color),
    )
    oid = overlays.tag_new_overlay(
        page, before, kind=overlays.OVERLAY_TEXT, rect_base=box, label=f"文字：{text}",
        text=text, font_label="微软雅黑", fontsize=fontsize, color=color,
        bold=False, italic=False, opacity=1.0,
    )
    assert oid, "新增内容流未写入对象标记"


def _doc_with_three_texts() -> PdfDocument:
    """一页三个不同位置的文字对象（用于对齐 / 分布）。"""
    doc = PdfDocument()
    doc.new_blank()
    boxes = (
        pymupdf.Rect(50, 100, 150, 160),
        pymupdf.Rect(200, 120, 320, 180),
        pymupdf.Rect(400, 90, 500, 150),
    )
    with doc.edit() as d:
        page = d[0]
        for index, box in enumerate(boxes):
            _add_text(page, box, f"对象{index}")
    return doc


# ======================================================================
# 核心层：对齐 / 分布
# ======================================================================
class TestCoreAlignDistribute:
    def test_align_left_and_right(self):
        """左对齐 / 右对齐：所有对象的对应边与整体包围盒对齐。"""
        doc = _doc_with_three_texts()
        try:
            items = overlays.list_movable_objects(doc.doc, 0)
            with doc.edit() as d:
                assert overlays.align_objects(d, items, "left") == 2
            lefts = [o.rect[0] for o in overlays.list_movable_objects(doc.doc, 0)]
            assert lefts == pytest.approx([50.0, 50.0, 50.0], abs=0.05)

            # 重新扫描后做右对齐（此时各对象左缘已对齐、宽度不同，右缘以最大者为准）
            items = overlays.list_movable_objects(doc.doc, 0)
            right_expected = max(o.rect[2] for o in items)
            with doc.edit() as d:
                assert overlays.align_objects(d, items, "right") == 2
            rights = [o.rect[2] for o in overlays.list_movable_objects(doc.doc, 0)]
            assert rights == pytest.approx([right_expected] * 3, abs=0.05)
        finally:
            doc.close()

    def test_align_center_horizontal_and_vertical(self):
        """水平居中 / 垂直居中：所有对象中心线与整体包围盒中心线重合。"""
        doc = _doc_with_three_texts()
        try:
            items = overlays.list_movable_objects(doc.doc, 0)
            with doc.edit() as d:
                assert overlays.align_objects(d, items, "center_h") == 3
            centers = [(o.rect[0] + o.rect[2]) / 2 for o in overlays.list_movable_objects(doc.doc, 0)]
            assert centers == pytest.approx([275.0, 275.0, 275.0], abs=0.05)

            items = overlays.list_movable_objects(doc.doc, 0)
            with doc.edit() as d:
                assert overlays.align_objects(d, items, "center_v") == 3
            centers_y = [(o.rect[1] + o.rect[3]) / 2 for o in overlays.list_movable_objects(doc.doc, 0)]
            assert centers_y == pytest.approx([135.0, 135.0, 135.0], abs=0.05)
        finally:
            doc.close()

    def test_align_top_and_bottom(self):
        """顶对齐 / 底对齐。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            boxes = (
                pymupdf.Rect(50, 100, 150, 160),
                pymupdf.Rect(200, 120, 320, 200),
                pymupdf.Rect(400, 80, 500, 170),
            )
            with doc.edit() as d:
                for index, box in enumerate(boxes):
                    _add_text(d[0], box, f"T{index}")
            items = overlays.list_movable_objects(doc.doc, 0)
            with doc.edit() as d:
                assert overlays.align_objects(d, items, "top") == 2
            tops = [o.rect[1] for o in overlays.list_movable_objects(doc.doc, 0)]
            assert tops == pytest.approx([80.0, 80.0, 80.0], abs=0.05)

            items = overlays.list_movable_objects(doc.doc, 0)
            bottom_expected = max(o.rect[3] for o in items)
            with doc.edit() as d:
                assert overlays.align_objects(d, items, "bottom") == 2
            bottoms = [o.rect[3] for o in overlays.list_movable_objects(doc.doc, 0)]
            assert bottoms == pytest.approx([bottom_expected] * 3, abs=0.05)
        finally:
            doc.close()

    def test_align_requires_two_objects(self):
        """单个对象对齐：不移动。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                _add_text(d[0], pymupdf.Rect(50, 50, 150, 110), "单个")
            items = overlays.list_movable_objects(doc.doc, 0)
            with doc.edit() as d:
                assert overlays.align_objects(d, items, "left") == 0
        finally:
            doc.close()

    def test_distribute_horizontal(self):
        """水平等间距分布：首尾不动，中间对象落到等分点。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            boxes = (
                pymupdf.Rect(50, 100, 150, 160),
                pymupdf.Rect(200, 100, 300, 160),
                pymupdf.Rect(400, 100, 500, 160),
            )
            with doc.edit() as d:
                for index, box in enumerate(boxes):
                    _add_text(d[0], box, f"H{index}")
            items = overlays.list_movable_objects(doc.doc, 0)
            with doc.edit() as d:
                assert overlays.distribute_objects(d, items, "horizontal") == 1
            centers = sorted((o.rect[0] + o.rect[2]) / 2 for o in overlays.list_movable_objects(doc.doc, 0))
            # 首尾中心 100 / 450，等分步长 175，中间中心 = 275
            assert centers == pytest.approx([100.0, 275.0, 450.0], abs=0.05)
        finally:
            doc.close()

    def test_distribute_vertical(self):
        """垂直等间距分布。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            boxes = (
                pymupdf.Rect(100, 50, 200, 110),
                pymupdf.Rect(100, 150, 200, 210),
                pymupdf.Rect(100, 300, 200, 360),
            )
            with doc.edit() as d:
                for index, box in enumerate(boxes):
                    _add_text(d[0], box, f"V{index}")
            items = overlays.list_movable_objects(doc.doc, 0)
            with doc.edit() as d:
                assert overlays.distribute_objects(d, items, "vertical") == 1
            centers = sorted((o.rect[1] + o.rect[3]) / 2 for o in overlays.list_movable_objects(doc.doc, 0))
            # 首尾中心 80 / 330，等分步长 125，中间中心 = 205
            assert centers == pytest.approx([80.0, 205.0, 330.0], abs=0.05)
        finally:
            doc.close()

    def test_distribute_requires_three(self):
        """两个对象不足以分布：不移动。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                _add_text(d[0], pymupdf.Rect(50, 50, 150, 110), "A")
                _add_text(d[0], pymupdf.Rect(200, 50, 300, 110), "B")
            items = overlays.list_movable_objects(doc.doc, 0)
            with doc.edit() as d:
                assert overlays.distribute_objects(d, items, "horizontal") == 0
        finally:
            doc.close()


# ======================================================================
# 核心层：吸附参考线
# ======================================================================
class TestCoreSnap:
    def test_snap_horizontal_edge(self):
        """水平拖动：对象右缘吸附到另一对象左缘，返回垂直参考线。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                _add_text(d[0], pymupdf.Rect(100, 100, 200, 150), "A")
                _add_text(d[0], pymupdf.Rect(210, 100, 310, 150), "B")
            a, _b = overlays.list_movable_objects(doc.doc, 0)
            dx, dy, guides = overlays.snap_offset(doc.doc, [a], 112.0, 0.0, 5.0)
            assert dx == pytest.approx(110.0)
            assert dy == pytest.approx(0.0)
            assert ("v", 210.0) in guides
        finally:
            doc.close()

    def test_snap_vertical_edge(self):
        """垂直拖动：对象边缘吸附到另一对象边缘，返回水平参考线。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                _add_text(d[0], pymupdf.Rect(100, 100, 200, 150), "A")
                _add_text(d[0], pymupdf.Rect(300, 200, 400, 250), "B")
            a, _b = overlays.list_movable_objects(doc.doc, 0)
            dx, dy, guides = overlays.snap_offset(doc.doc, [a], 0.0, 98.0, 5.0)
            assert dx == pytest.approx(0.0)
            assert dy == pytest.approx(100.0)
            assert any(orientation == "h" for orientation, _pos in guides)
            assert ("h", 200.0) in guides
        finally:
            doc.close()

    def test_snap_no_target_returns_original(self):
        """无吸附目标时返回原位移、参考线为空。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                _add_text(d[0], pymupdf.Rect(100, 100, 200, 150), "A")
            a = overlays.list_movable_objects(doc.doc, 0)[0]
            dx, dy, guides = overlays.snap_offset(doc.doc, [a], 30.0, 40.0, 5.0)
            assert dx == pytest.approx(30.0)
            assert dy == pytest.approx(40.0)
            assert guides == []
        finally:
            doc.close()


# ======================================================================
# 核心层：显隐 / 锁定 / 层级
# ======================================================================
class TestCoreLayers:
    def test_overlay_hide_lock(self):
        """overlay 隐藏后不可命中；锁定后不可移动 / 删除。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                _add_text(d[0], pymupdf.Rect(*TEXT_BOX), "隐藏锁定")
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            with doc.edit() as d:
                assert overlays.set_object_hidden(d, obj, True) is True
                assert overlays.set_object_locked(d, obj, True) is True
            fresh = overlays.list_movable_objects(doc.doc, 0)[0]
            assert fresh.hidden is True and fresh.locked is True
            assert overlays.hit_test([fresh], (150, 520)) is None
            with doc.edit() as d:
                assert overlays.move_objects(d, [fresh], 30.0, 30.0) == 0
                assert overlays.delete_objects(d, [fresh]) == 0
        finally:
            doc.close()

    def test_annot_hide_lock(self):
        """批注隐藏 / 锁定。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                annotations.add_shape(d[0], "rect", (100, 100), (200, 180))
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            assert obj.source == overlays.SOURCE_ANNOT
            with doc.edit() as d:
                assert overlays.set_object_hidden(d, obj, True) is True
                assert overlays.set_object_locked(d, obj, True) is True
            fresh = overlays.list_movable_objects(doc.doc, 0)[0]
            assert fresh.hidden is True and fresh.locked is True
        finally:
            doc.close()

    def test_reorder_overlay(self):
        """overlay 上移：页面 /Contents 顺序交换。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                _add_text(d[0], pymupdf.Rect(50, 50, 150, 110), "底层")
                _add_text(d[0], pymupdf.Rect(200, 50, 300, 110), "顶层")
            texts = [o for o in overlays.list_movable_objects(doc.doc, 0) if o.source == overlays.SOURCE_OVERLAY]
            assert len(texts) == 2
            before = overlays.content_xrefs(doc.page(0))
            assert before[0] == texts[0].xref and before[1] == texts[1].xref
            with doc.edit() as d:
                assert overlays.reorder_object(d, texts[0], 1) is True
            after = overlays.content_xrefs(doc.page(0))
            assert after == [before[1], before[0]]
        finally:
            doc.close()

    def test_reorder_annot(self):
        """批注上移：/Annots 顺序交换（list 顺序随之变化）。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                annotations.add_shape(d[0], "rect", (50, 200), (150, 260))
                annotations.add_shape(d[0], "ellipse", (200, 200), (300, 260))
            annots = [o for o in overlays.list_movable_objects(doc.doc, 0) if o.source == overlays.SOURCE_ANNOT]
            assert [o.kind for o in annots] == ["rect", "ellipse"]
            with doc.edit() as d:
                assert overlays.reorder_object(d, annots[0], 1) is True
            kinds = [o.kind for o in overlays.list_movable_objects(doc.doc, 0) if o.source == overlays.SOURCE_ANNOT]
            assert kinds == ["ellipse", "rect"]
        finally:
            doc.close()

    def test_reorder_at_boundary_fails(self):
        """已是最底层再下移：返回 False。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                _add_text(d[0], pymupdf.Rect(50, 50, 150, 110), "唯一")
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            with doc.edit() as d:
                assert overlays.reorder_object(d, obj, -1) is False
        finally:
            doc.close()


# ======================================================================
# 核心层：属性编辑
# ======================================================================
class TestCoreProperties:
    def test_text_style_rewrite(self):
        """文字对象：重写字体 / 字号 / 颜色 / 加粗 / 斜体，文本仍在。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                _add_text(d[0], pymupdf.Rect(*TEXT_BOX), "样式重写")
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            with doc.edit() as d:
                assert overlays.set_object_text_style(
                    d, obj, font_label="微软雅黑", fontsize=20.0,
                    color="#ff0000", bold=True, italic=True,
                ) is True
            fresh = overlays.list_movable_objects(doc.doc, 0)[0]
            assert fresh.fontsize == pytest.approx(20.0)
            assert fresh.color == "#ff0000"
            assert fresh.bold is True and fresh.italic is True
            assert "样式重写" in doc.page_text(0)
        finally:
            doc.close()

    def test_text_style_old_marker_degrades(self):
        """旧标记（无 text 字段）：重写返回 False，不破坏对象。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                page = d[0]
                before = overlays.content_xrefs(page)
                assert annotations.add_text_box(page, pymupdf.Rect(*TEXT_BOX), "旧版文字", fontsize=12)
                overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_TEXT, rect_base=pymupdf.Rect(*TEXT_BOX), label="旧版文字")
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            assert obj.text == ""
            with doc.edit() as d:
                assert overlays.set_object_text_style(d, obj, fontsize=20.0) is False
            # 对象仍存在、文本仍在
            assert "旧版文字" in doc.page_text(0)
            assert len(overlays.list_movable_objects(doc.doc, 0)) == 1
        finally:
            doc.close()

    def test_annot_style(self):
        """形状批注：描边 / 填充 / 线宽 / 透明度。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                annotations.add_shape(d[0], "rect", (100, 100), (200, 180))
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            with doc.edit() as d:
                assert overlays.set_object_annot_style(
                    d, obj, stroke="#00ff00", fill="#0000ff", width=3.5, opacity=0.5,
                ) is True
            props = overlays.get_object_properties(doc.doc, obj)
            assert props["stroke"] == "#00ff00"
            assert props["fill"] == "#0000ff"
            assert props["width"] == pytest.approx(3.5)
            assert props["opacity"] == pytest.approx(0.5, abs=0.01)
        finally:
            doc.close()

    def test_annot_default_opacity_is_one(self):
        """批注未设置透明度时，属性读取应为 1.0（而非 -1 被截成 0）。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                annotations.add_shape(d[0], "rect", (100, 100), (200, 180))
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            assert overlays.get_object_properties(doc.doc, obj)["opacity"] == pytest.approx(1.0)
        finally:
            doc.close()

    def test_overlay_opacity(self):
        """overlay 对象透明度。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                _add_text(d[0], pymupdf.Rect(*TEXT_BOX), "半透明")
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            with doc.edit() as d:
                assert overlays.set_object_opacity(d, obj, 0.4) is True
            fresh = overlays.list_movable_objects(doc.doc, 0)[0]
            assert fresh.opacity == pytest.approx(0.4, abs=0.01)
        finally:
            doc.close()


# ======================================================================
# 核心层：字数统计
# ======================================================================
class TestCoreCharCount:
    def test_count_chars_all_pages(self, workdir):
        """多页文档总字数：按非空白字符统计。"""
        path = make_numbered_pdf(os.path.join(workdir, "count.pdf"), count=3)
        doc = PdfDocument()
        try:
            doc.open(path)
            # 每页 "PAGE1/2/3"，共 15 个非空白字符
            assert overlays.count_chars(doc.doc) == 15
            assert overlays.count_chars(doc.doc, [0, 2]) == 10
        finally:
            doc.close()

    def test_count_object_chars(self):
        """选中文字对象的字数（去空白）。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                _add_text(d[0], pymupdf.Rect(*TEXT_BOX), "拖动我")
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            assert overlays.count_object_chars(doc.doc, [obj]) == 3
        finally:
            doc.close()


# ======================================================================
# GUI：对齐 / 分布入口
# ======================================================================
class TestGuiAlignDistribute:
    def test_align_left_via_handler(self, qapp, window, hooks):
        """选择工具下对齐入口：三对象左对齐。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500, text="甲")
        insert_text(window, hooks, qapp, 260, 500, text="乙")
        insert_text(window, hooks, qapp, 420, 500, text="丙")
        assert len(objects_of(window)) == 3
        before = list(objects_of(window))
        window._selected_objects = before
        window._on_align_requested("left")
        after = objects_of(window)
        x0s = [o.rect[0] for o in after]
        assert all(abs(x - x0s[0]) < 0.1 for x in x0s)
        assert x0s[0] == pytest.approx(min(o.rect[0] for o in before), abs=0.1)

    def test_distribute_horizontal_via_handler(self, qapp, window, hooks):
        """分布入口：三对象水平等间距。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500, text="甲")
        insert_text(window, hooks, qapp, 260, 500, text="乙")
        insert_text(window, hooks, qapp, 420, 500, text="丙")
        window._selected_objects = list(objects_of(window))
        window._on_distribute_requested("horizontal")
        centers = sorted((o.rect[0] + o.rect[2]) / 2 for o in objects_of(window))
        # 首尾中心不动，中间中心等分
        assert centers[1] == pytest.approx((centers[0] + centers[2]) / 2, abs=0.1)


# ======================================================================
# GUI：对象图层面板
# ======================================================================
class TestGuiLayerPanel:
    def test_panel_lists_current_page_objects(self, qapp, window, hooks):
        """图层面板列出当前页对象。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        assert window._layers.count() == 0
        insert_text(window, hooks, qapp, 90, 500)
        assert window._layers.count() == 1

    def test_layer_visibility_and_lock(self, qapp, window, hooks):
        """图层面板显隐 / 锁定回写 PDF。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        obj = objects_of(window)[0]
        window._on_layer_visibility(obj, False)
        assert objects_of(window)[0].hidden is True
        window._on_layer_visibility(obj, True)
        assert objects_of(window)[0].hidden is False
        window._on_layer_lock(obj, True)
        assert objects_of(window)[0].locked is True

    def test_layer_click_selects_object(self, qapp, window, hooks):
        """点击图层行 → 主画布同步选中。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        obj = objects_of(window)[0]
        window._on_layer_object_selected(obj)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].key == obj.key

    def test_layer_reorder(self, qapp, window, hooks):
        """图层面板上移 / 下移。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500, text="底层")
        insert_text(window, hooks, qapp, 260, 500, text="顶层")
        texts = [o for o in objects_of(window) if o.source == overlays.SOURCE_OVERLAY]
        assert len(texts) == 2
        before = overlays.content_xrefs(window.document.page(0))
        idx0 = before.index(texts[0].xref)
        idx1 = before.index(texts[1].xref)
        assert idx0 < idx1
        window._reorder_object(texts[0], 1)
        after = overlays.content_xrefs(window.document.page(0))
        assert after[idx0] == texts[1].xref and after[idx1] == texts[0].xref


# ======================================================================
# GUI：属性面板
# ======================================================================
class TestGuiPropertyPanel:
    def test_text_property_apply(self, qapp, window, hooks):
        """属性面板：文字对象改字号 / 颜色 / 加粗 / 斜体。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        obj = objects_of(window)[0]
        window._on_property_apply(obj, {
            "fontsize": 20.0, "color": "#ff0000",
            "bold": True, "italic": True, "opacity": 1.0,
        })
        fresh = objects_of(window)[0]
        assert fresh.fontsize == pytest.approx(20.0)
        assert fresh.color == "#ff0000"
        assert fresh.bold is True and fresh.italic is True

    def test_annot_property_apply(self, qapp, window, hooks):
        """属性面板：形状批注改描边 / 填充 / 线宽 / 透明度。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("shape")
        window._tools._shape_kind.setCurrentIndex(0)  # 矩形
        qapp.processEvents()
        drag_canvas(window, 0, 200, 300, 320, 370)
        obj = objects_of(window)[0]
        assert obj.source == overlays.SOURCE_ANNOT
        window._on_property_apply(obj, {
            "stroke": "#00ff00", "fill": "#0000ff", "width": 3.5, "opacity": 0.5,
        })
        props = overlays.get_object_properties(window.document.doc, obj)
        assert props["stroke"] == "#00ff00"
        assert props["fill"] == "#0000ff"
        assert props["width"] == pytest.approx(3.5)
        assert props["opacity"] == pytest.approx(0.5, abs=0.01)


# ======================================================================
# GUI：字数统计标签
# ======================================================================
class TestGuiCharCount:
    def test_char_count_label_updates(self, qapp, window, hooks):
        """左下角字数标签随选中对象更新。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        total = overlays.count_chars(window.document.doc)
        assert "总字数" in window._char_count_label.text()
        assert f"总字数 {total}" in window._char_count_label.text()
        insert_text(window, hooks, qapp, 90, 500)  # "拖动我" = 3 字
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert "框选字数 3" in window._char_count_label.text()
