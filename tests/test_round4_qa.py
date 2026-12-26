"""第 4 轮 QA 独立复核补充测试（v1.3.0 对象排版工具）。

这里由 QA（Edward）在工程师自报 400 passed 的基础上，用全新视角针对风险点补充用例：

- 吸附边界漂移（拖到页面边界再拖回，绝对位移补偿是否残留误差）；
- 对齐 / 分布在旋转页、跨页多选、单对象 / 两对象分布（无操作）；
- 吸附多对象组、以及“已经对齐”时不应反向吸回（SNAP_LEAVE_EPS）；
- 高亮 / 便签批注的“填充色”字段不适用（不应崩溃或无效写入）；
- 合成斜体文字仍可提取（保存重开仍成立）；
- 图层显隐在保存 / 重新打开后是否持久；
- 锁定对象拖动被阻止；删除对象后字数统计更新。

核心层用例不依赖 Qt；GUI 用例依赖真实窗口（沿用 conftest 的 qapp/window/hooks 夹具）。
"""

from __future__ import annotations

import os

import pymupdf
import pytest
from PySide6.QtWidgets import QApplication

from pdf_editor.core import annotations, overlays
from pdf_editor.core.document import PdfDocument

TEXT_BOX = (90.0, 500.0, 270.0, 560.0)


def _add_text(page: pymupdf.Page, box, text: str, *,
              fontsize: float = 12.0, color: str = "#1F2328") -> None:
    """写入一个带完整元数据标记的文字 overlay（与 test_round4 同构，避免跨文件耦合）。"""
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


def _three_texts_doc() -> PdfDocument:
    doc = PdfDocument()
    doc.new_blank()
    boxes = (
        pymupdf.Rect(50, 100, 150, 160),
        pymupdf.Rect(200, 120, 320, 180),
        pymupdf.Rect(400, 90, 500, 150),
    )
    with doc.edit() as d:
        for index, box in enumerate(boxes):
            _add_text(d[0], box, f"对象{index}")
    return doc


# ======================================================================
# 核心层：对齐 / 分布在旋转页、跨页
# ======================================================================
class TestCoreAlignRotatedCrossPage:
    def test_align_left_on_rotated_page(self):
        """90° 旋转页上左对齐：显示坐标下左缘一致。"""
        doc = pymupdf.open()
        page = doc.new_page(width=595.28, height=841.89)
        page.set_rotation(90)
        for i, box in enumerate(
            (pymupdf.Rect(50, 100, 150, 160), pymupdf.Rect(200, 120, 320, 180),
             pymupdf.Rect(400, 90, 500, 150))
        ):
            _add_text(page, box, f"R{i}")
        items = overlays.list_movable_objects(doc, 0)
        assert len(items) == 3
        assert overlays.align_objects(doc, items, "left") == 2
        fresh = overlays.list_movable_objects(doc, 0)
        x0s = [o.rect[0] for o in fresh]
        assert max(x0s) - min(x0s) == pytest.approx(0.0, abs=0.05)
        doc.close()

    def test_align_cross_page_independent(self):
        """跨页多选：各页独立成组对齐（另一页不受影响）。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            _add_text(d[0], pymupdf.Rect(50, 100, 150, 160), "P0A")
            _add_text(d[0], pymupdf.Rect(200, 100, 300, 160), "P0B")
            d.new_page()  # 通过文档新建页（PdfDocument.edit 下的 raw doc）
            _add_text(d[1], pymupdf.Rect(300, 100, 400, 160), "P1A")
            _add_text(d[1], pymupdf.Rect(420, 100, 520, 160), "P1B")
        all_items = overlays.list_movable_objects(doc.doc, 0) + overlays.list_movable_objects(doc.doc, 1)
        assert len(all_items) == 4
        moved = overlays.align_objects(doc.doc, all_items, "left")
        assert moved == 2  # 两页各移动一个
        p0 = overlays.list_movable_objects(doc.doc, 0)
        p1 = overlays.list_movable_objects(doc.doc, 1)
        assert max(o.rect[0] for o in p0) - min(o.rect[0] for o in p0) == pytest.approx(0.0, abs=0.05)
        assert max(o.rect[0] for o in p1) - min(o.rect[0] for o in p1) == pytest.approx(0.0, abs=0.05)
        doc.close()

    def test_single_object_align_and_distribute_noop(self):
        """单对象对齐 / 分布均不移动。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            _add_text(d[0], pymupdf.Rect(50, 50, 150, 110), "单")
        items = overlays.list_movable_objects(doc.doc, 0)
        assert overlays.align_objects(doc.doc, items, "left") == 0
        assert overlays.distribute_objects(doc.doc, items, "horizontal") == 0
        doc.close()


# ======================================================================
# 核心层：吸附（多对象组 + 离开对齐）
# ======================================================================
class TestCoreSnapExtra:
    def test_snap_group_right_edge(self):
        """拖动整组两个对象：组右缘吸附到第三个对象左缘。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            _add_text(d[0], pymupdf.Rect(100, 100, 150, 150), "A")
            _add_text(d[0], pymupdf.Rect(160, 100, 210, 150), "B")
            _add_text(d[0], pymupdf.Rect(300, 100, 350, 150), "C")
        a, b, c = overlays.list_movable_objects(doc.doc, 0)
        # 组右缘 = 210；C 左缘 = 300；右移 92pt → 302，距 300 差 2 → 吸附回 90
        dx, dy, guides = overlays.snap_offset(doc.doc, [a, b], 92.0, 0.0, 5.0)
        assert dx == pytest.approx(90.0)
        assert dy == pytest.approx(0.0)
        assert ("v", 300.0) in guides
        doc.close()

    def test_snap_no_rebind_when_already_aligned(self):
        """对象已与另一对象边缘对齐时，再拖动不应反向吸回（避免“粘住”）。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            _add_text(d[0], pymupdf.Rect(100, 100, 200, 150), "A")   # 右缘 200
            _add_text(d[0], pymupdf.Rect(200, 100, 300, 150), "B")   # 左缘 200
        a, _b = overlays.list_movable_objects(doc.doc, 0)
        dx, dy, guides = overlays.snap_offset(doc.doc, [a], -10.0, 0.0, 5.0)
        assert dx == pytest.approx(-10.0)
        assert guides == []
        doc.close()


# ======================================================================
# 核心层：批注“填充色不适用”（高亮 / 便签）
# ======================================================================
class TestCoreAnnotStyleNoFill:
    def test_highlight_fill_not_applicable(self):
        """高亮批注：无填充，应用填充不应崩溃，对象保持高亮类型。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            assert annotations.add_highlight(d[0], [pymupdf.Rect(100, 100, 200, 150)])
        obj = overlays.list_movable_objects(doc.doc, 0)[0]
        assert obj.kind == "highlight"
        props = overlays.get_object_properties(doc.doc, obj)
        assert props["stroke"] != ""          # 高亮颜色应读出
        assert props["fill"] == ""            # 高亮无填充
        with doc.edit() as d:
            ok = overlays.set_object_annot_style(
                d, obj, stroke="#ff0000", fill="#0000ff", width=2.0, opacity=0.5,
            )
        # 不崩溃即可；返回 True/False 皆可（PyMuPDF 对高亮 fill 静默忽略或抛错被捕获）
        fresh = overlays.list_movable_objects(doc.doc, 0)
        assert len(fresh) == 1 and fresh[0].kind == "highlight"
        doc.close()

    def test_note_fill_not_applicable(self):
        """便签批注：无填充，应用描边 / 填充不应崩溃，便签仍存在。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            assert annotations.add_note(d[0], (200, 200), "便签内容")
        obj = overlays.list_movable_objects(doc.doc, 0)[0]
        assert obj.kind == "note"
        props = overlays.get_object_properties(doc.doc, obj)
        assert props["stroke"] != ""
        assert props["fill"] == ""
        with doc.edit() as d:
            overlays.set_object_annot_style(
                d, obj, stroke="#00ff00", fill="#ff00ff", width=1.5, opacity=0.8,
            )
        fresh = overlays.list_movable_objects(doc.doc, 0)
        assert len(fresh) == 1 and fresh[0].kind == "note"
        doc.close()


# ======================================================================
# 核心层：合成斜体文字可提取
# ======================================================================
class TestCoreItalicExtractable:
    def test_italic_text_extractable_after_save_reload(self, workdir):
        """斜体（剪切矩阵近似）后文字仍可提取，且保存 / 重开仍成立。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            _add_text(d[0], pymupdf.Rect(*TEXT_BOX), "斜体中文测试")
        obj = overlays.list_movable_objects(doc.doc, 0)[0]
        with doc.edit() as d:
            assert overlays.set_object_text_style(d, obj, italic=True, fontsize=16.0) is True
        assert "斜体中文测试" in doc.page_text(0)
        path = os.path.join(workdir, "italic.pdf")
        doc.save(path)
        doc.close()

        doc2 = PdfDocument()
        doc2.open(path)
        fresh = overlays.list_movable_objects(doc2.doc, 0)[0]
        assert fresh.italic is True
        assert "斜体中文测试" in doc2.page_text(0)
        doc2.close()


# ======================================================================
# 核心层：图层显隐持久化
# ======================================================================
class TestCoreHiddenPersistence:
    def test_hidden_survives_save_and_reload(self, workdir):
        """隐藏对象 → 保存 → 重新打开：仍为隐藏。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            _add_text(d[0], pymupdf.Rect(*TEXT_BOX), "隐藏我")
        obj = overlays.list_movable_objects(doc.doc, 0)[0]
        with doc.edit() as d:
            assert overlays.set_object_hidden(d, obj, True) is True
        path = os.path.join(workdir, "hidden.pdf")
        doc.save(path)
        doc.close()

        doc2 = PdfDocument()
        doc2.open(path)
        fresh = overlays.list_movable_objects(doc2.doc, 0)[0]
        assert fresh.hidden is True
        doc2.close()


# ======================================================================
# 核心层：删除后字数更新
# ======================================================================
class TestCoreCharCountAfterDelete:
    def test_count_decreases_after_delete(self):
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            _add_text(d[0], pymupdf.Rect(*TEXT_BOX), "六个字符测试")
        before = overlays.count_chars(doc.doc)
        assert before == 6
        obj = overlays.list_movable_objects(doc.doc, 0)[0]
        with doc.edit() as d:
            assert overlays.delete_objects(d, [obj]) == 1
        assert overlays.count_chars(doc.doc) == 0
        doc.close()


# ======================================================================
# GUI：吸附边界漂移（风险点 1）
# ======================================================================
class TestGuiDragBoundary:
    def test_drag_no_boundary_returns_exact_origin(self, qapp, window):
        """不触及页面边界：拖出再拖回应精确回到原位（无漂移基线）。"""
        window.new_document()
        qapp.processEvents()
        with window.document.edit() as d:
            _add_text(d[0], pymupdf.Rect(200, 200, 380, 260), "基线")
        obj = overlays.list_movable_objects(window.document.doc, 0)[0]
        x0 = obj.rect[0]
        window._apply_object_selection([obj])
        window._on_object_drag_started()
        for _ in range(6):
            window._on_object_drag_moved(5.0, 0.0)
        for _ in range(6):
            window._on_object_drag_moved(-5.0, 0.0)
        window._on_object_drag_finished()
        fresh = overlays.list_movable_objects(window.document.doc, 0)[0]
        assert fresh.rect[0] == pytest.approx(x0, abs=0.05)

    def test_drag_to_boundary_and_back_no_drift(self, qapp, window):
        """拖到页面右边界再拖回：绝对位移补偿不应残留误差（风险点 1）。

        对象右缘距页面右边界 15.28pt；右移 60pt 必然撞边界触发裁剪，
        再拖回累计位移 0 时对象应精确回到起始 x0。
        """
        window.new_document()
        qapp.processEvents()
        with window.document.edit() as d:
            _add_text(d[0], pymupdf.Rect(400, 200, 580, 260), "边界")
        obj = overlays.list_movable_objects(window.document.doc, 0)[0]
        x0 = obj.rect[0]
        assert x0 == pytest.approx(400.0, abs=0.05)
        window._apply_object_selection([obj])
        window._on_object_drag_started()
        for _ in range(12):
            window._on_object_drag_moved(5.0, 0.0)   # 累计 +60，撞边界
        for _ in range(12):
            window._on_object_drag_moved(-5.0, 0.0)  # 累计回 0
        window._on_object_drag_finished()
        fresh = overlays.list_movable_objects(window.document.doc, 0)[0]
        assert fresh.rect[0] == pytest.approx(x0, abs=0.05)


# ======================================================================
# GUI：锁定对象拖动被阻止
# ======================================================================
class TestGuiLockedDrag:
    def test_locked_object_drag_blocked(self, qapp, window):
        window.new_document()
        qapp.processEvents()
        with window.document.edit() as d:
            _add_text(d[0], pymupdf.Rect(200, 200, 380, 260), "锁定")
        obj = overlays.list_movable_objects(window.document.doc, 0)[0]
        with window.document.edit() as d:
            assert overlays.set_object_locked(d, obj, True) is True
        obj = overlays.list_movable_objects(window.document.doc, 0)[0]
        assert obj.locked is True
        x0 = obj.rect[0]
        window._apply_object_selection([obj])
        window._on_object_drag_started()
        for _ in range(4):
            window._on_object_drag_moved(10.0, 0.0)
        window._on_object_drag_finished()
        fresh = overlays.list_movable_objects(window.document.doc, 0)[0]
        assert fresh.rect[0] == pytest.approx(x0, abs=0.05)


# ======================================================================
# GUI：高亮 / 便签属性面板字段展示
# ======================================================================
class TestGuiPropertyPanelAnnotKinds:
    def _panel_form_kind(self, window, obj):
        """把选中对象注入属性面板，返回面板重建后的表单类型（内部属性探测）。"""
        window._apply_object_selection([obj])
        return window._properties

    def test_highlight_form_is_annot_kind(self, qapp, window):
        window.new_document()
        qapp.processEvents()
        with window.document.edit() as d:
            annotations.add_highlight(d[0], [pymupdf.Rect(100, 100, 200, 150)])
        obj = overlays.list_movable_objects(window.document.doc, 0)[0]
        panel = self._panel_form_kind(window, obj)
        # 高亮走批注表单（含描边/填充/线宽/透明度控件），不崩溃
        assert hasattr(panel, "_stroke")
        assert hasattr(panel, "_fill")
        assert hasattr(panel, "_width")
        assert hasattr(panel, "_opacity")
        # 应用一个填充：不应崩溃（静默忽略或返回 False 均可）
        window._on_property_apply(obj, {
            "stroke": "#ff0000", "fill": "#0000ff", "width": 2.0, "opacity": 0.5,
        })
        assert len(overlays.list_movable_objects(window.document.doc, 0)) == 1

    def test_note_form_is_annot_kind(self, qapp, window):
        window.new_document()
        qapp.processEvents()
        with window.document.edit() as d:
            annotations.add_note(d[0], (200, 200), "便签内容")
        obj = overlays.list_movable_objects(window.document.doc, 0)[0]
        panel = self._panel_form_kind(window, obj)
        assert hasattr(panel, "_stroke")
        assert hasattr(panel, "_width")
        window._on_property_apply(obj, {
            "stroke": "#00ff00", "fill": "#ff00ff", "width": 1.5, "opacity": 0.8,
        })
        assert len(overlays.list_movable_objects(window.document.doc, 0)) == 1
