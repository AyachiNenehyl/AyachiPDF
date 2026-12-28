"""真实 windows 平台 GUI 测试（PySide6），覆盖主窗口交互、工具绘制、页面管理、
查找/水印/导出/压缩、保存流程、空状态健壮性、可访问性与界面截图。

说明：
- 使用真实 windows 平台（非 offscreen），以便验证中文字体与真实渲染；
- 所有模态对话框在 conftest.hooks 中替换为自动应答器，避免阻塞；
- 鼠标/键盘事件通过 QTest 发送到真实控件；拖拽缩略图重排只验证下游 handler / 信号链路
  （Qt 内部拖拽手势无法在无人工交互下稳定复现，报告中注明“未验证及原因”）。
"""

from __future__ import annotations

import os
import shutil

import pymupdf
import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, QSettings, Qt, QUrl
from PySide6.QtGui import QAction, QDropEvent, QFontDatabase, QFontMetrics, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton, QToolButton

from helpers import (
    BROKEN_PDF,
    SAMPLE_B,
    SAMPLE_ENC,
    SAMPLE_ZH,
    SHOT_DIR,
    STAMP_PNG,
    make_numbered_pdf,
    mean_abs_diff,
    render_bytes,
    wait_until,
)
from pdf_editor import APP_NAME, APP_ORG
from pdf_editor.core import annotations
from pdf_editor.core.document import PdfDocument


# ======================================================================
# 辅助
# ======================================================================
def canvas_point(window, page_index: int, x_pt: float, y_pt: float) -> QPoint:
    """把页面坐标（pt）换算为画布控件坐标（像素）。"""
    canvas = window._page_view.canvas()
    rects = canvas.page_rects()
    assert page_index < len(rects), "页面尚未完成布局"
    rect = rects[page_index]
    zoom = window._page_view.zoom()
    return QPoint(int(round(rect.x() + x_pt * zoom)), int(round(rect.y() + y_pt * zoom)))


def click_canvas(window, page_index: int, x_pt: float, y_pt: float) -> None:
    canvas = window._page_view.canvas()
    pos = canvas_point(window, page_index, x_pt, y_pt)
    QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, pos)
    QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, pos)
    QApplication.processEvents()


def drag_canvas(window, page_index: int, x0: float, y0: float, x1: float, y1: float, steps: int = 6) -> None:
    canvas = window._page_view.canvas()
    start = canvas_point(window, page_index, x0, y0)
    end = canvas_point(window, page_index, x1, y1)
    QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, start)
    for i in range(1, steps + 1):
        point = QPoint(
            start.x() + (end.x() - start.x()) * i // steps,
            start.y() + (end.y() - start.y()) * i // steps,
        )
        QTest.mouseMove(canvas, point)
        QApplication.processEvents()
    QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, end)
    QApplication.processEvents()


def wait_thumbnails(qapp, window, timeout: float = 10.0) -> bool:
    def ready() -> bool:
        lst = window._thumbnails._list
        count = lst.count()
        if count == 0:
            return False
        return all(not lst.item(i).icon().isNull() for i in range(count))

    return wait_until(qapp, ready, timeout=timeout, interval=0.03)


def page_labels(document: PdfDocument) -> list[str]:
    labels = []
    for i in range(document.page_count):
        text = document.page_text(i).strip()
        labels.append(text.split()[0] if text else "")
    return labels


def open_path(qapp, window, path: str) -> bool:
    ok = window.open_path(path)
    qapp.processEvents()
    return ok


def find_button(parent, text: str) -> QPushButton:
    for button in parent.findChildren(QPushButton):
        if button.text() == text:
            return button
    raise AssertionError(f"未找到按钮：{text}")


# ======================================================================
# 欢迎页 / 初始状态
# ======================================================================
class TestWelcomeAndInitialState:
    def test_welcome_page_layout(self, qapp, window, hooks):
        assert qapp.platformName() == "windows", "GUI 测试必须在真实 windows 平台运行"
        assert window._center.currentWidget() is window._welcome
        assert window.windowTitle() == APP_NAME
        assert window._page_total_label.text() == "/ 共 0 页"
        assert window._zoom_label.text() == "缩放 100%"
        assert "请打开" in window._status_label.text()
        assert window._thumbnails._list.count() == 0
        assert window._annotations.count() == 0
        assert window._splitter.count() == 3
        assert len(window._toolbars) == 2
        welcome_labels = [lbl.text() for lbl in window._welcome.findChildren(QLabel)]
        assert any("打开" in text or APP_NAME in text or "拖拽" in text for text in welcome_labels)
        assert any("Ctrl+O" in text or "快捷键" in text for text in welcome_labels)
        # 欢迎页主按钮
        open_btn = find_button(window._welcome, "打开 PDF 文件")
        assert open_btn.toolTip() != ""
        # 欢迎页没有错误弹窗
        assert hooks.errors == []

    def test_actions_disabled_without_document(self, window):
        for action in (
            window.act_save, window.act_save_as, window.act_export, window.act_compress,
            window.act_props, window.act_rotate_left, window.act_rotate_right,
            window.act_delete_page, window.act_move_up, window.act_move_down,
            window.act_duplicate, window.act_extract, window.act_split, window.act_merge,
        ):
            assert not action.isEnabled(), f"无文档时 {action.text()} 应禁用"
        assert not window.act_undo.isEnabled()
        assert not window.act_redo.isEnabled()
        assert window.act_open.isEnabled(), "无文档时应能打开文件"
        assert window.act_toggle_thumbs.isEnabled()

    def test_new_document_should_be_available_without_open_document(self, qapp, window):
        """空状态应能新建空白文档（菜单“新建空白文档”不应被禁用）。"""
        assert window.act_new.isEnabled(), "无文档时“新建空白文档”被禁用，用户无法从欢迎页新建文档"
        window.act_new.trigger()
        qapp.processEvents()
        assert window.document.is_open and window.document.page_count == 1
        assert window.windowTitle().startswith("* 未命名.pdf")

    def test_welcome_open_button_opens_file(self, qapp, window, hooks):
        hooks.open_file_results = [SAMPLE_ZH]
        find_button(window._welcome, "打开 PDF 文件").click()
        qapp.processEvents()
        assert window.document.is_open
        assert window.document.page_count == 6
        assert window._center.currentWidget() is window._page_view
        assert window._thumbnails._list.count() == 6

    def test_file_dialog_cancel_keeps_welcome(self, qapp, window, hooks):
        hooks.open_file_results = []  # 返回空路径 = 用户取消
        window.open_file_dialog()
        qapp.processEvents()
        assert not window.document.is_open
        assert window._center.currentWidget() is window._welcome


# ======================================================================
# 打开与阅读
# ======================================================================
class TestOpenAndRead:
    def test_open_sample_updates_views(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH) is True
        assert window.document.page_count == 6
        assert window._center.currentWidget() is window._page_view
        assert window._page_spin.maximum() == 6 and window._page_spin.value() == 1
        assert window._page_total_label.text() == "/ 共 6 页"
        assert window.windowTitle() == f"sample_zh.pdf — {APP_NAME}"
        assert "已打开" in window._status_label.text()
        assert window._thumbnails._list.count() == 6
        assert window._zoom > 0.25
        assert window._zoom_label.text() == f"缩放 {int(round(window._zoom * 100))}%"
        assert window._page_view.zoom() == pytest.approx(window._zoom)
        assert window._page_view.canvas().zoom() == pytest.approx(window._zoom)
        assert hooks.errors == []

    def test_thumbnails_render_and_click_jumps(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        assert wait_thumbnails(qapp, window), "缩略图未能全部渲染"
        panel = window._thumbnails
        assert panel.current_page() == 0
        assert "第 1 页" in panel._list.item(0).text()
        assert panel._list.item(0).toolTip() != ""
        # 信号链路：缩略图点击 → 主窗口跳转
        panel.pageClicked.emit(3)
        qapp.processEvents()
        assert window._current_page == 3
        assert window._page_spin.value() == 4
        assert panel.current_page() == 3
        # 点击真实 item 走 _on_item_clicked
        panel._on_item_clicked(panel._list.item(1))
        qapp.processEvents()
        assert window._current_page == 1
        assert window._page_spin.value() == 2
        # goto_page 越界自动裁剪
        window.goto_page(99)
        qapp.processEvents()
        assert window._current_page == 5 and window._page_spin.value() == 6
        window.goto_page(-5)
        qapp.processEvents()
        assert window._current_page == 0 and window._page_spin.value() == 1

    def test_thumbnail_selection_updates_status_and_canvas(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        panel = window._thumbnails
        panel._list.clearSelection()
        panel._list.item(1).setSelected(True)
        panel._list.item(3).setSelected(True)
        qapp.processEvents()
        assert panel.selected_pages() == [1, 3]
        assert window._page_view.canvas()._selected_pages == {1, 3}
        assert "已选择 2 页" in window._status_label.text()
        # 全选
        window.act_select_all_pages.trigger()
        qapp.processEvents()
        assert panel.selected_pages() == [0, 1, 2, 3, 4, 5]

    def test_zoom_and_fit_modes(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        window.actual_size()
        qapp.processEvents()
        assert window._zoom == pytest.approx(1.0)
        assert window._zoom_label.text() == "缩放 100%"
        window.zoom_in()
        qapp.processEvents()
        assert window._zoom == pytest.approx(1.25)
        window.zoom_out()
        qapp.processEvents()
        assert window._zoom == pytest.approx(1.0)
        for _ in range(16):
            window.zoom_in()
        qapp.processEvents()
        assert window._zoom == pytest.approx(10.0)
        for _ in range(24):
            window.zoom_out()
        qapp.processEvents()
        assert window._zoom == pytest.approx(0.25)

        window.fit_width()
        qapp.processEvents()
        fit_w = window._zoom
        assert window._zoom_label.text() == f"缩放 {int(round(fit_w * 100))}%"
        window.fit_page()
        qapp.processEvents()
        assert window._zoom <= fit_w
        assert window._page_view.zoom() == pytest.approx(window._zoom)

        before = window._zoom
        window._on_zoom_requested(1)
        qapp.processEvents()
        assert window._zoom > before
        after_up = window._zoom
        window._on_zoom_requested(-1)
        qapp.processEvents()
        assert window._zoom < after_up

    def test_ctrl_wheel_zoom(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        window.actual_size()
        qapp.processEvents()
        before = window._zoom
        event = QWheelEvent(
            QPointF(50, 50), QPointF(50, 50), QPoint(0, 0), QPoint(0, 120),
            Qt.NoButton, Qt.ControlModifier, Qt.NoScrollPhase, False,
        )
        window._page_view.wheelEvent(event)
        qapp.processEvents()
        assert window._zoom > before
        # 普通滚轮不改变缩放
        current = window._zoom
        plain = QWheelEvent(
            QPointF(50, 50), QPointF(50, 50), QPoint(0, 0), QPoint(0, -120),
            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
        )
        window._page_view.wheelEvent(plain)
        qapp.processEvents()
        assert window._zoom == pytest.approx(current)

    def test_scroll_updates_current_page_and_spin(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        rects = window._page_view.canvas().page_rects()
        assert len(rects) == 6
        bar = window._page_view.verticalScrollBar()
        bar.setValue(int(rects[2].top() + 20))
        qapp.processEvents()
        assert window._page_view.current_page() == 2
        assert window._current_page == 2
        assert window._page_spin.value() == 3
        # 状态栏页码输入框跳转
        window._page_spin.setValue(5)
        qapp.processEvents()
        assert window._current_page == 4
        assert window._page_view.current_page() == 4

    def test_recent_files_limit_and_persistence(self, qapp, window, workdir):
        paths = []
        for i in range(9):
            path = os.path.join(workdir, f"recent_{i}.pdf")
            make_numbered_pdf(path, count=1)
            paths.append(path)
        for path in paths:
            window._add_recent(path)
        assert len(window._recent) == 8, "最近文件最多保留 8 条"
        assert window._recent[0] == os.path.abspath(paths[-1])
        assert os.path.abspath(paths[0]) not in window._recent
        assert window._welcome_recent.count() == 8
        # 不存在的文件自动忽略
        ghost = os.path.join(workdir, "ghost.pdf")
        window._add_recent(ghost)
        assert len(window._recent) == 8
        assert window._welcome_recent.count() == 7, "最近列表中不存在的文件应被忽略"
        assert window._recent_menu.actions()

        # QSettings 持久化并可被新窗口加载
        settings = QSettings(APP_ORG, APP_NAME)
        stored = settings.value("recent_files", [])
        assert isinstance(stored, list) and len(stored) == 8
        assert os.path.abspath(paths[-1]) in [os.path.abspath(str(p)) for p in stored]

        from pdf_editor.ui.main_window import MainWindow

        second = MainWindow()
        try:
            assert len(second._recent) == 8
            assert second._welcome_recent.count() == 7
        finally:
            second.document.close()
            second.hide()
            second.deleteLater()
            qapp.processEvents()

    def test_welcome_recent_click_opens_file(self, qapp, window, workdir):
        path = make_numbered_pdf(os.path.join(workdir, "recent_open.pdf"), count=2)
        window._add_recent(path)
        item = window._welcome_recent.item(0)
        assert item is not None
        window._on_welcome_recent_clicked(item)
        qapp.processEvents()
        assert window.document.is_open
        assert window.document.path == os.path.abspath(path)
        assert window.document.page_count == 2

    def test_drag_and_drop_open(self, qapp, window, hooks):
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(SAMPLE_ZH)])
        event = QDropEvent(QPointF(80, 80), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        window.dropEvent(event)
        qapp.processEvents()
        assert window.document.is_open and window.document.page_count == 6

        # 拖入非 PDF 文件给出中文提示且不崩溃
        mime2 = QMimeData()
        mime2.setUrls([QUrl.fromLocalFile(STAMP_PNG)])
        event2 = QDropEvent(QPointF(80, 80), Qt.CopyAction, mime2, Qt.LeftButton, Qt.NoModifier)
        window.dropEvent(event2)
        qapp.processEvents()
        assert any("PDF" in title or "PDF" in text for title, text in hooks.warns)

    def test_encrypted_pdf_password_retry_and_cancel(self, qapp, window, hooks):
        hooks.password_attempts = ["wrong-password", "123456"]
        assert open_path(qapp, window, SAMPLE_ENC) is True
        assert window.document.page_count == 3
        assert window.document.is_encrypted is True
        assert len(hooks.password_dialog_calls) == 2
        assert hooks.password_dialog_calls[0]["wrong"] is False
        assert hooks.password_dialog_calls[1]["wrong"] is True, "第二次应提示“密码错误，请重新输入”"
        assert hooks.errors == []

        # 取消密码输入：不打开新文档，当前文档保持不变
        hooks.password_dialog_calls.clear()
        hooks.password_attempts = []
        assert open_path(qapp, window, SAMPLE_ENC) is False
        assert len(hooks.password_dialog_calls) == 1
        assert window.document.is_open and window.document.page_count == 3

    def test_corrupted_file_shows_chinese_error(self, qapp, window, hooks):
        ok = open_path(qapp, window, BROKEN_PDF)
        assert ok is False
        assert len(hooks.errors) == 1
        title, text = hooks.errors[0]
        assert title == "打开失败"
        assert "PDF" in text or "无法打开" in text
        assert not window.document.is_open
        assert window._center.currentWidget() is window._welcome
        assert window.windowTitle() == APP_NAME


# ======================================================================
# 工具与鼠标编辑
# ======================================================================
class TestToolsAndEditing:
    def test_tool_switching_and_escape(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        for tool in ("select", "text", "highlight", "ink", "shape", "image", "note"):
            window._set_tool(tool)
            qapp.processEvents()
            assert window._tool == tool
            assert window._tools.current_tool() == tool
            assert window._page_view.canvas()._tool == tool
            assert window._tool_actions[tool].isChecked()
            assert window._tool_actions[tool].toolTip() != ""
            assert window._status_label.text().startswith("当前工具")

        # 工具动作互斥触发
        window._tool_actions["ink"].trigger()
        qapp.processEvents()
        assert window._tool == "ink"

        # Esc 回到浏览模式（主窗口 keyPressEvent）
        QTest.keyClick(window, Qt.Key_Escape)
        qapp.processEvents()
        assert window._tool == "select"
        assert window._tool_actions["select"].isChecked()
        assert "已返回浏览模式" in window._status_label.text()

        # 水印工具不属于画布工具，画布应回到浏览
        window._set_tool("watermark")
        qapp.processEvents()
        assert window._tools.current_tool() == "watermark"
        assert window.act_watermark.isChecked()
        assert window._page_view.canvas()._tool == "select"

    def test_text_tool_click_and_empty_input(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("text")
        base = render_bytes(window.document, 0)
        hooks.text_input = "界面测试文字\n第二行 123"
        click_canvas(window, 0, 90, 500)
        text0 = window.document.page_text(0)
        assert "界面测试文字" in text0 and "第二行" in text0
        assert window.document.is_dirty
        assert window.windowTitle().startswith("* sample_zh.pdf")
        assert mean_abs_diff(render_bytes(window.document, 0), base) > 0.005
        assert hooks.text_dialog_calls == ["添加文字"]
        assert window.act_undo.isEnabled()
        assert window._annotations.count() == 0, "文字写入内容流，不应出现在批注面板"
        assert window._tool == "select", "文字工具插入成功后应自动切回选择"

        # 空文字：提示并不写入（重新选择文字工具测试取消分支）
        window._set_tool("text")
        qapp.processEvents()
        hooks.text_input = "   "
        before_text = window.document.page_text(0)
        click_canvas(window, 0, 320, 500)
        assert any("文字内容为空" in text for _title, text in hooks.warns)
        assert window.document.page_text(0) == before_text
        assert len(hooks.text_dialog_calls) == 2

    def test_text_tool_drag(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("text")
        hooks.text_input = "拖拽文本框内容"
        drag_canvas(window, 0, 80, 420, 420, 520)
        assert "拖拽文本框内容" in window.document.page_text(0)
        canvas = window._page_view.canvas()
        assert not canvas._drag_active

    def test_highlight_tool_drag_adds_annotation(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("highlight")
        drag_canvas(window, 0, 40, 95, 540, 320)
        items = annotations.list_annotations(window.document.doc)
        assert len(items) == 1 and items[0].kind == "高亮" and items[0].ours
        assert window._annotations.count() == 1
        assert window._annotations._title.text() == "批注（1）"
        assert window._annotations._list.count() == 1
        assert "高亮" in window._annotations._list.item(0).text()
        # 撤销后批注面板同步清空
        window.act_undo.trigger()
        qapp.processEvents()
        assert annotations.list_annotations(window.document.doc) == []
        assert window._annotations.count() == 0

    def test_ink_tool_drag_adds_ink(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("ink")
        base = render_bytes(window.document, 0)
        drag_canvas(window, 0, 120, 600, 280, 660, steps=8)
        items = annotations.list_annotations(window.document.doc)
        assert len(items) == 1 and items[0].kind == "手绘" and items[0].ours
        assert mean_abs_diff(render_bytes(window.document, 0), base) > 0.005
        window.act_undo.trigger()
        qapp.processEvents()
        assert annotations.list_annotations(window.document.doc) == []

    def test_shape_tool_all_kinds(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("shape")
        expected = []
        for index, kind in enumerate(("rect", "ellipse", "line", "arrow")):
            window._tools._shape_kind.setCurrentIndex(index)
            qapp.processEvents()
            assert window._tools.settings("shape")["kind"] == kind
            assert window._page_view.canvas()._shape_kind == kind
            y0 = 360 + index * 70
            drag_canvas(window, 0, 100, y0, 260, y0 + 50)
            items = annotations.list_annotations(window.document.doc)
            assert len(items) == index + 1
            expected.append("矩形" if kind == "rect" else "椭圆" if kind == "ellipse" else "直线/箭头")
        assert [i.kind for i in annotations.list_annotations(window.document.doc)] == expected
        assert window._annotations.count() == 4

    def test_note_tool_click_with_dialog_and_panel_text(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("note")
        hooks.text_input = "界面便签内容"
        click_canvas(window, 0, 200, 600)
        items = annotations.list_annotations(window.document.doc)
        assert len(items) == 1 and items[0].kind == "便签"
        assert items[0].content == "界面便签内容"
        assert hooks.text_dialog_calls == ["添加便签"]
        assert window._annotations.count() == 1
        assert window._tool == "select", "便签工具添加成功后应自动切回选择"

        # 面板里预先填好内容后再次选择便签工具点击，不再弹输入框
        window._set_tool("note")
        qapp.processEvents()
        window._tools._note_text.setPlainText("面板预填便签")
        click_canvas(window, 0, 320, 600)
        items = annotations.list_annotations(window.document.doc)
        assert len(items) == 2
        assert items[1].content == "面板预填便签"
        assert len(hooks.text_dialog_calls) == 1
        assert window._annotations.count() == 2

    def test_image_tool_drag_and_click(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._tools.set_image_path(STAMP_PNG)
        assert window._tools.image_path() == STAMP_PNG
        window._set_tool("image")
        drag_canvas(window, 0, 300, 500, 460, 575)
        assert len(window.document.page(0).get_images(full=True)) == 1
        assert window.document.is_dirty
        assert window._tool == "select", "图片工具插入成功后应自动切回选择"
        window.act_undo.trigger()
        qapp.processEvents()
        assert len(window.document.page(0).get_images(full=True)) == 0

        # 单击按原图尺寸放置（自动裁剪进页面；需重新选择图片工具）
        window._set_tool("image")
        qapp.processEvents()
        click_canvas(window, 0, 100, 640)
        assert len(window.document.page(0).get_images(full=True)) == 1

    def test_image_tool_choose_image_via_dialog(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        hooks.open_file_results = [STAMP_PNG]
        window._tools._choose_image()
        qapp.processEvents()
        assert window._tools.image_path() == STAMP_PNG
        assert window._tool == "image", "选择图片后应自动切到图片工具"
        assert "stamp.png" in window._tools._image_label.text()
        assert not window._tools._image_preview.pixmap().isNull()

    def test_escape_cancels_active_drag(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("ink")
        canvas = window._page_view.canvas()
        start = canvas_point(window, 0, 120, 600)
        QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, start)
        QTest.mouseMove(canvas, canvas_point(window, 0, 200, 640))
        qapp.processEvents()
        assert canvas._drag_active
        QTest.keyClick(canvas, Qt.Key_Escape)
        qapp.processEvents()
        assert not canvas._drag_active
        assert window._tool == "select"
        assert annotations.list_annotations(window.document.doc) == []

    def test_tool_panel_settings_values(self, qapp, window):
        tools = window._tools
        assert tools.settings("text")["font_label"] == "微软雅黑"
        assert tools.settings("text")["align"] in ("left", "center", "right")
        assert tools.settings("shape")["kind"] == "rect"
        assert tools.settings("shape")["fill"] is None
        window._tools._shape_fill_enabled.setChecked(True)
        assert tools.settings("shape")["fill"] is not None
        window._tools._ink_width.setValue(7)
        assert tools.settings("ink")["width"] == pytest.approx(7.0)
        assert tools.settings("highlight")["color"].startswith("#")
        assert tools.settings("image")["path"] == ""


# ======================================================================
# 撤销 / 重做 与页面管理（GUI 层）
# ======================================================================
class TestGuiPageManagement:
    def test_rotate_undo_redo_actions(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        assert window.document.page(0).rotation == 0
        window.act_rotate_right.trigger()
        qapp.processEvents()
        assert window.document.page(0).rotation == 90
        assert window.windowTitle().startswith("*")
        assert window.act_undo.isEnabled() and not window.act_redo.isEnabled()
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.page(0).rotation == 0
        assert window.act_redo.isEnabled()
        window.act_redo.trigger()
        qapp.processEvents()
        assert window.document.page(0).rotation == 90
        window.act_rotate_left.trigger()
        qapp.processEvents()
        assert window.document.page(0).rotation == 0

    def test_delete_page_confirm_and_reject_deleting_all(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        window.goto_page(2)
        assert window._current_page == 2
        hooks.confirm_result = True
        window.act_delete_page.trigger()
        qapp.processEvents()
        assert window.document.page_count == 5
        assert len(hooks.confirms) == 1
        assert "删除" in hooks.confirms[0][0]
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.page_count == 6

        # 全选后删除 → 拒绝并提示，不弹确认
        hooks.reset()
        window._thumbnails.select_all()
        window.delete_pages()
        qapp.processEvents()
        assert window.document.page_count == 6
        assert hooks.confirms == []
        assert len(hooks.warns) == 1 and "至少需要保留 1 页" in hooks.warns[0][1]

        # 用户选择“否”时不删除
        hooks.reset()
        window.goto_page(0)
        hooks.confirm_result = False
        window.delete_pages()
        qapp.processEvents()
        assert window.document.page_count == 6
        assert len(hooks.confirms) == 1

    def test_duplicate_and_move_selection(self, qapp, window, workdir):
        path = make_numbered_pdf(os.path.join(workdir, "four.pdf"), count=4)
        assert open_path(qapp, window, path)
        panel = window._thumbnails
        panel.select_pages([1])
        window.act_duplicate.trigger()
        qapp.processEvents()
        assert window.document.page_count == 5
        assert page_labels(window.document) == ["PAGE1", "PAGE2", "PAGE2", "PAGE3", "PAGE4"]
        window.act_undo.trigger()
        qapp.processEvents()
        assert page_labels(window.document) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4"]

        panel.select_pages([2])
        window.act_move_up.trigger()
        qapp.processEvents()
        assert page_labels(window.document) == ["PAGE1", "PAGE3", "PAGE2", "PAGE4"]
        # 注意：选中项不会跟随移动（见 test_move_keeps_selection_on_moved_pages），
        # 这里重新选中移动后的页面再验证下移逻辑
        panel.select_pages([1])
        window.act_move_down.trigger()
        qapp.processEvents()
        assert page_labels(window.document) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4"]

    def test_move_keeps_selection_on_moved_pages(self, qapp, window, workdir):
        """上移后选中项应跟随移动后的页面（代码中 moved 选择意图）。"""
        path = make_numbered_pdf(os.path.join(workdir, "sel.pdf"), count=4)
        assert open_path(qapp, window, path)
        panel = window._thumbnails
        panel.select_pages([2])
        window.move_pages(-1)
        qapp.processEvents()
        assert page_labels(window.document) == ["PAGE1", "PAGE3", "PAGE2", "PAGE4"]
        assert panel.selected_pages() == [1], "移动后选中项没有跟随移动到新位置"

    def test_thumbnail_reorder_signal_and_invalid_order(self, qapp, window, hooks, workdir):
        path = make_numbered_pdf(os.path.join(workdir, "five.pdf"), count=5)
        assert open_path(qapp, window, path)
        labels = page_labels(window.document)
        window._thumbnails.pagesReordered.emit(list(reversed(range(5))))
        qapp.processEvents()
        assert page_labels(window.document) == list(reversed(labels))
        assert window.document.is_dirty
        window.act_undo.trigger()
        qapp.processEvents()
        assert page_labels(window.document) == labels

        hooks.reset()
        window._thumbnails.pagesReordered.emit([0, 0, 1, 2, 3])
        qapp.processEvents()
        assert page_labels(window.document) == labels
        assert len(hooks.errors) == 1 and hooks.errors[0][0] == "重排失败"

    def test_rotate_selected_pages(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._thumbnails.select_pages([1, 3])
        window._on_thumb_selection_changed([1, 3])
        window.rotate_pages(90)
        qapp.processEvents()
        assert [window.document.page(i).rotation for i in range(6)] == [0, 90, 0, 90, 0, 0]


# ======================================================================
# 查找 / 水印（GUI）
# ======================================================================
class TestGuiSearchAndWatermark:
    def test_search_panel_flow(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        window.focus_search()
        qapp.processEvents()
        assert window._tool == "search"
        assert window._tools.current_tool() == "search"

        edit = window._tools._search_edit
        edit.setText("示例报告")
        QTest.keyClick(edit, Qt.Key_Return)
        qapp.processEvents()
        assert len(window._search_hits) == 6
        assert window._search_index == 0
        assert window._tools._search_count.text() == "第 1 处 / 共 6 处"
        assert "第 1 处 / 共 6 处" in window._status_label.text()

        find_button(window._tools, "下一个").click()
        qapp.processEvents()
        assert window._search_index == 1
        assert window._tools._search_count.text() == "第 2 处 / 共 6 处"
        find_button(window._tools, "上一个").click()
        qapp.processEvents()
        assert window._search_index == 0
        find_button(window._tools, "上一个").click()
        qapp.processEvents()
        assert window._search_index == 5, "上一个应在首条循环到末条"
        assert window._tools._search_count.text() == "第 6 处 / 共 6 处"

        # 无结果
        edit.setText("完全不存在的词ZZZ")
        QTest.keyClick(edit, Qt.Key_Return)
        qapp.processEvents()
        assert window._search_hits == []
        assert window._tools._search_count.text() == "未找到匹配内容"
        assert "未找到" in window._status_label.text()

    def test_highlight_all_search_results(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        window.focus_search()
        edit = window._tools._search_edit
        edit.setText("示例报告")
        QTest.keyClick(edit, Qt.Key_Return)
        qapp.processEvents()
        assert len(window._search_hits) == 6
        window.act_highlight_hits.trigger()
        qapp.processEvents()
        items = annotations.list_annotations(window.document.doc)
        assert len(items) == 6
        assert all(i.kind == "高亮" and i.ours for i in items)
        assert window._annotations.count() == 6
        # 单步撤销全部高亮
        window.act_undo.trigger()
        qapp.processEvents()
        assert annotations.list_annotations(window.document.doc) == []
        assert window._annotations.count() == 0

    def test_highlight_search_without_term_warns(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        window.highlight_search_results()
        qapp.processEvents()
        assert len(hooks.warns) == 1 and "Ctrl+F" in hooks.warns[0][1]
        assert annotations.list_annotations(window.document.doc) == []

    def test_watermark_panel_text_apply_scope_and_undo(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        baseline = [render_bytes(window.document, i) for i in range(6)]
        window._set_tool("watermark")
        tools = window._tools
        tools._wm_text.setText("界面水印测试")
        tools._wm_size.setValue(44)
        assert tools._wm_scope.currentData() == "all"
        tools._emit_watermark("text")
        qapp.processEvents()
        for i in range(6):
            assert mean_abs_diff(render_bytes(window.document, i), baseline[i]) > 0.0015, f"第 {i + 1} 页未应用水印"
        assert window.document.is_dirty

        # 撤销恢复
        window.act_undo.trigger()
        qapp.processEvents()
        for i in range(6):
            assert mean_abs_diff(render_bytes(window.document, i), baseline[i]) < 1e-9

        # 仅当前页（当前页=第 3 页）
        window.goto_page(2)
        tools._wm_scope.setCurrentIndex(1)  # current
        qapp.processEvents()
        assert tools._wm_scope.currentData() == "current"
        tools._emit_watermark("text")
        qapp.processEvents()
        for i in range(6):
            changed = mean_abs_diff(render_bytes(window.document, i), baseline[i]) > 0.0015
            assert changed == (i == 2), f"仅当前页应被加水印（第 {i + 1} 页）"

        # 指定范围（含中文逗号）
        window.act_undo.trigger()
        qapp.processEvents()
        tools._wm_scope.setCurrentIndex(2)  # range
        tools._wm_range.setText("1-2，4")
        qapp.processEvents()
        tools._emit_watermark("text")
        qapp.processEvents()
        for i in range(6):
            changed = mean_abs_diff(render_bytes(window.document, i), baseline[i]) > 0.0015
            assert changed == (i in (0, 1, 3)), f"范围 1-2,4 外页面不应改变（第 {i + 1} 页）"

        # 非法范围：提示且不改变文档
        window.act_undo.trigger()
        qapp.processEvents()
        hooks.reset()
        tools._wm_range.setText("1-99")
        tools._emit_watermark("text")
        qapp.processEvents()
        assert len(hooks.warns) >= 1
        assert any("超出文档范围" in text or "页码范围" in text for _t, text in hooks.warns)
        assert not window.document.is_dirty or window.document.undo_depth == 0

    def test_watermark_panel_empty_text_warns(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("watermark")
        window._tools._wm_text.setText("   ")
        window._tools._emit_watermark("text")
        qapp.processEvents()
        assert any("水印文字" in text or "水印参数" in text for _t, text in hooks.warns)
        assert not window.document.is_dirty
        assert hooks.errors == []

    def test_watermark_panel_image_apply(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("watermark")
        tools = window._tools
        hooks.open_file_results = [STAMP_PNG]
        tools._choose_watermark_image()
        qapp.processEvents()
        assert tools._wm_image_path == STAMP_PNG
        assert "stamp.png" in tools._wm_image_label.text()
        baseline = render_bytes(window.document, 0)
        tools._emit_watermark("image")
        qapp.processEvents()
        assert mean_abs_diff(render_bytes(window.document, 0), baseline) > 0.0015
        # 范围非法
        hooks.reset()
        tools._wm_image_scope.setCurrentIndex(2)
        tools._wm_image_range.setText("abc")
        tools._emit_watermark("image")
        qapp.processEvents()
        assert len(hooks.warns) == 1


# ======================================================================
# 批注面板 / 文档操作 GUI
# ======================================================================
class TestGuiAnnotationPanel:
    def test_annotation_panel_jump_delete_undo(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("highlight")
        drag_canvas(window, 0, 40, 95, 540, 200)
        window._set_tool("note")
        window._tools._note_text.setPlainText("第二条批注")
        click_canvas(window, 0, 300, 500)
        assert window._annotations.count() == 2
        assert window._annotations._list.count() == 2

        # 点击批注条目 → 跳转
        window.goto_page(5)
        panel = window._annotations
        panel._on_item_clicked(panel._list.item(0))
        qapp.processEvents()
        assert window._current_page == 0
        assert panel._delete_btn.isEnabled()

        # 删除选中的批注
        panel._list.setCurrentRow(0)
        panel._delete_current()
        qapp.processEvents()
        assert window._annotations.count() == 1
        assert len(annotations.list_annotations(window.document.doc)) == 1

        # 撤销恢复
        window.act_undo.trigger()
        qapp.processEvents()
        assert window._annotations.count() == 2

    def test_annotation_panel_delete_twice_consecutively(self, qapp, window):
        """连续从批注面板删除两条批注：删除第一条后，第二条仍应能正确删除。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        with window.document.edit() as d:
            annotations.add_highlight(d[0], [pymupdf.Rect(60, 100, 260, 122)], content="第一条")
        with window.document.edit() as d:
            annotations.add_note(d[0], (200, 400), "第二条")
        with window.document.edit() as d:
            annotations.add_shape(d[0], "rect", (80, 300), (220, 380))
        window._after_document_changed()
        qapp.processEvents()
        assert window._annotations.count() == 3

        panel = window._annotations
        panel._list.setCurrentRow(1)  # 便签
        panel._delete_current()
        qapp.processEvents()
        assert window._annotations.count() == 2
        kinds_after_first = [i.kind for i in annotations.list_annotations(window.document.doc)]
        assert kinds_after_first == ["高亮", "矩形"]

        # 再删除列表中的最后一条（矩形）
        panel = window._annotations
        panel._list.setCurrentRow(1)
        panel._delete_current()
        qapp.processEvents()
        kinds_after_second = [i.kind for i in annotations.list_annotations(window.document.doc)]
        assert kinds_after_second == ["高亮"], f"第二次删除失败或误删：{kinds_after_second}"


# ======================================================================
# 保存 / 导出 / 压缩 / 拆分 / 合并 / 提取 / 属性
# ======================================================================
class TestGuiDialogsAndFiles:
    def test_save_as_updates_title_and_clears_dirty(self, qapp, window, hooks, workdir):
        assert open_path(qapp, window, SAMPLE_ZH)
        window.rotate_pages(90)
        qapp.processEvents()
        assert window.windowTitle().startswith("* sample_zh.pdf")
        target = os.path.join(workdir, "另存 结果.pdf")
        hooks.save_file_results = [target]
        assert window.save_as() is True
        qapp.processEvents()
        assert os.path.isfile(target)
        assert window.document.path == os.path.abspath(target)
        assert not window.document.is_dirty
        assert not window.windowTitle().startswith("*")
        assert "另存 结果.pdf" in window.windowTitle()
        assert "已保存" in window._status_label.text()
        with pymupdf.open(target) as reopened:
            assert reopened.page_count == 6 and reopened[0].rotation == 90
        assert target in window._recent or os.path.abspath(target) in window._recent

    def test_save_over_opened_file_via_window(self, qapp, window, hooks, workdir):
        """打开一个已存在文件、编辑后按 Ctrl+S：应成功覆盖保存且不报错。"""
        source = os.path.join(workdir, "待保存.pdf")
        shutil.copyfile(SAMPLE_ZH, source)
        assert open_path(qapp, window, source)
        window.rotate_pages(90)
        qapp.processEvents()
        hooks.reset()
        assert window.save() is True, f"保存失败：{hooks.errors}"
        assert hooks.errors == []
        assert not window.windowTitle().startswith("*")
        with pymupdf.open(source) as reopened:
            assert reopened[0].rotation == 90

    def test_save_untitled_prompts_save_as(self, qapp, window, hooks, workdir):
        window.new_document()
        qapp.processEvents()
        assert window.document.is_open and window.document.page_count == 1
        assert window.windowTitle().startswith("* 未命名.pdf")
        target = os.path.join(workdir, "新建 文档.pdf")
        hooks.save_file_results = [target]
        assert window.save() is True
        assert os.path.isfile(target)
        assert window.document.path == os.path.abspath(target)
        assert not window.windowTitle().startswith("*")

    def test_save_as_cancel_keeps_dirty(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        window.rotate_pages(90)
        hooks.save_file_results = []  # 取消
        assert window.save_as() is False
        assert window.document.is_dirty
        assert window.windowTitle().startswith("*")

    def test_close_prompt_branches(self, qapp, window, hooks, workdir):
        assert open_path(qapp, window, SAMPLE_ZH)
        window.rotate_pages(90)
        qapp.processEvents()

        # 1) 取消：窗口保持打开、文档仍在
        hooks.ask_save = "cancel"
        assert window.close() is False
        qapp.processEvents()
        assert window.isVisible()
        assert window.document.is_open
        assert len(hooks.ask_save_calls) == 1

        # 2) 不保存：关闭窗口并释放文档（内存修改不落盘）
        hooks.ask_save = "discard"
        assert window.close() is True
        qapp.processEvents()
        assert not window.isVisible()
        assert not window.document.is_open
        with pymupdf.open(SAMPLE_ZH) as original:
            assert original[0].rotation == 0

    def test_close_prompt_save_branch_new_document(self, qapp, window, hooks, workdir):
        window.new_document()
        qapp.processEvents()
        target = os.path.join(workdir, "关闭前保存.pdf")
        hooks.ask_save = "save"
        hooks.save_file_results = [target]
        assert window.close() is True
        qapp.processEvents()
        assert os.path.isfile(target)
        with pymupdf.open(target) as reopened:
            assert reopened.page_count == 1

    def test_open_other_file_dirty_prompt_cancel(self, qapp, window, hooks, workdir):
        first = make_numbered_pdf(os.path.join(workdir, "first.pdf"), count=3, prefix="A")
        second = make_numbered_pdf(os.path.join(workdir, "second.pdf"), count=2, prefix="B")
        assert open_path(qapp, window, first)
        window.rotate_pages(90)
        qapp.processEvents()

        hooks.ask_save = "cancel"
        assert window.open_path(second) is False
        qapp.processEvents()
        assert window.document.path == os.path.abspath(first)
        assert len(hooks.ask_save_calls) == 1

        hooks.ask_save = "discard"
        assert window.open_path(second) is True
        qapp.processEvents()
        assert window.document.path == os.path.abspath(second)
        assert window.document.page_count == 2

    def test_export_images_dialog_flow(self, qapp, window, hooks, workdir):
        assert open_path(qapp, window, SAMPLE_ZH)
        out_dir = os.path.join(workdir, "导出 目录")
        hooks.export_options = {"pages": "1-2", "format": "png", "dpi": 96, "out_dir": out_dir}
        window.export_images()
        qapp.processEvents()
        files = sorted(os.listdir(out_dir))
        assert files == ["sample_zh_p001.png", "sample_zh_p002.png"]
        pix = pymupdf.Pixmap(os.path.join(out_dir, files[0]))
        assert abs(pix.width - 595.28 * 96 / 72) <= 2
        assert hooks.infos and hooks.infos[-1][0] == "导出完成"
        assert "已导出 2 张图片" in window._status_label.text()
        assert hooks.errors == []

        # 非法页码范围 → 中文警告、不崩溃
        hooks.reset()
        hooks.export_options = {"pages": "9-20", "format": "png", "dpi": 96, "out_dir": out_dir}
        window.export_images()
        qapp.processEvents()
        assert len(hooks.warns) == 1 and "超出文档范围" in hooks.warns[0][1]
        assert hooks.errors == []

    def test_compress_dialog_flow(self, qapp, window, hooks, workdir):
        assert open_path(qapp, window, SAMPLE_ZH)
        out = os.path.join(workdir, "压缩结果.pdf")
        hooks.compress_options = {"path": out, "subset_fonts": True}
        window.compress_pdf()
        qapp.processEvents()
        assert os.path.isfile(out)
        assert hooks.infos and hooks.infos[-1][0] == "压缩完成"
        message = hooks.infos[-1][1]
        assert "压缩前" in message and "压缩后" in message and "压缩率" in message
        assert "6 页" in message
        assert "压缩完成" in window._status_label.text()
        with pymupdf.open(out) as reopened:
            assert reopened.page_count == 6
            assert "示例报告" in reopened[0].get_text()
        assert hooks.errors == []

    def test_document_properties_and_help_dialogs(self, qapp, window, hooks):
        assert open_path(qapp, window, SAMPLE_ZH)
        window.show_properties()
        qapp.processEvents()
        assert len(hooks.properties_seen) == 1
        info = hooks.properties_seen[0]
        assert info.page_count == 6
        assert info.file_size == os.path.getsize(SAMPLE_ZH)
        assert info.is_encrypted is False
        window.show_shortcuts()
        window.show_about()
        assert hooks.shortcuts_shown == 1 and hooks.about_shown == 1
        assert hooks.errors == []

    def test_split_dialog_flow(self, qapp, window, hooks, workdir):
        assert open_path(qapp, window, SAMPLE_ZH)
        out_dir = os.path.join(workdir, "拆分 输出")
        hooks.split_options = {"mode": "ranges", "ranges": "1-3,5", "every": 1, "out_dir": out_dir}
        window.split_pdf()
        qapp.processEvents()
        names = sorted(os.listdir(out_dir))
        assert names == ["sample_zh_part1.pdf", "sample_zh_part2.pdf"]
        with pymupdf.open(os.path.join(out_dir, names[0])) as p1:
            assert p1.page_count == 3
        with pymupdf.open(os.path.join(out_dir, names[1])) as p2:
            assert p2.page_count == 1
        assert hooks.infos and hooks.infos[-1][0] == "拆分完成"
        assert "已拆分为 2 个文件" in window._status_label.text()

        # 每 N 页拆分
        hooks.reset()
        out_dir2 = os.path.join(workdir, "拆分 every")
        hooks.split_options = {"mode": "every", "ranges": "", "every": 4, "out_dir": out_dir2}
        window.split_pdf()
        qapp.processEvents()
        assert len(os.listdir(out_dir2)) == 2

        # 非法范围 → 中文错误
        hooks.reset()
        hooks.split_options = {"mode": "ranges", "ranges": "abc", "every": 1, "out_dir": out_dir}
        window.split_pdf()
        qapp.processEvents()
        assert len(hooks.errors) == 1 and hooks.errors[0][0] == "拆分失败"

    def test_merge_insert_dialog_flow(self, qapp, window, hooks, workdir):
        path = make_numbered_pdf(os.path.join(workdir, "base.pdf"), count=3, prefix="A")
        assert open_path(qapp, window, path)

        # 追加到末尾
        hooks.merge_options = {"paths": [SAMPLE_B], "position": None}
        window.merge_pdf()
        qapp.processEvents()
        assert window.document.page_count == 6
        assert "附录文档" in window.document.page_text(3)
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.page_count == 3

        # 插入到第 2 页之前
        hooks.reset()
        hooks.merge_options = {"paths": [SAMPLE_B], "position": 1}
        window.merge_pdf()
        qapp.processEvents()
        assert window.document.page_count == 6
        assert "A1" in window.document.page_text(0)
        assert "附录文档" in window.document.page_text(1)
        assert "A2" in window.document.page_text(4)
        assert window.document.page_count == 6

        # 文件不存在 → 中文错误
        hooks.reset()
        hooks.merge_options = {"paths": [os.path.join(workdir, "nope.pdf")], "position": None}
        window.merge_pdf()
        qapp.processEvents()
        assert len(hooks.errors) == 1 and hooks.errors[0][0] == "合并失败"

    def test_extract_selected_flow(self, qapp, window, hooks, workdir):
        path = make_numbered_pdf(os.path.join(workdir, "src.pdf"), count=5)
        assert open_path(qapp, window, path)
        window._thumbnails.select_pages([1, 3])
        target = os.path.join(workdir, "提取 选中.pdf")
        hooks.save_file_results = [target]
        window.extract_selected()
        qapp.processEvents()
        assert os.path.isfile(target)
        with pymupdf.open(target) as out:
            assert out.page_count == 2
            assert "PAGE2" in out[0].get_text()
            assert "PAGE4" in out[1].get_text()
        assert hooks.infos and hooks.infos[-1][0] == "提取完成"
        assert "已提取" in window._status_label.text()

    def test_split_dialog_switching_to_every_mode(self, qapp):
        """用户点选“每 N 页拆分”后，对话框应切换到 every 模式（单选互斥）。"""
        from pdf_editor.ui import dialogs

        split = dialogs.SplitDialog(None, 6)
        split._dir_edit.setText("D:/split")
        split._every_radio.setChecked(True)
        split._every_spin.setValue(2)
        qapp.processEvents()
        assert not split._range_radio.isChecked(), "选择“每 N 页拆分”后“按范围拆分”仍未取消选中（单选框不互斥）"
        assert split._every_spin.isEnabled()
        opts = split.options()
        assert opts["mode"] == "every" and opts["every"] == 2
        split.close()

    def test_status_bar_operation_feedback_not_overwritten(self, qapp, window):
        """操作完成后状态栏应显示对应提示，而不是立刻被“就绪”覆盖。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        results: dict[str, str] = {}

        window.rotate_pages(90)
        qapp.processEvents()
        results["rotate"] = window._status_label.text()

        window._set_tool("highlight")
        drag_canvas(window, 0, 40, 95, 540, 200)
        qapp.processEvents()
        results["highlight"] = window._status_label.text()

        window._set_tool("watermark")
        window._tools._emit_watermark("text")
        qapp.processEvents()
        results["watermark"] = window._status_label.text()

        window.delete_pages()
        qapp.processEvents()
        results["delete"] = window._status_label.text()

        expected = {
            "rotate": "旋转",
            "highlight": "高亮",
            "watermark": "水印",
            "delete": "删除",
        }
        missing = {key: results[key] for key, word in expected.items() if word not in results[key]}
        assert not missing, f"状态栏操作提示被覆盖：{missing}"

    def test_dialog_option_models(self, qapp):
        from pdf_editor.core.document import DocInfo
        from pdf_editor.ui import dialogs

        # 导出图片对话框
        dlg = dialogs.ExportImagesDialog(None, 6, "1,3")
        dlg._pages_edit.setText("1-2, 5")
        dlg._format_combo.setCurrentIndex(1)
        opts = dlg.options()
        assert opts == {"pages": "1-2, 5", "format": "jpg", "dpi": 150, "out_dir": ""}
        dlg._dpi_combo.setCurrentIndex(2)
        dlg._dir_edit.setText("D:/out")
        opts = dlg.options()
        assert opts["dpi"] == 300 and opts["out_dir"] == "D:/out"
        dlg.close()

        # 拆分对话框：默认按范围
        split = dialogs.SplitDialog(None, 6)
        assert split.options()["mode"] == "ranges"
        assert split.options()["ranges"] == "1-3,4-6"
        split._range_edit.setText("1-2,4")
        split._dir_edit.setText("D:/split")
        opts = split.options()
        assert opts["mode"] == "ranges" and opts["ranges"] == "1-2,4" and opts["out_dir"] == "D:/split"
        split._range_radio.setChecked(False)
        split._every_radio.setChecked(True)
        split._every_spin.setValue(2)
        assert split.options()["mode"] == "every"
        assert split.options()["every"] == 2
        assert not split._range_edit.isEnabled() and split._every_spin.isEnabled()
        split.close()

        # 合并对话框
        merge = dialogs.MergeDialog(None, 6, 2)
        assert merge.options() == {"paths": [], "position": None}
        merge._append_path(SAMPLE_B)
        merge._append_path(SAMPLE_ZH)
        opts = merge.options()
        assert len(opts["paths"]) == 2 and opts["position"] is None
        merge._insert_radio.setChecked(True)
        merge._insert_spin.setValue(3)
        opts = merge.options()
        assert opts["position"] == 2
        merge._list.setCurrentRow(1)
        merge._move_selected(-1)
        assert merge.paths()[0] == SAMPLE_ZH
        merge._list.setCurrentRow(0)
        merge._remove_selected()
        assert merge.paths() == [SAMPLE_B]
        merge.close()

        # 压缩对话框
        comp = dialogs.CompressDialog(None, "D:/out.pdf", 1000)
        assert comp.options() == {"path": "D:/out.pdf", "subset_fonts": True}
        comp._subset_check.setChecked(False)
        assert comp.options()["subset_fonts"] is False
        comp.close()

        # 属性对话框展示内容
        info = DocInfo(path=None, page_count=6, file_size=1234, is_encrypted=False,
                       title="", author="", pdf_version="PDF 1.7", first_page_size=(595.28, 841.89))
        prop = dialogs.PropertiesDialog(None, info)
        texts = " ".join(lbl.text() for lbl in prop.findChildren(QLabel))
        assert "6 页" in texts and "1.2 KB" in texts and "PDF 1.7" in texts
        prop.close()

        # 密码对话框（含错误提示）
        pwd = dialogs.PasswordDialog(None, "a.pdf", wrong=True)
        assert pwd.password() == ""
        error_label = pwd._error_label
        assert not error_label.isHidden() and "密码错误" in error_label.text()
        pwd.close()


# ======================================================================
# 真实截图（人工视觉审查用）与可访问性
# ======================================================================
class TestVisualAndAccessibility:
    def test_generate_review_screenshots(self, qapp, window, hooks):
        """生成欢迎页 / 打开文档 / 编辑后（批注+水印+搜索）三张界面截图。"""
        os.makedirs(SHOT_DIR, exist_ok=True)
        window.resize(1360, 860)
        qapp.processEvents()

        def grab(name: str) -> str:
            qapp.processEvents()
            path = os.path.join(SHOT_DIR, name)
            pixmap = window.grab()
            assert not pixmap.isNull()
            assert pixmap.save(path), f"截图保存失败：{path}"
            assert os.path.isfile(path) and os.path.getsize(path) > 10_000
            return path

        # 1) 欢迎页
        welcome_path = grab("01_welcome.png")
        assert window._center.currentWidget() is window._welcome

        # 2) 打开文档 + 缩略图渲染完成
        assert open_path(qapp, window, SAMPLE_ZH)
        assert wait_thumbnails(qapp, window, timeout=12.0)
        open_path_shot = grab("02_open_document.png")

        # 3) 编辑：文字、高亮、手绘、形状、便签、图片、文字水印
        window._set_tool("text")
        hooks.text_input = "编辑测试：这是一段中文批注文字\n第二行 Hello PDF"
        click_canvas(window, 0, 70, 500)
        window._set_tool("highlight")
        drag_canvas(window, 0, 40, 150, 540, 240)
        window._set_tool("ink")
        drag_canvas(window, 0, 120, 330, 300, 390, steps=8)
        window._set_tool("shape")
        window._tools._shape_kind.setCurrentIndex(0)
        qapp.processEvents()
        drag_canvas(window, 0, 340, 330, 500, 410)
        window._set_tool("note")
        window._tools._note_text.setPlainText("便签：请复核第 1 页")
        click_canvas(window, 0, 380, 470)
        window._set_tool("image")
        window._tools.set_image_path(STAMP_PNG)
        drag_canvas(window, 0, 100, 460, 260, 530)
        window._set_tool("watermark")
        window._tools._wm_text.setText("内部资料 请勿外传")
        window._tools._wm_scope.setCurrentIndex(0)
        window._tools._emit_watermark("text")
        qapp.processEvents()
        assert window._annotations.count() >= 3
        assert window.document.is_dirty

        # 查找并保留查找高亮，再截图（工具面板显示水印设置）
        window.focus_search()
        window._tools._search_edit.setText("示例报告")
        QTest.keyClick(window._tools._search_edit, Qt.Key_Return)
        qapp.processEvents()
        assert len(window._search_hits) == 6
        window._set_tool("watermark")
        qapp.processEvents()
        edited_path = grab("03_edited_watermark.png")

        # 4) 查找面板激活状态
        window.focus_search()
        qapp.processEvents()
        search_path = grab("04_search_panel.png")

        # 5) 对话框外观（非模态 show 后抓控件自身）
        real = hooks.real_dialogs
        export_dlg = real["ExportImagesDialog"](window, 6, "")
        export_dlg.show()
        qapp.processEvents()
        export_path = os.path.join(SHOT_DIR, "05_export_dialog.png")
        assert export_dlg.grab().save(export_path)
        export_dlg.close()

        prop_dlg = real["PropertiesDialog"](window, window.document.info())
        prop_dlg.show()
        qapp.processEvents()
        prop_path = os.path.join(SHOT_DIR, "05_properties_dialog.png")
        assert prop_dlg.grab().save(prop_path)
        prop_dlg.close()

        for path in (welcome_path, open_path_shot, edited_path, search_path, export_path, prop_path):
            assert os.path.getsize(path) > 5000

    def test_tooltips_shortcuts_and_icons(self, qapp, window):
        # 关键动作：有中文文本、tooltip、快捷键
        expected_shortcuts = {
            "act_new": "Ctrl+N", "act_open": "Ctrl+O", "act_save": "Ctrl+S",
            "act_save_as": "Ctrl+Shift+S", "act_undo": "Ctrl+Z", "act_redo": "Ctrl+Y",
            "act_search": "Ctrl+F", "act_zoom_in": "Ctrl+=", "act_zoom_out": "Ctrl+-",
            "act_fit_width": "Ctrl+1", "act_fit_page": "Ctrl+0", "act_actual_size": "Ctrl+2",
            "act_toggle_thumbs": "F4", "act_prev_page": "PgUp", "act_next_page": "PgDown",
            "act_shortcuts": "F1", "act_exit": "Ctrl+Q", "act_select_all_pages": "Ctrl+A",
        }
        for attr, shortcut in expected_shortcuts.items():
            action = getattr(window, attr)
            assert action.shortcut().toString() == shortcut, f"{attr} 快捷键应为 {shortcut}"
            assert action.toolTip().strip() != "", f"{attr} 缺少 tooltip"
            assert action.statusTip().strip() != "", f"{attr} 缺少 statusTip"
            assert action.text().strip() != ""
        assert {s.toString() for s in window.act_redo.shortcuts()} == {"Ctrl+Y", "Ctrl+Shift+Z"}
        assert window.act_new.shortcut().toString() == "Ctrl+N"

        # 所有工具栏按钮（排除分隔符与溢出按钮）都有非空 tooltip 与中文文本
        for toolbar in window._toolbars:
            for action in toolbar.actions():
                if action.isSeparator():
                    continue
                assert action.toolTip().strip() != "", f"工具栏动作缺少 tooltip：{action.text()}"
                assert action.iconText().strip() != ""
            for button in toolbar.findChildren(QToolButton):
                action = button.defaultAction()
                if action is None or action.isSeparator():
                    continue
                if button.objectName() == "qt_toolbar_ext_button":
                    continue
                assert button.toolTip().strip() != "", f"工具按钮缺少 tooltip：{button.text()}"

        # 关键按钮图标非空且确实绘制了内容
        icon_actions = [
            window.act_open, window.act_save, window.act_save_as, window.act_export,
            window.act_compress, window.act_undo, window.act_redo, window.act_rotate_left,
            window.act_rotate_right, window.act_move_up, window.act_move_down,
            window.act_duplicate, window.act_delete_page, window.act_extract,
            window.act_split, window.act_merge, window.act_zoom_in, window.act_zoom_out,
            window.act_fit_width, window.act_fit_page, window.act_actual_size,
            window.act_toggle_thumbs, window.act_watermark, window.act_search,
        ] + [window._tool_actions[key] for key in ("select", "text", "highlight", "ink", "shape", "image", "note")]
        for action in icon_actions:
            icon = action.icon()
            assert not icon.isNull(), f"{action.text()} 缺少图标"
            pixmap = icon.pixmap(20, 20)
            assert not pixmap.isNull()
            image = pixmap.toImage()
            visible = sum(
                1 for y in range(image.height()) for x in range(image.width())
                if image.pixelColor(x, y).alpha() > 0
            )
            assert visible > 5, f"{action.text()} 的图标内容为空"

        # 自绘图标（无 emoji）：界面文本中不出现 emoji 字符
        texts: list[str] = []
        for action in window.findChildren(QAction):
            texts.extend([action.text(), action.toolTip(), action.statusTip(), action.iconText()])
        for label in window.findChildren(QLabel):
            texts.append(label.text())
        for button in window.findChildren(QPushButton):
            texts.extend([button.text(), button.toolTip()])
        emoji_chars = set()
        for text in texts:
            for ch in text or "":
                code = ord(ch)
                if code >= 0x1F000 or 0x2700 <= code <= 0x27BF or 0x2600 <= code <= 0x26FF or code == 0xFE0F:
                    emoji_chars.add((ch, hex(code)))
        assert not emoji_chars, f"界面文本中发现 emoji / 装饰符号：{emoji_chars}"

        # 中文界面字体与渲染能力
        families = set(QFontDatabase.families())
        assert "Microsoft YaHei" in families or "微软雅黑" in families, "缺少中文字体"
        assert window.font().family() != ""
        metrics = QFontMetrics(window.font())
        assert metrics.horizontalAdvance("中文界面测试") > 20
        assert window._page_spin.toolTip().strip() != ""

        # 菜单快捷键与提示一致（抽查：菜单动作就是同一批 QAction）
        files_menu = window.menuBar().actions()[0].menu()
        assert files_menu is not None
        menu_texts = [action.text() for action in files_menu.actions()]
        assert "新建空白文档" in menu_texts and "打开…" in menu_texts and "保存" in menu_texts

    def test_status_bar_and_panel_tooltips(self, qapp, window):
        assert open_path(qapp, window, SAMPLE_ZH)
        assert window._page_spin.toolTip() != ""
        assert window._page_total_label.text() == "/ 共 6 页"
        assert window._zoom_label.text().startswith("缩放 ")
        assert window._annotations._delete_btn.text() == "删除所选批注"
        # 面板标题
        assert window._tools._title_label.text() == "浏览 / 选择"
        window._set_tool("text")
        assert window._tools._title_label.text() == "文字工具"


# ======================================================================
# 空状态健壮性
# ======================================================================
class TestEmptyStateRobustness:
    def test_all_operations_without_document_are_safe(self, qapp, window, hooks):
        calls = [
            lambda: window.rotate_pages(90),
            lambda: window.rotate_pages(-90),
            lambda: window.delete_pages(),
            lambda: window.move_pages(-1),
            lambda: window.move_pages(1),
            lambda: window.duplicate_pages(),
            window.extract_selected,
            window.split_pdf,
            window.merge_pdf,
            window.export_images,
            window.compress_pdf,
            window.show_properties,
            window.undo,
            window.redo,
            window.zoom_in,
            window.zoom_out,
            window.fit_width,
            window.fit_page,
            window.actual_size,
            window.highlight_search_results,
            window.focus_search,
            window.toggle_thumbnails,
        ]
        for call in calls:
            call()
            qapp.processEvents()
        # 工具请求在无文档时也不应崩溃
        window._on_text_requested(0, (10, 10, 100, 80))
        window._on_highlight_requested(0, (10, 10, 100, 80))
        window._on_ink_requested(0, [[(10, 10), (20, 20)]])
        window._on_shape_requested(0, "rect", (10, 10), (80, 80))
        window._on_image_requested(0, (10, 10, 80, 80))
        window._on_note_requested(0, (10, 10))
        window._on_annotation_delete(0, 1)
        window._on_annotation_jump(0, None)
        window._on_zoom_requested(1)
        window._on_watermark_requested({"kind": "text", "text": "水印"})
        window.toggle_thumbnails()
        qapp.processEvents()

        assert hooks.errors == [], f"空状态操作不应弹出错误：{hooks.errors}"
        assert any("请先打开" in text or "PDF" in text for _t, text in hooks.warns)
        assert not window.document.is_open
        assert window._center.currentWidget() is window._welcome
        window.new_document()
        qapp.processEvents()
        assert window.document.page_count == 1

    def test_empty_state_keyboard_shortcuts_safe(self, qapp, window, hooks):
        QTest.keyClick(window, Qt.Key_Escape)
        QTest.keyClick(window, Qt.Key_Z, Qt.ControlModifier)
        QTest.keyClick(window, Qt.Key_Y, Qt.ControlModifier)
        QTest.keyClick(window, Qt.Key_Plus, Qt.ControlModifier)
        qapp.processEvents()
        assert hooks.errors == []
        assert not window.document.is_open
