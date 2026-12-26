"""第 2 轮新增功能测试：编辑原有文字 / 缩略图拖拽重排让位动画 / 品牌化。"""

from __future__ import annotations

import os
import shutil
import time

import pymupdf
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from helpers import SAMPLE_ZH, TMP_ROOT, mean_abs_diff, wait_until
from pdf_editor import APP_AUTHOR, APP_BRAND_LINE, APP_NAME, APP_ORG, APP_VERSION
from pdf_editor.core import annotations, text_edit
from pdf_editor.core.document import PdfDocument

pytestmark = pytest.mark.usefixtures("qapp")


def _plain(text: str) -> str:
    """PDF 文本抽取中的不换行空格统一为普通空格，便于断言。"""
    return (text or "").replace("\u00a0", " ")


def _labels(document, page_index: int = 0) -> list[str]:
    text = _plain(document.page_text(page_index)).strip()
    return [line.strip() for line in text.splitlines() if line.strip()]


def _thumb_ready(panel) -> bool:
    lst = panel._list
    count = lst.count()
    return count > 0 and all(not lst.item(i).icon().isNull() for i in range(count))


def _open_window_path(qapp, window, path: str) -> None:
    assert window.open_path(path) is True
    qapp.processEvents()


def _canvas_point_for_line(window, page_index: int, line) -> tuple[float, float]:
    """返回文字行中心在页面坐标系（pt）中的点。"""
    bbox = line.bbox
    return (float((bbox[0] + bbox[2]) / 2.0), float((bbox[1] + bbox[3]) / 2.0))


def _copy_sample(workdir: str, name: str = "sample_copy.pdf") -> str:
    target = os.path.join(workdir, name)
    shutil.copy(SAMPLE_ZH, target)
    return target


# ======================================================================
# 功能 1：编辑 PDF 原有文字
# ======================================================================
class TestEditExistingTextCore:
    def test_replace_line_preserves_other_content_and_undo_redo_save(self, workdir):
        path = _copy_sample(workdir)
        doc = PdfDocument()
        doc.open(path)
        page = doc.page(0)
        lines = text_edit.extract_text_lines(page, 0)
        target = next(line for line in lines if "示例报告" in line.text)
        before_render = bytes(doc.render_page(0, 1.0).samples)
        before_text = doc.page_text(0)
        assert "示例条目" in before_text
        before_white = sum(1 for b in before_render[::3] if b > 245) / (len(before_render) / 3)
        title_count_before = before_text.count("示例报告")
        assert title_count_before == 1

        with doc.edit() as d:
            line = text_edit.line_at(d[0], _canvas_point_for_line(None, 0, target), 0)
            assert line is not None and "示例报告" in line.text
            ok = text_edit.replace_text_line(d[0], line, "Ayachi 改字测试")
            assert ok is True
        after_text = _plain(doc.page_text(0))
        assert "Ayachi 改字测试" in after_text
        assert "示例报告" not in after_text
        # 其它文字与底图内容保留
        assert "示例条目" in after_text and "序号" in after_text
        assert "第 1 页" in after_text
        # 页面仍能渲染且内容有局部变化（不是整页损坏/全白）
        after_render = bytes(doc.render_page(0, 1.0).samples)
        diff = mean_abs_diff(before_render, after_render)
        assert 0.01 < diff < 40.0, f"渲染差异异常：{diff}"
        white_ratio_after = sum(1 for b in after_render[::3] if b > 245) / (len(after_render) / 3)
        assert abs(white_ratio_after - before_white) < 0.05, "修改后页面不应变成空白页或大片变色"

        # 撤销恢复原文，重做恢复新文
        assert doc.undo() is True
        restored = _plain(doc.page_text(0))
        assert "示例报告" in restored and "Ayachi 改字测试" not in restored
        assert doc.redo() is True
        redone = _plain(doc.page_text(0))
        assert "Ayachi 改字测试" in redone and "示例报告" not in redone

        out = os.path.join(workdir, "edited_text.pdf")
        doc.save(out)
        doc.close()
        with pymupdf.open(out) as reopened:
            text = _plain(reopened[0].get_text())
            assert "Ayachi 改字测试" in text and "示例报告" not in text
            assert "示例条目" in text

    def test_multiline_custom_font_size_color_and_width_fit(self, workdir):
        path = os.path.join(workdir, "wide.pdf")
        raw = pymupdf.open()
        page = raw.new_page(width=260, height=320)
        page.insert_text((20, 60), "ORIGINAL LONG LINE", fontname="helv", fontsize=14, color=(0, 0, 0))
        raw.save(path)
        raw.close()

        doc = PdfDocument()
        doc.open(path)
        line = text_edit.extract_text_lines(doc.page(0), 0)[0]
        assert line.text == "ORIGINAL LONG LINE"
        with doc.edit() as d:
            current = text_edit.line_at(d[0], (60, 55), 0)
            assert current is not None
            ok = text_edit.replace_text_line(
                d[0], current, "第一行\n第二行很长很长的文本内容用于测试自动缩小",
                font_label="黑体", fontsize=18, color="#FF0000", fit_width=True,
            )
            assert ok is True
        text = _plain(doc.page_text(0))
        assert "第一行" in text and "第二行很长很长的文本内容用于测试自动缩小" in text
        assert "ORIGINAL" not in text
        spans = []
        for block in doc.page(0).get_text("dict")["blocks"]:
            for ln in block.get("lines", []):
                for span in ln.get("spans", []):
                    if "第一行" in span["text"] or "第二行" in span["text"]:
                        spans.append(span)
        assert spans, "未找到新写入的文字 span"
        assert all(span["color"] == 0xFF0000 for span in spans), "颜色未生效"
        # fit_width 自动缩小：新文字右边界不应超出页面宽度
        page_width, _page_height = doc.page_size(0)
        for span in spans:
            assert span["bbox"][2] <= page_width + 0.5, f"文字超出页面右边界：{span['bbox']}"
        # 第二行文字应该比指定字号 18 小
        second_spans = [s for s in spans if "第二行" in s["text"]]
        assert second_spans and max(s["size"] for s in second_spans) < 18.0
        doc.close()

    def test_delete_line_and_miss_and_font_suggestion(self, workdir):
        path = os.path.join(workdir, "del.pdf")
        raw = pymupdf.open()
        page = raw.new_page(width=400, height=300)
        page.insert_text((40, 60), "第一行标题", fontname="china-s", fontsize=16)
        page.insert_text((40, 100), "SECOND LINE", fontname="hebo", fontsize=12)
        page.draw_rect(pymupdf.Rect(30, 20, 200, 70), color=(1, 0, 0), width=1.5)
        raw.save(path)
        raw.close()

        doc = PdfDocument()
        doc.open(path)
        lines = text_edit.extract_text_lines(doc.page(0), 0)
        assert len(lines) == 2
        assert text_edit.line_at(doc.page(0), (350, 250), 0) is None
        # 粗体拉丁 → 内置粗体；中文 → 系统字体
        assert text_edit.suggest_font_label("Helvetica-Bold", 16, "ABC") in ("Arial 粗体", "微软雅黑 粗体")
        assert text_edit.suggest_font_label("SimSun", 4, "中文") == "宋体"
        with doc.edit() as d:
            title = text_edit.line_at(d[0], (60, 52), 0)
            assert title is not None and "第一行标题" in title.text
            assert text_edit.replace_text_line(d[0], title, "") is True
        remaining = doc.page_text(0)
        assert "第一行标题" not in remaining
        assert "SECOND LINE" in remaining
        # 删除文字不应删掉线条/图形：页面仍可渲染，且线条还在（绘制指令仍存在）
        assert len(doc.page(0).get_drawings()) >= 1
        doc.close()

    def test_legacy_and_new_annotation_marks_compatible(self, workdir):
        path = os.path.join(workdir, "ann.pdf")
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            page = d[0]
            ok = annotations.add_note(page, (100, 100), "新标记便签")
            assert ok is True
            legacy = page.add_text_annot(pymupdf.Point(150, 150), "旧标记便签")
            legacy.set_info({"title": annotations.LEGACY_APP_MARKS[0], "subject": "便签", "content": "旧标记便签"})
            legacy.update()
        items = annotations.list_annotations(doc.doc)
        assert len(items) == 2
        assert all(item.ours for item in items), f"新旧标记均应识别为本软件批注：{[(i.title, i.ours) for i in items]}"
        old_item = next(i for i in items if i.content == "旧标记便签")
        assert annotations.delete_annotation(doc.doc, 0, old_item.xref, old_item.uid) is True
        assert [i.content for i in annotations.list_annotations(doc.doc)] == ["新标记便签"]
        doc.close()


class TestEditExistingTextGui:
    def test_tool_action_panel_and_tooltip(self, qapp, window, workdir):
        path = _copy_sample(workdir, "tool_edit.pdf")
        _open_window_path(qapp, window, path)
        jobj = window._tools
        window._set_tool("edit_text")
        assert window._tool == "edit_text"
        assert jobj.current_tool() == "edit_text"
        assert "编辑文字" in window._tools._title_label.text()
        assert window._tool_actions["edit_text"].isChecked()
        assert window._page_view.canvas()._tool == "edit_text"
        assert window._tool_actions["edit_text"].toolTip() != ""
        assert window.act_watermark.isChecked() is False

    def test_gui_edit_text_flow_undo_and_dirty(self, qapp, window, hooks, workdir):
        path = _copy_sample(workdir, "gui_edit.pdf")
        _open_window_path(qapp, window, path)
        window._set_tool("edit_text")
        page = window.document.page(0)
        line = next(l for l in text_edit.extract_text_lines(page, 0) if "示例条目" in l.text)
        point = _canvas_point_for_line(window, 0, line)
        hooks.edit_text_options = {
            "text": "GUI 修改后的条目", "font_label": None, "fontsize": None,
            "color": None, "fit_width": True,
        }
        assert window.document.is_dirty is False
        window._page_view.editTextRequested.emit(0, point)
        qapp.processEvents()
        assert hooks.edit_text_calls, "未弹出编辑文字对话框"
        call = hooks.edit_text_calls[-1]
        assert call["old_text"] == line.text
        assert call["page_no"] == 1
        assert call["color"] == text_edit.line_color_hex(line)
        new_text = _plain(window.document.page_text(0))
        assert "GUI 修改后的条目" in new_text
        assert new_text.count(_plain(line.text)) == 3, "应只删掉被修改的那一行（表格中其余 3 行保持不变）"
        assert window.document.is_dirty is True
        assert "已修改第 1 页原有文字" in window._status_label.text()
        assert hooks.errors == []

        # 撤销恢复原文字
        window.undo()
        qapp.processEvents()
        assert _plain(line.text) in _plain(window.document.page_text(0))
        assert "GUI 修改后的条目" not in _plain(window.document.page_text(0))
        # 重做恢复新文字
        window.redo()
        qapp.processEvents()
        assert "GUI 修改后的条目" in _plain(window.document.page_text(0))

    def test_gui_edit_text_cancel_no_change(self, qapp, window, hooks, workdir):
        path = _copy_sample(workdir, "gui_cancel.pdf")
        _open_window_path(qapp, window, path)
        page = window.document.page(0)
        line = next(l for l in text_edit.extract_text_lines(page, 0) if "示例报告" in l.text)
        before = window.document.page_text(0)
        hooks.edit_text_options = None  # 模拟用户点取消
        window._page_view.editTextRequested.emit(0, _canvas_point_for_line(window, 0, line))
        qapp.processEvents()
        assert hooks.edit_text_calls, "应先弹出对话框"
        assert window.document.page_text(0) == before
        assert window.document.is_dirty is False

    def test_gui_edit_text_missing_text_warns(self, qapp, window, hooks, workdir):
        path = _copy_sample(workdir, "gui_miss.pdf")
        _open_window_path(qapp, window, path)
        before = window.document.page_text(0)
        window._page_view.editTextRequested.emit(0, (520.0, 780.0))
        qapp.processEvents()
        assert hooks.edit_text_calls == []
        assert len(hooks.warns) == 1 and "未找到可编辑文字" in hooks.warns[0][0]
        assert window.document.page_text(0) == before

    def test_gui_edit_text_empty_new_text_deletes_line(self, qapp, window, hooks, workdir):
        path = _copy_sample(workdir, "gui_del.pdf")
        _open_window_path(qapp, window, path)
        page = window.document.page(0)
        line = next(l for l in text_edit.extract_text_lines(page, 0) if "示例报告" in l.text)
        hooks.edit_text_options = {
            "text": "", "font_label": None, "fontsize": None, "color": None, "fit_width": True,
        }
        window._page_view.editTextRequested.emit(0, _canvas_point_for_line(window, 0, line))
        qapp.processEvents()
        assert "示例报告" not in window.document.page_text(0)
        assert "已删除第 1 页该行文字" in window._status_label.text()
        assert window.document.is_dirty is True

    def test_gui_click_on_canvas_emits_edit_text_request(self, qapp, window, hooks, workdir):
        """通过画布真实鼠标事件触发编辑原有文字链路。"""
        path = _copy_sample(workdir, "gui_click.pdf")
        _open_window_path(qapp, window, path)
        window._set_tool("edit_text")
        qapp.processEvents()
        canvas = window._page_view.canvas()
        line = next(l for l in text_edit.extract_text_lines(window.document.page(0), 0) if "示例报告" in l.text)
        pt = _canvas_point_for_line(window, 0, line)
        rect = canvas.page_rects()[0]
        zoom = window._page_view.zoom()
        pos = QPoint(int(round(rect.x() + pt[0] * zoom)), int(round(rect.y() + pt[1] * zoom)))
        hooks.edit_text_options = {
            "text": "真实点击改字成功", "font_label": None, "fontsize": None,
            "color": None, "fit_width": True,
        }
        QTest.mouseClick(canvas, Qt.LeftButton, Qt.NoModifier, pos)
        qapp.processEvents()
        assert hooks.edit_text_calls, "画布点击未触发编辑文字信号"
        assert "真实点击改字成功" in _plain(window.document.page_text(0))
        assert "示例报告" not in _plain(window.document.page_text(0))


# ======================================================================
# 功能 2：缩略图拖拽重排 + 让位动画
# ======================================================================
def _drag_thumbnail(qapp, panel, from_row: int, to_y_offset: int = 30, extra_rows: int = 0,
                    release: bool = True, escape: bool = False):
    """在缩略图列表视口上执行鼠标拖拽；返回拖拽过程中记录的观察数据。"""
    lst = panel._list
    vp = lst.viewport()
    lst.scrollToTop()
    qapp.processEvents()
    r0 = lst.visualItemRect(lst.item(from_row))
    start = QPoint(r0.center().x(), r0.center().y())
    target_row = min(lst.count() - 1, from_row + 1 + extra_rows)
    target_rect = lst.visualItemRect(lst.item(target_row))
    end_y = target_rect.center().y() + to_y_offset
    end = QPoint(r0.center().x(), end_y)
    QTest.mousePress(vp, Qt.LeftButton, Qt.NoModifier, start)
    qapp.processEvents()
    # 分多步移动，模拟真实拖动
    steps = 6
    for i in range(1, steps + 1):
        y = start.y() + (end.y() - start.y()) * i // steps
        QTest.mouseMove(vp, QPoint(start.x(), y))
        qapp.processEvents()
        if i == 1:
            # 第一步后应进入拖拽状态
            assert panel.is_dragging(), "移动超过阈值后应进入拖拽状态"
    # 等待让位动画推进若干帧
    if not escape:
        wait_until(qapp, lambda: bool(panel._tile_offsets) and any(
            abs(v) > 1.0 for row, v in panel._tile_offsets.items() if row != from_row
        ), timeout=2.0, interval=0.01)
    observed = {
        "offsets_during": dict(panel.drag_offsets()),
        "order_during": list(panel.drag_preview_order()),
        "overlay_visible": panel._overlay.isVisible(),
    }
    if escape:
        QTest.keyClick(lst, Qt.Key_Escape)
        qapp.processEvents()
        observed["offsets_after_escape"] = dict(panel.drag_offsets())
        observed["dragging_after_escape"] = panel.is_dragging()
        QTest.mouseRelease(vp, Qt.LeftButton, Qt.NoModifier, end)
        qapp.processEvents()
        return observed
    if release:
        wait_until(qapp, lambda: not panel._tile_anims, timeout=2.0)
        observed["offsets_settled"] = dict(panel.drag_offsets())
        observed["order_settled"] = list(panel.drag_preview_order())
        QTest.mouseRelease(vp, Qt.LeftButton, Qt.NoModifier, end)
        qapp.processEvents()
    return observed


class TestThumbnailDragReorder:
    def test_drag_first_page_down_fills_gap_with_animation(self, qapp, window, workdir):
        from helpers import make_numbered_pdf

        path = make_numbered_pdf(os.path.join(workdir, "drag5.pdf"), count=5)
        _open_window_path(qapp, window, path)
        panel = window._thumbnails
        assert wait_until(qapp, lambda: _thumb_ready(panel), timeout=8.0)
        order_signal: list[list[int]] = []
        panel.pagesReordered.connect(lambda order: order_signal.append(list(order)))

        observed = _drag_thumbnail(qapp, panel, 0, to_y_offset=40, extra_rows=0)
        # 拖拽中：覆盖层可见、预览顺序为 [1,0,2,3,4]、第 2 页已向上移动填补空隙
        assert observed["overlay_visible"] is True
        assert observed["order_during"] == [1, 0, 2, 3, 4]
        offsets = observed["offsets_during"]
        assert offsets[1] < -0.5, f"下方第 2 页未开始向上让位：{offsets}"
        assert abs(offsets[0]) < 0.01
        pitch = float(panel._tile_metrics()[1])
        settled = observed["offsets_settled"]
        assert abs(settled.get(1, 0.0) + pitch) < 0.5, f"第 2 页未补齐空位：{settled}"
        # 动画过程中曾处于中间位置（不是瞬间跳变）
        assert offsets[1] > settled[1] + 0.5, f"让位应是平滑动画而非瞬移：{offsets} -> {settled}"
        # 松开后真正重排
        assert order_signal == [[1, 0, 2, 3, 4]]
        assert panel.is_dragging() is False
        assert window._thumbnails._list.item(0).data(Qt.UserRole) == 0  # 重建后重新编号
        labels = [window.document.page_text(i).strip().split()[0] for i in range(5)]
        assert labels == ["PAGE2", "PAGE1", "PAGE3", "PAGE4", "PAGE5"]
        assert window.document.is_dirty is True
        assert panel._overlay.isVisible() is False
        # 撤销恢复原顺序
        window.undo()
        qapp.processEvents()
        labels = [window.document.page_text(i).strip().split()[0] for i in range(5)]
        assert labels == ["PAGE1", "PAGE2", "PAGE3", "PAGE4", "PAGE5"]

    def test_drag_first_page_past_two_pages_sequential_offsets(self, qapp, window, workdir):
        from helpers import make_numbered_pdf

        path = make_numbered_pdf(os.path.join(workdir, "drag6.pdf"), count=6)
        _open_window_path(qapp, window, path)
        panel = window._thumbnails
        assert wait_until(qapp, lambda: _thumb_ready(panel), timeout=8.0)
        observed = _drag_thumbnail(qapp, panel, 0, to_y_offset=40, extra_rows=1)
        assert observed["order_during"] == [1, 2, 0, 3, 4, 5]
        offsets = observed["offsets_during"]
        assert offsets[1] < -0.5 or offsets[2] < -0.5, f"下方页面未开始向上让位：{offsets}"
        # 第 2、3 页都向上让位；等待动画完全结束后各自恰好移动一个槽位
        settled = observed["offsets_settled"]
        pitch = float(panel._tile_metrics()[1])
        assert abs(settled.get(1, 0.0) + pitch) < 0.5, f"第 2 页未移动到空位：{settled}"
        assert abs(settled.get(2, 0.0) + pitch) < 0.5, f"第 3 页未移动到空位：{settled}"
        labels = [window.document.page_text(i).strip().split()[0] for i in range(6)]
        assert labels == ["PAGE2", "PAGE3", "PAGE1", "PAGE4", "PAGE5", "PAGE6"]

    def test_drag_up_moves_pages_down(self, qapp, window, workdir):
        from helpers import make_numbered_pdf

        path = make_numbered_pdf(os.path.join(workdir, "drag_up.pdf"), count=4)
        _open_window_path(qapp, window, path)
        panel = window._thumbnails
        assert wait_until(qapp, lambda: _thumb_ready(panel), timeout=8.0)
        lst = panel._list
        vp = lst.viewport()
        lst.scrollToTop()
        qapp.processEvents()
        r2 = lst.visualItemRect(lst.item(2))
        r0 = lst.visualItemRect(lst.item(0))
        # 把第 3 页拖到最上面
        QTest.mousePress(vp, Qt.LeftButton, Qt.NoModifier, r2.center())
        qapp.processEvents()
        for i in range(1, 7):
            y = r2.center().y() + (r0.top() - 10 - r2.center().y()) * i // 6
            QTest.mouseMove(vp, QPoint(r2.center().x(), y))
            qapp.processEvents()
        assert panel.drag_preview_order() == [2, 0, 1, 3]
        wait_until(qapp, lambda: not panel._tile_anims, timeout=2.0)
        QTest.mouseRelease(vp, Qt.LeftButton, Qt.NoModifier, QPoint(r2.center().x(), r0.top() - 10))
        qapp.processEvents()
        labels = [window.document.page_text(i).strip().split()[0] for i in range(4)]
        assert labels == ["PAGE3", "PAGE1", "PAGE2", "PAGE4"]

    def test_drag_cancel_with_escape_keeps_order(self, qapp, window, workdir):
        from helpers import make_numbered_pdf

        path = make_numbered_pdf(os.path.join(workdir, "drag_esc.pdf"), count=5)
        _open_window_path(qapp, window, path)
        panel = window._thumbnails
        assert wait_until(qapp, lambda: _thumb_ready(panel), timeout=8.0)
        emitted: list[list[int]] = []
        panel.pagesReordered.connect(lambda order: emitted.append(list(order)))
        observed = _drag_thumbnail(qapp, panel, 0, to_y_offset=40, extra_rows=0, escape=True)
        assert observed["dragging_after_escape"] is False
        assert observed["offsets_after_escape"] == {}
        assert panel._overlay.isVisible() is False
        assert emitted == []
        labels = [window.document.page_text(i).strip().split()[0] for i in range(5)]
        assert labels == ["PAGE1", "PAGE2", "PAGE3", "PAGE4", "PAGE5"]
        assert window.document.is_dirty is False

    def test_drag_overlay_paints_and_single_page_noop(self, qapp, window, workdir):
        from helpers import make_numbered_pdf

        path = make_numbered_pdf(os.path.join(workdir, "drag_one.pdf"), count=1)
        _open_window_path(qapp, window, path)
        panel = window._thumbnails
        assert wait_until(qapp, lambda: _thumb_ready(panel), timeout=8.0)
        lst = panel._list
        vp = lst.viewport()
        qapp.processEvents()
        r0 = lst.visualItemRect(lst.item(0))
        QTest.mousePress(vp, Qt.LeftButton, Qt.NoModifier, r0.center())
        qapp.processEvents()
        QTest.mouseMove(vp, QPoint(r0.center().x(), r0.center().y() + 80))
        qapp.processEvents()
        assert panel.is_dragging() is False, "只有一页时不应进入拖拽重排"
        QTest.mouseRelease(vp, Qt.LeftButton, Qt.NoModifier, QPoint(r0.center().x(), r0.center().y() + 80))
        qapp.processEvents()
        assert [window.document.page_text(i).strip().split()[0] for i in range(1)] == ["PAGE1"]

        # 多页时拖拽覆盖层能正常完成一次绘制（含占位框、被拖磁贴与让位磁贴）
        path2 = make_numbered_pdf(os.path.join(workdir, "drag_paint.pdf"), count=4)
        _open_window_path(qapp, window, path2)
        panel = window._thumbnails
        assert wait_until(qapp, lambda: _thumb_ready(panel), timeout=8.0)
        lst = panel._list
        vp = lst.viewport()
        r0 = lst.visualItemRect(lst.item(0))
        r1 = lst.visualItemRect(lst.item(1))
        QTest.mousePress(vp, Qt.LeftButton, Qt.NoModifier, r0.center())
        qapp.processEvents()
        QTest.mouseMove(vp, QPoint(r0.center().x(), r1.center().y() + 30))
        qapp.processEvents()
        assert panel.is_dragging() is True
        assert panel._overlay.isVisible() is True
        wait_until(qapp, lambda: not panel._tile_anims, timeout=2.0)
        shot = panel._overlay.grab()
        assert not shot.isNull() and shot.width() > 50 and shot.height() > 50
        image = shot.toImage()
        primary_like = 0
        for y in range(0, image.height(), 4):
            for x in range(0, image.width(), 4):
                color = image.pixelColor(x, y)
                if color.red() > 180 and color.green() < 160 and color.blue() < 140:
                    primary_like += 1
        assert primary_like > 20, "拖拽覆盖层未绘制出高亮占位/被拖磁贴边框"
        QTest.keyClick(lst, Qt.Key_Escape)
        qapp.processEvents()
        assert panel.is_dragging() is False
        assert panel._overlay.isVisible() is False


# ======================================================================
# 功能 3：品牌化
# ======================================================================
class TestBranding:
    def test_app_constants_and_window_branding(self, window, hooks):
        assert APP_NAME == "AyachiPDF编辑器"
        assert APP_AUTHOR == "AyachiNenehyl"
        assert APP_ORG == "AyachiNenehyl"
        assert APP_BRAND_LINE == "本软件由AyachiNenehyl制作"
        assert APP_VERSION
        assert window.windowTitle() == APP_NAME
        assert window._brand_label.text() == APP_BRAND_LINE
        assert window._brand_label.isVisibleTo(window)
        welcome_labels = [lbl.text() for lbl in window._welcome.findChildren(QLabel)]
        assert any(APP_BRAND_LINE in text or APP_AUTHOR in text for text in welcome_labels), \
            f"欢迎页缺少作者署名：{welcome_labels}"
        assert any(APP_NAME in text for text in welcome_labels)
        # 关于对话框（桩）可正常弹出
        window.show_about()
        assert hooks.about_shown == 1

    def test_real_dialogs_show_brand_and_edit_options(self, qapp, hooks):
        dlg_cls = hooks.real_dialogs["EditTextDialog"]
        dlg = dlg_cls(None, 2, "原文内容", font_label="微软雅黑", fontsize=14, color="#112233")
        opts = dlg.options()
        assert dlg.windowTitle() == "编辑文字"
        assert opts == {
            "text": "原文内容", "font_label": None, "fontsize": None,
            "color": None, "fit_width": True,
        }
        dlg._keep_font.setChecked(False)
        dlg._font_combo.setCurrentText("黑体")
        dlg._keep_size.setChecked(False)
        dlg._size_spin.setValue(20)
        dlg._keep_color.setChecked(False)
        dlg._color_btn.set_color_hex("#FF0000")
        dlg._edit.setPlainText("新的文字")
        opts = dlg.options()
        assert opts["text"] == "新的文字"
        assert opts["font_label"] == "黑体"
        assert opts["fontsize"] == 20.0
        assert opts["color"] == "#FF0000"
        dlg.grab()  # 能完成一次绘制
        dlg.deleteLater()
        qapp.processEvents()

        about_cls = hooks.real_dialogs["AboutDialog"]
        about = about_cls(None, APP_NAME, APP_VERSION)
        texts = [label.text() for label in about.findChildren(QLabel)]
        assert any(APP_BRAND_LINE in t for t in texts), f"关于对话框缺少署名：{texts}"
        assert any(APP_AUTHOR in t for t in texts)
        assert any(APP_NAME in t for t in texts)
        assert about.windowTitle() == f"关于 {APP_NAME}"
        about.deleteLater()
        qapp.processEvents()
