"""v2.0.2 两个体验修复回归：

1. 便签 / 图片 / 改文字 / 文字四个“单次工具”完成后自动切回“选择”；
   取消操作时保持当前工具不变；
2. 仅阅读模式底部悬浮条隐藏后，鼠标需明显移动超过阈值才重新升起，
   轻微游动不唤醒；按下鼠标仍立即唤醒。
"""

from __future__ import annotations

import os

import pymupdf
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from helpers import STAMP_PNG, wait_until
from pdf_editor.core import annotations, text_edit
from pdf_editor.ui.main_window import READING_WAKE_DISTANCE_PX


# ======================================================================
# 辅助
# ======================================================================
def _open_pdf(workdir: str, name: str, draw=None) -> str:
    path = os.path.join(workdir, name)
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    if draw is not None:
        draw(page)
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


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


def _send_move(window, x: int, y: int) -> None:
    """在画布局部坐标 (x, y) 处发送一次鼠标移动事件（经过应用级事件过滤器）。"""
    canvas = window._page_view.canvas()
    global_pos = canvas.mapToGlobal(QPoint(x, y))
    local = canvas.mapFromGlobal(global_pos)
    event = QMouseEvent(
        QEvent.MouseMove, QPointF(local), QPointF(global_pos),
        Qt.NoButton, Qt.NoButton, Qt.NoModifier,
    )
    QApplication.sendEvent(canvas, event)
    QApplication.processEvents()


def _enter_reading(qapp, window, path: str) -> None:
    assert window.open_path(path)
    qapp.processEvents()
    assert window.enter_reading_mode(fullscreen=False)
    qapp.processEvents()


# ======================================================================
# 1. 单次工具完成后自动切回“选择”
# ======================================================================
class TestSingleUseToolsResetToSelect:
    def test_text_tool_resets_to_select_after_insert(self, qapp, window, hooks, workdir):
        path = _open_pdf(workdir, "text_once.pdf")
        assert window.open_path(path)
        qapp.processEvents()
        window._set_tool("text")
        qapp.processEvents()
        hooks.text_accept = True
        hooks.text_input = "单次文字内容"
        _click(window, 0, 100, 150)

        assert window.document.undo_depth == 1
        assert "单次文字内容" in window.document.page_text(0).replace("\n", "")
        assert window._tool == "select", "文字工具插入成功后应自动切回选择"
        assert window._tools.current_tool() == "select"
        assert window._tool_actions["select"].isChecked()
        assert window._page_view.canvas()._tool == "select"
        assert "添加文字" in window._status_label.text(), "状态栏应保留操作结果提示"

        # 取消输入时保持文字工具（尚未完成本次操作）
        window._set_tool("text")
        qapp.processEvents()
        hooks.text_accept = False
        _click(window, 0, 200, 150)
        assert window._tool == "text" and window._tools.current_tool() == "text"
        assert window.document.undo_depth == 1

    def test_note_tool_resets_to_select_after_add(self, qapp, window, hooks, workdir):
        path = _open_pdf(workdir, "note_once.pdf")
        assert window.open_path(path)
        qapp.processEvents()
        window._set_tool("note")
        qapp.processEvents()
        window._tools._note_text.setPlainText("单次便签内容")
        _click(window, 0, 200, 300)

        items = annotations.list_annotations(window.document.doc)
        assert len(items) == 1 and items[0].content == "单次便签内容"
        assert window._tool == "select", "便签工具添加成功后应自动切回选择"
        assert window._tools.current_tool() == "select"
        assert window._tool_actions["select"].isChecked()
        assert window._page_view.canvas()._tool == "select"
        assert "添加便签" in window._status_label.text()

        # 切回选择后在同一页其它位置点击不再新增便签
        _click(window, 0, 350, 300)
        assert len(annotations.list_annotations(window.document.doc)) == 1

        # 取消便签内容输入时保持便签工具
        window._set_tool("note")
        qapp.processEvents()
        window._tools._note_text.clear()
        hooks.text_accept = False
        _click(window, 0, 400, 300)
        assert window._tool == "note" and window._tools.current_tool() == "note"
        assert len(annotations.list_annotations(window.document.doc)) == 1

    def test_image_tool_resets_to_select_after_insert(self, qapp, window, hooks, workdir):
        path = _open_pdf(workdir, "image_once.pdf")
        assert window.open_path(path)
        qapp.processEvents()
        window._tools.set_image_path(STAMP_PNG)
        window._set_tool("image")
        qapp.processEvents()
        _click(window, 0, 200, 400)

        assert len(window.document.page(0).get_images(full=True)) == 1
        assert window._tool == "select", "图片工具插入成功后应自动切回选择"
        assert window._tools.current_tool() == "select"
        assert window._tool_actions["select"].isChecked()
        assert window._page_view.canvas()._tool == "select"
        assert "插入图片" in window._status_label.text()

        # 取消选择图片文件时保持图片工具、不插入图片
        window._set_tool("image")
        window._tools.set_image_path("")
        qapp.processEvents()
        hooks.open_file_results.clear()
        _click(window, 0, 300, 400)
        assert window._tool == "image" and window._tools.current_tool() == "image"
        assert len(window.document.page(0).get_images(full=True)) == 1

    def test_edit_text_tool_resets_to_select_after_replace(self, qapp, window, hooks, workdir):
        path = _open_pdf(
            workdir, "edit_once.pdf",
            lambda page: page.insert_text((60, 120), "原始文字内容", fontname="china-s", fontsize=14),
        )
        assert window.open_path(path)
        qapp.processEvents()
        window._set_tool("edit_text")
        qapp.processEvents()
        page = window.document.page(0)
        line = next(l for l in text_edit.extract_text_lines(page, 0) if "原始文字" in l.text)
        x = (line.bbox[0] + line.bbox[2]) / 2.0
        y = (line.bbox[1] + line.bbox[3]) / 2.0
        hooks.edit_text_options = {
            "text": "改后文字内容", "font_label": None, "fontsize": None,
            "color": None, "fit_width": True,
        }
        _click(window, 0, x, y)

        assert window.document.is_dirty
        assert "改后文字内容" in window.document.page_text(0).replace("\n", "")
        assert window._tool == "select", "改文字成功后应自动切回选择"
        assert window._tools.current_tool() == "select"
        assert window._tool_actions["select"].isChecked()
        assert window._page_view.canvas()._tool == "select"
        assert "已修改" in window._status_label.text()

        # 取消编辑弹窗时保持改文字工具
        window._set_tool("edit_text")
        qapp.processEvents()
        page = window.document.page(0)
        line2 = next(l for l in text_edit.extract_text_lines(page, 0) if "改后文字" in l.text)
        x2 = (line2.bbox[0] + line2.bbox[2]) / 2.0
        y2 = (line2.bbox[1] + line2.bbox[3]) / 2.0
        hooks.edit_text_options = None
        _click(window, 0, x2, y2)
        assert window._tool == "edit_text" and window._tools.current_tool() == "edit_text"
        assert window.document.undo_depth == 1


# ======================================================================
# 2. 阅读模式悬浮条唤醒阈值
# ======================================================================
class TestReadingBarWakeThreshold:
    def test_small_mouse_move_does_not_wake_hidden_bar(self, qapp, window):
        assert READING_WAKE_DISTANCE_PX >= 60, "唤醒阈值应明显大于鼠标轻微游动范围"
        _enter_reading(qapp, window, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples", "sample_zh.pdf"
        ))
        bar = window._reading_bar
        canvas = window._page_view.canvas()

        # 向下滚动让悬浮条滑出隐藏
        window._on_reading_scroll_intent(0.0, 80.0)
        assert wait_until(qapp, lambda: not bar.isVisible(), timeout=1.5, interval=0.01)
        assert not window._reading_bar_target_visible

        # 隐藏后第一次移动只建立基准位置，不唤醒
        _send_move(window, 300, 300)
        assert not window._reading_bar_target_visible, "隐藏后第一次移动不应唤醒悬浮条"
        small = READING_WAKE_DISTANCE_PX * 0.6

        # 在阈值内小幅游动（相对基准位移未达到阈值）：保持隐藏
        _send_move(window, int(300 + small), 300)
        assert not window._reading_bar_target_visible, "小幅移动不应升起悬浮条"
        _send_move(window, 300, int(300 + small))
        assert not window._reading_bar_target_visible, "换方向的小幅移动也不应升起悬浮条"
        _send_move(window, int(300 - small * 0.5), 300)
        assert not window._reading_bar_target_visible

        # 大幅移动超过阈值：重新升起悬浮条并恢复光标
        far = int(READING_WAKE_DISTANCE_PX + 8)
        _send_move(window, 300 + far, 300)
        assert window._reading_bar_target_visible, "移动超过阈值应唤醒悬浮条"
        assert wait_until(
            qapp,
            lambda: bar.isVisible() and window._reading_bar_slide == pytest.approx(1.0, abs=1e-3),
            timeout=1.5, interval=0.01,
        )
        assert canvas.cursor().shape() != Qt.BlankCursor
        assert window._reading_idle_timer.isActive()

        # 悬浮条已显示时轻微移动仍刷新活动计时（不会触发反复升起）
        window._reading_idle_timer.stop()
        _send_move(window, 300 + far + 1, 300)
        assert bar.isVisible() and window._reading_bar_target_visible
        assert window._reading_idle_timer.isActive()

    def test_mouse_press_wakes_hidden_bar_immediately(self, qapp, window):
        _enter_reading(qapp, window, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples", "sample_zh.pdf"
        ))
        bar = window._reading_bar
        canvas = window._page_view.canvas()
        window._set_reading_bar_visible(False, animated=False)
        assert not bar.isVisible() and not window._reading_bar_target_visible
        window._page_view.set_cursor_hidden(True)

        global_pos = canvas.mapToGlobal(QPoint(300, 300))
        local = canvas.mapFromGlobal(global_pos)
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.MouseButtonPress, QPointF(local), QPointF(global_pos),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
        ))
        qapp.processEvents()
        assert window._reading_bar_target_visible, "鼠标按下应立即唤醒悬浮条"
        assert bar.isVisible()
        assert canvas.cursor().shape() != Qt.BlankCursor
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.MouseButtonRelease, QPointF(local), QPointF(global_pos),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier,
        ))
        qapp.processEvents()
