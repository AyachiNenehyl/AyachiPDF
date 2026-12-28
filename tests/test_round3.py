"""第 3 轮 QA 测试：选择工具下的对象点选 / 拖动 / 框选 / 删除 / 微调（v1.2.0）。

覆盖范围：

- 核心层（``pdf_editor.core.overlays`` + ``PdfDocument``）：文字 / 图片 overlay 的识别、
  移动、删除、撤销重做、保存后重新打开仍可移动；本软件批注（高亮 / 手绘 / 形状 / 便签）
  的选中、移动与删除；移动范围裁剪；旋转页面对齐；原有内容与第三方批注不受影响；
  实时编辑（live edit）语义与既有撤销语义（保存点）保持不变。
- GUI 层（真实 Qt 鼠标 / 键盘事件）：点选、按住拖动（实时生效 + 松手只有一步撤销）、
  框选多选、Shift 加选 / 减选、Delete 与 Backspace 删除、方向键微调（1pt / Shift 10pt）、
  拖动中 Esc 取消、点击空白取消选择（仍设为当前页）、缩放与旋转后坐标正确。

说明：所有模态对话框均由 ``conftest.hooks`` 桩替代，不产生阻塞；文件写入都在 ``workdir``。
"""

from __future__ import annotations

import os

import pymupdf
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from helpers import (
    SAMPLE_ZH,
    STAMP_PNG,
    make_numbered_pdf,
    make_transparent_annotation_pdf,
)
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
    """在页面坐标 (x, y) 处按下鼠标左键。"""
    canvas = window._page_view.canvas()
    QTest.mousePress(canvas, Qt.LeftButton, modifier, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def move_canvas(window, page_index: int, x: float, y: float) -> None:
    """把鼠标移动到页面坐标 (x, y)（按下状态由画布内部状态维护）。"""
    canvas = window._page_view.canvas()
    QTest.mouseMove(canvas, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def release_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    """在页面坐标 (x, y) 处松开鼠标左键。"""
    canvas = window._page_view.canvas()
    QTest.mouseRelease(canvas, Qt.LeftButton, modifier, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def click_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    """在页面坐标 (x, y) 处完成一次点击。"""
    press_canvas(window, page_index, x, y, modifier)
    release_canvas(window, page_index, x, y, modifier)


def drag_canvas(window, page_index: int, x0: float, y0: float, x1: float, y1: float,
                steps: int = 6) -> None:
    """从 (x0, y0) 拖动到 (x1, y1)（页面坐标，pt），中途分 ``steps`` 步移动。"""
    press_canvas(window, page_index, x0, y0)
    for i in range(1, steps + 1):
        move_canvas(window, page_index, x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps)
    release_canvas(window, page_index, x1, y1)


def open_path(qapp, window, path: str) -> bool:
    """打开文件并处理事件。"""
    ok = window.open_path(path)
    qapp.processEvents()
    return ok


def insert_text(window, hooks, qapp, x: float, y: float, text: str = TEXT_LABEL,
                page_index: int = 0) -> None:
    """用文字工具在页面坐标 (x, y) 处插入一段文字。"""
    hooks.text_input = text
    window._set_tool("text")
    qapp.processEvents()
    click_canvas(window, page_index, x, y)
    qapp.processEvents()


def insert_image(window, qapp, page_index: int = 0) -> None:
    """用图片工具在页面第 1 页拖出一个区域插入图片。"""
    window._tools.set_image_path(STAMP_PNG)
    window._set_tool("image")
    qapp.processEvents()
    drag_canvas(window, page_index, 320, 620, 470, 700)
    qapp.processEvents()


def select_tool(window, qapp) -> None:
    """切换到“选择”工具。"""
    window._set_tool("select")
    qapp.processEvents()


def objects_of(window, page_index: int = 0) -> list[MovableObject]:
    """当前文档某页的可移动对象。"""
    return overlays.list_movable_objects(window.document.doc, page_index)


def text_object(window, page_index: int = 0) -> MovableObject:
    """取当前文档某页的第一个文字 overlay 对象。"""
    items = [obj for obj in objects_of(window, page_index) if obj.kind == overlays.OVERLAY_TEXT]
    assert items, "没有找到文字对象"
    return items[0]


def rendered_text_rect(doc: PdfDocument, keyword: str, page_index: int = 0) -> pymupdf.Rect:
    """返回实际渲染结果中包含关键字的文字块矩形（未旋转页面坐标）。"""
    page = doc.page(page_index)
    for block in page.get_text("blocks"):
        if keyword in "".join(str(block[4]).split()):
            return pymupdf.Rect(block[:4])
    raise AssertionError(f"渲染结果里找不到文字：{keyword}")


def key_click(widget, key, modifier=Qt.NoModifier) -> None:
    """向控件发送一次按键。"""
    QTest.keyClick(widget, key, modifier)
    QApplication.processEvents()


# ======================================================================
# 核心层：overlay 识别 / 移动 / 删除
# ======================================================================
class TestCoreOverlayObjects:
    def _doc_with_text(self, text: str = "核心文字\n第二行") -> PdfDocument:
        """新建一页文档并写入一个带标记的文字文本框。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as page_doc:
            page = page_doc[0]
            box = pymupdf.Rect(*TEXT_BOX)
            before = overlays.content_xrefs(page)
            assert annotations.add_text_box(page, box, text, font_label="微软雅黑", fontsize=16)
            oid = overlays.tag_new_overlay(
                page, before, kind=overlays.OVERLAY_TEXT, rect_base=box, label="文字：核心文字"
            )
            assert oid, "新增内容流未写入对象标记"
        return doc

    def test_scan_move_delete_undo_redo(self, workdir):
        """文字 overlay：可被扫描到 → 移动 → 删除 → 撤销 / 重做。"""
        doc = self._doc_with_text()
        try:
            items = overlays.list_movable_objects(doc.doc, 0)
            assert len(items) == 1
            obj = items[0]
            assert obj.source == overlays.SOURCE_OVERLAY and obj.kind == overlays.OVERLAY_TEXT
            assert obj.key[0] == overlays.SOURCE_OVERLAY and obj.key[1] == 0
            assert obj.rect == pytest.approx(TEXT_BOX, abs=0.01)
            assert "核心文字" in obj.label

            # 命中：框内命中、框外不命中
            assert overlays.hit_test(items, (120, 520)) is not None
            assert overlays.hit_test(items, (400, 520)) is None

            # 记录真实渲染位置（后面核对：位移必须真的反映在页面上，而不只是标记坐标）
            start_box = rendered_text_rect(doc, "核心文字")

            # 移动 +60 / +30
            with doc.edit() as d:
                assert overlays.move_objects(d, [obj], 60.0, 30.0) == 1
            moved = overlays.list_movable_objects(doc.doc, 0)[0]
            assert moved.rect == pytest.approx(tuple(v + d for v, d in zip(TEXT_BOX, (60, 30, 60, 30))), abs=0.05)
            # 文字仍在（真正平移内容流，而不是删掉重插）
            assert "核心文字" in doc.page_text(0)
            # 渲染出来的文字块跟着位移了同样的量
            assert tuple(rendered_text_rect(doc, "核心文字")) == pytest.approx(
                (start_box.x0 + 60, start_box.y0 + 30, start_box.x1 + 60, start_box.y1 + 30), abs=0.5
            )
            # 内容流只多了一层平移包装，长度保持有界
            data = doc.doc.xref_stream(moved.xref)
            assert data.startswith(overlays.MARKER_PREFIX)
            assert data.count(b"AYAPDF-OBJ") == 1

            # 连续多次移动：累计位移正确、包装层不会无限增长
            for _ in range(4):
                with doc.edit() as d:
                    assert overlays.move_objects(d, [moved], 5.0, -5.0) == 1
                moved = overlays.list_movable_objects(doc.doc, 0)[0]
            assert moved.rect == pytest.approx(tuple(v + d for v, d in zip(TEXT_BOX, (80, 10, 80, 10))), abs=0.05)
            assert doc.doc.xref_stream(moved.xref).count(b"cm\n") >= 1
            # 连续移动（含正负方向交替）后，真实渲染位置也应累计为 +80 / +10
            assert tuple(rendered_text_rect(doc, "核心文字")) == pytest.approx(
                (start_box.x0 + 80, start_box.y0 + 10, start_box.x1 + 80, start_box.y1 + 10), abs=0.5
            )

            # 删除（一次操作删除全部选中）→ 撤销 → 重做
            with doc.edit() as d:
                assert overlays.delete_objects(d, [moved]) == 1
            assert overlays.list_movable_objects(doc.doc, 0) == []
            assert "核心文字" not in doc.page_text(0)
            assert doc.page_count == 1 and doc.page_size(0)[0] > 100

            assert doc.undo() is True
            restored = overlays.list_movable_objects(doc.doc, 0)
            assert len(restored) == 1 and "核心文字" in doc.page_text(0)
            assert doc.redo() is True
            assert overlays.list_movable_objects(doc.doc, 0) == []
        finally:
            doc.close()

    def test_save_reopen_still_movable(self, workdir):
        """保存（garbage=3）后重新打开：标记仍在、仍可移动与删除。"""
        doc = self._doc_with_text("保存后移动")
        path = os.path.join(workdir, "overlay_save.pdf")
        try:
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            with doc.edit() as d:
                overlays.move_objects(d, [obj], 25.0, 15.0)
            doc.save(path)
        finally:
            doc.close()

        fresh = PdfDocument()
        try:
            fresh.open(path)
            items = overlays.list_movable_objects(fresh.doc, 0)
            assert len(items) == 1
            obj = items[0]
            assert obj.rect == pytest.approx(tuple(v + d for v, d in zip(TEXT_BOX, (25, 15, 25, 15))), abs=0.05)
            with fresh.edit() as d:
                assert overlays.move_objects(d, [obj], -10.0, 20.0) == 1
            after = overlays.list_movable_objects(fresh.doc, 0)[0]
            assert after.rect == pytest.approx(tuple(v + d for v, d in zip(TEXT_BOX, (15, 35, 15, 35))), abs=0.05)
            with fresh.edit() as d:
                assert overlays.delete_objects(d, [after]) == 1
            assert overlays.list_movable_objects(fresh.doc, 0) == []
        finally:
            fresh.close()

    def test_image_overlay_move_and_delete(self, workdir):
        """图片 overlay：可识别、可移动、可删除，且不会误删同 xref 图片的其它引用。"""
        doc = PdfDocument()
        path = os.path.join(workdir, "img_overlay.pdf")
        try:
            doc.new_blank()
            box = pymupdf.Rect(320, 620, 470, 700)
            with doc.edit() as d:
                page = d[0]
                before = overlays.content_xrefs(page)
                assert annotations.insert_image_file(page, box, STAMP_PNG)
                assert overlays.tag_new_overlay(
                    page, before, kind=overlays.OVERLAY_IMAGE, rect_base=box, label="图片：stamp.png"
                )
            items = overlays.list_movable_objects(doc.doc, 0)
            assert len(items) == 1 and items[0].kind == overlays.OVERLAY_IMAGE
            assert len(doc.page(0).get_images(full=True)) == 1
            assert doc.page_text(0).strip() == ""

            obj = items[0]
            with doc.edit() as d:
                assert overlays.move_objects(d, [obj], -40.0, -60.0) == 1
            moved = overlays.list_movable_objects(doc.doc, 0)[0]
            assert moved.rect == pytest.approx((280, 560, 430, 640), abs=0.5)
            assert len(doc.page(0).get_images(full=True)) == 1

            # 删除后内容流被移除，图片渲染不再出现
            before_pix = bytes(doc.render_page(0, 1.0).samples)
            with doc.edit() as d:
                assert overlays.delete_objects(d, [moved]) == 1
            assert overlays.list_movable_objects(doc.doc, 0) == []
            after_pix = bytes(doc.render_page(0, 1.0).samples)
            assert before_pix != after_pix
            doc.save(path)
        finally:
            doc.close()

    def test_clamp_keeps_objects_inside_page(self):
        """移动范围被裁剪在页面内（整组不会越出页面）。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            box = pymupdf.Rect(*TEXT_BOX)
            with doc.edit() as d:
                page = d[0]
                before = overlays.content_xrefs(page)
                assert annotations.add_text_box(page, box, "边界测试", font_label="微软雅黑", fontsize=16)
                overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_TEXT, rect_base=box, label="文字")
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            width, height = doc.page_size(0)

            with doc.edit() as d:
                assert overlays.move_objects(d, [obj], 100000.0, 100000.0) == 1
            moved = overlays.list_movable_objects(doc.doc, 0)[0]
            assert moved.rect[2] == pytest.approx(width, abs=0.1)
            assert moved.rect[3] == pytest.approx(height, abs=0.1)
            assert moved.rect[0] >= 0 and moved.rect[1] >= 0

            with doc.edit() as d:
                assert overlays.move_objects(d, [moved], -100000.0, -100000.0) == 1
            back = overlays.list_movable_objects(doc.doc, 0)[0]
            assert back.rect[0] == pytest.approx(0.0, abs=0.1)
            assert back.rect[1] == pytest.approx(0.0, abs=0.1)

            # 已在边界时继续外推：不产生位移（返回 0，便于调用方不产生撤销步骤）
            with doc.edit() as d:
                assert overlays.move_objects(d, [back], -50.0, -50.0) == 0
        finally:
            doc.close()

    def test_multi_object_move_uses_single_delta(self):
        """一次移动（多选）对多个对象使用同一位移，取交集裁剪。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                page = d[0]
                for index, box in enumerate((pymupdf.Rect(40, 40, 140, 90), pymupdf.Rect(300, 400, 400, 450))):
                    before = overlays.content_xrefs(page)
                    assert annotations.add_text_box(page, box, f"对象{index}", font_label="微软雅黑", fontsize=14)
                    overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_TEXT, rect_base=box, label="文字")
            items = overlays.list_movable_objects(doc.doc, 0)
            assert len(items) == 2
            # 第一个对象最靠左（x0=40）：整组共同位移的 x 下限为 -40
            assert overlays.clamp_delta(doc.doc, items, -50.0, 0.0)[0] == pytest.approx(-40.0, abs=1e-9)
            with doc.edit() as d:
                assert overlays.move_objects(d, items, -50.0, 10.0) == 2
            moved = overlays.list_movable_objects(doc.doc, 0)
            assert moved[0].rect[0] == pytest.approx(0.0, abs=0.05)      # x 被裁剪到页边界
            assert moved[0].rect[1] == pytest.approx(50.0, abs=0.05)     # y 正常移动
            assert moved[1].rect[0] == pytest.approx(260.0, abs=0.05)
            assert moved[1].rect[1] == pytest.approx(410.0, abs=0.05)
        finally:
            doc.close()


# ======================================================================
# 核心层：本软件批注可选中 / 移动 / 删除；第三方批注不可
# ======================================================================
class TestCoreAnnotationObjects:
    def _doc_with_annots(self) -> PdfDocument:
        """新建一页文档并插入高亮 / 手绘 / 矩形 / 椭圆 / 直线 / 便签 六种本软件批注。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            page = d[0]
            page.insert_text((72, 100), "HIGHLIGHT ME", fontname="helv", fontsize=18)
            annotations.add_highlight(page, [pymupdf.Rect(60, 84, 240, 104)], content="核心高亮")
            annotations.add_ink(page, [[(100, 300), (150, 340), (200, 300)]])
            annotations.add_shape(page, "rect", (100, 400), (220, 470))
            annotations.add_shape(page, "ellipse", (300, 400), (420, 470))
            annotations.add_shape(page, "line", (100, 600), (240, 660))
            annotations.add_note(page, (300, 600), "核心便签")
        return doc

    def test_own_annotations_listed_and_movable(self):
        """本软件批注全部可被列出、可平移（含高亮 QuadPoints / 手绘 InkList / 直线 L）。"""
        doc = self._doc_with_annots()
        try:
            items = overlays.list_movable_objects(doc.doc, 0)
            kinds = sorted(obj.kind for obj in items)
            assert kinds == sorted(["highlight", "ink", "rect", "ellipse", "line", "note"])
            assert all(obj.source == overlays.SOURCE_ANNOT for obj in items)
            assert all(obj.ident for obj in items), "批注对象应带 /NM 唯一标识"

            for obj in items:
                rect_before = obj.rect
                with doc.edit() as d:
                    assert overlays.move_objects(d, [obj], 20.0, 12.0) == 1, f"{obj.kind} 未能移动"
                fresh = [o for o in overlays.list_movable_objects(doc.doc, 0) if o.key == obj.key]
                assert len(fresh) == 1, f"{obj.kind} 移动后丢失"
                assert fresh[0].rect == pytest.approx(
                    tuple(v + d for v, d in zip(rect_before, (20, 12, 20, 12))), abs=0.6
                ), f"{obj.kind} 平移量不符"

            # 高亮的 /QuadPoints 与直线的 /L 都应同步平移（否则渲染仍停在原处）
            for annot in doc.page(0).annots():
                kind = annot.type[1]
                if kind == "Highlight":
                    kind_key, value = doc.doc.xref_get_key(annot.xref, "QuadPoints")
                    assert kind_key == "array" and value.startswith("[")
                    numbers = [float(v) for v in value.strip("[]").split()]
                    assert numbers[0] == pytest.approx(80.0, abs=1.0)
                if kind == "Line":
                    kind_key, value = doc.doc.xref_get_key(annot.xref, "L")
                    numbers = [float(v) for v in value.strip("[]").split()]
                    assert numbers[0] == pytest.approx(120.0, abs=1.0)
            # 渲染结果确实变化（批注真的动了）
            render_after = bytes(doc.render_page(0, 1.0).samples)
            with doc.edit() as d:
                target = overlays.list_movable_objects(doc.doc, 0)
                assert overlays.delete_objects(d, target) == 6
            assert bytes(doc.render_page(0, 1.0).samples) != render_after
            assert annotations.list_annotations(doc.doc) == []
        finally:
            doc.close()

    def test_foreign_annotations_not_listed(self, workdir):
        """第三方批注不会被列为可移动对象，即使框选也不应被选中 / 删除。"""
        path = make_transparent_annotation_pdf(os.path.join(workdir, "foreign.pdf"), count=2)
        doc = PdfDocument()
        try:
            doc.open(path)
            for page_index in range(doc.page_count):
                assert overlays.list_movable_objects(doc.doc, page_index) == []
            # 即便强行删除也删不掉（身份校验）
            assert overlays.delete_objects(doc.doc, [
                MovableObject(key=(overlays.SOURCE_ANNOT, 0, "x"), page_index=0, kind="note",
                              label="伪造", rect=(0, 0, 10, 10), source=overlays.SOURCE_ANNOT,
                              ident="x", xref=999999)
            ]) == 0
            assert len(annotations.list_annotations(doc.doc)) == 2, "第三方批注不应被删除"
        finally:
            doc.close()

    def test_original_text_and_content_untouched(self):
        """文档原有文字 / 图形不可选中；新增对象删除后原有内容完好。"""
        doc = PdfDocument()
        try:
            doc.open(SAMPLE_ZH)
            original_text = doc.page_text(0)
            assert overlays.list_movable_objects(doc.doc, 0) == []
            with doc.edit() as d:
                page = d[0]
                before = overlays.content_xrefs(page)
                assert annotations.add_text_box(
                    page, pymupdf.Rect(*TEXT_BOX), "新增对象", font_label="微软雅黑", fontsize=16
                )
                overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_TEXT,
                                         rect_base=pymupdf.Rect(*TEXT_BOX), label="文字")
            items = overlays.list_movable_objects(doc.doc, 0)
            assert len(items) == 1
            with doc.edit() as d:
                assert overlays.delete_objects(d, items) == 1
            assert doc.page_text(0) == original_text, "删除新增对象不应影响原有文字"
            assert overlays.list_movable_objects(doc.doc, 0) == []
        finally:
            doc.close()


# ======================================================================
# 核心层：旋转页面对齐
# ======================================================================
class TestCoreRotation:
    def test_rotated_page_display_rect_and_move(self):
        """旋转后：显示坐标选区仍与对象对齐，拖动位移方向正确。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                page = d[0]
                box = pymupdf.Rect(*TEXT_BOX)
                before = overlays.content_xrefs(page)
                assert annotations.add_text_box(page, box, "旋转对齐", font_label="微软雅黑", fontsize=16)
                overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_TEXT, rect_base=box, label="文字")
            base_items = overlays.list_movable_objects(doc.doc, 0)
            assert base_items[0].rect == pytest.approx(TEXT_BOX, abs=0.01)

            doc.rotate_pages([0], 90)
            rotated = overlays.list_movable_objects(doc.doc, 0)[0]
            width, height = doc.page_size(0)
            x0, y0, x1, y1 = rotated.rect
            assert width == pytest.approx(841.89, abs=0.1) and height == pytest.approx(595.28, abs=0.1)
            # 90° 旋转：显示矩形 = 原矩形转置（宽高互换），且仍在页面内
            assert (x1 - x0) == pytest.approx(TEXT_BOX[3] - TEXT_BOX[1], abs=0.2)
            assert (y1 - y0) == pytest.approx(TEXT_BOX[2] - TEXT_BOX[0], abs=0.2)
            assert 0 <= x0 and x1 <= width and 0 <= y0 and y1 <= height

            # 在旋转后的显示坐标上命中
            assert overlays.hit_test([rotated], ((x0 + x1) / 2, (y0 + y1) / 2)) is not None
            with doc.edit() as d:
                assert overlays.move_objects(d, [rotated], 20.0, 12.0) == 1
            moved = overlays.list_movable_objects(doc.doc, 0)[0]
            assert moved.rect == pytest.approx((x0 + 20, y0 + 12, x1 + 20, y1 + 12), abs=0.5)
        finally:
            doc.close()


# ======================================================================
# 核心层：实时编辑（拖动）语义
# ======================================================================
class TestLiveEditSemantics:
    def test_live_edit_single_undo_step_and_cancel(self):
        """实时编辑：过程可多次修改，提交只产生一步撤销；取消则完全恢复。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            depth0 = doc.undo_depth
            assert doc.begin_live_edit() is True
            with pytest.raises(Exception):
                # 实时编辑期间禁止再进 edit()，避免插入多余的撤销步骤
                with doc.edit():
                    pass
            for _ in range(3):
                doc.doc.new_page()          # 制造内容变化（实时编辑期间可反复修改）
                assert doc.touch_live_edit() is True
            assert doc.is_live_editing and doc.is_dirty
            assert doc.commit_live_edit() is True
            assert not doc.is_live_editing
            assert doc.undo_depth == depth0 + 1, "整次实时编辑应只产生一步撤销"
            assert doc.page_count == 4
            assert doc.undo() is True and doc.page_count == 1
            assert doc.redo() is True and doc.page_count == 4

            # 取消：不产生撤销步骤、脏标记保持原样
            doc.undo()
            assert doc.page_count == 1
            clean_depth = doc.undo_depth
            dirty_before = doc.is_dirty
            assert doc.begin_live_edit() is True
            doc.doc.new_page()
            doc.touch_live_edit()
            assert doc.cancel_live_edit() is True
            assert doc.page_count == 1
            assert doc.undo_depth == clean_depth
            assert doc.is_dirty == dirty_before
        finally:
            doc.close()

    def test_live_edit_without_change_is_noop(self):
        """没有触碰文档就提交：不占撤销步骤、不清空重做栈、不改变脏状态。"""
        doc = PdfDocument()
        try:
            doc.new_blank()
            with doc.edit() as d:
                d[0].insert_text((72, 100), "X", fontname="helv", fontsize=12)
            depth = doc.undo_depth
            assert doc.undo() is True and doc.can_redo
            redo_depth = doc.undo_depth
            assert doc.begin_live_edit() is True
            assert doc.commit_live_edit() is False
            assert doc.undo_depth == redo_depth
            assert doc.can_redo, "无变化的实时编辑不应清空重做栈"
            assert depth == 1
        finally:
            doc.close()


# ======================================================================
# GUI：点选 / 拖动 / 框选 / 删除 / 微调
# ======================================================================
class TestGuiObjectSelection:
    def test_click_selects_overlay_and_status(self, qapp, window, hooks):
        """插入文字后自动切回“选择”工具，点击新文字可选中并显示橙色选中框信息。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        assert window._tool == "select", "文字工具插入成功后应自动切回选择工具"
        assert window._tool_actions["select"].isChecked()
        assert "添加文字" in window._status_label.text(), "状态栏应保留添加文字的结果提示"
        assert "选择" in window._status_label.text(), "状态栏应提示可用“选择”工具拖动 / 框选 / 删除"
        assert window._annotations.count() == 0, "文字写入内容流，不应出现在批注面板"
        assert window._selected_objects == []

        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        obj = window._selected_objects[0]
        assert obj.kind == overlays.OVERLAY_TEXT and "拖动我" in obj.label
        assert "已选中" in window._status_label.text()
        # 画布上有选中框（主窗口下发的标记）
        marks = window._page_view.canvas().selection_marks()
        assert len(marks) == 1 and marks[0][0] == 0
        assert marks[0][1].x() == pytest.approx(TEXT_BOX[0], abs=0.5)

        # 点击空白处取消选择，同时仍把页面设为当前页
        window._current_page = 0
        click_canvas(window, 0, 500, 700)
        assert window._selected_objects == []
        assert "已取消选择" in window._status_label.text()
        assert window._page_view.current_page() == 0

    def test_drag_moves_text_live_and_single_undo(self, qapp, window, hooks):
        """拖动已选中的文字：过程中实时移动（真实渲染），松手只产生一步撤销。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        before = text_object(window).rect
        undo_before = window.document.undo_depth

        press_canvas(window, 0, 150, 520)
        # 第一步移动超过 3px 阈值后开始实时拖动
        for step in range(1, 5):
            move_canvas(window, 0, 150 + 20 * step, 520 + 10 * step)
            if step == 2:
                mid = text_object(window).rect
                assert mid[0] > before[0] + 10, "拖动过程中对象应实时跟随鼠标移动"
                assert mid[1] > before[1] + 5
        # 拖动过程中还没有占用撤销步骤
        assert window.document.undo_depth == undo_before
        release_canvas(window, 0, 230, 560)

        after = text_object(window).rect
        assert after == pytest.approx(tuple(v + d for v, d in zip(before, (80, 40, 80, 40))), abs=2.0)
        assert window.document.is_dirty
        assert window.document.undo_depth == undo_before + 1, "松手后应只多出一步撤销"
        assert "已移动" in window._status_label.text()
        # 页面文字真的被搬走（内容流平移生效）
        assert "拖动我" in window.document.page_text(0)

        # 一次 Ctrl+Z 回到拖动前
        window.act_undo.trigger()
        qapp.processEvents()
        assert text_object(window).rect == pytest.approx(before, abs=0.6)
        assert window.document.undo_depth == undo_before

    def test_drag_cancelled_with_escape(self, qapp, window, hooks):
        """拖动中按 Esc：对象回到原位，不产生撤销步骤。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        before = text_object(window).rect
        undo_before = window.document.undo_depth
        canvas = window._page_view.canvas()

        press_canvas(window, 0, 150, 520)
        move_canvas(window, 0, 200, 560)
        move_canvas(window, 0, 240, 600)
        assert canvas._obj_dragging
        assert text_object(window).rect[0] > before[0] + 20
        QTest.keyClick(canvas, Qt.Key_Escape)
        qapp.processEvents()
        assert not canvas._obj_dragging
        assert text_object(window).rect == pytest.approx(before, abs=0.6)
        assert window.document.undo_depth == undo_before
        assert "已取消移动" in window._status_label.text()
        assert len(window._selected_objects) == 1, "取消拖动后选区应保留"
        release_canvas(window, 0, 240, 600)
        assert text_object(window).rect == pytest.approx(before, abs=0.6)

    def test_two_consecutive_drags_accumulate(self, qapp, window, hooks):
        """连续两次拖动同一文字（第二次反向）：累计位移正确（真实渲染同步）、每次一步撤销。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        before = text_object(window).rect
        start_box = rendered_text_rect(window.document, "拖动我")
        undo_before = window.document.undo_depth

        drag_canvas(window, 0, 150, 520, 230, 560)
        mid = text_object(window).rect
        assert mid == pytest.approx(tuple(v + d for v, d in zip(before, (80, 40, 80, 40))), abs=2.0)
        assert window.document.undo_depth == undo_before + 1

        # 第二次拖动：反方向（dy 为负），验证平移矩阵的符号换算
        anchor_x, anchor_y = (mid[0] + mid[2]) / 2, (mid[1] + mid[3]) / 2
        drag_canvas(window, 0, anchor_x, anchor_y, anchor_x - 30, anchor_y - 20)
        after = text_object(window).rect
        assert after == pytest.approx(tuple(v + d for v, d in zip(mid, (-30, -20, -30, -20))), abs=2.0)
        assert window.document.undo_depth == undo_before + 2
        # 真实渲染位置 = 初始 + (80-30, 40-20)
        assert tuple(rendered_text_rect(window.document, "拖动我")) == pytest.approx(
            (start_box.x0 + 50, start_box.y0 + 20, start_box.x1 + 50, start_box.y1 + 20), abs=1.5
        )

        # 两次撤销回到原位
        window.act_undo.trigger()
        qapp.processEvents()
        assert text_object(window).rect == pytest.approx(mid, abs=0.6)
        window.act_undo.trigger()
        qapp.processEvents()
        assert text_object(window).rect == pytest.approx(before, abs=0.6)
        assert window.document.undo_depth == undo_before

    def test_rubber_band_multi_select_and_group_drag(self, qapp, window, hooks):
        """空白处拖出选框：选中相交的多个对象，可整组一起移动。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        insert_text(window, hooks, qapp, 260, 500, text="第二个对象")
        select_tool(window, qapp)
        assert len(objects_of(window)) == 2

        canvas = window._page_view.canvas()
        # 框选范围避开样例页原有表格文字行（y<=488），只框新插入的两个文字对象
        drag_canvas(window, 0, 40, 505, 480, 600, steps=5)  # 505 起手：避开新增的“原有表格”图形（其 bbox 到 y=500）
        assert len(window._selected_objects) == 2, "框选应同时选中两个文字对象"
        assert "已选中 2 个对象" in window._status_label.text()
        assert len(canvas.selection_marks()) == 2

        rects_before = sorted(obj.rect for obj in objects_of(window))
        # 在其中一个对象上按住拖动 → 整组一起移动
        anchor = window._selected_objects[0].rect
        drag_canvas(window, 0, (anchor[0] + anchor[2]) / 2, (anchor[1] + anchor[3]) / 2,
                    (anchor[0] + anchor[2]) / 2 + 30, (anchor[1] + anchor[3]) / 2 + 20)
        rects_after = sorted(obj.rect for obj in objects_of(window))
        for old, new in zip(rects_before, rects_after):
            assert new == pytest.approx(tuple(v + d for v, d in zip(old, (30, 20, 30, 20))), abs=2.0)
        assert len(window._selected_objects) == 2

    def test_rubber_band_empty_clears_selection(self, qapp, window, hooks):
        """框选空区域：清空已有选择。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        # 样例页 220~300 的空白区域（不含原有文字行，也不含新插入对象）
        drag_canvas(window, 0, 200, 220, 300, 300, steps=4)
        assert window._selected_objects == []
        assert "已取消选择" in window._status_label.text()

    def test_shift_click_adds_and_removes(self, qapp, window, hooks):
        """Shift + 点击加选 / 减选。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        insert_text(window, hooks, qapp, 260, 500, text="第二个对象")
        select_tool(window, qapp)

        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        click_canvas(window, 0, 320, 520, Qt.ShiftModifier)
        assert len(window._selected_objects) == 2, "Shift + 点击应加选"
        click_canvas(window, 0, 150, 520, Qt.ShiftModifier)
        assert len(window._selected_objects) == 1, "Shift + 再点已选中对象应减选"
        assert window._selected_objects[0].rect[0] == pytest.approx(260.0, abs=1.0)

    def test_delete_key_and_backspace(self, qapp, window, hooks):
        """Delete / Backspace 一次删除全部选中对象，并可用 Ctrl+Z 恢复。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        insert_text(window, hooks, qapp, 260, 500, text="第二个对象")
        select_tool(window, qapp)
        # 框选范围避开样例页原有表格文字行（y<=488）
        drag_canvas(window, 0, 40, 505, 480, 600, steps=5)  # 505 起手：避开新增的“原有表格”图形（其 bbox 到 y=500）
        assert len(window._selected_objects) == 2
        original_text = window.document.page_text(0)
        undo_before = window.document.undo_depth
        canvas = window._page_view.canvas()

        key_click(canvas, Qt.Key_Delete)
        assert objects_of(window) == []
        assert window._selected_objects == []
        assert window._page_view.canvas().selection_marks() == []
        assert "已删除 2 个对象" in window._status_label.text()
        assert window.document.undo_depth == undo_before + 1, "删除应只产生一步撤销"
        assert "拖动我" not in window.document.page_text(0)
        assert "示例报告" in window.document.page_text(0), "原有页面文字不应被删除"

        window.act_undo.trigger()
        qapp.processEvents()
        assert len(objects_of(window)) == 2
        assert window.document.page_text(0) == original_text

        # Backspace 等价
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        key_click(canvas, Qt.Key_Backspace)
        assert len(objects_of(window)) == 1
        assert "已删除 1 个对象" in window._status_label.text()

    def test_delete_without_selection_keeps_page(self, qapp, window, hooks):
        """没有选中对象时按 Delete：不误删页面、不产生撤销步骤。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        select_tool(window, qapp)
        pages_before = window.document.page_count
        undo_before = window.document.undo_depth
        key_click(window._page_view.canvas(), Qt.Key_Delete)
        assert window.document.page_count == pages_before
        assert window.document.undo_depth == undo_before

    def test_arrow_nudge_steps(self, qapp, window, hooks):
        """方向键每次移动 1pt，Shift + 方向键 10pt，且走统一撤销。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        before = text_object(window).rect
        canvas = window._page_view.canvas()

        key_click(canvas, Qt.Key_Right)
        assert text_object(window).rect == pytest.approx(tuple(v + d for v, d in zip(before, (1, 0, 1, 0))), abs=0.3)
        key_click(canvas, Qt.Key_Down)
        assert text_object(window).rect == pytest.approx(tuple(v + d for v, d in zip(before, (1, 1, 1, 1))), abs=0.3)
        key_click(canvas, Qt.Key_Left, Qt.ShiftModifier)
        assert text_object(window).rect == pytest.approx(tuple(v + d for v, d in zip(before, (-9, 1, -9, 1))), abs=0.3)
        key_click(canvas, Qt.Key_Up, Qt.ShiftModifier)
        assert text_object(window).rect == pytest.approx(tuple(v + d for v, d in zip(before, (-9, -9, -9, -9))), abs=0.3)
        # 4 次微调 = 4 步撤销，逐步撤销可回到原位
        window.act_undo.trigger()
        qapp.processEvents()
        assert text_object(window).rect == pytest.approx(tuple(v + d for v, d in zip(before, (-9, 1, -9, 1))), abs=0.3)

    def test_nudge_stops_at_page_edge(self, qapp, window, hooks):
        """微调到页面边界后不再移动，也不产生多余撤销步骤。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 1, 500)
        select_tool(window, qapp)
        obj = text_object(window)
        click_canvas(window, 0, (obj.rect[0] + obj.rect[2]) / 2, (obj.rect[1] + obj.rect[3]) / 2)
        canvas = window._page_view.canvas()
        for _ in range(6):
            key_click(canvas, Qt.Key_Left)
        assert text_object(window).rect[0] == pytest.approx(0.0, abs=0.1)
        depth = window.document.undo_depth
        key_click(canvas, Qt.Key_Left)
        assert window.document.undo_depth == depth
        assert "边界" in window._status_label.text()


# ======================================================================
# GUI：图片、批注、缩放、旋转
# ======================================================================
class TestGuiImageAnnotationSelection:
    def test_image_select_drag_and_delete(self, qapp, window, hooks):
        """图片 overlay：点击选中 → 拖动 → Delete 删除 → Ctrl+Z 恢复。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_image(window, qapp)
        assert len(window.document.page(0).get_images(full=True)) == 1
        select_tool(window, qapp)
        objs = objects_of(window)
        assert len(objs) == 1 and objs[0].kind == overlays.OVERLAY_IMAGE

        center = ((objs[0].rect[0] + objs[0].rect[2]) / 2, (objs[0].rect[1] + objs[0].rect[3]) / 2)
        click_canvas(window, 0, center[0], center[1])
        assert len(window._selected_objects) == 1
        assert "图片" in window._selected_objects[0].label

        before = objs[0].rect
        drag_canvas(window, 0, center[0], center[1], center[0] - 60, center[1] - 40)
        moved = objects_of(window)[0].rect
        assert moved == pytest.approx(tuple(v + d for v, d in zip(before, (-60, -40, -60, -40))), abs=2.0)
        assert len(window.document.page(0).get_images(full=True)) == 1

        key_click(window._page_view.canvas(), Qt.Key_Delete)
        assert objects_of(window) == []
        assert bytes(window.document.render_page(0, 1.0).samples) != b""
        window.act_undo.trigger()
        qapp.processEvents()
        assert len(objects_of(window)) == 1

    def test_annotation_select_move_delete(self, qapp, window, hooks):
        """本软件批注（矩形）可选中、可移动、可删除；第三方批注不可选中。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("shape")
        window._tools._shape_kind.setCurrentIndex(0)  # 矩形
        qapp.processEvents()
        drag_canvas(window, 0, 200, 300, 320, 370)
        assert window._annotations.count() == 1

        select_tool(window, qapp)
        objs = objects_of(window)
        assert len(objs) == 1 and objs[0].kind == "rect" and objs[0].source == overlays.SOURCE_ANNOT
        center = ((objs[0].rect[0] + objs[0].rect[2]) / 2, (objs[0].rect[1] + objs[0].rect[3]) / 2)
        click_canvas(window, 0, center[0], center[1])
        assert len(window._selected_objects) == 1 and "矩形" in window._selected_objects[0].label

        before = objs[0].rect
        drag_canvas(window, 0, center[0], center[1], center[0] + 40, center[1] + 25)
        moved = objects_of(window)[0].rect
        assert moved == pytest.approx(tuple(v + d for v, d in zip(before, (40, 25, 40, 25))), abs=2.0)

        key_click(window._page_view.canvas(), Qt.Key_Delete)
        assert objects_of(window) == []
        assert window._annotations.count() == 0
        window.act_undo.trigger()
        qapp.processEvents()
        assert window._annotations.count() == 1

    def test_foreign_annotation_cannot_be_selected(self, qapp, window, hooks, workdir):
        """第三方批注：框选 / 点击都选不中，Delete 也不会删掉它。"""
        path = make_transparent_annotation_pdf(os.path.join(workdir, "foreign_gui.pdf"), count=2)
        assert open_path(qapp, window, path)
        assert window._annotations.count() == 2
        select_tool(window, qapp)
        assert objects_of(window) == []
        drag_canvas(window, 0, 20, 20, 560, 780, steps=4)
        # 第 5 轮起原有文字行可被框选，但第三方批注仍然不可被选中
        assert all(obj.source in overlays.ORIG_SOURCES for obj in window._selected_objects), \
            "第三方批注不应被框选"
        assert objects_of(window) == []
        click_canvas(window, 0, 105, 205)
        assert not any(obj.source == overlays.SOURCE_ANNOT for obj in window._selected_objects), \
            "第三方批注不应被点击选中"
        key_click(window._page_view.canvas(), Qt.Key_Delete)
        assert window._annotations.count() == 2
        assert len(annotations.list_annotations(window.document.doc)) == 2

    def test_original_text_is_selectable(self, qapp, window, hooks):
        """原有文字行与原有矢量图形都可被“选择”工具整页框选（可点击 / 框选 / 拖动 / 删除）。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        select_tool(window, qapp)
        drag_canvas(window, 0, 10, 70, 585, 835, steps=2)
        selected = window._selected_objects
        assert selected, "整页框选应选中样例页原有的文字行"
        # 第 6 轮起：顶部色块也是可被选中的原有图形，框选起点落在其下方空白处（y=70）；
        # 框选除覆盖正文文字行外，还包含原有矢量图形（表格 / 页脚线）
        assert all(obj.source in overlays.ORIG_SOURCES for obj in selected)
        assert any(obj.source == overlays.SOURCE_TEXT and "第 1 章" in obj.text for obj in selected)
        assert any(obj.source == overlays.SOURCE_SHAPE for obj in selected)
        marks = window._page_view.canvas().selection_marks()
        assert len(marks) == len(selected)


class TestGuiZoomAndRotation:
    def test_drag_after_zoom_uses_page_units(self, qapp, window, hooks):
        """缩放到 200% 后拖动：位移按页面 pt 计算（与像素无关）。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        window._set_zoom(2.0)
        qapp.processEvents()
        assert window._page_view.canvas().zoom() == pytest.approx(2.0)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        before = text_object(window).rect
        drag_canvas(window, 0, 150, 520, 190, 545, steps=8)
        after = text_object(window).rect
        assert after == pytest.approx(tuple(v + d for v, d in zip(before, (40, 25, 40, 25))), abs=2.5)

    def test_rotate_page_keeps_selection_aligned(self, qapp, window, hooks):
        """旋转页面后：对象显示坐标随旋转更新，仍可点选与按正确方向拖动。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        window.rotate_pages(90)
        qapp.processEvents()
        assert window.document.page(0).rotation == 90

        objs = objects_of(window)
        assert len(objs) == 1
        rect = objs[0].rect
        width, height = window.document.page_size(0)
        assert width > height, "旋转后页面宽高应互换"
        assert 0 <= rect[0] and rect[2] <= width and 0 <= rect[1] and rect[3] <= height

        center = ((rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2)
        click_canvas(window, 0, center[0], center[1])
        assert len(window._selected_objects) == 1
        # 选中框（显示坐标）与对象矩形一致
        marks = window._page_view.canvas().selection_marks()
        assert len(marks) == 1
        assert (marks[0][1].x(), marks[0][1].y()) == pytest.approx((rect[0], rect[1]), abs=0.5)

        drag_canvas(window, 0, center[0], center[1], center[0] + 24, center[1] + 12, steps=8)
        moved = objects_of(window)[0].rect
        assert moved == pytest.approx((rect[0] + 24, rect[1] + 12, rect[2] + 24, rect[3] + 12), abs=3.0)

    def test_insert_text_on_rotated_page_lands_where_clicked(self, qapp, window, hooks):
        """旋转后的页面：新插入文字的实际位置落在用户点击的文本框内（坐标换算正确）。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        window._thumbnails.select_pages([0])
        select_tool(window, qapp)
        window.rotate_pages(90)
        qapp.processEvents()
        assert window.document.page(0).rotation == 90

        insert_text(window, hooks, qapp, 100, 300, text="旋转页点击文字")
        objs = [obj for obj in objects_of(window) if obj.kind == overlays.OVERLAY_TEXT]
        assert len(objs) == 1
        rect = objs[0].rect          # 显示坐标下的对象框
        page = window.document.page(0)
        blocks = [b for b in page.get_text("blocks") if "旋转页点击文字" in "".join(b[4].split())]
        assert blocks, "旋转页面上的文字未写入"
        # get_text 返回未旋转页面坐标：换算到显示坐标后应落在用户点击的选框内
        drawn = pymupdf.Rect(blocks[0][:4]) * page.rotation_matrix
        assert rect[0] - 1.0 <= drawn.x0 <= rect[2] + 1.0, "文字实际位置不在点击的文本框内"
        assert rect[1] - 1.0 <= drawn.y0 <= rect[3] + 1.0


# ======================================================================
# GUI：与其他功能的兼容
# ======================================================================
class TestGuiCompatibility:
    def test_selection_cleared_when_switching_tool(self, qapp, window, hooks):
        """切换到其它工具时清空对象选区，且不影响工具切换 / Esc 行为。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        window._set_tool("ink")
        qapp.processEvents()
        assert window._selected_objects == []
        assert window._page_view.canvas().selection_marks() == []
        assert window._tool == "ink"
        QTest.keyClick(window, Qt.Key_Escape)
        qapp.processEvents()
        assert window._tool == "select"
        assert "已返回浏览模式" in window._status_label.text()

    def test_selection_follows_document_changes(self, qapp, window, hooks):
        """撤销 / 删除对象后选区自动收敛（不残留失效选中项）。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        # 撤销那次文字插入：对象消失，选区自动清空
        window.act_undo.trigger()
        qapp.processEvents()
        assert objects_of(window) == []
        assert window._selected_objects == []
        assert window._page_view.canvas().selection_marks() == []

    def test_insert_tools_keep_working_after_select_tool(self, qapp, window, hooks):
        """对象编辑与既有插入工具互不干扰（文字 / 图片 / 高亮仍正常）。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        # 直接切到高亮工具继续画 → 选区清空、批注增加
        window._set_tool("highlight")
        qapp.processEvents()
        drag_canvas(window, 0, 40, 95, 540, 200)
        assert window._annotations.count() == 1
        assert window._tool == "highlight"
        assert window._selected_objects == []
        # 新批注同样可被“选择”工具选中
        select_tool(window, qapp)
        assert len(objects_of(window)) == 2

    def test_select_panel_hints_mention_features(self, qapp, window):
        """右侧面板 / 工具标题 / 工具栏提示都说明了拖动、框选与删除能力。"""
        from PySide6.QtWidgets import QLabel

        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("select")
        qapp.processEvents()
        panel_texts = " ".join(label.text() for label in window._tools.findChildren(QLabel))
        for keyword in ("拖动", "框选", "Delete", "方向键", "Esc"):
            assert keyword in panel_texts, f"选择工具面板缺少“{keyword}”说明"
        assert "拖动" in window._tool_actions["select"].toolTip()
        assert "拖动" in window._tool_title("select")
        assert "拖动" in window._status_label.text() or "当前工具" in window._status_label.text()

    def test_save_and_reopen_then_move(self, qapp, window, hooks, workdir):
        """保存 → 重新打开 → 仍可用“选择”工具拖动新打开文档里的对象。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        target = os.path.join(workdir, "round3_save.pdf")
        window.document.save(target)
        window._after_save(target)
        qapp.processEvents()
        assert not window.document.is_dirty

        assert open_path(qapp, window, target)
        select_tool(window, qapp)
        objs = objects_of(window)
        assert len(objs) == 1 and "拖动我" in objs[0].label
        center = ((objs[0].rect[0] + objs[0].rect[2]) / 2, (objs[0].rect[1] + objs[0].rect[3]) / 2)
        click_canvas(window, 0, center[0], center[1])
        assert len(window._selected_objects) == 1
        before = objs[0].rect
        drag_canvas(window, 0, center[0], center[1], center[0] + 30, center[1] + 18)
        after = objects_of(window)[0].rect
        assert after == pytest.approx(tuple(v + d for v, d in zip(before, (30, 18, 30, 18))), abs=2.0)

    def test_page_reorder_does_not_break_objects(self, qapp, window, hooks, workdir):
        """页序变化后按新页重新扫描即可（对象列表与页面保持一致）。"""
        path = make_numbered_pdf(os.path.join(workdir, "reorder.pdf"), count=2)
        assert open_path(qapp, window, path)
        insert_text(window, hooks, qapp, 90, 500)
        assert len(objects_of(window, 0)) == 1 and objects_of(window, 1) == []
        window.document.reorder_pages([1, 0])
        window._after_document_changed()
        qapp.processEvents()
        assert len(objects_of(window, 0)) == 0
        assert len(objects_of(window, 1)) == 1
