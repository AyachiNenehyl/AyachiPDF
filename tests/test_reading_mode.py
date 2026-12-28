"""仅阅读模式（F11）专项测试：沉浸布局、只读防误触、平滑滚动、触控板手势与阅读配色。

覆盖范围：
- 界面零件（``pdf_editor.ui.reading``）：配色定义、底部悬浮条刷新 / 查找提交信号、
  顶部进度条、进入提示自动隐藏、眼睛图标；
- 进入 / 退出：隐藏菜单栏 / 工具栏 / 缩略图 / 右侧面板 / 状态栏、默认适宽、只读工具、
  退出恢复工具 / 缩放 / 分割比例 / 面板可见性、F11 防重复触发、关闭窗口自动退出、
  打开新文件保持阅读模式、无文档安全返回；
- 只读防误触：点击不选中、拖动平移不改文档、双击改为适宽 / 整页切换不弹改字、
  工具切换被拒绝、Delete / Backspace / Ctrl+Z / Ctrl+Y / 可打印字符被吞、文档不置脏；
- 键盘：空格 / Shift+空格 / PageUp / PageDown 平滑翻屏、↑↓ 小步滚动、Home / End、
  ← → 翻页（放大后可横向滚动时横向平移）、+ / - 锚点缩放、Ctrl+0/1/2、Esc / F11 退出；
- 触控板与滚轮：滚轮按格平滑滚动、``pixelDelta`` 双指 2D 滚动、Shift 横向、
  Ctrl+滚轮以光标为锚缩放、捏合手势（原生手势回调）与智能缩放、拖动平移（光标切换）、
  非阅读模式保持原有直接滚动行为；
- 阅读配色：原色 / 护眼 / 豆沙绿 / 夜间（整页反色）实际绘制像素、画布底色、
  切换即重建缓存、记住选择、退出恢复常规外观；
- 悬浮条自动隐藏 / 鼠标活动唤醒 / 光标隐藏与恢复 / 查找框聚焦时保持显示；
- 悬浮条随阅读方向滑动（v1.6.2）：向下滚动 / 翻屏时向下滑出隐藏、向上返回时滑回，
  动画逐帧位置、小幅反向抖动防闪烁、拖动平移联动、翻页按钮不隐藏、查找立即恢复；
- 阅读进度条与页码同步、窗口缩放按适宽自动重算、悬浮条查找（回车 / Shift+回车 / Esc）；
- 缩放上限 10 倍（1000%）与高倍分块渲染（只渲染可见分块、裁剪位图与整页一致）；
- 进入阅读模式页面居中：短文档 / 短页垂直居中、长页页顶留白且水平居中、多页对齐当前页、
  整页模式居中、窗口缩放保持对齐、滚动 / 锚点缩放解除对齐。
"""

from __future__ import annotations

import os
import time

import pymupdf
import pytest
from PySide6.QtCore import QAbstractAnimation, QEvent, QPoint, QPointF, QRectF, QSettings, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from pdf_editor import APP_NAME, APP_ORG
from pdf_editor.core import overlays
from pdf_editor.ui import icons, reading
from pdf_editor.ui.reading import (
    DEFAULT_THEME,
    READING_THEMES,
    ReadingBar,
    ReadingHint,
    ReadingProgress,
    get_theme,
    is_valid_theme,
)
from pdf_editor.ui.page_view import (
    FULL_RENDER_MAX_PIXELS,
    MARGIN,
    READING_PAGE_TOP_MARGIN,
    ZOOM_MAX,
)

SAMPLE_ZH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples", "sample_zh.pdf")


# ======================================================================
# 公共辅助
# ======================================================================
@pytest.fixture(autouse=True)
def _reset_reading_theme(window):
    """每个用例都从“原色”开始，避免测试间通过 QSettings 互相影响。"""
    window._settings.setValue("reading_theme", DEFAULT_THEME)
    window._reading_theme = DEFAULT_THEME
    yield
    if window._reading_mode:
        window.exit_reading_mode()


def pump(qapp, rounds: int = 3, pause: float = 0.01) -> None:
    """处理挂起的事件 / 布局定时器。"""
    for _ in range(rounds):
        qapp.processEvents()
        time.sleep(pause)
    qapp.processEvents()


def wait_until(qapp, condition, timeout: float = 4.0, interval: float = 0.01) -> bool:
    """处理事件直到条件成立或超时。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        qapp.processEvents()
        if condition():
            return True
        time.sleep(interval)
    qapp.processEvents()
    return bool(condition())


def make_blank_text_pdf(path: str, count: int = 4, keyword: str = "Ayachi") -> str:
    """生成每页带少量文字与大片空白的测试 PDF（便于采样页面底色）。"""
    doc = pymupdf.open()
    for index in range(count):
        page = doc.new_page(width=595.28, height=841.89)
        page.insert_text((60, 80), f"{keyword} PAGE {index + 1}", fontname="helv", fontsize=18,
                         color=(0.1, 0.1, 0.1))
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def open_doc(qapp, window, path: str) -> None:
    """打开文档并处理事件。"""
    assert window.open_path(path)
    pump(qapp)


def enter_reading(qapp, window, path: str) -> None:
    """打开文档并进入仅阅读模式（不触发真实全屏，便于自动化）。"""
    open_doc(qapp, window, path)
    assert window.enter_reading_mode(fullscreen=False)
    pump(qapp)


def canvas_page_point(window, page_index: int, x_pt: float, y_pt: float) -> QPoint:
    """页面坐标（pt）→ 画布控件坐标（像素）。"""
    canvas = window._page_view.canvas()
    rect = canvas.page_rects()[page_index]
    zoom = window._page_view.zoom()
    return QPoint(int(round(rect.x() + x_pt * zoom)), int(round(rect.y() + y_pt * zoom)))


def wheel_event(window, pos: QPointF, angle: QPoint = QPoint(0, 0), pixel: QPoint = QPoint(0, 0),
                modifier=Qt.NoModifier) -> QWheelEvent:
    """构造视口内位置 ``pos`` 的滚轮 / 触控板事件（全局坐标与视口位置一致）。"""
    viewport = window._page_view.viewport()
    global_pos = viewport.mapToGlobal(pos.toPoint())
    return QWheelEvent(pos, QPointF(global_pos), pixel, angle, Qt.NoButton, modifier,
                       Qt.NoScrollPhase, False)


def send_wheel(window, qapp, event: QWheelEvent) -> None:
    """把滚轮事件投递给页面视图（与真实滚轮路径一致）。"""
    window._page_view.wheelEvent(event)
    qapp.processEvents()


def settle_smooth(qapp, window, timeout: float = 4.0) -> None:
    """等待平滑滚动动画收敛。"""
    pv = window._page_view
    assert wait_until(qapp, lambda: not pv.is_smooth_scrolling(), timeout=timeout), "平滑滚动未在限定时间内停止"
    pump(qapp, 2, 0.005)


def page_point_under(window, viewport_pos: QPointF):
    """视口坐标下对应的 (页序号, 页内 x, 页内 y)。"""
    pv = window._page_view
    cx = pv.horizontalScrollBar().value() + viewport_pos.x()
    cy = pv.verticalScrollBar().value() + viewport_pos.y()
    return pv.canvas()._page_at(QPointF(cx, cy))


def viewport_pos_of_page_point(window, page_index: int, px: float, py: float) -> tuple[float, float]:
    """页内坐标 → 视口坐标（用于检查锚点缩放是否漂移）。"""
    pv = window._page_view
    rect = pv.canvas().page_rects()[page_index]
    zoom = pv.zoom()
    return (rect.x() + px * zoom - pv.horizontalScrollBar().value(),
            rect.y() + py * zoom - pv.verticalScrollBar().value())


def grab_pixel(widget, x: int, y: int) -> tuple[int, int, int]:
    """抓取控件逻辑坐标 ``(x, y)`` 处像素 RGB（自动处理高 DPI 缩放）。"""
    return image_pixel(widget.grab().toImage(), x, y)


def image_pixel(image, x: int, y: int) -> tuple[int, int, int]:
    """读取抓图 ``QImage`` 在逻辑坐标 ``(x, y)`` 处的 RGB（按设备像素比换算）。"""
    ratio = float(image.devicePixelRatio() or 1.0)
    px = max(0, min(image.width() - 1, int(round(x * ratio))))
    py = max(0, min(image.height() - 1, int(round(y * ratio))))
    color = image.pixelColor(px, py)
    return color.red(), color.green(), color.blue()


# ======================================================================
# 1. 界面零件
# ======================================================================
class TestReadingParts:
    def test_theme_table_and_fallback(self):
        keys = [item.key for item in READING_THEMES]
        assert keys == ["paper", "sepia", "green", "night"]
        assert all(item.label for item in READING_THEMES)
        assert get_theme("night").invert is True and get_theme("night").tint
        assert get_theme("sepia").invert is False and get_theme("sepia").tint
        assert get_theme("paper").tint is None and get_theme("paper").invert is False
        assert get_theme("不存在的配色").key == DEFAULT_THEME
        assert get_theme(None).key == DEFAULT_THEME
        assert is_valid_theme("green") and not is_valid_theme("neon")

    def test_read_icon_is_drawn(self, qapp):
        icon = icons.get_icon("read")
        assert not icon.isNull()
        image = icon.pixmap(20, 20).toImage()
        visible = sum(
            1 for y in range(image.height()) for x in range(image.width())
            if image.pixelColor(x, y).alpha() > 0
        )
        assert visible > 20, "仅阅读图标应有可见像素"

    def test_bar_basic_updates(self, qapp):
        bar = ReadingBar()
        bar.set_page(0, 6)
        assert bar._page_label.text() == "1 / 6"
        bar.set_page(9, 6)
        assert bar._page_label.text() == "6 / 6"
        bar.set_page(-3, 6)
        assert bar._page_label.text() == "1 / 6"
        bar.set_page(0, 0)
        assert bar._page_label.text() == "1 / 1"
        bar.set_zoom(125)
        assert bar._zoom_label.text() == "125%"
        bar.set_document_name("很长的文件名_" + "测试" * 40 + ".pdf")
        assert bar._title_label.isVisibleTo(bar)
        assert bar._title_label.toolTip().endswith(".pdf")
        assert len(bar._title_label.text()) < len(bar._title_label.toolTip()), "过长文件名应省略显示"
        # 所有按钮均有中文提示（非空）
        for button in bar.findChildren(type(bar._prev_btn)):
            assert button.toolTip().strip(), f"悬浮条按钮缺少提示：{button.text()}"

    def test_bar_theme_signal_and_sync(self, qapp):
        bar = ReadingBar()
        emitted: list[str] = []
        bar.themeChanged.connect(emitted.append)
        bar.set_theme("sepia")
        assert emitted == [], "程序同步下拉框不应反向发信号"
        assert bar.current_theme() == "sepia"
        assert bar._theme_combo.currentData() == "sepia"
        index = bar._theme_combo.findData("night")
        bar._theme_combo.setCurrentIndex(index)
        assert emitted == ["night"]
        assert bar.current_theme() == "night"
        bar.set_theme("非法")
        assert bar.current_theme() == DEFAULT_THEME

    def test_bar_search_count_visibility(self, qapp):
        bar = ReadingBar()
        bar.set_search_count(-1, 0, query="")
        assert not bar._search_count.isVisibleTo(bar)
        assert not bar._search_prev_btn.isVisibleTo(bar)
        assert not bar._search_next_btn.isVisibleTo(bar)
        bar.set_search_count(-1, 0, query="无结果")
        assert bar._search_count.isVisibleTo(bar)
        assert bar._search_count.text() == "未找到"
        assert not bar._search_prev_btn.isVisibleTo(bar)
        bar.set_search_count(1, 5, query="A")
        assert bar._search_count.text() == "2/5"
        assert bar._search_prev_btn.isVisibleTo(bar)
        assert bar._search_next_btn.isVisibleTo(bar)
        bar.set_search_count(0, 1, query="A")
        assert bar._search_count.text() == "1/1"

    def test_bar_search_submit_signals(self, qapp):
        bar = ReadingBar()
        bar.show()
        qapp.processEvents()
        got: list[tuple[str, bool]] = []
        bar.searchSubmitted.connect(lambda text, shift: got.append((text, bool(shift))))
        bar._search_edit.setText("关键词")
        QTest.keyClick(bar._search_edit, Qt.Key_Return)
        qapp.processEvents()
        assert got == [("关键词", False)]
        QTest.keyClick(bar._search_edit, Qt.Key_Return, Qt.ShiftModifier)
        qapp.processEvents()
        assert got[-1] == ("关键词", True)
        bar.clear_search_text()
        assert bar.search_text() == ""
        bar.set_search_text("abc")
        assert bar.search_text() == "abc"
        assert bar.owns_search_widget(bar._search_edit)
        assert not bar.owns_search_widget(bar)
        bar.close()

    def test_progress_widget(self, qapp):
        progress = ReadingProgress()
        progress.resize(200, 3)
        progress.set_progress(0.25)
        assert progress.progress() == pytest.approx(0.25)
        progress.set_progress(3.0)
        assert progress.progress() == 1.0
        progress.set_progress(-1.0)
        assert progress.progress() == 0.0
        progress.set_progress(0.5)
        image = progress.grab().toImage()
        ratio = float(image.devicePixelRatio() or 1.0)
        assert abs(image.width() - 200 * ratio) <= 2 and abs(image.height() - 3 * ratio) <= 2
        # 左半段应为进度条主色（橙红），右半段应比左半段暗（仅半透明底轨）
        left = image_pixel(image, 40, 1)
        right = image_pixel(image, 170, 1)
        assert left[0] > 200 and left[1] < 140 and left[2] < 120
        assert sum(right) < sum(left)

    def test_hint_show_and_auto_hide(self, qapp):
        hint = ReadingHint()
        hint.show_message("测试提示", 80)
        qapp.processEvents()
        assert hint.isVisible()
        assert hint.text() == "测试提示"
        assert wait_until(qapp, lambda: not hint.isVisible(), timeout=2.0)
        hint.show_message("再来一次", 5000)
        assert hint.isVisible()
        hint.dismiss()
        assert not hint.isVisible()


# ======================================================================
# 2. 进入 / 退出
# ======================================================================
class TestEnterExit:
    def test_action_entry_and_no_document_guard(self, qapp, window):
        assert window.act_reading.text() == "仅阅读模式"
        assert window.act_reading.shortcut().toString() == "F11"
        assert window.act_reading.iconText() == "阅读"
        assert not window.act_reading.icon().isNull()
        assert not window.act_reading.isEnabled(), "无文档时仅阅读动作应禁用"
        assert window.act_reading in window._toolbars[1].actions()
        view_menu = [a.menu() for a in window.menuBar().actions() if a.menu() and "视图" in a.text()][0]
        assert window.act_reading in view_menu.actions()
        assert window.enter_reading_mode(fullscreen=False) is False
        assert not window.is_reading_mode()
        # 没有文档时 toggle 也安全
        window._reading_toggle_guard = 0.0
        window.toggle_reading_mode()
        assert not window._reading_mode and not window.act_reading.isChecked()

    def test_enter_hides_all_chrome_and_fits_width(self, qapp, window):
        open_doc(qapp, window, SAMPLE_ZH)
        width_before = window._page_view.viewport_width()
        revision = window.document.revision
        tool_before = window._tool
        zoom_before = window._zoom
        splitter_before = window._splitter.sizes()
        assert window.enter_reading_mode(fullscreen=False)
        pump(qapp)
        assert window.is_reading_mode() and window.act_reading.isChecked()
        # 常规框架全部隐藏
        assert window.menuBar().isHidden()
        assert all(tb.isHidden() for tb in window._toolbars)
        assert window._thumbnails.isHidden()
        assert window._right_panel.isHidden()
        assert window.statusBar().isHidden()
        # 画布铺满窗口
        assert window._page_view.viewport_width() > width_before + 300
        # 只读阅读工具与默认适宽
        assert window._tool == "read"
        assert window._page_view.canvas()._tool == "read"
        assert window._reading_fit_mode == "width"
        assert window._zoom == pytest.approx(window._compute_reading_fit_width(), rel=1e-3)
        assert window._zoom != pytest.approx(zoom_before)
        assert window._page_view.canvas().reading_theme().key == DEFAULT_THEME
        assert window._page_view.canvas().cursor().shape() == Qt.OpenHandCursor
        # 悬浮控件
        assert window._reading_bar.isVisible()
        assert window._reading_progress.isVisible()
        assert window._reading_hint.isVisible()
        assert window._reading_bar._page_label.text() == "1 / 6"
        assert window._reading_bar._zoom_label.text() == f"{int(round(window._zoom * 100))}%"
        assert "sample_zh.pdf" in window._reading_bar._title_label.toolTip()
        assert "仅阅读" in window._status_label.text()
        # 不修改文档、不产生撤销
        assert window.document.revision == revision
        assert not window.document.is_dirty
        assert not window.document.can_undo
        # 退出恢复进入前状态
        window.exit_reading_mode()
        pump(qapp)
        assert not window._reading_mode and not window.act_reading.isChecked()
        assert not window.menuBar().isHidden()
        assert all(not tb.isHidden() for tb in window._toolbars)
        assert not window._thumbnails.isHidden()
        assert not window._right_panel.isHidden()
        assert not window.statusBar().isHidden()
        assert window._tool == tool_before
        assert window._zoom == pytest.approx(zoom_before)
        assert window._splitter.sizes() == splitter_before
        assert window._page_view.canvas().reading_theme() is None
        assert window._reading_fit_mode is None
        assert not window._reading_bar.isVisible()
        assert not window._reading_progress.isVisible()
        assert not window._reading_hint.isVisible()
        assert "退出" in window._status_label.text()
        assert window.document.revision == revision and not window.document.is_dirty

    def test_exit_restores_hidden_thumbnails_preference(self, qapp, window):
        open_doc(qapp, window, SAMPLE_ZH)
        # 用户先在常规模式隐藏缩略图
        window.act_toggle_thumbs.setChecked(False)
        window.toggle_thumbnails()
        pump(qapp)
        assert window._thumbnails.isHidden()
        assert window.enter_reading_mode(fullscreen=False)
        pump(qapp)
        assert window._thumbnails.isHidden()
        # 阅读模式下切换缩略图不会破坏已保存偏好
        window.act_toggle_thumbs.setChecked(True)
        window.toggle_thumbnails()
        assert not window.act_toggle_thumbs.isChecked()
        window.exit_reading_mode()
        pump(qapp)
        assert window._thumbnails.isHidden(), "退出后应保持进入前的隐藏缩略图偏好"
        assert not window.act_toggle_thumbs.isChecked()

    def test_enter_clears_selection_and_blocks_tool_switch(self, qapp, window, hooks):
        open_doc(qapp, window, SAMPLE_ZH)
        # 插入一段文字并切到选择工具选中它
        hooks.text_input = "阅读前选中的文字"
        window._set_tool("text")
        click = canvas_page_point(window, 0, 80, 620)
        QTest.mouseClick(window._page_view.canvas(), Qt.LeftButton, Qt.NoModifier, click)
        pump(qapp)
        assert window.document.is_dirty
        window._set_tool("select")
        objects = overlays.list_selectable_objects(window.document.doc, 0)
        window._apply_object_selection([objects[-1]])
        pump(qapp)
        assert window._selected_objects, "测试前提：进入前应有选中对象"
        assert window.enter_reading_mode(fullscreen=False)
        pump(qapp)
        assert window._selected_objects == []
        assert window._page_view.selection_marks() == []
        assert window._tool == "read"
        # 尝试切回编辑工具：被强制收敛为只读
        for name in ("text", "highlight", "ink", "shape", "image", "note", "edit_text", "select", "watermark"):
            window._set_tool(name)
            assert window._tool == "read", f"阅读模式不应切到 {name}"
            assert window._page_view.canvas()._tool == "read"
        window.exit_reading_mode()
        pump(qapp)
        assert window._tool == "select"
        # 退出后恢复可编辑能力（文档保持原有修改状态）
        window._set_tool("text")
        assert window._tool == "text"

    def test_open_new_file_keeps_reading_mode(self, qapp, window, workdir):
        first = make_blank_text_pdf(os.path.join(workdir, "first.pdf"), 3)
        second = make_blank_text_pdf(os.path.join(workdir, "second.pdf"), 5, keyword="Second")
        enter_reading(qapp, window, first)
        assert window._reading_bar._page_label.text() == "1 / 3"
        assert window.open_path(second, confirm=False)
        pump(qapp)
        assert window._reading_mode and window._tool == "read"
        assert window._reading_fit_mode == "width"
        assert window._zoom == pytest.approx(window._compute_reading_fit_width(), rel=1e-3)
        assert window._reading_bar._page_label.text() == "1 / 5"
        assert "second.pdf" in window._reading_bar._title_label.toolTip()
        assert window._page_view.canvas().reading_theme().key == DEFAULT_THEME
        assert window.menuBar().isHidden() and window._right_panel.isHidden()
        assert not window.document.is_dirty

    def test_toggle_guard_blocks_immediate_reenter(self, qapp, window, monkeypatch, workdir):
        open_doc(qapp, window, make_blank_text_pdf(os.path.join(workdir, "guard.pdf"), 2))
        calls: list[dict] = []
        monkeypatch.setattr(window, "enter_reading_mode", lambda **kw: calls.append(kw) or True)
        window._reading_toggle_guard = time.monotonic()
        window.toggle_reading_mode()
        assert calls == [] and not window.act_reading.isChecked(), "刚退出后立即 toggle 应被防抖拦截"
        window._reading_toggle_guard = 0.0
        window.toggle_reading_mode()
        assert len(calls) == 1 and calls[0].get("fullscreen", True) is True
        # 进入失败时取消勾选
        monkeypatch.setattr(window, "enter_reading_mode", lambda **kw: False)
        window.act_reading.setChecked(True)
        window.toggle_reading_mode()
        assert not window.act_reading.isChecked()

    def test_hidden_window_skips_fullscreen(self, qapp, window, workdir):
        from pdf_editor.ui.main_window import MainWindow

        path = make_blank_text_pdf(os.path.join(workdir, "hidden.pdf"), 2)
        other = MainWindow()
        try:
            assert other.open_path(path)
            assert not other.isVisible()
            assert other.enter_reading_mode(fullscreen=True)
            assert other._reading_mode and not other._reading_fs_applied
            assert not other.isFullScreen()
            other.exit_reading_mode()
            assert not other._reading_mode and not other.isFullScreen()
        finally:
            other.document.close()
            other.hide()
            other.deleteLater()
            qapp.processEvents()

    def test_close_window_in_reading_exits_first(self, qapp, window, workdir):
        from pdf_editor.ui.main_window import MainWindow

        path = make_blank_text_pdf(os.path.join(workdir, "closing.pdf"), 2)
        other = MainWindow()
        other.show()
        qapp.processEvents()
        assert other.open_path(path)
        assert other.enter_reading_mode(fullscreen=False)
        pump(qapp)
        assert other._reading_mode
        other.close()
        pump(qapp)
        assert not other._reading_mode
        assert not other.menuBar().isHidden()
        assert not other.isFullScreen()
        other.hide()
        other.deleteLater()
        qapp.processEvents()


# ======================================================================
# 3. 只读防误触
# ======================================================================
class TestReadOnly:
    def test_click_does_not_select_or_edit(self, qapp, window, hooks):
        enter_reading(qapp, window, SAMPLE_ZH)
        canvas = window._page_view.canvas()
        revision = window.document.revision
        pt = canvas_page_point(window, 0, 120, 120)
        QTest.mouseClick(canvas, Qt.LeftButton, Qt.NoModifier, pt)
        pump(qapp)
        assert window._selected_objects == []
        assert window._page_view.selection_marks() == []
        assert window.document.revision == revision
        assert not window.document.is_dirty
        assert hooks.edit_text_calls == [] and hooks.text_dialog_calls == []

    def test_double_click_toggles_fit_without_edit_dialog(self, qapp, window, hooks):
        enter_reading(qapp, window, SAMPLE_ZH)
        canvas = window._page_view.canvas()
        revision = window.document.revision
        pt = canvas_page_point(window, 0, 110, 120)
        assert window._reading_fit_mode == "width"
        zoom_width = window._zoom
        dbl = QMouseEvent(QEvent.MouseButtonDblClick, QPointF(pt), QPointF(canvas.mapToGlobal(pt)),
                          Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        QApplication.sendEvent(canvas, dbl)
        pump(qapp)
        assert window._reading_fit_mode == "page"
        assert window._zoom < zoom_width - 0.05
        assert window._zoom == pytest.approx(window._compute_reading_fit_page(), rel=1e-3)
        assert hooks.edit_text_calls == [] and hooks.text_dialog_calls == []
        assert window.document.revision == revision
        # 再双击回到适应宽度
        dbl2 = QMouseEvent(QEvent.MouseButtonDblClick, QPointF(pt), QPointF(canvas.mapToGlobal(pt)),
                           Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        QApplication.sendEvent(canvas, dbl2)
        pump(qapp)
        assert window._reading_fit_mode == "width"
        assert window._zoom == pytest.approx(zoom_width, rel=1e-3)

    def test_delete_and_ctrl_z_and_typing_are_swallowed(self, qapp, window, hooks):
        open_doc(qapp, window, SAMPLE_ZH)
        # 先在常规模式做一次可撤销的编辑（插入文字），确保撤销栈非空
        hooks.text_input = "可撤销文字"
        window._set_tool("text")
        QTest.mouseClick(window._page_view.canvas(), Qt.LeftButton, Qt.NoModifier,
                         canvas_page_point(window, 0, 70, 640))
        pump(qapp)
        assert window.document.is_dirty and window.document.can_undo
        window._set_tool("select")
        hooks.reset()
        assert window.enter_reading_mode(fullscreen=False)
        pump(qapp)
        revision = window.document.revision
        pv = window._page_view
        for key, mods in (
            (Qt.Key_Delete, Qt.NoModifier),
            (Qt.Key_Backspace, Qt.NoModifier),
            (Qt.Key_Z, Qt.ControlModifier),
            (Qt.Key_Y, Qt.ControlModifier),
            (Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier),
        ):
            QTest.keyClick(pv, key, mods)
            pump(qapp, 2, 0.005)
            assert window.document.revision == revision, f"{key} 不应修改文档"
            assert window._reading_mode, "这些按键不应退出阅读模式"
        # 普通可打印字符被吞（不触发任何隐藏动作 / 不弹窗）
        for key in (Qt.Key_A, Qt.Key_T, Qt.Key_N, Qt.Key_Delete):
            QTest.keyClick(pv, key)
            pump(qapp, 2, 0.005)
        assert window.document.revision == revision
        assert hooks.edit_text_calls == [] and hooks.text_dialog_calls == []
        assert window._reading_mode
        # 退出后撤销栈仍可用，文档仍是修改状态
        window.exit_reading_mode()
        pump(qapp)
        assert window.document.is_dirty and window.document.can_undo
        assert window._tool == "select"

    def test_drag_pans_instead_of_moving_object(self, qapp, window, hooks):
        enter_reading(qapp, window, SAMPLE_ZH)
        canvas = window._page_view.canvas()
        vbar = window._page_view.verticalScrollBar()
        revision = window.document.revision
        start_global = canvas.mapToGlobal(QPoint(700, 500))
        end_global = start_global + QPoint(0, -140)
        local0 = canvas.mapFromGlobal(start_global)
        local1 = canvas.mapFromGlobal(end_global)
        v0 = vbar.value()
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.MouseButtonPress, QPointF(local0), QPointF(start_global),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        pump(qapp, 1, 0.005)
        assert canvas.pan_active()
        assert canvas.cursor().shape() == Qt.ClosedHandCursor
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.MouseMove, QPointF(local1), QPointF(end_global),
            Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        pump(qapp, 1, 0.005)
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.MouseButtonRelease, QPointF(local1), QPointF(end_global),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        pump(qapp, 1, 0.005)
        assert not canvas.pan_active()
        assert canvas.cursor().shape() == Qt.OpenHandCursor
        assert vbar.value() - v0 == pytest.approx(140, abs=2), "向上拖 140px 应向下滚动 140px"
        assert window.document.revision == revision and not window.document.is_dirty
        assert window._selected_objects == []

    def test_middle_button_pans(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        canvas = window._page_view.canvas()
        vbar = window._page_view.verticalScrollBar()
        start_global = canvas.mapToGlobal(QPoint(500, 500))
        end_global = start_global + QPoint(0, -90)
        local0 = canvas.mapFromGlobal(start_global)
        v0 = vbar.value()
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.MouseButtonPress, QPointF(local0), QPointF(start_global),
            Qt.MiddleButton, Qt.MiddleButton, Qt.NoModifier))
        local1 = canvas.mapFromGlobal(end_global)
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.MouseMove, QPointF(local1), QPointF(end_global),
            Qt.NoButton, Qt.MiddleButton, Qt.NoModifier))
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.MouseButtonRelease, QPointF(local1), QPointF(end_global),
            Qt.MiddleButton, Qt.NoButton, Qt.NoModifier))
        pump(qapp)
        assert vbar.value() - v0 == pytest.approx(90, abs=2)
        assert not canvas.pan_active()


# ======================================================================
# 4. 阅读键盘
# ======================================================================
class TestReadingKeys:
    def test_space_and_page_keys_scroll_one_screen_smoothly(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        vbar = pv.verticalScrollBar()
        v0 = vbar.value()
        QTest.keyClick(pv, Qt.Key_Space)
        qapp.processEvents()
        assert pv.is_smooth_scrolling(), "空格应触发平滑翻屏而不是瞬跳"
        target = pv.smooth_target()[1]
        expected = max(80, int(pv.page_viewport_height() * 0.86))
        assert target == pytest.approx(v0 + expected, abs=2)
        settle_smooth(qapp, window)
        assert vbar.value() == pytest.approx(target, abs=1)
        # 再按一次：以当前目标为基准继续累加
        QTest.keyClick(pv, Qt.Key_PageDown)
        qapp.processEvents()
        target2 = pv.smooth_target()[1]
        assert target2 == pytest.approx(target + expected, abs=3)
        settle_smooth(qapp, window)
        assert vbar.value() == pytest.approx(target2, abs=1)
        # Shift+空格向上翻
        QTest.keyClick(pv, Qt.Key_Space, Qt.ShiftModifier)
        qapp.processEvents()
        target3 = pv.smooth_target()[1]
        assert target3 < target2
        settle_smooth(qapp, window)
        assert vbar.value() == pytest.approx(target3, abs=1)
        # PageUp 同样向上
        QTest.keyClick(pv, Qt.Key_PageUp)
        qapp.processEvents()
        assert pv.smooth_target()[1] < target3
        settle_smooth(qapp, window)

    def test_arrow_keys_scroll_small_steps(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        vbar = pv.verticalScrollBar()
        v0 = vbar.value()
        QTest.keyClick(pv, Qt.Key_Down)
        qapp.processEvents()
        assert pv.smooth_target()[1] == pytest.approx(v0 + 90, abs=1)
        settle_smooth(qapp, window)
        assert vbar.value() == pytest.approx(v0 + 90, abs=1)
        QTest.keyClick(pv, Qt.Key_Up)
        qapp.processEvents()
        assert pv.smooth_target()[1] == pytest.approx(v0, abs=1)
        settle_smooth(qapp, window)
        assert vbar.value() == pytest.approx(v0, abs=1)

    def test_home_end_and_arrow_page_turn(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "keys.pdf"), 5)
        enter_reading(qapp, window, path)
        pv = window._page_view
        QTest.keyClick(pv, Qt.Key_End)
        pump(qapp, 2, 0.005)
        assert window._current_page == 4
        assert window._reading_bar._page_label.text() == "5 / 5"
        QTest.keyClick(pv, Qt.Key_Home)
        pump(qapp, 2, 0.005)
        assert window._current_page == 0
        assert window._reading_bar._page_label.text() == "1 / 5"
        # 适应宽度：← → 直接翻页
        QTest.keyClick(pv, Qt.Key_Right)
        pump(qapp, 2, 0.005)
        assert window._current_page == 1
        QTest.keyClick(pv, Qt.Key_Right)
        pump(qapp, 2, 0.005)
        assert window._current_page == 2
        QTest.keyClick(pv, Qt.Key_Left)
        pump(qapp, 2, 0.005)
        assert window._current_page == 1
        assert window._reading_bar._page_label.text() == "2 / 5"

    def test_arrow_keys_scroll_horizontally_when_zoomed(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        # 放大到出现横向滚动条
        QTest.keyClick(pv, Qt.Key_Equal)
        QTest.keyClick(pv, Qt.Key_Equal)
        QTest.keyClick(pv, Qt.Key_Equal)
        pump(qapp, 2, 0.005)
        hbar = pv.horizontalScrollBar()
        assert hbar.maximum() > 200, "测试前提：放大后应可横向滚动"
        page_before = window._current_page
        hbar.setValue(100)
        QTest.keyClick(pv, Qt.Key_Right)
        qapp.processEvents()
        assert pv.is_smooth_scrolling()
        assert pv.smooth_target()[0] == pytest.approx(180, abs=2)
        assert window._current_page == page_before, "横向平移不应翻页"
        settle_smooth(qapp, window)
        assert hbar.value() == 180
        QTest.keyClick(pv, Qt.Key_Left)
        qapp.processEvents()
        assert pv.smooth_target()[0] == pytest.approx(100, abs=2)
        settle_smooth(qapp, window)

    def test_zoom_keys_anchor_center_and_fit_shortcuts(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        center = QPointF(pv.viewport().width() / 2.0, pv.viewport().height() / 2.0)
        page_i, px, py = page_point_under(window, center)
        assert page_i >= 0
        z0 = window._zoom
        QTest.keyClick(pv, Qt.Key_Equal)
        pump(qapp, 2, 0.005)
        assert window._zoom == pytest.approx(z0 * 1.25, rel=1e-3)
        assert window._reading_fit_mode is None
        vx, vy = viewport_pos_of_page_point(window, page_i, px, py)
        assert vx == pytest.approx(center.x(), abs=2.0)
        assert vy == pytest.approx(center.y(), abs=2.0)
        # '-' 缩小
        z1 = window._zoom
        QTest.keyClick(pv, Qt.Key_Minus)
        pump(qapp, 2, 0.005)
        assert window._zoom == pytest.approx(z1 / 1.25, rel=1e-3)
        # Ctrl+0 整页 / Ctrl+1 适宽 / Ctrl+2 100%
        QTest.keyClick(pv, Qt.Key_0, Qt.ControlModifier)
        pump(qapp, 2, 0.005)
        assert window._reading_fit_mode == "page"
        assert window._zoom == pytest.approx(window._compute_reading_fit_page(), rel=1e-3)
        QTest.keyClick(pv, Qt.Key_1, Qt.ControlModifier)
        pump(qapp, 2, 0.005)
        assert window._reading_fit_mode == "width"
        assert window._zoom == pytest.approx(window._compute_reading_fit_width(), rel=1e-3)
        QTest.keyClick(pv, Qt.Key_2, Qt.ControlModifier)
        pump(qapp, 2, 0.005)
        assert window._zoom == pytest.approx(1.0)
        assert window._reading_fit_mode is None

    def test_esc_and_f11_exit_and_autorepeat_ignored(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        # 按住 F11 的自动重复事件不退出
        auto = QKeyEvent(QEvent.KeyPress, Qt.Key_F11, Qt.NoModifier, "", True, 1)
        QApplication.sendEvent(pv, auto)
        pump(qapp, 1, 0.005)
        assert window._reading_mode
        # 正常 F11 退出
        QTest.keyClick(pv, Qt.Key_F11)
        pump(qapp, 2, 0.005)
        assert not window._reading_mode
        assert not window.menuBar().isHidden()
        # 再次进入后 Esc 退出
        assert window.enter_reading_mode(fullscreen=False)
        pump(qapp)
        QTest.keyClick(pv, Qt.Key_Escape)
        pump(qapp, 2, 0.005)
        assert not window._reading_mode

    def test_ctrl_f_focuses_reading_search(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        pv.setFocus()
        pump(qapp)
        QTest.keyClick(pv, Qt.Key_F, Qt.ControlModifier)
        pump(qapp, 2, 0.005)
        assert window._reading_bar.search_has_focus()
        assert QApplication.focusWidget() is window._reading_bar._search_edit
        assert window._tool == "read", "阅读模式 Ctrl+F 不应切到编辑面板的查找工具"


# ======================================================================
# 5. 滚轮 / 触控板 / 缩放锚点
# ======================================================================
class TestWheelAndTouchpad:
    def test_wheel_smooth_scroll_and_boundary(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        vbar = pv.verticalScrollBar()
        pos = QPointF(pv.viewport().width() / 2.0, 300.0)
        z0 = window._zoom
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, -120)))
        assert pv.is_smooth_scrolling(), "阅读模式普通滚轮应平滑滚动"
        target = pv.smooth_target()[1]
        assert target == pytest.approx(vbar.value() + 112, abs=2)
        assert window._zoom == pytest.approx(z0), "普通滚轮不应改变缩放"
        settle_smooth(qapp, window)
        assert not pv.is_smooth_scrolling()
        assert vbar.value() == pytest.approx(target, abs=1)
        # 连续两格累加，且中途外部改动滚动条会中断惯性
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, -120)))
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, -120)))
        assert pv.smooth_target()[1] == pytest.approx(target + 224, abs=3)
        vbar.setValue(vbar.value() + 5)
        qapp.processEvents()
        assert not pv.is_smooth_scrolling(), "外部改动滚动条应中断平滑滚动"

    def test_trackpad_pixel_delta_2d_scroll(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        # 放大到出现横向滚动空间
        window._set_zoom(3.0)
        pump(qapp)
        pv.horizontalScrollBar().setValue(60)
        pv.verticalScrollBar().setValue(200)
        pump(qapp, 1, 0.005)
        pos = QPointF(pv.viewport().width() / 2.0, 300.0)
        # 触控板向左上滑动（pixelDelta 为负）→ 内容向右下滚动
        send_wheel(window, qapp, wheel_event(window, pos, pixel=QPoint(-30, -64)))
        assert pv.is_smooth_scrolling()
        tx, ty = pv.smooth_target()
        assert tx == pytest.approx(90, abs=2)
        assert ty == pytest.approx(264, abs=2)
        settle_smooth(qapp, window)
        assert pv.horizontalScrollBar().value() == pytest.approx(90, abs=1)
        assert pv.verticalScrollBar().value() == pytest.approx(264, abs=1)

    def test_shift_wheel_scrolls_horizontally(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        window._set_zoom(3.0)
        pump(qapp)
        pv.horizontalScrollBar().setValue(40)
        pv.verticalScrollBar().setValue(150)
        pump(qapp, 1, 0.005)
        pos = QPointF(pv.viewport().width() / 2.0, 300.0)
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, -120), modifier=Qt.ShiftModifier))
        tx, ty = pv.smooth_target()
        assert tx == pytest.approx(40 + 112, abs=2)
        assert ty == pytest.approx(150, abs=1)
        settle_smooth(qapp, window)
        assert pv.horizontalScrollBar().value() == pytest.approx(152, abs=2)
        assert pv.verticalScrollBar().value() == 150

    def test_ctrl_wheel_anchors_cursor_and_supports_small_deltas(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        z0 = window._zoom
        # 光标放在页面中部某点
        pos = QPointF(min(700.0, pv.viewport().width() * 0.55), 380.0)
        page_i, px, py = page_point_under(window, pos)
        assert page_i >= 0
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, 120), modifier=Qt.ControlModifier))
        z1 = window._zoom
        assert z1 == pytest.approx(z0 * 1.14, rel=1e-3)
        vx, vy = viewport_pos_of_page_point(window, page_i, px, py)
        assert vx == pytest.approx(pos.x(), abs=2.0)
        assert vy == pytest.approx(pos.y(), abs=2.0)
        # 触控板式高精度小增量：多次 12 的增量平滑累加，不跳档
        z_prev = z1
        for _ in range(5):
            send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, 12), modifier=Qt.ControlModifier))
            assert window._zoom > z_prev
            assert window._zoom / z_prev < 1.03, "小增量缩放步长应明显小于整格"
            z_prev = window._zoom
        assert z_prev > z1
        # 负增量缩小
        z_before = window._zoom
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, -120), modifier=Qt.ControlModifier))
        assert window._zoom < z_before

    def test_gesture_pinch_and_smart_zoom(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        canvas = pv.canvas()
        pos = QPointF(pv.viewport().width() / 2.0, pv.viewport().height() / 2.2)
        page_i, px, py = page_point_under(window, pos)
        global_pos = pv.viewport().mapToGlobal(pos.toPoint())

        class _FakeGesture:
            def __init__(self, gtype, value=0.0):
                self._type = gtype
                self._value = value

            def gestureType(self):
                return self._type

            def value(self):
                return self._value

            def globalPosition(self):
                return QPointF(global_pos)

        z0 = window._zoom
        assert canvas.handle_native_gesture(_FakeGesture(Qt.ZoomNativeGesture, 0.1))
        pump(qapp, 2, 0.005)
        assert window._zoom == pytest.approx(z0 * 1.1, rel=1e-3)
        vx, vy = viewport_pos_of_page_point(window, page_i, px, py)
        assert vx == pytest.approx(pos.x(), abs=2.5)
        assert vy == pytest.approx(pos.y(), abs=2.5)
        assert window._reading_fit_mode is None
        # 智能缩放（双击 / 双指轻点）切换适宽 ↔ 整页
        assert canvas.handle_native_gesture(_FakeGesture(Qt.SmartZoomNativeGesture))
        pump(qapp, 2, 0.005)
        assert window._reading_fit_mode == "width"
        assert canvas.handle_native_gesture(_FakeGesture(Qt.SmartZoomNativeGesture))
        pump(qapp, 2, 0.005)
        assert window._reading_fit_mode == "page"
        # Begin / End 手势被消费；非阅读工具下不处理
        assert canvas.handle_native_gesture(_FakeGesture(Qt.BeginNativeGesture))
        assert canvas.handle_native_gesture(_FakeGesture(Qt.EndNativeGesture))
        window.exit_reading_mode()
        pump(qapp)
        assert not canvas.handle_native_gesture(_FakeGesture(Qt.ZoomNativeGesture, 0.2))

    def test_zoom_gesture_helper_uses_center_anchor(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        center = QPointF(pv.viewport().width() / 2.0, pv.viewport().height() / 2.0)
        page_i, px, py = page_point_under(window, center)
        z0 = window._zoom
        pv.canvas().zoom_gesture(1.25, None)
        pump(qapp, 2, 0.005)
        assert window._zoom == pytest.approx(z0 * 1.25, rel=1e-3)
        vx, vy = viewport_pos_of_page_point(window, page_i, px, py)
        assert vx == pytest.approx(center.x(), abs=2.0)
        assert vy == pytest.approx(center.y(), abs=2.0)

    def test_non_reading_wheel_keeps_legacy_direct_scroll(self, qapp, window):
        open_doc(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        vbar = pv.verticalScrollBar()
        z0 = window._zoom
        pos = QPointF(pv.viewport().width() / 2.0, 300.0)
        before = vbar.value()
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, -120)))
        assert not pv.is_smooth_scrolling(), "常规模式不应启用阅读平滑滚动"
        assert vbar.value() > before or vbar.value() == vbar.maximum()
        assert window._zoom == pytest.approx(z0)

    def test_pan_by_accumulates_fractions_and_cancels_smooth(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        vbar = pv.verticalScrollBar()
        v0 = vbar.value()
        pv.scroll_smooth_by(0, 300)
        assert pv.is_smooth_scrolling()
        pv.pan_by(0, 0.4)
        assert not pv.is_smooth_scrolling(), "拖动平移应中断进行中的惯性滚动"
        pv.pan_by(0, 0.4)
        pv.pan_by(0, 0.4)
        assert vbar.value() == v0 + 1, "不足 1px 的平移量应累积"
        pv.pan_by(0, 0.4)
        pv.pan_by(0, 0.4)
        pv.pan_by(0, 0.4)
        assert vbar.value() == v0 + 2

    def test_pan_boundary_clamped(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        pv.pan_by(0, -5000)
        assert pv.verticalScrollBar().value() == 0
        pv.pan_by(0, 10 ** 7)
        assert pv.verticalScrollBar().value() == pv.verticalScrollBar().maximum()


# ======================================================================
# 6. 阅读配色 / 进度条 / 浮层自动隐藏
# ======================================================================
class TestReadingChromeAndThemes:
    def test_theme_switch_paints_page_and_canvas(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "theme.pdf"), 2)
        enter_reading(qapp, window, path)
        canvas = window._page_view.canvas()
        rect = canvas.page_rects()[0]
        zoom = window._page_view.zoom()
        # 页面右下方空白处（只含白底）与页面外画布空白处采样点
        in_x = int(rect.x() + 420 * zoom)
        in_y = int(rect.y() + 420 * zoom)
        out_x, out_y = 6, int(rect.bottom() + 4)

        def sample():
            pump(qapp, 2, 0.01)
            image = canvas.grab().toImage()
            return image_pixel(image, in_x, in_y), image_pixel(image, out_x, out_y)

        page, back = sample()
        assert page == (255, 255, 255), "原色页面应为白纸"
        # 护眼：白纸 × #F6E7C8 → (246, 231, 200)，画布 #D8CBB0
        window._on_reading_theme_changed("sepia")
        page, back = sample()
        assert page == pytest.approx((246, 231, 200), abs=3)
        assert back == pytest.approx((216, 203, 176), abs=2)
        # 豆沙绿：白纸 × #DCECDB → (220, 236, 219)，画布 #C3D4C0
        window._on_reading_theme_changed("green")
        page, back = sample()
        assert page == pytest.approx((220, 236, 219), abs=3)
        assert back == pytest.approx((195, 212, 192), abs=2)
        # 夜间：整页反色（白 → 黑）× #D2D7E0 仍为纯黑，画布 #14161A
        window._on_reading_theme_changed("night")
        page, back = sample()
        assert page == pytest.approx((0, 0, 0), abs=4)
        assert back == pytest.approx((20, 22, 26), abs=2)
        # 夜间像素图确实被反色：白底渲染为深色（叠加色调前）
        pixmap = canvas._pixmap_for(0).toImage()
        dark_bg = pixmap.pixelColor(int(420 * zoom), int(420 * zoom))
        assert dark_bg.red() < 20, "夜间配色下渲染位图底色应为反色后的深色"
        # 退出后恢复常规外观
        window.exit_reading_mode()
        pump(qapp)
        assert canvas.reading_theme() is None
        assert canvas._pixmap_for(0).toImage().pixelColor(int(420 * zoom), int(420 * zoom)).red() == 255

    def test_theme_combo_changes_and_persists(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "theme2.pdf"), 2)
        enter_reading(qapp, window, path)
        combo = window._reading_bar._theme_combo
        combo.setCurrentIndex(combo.findData("night"))
        pump(qapp)
        assert window._reading_theme == "night"
        assert window._page_view.canvas().reading_theme().key == "night"
        assert str(QSettings(APP_ORG, APP_NAME).value("reading_theme")) == "night" or \
            str(window._settings.value("reading_theme")) == "night"
        # 退出后页面恢复原色（canvas 不再带配色），再次进入沿用上次配色
        window.exit_reading_mode()
        pump(qapp)
        assert window._page_view.canvas().reading_theme() is None
        assert window.enter_reading_mode(fullscreen=False)
        pump(qapp)
        assert window._page_view.canvas().reading_theme().key == "night"
        assert window._reading_bar.current_theme() == "night"
        # 直接写非法值也能安全读取
        window._settings.setValue("reading_theme", "不存在")
        assert window._load_reading_theme() == DEFAULT_THEME

    def test_progress_bar_and_page_label_follow_scroll(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "progress.pdf"), 4)
        enter_reading(qapp, window, path)
        pv = window._page_view
        vbar = pv.verticalScrollBar()
        assert vbar.maximum() > 0
        assert window._reading_progress.progress() == pytest.approx(0.0, abs=0.01)
        vbar.setValue(vbar.maximum() // 2)
        pump(qapp, 2, 0.005)
        assert window._reading_progress.progress() == pytest.approx(0.5, abs=0.02)
        vbar.setValue(vbar.maximum())
        pump(qapp, 2, 0.005)
        assert window._reading_progress.progress() == pytest.approx(1.0, abs=1e-6)
        assert window._current_page == 3
        assert window._reading_bar._page_label.text() == "4 / 4"
        # 悬浮条翻页按钮信号
        window._reading_bar.nextPageRequested.emit()
        pump(qapp, 2, 0.005)
        assert window._current_page == 3, "末页再点下一页应保持末页"
        window._reading_bar.prevPageRequested.emit()
        pump(qapp, 2, 0.005)
        assert window._current_page < 3
        # 工具栏的缩放按钮与悬浮条缩放文字同步
        window.zoom_in()
        pump(qapp, 2, 0.005)
        assert window._reading_bar._zoom_label.text() == f"{int(round(window._zoom * 100))}%"
        window.fit_width()
        pump(qapp, 2, 0.005)
        assert window._reading_bar._zoom_label.text() == f"{int(round(window._zoom * 100))}%"

    def test_idle_hides_bar_and_cursor_activity_restores(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        canvas = window._page_view.canvas()
        assert window._reading_bar.isVisible()
        assert canvas.cursor().shape() == Qt.OpenHandCursor
        # 静止超时：悬浮条向下滑出并隐藏、光标隐藏
        window._on_reading_idle()
        assert canvas.cursor().shape() == Qt.BlankCursor
        assert wait_until(qapp, lambda: not window._reading_bar.isVisible(), timeout=1.5, interval=0.01), \
            "静止超时后悬浮条应完成滑出并隐藏"
        assert window._reading_bar_slide == pytest.approx(0.0, abs=1e-3)
        # 鼠标活动：立刻唤醒并恢复手形光标
        window._on_reading_activity()
        pump(qapp, 1, 0.005)
        assert window._reading_bar.isVisible()
        assert canvas.cursor().shape() == Qt.OpenHandCursor
        # 正在平移时隐藏光标不会破坏平移
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.MouseButtonPress, QPointF(50.0, 50.0), QPointF(canvas.mapToGlobal(QPoint(50, 50))),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        window._on_reading_idle()
        assert canvas.cursor().shape() == Qt.BlankCursor and canvas.pan_active()
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.MouseButtonRelease, QPointF(50.0, 50.0), QPointF(canvas.mapToGlobal(QPoint(50, 50))),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        assert canvas.cursor().shape() == Qt.BlankCursor
        window._on_reading_activity()
        assert canvas.cursor().shape() == Qt.OpenHandCursor
        # 活动会重启自动隐藏定时器
        assert window._reading_idle_timer.isActive()
        # 退出时恢复光标（不会残留空白光标）
        window._on_reading_idle()
        assert canvas.cursor().shape() == Qt.BlankCursor
        window.exit_reading_mode()
        pump(qapp)
        assert canvas.cursor().shape() != Qt.BlankCursor

    def test_idle_keeps_bar_when_search_focused(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        window._reading_bar.focus_search()
        pump(qapp, 2, 0.005)
        if not window._reading_bar.search_has_focus():
            pytest.skip("当前桌面会话无法把焦点交给查找框")
        window._on_reading_idle()
        pump(qapp, 1, 0.005)
        assert window._reading_bar.isVisible(), "查找框聚焦时不应隐藏悬浮条"
        assert window._reading_idle_timer.isActive(), "应重新计时而不是隐藏"
        window._page_view.setFocus()
        pump(qapp, 2, 0.005)
        window._on_reading_idle()
        assert wait_until(qapp, lambda: not window._reading_bar.isVisible(), timeout=1.5, interval=0.01)

    def test_resize_refits_when_fit_mode_active(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "resize.pdf"), 3)
        enter_reading(qapp, window, path)
        assert window._reading_fit_mode == "width"
        window.resize(1120, 720)
        pump(qapp, 4, 0.02)
        assert wait_until(qapp, lambda: window._zoom == pytest.approx(window._compute_reading_fit_width(), rel=1e-3))
        assert window._reading_fit_mode == "width"
        # 手动缩放（actual_size 100%）后不再自动适配，窗口变化保持用户缩放
        window.actual_size()
        pump(qapp, 2, 0.01)
        assert window._reading_fit_mode is None
        window.resize(1280, 800)
        pump(qapp, 4, 0.02)
        assert window._zoom == pytest.approx(1.0)
        # 切到整页后窗口变化继续自适应整页
        window.fit_page()
        pump(qapp, 3, 0.01)
        assert window._reading_fit_mode == "page"
        window.resize(1100, 720)
        pump(qapp, 4, 0.02)
        assert wait_until(qapp, lambda: window._zoom == pytest.approx(window._compute_reading_fit_page(), rel=1e-3))
        # 悬浮条重新居中于窗口底部
        bar = window._reading_bar
        bar.adjustSize()
        expected_x = max(6, (window.width() - bar.width()) // 2)
        expected_y = max(6, window.height() - bar.height() - 22)
        assert abs(bar.x() - expected_x) <= 12
        assert abs(bar.y() - expected_y) <= 2


# ======================================================================
# 7. 悬浮条查找
# ======================================================================
class TestReadingSearch:
    def test_search_submit_next_prev_and_highlights(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "search.pdf"), 4)
        enter_reading(qapp, window, path)
        bar = window._reading_bar
        bar.focus_search()
        pump(qapp, 2, 0.005)
        edit = bar._search_edit
        QTest.keyClicks(edit, "Ayachi")
        QTest.keyClick(edit, Qt.Key_Return)
        pump(qapp, 2, 0.01)
        assert window._search_term == "Ayachi"
        assert len(window._search_hits) == 4, "每页一处命中"
        assert bar._search_count.isVisible() and bar._search_count.text() == "1/4"
        assert bar._search_prev_btn.isVisible() and bar._search_next_btn.isVisible()
        assert window._page_view.canvas()._search_rects, "查找命中应绘制在画布上"
        assert window._current_page == 0
        # 同关键词再回车：下一处，并自动滚动到命中页
        QTest.keyClick(edit, Qt.Key_Return)
        pump(qapp, 2, 0.01)
        assert window._search_index == 1
        assert bar._search_count.text() == "2/4"
        assert window._current_page == 1
        # Shift+回车：上一处
        QTest.keyClick(edit, Qt.Key_Return, Qt.ShiftModifier)
        pump(qapp, 2, 0.01)
        assert window._search_index == 0
        assert bar._search_count.text() == "1/4"
        # 悬浮条上下按钮
        bar.searchNextRequested.emit()
        pump(qapp, 2, 0.01)
        assert window._search_index == 1
        bar.searchPrevRequested.emit()
        pump(qapp, 2, 0.01)
        assert window._search_index == 0

    def test_search_no_hits_and_esc_clears_then_exits(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "search2.pdf"), 3)
        enter_reading(qapp, window, path)
        bar = window._reading_bar
        bar.focus_search()
        pump(qapp, 2, 0.005)
        edit = bar._search_edit
        assert bar.search_has_focus()
        # QTest.keyClicks 在 Windows 上键入非 ASCII 文本会导致 Qt 进程崩溃，这里直接填入文本
        edit.setText("不存在的词XYZ")
        QTest.keyClick(edit, Qt.Key_Return)
        pump(qapp, 2, 0.01)
        assert window._search_hits == []
        assert bar._search_count.isVisible() and bar._search_count.text() == "未找到"
        assert not bar._search_prev_btn.isVisible()
        assert window._page_view.canvas()._search_rects == {}
        # 查找框内按 Esc：先清空查找并回到页面，不退出阅读模式
        QTest.keyClick(edit, Qt.Key_Escape)
        pump(qapp, 2, 0.01)
        assert window._reading_mode
        assert edit.text() == ""
        assert not bar.search_has_focus()
        assert window._search_term == ""
        assert not bar._search_count.isVisible()
        # 再按一次 Esc（焦点已在页面）退出阅读
        QTest.keyClick(window._page_view, Qt.Key_Escape)
        pump(qapp, 2, 0.01)
        assert not window._reading_mode

    def test_click_page_returns_focus_from_search(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "search3.pdf"), 2)
        enter_reading(qapp, window, path)
        bar = window._reading_bar
        bar.focus_search()
        pump(qapp, 2, 0.005)
        if not bar.search_has_focus():
            pytest.skip("当前桌面会话无法把焦点交给查找框")
        canvas = window._page_view.canvas()
        pt = canvas_page_point(window, 0, 200, 420)
        QTest.mouseClick(canvas, Qt.LeftButton, Qt.NoModifier, pt)
        pump(qapp, 2, 0.005)
        assert not bar.search_has_focus(), "点击页面应把焦点从查找框还给页面"

# ======================================================================
# 8. 缩放上限（10 倍）与进入阅读模式页面居中
# ======================================================================
def make_short_landscape_pdf(path: str) -> str:
    """生成单页横向短文档（适宽后高度小于视口，用于验证垂直居中）。"""
    doc = pymupdf.open()
    page = doc.new_page(width=842, height=420)
    page.insert_text((72, 120), "Short landscape slide", fontname="helv", fontsize=30,
                     color=(0.1, 0.1, 0.1))
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def vertical_gaps(window):
    """当前页与视口上下沿的距离 ``(top, bottom)``（逻辑像素）。"""
    pv = window._page_view
    rect = pv.canvas().page_rects()[window._current_page]
    scroll = pv.verticalScrollBar().value()
    return rect.top() - scroll, pv.viewport().height() - (rect.bottom() - scroll)


def horizontal_gaps(window):
    """当前页与视口左右沿的距离 ``(left, right)``（逻辑像素）。"""
    pv = window._page_view
    rect = pv.canvas().page_rects()[window._current_page]
    scroll = pv.horizontalScrollBar().value()
    return rect.left() - scroll, pv.viewport().width() - (rect.right() - scroll)


class TestZoomTenXAndCentering:
    def test_zoom_limit_is_ten_times(self, qapp, window):
        assert ZOOM_MAX == pytest.approx(10.0)
        open_doc(qapp, window, SAMPLE_ZH)
        window.actual_size()
        pump(qapp)
        for _ in range(30):
            window.zoom_in()
        pump(qapp)
        assert window._zoom == pytest.approx(10.0)
        assert window._zoom_label.text() == "缩放 1000%"
        assert window._page_view.zoom() == pytest.approx(10.0)
        # 超过上限后缩小一级回到 10 / 1.25
        window.zoom_out()
        pump(qapp)
        assert window._zoom == pytest.approx(10.0 / 1.25)

    def test_reading_bar_zoom_reaches_1000_percent(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        for _ in range(12):
            window._set_zoom(window._zoom * 1.3)
        pump(qapp)
        assert window._zoom == pytest.approx(10.0)
        assert window._reading_bar._zoom_label.text() == "1000%"
        assert window._page_view.zoom() == pytest.approx(10.0)

    def test_high_zoom_uses_tiles_and_draws_content(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        canvas = pv.canvas()
        window._set_zoom(10.0)
        pump(qapp, 2, 0.02)
        rect = canvas.page_rects()[0]
        assert canvas._full_pixmap_pixels(rect) > FULL_RENDER_MAX_PIXELS, "10 倍整页位图应超出整页渲染预算"
        # 滚到正文区域后抓视口：只渲染可见分块，不生成整页超大位图
        pv.verticalScrollBar().setValue(int(rect.top() + 150 * 10.0))
        pv.horizontalScrollBar().setValue(int(rect.left() + 60 * 10.0))
        pump(qapp, 2, 0.02)
        image = pv.viewport().grab().toImage()
        assert len(canvas._cache) == 0, "高倍缩放不应走整页像素图缓存"
        assert len(canvas._tiles) >= 1, "应渲染可见分块"
        raw = []
        for yy in range(10, image.height() - 10, 53):
            for xx in range(10, image.width() - 10, 53):
                raw.append(image.pixelColor(xx, yy))
        assert any(c.red() < 80 and c.green() < 80 for c in raw), "10 倍缩放应能看到清晰的深色文字"
        assert any(c.red() > 200 and c.green() > 200 and c.blue() > 200 for c in raw), "应能看到浅色页面底"
        # 缩回常规倍率后重新走整页像素图
        window.fit_width()
        pump(qapp, 2, 0.02)
        pv.viewport().grab()
        rect = canvas.page_rects()[0]
        assert canvas._full_pixmap_pixels(rect) <= FULL_RENDER_MAX_PIXELS
        assert len(canvas._cache) >= 1 and len(canvas._tiles) == 0

    def test_zoom_change_refreshes_full_pixmap_cache(self, qapp, window):
        open_doc(qapp, window, SAMPLE_ZH)
        canvas = window._page_view.canvas()
        canvas._pixmap_for(0)
        assert 0 in canvas._cache
        window.zoom_in()
        assert canvas._cache == {}, "缩放后应立即清空旧分辨率的整页位图缓存"
        pump(qapp)
        pm = canvas._pixmap_for(0)
        rect = canvas.page_rects()[0]
        assert pm.width() == pytest.approx(rect.width() * canvas._dpr, abs=2.0)

    def test_stale_low_zoom_cache_is_rerendered_not_stretched(self, qapp, window):
        """旧低倍位图留在缓存里时不能被拉伸绘制：应丢弃并按当前显示尺寸重渲染。"""
        open_doc(qapp, window, SAMPLE_ZH)
        canvas = window._page_view.canvas()
        window._set_zoom(0.25)
        pump(qapp)
        low = canvas._pixmap_for(0)
        low_rect = canvas.page_rects()[0]
        assert low.width() == pytest.approx(low_rect.width() * canvas._dpr, abs=2.0)
        # 模拟状态错位：显示布局放大到 4 倍，但缓存里的 25% 低清位图没有被清掉
        canvas._zoom = 4.0
        canvas.relayout()
        rect4 = canvas.page_rects()[0]
        assert 0 in canvas._cache and canvas._cache[0].width() == low.width()
        pm = canvas._pixmap_for(0)
        assert pm.width() == pytest.approx(rect4.width() * canvas._dpr, abs=2.0)
        assert pm.width() > low.width() * 10, "应重新渲染为高分辨率位图，而不是拉伸旧图"
        assert canvas._cache[0].width() == pm.width()

    def test_render_follows_layout_rect_when_zoom_state_stale(self, qapp, window):
        """布局矩形与 canvas 缩放状态错位时，仍按页面实际显示尺寸渲染（不低清拉伸）。"""
        open_doc(qapp, window, SAMPLE_ZH)
        canvas = window._page_view.canvas()
        window._set_zoom(0.25)
        pump(qapp)
        rect = canvas.page_rects()[0]
        canvas._rects[0] = QRectF(rect.x(), rect.y(), rect.width() * 4.0, rect.height() * 4.0)
        pm = canvas._pixmap_for(0)
        assert pm.width() == pytest.approx(canvas._rects[0].width() * canvas._dpr, abs=3.0)
        assert pm.height() == pytest.approx(canvas._rects[0].height() * canvas._dpr, abs=3.0)

    def test_paint_event_replaces_stale_low_res_cached_pixmap(self, qapp, window):
        """绘制路径抓到过期低清缓存时应自动重渲染，缓存同步更新为当前分辨率。"""
        open_doc(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        canvas = pv.canvas()
        window._set_zoom(0.25)
        pump(qapp)
        canvas._pixmap_for(0)
        # 绕过 set_zoom：布局放大但旧 25% 位图仍在 _cache
        canvas._zoom = 4.0
        canvas.relayout()
        pv.verticalScrollBar().setValue(int(canvas.page_rects()[0].top()))
        pv.horizontalScrollBar().setValue(int(canvas.page_rects()[0].left()))
        pump(qapp, 2, 0.02)
        pv.viewport().grab()
        rect = canvas.page_rects()[0]
        pm = canvas._cache.get(0)
        assert pm is not None
        assert pm.width() == pytest.approx(rect.width() * canvas._dpr, abs=2.0)
        assert pm.height() == pytest.approx(rect.height() * canvas._dpr, abs=2.0)

    def test_render_page_clip_matches_full_pixmap(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "clip.pdf"), 1)
        open_doc(qapp, window, path)
        doc = window.document
        zoom, dpr = 2.0, 1.5
        full = doc.render_page(0, zoom, dpr)
        clip = (60.0, 50.0, 300.0, 200.0)
        sub = doc.render_page(0, zoom, dpr, clip=clip)
        scale = zoom * dpr
        assert sub.width == pytest.approx(int(round((clip[2] - clip[0]) * scale)), abs=2)
        assert sub.height == pytest.approx(int(round((clip[3] - clip[1]) * scale)), abs=2)
        x0 = int(round(clip[0] * scale))
        y0 = int(round(clip[1] * scale))
        matches = total = 0
        for yy in range(0, sub.height, 7):
            for xx in range(0, sub.width, 7):
                if 0 <= x0 + xx < full.width and 0 <= y0 + yy < full.height:
                    total += 1
                    if sub.pixel(xx, yy) == full.pixel(x0 + xx, y0 + yy):
                        matches += 1
        assert total > 50 and matches / total > 0.98, "裁剪分块应与整页渲染同一区域像素一致"

    def test_enter_centers_short_document(self, qapp, window, workdir):
        path = make_short_landscape_pdf(os.path.join(workdir, "short.pdf"))
        enter_reading(qapp, window, path)
        pv = window._page_view
        rect = pv.canvas().page_rects()[0]
        vp = pv.viewport()
        assert rect.height() + 2 * MARGIN <= vp.height(), "测试前提：适宽后整页能放进视口"
        assert pv.verticalScrollBar().maximum() == 0
        top, bottom = vertical_gaps(window)
        left, right = horizontal_gaps(window)
        assert top == pytest.approx(bottom, abs=1.5), "短文档进入阅读模式应垂直居中"
        assert left == pytest.approx(right, abs=1.5), "应水平居中"
        assert top > MARGIN, "应比常规页边距更居中"
        # 退出阅读模式后恢复常规布局（不再额外居中）
        window.exit_reading_mode()
        pump(qapp)
        assert pv.canvas().page_rects()[0].top() == pytest.approx(MARGIN, abs=0.5)

    def test_enter_aligns_tall_page_top_and_centers_horizontally(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        rect = pv.canvas().page_rects()[0]
        vp = pv.viewport()
        assert rect.height() > vp.height(), "测试前提：A4 适宽后高于视口"
        top, _bottom = vertical_gaps(window)
        left, right = horizontal_gaps(window)
        assert top == pytest.approx(READING_PAGE_TOP_MARGIN, abs=1.0), "页顶应留出少量边距，不贴屏幕边"
        assert left == pytest.approx(right, abs=1.5), "水平方向应居中"

    def test_enter_aligns_current_page_after_mid_page_scroll(self, qapp, window):
        open_doc(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        window.goto_page(3)
        pump(qapp)
        pv.verticalScrollBar().setValue(pv.verticalScrollBar().value() + 300)
        pump(qapp)
        assert window.enter_reading_mode(fullscreen=False)
        pump(qapp)
        assert window._current_page == 3
        assert pv._align_page == 3
        top, _bottom = vertical_gaps(window)
        assert top == pytest.approx(READING_PAGE_TOP_MARGIN, abs=1.0), "应对齐到当前页页顶而不是页中段"
        left, right = horizontal_gaps(window)
        assert left == pytest.approx(right, abs=1.5)

    def test_fit_page_centers_current_page(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "fitpage.pdf"), 3)
        enter_reading(qapp, window, path)
        pv = window._page_view
        window.goto_page(1)
        pump(qapp)
        window.fit_page()
        pump(qapp, 3, 0.01)
        assert window._reading_fit_mode == "page"
        top, bottom = vertical_gaps(window)
        left, right = horizontal_gaps(window)
        assert top > 10, "整页模式页面不应贴住视口上沿"
        assert top == pytest.approx(bottom, abs=2.5), "整页模式当前页应垂直居中"
        assert left == pytest.approx(right, abs=1.5), "整页模式应水平居中"

    def test_double_click_toggle_keeps_page_centered(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "dblcenter.pdf"), 2)
        enter_reading(qapp, window, path)
        pv = window._page_view
        # 适宽 → 整页：居中
        window._on_reading_double_clicked()
        pump(qapp, 3, 0.01)
        assert window._reading_fit_mode == "page"
        top, bottom = vertical_gaps(window)
        assert top == pytest.approx(bottom, abs=2.5)
        # 整页 → 适宽：长页页顶留白
        window._on_reading_double_clicked()
        pump(qapp, 3, 0.01)
        assert window._reading_fit_mode == "width"
        top, _bottom = vertical_gaps(window)
        assert top == pytest.approx(READING_PAGE_TOP_MARGIN, abs=1.0)

    def test_resize_keeps_short_page_centered(self, qapp, window, workdir):
        path = make_short_landscape_pdf(os.path.join(workdir, "short_resize.pdf"))
        enter_reading(qapp, window, path)
        pv = window._page_view
        assert pv._align_page == 0
        window.resize(1120, 720)
        pump(qapp, 4, 0.02)
        assert wait_until(qapp, lambda: window._zoom == pytest.approx(window._compute_reading_fit_width(), rel=1e-3))
        pump(qapp, 2, 0.01)
        assert pv._align_page == 0, "窗口缩放重算后仍应保持对齐状态"
        rect = pv.canvas().page_rects()[0]
        if rect.height() + 2 * MARGIN <= pv.viewport().height():
            top, bottom = vertical_gaps(window)
            assert top == pytest.approx(bottom, abs=1.5), "缩放窗口后短页仍应垂直居中"
        else:
            top, _bottom = vertical_gaps(window)
            assert top == pytest.approx(READING_PAGE_TOP_MARGIN, abs=1.0)

    def test_scroll_or_anchor_zoom_clears_alignment(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        pv = window._page_view
        assert pv._align_page == 0
        # 键盘锚点缩放（+ 键以视口中心缩放）：解除页面对齐
        QTest.keyClick(pv, Qt.Key_Equal)
        pump(qapp, 2, 0.01)
        assert pv._align_page is None, "锚点缩放后不应再强制对齐页顶"
        # 适宽重新对齐
        window.fit_width()
        pump(qapp)
        assert pv._align_page == window._current_page
        # 平滑滚动：解除页面对齐
        QTest.keyClick(pv, Qt.Key_Down)
        pump(qapp, 2, 0.005)
        assert pv._align_page is None
        settle_smooth(qapp, window)
        # 翻页（← → / 悬浮条）：重新对齐到目标页
        QTest.keyClick(pv, Qt.Key_Right)
        pump(qapp, 2, 0.005)
        assert pv._align_page == window._current_page == 1
        top, _bottom = vertical_gaps(window)
        assert top == pytest.approx(READING_PAGE_TOP_MARGIN, abs=1.0)

# ======================================================================
# 8. 悬浮条随阅读滚动方向滑出 / 滑回
# ======================================================================
class TestReadingBarSlide:
    """v1.6.2：向下阅读时悬浮条向下滑出隐退，向上返回时重新滑回。"""

    def test_scroll_down_slides_bar_out_scroll_up_slides_back(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        bar = window._reading_bar
        pv = window._page_view
        assert bar.isVisible() and window._reading_bar_slide == pytest.approx(1.0)
        shown_y = bar.y()
        pos = QPointF(pv.viewport().width() / 2.0, 300.0)
        # 向下滚动（angleDelta 负值）→ 悬浮条向下滑出并最终隐藏
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, -120)))
        assert not window._reading_bar_target_visible
        assert wait_until(qapp, lambda: not bar.isVisible(), timeout=1.5, interval=0.01), "向下滚动后悬浮条应滑出隐藏"
        assert window._reading_bar_slide == pytest.approx(0.0, abs=1e-3)
        assert bar.y() >= window.height() - 1, "隐藏后悬浮条应位于窗口底边之外"
        settle_smooth(qapp, window)
        # 向上滚动（angleDelta 正值）→ 悬浮条向上滑回原位置
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, 120)))
        assert bar.isVisible(), "向上返回时悬浮条应立即开始滑入"
        assert window._reading_bar_target_visible
        assert wait_until(qapp, lambda: window._reading_bar_slide == pytest.approx(1.0, abs=1e-3), timeout=1.5), \
            "向上滚动后悬浮条应滑回完全显示"
        assert bar.isVisible()
        assert bar.y() == pytest.approx(shown_y, abs=1)
        # 回到显示状态后再向上滚动：保持显示
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, 120)))
        pump(qapp, 2, 0.01)
        assert bar.isVisible() and window._reading_bar_target_visible
        settle_smooth(qapp, window)

    def test_slide_down_is_animated_not_instant(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        bar = window._reading_bar
        pv = window._page_view
        shown_y = bar.y()
        pos = QPointF(pv.viewport().width() / 2.0, 300.0)
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, -120)))
        assert window._reading_bar_anim.state() == QAbstractAnimation.Running, "滑出应使用动画而不是立即隐藏"
        assert bar.isVisible(), "动画过程中悬浮条仍应可见（正在滑出）"
        samples = []
        deadline = time.time() + 1.5
        while time.time() < deadline:
            qapp.processEvents()
            samples.append((window._reading_bar_slide, bar.y()))
            if not bar.isVisible():
                break
            time.sleep(0.01)
        assert not bar.isVisible(), "动画结束后应隐藏"
        mid = [y for slide, y in samples if 0.02 < slide < 0.98]
        assert mid, "应采样到处于滑出中途的位置"
        assert all(y > shown_y for y in mid), "滑出过程中悬浮条应持续向下移动"
        assert max(mid) > shown_y + 8, "中途位置应明显低于静止位置"
        assert samples[-1][0] == pytest.approx(0.0, abs=1e-3)
        settle_smooth(qapp, window)

    def test_keyboard_scroll_down_hides_and_up_restores(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        bar = window._reading_bar
        pv = window._page_view
        QTest.keyClick(pv, Qt.Key_Space)
        assert wait_until(qapp, lambda: not bar.isVisible(), timeout=1.5, interval=0.01), "空格向下翻屏应让悬浮条隐退"
        settle_smooth(qapp, window)
        QTest.keyClick(pv, Qt.Key_Space, Qt.ShiftModifier)
        assert wait_until(qapp, lambda: window._reading_bar_slide == pytest.approx(1.0, abs=1e-3), timeout=1.5)
        assert bar.isVisible(), "Shift+空格向上翻屏应让悬浮条滑回"
        settle_smooth(qapp, window)

    def test_arrow_keys_direction_controls_bar(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        bar = window._reading_bar
        pv = window._page_view
        QTest.keyClick(pv, Qt.Key_Down)
        assert wait_until(qapp, lambda: not bar.isVisible(), timeout=1.5, interval=0.01)
        settle_smooth(qapp, window)
        QTest.keyClick(pv, Qt.Key_Up)
        assert wait_until(qapp, lambda: bar.isVisible() and window._reading_bar_slide == pytest.approx(1.0, abs=1e-3), timeout=1.5)
        settle_smooth(qapp, window)

    def test_small_reverse_scrub_does_not_resurrect_bar(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        bar = window._reading_bar
        pv = window._page_view
        pos = QPointF(pv.viewport().width() / 2.0, 300.0)
        send_wheel(window, qapp, wheel_event(window, pos, angle=QPoint(0, -120)))
        assert wait_until(qapp, lambda: not bar.isVisible(), timeout=1.5, interval=0.01)
        settle_smooth(qapp, window)
        # 触控板惯性回弹的细小反向位移（累计 < 18px）：悬浮条保持隐藏，避免闪烁
        for _ in range(3):
            send_wheel(window, qapp, wheel_event(window, pos, pixel=QPoint(0, 5)))
            pump(qapp, 2, 0.01)
            assert not window._reading_bar_target_visible and not bar.isVisible()
        settle_smooth(qapp, window)
        # 持续向上滚动累计超过阈值 → 悬浮条滑回
        for _ in range(4):
            send_wheel(window, qapp, wheel_event(window, pos, pixel=QPoint(0, 5)))
            pump(qapp, 1, 0.01)
        assert wait_until(qapp, lambda: bar.isVisible() and window._reading_bar_target_visible, timeout=1.5, interval=0.01)
        assert wait_until(qapp, lambda: window._reading_bar_slide == pytest.approx(1.0, abs=1e-3), timeout=1.5)
        settle_smooth(qapp, window)

    def test_idle_hide_animates_downward(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        bar = window._reading_bar
        window._on_reading_idle()
        assert window._reading_bar_anim.state() == QAbstractAnimation.Running, "闲置隐藏也应播放向下滑出动画"
        assert bar.isVisible(), "动画进行中控件仍可见"
        assert wait_until(qapp, lambda: not bar.isVisible(), timeout=1.5, interval=0.01)
        assert window._reading_bar_slide == pytest.approx(0.0, abs=1e-3)
        # 鼠标活动：重新滑入
        window._on_reading_activity()
        assert bar.isVisible()
        assert wait_until(qapp, lambda: window._reading_bar_slide == pytest.approx(1.0, abs=1e-3), timeout=1.5)
        assert bar.isVisible()

    def test_activity_interrupts_slide_out_and_returns(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        bar = window._reading_bar
        window._on_reading_idle()
        pump(qapp, 1, 0.03)
        # 滑出中途又移动鼠标：应从当前位置滑回并保持显示
        window._on_reading_activity()
        assert bar.isVisible() and window._reading_bar_target_visible
        assert wait_until(qapp, lambda: window._reading_bar_slide == pytest.approx(1.0, abs=1e-3), timeout=1.5)
        pump(qapp, 3, 0.02)
        assert bar.isVisible() and window._reading_bar_target_visible

    def test_focus_search_restores_hidden_bar_immediately(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        bar = window._reading_bar
        pv = window._page_view
        window._on_reading_scroll_intent(0.0, 80.0)
        assert wait_until(qapp, lambda: not bar.isVisible(), timeout=1.5, interval=0.01)
        window.focus_search()
        pump(qapp, 2, 0.005)
        assert bar.isVisible() and window._reading_bar_target_visible, "Ctrl+F 查找应立刻恢复隐藏的悬浮条"
        if not bar.search_has_focus():
            pytest.skip("当前桌面会话无法把焦点交给查找框")
        assert window._reading_idle_timer.isActive()
        window._page_view.setFocus()
        pump(qapp, 2, 0.005)
        settle_smooth(qapp, window)

    def test_pan_direction_also_slides_bar(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        bar = window._reading_bar
        pv = window._page_view
        assert pv.verticalScrollBar().maximum() > 200
        pv.pan_by(0.0, 40.0)      # 内容向上（往下阅读）→ 悬浮条滑出
        assert wait_until(qapp, lambda: not bar.isVisible(), timeout=1.5, interval=0.01)
        pv.pan_by(0.0, -60.0)     # 往回拖 → 悬浮条滑回
        assert wait_until(qapp, lambda: bar.isVisible() and window._reading_bar_slide == pytest.approx(1.0, abs=1e-3), timeout=1.5)

    def test_page_buttons_do_not_hide_bar(self, qapp, window, workdir):
        path = make_blank_text_pdf(os.path.join(workdir, "slide_pages.pdf"), 4)
        enter_reading(qapp, window, path)
        bar = window._reading_bar
        bar.nextPageRequested.emit()
        pump(qapp, 3, 0.02)
        assert bar.isVisible() and window._reading_bar_target_visible, "点悬浮条翻页不应让悬浮条消失"
        bar.prevPageRequested.emit()
        pump(qapp, 3, 0.02)
        assert bar.isVisible() and window._reading_bar_target_visible

    def test_resize_while_bar_hidden_stays_hidden(self, qapp, window):
        enter_reading(qapp, window, SAMPLE_ZH)
        bar = window._reading_bar
        window._on_reading_scroll_intent(0.0, 80.0)
        assert wait_until(qapp, lambda: not bar.isVisible(), timeout=1.5, interval=0.01)
        window.resize(1120, 720)
        pump(qapp, 4, 0.02)
        assert not bar.isVisible() and not window._reading_bar_target_visible
        assert window._reading_bar_slide == pytest.approx(0.0, abs=1e-3)
        window._on_reading_activity()
        assert wait_until(qapp, lambda: window._reading_bar_slide == pytest.approx(1.0, abs=1e-3), timeout=1.5)
        bar.adjustSize()
        assert bar.y() == pytest.approx(max(6, window.height() - bar.height() - 22), abs=1)
        assert abs(bar.x() - max(6, (window.width() - bar.width()) // 2)) <= 2
