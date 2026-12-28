"""v2.0.0 新功能回归：多标签多开、自然段识别、便签小窗与回复、双击空白加字、智能笔。"""

from __future__ import annotations

import os

import pymupdf
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from helpers import make_numbered_pdf, wait_until
from pdf_editor.core import annotations, overlays, smart_pen
from pdf_editor.core import text_edit


# ======================================================================
# 辅助
# ======================================================================
def _canvas_point(window, page_index: int, x_pt: float, y_pt: float) -> QPoint:
    canvas = window._page_view.canvas()
    rect = canvas.page_rects()[page_index]
    zoom = window._page_view.zoom()
    return QPoint(int(round(rect.x() + x_pt * zoom)), int(round(rect.y() + y_pt * zoom)))


def _click(window, page_index: int, x: float, y: float) -> None:
    canvas = window._page_view.canvas()
    pos = _canvas_point(window, page_index, x, y)
    QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, pos)
    QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, pos)
    QApplication.processEvents()


def _drag(window, page_index: int, x0: float, y0: float, x1: float, y1: float,
          steps: int = 8) -> None:
    canvas = window._page_view.canvas()
    start = _canvas_point(window, page_index, x0, y0)
    end = _canvas_point(window, page_index, x1, y1)
    QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, start)
    for i in range(1, steps + 1):
        point = QPoint(
            int(start.x() + (end.x() - start.x()) * i / steps),
            int(start.y() + (end.y() - start.y()) * i / steps),
        )
        QTest.mouseMove(canvas, point)
        QApplication.processEvents()
    QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, end)
    QApplication.processEvents()


def _open_pdf(workdir: str, name: str, draw=None) -> str:
    path = os.path.join(workdir, name)
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    if draw is not None:
        draw(page)
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def _subjects(doc) -> list[str]:
    """当前文档所有批注的 subject（本软件写入的中文类型名）。"""
    result: list[str] = []
    for page_index in range(doc.page_count):
        page = doc[page_index]
        annots = list(page.annots() or [])
        for annot in annots:
            result.append(str((annot.info or {}).get("subject") or ""))
    return result


# ======================================================================
# 1. 多标签多开
# ======================================================================
class TestMultiTab:
    def test_open_second_file_in_new_tab_and_switch_restores_state(
        self, qapp, window, workdir
    ):
        p1 = make_numbered_pdf(os.path.join(workdir, "one.pdf"), count=4, prefix="A")
        p2 = make_numbered_pdf(os.path.join(workdir, "two.pdf"), count=2, prefix="B")
        assert window.open_path(p1)
        qapp.processEvents()
        window.goto_page(2)
        qapp.processEvents()
        assert window._current_page == 2

        assert window.open_path(p2, new_tab=True)
        qapp.processEvents()
        assert window._tab_bar.count() == 2
        assert not window._tab_bar.isHidden()
        assert window.document.path == os.path.abspath(p2)
        assert window._tab_bar.currentIndex() == 1
        assert window._current_page == 0

        # 点击标签切回第一个文档：路径、页数、页码与缩放状态恢复
        window._tab_bar.setCurrentIndex(0)
        qapp.processEvents()
        assert window.document.path == os.path.abspath(p1)
        assert window.document.page_count == 4
        assert window._current_page == 2
        assert window._page_spin.value() == 3

        # 切到第二个文档再切回：仍恢复各自页码
        window.goto_page(1)
        qapp.processEvents()
        window._tab_bar.setCurrentIndex(1)
        qapp.processEvents()
        assert window.document.path == os.path.abspath(p2)
        window._tab_bar.setCurrentIndex(0)
        qapp.processEvents()
        assert window.document.path == os.path.abspath(p1)
        assert window._current_page == 1

    def test_new_document_while_open_creates_new_tab(self, qapp, window, workdir):
        p1 = make_numbered_pdf(os.path.join(workdir, "base.pdf"), count=2)
        assert window.open_path(p1)
        qapp.processEvents()
        window.new_document()
        qapp.processEvents()
        assert window._tab_bar.count() == 2
        assert window.document.is_open and window.document.page_count == 1
        assert not window.document.path
        # 原文档仍在第一个标签中
        window._tab_bar.setCurrentIndex(0)
        qapp.processEvents()
        assert window.document.path == os.path.abspath(p1)
        assert window.document.page_count == 2

    def test_open_file_dialog_multiple_files_creates_tabs(self, qapp, window, hooks, workdir):
        p1 = make_numbered_pdf(os.path.join(workdir, "m1.pdf"), count=2, prefix="A")
        p2 = make_numbered_pdf(os.path.join(workdir, "m2.pdf"), count=3, prefix="B")
        hooks.open_files_results.append([p1, p2])
        window.open_file_dialog()
        qapp.processEvents()
        assert window._tab_bar.count() == 2
        assert window.document.path == os.path.abspath(p2)
        window._tab_bar.setCurrentIndex(0)
        qapp.processEvents()
        assert window.document.path == os.path.abspath(p1)
        assert window.document.page_count == 2

    def test_single_file_dialog_while_open_creates_new_tab(self, qapp, window, hooks, workdir):
        """已有文档打开时，文件对话框只选一个文件也必须新开标签，不能替换当前文档。"""
        p0 = make_numbered_pdf(os.path.join(workdir, "s0.pdf"), count=1, prefix="Z")
        p1 = make_numbered_pdf(os.path.join(workdir, "s1.pdf"), count=2, prefix="A")
        assert window.open_path(p0)
        qapp.processEvents()
        window.rotate_pages(90)
        qapp.processEvents()
        assert window.document.is_dirty
        hooks.open_file_results.append(p1)
        window.open_file_dialog()
        qapp.processEvents()
        assert window._tab_bar.count() == 2, "打开单个新文件应新开标签而不是替换当前标签"
        assert window.document.path == os.path.abspath(p1)
        assert window._tab_bar.currentIndex() == 1
        # 原文档仍在第一个标签且未保存修改保留，不弹保存确认
        assert not hooks.ask_save_calls
        window._tab_bar.setCurrentIndex(0)
        qapp.processEvents()
        assert window.document.path == os.path.abspath(p0)
        assert window.document.is_dirty is True

    def test_drop_single_pdf_while_open_creates_new_tab(self, qapp, window, hooks, workdir):
        from PySide6.QtCore import QMimeData, QPointF, QUrl
        from PySide6.QtGui import QDropEvent

        p0 = make_numbered_pdf(os.path.join(workdir, "ds0.pdf"), count=1, prefix="Z")
        p1 = make_numbered_pdf(os.path.join(workdir, "ds1.pdf"), count=2, prefix="A")
        assert window.open_path(p0)
        qapp.processEvents()
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p1)])
        event = QDropEvent(QPointF(60, 60), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        window.dropEvent(event)
        qapp.processEvents()
        assert window._tab_bar.count() == 2, "拖入单个文件也应新开标签"
        assert window.document.path == os.path.abspath(p1)
        window._tab_bar.setCurrentIndex(0)
        qapp.processEvents()
        assert window.document.path == os.path.abspath(p0)

    def test_recent_file_while_open_creates_new_tab(self, qapp, window, hooks, workdir):
        p0 = make_numbered_pdf(os.path.join(workdir, "r0.pdf"), count=1, prefix="Z")
        p1 = make_numbered_pdf(os.path.join(workdir, "r1.pdf"), count=2, prefix="A")
        assert window.open_path(p0)
        assert window.open_path(p1, new_tab=True)
        qapp.processEvents()
        window._tab_bar.setCurrentIndex(0)   # 当前停在 p0 标签
        qapp.processEvents()
        action = next(a for a in window._recent_menu.actions() if a.toolTip() == os.path.abspath(p1))
        action.trigger()
        qapp.processEvents()
        assert window._tab_bar.count() == 3, "最近文件菜单打开也应新开标签"
        assert window.document.path == os.path.abspath(p1)
        window._tab_bar.setCurrentIndex(0)
        qapp.processEvents()
        assert window.document.path == os.path.abspath(p0)

    def test_dialog_multiple_files_preserves_existing_current_tab(
        self, qapp, window, hooks, workdir
    ):
        p0 = make_numbered_pdf(os.path.join(workdir, "m0.pdf"), count=1, prefix="Z")
        p1 = make_numbered_pdf(os.path.join(workdir, "m1.pdf"), count=2, prefix="A")
        p2 = make_numbered_pdf(os.path.join(workdir, "m2.pdf"), count=3, prefix="B")
        assert window.open_path(p0)
        qapp.processEvents()
        hooks.open_files_results.append([p1, p2])
        window.open_file_dialog()
        qapp.processEvents()
        assert window._tab_bar.count() == 3
        assert window.document.path == os.path.abspath(p2)
        window._tab_bar.setCurrentIndex(0)
        qapp.processEvents()
        assert window.document.path == os.path.abspath(p0)

    def test_drop_multiple_pdfs_opens_tabs(self, qapp, window, hooks, workdir):
        from PySide6.QtCore import QMimeData, QPointF, QUrl
        from PySide6.QtGui import QDropEvent

        p1 = make_numbered_pdf(os.path.join(workdir, "d1.pdf"), count=2, prefix="A")
        p2 = make_numbered_pdf(os.path.join(workdir, "d2.pdf"), count=2, prefix="B")
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p1), QUrl.fromLocalFile(p2)])
        event = QDropEvent(QPointF(60, 60), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        window.dropEvent(event)
        qapp.processEvents()
        assert window._tab_bar.count() == 2
        assert window.document.path == os.path.abspath(p2)

    def test_close_tab_dirty_prompt_cancel_and_discard(self, qapp, window, hooks, workdir):
        p1 = make_numbered_pdf(os.path.join(workdir, "c1.pdf"), count=2, prefix="A")
        p2 = make_numbered_pdf(os.path.join(workdir, "c2.pdf"), count=2, prefix="B")
        assert window.open_path(p1)
        qapp.processEvents()
        window.rotate_pages(90)
        qapp.processEvents()
        assert window.document.is_dirty
        assert window.open_path(p2, new_tab=True)
        qapp.processEvents()

        # 关闭未修改的第二个标签：直接关闭
        assert window._close_doc_at(1) is True
        qapp.processEvents()
        assert window._tab_bar.count() == 1
        assert window.document.path == os.path.abspath(p1)

        # 关闭有未保存修改的标签：取消时留在原处
        hooks.ask_save = "cancel"
        hooks.ask_save_calls.clear()
        assert window._close_doc_at(0) is False
        assert hooks.ask_save_calls and "c1.pdf" in hooks.ask_save_calls[-1]
        assert window._tab_bar.count() == 1 and window.document.is_open

        hooks.ask_save = "discard"
        assert window._close_doc_at(0) is True
        qapp.processEvents()
        assert window._tab_bar.count() == 0
        assert not window.document.is_open
        assert window._center.currentWidget() is window._welcome
        assert window._tab_bar.isHidden()

    def test_close_event_confirms_each_dirty_tab(self, qapp, window, hooks, workdir):
        p1 = make_numbered_pdf(os.path.join(workdir, "x1.pdf"), count=1, prefix="A")
        p2 = make_numbered_pdf(os.path.join(workdir, "x2.pdf"), count=1, prefix="B")
        assert window.open_path(p1)
        qapp.processEvents()
        window.rotate_pages(90)
        qapp.processEvents()
        assert window.open_path(p2, new_tab=True)
        qapp.processEvents()
        window.rotate_pages(90)
        qapp.processEvents()
        hooks.ask_save = "cancel"
        hooks.ask_save_calls.clear()
        assert window.close() is False
        assert len(hooks.ask_save_calls) >= 1
        hooks.ask_save = "discard"
        hooks.ask_save_calls.clear()
        assert window.close() is True
        assert len(hooks.ask_save_calls) == 2


# ======================================================================
# 2. 自然段识别（核心）
# ======================================================================
class TestParagraphs:
    def test_paragraph_merges_wrapped_lines_but_not_list_or_heading(self):
        doc = pymupdf.open()
        page = doc.new_page(width=500, height=400)
        # 两行正文（自动换行）
        page.insert_text((60, 100), "这是第一行正文内容，用来测试自然段合并逻辑是否正常，", fontname="china-s", fontsize=12)
        page.insert_text((60, 118), "并且第二行紧接上一行继续描述同一个自然段。", fontname="china-s", fontsize=12)
        # 编号列表各自独立
        page.insert_text((60, 160), "1. 第一项内容说明", fontname="china-s", fontsize=12)
        page.insert_text((60, 178), "2. 第二项内容说明", fontname="china-s", fontsize=12)
        # 中文小标题独立
        page.insert_text((60, 220), "三、作业提交时间", fontname="china-s", fontsize=14)
        page.insert_text((60, 242), "请于本周五前提交全部作业到教学平台。", fontname="china-s", fontsize=12)
        paragraphs = text_edit.extract_text_paragraphs(page, 0)
        texts = [p.text.replace("\n", "") for p in paragraphs]
        assert any("这是第一行正文内容" in t and "第二行紧接上一行" in t for t in texts)
        merged = [p for p in paragraphs if "这是第一行正文内容" in p.text][0]
        assert len(merged.lines) == 2
        assert any(t.startswith("1.") and "2." not in t for t in texts)
        assert any(t.startswith("2.") and "1." not in t for t in texts)
        heading = [p for p in paragraphs if "作业提交时间" in p.text][0]
        assert "请于本周五前提交" not in heading.text
        doc.close()


# ======================================================================
# 3. 便签小窗与回复
# ======================================================================
class TestNotePopup:
    def test_click_note_opens_popup_on_right_and_reply_thread(self, qapp, window, hooks, workdir):
        path = _open_pdf(workdir, "note.pdf", lambda page: annotations.add_note(page, (300, 200), "请复核这一处"))
        assert window.open_path(path)
        qapp.processEvents()
        window._set_tool("select")
        qapp.processEvents()
        notes = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                 if o.kind == "note"]
        assert len(notes) == 1
        note = notes[0]
        cx = (note.rect[0] + note.rect[2]) / 2.0
        cy = (note.rect[1] + note.rect[3]) / 2.0
        _click(window, 0, cx, cy)
        qapp.processEvents()

        popup = window._note_popup
        assert popup.isVisible(), "点击便签图标应弹出右侧便签小窗"
        assert "请复核这一处" in popup._note_label.text()
        assert popup.x() > window._center_wrap.width() / 2.0
        assert popup.current_info() is not None

        # 发送第一条回复
        popup.set_reply_text("已复核，没有问题")
        QTest.mouseClick(popup._send_btn, Qt.LeftButton)
        qapp.processEvents()
        assert window.document.undo_depth == 1
        items = annotations.list_annotations(window.document.doc)
        assert any(i.kind == "便签回复" and "已复核" in i.content for i in items)
        thread = annotations.note_thread(window.document.doc, 0, note.xref)
        assert len(thread) == 1 and thread[0].content == "已复核，没有问题"
        assert popup.isVisible() and popup._replies_list.count() == 1

        # 回车再发一条回复
        popup.set_reply_text("补充：附件已确认")
        QTest.keyClick(popup._input, Qt.Key_Return)
        qapp.processEvents()
        assert popup._replies_list.count() == 2
        assert len(annotations.note_thread(window.document.doc, 0, note.xref)) == 2

        # 删除便签：级联删除全部回复，小窗关闭
        QTest.mouseClick(popup._delete_btn, Qt.LeftButton)
        qapp.processEvents()
        assert not annotations.list_annotations(window.document.doc)
        assert not popup.isVisible()

    def test_note_popup_closes_when_switching_or_closing_tab(self, qapp, window, hooks, workdir):
        path = _open_pdf(workdir, "note2.pdf", lambda page: annotations.add_note(page, (200, 200), "便签内容"))
        other = make_numbered_pdf(os.path.join(workdir, "other.pdf"), count=1)
        assert window.open_path(path)
        qapp.processEvents()
        window._set_tool("select")
        qapp.processEvents()
        note = [o for o in overlays.list_movable_objects(window.document.doc, 0) if o.kind == "note"][0]
        _click(window, 0, (note.rect[0] + note.rect[2]) / 2, (note.rect[1] + note.rect[3]) / 2)
        qapp.processEvents()
        assert window._note_popup.isVisible()
        assert window.open_path(other, new_tab=True)
        qapp.processEvents()
        assert not window._note_popup.isVisible()


# ======================================================================
# 4. 双击空白添加文字
# ======================================================================
class TestDoubleClickBlankAddText:
    def test_double_click_blank_adds_text_and_undo(self, qapp, window, hooks, workdir):
        path = _open_pdf(
            workdir, "blank.pdf",
            lambda page: page.insert_text((60, 100), "既有文字", fontname="china-s", fontsize=14),
        )
        assert window.open_path(path)
        qapp.processEvents()
        window._set_tool("select")
        qapp.processEvents()
        hooks.text_accept = True
        hooks.text_input = "双击空白新增文字"
        canvas = window._page_view.canvas()
        clicks_before = len(hooks.text_dialog_calls)
        QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier, _canvas_point(window, 0, 320, 420))
        qapp.processEvents()
        assert len(hooks.text_dialog_calls) == clicks_before + 1
        assert "添加文字" in hooks.text_dialog_calls[-1]
        assert "双击空白新增文字" in window.document.page_text(0).replace("\n", "")
        assert window.document.undo_depth == 1
        assert window.document.is_dirty
        texts = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                 if o.kind == overlays.OVERLAY_TEXT]
        assert len(texts) == 1 and texts[0].text == "双击空白新增文字"

        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 0
        assert "双击空白新增文字" not in window.document.page_text(0).replace("\n", "")

    def test_double_click_blank_cancel_changes_nothing(self, qapp, window, hooks, workdir):
        path = _open_pdf(workdir, "blank_cancel.pdf")
        assert window.open_path(path)
        qapp.processEvents()
        window._set_tool("select")
        qapp.processEvents()
        hooks.text_accept = False
        before = window.document.to_bytes()
        QTest.mouseDClick(
            window._page_view.canvas(), Qt.LeftButton, Qt.NoModifier,
            _canvas_point(window, 0, 300, 400),
        )
        qapp.processEvents()
        assert window.document.to_bytes() == before
        assert window.document.undo_depth == 0


# ======================================================================
# 5. 智能笔（文具）
# ======================================================================
class TestSmartPenLogic:
    def test_line_and_arrow_snap_to_axis_or_45(self):
        kind, (sx, sy), (ex, ey) = smart_pen.recognize_stroke([(10, 10), (110, 15)], "line")
        assert kind == "line" and abs(ey - sy) < 1e-6 and ex > 100
        kind, (sx, sy), (ex, ey) = smart_pen.recognize_stroke([(10, 10), (15, 90)], "line")
        assert abs(ex - sx) < 1e-6 and ey > 70
        kind, (sx, sy), (ex, ey) = smart_pen.recognize_stroke([(0, 0), (80, 78)], "arrow")
        assert kind == "arrow"
        assert abs((ey - sy) - (ex - sx)) < 1e-6, "接近 45° 应吸附为标准 45°"

    def test_circle_and_rect_modes_force_standard_shapes(self):
        kind, p0, p1 = smart_pen.recognize_stroke([(10, 20), (90, 50)], "circle")
        assert kind == "ellipse"
        assert abs((p1[0] - p0[0]) - (p1[1] - p0[1])) < 1e-6
        kind, p0, p1 = smart_pen.recognize_stroke([(10, 20), (90, 50)], "rect")
        assert kind == "rect"
        assert abs((p1[0] - p0[0]) - (p1[1] - p0[1])) < 1e-6

    def test_auto_recognizes_line_circle_and_rect(self):
        kind, _s, _e = smart_pen.recognize_stroke([(0, 0), (30, 1), (60, 2), (100, 1)], "auto")
        assert kind == "line"
        import math

        circle = [
            (100 + 50 * math.cos(2 * math.pi * i / 36), 100 + 50 * math.sin(2 * math.pi * i / 36))
            for i in range(37)
        ]
        kind, p0, p1 = smart_pen.recognize_stroke(circle, "auto")
        assert kind == "ellipse"
        assert abs((p1[0] - p0[0]) - (p1[1] - p0[1])) < 1e-3
        rect = [(20, 20), (140, 20), (140, 80), (20, 80), (20, 20)]
        kind, p0, p1 = smart_pen.recognize_stroke(rect, "auto")
        assert kind == "rect"
        assert abs(p0[0] - 20) < 1e-6 and abs(p1[0] - 140) < 1e-6


class TestSmartPenGui:
    def test_smart_pen_modes_draw_standard_shapes(self, qapp, window, hooks, workdir):
        path = _open_pdf(workdir, "smart.pdf")
        assert window.open_path(path)
        qapp.processEvents()
        window._set_tool("smart_pen")
        qapp.processEvents()
        assert window._tool == "smart_pen"
        assert window._page_view.canvas()._tool == "smart_pen"

        def set_mode(value: str) -> None:
            combo = window._tools._smart_mode
            idx = combo.findData(value)
            assert idx >= 0
            combo.setCurrentIndex(idx)
            qapp.processEvents()

        # 直线模式：略带倾斜的拖动被吸附成水平直线
        set_mode("line")
        _drag(window, 0, 100, 200, 260, 214)
        kinds = _subjects(window.document.doc)
        assert kinds == ["直线"], kinds
        page = window.document.doc[0]
        annots = list(page.annots())
        rect = annots[0].rect
        assert rect.height < 6.0, f"直线应吸附为水平（高度≈线宽）：{rect}"
        assert window.document.undo_depth == 1
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 0

        # 圆模式：拖出标准正圆（注释包围盒宽 == 高）
        set_mode("circle")
        _drag(window, 0, 100, 300, 220, 380)
        assert _subjects(window.document.doc) == ["椭圆"]
        page = window.document.doc[0]
        annots = list(page.annots())
        rect = annots[0].rect
        assert abs(rect.width - rect.height) < 0.6, f"圆应为正圆：{rect}"
        window.act_undo.trigger()
        qapp.processEvents()

        # 矩形模式：标准正方形
        set_mode("rect")
        _drag(window, 0, 100, 450, 240, 500)
        assert _subjects(window.document.doc) == ["矩形"]
        page = window.document.doc[0]
        annots = list(page.annots())
        rect = annots[0].rect
        assert abs(rect.width - rect.height) < 0.6
        window.act_undo.trigger()
        qapp.processEvents()

        # 箭头模式
        set_mode("arrow")
        _drag(window, 0, 300, 450, 300, 560)
        kinds = _subjects(window.document.doc)
        assert kinds == ["箭头"], kinds
        page = window.document.doc[0]
        annots = list(page.annots())
        rect = annots[0].rect
        center_x = (rect.x0 + rect.x1) / 2.0
        assert abs(center_x - 300.0) < 4.0 and rect.height > 100.0, (
            f"箭头应吸附为垂直方向：{rect}"
        )
        window.act_undo.trigger()
        qapp.processEvents()

        # 自动模式：近乎直线的手绘 → 标准直线
        set_mode("auto")
        _drag(window, 0, 300, 200, 420, 206, steps=10)
        kinds = _subjects(window.document.doc)
        assert kinds == ["直线"], kinds

    def test_smart_pen_auto_circle_from_hand_drawn_loop(self, qapp, window, hooks, workdir):
        import math

        path = _open_pdf(workdir, "smart_auto.pdf")
        assert window.open_path(path)
        qapp.processEvents()
        window._set_tool("smart_pen")
        qapp.processEvents()
        canvas = window._page_view.canvas()
        cx, cy, radius = 280.0, 380.0, 70.0
        start = _canvas_point(window, 0, cx + radius, cy)
        QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, start)
        for i in range(1, 41):
            angle = 2 * math.pi * i / 40.0
            pt = _canvas_point(
                window, 0,
                cx + radius * math.cos(angle),
                cy + radius * math.sin(angle) * 0.98,
            )
            QTest.mouseMove(canvas, pt)
            QApplication.processEvents()
        QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, start)
        qapp.processEvents()
        assert _subjects(window.document.doc) == ["椭圆"]
        page = window.document.doc[0]
        annots = list(page.annots())
        rect = annots[0].rect
        assert abs(rect.width - rect.height) < 1.2, f"自动识别应修正为正圆：{rect}"
