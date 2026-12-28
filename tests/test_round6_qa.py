"""第 6 轮 **独立 QA 验证**（v1.5.0：WASD 微调 / 橙框四角缩放 / 原有图形可框选）。

本文件由 QA 独立编写，不复用工程师 ``tests/test_round6.py`` 的任何断言：

- 需求 1（键盘微调）：真实 ``QTest.keyClick`` 覆盖 Canvas / PageView / MainWindow 三条
  事件路径，逐键核对 1pt / Shift 10pt、撤销、页面滚动条不动、无选区仍可滚动页面；
- 需求 2（橙框 + 四角手柄）：先做纯函数（``resize_rect`` / ``resize_keep_aspect`` /
  ``handle_hit_test``）边界与极端输入，再做真实鼠标拖动（分步 ``mouseMove`` 读
  ``selection_marks()`` 验证中途实时变化与对角锚点固定）、渲染像素、撤销重做、
  多选只缩放被拖对象、Esc / 拖回起始尺寸 / 切换工具、双击改字与拖动不冲突；
- 需求 3（原有矩形 / 表格等可框选）：自建页面（独立图形 / 相邻图形 / 表格 / 批注外观 /
  overlay 覆盖）上的分组、命中优先级、移动 / 删除 / 缩放 / adopt 的像素与字节校验，
  以及仅填充 / 仅描边 / 填充+描边三种 drawing type 的重绘保持、层级、多图形批量移动/对齐；
- 批注缩放精度：各类批注放大 / 缩小 / 撤销后的 /Rect 误差、旋转页 90°、退化轴（零高 / 零宽）；
- 斜体修复：旧版整页剪切包装的兼容读取 + 新斜体在页面下方（y 大）仍不位移；
- 旋转页面缩放坐标、保存重开、性能上界。

约定：所有写入都在 ``workdir``（``tests/_tmp`` 下），``samples/`` 只读。
"""

from __future__ import annotations

import os
import shutil
import time

import pymupdf
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from helpers import SAMPLE_ZH, STAMP_PNG
from pdf_editor.core import annotations, overlays, pdfres
from pdf_editor.core.document import PdfDocument
from test_round3_qa import (  # 复用第 3 轮 QA 已验证的真实鼠标 / 键盘工具
    canvas_point,
    click_canvas,
    drag_canvas,
    key_click,
    marks_of,
    move_point,
    press_point,
    release_point,
    select_tool,
    settle,
)

DPI = 144
TEXT = "可缩放文字ABC"


# ======================================================================
# 公共辅助
# ======================================================================
def hover(canvas, point: QPoint) -> None:
    """投递一次无按键的 MouseMove（离屏环境下 QTest.mouseMove 不一定产生移动事件）。"""
    event = QMouseEvent(
        QEvent.MouseMove, QPointF(point), QPointF(canvas.mapToGlobal(point)),
        Qt.NoButton, Qt.NoButton, Qt.NoModifier,
    )
    QApplication.sendEvent(canvas, event)
    QApplication.processEvents()


def copy_sample(workdir: str, name: str = "qa6_sample.pdf", source: str = SAMPLE_ZH) -> str:
    target = os.path.join(workdir, name)
    shutil.copyfile(source, target)
    return target


def make_text_box(page: pymupdf.Page, box, text: str = TEXT, *, font_label: str = "微软雅黑",
                  fontsize: float = 14.0, color: str = "#1F2328", bold: bool = False,
                  italic: bool = False, opacity: float = 1.0) -> str:
    """写入一个带完整标记的 overlay 文字（不经 GUI，避免每个用例重复嵌入字体）。"""
    rect = pymupdf.Rect(box)
    before = overlays.content_xrefs(page)
    assert annotations.add_text_box(page, rect, text, font_label=font_label, fontsize=fontsize,
                                    color=annotations.hex_to_rgb(color), bold=bold)
    oid = overlays.tag_new_overlay(
        page, before, kind=overlays.OVERLAY_TEXT, rect_base=rect, label=f"文字：{text}",
        text=text, font_label=font_label, fontsize=fontsize, color=color, bold=bold,
        italic=italic, opacity=opacity,
    )
    assert oid
    return oid


def make_image_box(page: pymupdf.Page, box) -> str:
    rect = pymupdf.Rect(box)
    before = overlays.content_xrefs(page)
    assert annotations.insert_image_file(page, rect, STAMP_PNG)
    oid = overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_IMAGE, rect_base=rect,
                                   label="图片：stamp.png")
    assert oid
    return oid


def build_pdf(workdir: str, name: str = "qa6.pdf", *, overlay_text: bool = True,
              overlay_image: bool = True, orig_text: bool = True, orig_image: bool = True,
              shape: bool = True, table: bool = True, footer: bool = True,
              extra_pages: int = 0) -> str:
    """生成一份“原有文字 / 图片 / 图形 + 预置 overlay”的测试 PDF。

    固定布局（pt）：原有文字 (60,106..120)；原有图片 (400,100,500,170)；
    原有矩形 (60,600,200,660)；原有表格 (240,600,480,700) + 表内文字 (250,630..640)；
    页脚线 y=780；overlay 文字 (90,420,270,480)；overlay 图片 (90,300,210,380)。
    """
    path = os.path.join(workdir, name)
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    if orig_text:
        page.insert_text((60, 120), "原有文字ABC", fontname="china-s", fontsize=14,
                         color=(0.1, 0.1, 0.1))
    if orig_image:
        page.insert_image(pymupdf.Rect(400, 100, 500, 170), filename=STAMP_PNG)
    if shape:
        page.draw_rect(pymupdf.Rect(60, 600, 200, 660), color=(0.8, 0.1, 0.1),
                       fill=(0.95, 0.85, 0.85), width=1.5)
    if table:
        page.draw_rect(pymupdf.Rect(240, 600, 480, 700), color=(0.1, 0.1, 0.1), width=1.2)
        page.draw_line((240, 650), (480, 650), color=(0.1, 0.1, 0.1), width=0.8)
        page.insert_text((250, 640), "表内文字", fontname="china-s", fontsize=10,
                         color=(0.1, 0.1, 0.1))
    if footer:
        page.draw_line((60, 780), (480, 780), color=(0.1, 0.1, 0.1), width=0.8)
    if overlay_text:
        make_text_box(page, (90, 420, 270, 480))
    if overlay_image:
        make_image_box(page, (90, 300, 210, 380))
    for _ in range(extra_pages):
        doc.new_page(width=595, height=842)
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def open_file(qapp, window, path: str) -> None:
    assert window.open_path(path)
    qapp.processEvents()


def ink_in(page: pymupdf.Page, rect, dpi: int = DPI, threshold: int = 190) -> int:
    """区域内深色像素数。"""
    pix = page.get_pixmap(clip=pymupdf.Rect(rect), dpi=dpi, alpha=False)
    samples, n = pix.samples, pix.n
    count = 0
    for i in range(0, len(samples), n):
        if samples[i] < threshold or samples[i + 1] < threshold or samples[i + 2] < threshold:
            count += 1
    return count


def soft_ink(page: pymupdf.Page, rect, dpi: int = 96, threshold: int = 245) -> int:
    """区域内“非纯白”像素数（含浅色填充 / 细线）。"""
    pix = page.get_pixmap(clip=pymupdf.Rect(rect), dpi=dpi, alpha=False)
    samples, n = pix.samples, pix.n
    count = 0
    for i in range(0, len(samples), n):
        if samples[i] < threshold or samples[i + 1] < threshold or samples[i + 2] < threshold:
            count += 1
    return count


def dark_text_pixels(page: pymupdf.Page, rect, dpi: int = DPI, limit: int = 120) -> int:
    """区域内三通道都很暗（近黑文字）的像素数；忽略浅色填充与红 / 蓝等彩色描边。"""
    pix = page.get_pixmap(clip=pymupdf.Rect(rect), dpi=dpi, alpha=False)
    samples, n = pix.samples, pix.n
    count = 0
    for i in range(0, len(samples), n):
        if max(samples[i], samples[i + 1], samples[i + 2]) < limit:
            count += 1
    return count


def close(a, b, tol: float = 1.0) -> bool:
    return len(a) == len(b) and all(abs(float(x) - float(y)) <= tol for x, y in zip(a, b))


def source_shapes(pdf: pymupdf.Document, page_index: int = 0) -> list:
    return [o for o in overlays.list_source_objects(pdf, page_index)
            if o.source == overlays.SOURCE_SHAPE]


def corner_of(rect, corner: str) -> tuple[float, float]:
    x0, y0, x1, y1 = (float(v) for v in rect[:4])
    return {"nw": (x0, y0), "ne": (x1, y0), "se": (x1, y1), "sw": (x0, y1)}[corner]


def drag_corner(window, rect, corner: str, dx: float, dy: float, steps: int = 5,
                modifier=Qt.NoModifier, shift: bool = False) -> None:
    """在选中框的某个角手柄上按下并拖动 (dx, dy) pt。

    ``shift=True`` 会先向画布投递真实的 Shift 按下事件（画布在拖动过程中通过
    ``event.modifiers()`` 或 ``_shift_down`` 任一途径感知 Shift，而 QTest.mouseMove
    不带修饰键）。
    """
    cx, cy = corner_of(rect, corner)
    canvas = window._page_view.canvas()
    start = canvas_point(window, 0, cx, cy)
    end = canvas_point(window, 0, cx + dx, cy + dy)
    if shift:
        QTest.keyPress(canvas, Qt.Key_Shift)
        QApplication.processEvents()
    try:
        press_point(canvas, start, modifier)
        for i in range(1, steps + 1):
            move_point(canvas, QPoint(
                int(round(start.x() + (end.x() - start.x()) * i / steps)),
                int(round(start.y() + (end.y() - start.y()) * i / steps)),
            ))
        release_point(canvas, end, modifier)
    finally:
        if shift:
            QTest.keyRelease(canvas, Qt.Key_Shift)
            QApplication.processEvents()


def clip_bytes(pdf: pymupdf.Document, rect, dpi: int = 96, page_index: int = 0) -> bytes:
    pix = pdf[page_index].get_pixmap(clip=pymupdf.Rect(rect), dpi=dpi, alpha=False)
    return bytes(pix.samples)


def white_count(pdf: pymupdf.Document, rect, dpi: int = 72, threshold: int = 240,
                page_index: int = 0) -> int:
    """区域内接近纯白的像素数（用于判断白色文字是否被背景图形盖住）。"""
    pix = pdf[page_index].get_pixmap(clip=pymupdf.Rect(rect), dpi=dpi, alpha=False)
    samples, n = pix.samples, pix.n
    return sum(1 for i in range(0, len(samples), n)
               if samples[i] > threshold and samples[i + 1] > threshold
               and samples[i + 2] > threshold)


def differs(a: bytes, b: bytes, threshold: int = 30) -> int:
    """两张同尺寸图里差异明显的像素数。"""
    assert len(a) == len(b)
    count = 0
    for i in range(0, len(a), 3):
        if (abs(a[i] - b[i]) > threshold or abs(a[i + 1] - b[i + 1]) > threshold
                or abs(a[i + 2] - b[i + 2]) > threshold):
            count += 1
    return count


# ======================================================================
# 1. 需求 1：WASD / 方向键微调（真实键盘事件，三条焦点路径）
# ======================================================================
@pytest.fixture
def gui_doc(qapp, window, hooks, workdir):
    """打开一份含 overlay 文字 / 图片 / 原有文字 / 原有图形的小文档（选择工具）。"""
    path = build_pdf(workdir)
    open_file(qapp, window, path)
    select_tool(window, qapp)
    settle(qapp)
    return window


def selected_rect(window) -> tuple[float, float, float, float]:
    """选中对象（单个）的最新包围盒。"""
    assert len(window._selected_objects) == 1
    return tuple(float(v) for v in window._selected_objects[0].rect)


class TestNudgeKeyboard:
    @pytest.mark.parametrize("key,dx,dy", [
        (Qt.Key_Left, -1.0, 0.0), (Qt.Key_Right, 1.0, 0.0),
        (Qt.Key_Up, 0.0, -1.0), (Qt.Key_Down, 0.0, 1.0),
        (Qt.Key_A, -1.0, 0.0), (Qt.Key_D, 1.0, 0.0),
        (Qt.Key_W, 0.0, -1.0), (Qt.Key_S, 0.0, 1.0),
    ])
    def test_each_key_moves_1pt_with_single_undo(self, qapp, gui_doc, key, dx, dy):
        """方向键与 WASD 各自移动 1pt，选中框同步跟随，一步撤销可还原。"""
        window = gui_doc
        click_canvas(window, 0, 180, 450)      # 选中 overlay 文字
        settle(qapp)
        assert len(window._selected_objects) == 1
        before = selected_rect(window)
        depth = window.document.undo_depth

        key_click(window._page_view.canvas(), key)
        settle(qapp)

        after = selected_rect(window)
        assert close(after, (before[0] + dx, before[1] + dy, before[2] + dx, before[3] + dy), 0.2), \
            f"{key} 位移不对：{before} -> {after}"
        marks = marks_of(window)
        assert len(marks) == 1 and close(marks[0][1], after, 0.2), "选中框没有跟随移动"
        assert window.document.undo_depth == depth + 1
        assert window.document.is_dirty is True

        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == depth
        restored = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                    if o.kind == overlays.OVERLAY_TEXT][0]
        assert close(restored.rect, before, 0.2), "撤销后对象未回到原位"

    @pytest.mark.parametrize("key,dx,dy", [
        (Qt.Key_W, 0.0, -10.0), (Qt.Key_S, 0.0, 10.0),
        (Qt.Key_A, -10.0, 0.0), (Qt.Key_D, 10.0, 0.0),
        (Qt.Key_Up, 0.0, -10.0), (Qt.Key_Left, -10.0, 0.0),
    ])
    def test_shift_moves_10pt(self, qapp, gui_doc, key, dx, dy):
        """Shift + WASD / 方向键：每次 10pt。"""
        window = gui_doc
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        before = selected_rect(window)
        key_click(window._page_view.canvas(), key, Qt.ShiftModifier)
        settle(qapp)
        after = selected_rect(window)
        assert close(after, (before[0] + dx, before[1] + dy, before[2] + dx, before[3] + dy), 0.3)

    @pytest.mark.parametrize("target", ["canvas", "page_view", "window"])
    def test_three_focus_paths_all_nudge(self, qapp, gui_doc, target):
        """焦点在画布 / PageView / 主窗口时按键都能微调（三处 keyPressEvent 都拦截）。"""
        window = gui_doc
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        before = selected_rect(window)
        widget = {
            "canvas": window._page_view.canvas(),
            "page_view": window._page_view,
            "window": window,
        }[target]
        key_click(widget, Qt.Key_Right)
        settle(qapp)
        after = selected_rect(window)
        assert after[0] == pytest.approx(before[0] + 1.0, abs=0.2), f"{target} 路径未生效：{after}"
        assert after[2] == pytest.approx(before[2] + 1.0, abs=0.2)

    def test_scrollbars_do_not_move_while_nudging(self, qapp, gui_doc):
        """有选区时按键不再滚动页面：纵向 / 横向滚动条 value 保持不变。"""
        window = gui_doc
        click_canvas(window, 0, 180, 450)      # 先选中 overlay 文字
        settle(qapp)
        assert len(window._selected_objects) == 1
        bar = window._page_view.verticalScrollBar()
        h_bar = window._page_view.horizontalScrollBar()
        assert bar.maximum() > 0, "测试文档应可纵向滚动"
        bar.setValue(max(1, bar.maximum() // 2))
        qapp.processEvents()
        v_before = bar.value()
        h_before = h_bar.value()
        for key in (Qt.Key_S, Qt.Key_S, Qt.Key_Down, Qt.Key_W, Qt.Key_Up, Qt.Key_D,
                    Qt.Key_A, Qt.Key_Left, Qt.Key_Right):
            key_click(window._page_view.canvas(), key)
            settle(qapp)
        assert bar.value() == v_before, "有选区时按微调键不应滚动页面"
        assert h_bar.value() == h_before, "有选区时按微调键不应横向滚动"
        assert len(window._selected_objects) == 1

    def test_no_selection_arrow_key_does_not_move_objects(self, qapp, gui_doc):
        """没有选区时方向键不移动任何对象、不改文档。"""
        window = gui_doc
        assert window._selected_objects == []
        before_bytes = window.document.to_bytes()
        depth = window.document.undo_depth
        for key in (Qt.Key_Left, Qt.Key_Down, Qt.Key_A, Qt.Key_S):
            key_click(window._page_view, key)
            settle(qapp)
        assert window._selected_objects == []
        assert window.document.to_bytes() == before_bytes, "无选区时不应改动文档"
        assert window.document.undo_depth == depth, "无选区时不应产生撤销步"

    def test_no_selection_arrow_key_still_scrolls_page(self, qapp, window, hooks, workdir):
        """没有选区时方向键仍然交给滚动区域滚动页面（不拦截）。"""
        open_file(qapp, window, build_pdf(workdir, extra_pages=2))
        select_tool(window, qapp)
        assert window._selected_objects == []
        bar = window._page_view.verticalScrollBar()
        assert bar.maximum() > 10, "测试文档应可纵向滚动"
        bar.setValue(0)
        qapp.processEvents()
        key_click(window._page_view, Qt.Key_Down)
        assert bar.value() > 0, "无选区时方向键应仍能滚动页面"
        moved = bar.value()
        key_click(window._page_view, Qt.Key_Up)
        assert bar.value() < moved, "无选区时上方向键应能滚回"

    def test_multiselect_nudge_moves_group_with_one_undo(self, qapp, gui_doc):
        """多选（文字 + 图片）整组微调：两个对象同一位移、只占一步撤销。"""
        window = gui_doc
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        click_canvas(window, 0, 150, 340, Qt.ShiftModifier)   # 加选图片
        settle(qapp)
        assert len(window._selected_objects) == 2
        before = sorted(tuple(float(v) for v in o.rect) for o in window._selected_objects)
        depth = window.document.undo_depth
        key_click(window._page_view.canvas(), Qt.Key_D)
        settle(qapp)
        after = sorted(tuple(float(v) for v in o.rect) for o in window._selected_objects)
        for old, new in zip(before, after):
            assert close(new, (old[0] + 1, old[1], old[2] + 1, old[3]), 0.2), \
                f"多选整组微调位移不一致：{before} -> {after}"
        assert window.document.undo_depth == depth + 1, "整组微调只应产生一步撤销"

    def test_nudge_original_text_adopts_then_moves_and_undo_restores(self, qapp, gui_doc):
        """微调原有文字：先原地转成 overlay 再平移，一步撤销恢复原始字节。"""
        window = gui_doc
        click_canvas(window, 0, 90, 114)       # 原有文字“原有文字ABC”
        settle(qapp)
        assert len(window._selected_objects) == 1
        obj = window._selected_objects[0]
        assert obj.source == overlays.SOURCE_TEXT
        before_rect = tuple(float(v) for v in obj.rect)
        before_bytes = window.document.to_bytes()
        depth = window.document.undo_depth

        key_click(window._page_view.canvas(), Qt.Key_Right)
        settle(qapp)
        assert window.document.undo_depth == depth + 1
        assert window._selected_objects[0].source == overlays.SOURCE_OVERLAY
        assert close(window._selected_objects[0].rect,
                     (before_rect[0] + 1, before_rect[1], before_rect[2] + 1, before_rect[3]), 0.5)

        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.to_bytes() == before_bytes, "撤销后未恢复原始字节"

    def test_nudge_original_shape_then_undo(self, qapp, gui_doc):
        """微调原有图形（矩形）：原位重绘 → 一步撤销恢复。"""
        window = gui_doc
        shape = [o for o in source_shapes(window.document.doc, 0) if "矩形" in o.label][0]
        cx = (shape.rect[0] + shape.rect[2]) / 2.0
        cy = (shape.rect[1] + shape.rect[3]) / 2.0
        click_canvas(window, 0, cx, cy)
        settle(qapp)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].source == overlays.SOURCE_SHAPE
        before_bytes = window.document.to_bytes()
        key_click(window._page_view.canvas(), Qt.Key_S)
        settle(qapp)
        moved = window._selected_objects[0]
        assert moved.source == overlays.SOURCE_OVERLAY and moved.kind == overlays.OVERLAY_SHAPE
        assert moved.rect[1] == pytest.approx(shape.rect[1] + 1.0, abs=0.5)
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.to_bytes() == before_bytes

    def test_held_key_repeats_move_object_without_scrolling(self, qapp, gui_doc):
        """连续按住 D（多次按键）：对象持续右移、页面不滚动、选区不丢。"""
        window = gui_doc
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        before = selected_rect(window)
        v_before = window._page_view.verticalScrollBar().value()
        for _ in range(12):
            key_click(window._page_view.canvas(), Qt.Key_D)
        settle(qapp)
        after = selected_rect(window)
        assert after[0] == pytest.approx(before[0] + 12.0, abs=0.4), f"连续按键累计位移不对：{after}"
        assert window._page_view.verticalScrollBar().value() == v_before
        assert len(window._selected_objects) == 1, "连续按键后选区不应丢失"

    def test_nudge_stops_at_page_edge_without_extra_undo(self, qapp, gui_doc):
        """对象已贴页面左边缘时继续按 A：不产生空撤销步。"""
        window = gui_doc
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        for _ in range(95):
            key_click(window._page_view.canvas(), Qt.Key_A)
        settle(qapp)
        rect = selected_rect(window)
        assert rect[0] >= -0.01, f"对象被移出页面：{rect}"
        depth = window.document.undo_depth
        key_click(window._page_view.canvas(), Qt.Key_A)
        settle(qapp)
        assert window.document.undo_depth == depth, "贴边再按不应产生空撤销步"

    def test_keyboard_nudge_after_scrolling_uses_same_step(self, qapp, gui_doc):
        """滚动到页面中部后微调：位移步长仍是 1pt（不随滚动位置变化）。"""
        window = gui_doc
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        before = selected_rect(window)
        bar = window._page_view.verticalScrollBar()
        bar.setValue(bar.maximum() // 2)
        qapp.processEvents()
        key_click(window._page_view.canvas(), Qt.Key_S)
        settle(qapp)
        after = selected_rect(window)
        assert after[1] == pytest.approx(before[1] + 1.0, abs=0.2)


# ======================================================================
# 2. 需求 2：缩放几何纯函数
# ======================================================================
class TestResizeGeometryPure:
    @pytest.mark.parametrize("corner,dx,dy,expected", [
        ("se", 40, 20, (100, 100, 240, 220)),
        ("se", -30, -10, (100, 100, 170, 190)),
        ("nw", -40, -20, (60, 80, 200, 200)),
        ("nw", 30, 10, (130, 110, 200, 200)),
        ("ne", 40, -20, (100, 80, 240, 200)),
        ("ne", -30, 10, (100, 110, 170, 200)),
        ("sw", -40, 20, (60, 100, 200, 220)),
        ("sw", 30, -10, (130, 100, 200, 190)),
    ])
    def test_corner_drag_anchors_opposite_corner(self, corner, dx, dy, expected):
        base = (100.0, 100.0, 200.0, 200.0)
        out = overlays.resize_rect(base, corner, dx, dy, min_width=6, min_height=6)
        assert close(out, expected, 1e-6), f"{corner} {dx},{dy} -> {out}"
        ax, ay = {"se": (base[0], base[1]), "nw": (base[2], base[3]),
                  "ne": (base[0], base[3]), "sw": (base[2], base[1])}[corner]
        assert (out[0] if corner in ("se", "ne") else out[2]) == pytest.approx(ax, abs=1e-9)
        assert (out[1] if corner in ("se", "sw") else out[3]) == pytest.approx(ay, abs=1e-9)

    @pytest.mark.parametrize("corner", list(overlays.RESIZE_CORNERS))
    def test_drag_past_opposite_corner_clamps_to_min_without_flip(self, corner):
        """拖过对角：钳制到最小尺寸，绝不翻转 / 产生负宽高。"""
        base = (100.0, 100.0, 200.0, 200.0)
        out = overlays.resize_rect(base, corner, -500, -500, min_width=10, min_height=10)
        x0, y0, x1, y1 = out
        assert x1 > x0 and y1 > y0, f"翻转：{out}"
        assert x1 - x0 >= 10 - 1e-9 and y1 - y0 >= 10 - 1e-9, f"小于最小尺寸：{out}"

    def test_extreme_deltas_stay_finite_and_within_bounds(self):
        base = (100.0, 100.0, 200.0, 200.0)
        bounds = (0.0, 0.0, 595.0, 842.0)
        for dx, dy in ((1e6, 1e6), (-1e6, -1e6), (1e6, -1e6), (-1e6, 1e6)):
            out = overlays.resize_rect(base, "se", dx, dy, min_width=6, min_height=6,
                                       bounds=bounds)
            assert all(abs(v) < 1e7 for v in out), f"极端位移产生异常值：{out}"
            assert out[0] >= 0 - 1e-6 and out[2] <= 595 + 1e-6
            assert out[1] >= 0 - 1e-6 and out[3] <= 842 + 1e-6

    @pytest.mark.parametrize("corner,dx,dy,expected", [
        ("se", 400, 0, (100.0, 100.0, 250.0, 200.0)),
        ("nw", -400, 0, (50.0, 100.0, 200.0, 200.0)),
        ("ne", 400, 0, (100.0, 100.0, 250.0, 200.0)),
        ("sw", -400, 0, (50.0, 100.0, 200.0, 200.0)),
        ("se", 0, 400, (100.0, 100.0, 200.0, 250.0)),
        ("nw", 0, -400, (100.0, 50.0, 200.0, 200.0)),
        ("sw", 0, 400, (100.0, 100.0, 200.0, 250.0)),
        ("ne", 0, -400, (100.0, 50.0, 200.0, 200.0)),
    ])
    def test_bounds_clamp_each_direction(self, corner, dx, dy, expected):
        """单轴拖出页面边界时：只有被拖的轴被钳到 bounds，锚点与另一轴不动。"""
        base = (100.0, 100.0, 200.0, 200.0)
        bounds = (50.0, 50.0, 250.0, 250.0)
        out = overlays.resize_rect(base, corner, dx, dy, min_width=6, min_height=6,
                                   bounds=bounds)
        assert close(out, expected, 1e-6), f"{corner} ({dx},{dy}) 边界钳制不对：{out}"
        assert out[0] >= bounds[0] - 1e-9 and out[2] <= bounds[2] + 1e-9
        assert out[1] >= bounds[1] - 1e-9 and out[3] <= bounds[3] + 1e-9

    def test_keep_aspect_uses_dominant_axis_and_clamps_min_scale(self):
        base = (100.0, 100.0, 300.0, 150.0)     # 200 x 50（4:1）
        out = overlays.resize_rect(base, "se", -100, -10, min_width=6, min_height=6,
                                   keep_aspect=True)
        # 水平相对位移 -0.5 主导 → 取 -0.5
        assert out[2] - out[0] == pytest.approx(100.0, abs=1e-6)
        assert out[3] - out[1] == pytest.approx(25.0, abs=1e-6)
        tiny = overlays.resize_rect(base, "se", -199.0, -49.0, min_width=10, min_height=10,
                                    keep_aspect=True)
        w, h = tiny[2] - tiny[0], tiny[3] - tiny[1]
        assert w >= 10 - 1e-6 and h >= 10 - 1e-6
        assert w / h == pytest.approx(4.0, rel=1e-6), "等比在最小尺寸钳制下被破坏"

    def test_keep_aspect_respects_bounds(self):
        base = (100.0, 100.0, 200.0, 200.0)
        bounds = (0.0, 0.0, 595.0, 842.0)
        out = overlays.resize_rect(base, "se", 5000, 5000, min_width=6, min_height=6,
                                   keep_aspect=True, bounds=bounds)
        assert out[2] <= 595 + 1e-6 and out[3] <= 842 + 1e-6
        assert out[2] - out[0] == pytest.approx(out[3] - out[1], abs=1e-6), "等比被破坏"

    def test_invalid_corner_falls_back_to_se(self):
        out = overlays.resize_rect((100.0, 100.0, 200.0, 200.0), "nope", 10, 10,
                                   min_width=6, min_height=6)
        assert close(out, (100, 100, 210, 210), 1e-6)

    def test_reversed_input_rect_is_normalized(self):
        out = overlays.resize_rect((200.0, 200.0, 100.0, 100.0), "se", 10, 10,
                                   min_width=6, min_height=6)
        assert close(out, (100, 100, 210, 210), 1e-6)

    @pytest.mark.parametrize("obj_kind,shift,expect", [
        (overlays.OVERLAY_IMAGE, False, True),
        (overlays.OVERLAY_IMAGE, True, False),
        (overlays.OVERLAY_TEXT, False, False),
        (overlays.OVERLAY_TEXT, True, True),
        (overlays.OVERLAY_SHAPE, False, False),
        (overlays.OVERLAY_SHAPE, True, True),
        ("highlight", False, False),
        ("highlight", True, True),
    ])
    def test_keep_aspect_strategy_by_kind_and_shift(self, obj_kind, shift, expect):
        obj = overlays.MovableObject(key=("overlay", 0, "x"), page_index=0, kind=obj_kind,
                                     label="x", rect=(0, 0, 10, 10))
        assert overlays.resize_keep_aspect(obj, shift) is expect

    def test_min_size_by_kind(self):
        text = overlays.MovableObject(key=("overlay", 0, "t"), page_index=0, kind="text",
                                      label="t", rect=(0, 0, 10, 10))
        image = overlays.MovableObject(key=("overlay", 0, "i"), page_index=0, kind="image",
                                       label="i", rect=(0, 0, 10, 10))
        assert overlays.resize_min_size(text) == (overlays.MIN_TEXT_WIDTH, overlays.MIN_TEXT_HEIGHT)
        assert overlays.resize_min_size(image) == (overlays.MIN_SHAPE_WIDTH,
                                                  overlays.MIN_SHAPE_HEIGHT)

    def test_handle_hit_test_nearest_corner_and_page_filter(self):
        a = overlays.MovableObject(key=("overlay", 0, "a"), page_index=0, kind="text",
                                   label="a", rect=(100, 100, 200, 200))
        b = overlays.MovableObject(key=("overlay", 0, "b"), page_index=0, kind="text",
                                   label="b", rect=(204, 100, 280, 200))
        # 点 (203,100)：距 b 的 nw(204,100) 为 1，距 a 的 ne(200,100) 为 3 → 取最近
        assert overlays.handle_hit_test([a, b], (203.0, 100.0)) == (b.key, "nw")
        assert overlays.handle_hit_test([b, a], (203.0, 100.0)) == (b.key, "nw")
        c = overlays.MovableObject(key=("overlay", 1, "c"), page_index=1, kind="text",
                                   label="c", rect=(100, 100, 200, 200))
        assert overlays.handle_hit_test([c], (100.0, 100.0), page_index=0) is None
        assert overlays.handle_hit_test([c], (100.0, 100.0), page_index=1) == (c.key, "nw")
        assert overlays.handle_hit_test([a], (150.0, 150.0)) is None
        assert overlays.handle_hit_test([a], (100.0, 100.0 + 7.5), tolerance=8.0) == (a.key, "nw")
        assert overlays.handle_hit_test([a], (100.0, 100.0 + 8.5), tolerance=8.0) is None

    @pytest.mark.parametrize("corner", list(overlays.RESIZE_CORNERS))
    def test_corner_points_mapping(self, corner):
        points = overlays.corner_points((10.0, 20.0, 110.0, 220.0))
        expected = {"nw": (10.0, 20.0), "ne": (110.0, 20.0),
                    "se": (110.0, 220.0), "sw": (10.0, 220.0)}[corner]
        assert points[corner] == expected


# ======================================================================
# 3. 需求 2：缩放落地（overlay 文字 / 图片 / 图形 / 批注）核心 + 渲染
# ======================================================================
class TestResizeCoreLanding:
    def test_resize_overlay_text_reflows_into_new_box(self, workdir):
        """overlay 文字缩放：新框内有字、旧位置清空、元数据（id / 样式）保留。"""
        path = build_pdf(workdir, overlay_image=False, orig_text=False, orig_image=False,
                         shape=False, table=False, footer=False)
        doc = PdfDocument()
        doc.open(path)
        try:
            obj = [o for o in overlays.list_movable_objects(doc.doc, 0) if o.kind == "text"][0]
            ident_before = obj.ident
            old_rect = tuple(obj.rect)
            new_rect = (300.0, 620.0, 520.0, 690.0)
            assert ink_in(doc.page(0), old_rect) > 200
            assert ink_in(doc.page(0), new_rect) == 0

            with doc.edit() as d:
                assert overlays.resize_object(d, obj, new_rect) is True

            page = doc.page(0)
            moved = [o for o in overlays.list_movable_objects(doc.doc, 0) if o.kind == "text"][0]
            assert moved.ident == ident_before, "缩放后对象 id 变化"
            assert close(moved.rect, new_rect, 1.0)
            assert moved.text == TEXT and moved.fontsize == pytest.approx(14.0, abs=0.01)
            assert ink_in(page, old_rect) == 0, "旧位置仍有残留墨迹"
            assert ink_in(page, new_rect) > 200, "新位置没有渲染出文字"
            assert TEXT in doc.page_text(0).replace("\n", "")
        finally:
            doc.close()

    def test_resize_overlay_text_twice_and_undo_redo(self, workdir):
        """连续两次缩放 + 撤销两步：几何与渲染逐步回到上一状态；重做回到第二次结果。"""
        path = build_pdf(workdir, overlay_image=False, orig_text=False, orig_image=False,
                         shape=False, table=False, footer=False)
        doc = PdfDocument()
        doc.open(path)
        try:
            def text_obj():
                return [o for o in overlays.list_movable_objects(doc.doc, 0)
                        if o.kind == "text"][0]

            region = (80, 400, 440, 660)
            obj = text_obj()
            assert close(obj.rect, (90.0, 420.0, 270.0, 480.0), 1.0)
            start_pix = clip_bytes(doc.doc, region)
            with doc.edit() as d:
                assert overlays.resize_object(d, obj, (100.0, 500.0, 320.0, 560.0))
            mid = text_obj()
            assert close(mid.rect, (100.0, 500.0, 320.0, 560.0), 1.0)
            mid_pix = clip_bytes(doc.doc, region)
            assert differs(start_pix, mid_pix) > 100, "第一次缩放未改变渲染"
            with doc.edit() as d:
                assert overlays.resize_object(d, mid, (120.0, 520.0, 420.0, 640.0))
            final = text_obj()
            assert close(final.rect, (120.0, 520.0, 420.0, 640.0), 1.0)
            final_pix = clip_bytes(doc.doc, region)
            assert differs(mid_pix, final_pix) > 50, "第二次缩放未改变渲染"
            assert ink_in(doc.page(0), final.rect) > 200

            doc.undo()
            after_undo1 = text_obj()
            assert close(after_undo1.rect, (100.0, 500.0, 320.0, 560.0), 1.0), \
                f"第一步撤销未回到第一次缩放后的几何：{after_undo1.rect}"
            assert differs(clip_bytes(doc.doc, region), mid_pix) == 0, \
                "第一步撤销后渲染未回到第一次缩放后的画面"
            doc.undo()
            after_undo2 = text_obj()
            assert close(after_undo2.rect, (90.0, 420.0, 270.0, 480.0), 1.0), \
                f"第二步撤销未回到最初几何：{after_undo2.rect}"
            assert differs(clip_bytes(doc.doc, region), start_pix) == 0, \
                "第二步撤销后渲染未回到最初画面"
            doc.redo()
            after_redo1 = text_obj()
            assert close(after_redo1.rect, (100.0, 500.0, 320.0, 560.0), 1.0)
            doc.redo()
            after_redo2 = text_obj()
            assert close(after_redo2.rect, (120.0, 520.0, 420.0, 640.0), 1.0)
            assert differs(clip_bytes(doc.doc, region), final_pix) == 0, \
                "重做两次后渲染未回到最终画面"
        finally:
            doc.close()

    def test_resize_overlay_text_too_small_returns_false_without_changing_render(self, workdir):
        """文字缩到极小（放不下）时 resize 返回 False，对象与渲染保持不变。"""
        path = os.path.join(workdir, "long_text.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        make_text_box(page, (90.0, 200.0, 190.0, 230.0),
                      "很长很长很长的一段中文文字用来测试放不下", fontsize=18)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            before_rect = tuple(float(v) for v in obj.rect)
            before_text = obj.text
            before_pix = clip_bytes(doc.doc, (90, 200, 190, 230))
            with doc.edit() as d:
                ok = overlays.resize_object(d, obj, (100.0, 600.0, 110.0, 610.0))
            assert ok is False, "10×10 放不下长文字时应返回 False"
            after = overlays.list_movable_objects(doc.doc, 0)[0]
            assert close(tuple(float(v) for v in after.rect), before_rect, 0.1), \
                f"失败时对象被移动：{after.rect}"
            assert after.text == before_text and after.ident == obj.ident
            assert differs(clip_bytes(doc.doc, (90, 200, 190, 230)), before_pix) == 0, \
                "失败时渲染被改动"
            assert soft_ink(doc.page(0), (100, 600, 110, 610)) == 0, "失败时却写出了文字"
        finally:
            doc.close()

    def test_resize_overlay_image_keeps_pixels_and_aspect(self, workdir):
        """overlay 图片缩放：包围盒改变、像素内容不变（只改 cm 矩阵，不重采样失真）。"""
        path = build_pdf(workdir, overlay_text=False, orig_text=False, orig_image=False,
                         shape=False, table=False, footer=False)
        doc = PdfDocument()
        doc.open(path)
        try:
            obj = [o for o in overlays.list_movable_objects(doc.doc, 0) if o.kind == "image"][0]
            info_before = doc.page(0).get_image_info(xrefs=True)[0]
            pix_before = pymupdf.Pixmap(doc.doc, info_before["xref"])
            new_rect = (150.0, 500.0, 390.0, 620.0)
            with doc.edit() as d:
                assert overlays.resize_object(d, obj, new_rect) is True
            page = doc.page(0)
            infos = page.get_image_info(xrefs=True)
            assert len(infos) == 1
            assert close(tuple(infos[0]["bbox"]), new_rect, 1.0), \
                f"图片 bbox 未更新：{infos[0]['bbox']}"
            pix_after = pymupdf.Pixmap(doc.doc, infos[0]["xref"])
            assert (pix_after.width, pix_after.height) == (pix_before.width, pix_before.height), \
                "缩放不应改变图片原始像素尺寸（避免重采样失真）"
            assert bytes(pix_after.samples) == bytes(pix_before.samples), "图片像素内容被改动"
            assert soft_ink(page, new_rect) > 500, "新位置没有渲染出图片"
            assert soft_ink(page, (90, 300, 210, 380)) == 0, "旧位置仍有图片残留"
        finally:
            doc.close()

    def test_resize_overlay_image_preserves_opacity(self, workdir):
        """半透明 overlay 图片缩放后仍是半透明（扩展图形状态保留）。"""
        path = os.path.join(workdir, "alpha_img.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        box = pymupdf.Rect(90, 300, 210, 380)
        before = overlays.content_xrefs(page)
        assert annotations.insert_image_file(page, box, STAMP_PNG)
        assert overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_IMAGE, rect_base=box,
                                        label="图片：stamp.png", opacity=0.35)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            with doc.edit() as d:
                assert overlays.resize_object(d, obj, (300.0, 500.0, 500.0, 620.0)) is True
            props = overlays.get_object_properties(
                doc.doc, overlays.list_movable_objects(doc.doc, 0)[0])
            assert props.get("opacity") is not None
            assert float(props["opacity"]) == pytest.approx(0.35, abs=0.02), \
                f"缩放后透明度丢失：{props}"
        finally:
            doc.close()

    def test_resize_overlay_shape_preserves_line_width_and_fill(self, workdir):
        """overlay 图形缩放：几何随框、线宽 / 填充保持。"""
        path = os.path.join(workdir, "shape_resize.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 500, 200, 560), color=(0.8, 0.1, 0.1),
                       fill=(0.95, 0.85, 0.85), width=2.0)
        shape = source_shapes(pdf)[0]
        assert overlays.move_objects(pdf, [shape], 5.0, 0.0) == 1   # 转成 overlay 图形并右移 5pt
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()

        doc = PdfDocument()
        doc.open(path)
        try:
            obj = [o for o in overlays.list_movable_objects(doc.doc, 0)
                   if o.kind == overlays.OVERLAY_SHAPE][0]
            new_rect = (120.0, 600.0, 420.0, 760.0)
            with doc.edit() as d:
                assert overlays.resize_object(d, obj, new_rect) is True
            drawings = doc.page(0).get_drawings()
            assert len(drawings) == 1
            assert close(tuple(drawings[0]["rect"]), new_rect, 1.5)
            assert float(drawings[0]["width"]) == pytest.approx(2.0, abs=0.1), "线宽被缩放改掉"
            fill = drawings[0].get("fill")
            assert fill is not None and fill[0] == pytest.approx(0.95, abs=0.05)
            assert soft_ink(doc.page(0), new_rect) > 200
            assert soft_ink(doc.page(0), (60, 495, 210, 565)) == 0, "旧位置仍有图形残留"
        finally:
            doc.close()

    @pytest.mark.parametrize("kind", ["rect", "ellipse", "line", "arrow"])
    def test_resize_annot_geometry_follows_new_rect(self, workdir, kind):
        """批注（矩形 / 椭圆 / 直线 / 箭头）缩放后几何跟随新框，保存重开仍在。"""
        path = os.path.join(workdir, f"annot_{kind}.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        assert annotations.add_shape(page, kind, (100, 400), (240, 480),
                                     stroke=(1.0, 0.0, 0.0), width=2.0)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()

        saved = os.path.join(workdir, f"annot_{kind}_saved.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            assert obj.source == overlays.SOURCE_ANNOT
            new_rect = (300.0, 650.0, 480.0, 720.0)
            with doc.edit() as d:
                assert overlays.resize_object(d, obj, new_rect) is True
            after = overlays.list_movable_objects(doc.doc, 0)[0]
            assert close(after.rect, new_rect, 4.0), f"{kind} 缩放后 Rect 不对：{after.rect}"
            doc.save(saved)
        finally:
            doc.close()

        fresh = PdfDocument()
        fresh.open(saved)
        try:
            reopened = overlays.list_movable_objects(fresh.doc, 0)[0]
            assert close(reopened.rect, new_rect, 4.0), f"{kind} 保存重开后 Rect 丢失"
        finally:
            fresh.close()

    def test_resize_annot_highlight_and_ink_scale(self, workdir):
        """高亮（/QuadPoints）与手绘（/InkList）缩放：几何整体跟随新框并可再次缩放。

        说明：批注 ``/Rect`` 含外观 padding（高亮左右约 7pt、手绘四周约 9pt），
        ``_resize_annot`` 以 ``/Rect`` 为基准映射几何点会让实际 Rect 相对请求框有
        ≤6pt 的偏移（见 QA 报告“批注缩放精度”）；这里允许该误差，但要求方向 / 尺寸
        正确且对象仍可继续缩放。
        """
        path = os.path.join(workdir, "annot_hl_ink.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        annotations.add_highlight(page, [pymupdf.Rect(100, 400, 260, 430)], content="高亮")
        annotations.add_ink(page, [[(100, 500), (160, 520), (220, 510)]],
                            color=(0.85, 0.16, 0.16), width=3.0)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()

        doc = PdfDocument()
        doc.open(path)
        try:
            kinds = {o.kind for o in overlays.list_movable_objects(doc.doc, 0)}
            assert kinds == {"highlight", "ink"}
            for kind in ("highlight", "ink"):
                obj = [o for o in overlays.list_movable_objects(doc.doc, 0)
                       if o.kind == kind][0]
                old = tuple(float(v) for v in obj.rect)
                w, h = old[2] - old[0], old[3] - old[1]
                new_rect = (old[0] + 30, old[1] + 20,
                            old[0] + 30 + w + 40, old[1] + 20 + h + 20)
                with doc.edit() as d:
                    assert overlays.resize_object(d, obj, new_rect) is True, f"{kind} 缩放失败"
                after = [o for o in overlays.list_movable_objects(doc.doc, 0)
                         if o.kind == kind][0]
                assert after.source == overlays.SOURCE_ANNOT and after.ident == obj.ident
                assert close(after.rect, new_rect, 6.5), \
                    f"{kind} 缩放后 Rect 偏差过大：{after.rect} vs {new_rect}"
                assert after.rect[2] - after.rect[0] > w + 20, f"{kind} 宽度未随框变大"
                assert after.rect[3] - after.rect[1] > h + 5, f"{kind} 高度未随框变大"
                assert after.rect[0] > old[0] + 10 and after.rect[1] > old[1] + 5, \
                    f"{kind} 位置未随框移动"

                # 再次缩放：仍可识别 / 修改，且不会报错或丢失
                r2 = tuple(float(v) for v in after.rect)
                new2 = (r2[0], r2[1], r2[2] + 25, r2[3] + 15)
                with doc.edit() as d:
                    assert overlays.resize_object(d, after, new2) is True, \
                        f"{kind} 第二次缩放失败"
                third = [o for o in overlays.list_movable_objects(doc.doc, 0)
                         if o.kind == kind][0]
                assert close(third.rect, new2, 8.0), \
                    f"{kind} 第二次缩放后 Rect 偏差过大：{third.rect} vs {new2}"
                assert third.ident == obj.ident
        finally:
            doc.close()

    def test_resize_sticky_note_is_rejected_without_change(self, workdir):
        """便签（Text 批注）不支持缩放：返回 False，文档字节不变。"""
        path = os.path.join(workdir, "note.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        annotations.add_note(page, (300, 300), "便签内容")
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            assert obj.kind == "note"
            before = doc.to_bytes()
            with doc.edit() as d:
                assert overlays.resize_object(d, obj, (400.0, 400.0, 480.0, 460.0)) is False
            assert doc.to_bytes() == before, "便签缩放失败却改动了文档"
        finally:
            doc.close()

    def test_resize_rejects_original_source_object(self, workdir):
        """直接对“原有对象”调用 resize_object 返回 False（必须先 adopt）。"""
        doc = PdfDocument()
        doc.open(build_pdf(workdir))
        try:
            orig_text = [o for o in overlays.list_source_objects(doc.doc, 0)
                         if o.source == overlays.SOURCE_TEXT][0]
            before = doc.to_bytes()
            with doc.edit() as d:
                assert overlays.resize_object(d, orig_text, (100.0, 100.0, 200.0, 130.0)) is False
            assert doc.to_bytes() == before
        finally:
            doc.close()

    def test_resize_after_save_reopen_still_works(self, workdir):
        """缩放 → 保存 → 重开：对象仍带标记、可继续缩放且渲染正确。"""
        path = build_pdf(workdir, overlay_image=False, orig_text=False, orig_image=False,
                         shape=False, table=False, footer=False)
        out = os.path.join(workdir, "resized_saved.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            obj = [o for o in overlays.list_movable_objects(doc.doc, 0) if o.kind == "text"][0]
            with doc.edit() as d:
                assert overlays.resize_object(d, obj, (200.0, 500.0, 420.0, 570.0))
            doc.save(out)
        finally:
            doc.close()
        fresh = PdfDocument()
        fresh.open(out)
        try:
            again = [o for o in overlays.list_movable_objects(fresh.doc, 0) if o.kind == "text"][0]
            assert close(again.rect, (200.0, 500.0, 420.0, 570.0), 1.0)
            with fresh.edit() as d:
                assert overlays.resize_object(d, again, (210.0, 520.0, 470.0, 600.0))
            final = [o for o in overlays.list_movable_objects(fresh.doc, 0) if o.kind == "text"][0]
            assert close(final.rect, (210.0, 520.0, 470.0, 600.0), 1.0)
            assert ink_in(fresh.page(0), final.rect) > 200
        finally:
            fresh.close()

    def test_resize_on_rotated_page_maps_coordinates(self, workdir):
        """旋转页（90°）：按显示坐标缩放，渲染墨迹落在显示框内（坐标换算正确）。"""
        path = os.path.join(workdir, "rot90.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.set_rotation(90)
        box = (100.0, 400.0, 280.0, 460.0)
        before = overlays.content_xrefs(page)
        assert annotations.add_text_box(page, pymupdf.Rect(*box), TEXT,
                                        font_label="微软雅黑", fontsize=14)
        assert overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_TEXT, rect_base=box,
                                        label=f"文字：{TEXT}", text=TEXT, font_label="微软雅黑",
                                        fontsize=14, color="#1F2328", bold=False, italic=False,
                                        opacity=1.0)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()

        doc = PdfDocument()
        doc.open(path)
        try:
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            page = doc.page(0)
            assert int(page.rotation) == 90
            w, h = float(page.rect.width), float(page.rect.height)   # 显示坐标尺寸（已旋转）
            new_display = (w * 0.35, h * 0.55, w * 0.75, h * 0.68)
            assert ink_in(page, new_display) == 0
            with doc.edit() as d:
                assert overlays.resize_object(d, obj, new_display) is True
            page = doc.page(0)
            after = overlays.list_movable_objects(doc.doc, 0)[0]
            assert close(after.rect, new_display, 1.5), f"旋转页缩放后显示框不对：{after.rect}"
            assert ink_in(page, new_display) > 100, "旋转页缩放后新框内没有墨迹"
        finally:
            doc.close()

    def test_replace_overlay_text_keeps_identity_and_rejects_empty(self, workdir):
        """replace_overlay_text：改字保留 id / 样式；空文字 / 非文字对象返回 False 不改文档。"""
        doc = PdfDocument()
        doc.open(build_pdf(workdir, shape=False, table=False, footer=False, orig_text=False,
                           orig_image=True))
        try:
            objs = overlays.list_movable_objects(doc.doc, 0)
            text_obj = [o for o in objs if o.kind == "text"][0]
            image_obj = [o for o in objs if o.kind == "image"][0]
            before = doc.to_bytes()
            with doc.edit() as d:
                assert overlays.replace_overlay_text(d, text_obj, "  \n ") is False
                assert overlays.replace_overlay_text(d, image_obj, "新文字") is False
            assert doc.to_bytes() == before, "非法输入不应改动文档"

            with doc.edit() as d:
                assert overlays.replace_overlay_text(d, text_obj, "改后的文字XYZ") is True
            page = doc.page(0)
            again = [o for o in overlays.list_movable_objects(doc.doc, 0) if o.kind == "text"][0]
            assert again.ident == text_obj.ident, "改字后对象 id 变化"
            assert again.text == "改后的文字XYZ"
            assert again.font_label == text_obj.font_label and again.color == text_obj.color
            assert close(again.rect, text_obj.rect, 1.0), "改字不应移动对象"
            assert "改后的文字XYZ" in doc.page_text(0).replace("\n", "")
            assert TEXT not in doc.page_text(0).replace("\n", ""), "旧文字仍残留"
            assert ink_in(page, again.rect) > 100
        finally:
            doc.close()

    @pytest.mark.parametrize("target_kind", ["text", "shape"])
    def test_adopt_only_target_keeps_other_original_objects(self, workdir, target_kind):
        """只 adopt 目标对象：其它原有对象（文字 / 图形）保持原样。"""
        pdf = pymupdf.open(build_pdf(workdir, overlay_text=False, overlay_image=False))
        try:
            src = overlays.list_source_objects(pdf, 0)
            text = [o for o in src if o.source == overlays.SOURCE_TEXT][0]
            shape = [o for o in src if o.source == overlays.SOURCE_SHAPE][0]
            target = text if target_kind == "text" else shape
            before_source = {o.key for o in src}
            mapping = overlays.adopt_source_objects(pdf, [target])
            assert list(mapping.keys()) == [target.key]
            after_source = overlays.list_source_objects(pdf, 0)
            remaining_keys = {o.key for o in after_source}
            assert target.key not in remaining_keys, f"目标对象仍被列为原有对象：{target.key}"
            assert before_source - {target.key} <= remaining_keys, \
                f"非目标原有对象丢失：{before_source - {target.key} - remaining_keys}"
            if target_kind == "text":
                assert overlays.SOURCE_SHAPE in {o.source for o in after_source}, \
                    "非目标原有图形不应被转换"
                assert any(o.source == overlays.SOURCE_TEXT for o in after_source), \
                    "表格内其它原有文字不应被转换"
            else:
                assert overlays.SOURCE_TEXT in {o.source for o in after_source}, \
                    "非目标原有文字不应被转换"
                assert any(o.source == overlays.SOURCE_SHAPE for o in after_source), \
                    "其它原有图形不应被转换"
            converted = overlays.list_movable_objects(pdf, 0)[0]
            assert converted.source == overlays.SOURCE_OVERLAY
            assert close(converted.rect, target.rect, 0.5), "adopt 不应移动到别处"
        finally:
            pdf.close()


# ======================================================================
# 3.5 批注缩放精度：修复后以 /L、/QuadPoints、/InkList 实际点集为映射基准
#     （修复前以含外观 padding 的 /Rect 为基准：高亮 ±2.6pt、手绘 ±4.7pt）
# ======================================================================
class TestAnnotResizePrecision:
    @staticmethod
    def _build_one(path, kind):
        """生成只含一条批注的 PDF（rect/ellipse/line/arrow 用 add_shape，其余用专用接口）。"""
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        if kind == "highlight":
            annotations.add_highlight(page, [pymupdf.Rect(100, 400, 260, 430)], content="高亮")
        elif kind == "ink":
            annotations.add_ink(page, [[(100, 500), (160, 520), (220, 510)]],
                                color=(0.85, 0.16, 0.16), width=3.0)
        else:
            assert annotations.add_shape(page, kind, (100, 400), (240, 480),
                                         stroke=(1.0, 0.0, 0.0), width=2.0)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        return path

    @pytest.mark.parametrize("kind, tol", [
        ("rect", 1.5),          # set_rect 语义：/Rect 含 1pt 线宽 padding
        ("ellipse", 1.5),
        ("line", 0.3),
        ("arrow", 0.3),
        ("highlight", 0.3),
        ("ink", 0.3),
    ])
    def test_annot_rect_tracks_target_box(self, workdir, kind, tol):
        """批注放大 / 再缩小后 /Rect 紧贴请求框（放大、缩小、撤销均验证）。"""
        path = self._build_one(os.path.join(workdir, f"annot_prec_{kind}.pdf"), kind)
        doc = PdfDocument()
        doc.open(path)
        try:
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            # 箭头与直线同属 kind "line"（"直线/箭头"）
            assert obj.source == overlays.SOURCE_ANNOT
            assert obj.kind == ("line" if kind == "arrow" else kind)
            old = tuple(float(v) for v in obj.rect)
            w, h = old[2] - old[0], old[3] - old[1]
            grow = (old[0] + 30, old[1] + 20, old[0] + 30 + w + 40, old[1] + 20 + h + 20)
            with doc.edit() as d:
                assert overlays.resize_object(d, obj, grow) is True, f"{kind} 放大失败"
            after = overlays.list_movable_objects(doc.doc, 0)[0]
            assert after.ident == obj.ident and after.kind == obj.kind, "缩放后对象身份改变"
            delta = max(abs(float(x) - float(y)) for x, y in zip(after.rect, grow))
            assert close(after.rect, grow, tol), \
                f"{kind} 放大后 /Rect 偏差 {delta:.3f}pt（容差 {tol}）：{after.rect} vs {grow}"

            # 再缩小到 60%：padding 相对占比变大，最能暴露基准错误
            rw = after.rect[2] - after.rect[0]
            rh = after.rect[3] - after.rect[1]
            shrink = (after.rect[0] + 40, after.rect[1] + 25,
                      after.rect[0] + 40 + rw * 0.6, after.rect[1] + 25 + rh * 0.6)
            with doc.edit() as d:
                assert overlays.resize_object(d, after, shrink) is True, f"{kind} 缩小失败"
            third = overlays.list_movable_objects(doc.doc, 0)[0]
            assert third.ident == obj.ident
            delta2 = max(abs(float(x) - float(y)) for x, y in zip(third.rect, shrink))
            assert close(third.rect, shrink, max(tol, 0.5)), \
                f"{kind} 缩小后 /Rect 偏差 {delta2:.3f}pt：{third.rect} vs {shrink}"

            # 连续两次撤销回到原始框
            assert doc.undo() is True and doc.undo() is True
            undone = overlays.list_movable_objects(doc.doc, 0)[0]
            assert close(undone.rect, old, 1.0), f"{kind} 撤销后未回到原框：{undone.rect} vs {old}"
        finally:
            doc.close()

    def test_annot_precision_on_rotated_page_and_reopen(self, workdir):
        """旋转页（90°）：批注缩放后显示坐标 /Rect 紧贴目标框，保存重开仍保持。"""
        path = os.path.join(workdir, "annot_rot90.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.set_rotation(90)
        annotations.add_highlight(page, [pymupdf.Rect(100, 400, 260, 430)], content="旋转高亮")
        annotations.add_shape(page, "rect", (100, 500), (240, 560),
                              stroke=(1.0, 0.0, 0.0), width=2.0)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()

        out = os.path.join(workdir, "annot_rot90_saved.pdf")
        targets = {}
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            assert int(page.rotation) == 90
            disp_w, disp_h = float(page.rect.width), float(page.rect.height)
            objs = {o.kind: o for o in overlays.list_movable_objects(doc.doc, 0)}
            assert set(objs) == {"highlight", "rect"}
            for kind, tol in (("highlight", 0.3), ("rect", 1.5)):
                obj = objs[kind]
                old = tuple(float(v) for v in obj.rect)
                w, h = old[2] - old[0], old[3] - old[1]
                target = (old[0] + 15, old[1] + 12,
                          old[0] + 15 + w + 30, old[1] + 12 + h + 18)
                assert 0 < target[0] and target[2] < disp_w and target[3] < disp_h, \
                    f"测试目标框超出旋转页显示范围：{target}"
                with doc.edit() as d:
                    assert overlays.resize_object(d, obj, target) is True, f"旋转页 {kind} 缩放失败"
                after = {o.kind: o for o in overlays.list_movable_objects(doc.doc, 0)}[kind]
                assert close(after.rect, target, tol), \
                    f"旋转页 {kind} 缩放后显示框偏差：{after.rect} vs {target}"
                targets[kind] = target
            doc.save(out)
        finally:
            doc.close()

        fresh = PdfDocument()
        fresh.open(out)
        try:
            page = fresh.page(0)
            assert int(page.rotation) == 90, "保存重开后页面旋转丢失"
            again = {o.kind: o for o in overlays.list_movable_objects(fresh.doc, 0)}
            for kind, tol in (("highlight", 0.3), ("rect", 1.5)):
                assert close(again[kind].rect, targets[kind], tol + 0.5), \
                    f"旋转页 {kind} 保存重开后显示框偏差：{again[kind].rect} vs {targets[kind]}"
                assert ink_in(page, targets[kind]) > 20, f"旋转页 {kind} 保存重开后目标框内没有墨迹"
        finally:
            fresh.close()

    def test_degenerate_axis_annot_maps_to_target_center_line(self, workdir):
        """退化轴批注（水平零高 / 垂直零宽直线）：映射到目标框中心线，不漂移不崩。"""
        path = os.path.join(workdir, "annot_degenerate.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        assert annotations.add_shape(page, "line", (100, 400), (240, 400),
                                     stroke=(1.0, 0.0, 0.0), width=2.0)   # 水平：内容零高
        assert annotations.add_shape(page, "line", (300, 500), (300, 580),
                                     stroke=(0.0, 0.0, 1.0), width=2.0)   # 垂直：内容零宽
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()

        doc = PdfDocument()
        doc.open(path)
        try:
            objs = overlays.list_movable_objects(doc.doc, 0)
            assert len(objs) == 2
            horizontal = [o for o in objs if o.rect[2] - o.rect[0] > o.rect[3] - o.rect[1]][0]
            vertical = [o for o in objs if o.rect[3] - o.rect[1] > o.rect[2] - o.rect[0]][0]
            before_bytes = doc.to_bytes()
            with doc.edit() as d:
                assert overlays.resize_object(d, horizontal, (150.0, 500.0, 330.0, 540.0)) is True
                assert overlays.resize_object(d, vertical, (200.0, 600.0, 280.0, 640.0)) is True
            by_ident = {o.ident: o for o in overlays.list_movable_objects(doc.doc, 0)}
            h_new = by_ident[horizontal.ident].rect
            v_new = by_ident[vertical.ident].rect
            # 水平线：X 拉满目标 [150, 330]，Y 落在目标垂直中心 520（零高保持，不缩成 0 高崩溃）
            assert close((h_new[0], h_new[2]), (150.0, 330.0), 1.5), \
                f"水平直线 X 未对齐目标：{h_new}"
            assert abs((h_new[1] + h_new[3]) / 2.0 - 520.0) <= 1.5, \
                f"水平直线未落在目标垂直中心 520：{h_new}"
            assert 0.5 <= h_new[3] - h_new[1] <= 8.0, f"水平直线厚度异常：{h_new}"
            # 垂直线：Y 拉满目标 [600, 640]，X 落在目标水平中心 240
            assert close((v_new[1], v_new[3]), (600.0, 640.0), 1.5), \
                f"垂直直线 Y 未对齐目标：{v_new}"
            assert abs((v_new[0] + v_new[2]) / 2.0 - 240.0) <= 1.5, \
                f"垂直直线未落在目标水平中心 240：{v_new}"
            assert 0.5 <= v_new[2] - v_new[0] <= 8.0, f"垂直直线厚度异常：{v_new}"
            # 渲染正常且文档可撤销回原始字节
            assert ink_in(doc.page(0), (140, 490, 340, 550)) > 30, "水平直线未渲染到新位置"
            assert ink_in(doc.page(0), (190, 590, 290, 650)) > 30, "垂直直线未渲染到新位置"
            assert doc.to_bytes() != before_bytes
            assert doc.undo() is True
            assert doc.to_bytes() == before_bytes, "退化轴批注缩放撤销后字节不等价"
        finally:
            doc.close()


# ======================================================================
# 4. 需求 2：GUI 悬停 / 光标 / 拖动缩放（真实鼠标事件）
# ======================================================================
class TestResizeGuiInteraction:
    def test_no_selection_no_orange_frame(self, qapp, window, hooks, workdir):
        """未选中任何对象时画布上没有橙色框与手柄。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        canvas = window._page_view.canvas()
        assert canvas.selection_marks() == []
        img = canvas.grab().toImage()
        orange = 0
        for y in range(0, img.height(), 4):
            for x in range(0, img.width(), 4):
                c = img.pixelColor(x, y)
                if c.red() > 220 and 110 < c.green() < 170 and c.blue() < 60:
                    orange += 1
        assert orange == 0, f"未选中时画布出现 {orange} 个橙色像素"

    def test_selection_draws_orange_border_and_four_handles(self, qapp, window, hooks, workdir):
        """选中后：橙色边框 + 四角手柄（每个角附近都能找到橙色像素）。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        canvas = window._page_view.canvas()
        assert len(canvas.selection_marks()) == 1
        assert canvas.selection_keys() == [obj.key]
        rect = tuple(float(v) for v in obj.rect)
        img = canvas.grab().toImage()
        dpr = img.width() / max(1, canvas.width())
        for corner in ("nw", "ne", "se", "sw"):
            cx_pt, cy_pt = corner_of(rect, corner)
            widget_pt = canvas_point(window, 0, cx_pt, cy_pt)
            cx, cy = widget_pt.x() * dpr, widget_pt.y() * dpr
            found = False
            for dx in range(-12, 13):
                for dy in range(-12, 13):
                    x, y = int(round(cx + dx)), int(round(cy + dy))
                    if 0 <= x < img.width() and 0 <= y < img.height():
                        c = img.pixelColor(x, y)
                        if c.red() > 220 and 110 < c.green() < 170 and c.blue() < 60:
                            found = True
                            break
                if found:
                    break
            assert found, f"{corner} 角手柄未画出橙色像素（widget={widget_pt.x()},{widget_pt.y()}）"

    @pytest.mark.parametrize("corner,expected", [
        ("nw", Qt.SizeFDiagCursor), ("se", Qt.SizeFDiagCursor),
        ("ne", Qt.SizeBDiagCursor), ("sw", Qt.SizeBDiagCursor),
    ])
    def test_hover_handle_sets_diagonal_cursor_and_state(self, qapp, window, hooks, workdir,
                                                         corner, expected):
        """悬停四角手柄：对应方向的对角缩放光标 + hover 状态指向该手柄。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        canvas = window._page_view.canvas()
        cx, cy = corner_of(obj.rect, corner)
        hover(canvas, canvas_point(window, 0, cx, cy))
        state = canvas.hover_state()
        assert state["kind"] == "handle" and state["corner"] == corner, state
        assert state["key"] == obj.key
        assert canvas.cursor().shape() == expected, \
            f"{corner} 光标应为 {expected}，实际 {canvas.cursor().shape()}"
        assert window.document.is_dirty is False and window.document.undo_depth == 0

    def test_hover_object_interior_vs_blank_cursors(self, qapp, window, hooks, workdir):
        """悬停在对象内部 → SizeAllCursor；空白处 → ArrowCursor。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        canvas = window._page_view.canvas()
        hover(canvas, canvas_point(window, 0, 180, 450))
        assert canvas.cursor().shape() == Qt.SizeAllCursor
        assert canvas.hover_state()["kind"] == "object"
        hover(canvas, canvas_point(window, 0, 520, 520))
        assert canvas.cursor().shape() == Qt.ArrowCursor
        assert canvas.hover_state()["kind"] == "none"

    def test_hover_handle_priority_over_object_body(self, qapp, window, hooks, workdir):
        """角手柄与对象内部重叠时手柄优先（光标不会变成移动箭头）。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        canvas = window._page_view.canvas()
        x0, y0, x1, y1 = (float(v) for v in obj.rect)
        hover(canvas, canvas_point(window, 0, x1, y1))
        assert canvas.hover_state()["kind"] == "handle"
        assert canvas.cursor().shape() == Qt.SizeFDiagCursor
        hover(canvas, canvas_point(window, 0, x1 - 2, y1 - 2))   # 仍在手柄容差内（贴角）
        assert canvas.hover_state()["kind"] == "handle"
        hover(canvas, canvas_point(window, 0, (x0 + x1) / 2, (y0 + y1) / 2))
        assert canvas.hover_state()["kind"] == "object"
        assert canvas.cursor().shape() == Qt.SizeAllCursor

    def test_press_on_handle_without_move_does_not_resize_or_undo(self, qapp, window, hooks,
                                                                  workdir):
        """按下手柄但不移动：不缩放、不产生撤销、不置脏。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        before = tuple(float(v) for v in obj.rect)
        canvas = window._page_view.canvas()
        x1, y1 = corner_of(obj.rect, "se")
        point = canvas_point(window, 0, x1, y1)
        press_point(canvas, point)
        move_point(canvas, QPoint(point.x() + 1, point.y() + 1))   # 小于 SELECT_MIN_STEP
        release_point(canvas, QPoint(point.x() + 1, point.y() + 1))
        settle(qapp)
        assert window.document.undo_depth == 0 and window.document.is_dirty is False
        assert close(window._selected_objects[0].rect, before, 0.01)

    def test_drag_se_handle_updates_marks_live_and_anchors_nw(self, qapp, window, hooks, workdir):
        """分步拖动右下角手柄：中途 selection_marks 实时变化，左上角固定，松手一步撤销。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        before = tuple(float(v) for v in obj.rect)
        canvas = window._page_view.canvas()
        start = canvas_point(window, 0, before[2], before[3])
        press_point(canvas, start)
        seen = []
        for step in range(1, 6):
            move_point(canvas, canvas_point(window, 0, before[2] + 10 * step,
                                            before[3] + 6 * step))
            seen.append(marks_of(window)[0][1])
        release_point(canvas, canvas_point(window, 0, before[2] + 50, before[3] + 30))
        settle(qapp)

        widths = [m[2] - m[0] for m in seen]
        heights = [m[3] - m[1] for m in seen]
        assert all(b > a for a, b in zip(widths, widths[1:])), f"拖动中框宽度未实时变大：{widths}"
        assert all(b > a for a, b in zip(heights, heights[1:])), f"拖动中框高度未实时变大：{heights}"
        for mark in seen:
            assert mark[0] == pytest.approx(before[0], abs=0.6), f"左上角锚点漂移：{mark}"
            assert mark[1] == pytest.approx(before[1], abs=0.6), f"左上角锚点漂移：{mark}"
        assert window.document.undo_depth == 1, "一次缩放手势只应产生一步撤销"
        final = window._selected_objects[0].rect
        assert close(final, (before[0], before[1], before[2] + 50, before[3] + 30), 1.8)

    def test_drag_nw_handle_keeps_se_anchor(self, qapp, window, hooks, workdir):
        """拖左上角手柄：右下角固定不动。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        before = tuple(float(v) for v in obj.rect)
        drag_corner(window, obj.rect, "nw", -20, -15, steps=4)
        settle(qapp)
        after = window._selected_objects[0].rect
        assert after[2] == pytest.approx(before[2], abs=1.0), "右下角锚点动了"
        assert after[3] == pytest.approx(before[3], abs=1.0), "右下角锚点动了"
        assert after[0] == pytest.approx(before[0] - 20, abs=1.8)
        assert after[1] == pytest.approx(before[1] - 15, abs=1.8)

    def test_drag_corner_undo_and_redo_restore_pixels(self, qapp, window, hooks, workdir):
        """缩放 → 撤销 → 重做：页面渲染像素真正往返还原。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        region = (50, 390, 340, 530)
        start_pix = clip_bytes(window.document.doc, region)
        # 拖左上角（右下方固定）→ 文字整体向左上重排，像素必然变化
        drag_corner(window, obj.rect, "nw", -30, -20, steps=4)
        settle(qapp)
        scaled_pix = clip_bytes(window.document.doc, region)
        assert differs(start_pix, scaled_pix) > 50, "缩放没有改变渲染"
        assert window.document.undo_depth == 1

        window.act_undo.trigger()
        qapp.processEvents()
        assert differs(clip_bytes(window.document.doc, region), start_pix) == 0, \
            "撤销后渲染未还原"
        window.act_redo.trigger()
        qapp.processEvents()
        assert differs(clip_bytes(window.document.doc, region), scaled_pix) == 0, \
            "重做后渲染未还原缩放结果"
        assert window.document.undo_depth == 1

    def test_multiselect_each_object_has_own_marks_and_resize_only_target(
            self, qapp, window, hooks, workdir):
        """多选：每个对象各自有框与手柄；拖角只缩放被拖对象，其它对象不变，选区保持。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        click_canvas(window, 0, 150, 340, Qt.ShiftModifier)     # 加选图片
        settle(qapp)
        assert len(window._selected_objects) == 2
        assert len(marks_of(window)) == 2, "多选时每个对象都应有自己的选中框"
        assert len(window._page_view.canvas().selection_keys()) == 2

        target = [o for o in window._selected_objects if o.kind == overlays.OVERLAY_TEXT][0]
        other = [o for o in window._selected_objects if o.kind == overlays.OVERLAY_IMAGE][0]
        other_before = tuple(float(v) for v in other.rect)
        target_before = tuple(float(v) for v in target.rect)
        drag_corner(window, target.rect, "se", 40, 25, steps=4)
        settle(qapp)

        assert len(window._selected_objects) == 2, "缩放后选区丢失对象"
        now = {o.kind: o for o in window._selected_objects}
        assert close(tuple(now["text"].rect),
                     (target_before[0], target_before[1],
                      target_before[2] + 40, target_before[3] + 25), 2.0), \
            f"被拖对象没有缩放：{now['text'].rect}"
        assert close(tuple(now["image"].rect), other_before, 0.1), \
            f"未被拖的对象被连带缩放：{now['image'].rect}"
        assert window.document.undo_depth == 1, "多选缩放应只占一步撤销"

    def test_drag_inside_moves_whole_group(self, qapp, window, hooks, workdir):
        """多选后拖对象内部：整组移动（不是缩放），一步撤销。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        click_canvas(window, 0, 150, 340, Qt.ShiftModifier)
        settle(qapp)
        before = {o.kind: tuple(float(v) for v in o.rect) for o in window._selected_objects}
        drag_canvas(window, 0, 180, 450, 220, 490, steps=5)
        settle(qapp)
        after = {o.kind: tuple(float(v) for v in o.rect) for o in window._selected_objects}
        for kind, rect in before.items():
            assert after[kind][0] == pytest.approx(rect[0] + 40, abs=2.0), f"{kind} 未整组移动"
            assert after[kind][1] == pytest.approx(rect[1] + 40, abs=2.0), f"{kind} 未整组移动"
            assert after[kind][2] - after[kind][0] == pytest.approx(rect[2] - rect[0], abs=1.5), \
                "整组移动不应改变尺寸"
        assert window.document.undo_depth == 1

    def test_esc_during_resize_restores_bytes_and_marks(self, qapp, window, hooks, workdir):
        """缩放到一半按 Esc：对象恢复原尺寸、字节还原、不产生撤销步、选区仍在。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        before = tuple(float(v) for v in obj.rect)
        bytes_before = window.document.to_bytes()
        canvas = window._page_view.canvas()
        press_point(canvas, canvas_point(window, 0, before[2], before[3]))
        for step in (1, 2, 3):
            move_point(canvas, canvas_point(window, 0, before[2] + 20 * step,
                                            before[3] + 15 * step))
        assert marks_of(window)[0][1][2] > before[2] + 20, "拖动过程中框应有变化"
        key_click(canvas, Qt.Key_Escape)
        settle(qapp)
        release_point(canvas, canvas_point(window, 0, before[2] + 60, before[3] + 45))
        settle(qapp)
        assert window.document.to_bytes() == bytes_before, "Esc 取消后字节未还原"
        assert window.document.undo_depth == 0, "Esc 取消不应产生撤销步"
        assert len(window._selected_objects) == 1
        assert close(window._selected_objects[0].rect, before, 0.2), "对象未回到原尺寸"
        assert close(marks_of(window)[0][1], before, 0.3)

    def test_drag_back_to_start_does_not_commit(self, qapp, window, hooks, workdir):
        """拖角出去再拖回起始尺寸：不占撤销步、不置脏。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        before = tuple(float(v) for v in obj.rect)
        canvas = window._page_view.canvas()
        press_point(canvas, canvas_point(window, 0, before[2], before[3]))
        move_point(canvas, canvas_point(window, 0, before[2] + 30, before[3] + 20))
        assert marks_of(window)[0][1][2] > before[2] + 10
        move_point(canvas, canvas_point(window, 0, before[2], before[3]))
        release_point(canvas, canvas_point(window, 0, before[2], before[3]))
        settle(qapp)
        assert window.document.undo_depth == 0, "拖回起始尺寸不应产生撤销步"
        assert window.document.is_dirty is False, "拖回起始尺寸不应置脏"
        assert close(window._selected_objects[0].rect, before, 0.3)

    def test_image_resize_keeps_aspect_by_default_and_free_with_shift(self, qapp, window, hooks,
                                                                      workdir):
        """图片默认等比缩放（Shift 解除等比）。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 340)
        settle(qapp)
        before = tuple(float(v) for v in window._selected_objects[0].rect)
        w0, h0 = before[2] - before[0], before[3] - before[1]
        drag_corner(window, before, "se", 120, 10, steps=4)
        settle(qapp)
        after = tuple(float(v) for v in window._selected_objects[0].rect)
        w1, h1 = after[2] - after[0], after[3] - after[1]
        assert w1 / h1 == pytest.approx(w0 / h0, rel=0.04), \
            f"图片默认应等比缩放：{w0}x{h0} -> {w1}x{h1}"
        assert w1 > w0 + 60, "图片宽度应随拖动变大"

        window.act_undo.trigger()
        qapp.processEvents()
        before2 = tuple(float(v) for v in window._selected_objects[0].rect)
        assert close(before2, before, 0.5)
        drag_corner(window, before2, "se", 120, 10, steps=4, shift=True)
        settle(qapp)
        after2 = tuple(float(v) for v in window._selected_objects[0].rect)
        w2, h2 = after2[2] - after2[0], after2[3] - after2[1]
        assert w2 > w0 * 1.2 and h2 == pytest.approx(h0 + 10, abs=3.0), \
            f"Shift 应解除等比（自由缩放）：{w2}x{h2}"

    def test_nonimage_default_free_and_shift_keeps_aspect(self, qapp, window, hooks, workdir):
        """非图片对象（文字）默认自由缩放，Shift 等比。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        before = tuple(float(v) for v in window._selected_objects[0].rect)
        w0, h0 = before[2] - before[0], before[3] - before[1]
        drag_corner(window, before, "se", 120, 10, steps=4)
        settle(qapp)
        after = tuple(float(v) for v in window._selected_objects[0].rect)
        assert (after[2] - after[0]) > w0 * 1.2, "文字默认应可自由拉伸宽度"
        assert (after[3] - after[1]) == pytest.approx(h0 + 10, abs=3.0), \
            "文字默认自由缩放：高度应随拖动变化"

        window.act_undo.trigger()
        qapp.processEvents()
        before2 = tuple(float(v) for v in window._selected_objects[0].rect)
        assert close(before2, before, 0.5)
        drag_corner(window, before2, "se", 120, 10, steps=4, shift=True)
        settle(qapp)
        after2 = tuple(float(v) for v in window._selected_objects[0].rect)
        w2, h2 = after2[2] - after2[0], after2[3] - after2[1]
        assert w2 / h2 == pytest.approx(w0 / h0, rel=0.06), f"Shift 应等比：{w2}x{h2}"

    def test_gui_resize_respects_bounds_and_min_size(self, qapp, window, hooks, workdir):
        """拖角到页面外 / 拖过对角：结果仍在页面内、不翻转、不小于最小尺寸。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        before = tuple(float(v) for v in obj.rect)

        # 1) 拖到页面右下方之外 → 钳制在页面内
        drag_corner(window, before, "se", 400, 400, steps=5)
        settle(qapp)
        after = tuple(float(v) for v in window._selected_objects[0].rect)
        assert after[2] <= 595.5 and after[3] <= 842.5, f"缩放越出页面：{after}"
        assert after[2] > before[2] + 100, "应确实变大了"

        # 2) 再从右下角往左上拖过头（拖过对角）→ 不翻转 + 最小尺寸
        drag_corner(window, after, "se", -520, -60, steps=5)
        settle(qapp)
        final = tuple(float(v) for v in window._selected_objects[0].rect)
        assert final[2] > final[0] and final[3] > final[1], f"缩放翻转了框：{final}"
        assert final[2] - final[0] >= 10 - 0.6, f"文字对象应保持最小宽度 10pt：{final}"
        assert final[2] - final[0] <= 10 + 1.5, f"拖过对角应被钳制到最小宽度：{final}"

    def test_switch_tool_during_resize_aborts_without_artifact(self, qapp, window, hooks, workdir):
        """缩放过程中切换工具：手势中止、不产生撤销步、状态机干净。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        before = tuple(float(v) for v in obj.rect)
        canvas = window._page_view.canvas()
        press_point(canvas, canvas_point(window, 0, before[2], before[3]))
        for step in (1, 2):
            move_point(canvas, canvas_point(window, 0, before[2] + 15 * step,
                                            before[3] + 10 * step))
        window._set_tool("text")
        qapp.processEvents()
        release_point(canvas, canvas_point(window, 0, before[2] + 40, before[3] + 30))
        settle(qapp)
        assert window._live_resize_active is False, "切换工具后 live resize 未复位"
        assert canvas._resize_press_canvas is None, "切换工具后画布缩放手势状态残留"
        assert window.document.undo_depth == 0, "切换工具中止缩放不应产生撤销步"
        assert window.document.is_dirty is False
        select_tool(window, qapp)
        settle(qapp)
        text_objs = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                     if o.kind == "text"]
        assert close(text_objs[0].rect, before, 0.3), "中止后对象未恢复原尺寸"

    def test_double_click_overlay_text_replaces_without_moving(self, qapp, window, hooks,
                                                              workdir):
        """双击 overlay 文字：弹改字对话框，改完文字替换、位置不变、一步撤销。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "新文字XYZ"}
        before = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                  if o.kind == "text"][0]
        rect_before = tuple(float(v) for v in before.rect)
        pixels_before = clip_bytes(window.document.doc, rect_before)

        canvas = window._page_view.canvas()
        QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier,
                          canvas_point(window, 0, (rect_before[0] + rect_before[2]) / 2,
                                       (rect_before[1] + rect_before[3]) / 2))
        settle(qapp)

        assert hooks.edit_text_calls, "双击 overlay 文字应弹出改字对话框"
        assert hooks.edit_text_calls[-1]["old_text"] == TEXT, "对话框初值应为对象原文"
        after = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                 if o.kind == "text"][0]
        assert after.text == "新文字XYZ", f"改字后文本不对：{after.text}"
        assert close(after.rect, rect_before, 0.5), "改字不应移动对象"
        assert window.document.undo_depth == 1, "改字只应产生一步撤销"
        assert "新文字XYZ" in window.document.page_text(0).replace("\n", "")
        assert differs(pixels_before, clip_bytes(window.document.doc, rect_before)) > 50, \
            "改字后渲染没有变化"

    def test_double_click_image_and_shape_do_not_open_dialog(self, qapp, window, hooks, workdir):
        """双击图片 / 原有图形不弹改字对话框，也不移动对象。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        hooks.edit_text_calls.clear()
        before = window.document.to_bytes()
        canvas = window._page_view.canvas()
        for x, y in ((150, 340), (130, 630), (460, 650)):
            QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier,
                              canvas_point(window, 0, x, y))
            settle(qapp)
        assert hooks.edit_text_calls == [], f"不该弹窗：{hooks.edit_text_calls}"
        assert window.document.to_bytes() == before, "双击非文字对象不应改文档"

    def test_double_click_original_text_still_edits(self, qapp, window, hooks, workdir):
        """双击原有文字行仍正常进入改字流程（未被新逻辑破坏）。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "改过的原有文字"}
        canvas = window._page_view.canvas()
        QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier,
                          canvas_point(window, 0, 90, 114))
        settle(qapp)
        assert hooks.edit_text_calls, "双击原有文字应弹出改字对话框"
        assert "改过的原有文字" in window.document.page_text(0).replace("\n", "")
        assert window.document.undo_depth == 1

    def test_drag_does_not_trigger_double_click_edit(self, qapp, window, hooks, workdir):
        """在文字上拖动（移动）不会误触发改字对话框。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        hooks.edit_text_calls.clear()
        before = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                  if o.kind == "text"][0]
        drag_canvas(window, 0, 180, 450, 220, 480, steps=5)
        settle(qapp)
        assert hooks.edit_text_calls == [], "拖动不应弹出改字对话框"
        after = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                 if o.kind == "text"][0]
        assert after.rect[0] == pytest.approx(before.rect[0] + 40, abs=2.0)
        assert window.document.undo_depth == 1

    def test_drag_shows_snap_guides_and_clears_on_release(self, qapp, window, hooks, workdir):
        """拖动中吸附参考线下发到画布（对齐其它对象中心 x=150），松手后清空。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 180, 450)
        settle(qapp)
        obj = window._selected_objects[0]
        before = tuple(float(v) for v in obj.rect)
        canvas = window._page_view.canvas()
        press_point(canvas, canvas_point(window, 0, 180, 450))
        # 拖动 -30 → 文字中心 x=150 与图片中心 x=150 对齐（吸附阈值内）
        move_point(canvas, canvas_point(window, 0, 155, 450))
        move_point(canvas, canvas_point(window, 0, 151, 450))
        settle(qapp)
        guides = list(canvas._snap_guides)
        assert guides, "拖到与其它对象对齐的位置时应出现吸附参考线"
        assert any(abs(pos - 150.0) < 0.6 for _page, _ori, pos in guides), \
            f"吸附参考线位置不对：{guides}"
        release_point(canvas, canvas_point(window, 0, 151, 450))
        settle(qapp)
        assert canvas._snap_guides == [], "松手后吸附参考线未清空"
        assert window.document.undo_depth == 1
        after = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                 if o.kind == "text"][0]
        assert after.rect[0] == pytest.approx(60.0, abs=1.0), \
            f"吸附后左边缘应落在 60（中心 150）：{after.rect}"
        assert before[0] == pytest.approx(90.0, abs=0.5)


# ======================================================================
# 5. 需求 2：斜体修复（位置正确 + 旧包装兼容）
# ======================================================================
class TestItalicFix:
    def test_italic_text_low_on_page_does_not_shift(self, workdir):
        """页面下方（y 大）的斜体文字不得整体右移（旧实现按整页剪切会把文字推出框）。"""
        path = os.path.join(workdir, "italic.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        box = (90.0, 700.0, 330.0, 760.0)
        before = overlays.content_xrefs(page)
        assert annotations.add_text_box(page, pymupdf.Rect(*box), TEXT, font_label="微软雅黑",
                                        fontsize=16)
        assert overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_TEXT, rect_base=box,
                                        label=f"文字：{TEXT}", text=TEXT, font_label="微软雅黑",
                                        fontsize=16, color="#1F2328", bold=False, italic=False,
                                        opacity=1.0)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()

        doc = PdfDocument()
        doc.open(path)
        try:
            obj = [o for o in overlays.list_movable_objects(doc.doc, 0) if o.kind == "text"][0]
            assert ink_in(doc.page(0), box) > 200

            with doc.edit() as d:
                assert overlays.set_object_text_style(d, obj, italic=True) is True

            page = doc.page(0)
            assert ink_in(page, box) > 200, "斜体后原框内应有文字（旧 bug 会把文字平移出框）"
            assert ink_in(page, (box[2] + 6, box[1], box[2] + 140, box[3])) == 0, \
                "斜体文字被整体平移出包围盒（疑似仍是整页剪切）"
            # 墨迹水平范围必须在框内
            pix = page.get_pixmap(clip=pymupdf.Rect(box[0], box[1], box[2] + 140, box[3]),
                                  dpi=72, alpha=False)
            xs = []
            for y in range(pix.height):
                for x in range(pix.width):
                    if pix.pixel(x, y)[0] < 190:
                        xs.append(x)
            assert xs, "斜体文字没有渲染出来"
            assert min(xs) >= -4 and max(xs) <= (box[2] - box[0]) + 10, \
                f"斜体墨迹越出包围盒：{min(xs)}..{max(xs)} vs 0..{box[2] - box[0]}"
            assert TEXT in doc.page_text(0).replace("\n", "")
            props = overlays.get_object_properties(
                doc.doc, overlays.list_movable_objects(doc.doc, 0)[0])
            assert props.get("italic") in (True, None) or props.get("italic")
        finally:
            doc.close()

    def test_legacy_italic_wrapper_is_still_readable(self, workdir):
        """旧版斜体包装（整页剪切 ``q 1 0 0.25 1 0 0 cm``）仍能被剥除并正常移动。"""
        path = os.path.join(workdir, "legacy_italic.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        box = (90.0, 300.0, 300.0, 350.0)
        before = overlays.content_xrefs(page)
        assert annotations.add_text_box(page, pymupdf.Rect(*box), TEXT, font_label="微软雅黑",
                                        fontsize=14)
        assert overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_TEXT, rect_base=box,
                                        label=f"文字：{TEXT}", text=TEXT, font_label="微软雅黑",
                                        fontsize=14, color="#1F2328", bold=False, italic=True,
                                        opacity=1.0)
        obj = overlays.list_movable_objects(pdf, 0)[0]
        data = pdf.xref_stream(int(obj.xref))
        info, body = overlays.split_stream(data)
        assert body.strip(), "写入的文字流为空"
        raw = overlays._marker_bytes(info)
        # 模拟旧版（v1.5.0 前）整页剪切斜体包装：q 1 0 0.25 1 0 0 cm + 正文 + Q
        legacy = overlays._LEGACY_ITALIC_HEAD + body + overlays._ITALIC_TAIL
        assert legacy != body
        pdf.update_stream(int(obj.xref), raw + legacy)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()

        doc = PdfDocument()
        doc.open(path)
        try:
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            state = overlays._overlay_state(doc.doc, obj)
            assert state is not None
            _info, core, _dx, _dy, _hidden, _opacity, italic = state
            assert italic is True, "旧版斜体包装未被识别"
            assert not core.startswith(overlays._LEGACY_ITALIC_HEAD), "旧版包装未被剥除"
            with doc.edit() as d:
                assert overlays.move_objects(d, [obj], 40.0, 20.0) == 1
            moved = overlays.list_movable_objects(doc.doc, 0)[0]
            assert moved.rect[0] == pytest.approx(box[0] + 40, abs=0.6)
            assert TEXT in doc.page_text(0).replace("\n", ""), "旧文件移动后文字丢失"
        finally:
            doc.close()

    def test_italic_survives_resize_and_save(self, workdir):
        """斜体文字缩放后仍是斜体且位置正确（新斜体标记与缩放兼容）。"""
        path = os.path.join(workdir, "italic_resize.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        box = (90.0, 600.0, 330.0, 660.0)
        before = overlays.content_xrefs(page)
        assert annotations.add_text_box(page, pymupdf.Rect(*box), TEXT, font_label="微软雅黑",
                                        fontsize=16)
        assert overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_TEXT, rect_base=box,
                                        label=f"文字：{TEXT}", text=TEXT, font_label="微软雅黑",
                                        fontsize=16, color="#1F2328", bold=False, italic=True,
                                        opacity=1.0)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            obj = overlays.list_movable_objects(doc.doc, 0)[0]
            new_rect = (150.0, 420.0, 450.0, 500.0)
            with doc.edit() as d:
                assert overlays.resize_object(d, obj, new_rect) is True
            page = doc.page(0)
            after = overlays.list_movable_objects(doc.doc, 0)[0]
            assert after.rect[0] == pytest.approx(new_rect[0], abs=1.0)
            assert ink_in(page, new_rect) > 200
            assert ink_in(page, (new_rect[2] + 6, new_rect[1],
                                 new_rect[2] + 140, new_rect[3])) == 0, \
                "斜体缩放后文字被推出框"
            info, _ = overlays.split_stream(doc.doc.xref_stream(int(after.xref)))
            assert info.get("italic") is True
        finally:
            doc.close()


# ======================================================================
# 6. 需求 3：原有图形（矩形 / 表格 / 线条）可被框选
# ======================================================================
class TestOriginalShapesCore:
    def test_sample_zh_three_groups_with_expected_bboxes(self, workdir):
        """样例第 1 页：3 组原有图形（顶部色块 / 表格 / 页脚线），重复扫描稳定。"""
        path = copy_sample(workdir, "sample_shapes.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            shapes = source_shapes(doc.doc, 0)
            assert len(shapes) == 3, f"样例页应有 3 组原有图形：{[(s.label, s.rect) for s in shapes]}"
            labels = [s.label for s in shapes]
            assert any("表格" in label for label in labels), labels
            assert any(label.endswith("线条") for label in labels), labels
            boxes = sorted(tuple(round(float(v), 1) for v in s.rect) for s in shapes)
            assert boxes[0][1] == pytest.approx(0.0, abs=1.0), f"顶部色块缺失：{boxes}"
            assert boxes[2][1] == pytest.approx(780.0, abs=1.0), f"页脚线缺失：{boxes}"
            footer = [s for s in shapes if s.rect[1] > 700][0]
            assert footer.rect[3] - footer.rect[1] <= 0.01, "页脚线应是零高退化矩形"
            # 重复扫描：顺序 / ident / rect 稳定
            again = source_shapes(doc.doc, 0)
            assert [s.ident for s in again] == [s.ident for s in shapes]
            assert [tuple(s.rect) for s in again] == [tuple(s.rect) for s in shapes]
        finally:
            doc.close()

    def test_custom_page_groups_isolated_and_merged(self, workdir):
        """自建页面：远距离矩形各自成组；表格（外框 + 内部线）合并为一组；零高线单独成组。"""
        path = os.path.join(workdir, "groups.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 100, 160, 160), color=(0.8, 0.1, 0.1), width=1.2)
        page.draw_rect(pymupdf.Rect(300, 100, 400, 160), color=(0.1, 0.1, 0.8), width=1.2)
        page.draw_rect(pymupdf.Rect(60, 300, 400, 420), color=(0.1, 0.1, 0.1), width=1.0)
        page.draw_line((60, 360), (400, 360), color=(0.1, 0.1, 0.1), width=0.8)
        page.draw_line((230, 300), (230, 420), color=(0.1, 0.1, 0.1), width=0.8)
        page.draw_line((60, 700), (300, 700), color=(0.1, 0.1, 0.1), width=0.8)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()

        doc = PdfDocument()
        doc.open(path)
        try:
            shapes = source_shapes(doc.doc, 0)
            assert len(shapes) == 4, f"应得到 4 组原有图形：{[(s.label, s.rect) for s in shapes]}"
            assert sum("表格" in s.label for s in shapes) == 1, \
                f"表格应合并为一组：{[s.label for s in shapes]}"
            footer = [s for s in shapes if abs(s.rect[1] - 700.0) < 1.0]
            assert len(footer) == 1 and footer[0].label.endswith("线条")
            assert all(s.source == overlays.SOURCE_SHAPE and s.kind == overlays.OVERLAY_SHAPE
                       for s in shapes)
            # 未分组的两个矩形各自独立（宽度 100）
            singles = [s for s in shapes if abs(s.rect[1] - 100.0) < 1.0]
            assert len(singles) == 2 and all(abs((s.rect[2] - s.rect[0]) - 100.0) < 1.0
                                            for s in singles), \
                f"相距 140pt 的两个矩形不应合并：{[s.rect for s in singles]}"
            again = source_shapes(doc.doc, 0)
            assert [s.ident for s in again] == [s.ident for s in shapes], "扫描 ident 不稳定"
        finally:
            doc.close()

    def test_adjacent_shapes_within_tolerance_merge_but_distant_stay_separate(self, workdir):
        """容差（1pt）内容差线合并；6pt 间距的仍分组。"""
        path = os.path.join(workdir, "adjacent.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 100, 200, 200), color=(0, 0, 0), width=1.0)
        page.draw_rect(pymupdf.Rect(200.4, 100, 300, 200), color=(0, 0, 0), width=1.0)
        page.draw_rect(pymupdf.Rect(60, 400, 200, 500), color=(0, 0, 0), width=1.0)
        page.draw_rect(pymupdf.Rect(206, 400, 300, 500), color=(0, 0, 0), width=1.0)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            shapes = source_shapes(doc.doc, 0)
            assert len(shapes) == 3, f"应得到 3 组：{[tuple(s.rect) for s in shapes]}"
            merged = [s for s in shapes if s.rect[1] < 250]
            assert len(merged) == 1 and merged[0].rect[2] == pytest.approx(300, abs=1.0), \
                f"接触的两个矩形应合并：{[tuple(s.rect) for s in merged]}"
            split = [s for s in shapes if s.rect[1] > 250]
            assert len(split) == 2, "相距 6pt 的两个矩形不应合并"
        finally:
            doc.close()

    def test_annotation_appearance_is_not_listed_as_original_shape(self, workdir):
        """批注外观（高亮 / 矩形批注 / 手绘）不能被当成原有图形列出。"""
        path = os.path.join(workdir, "annot_shapes.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.insert_text((60, 120), "高亮下的文字", fontname="china-s", fontsize=12)
        annotations.add_highlight(page, [pymupdf.Rect(55, 105, 200, 128)], content="")
        annotations.add_shape(page, "rect", (60, 300), (240, 380), stroke=(1.0, 0.0, 0.0), width=3.0)
        annotations.add_ink(page, [[(300, 300), (360, 340), (420, 310)]],
                            color=(0.0, 0.0, 1.0), width=3.0)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            listed = source_shapes(doc.doc, 0)
            assert listed == [], f"批注外观不应被列为原有图形：{[s.label for s in listed]}"
            movable = overlays.list_movable_objects(doc.doc, 0)
            assert {o.kind for o in movable} == {"highlight", "rect", "ink"}
        finally:
            doc.close()

    def test_overlay_covered_group_is_excluded(self, workdir):
        """被 overlay 对象覆盖 ≥60% 的图形组不再重复列为原有图形。"""
        path = os.path.join(workdir, "covered.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 100, 300, 200), color=(0, 0, 0), width=1.0)
        page.draw_rect(pymupdf.Rect(60, 500, 300, 600), color=(0, 0, 0), width=1.0)
        make_image_box(page, (70, 108, 290, 194))
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            shapes = source_shapes(doc.doc, 0)
            assert len(shapes) == 1, f"被 overlay 覆盖的组应被排除：{[tuple(s.rect) for s in shapes]}"
            assert shapes[0].rect[1] == pytest.approx(500.0, abs=1.0)
        finally:
            doc.close()

    def test_hit_priority_overlay_then_text_then_shape(self, workdir):
        """命中优先级：overlay > 原有文字 > 原有图形；图形内取面积最小。"""
        doc = PdfDocument()
        doc.open(build_pdf(workdir))
        try:
            objects = overlays.list_selectable_objects(doc.doc, 0)
            overlay_hit = overlays.hit_test(objects, (180.0, 450.0))
            assert overlay_hit is not None and overlay_hit.source == overlays.SOURCE_OVERLAY, \
                f"overlay 应优先命中：{overlay_hit}"
            text_hit = overlays.hit_test(objects, (250.0, 637.0))
            assert text_hit is not None and text_hit.source == overlays.SOURCE_TEXT, \
                f"表格内文字应优先于表格图形：{text_hit}"
            # v2.0.0：表格单元格内部空白不再命中整组表格（只在线条笔画上命中）
            blank_cell = overlays.hit_test(objects, (460.0, 690.0))
            assert blank_cell is None, f"表格空白格不应命中表格图形：{blank_cell}"
            # 点表格线条仍命中整组表格图形
            shape_hit = overlays.hit_test(objects, (460.0, 650.0))
            assert shape_hit is not None and shape_hit.source == overlays.SOURCE_SHAPE, \
                f"表格线条处应命中表格图形：{shape_hit}"
            assert "表格" in shape_hit.label
            blank = overlays.hit_test(objects, (540.0, 250.0))
            assert blank is None, f"空白处不应命中对象：{blank}"
        finally:
            doc.close()

    def test_full_page_selection_includes_text_image_and_shape(self, workdir):
        """整页框选：原有文字 + 原有图片 + 原有图形 + overlay 全部在结果里。"""
        doc = PdfDocument()
        doc.open(build_pdf(workdir))
        try:
            objects = overlays.list_selectable_objects(doc.doc, 0)
            hits = overlays.objects_in_rect(objects, (0.0, 0.0, 595.0, 842.0))
            sources = {o.source for o in hits}
            assert {overlays.SOURCE_TEXT, overlays.SOURCE_IMAGE, overlays.SOURCE_SHAPE,
                    overlays.SOURCE_OVERLAY} <= sources, f"整页框选漏了对象类型：{sources}"
            shapes = [o for o in hits if o.source == overlays.SOURCE_SHAPE]
            assert len(shapes) == 3, f"应有 3 组图形（矩形 / 表格 / 页脚线）：{len(shapes)}"
        finally:
            doc.close()

    def test_delete_shape_group_keeps_text_and_image(self, workdir):
        """删除表格图形组：只有图形被移除，表内文字 / 图片 / 其它图形保留；撤销还原字节。"""
        doc = PdfDocument()
        doc.open(build_pdf(workdir))
        try:
            table = [s for s in source_shapes(doc.doc, 0) if "表格" in s.label][0]
            before = doc.to_bytes()
            before_text = doc.page_text(0)
            before_images = len(doc.page(0).get_image_info(xrefs=True))
            box = tuple(float(v) for v in table.rect)
            border = (box[0] - 1, box[1] - 1, box[2] + 1, box[1] + 6)
            assert soft_ink(doc.page(0), border) > 20

            with doc.edit() as d:
                assert overlays.delete_objects(d, [table]) == 1
            page = doc.page(0)
            assert soft_ink(page, border) == 0, "表格上边框仍残留"
            assert "表内文字" in doc.page_text(0), "删除表格图形时误删了表内文字"
            assert TEXT in doc.page_text(0), "删除表格图形时误删了 overlay 文字"
            assert len(page.get_image_info(xrefs=True)) == before_images, "误删了图片"
            remaining = source_shapes(doc.doc, 0)
            assert len(remaining) == 2, f"其它原有图形应保留：{[s.label for s in remaining]}"
            assert doc.page_text(0) == before_text

            doc.undo()
            assert doc.to_bytes() == before
            assert soft_ink(doc.page(0), border) > 20, "撤销后表格边框未恢复"
        finally:
            doc.close()

    def test_move_shape_group_removes_old_pixels_and_keeps_text(self, workdir):
        """移动原有矩形图形：旧位置清空、新位置出现、文字 / 图片 / 其它图形不动。"""
        doc = PdfDocument()
        doc.open(build_pdf(workdir))
        try:
            rect_shape = [s for s in source_shapes(doc.doc, 0) if "矩形" in s.label][0]
            old = tuple(float(v) for v in rect_shape.rect)
            assert soft_ink(doc.page(0), old) > 100
            text_before = doc.page_text(0)
            image_count = len(doc.page(0).get_image_info(xrefs=True))

            with doc.edit() as d:
                assert overlays.move_objects(d, [rect_shape], 0.0, 90.0) == 1
            moved = [o for o in overlays.list_movable_objects(doc.doc, 0)
                     if o.kind == overlays.OVERLAY_SHAPE]
            assert len(moved) == 1
            new = tuple(float(v) for v in moved[0].rect)
            assert new[1] == pytest.approx(old[1] + 90, abs=1.0)
            page = doc.page(0)
            assert soft_ink(page, old) == 0, "旧位置仍有图形残留"
            assert soft_ink(page, new) > 100, "新位置没有图形"
            assert doc.page_text(0) == text_before, "移动图形时改动了文字"
            assert len(page.get_image_info(xrefs=True)) == image_count
        finally:
            doc.close()

    def test_adopt_shapes_batch_is_fast_and_pixel_stable(self, workdir):
        """整页批量 adopt 原有图形：像素不变、耗时有界、可一步撤销。"""
        doc = PdfDocument()
        doc.open(copy_sample(workdir, "sample_shape_bench.pdf"))
        try:
            shapes = source_shapes(doc.doc, 0)
            assert len(shapes) == 3
            before_pix = clip_bytes(doc.doc, (0, 0, 595, 500), dpi=72)
            before = doc.to_bytes()
            start = time.perf_counter()
            with doc.edit() as d:
                mapping = overlays.adopt_source_objects(d, shapes)
            cost = time.perf_counter() - start
            assert len(mapping) == 3
            assert cost < 2.0, f"adopt 3 组原有图形过慢：{cost:.3f}s"
            after_pix = clip_bytes(doc.doc, (0, 0, 595, 500), dpi=72)
            assert differs(before_pix, after_pix, threshold=24) == 0, \
                "adopt 后画面发生变化（详见 test_fill_only_shape_redraw_gains_no_stroke）"
            assert source_shapes(doc.doc, 0) == [], "adopt 后不应再有原有图形对象"
            overlay_shapes = [o for o in overlays.list_movable_objects(doc.doc, 0)
                              if o.kind == overlays.OVERLAY_SHAPE]
            assert len(overlay_shapes) == 3
            doc.undo()
            assert doc.to_bytes() == before
        finally:
            doc.close()

    @pytest.mark.parametrize("action", ["adopt", "move"])
    def test_fill_only_shape_redraw_gains_no_stroke(self, workdir, action):
        """仅填充（无描边）的原有图形在 adopt / 移动重绘后不得多出黑色描边。

        ``_draw_shape_drawings`` 对 ``color is None`` 的 drawing 没有显式传
        ``color=None``，PyMuPDF ``Shape.finish`` 的默认描边（黑色 1pt）会把它画成
        ``fs``；sample_zh 顶部色块（type=f）即受影响。
        """
        path = os.path.join(workdir, f"fill_only_{action}.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 100, 300, 180), color=None, fill=(1.0, 0.36, 0.22))
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            original = doc.page(0).get_drawings()[0]
            assert original["type"] == "f" and original.get("color") is None
            shape = source_shapes(doc.doc, 0)[0]
            with doc.edit() as d:
                if action == "adopt":
                    overlays.adopt_source_objects(d, [shape])
                else:
                    assert overlays.move_objects(d, [shape], 0.0, 60.0) == 1
            drawing = doc.page(0).get_drawings()[0]
            assert drawing["type"] == "f", \
                f"仅填充图形被重绘成带描边（{action}）：type={drawing['type']} " \
                f"color={drawing.get('color')} width={drawing.get('width')}"
            assert drawing.get("color") is None, \
                f"仅填充图形被加了描边颜色（{action}）：{drawing.get('color')}"
        finally:
            doc.close()

    @pytest.mark.parametrize("action", ["adopt", "move", "resize"])
    def test_all_three_drawing_types_preserved_through_redraw(self, workdir, action):
        """f（仅填充）/ s（仅描边）/ fs（填充+描边）重绘后类型与填充描边属性保持不变。"""
        path = os.path.join(workdir, f"types_{action}.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 100, 200, 160), color=None, fill=(1.0, 0.36, 0.22))
        page.draw_rect(pymupdf.Rect(60, 200, 200, 260), color=(0.8, 0.1, 0.1), width=1.5)
        page.draw_rect(pymupdf.Rect(60, 300, 200, 360), color=(0.1, 0.1, 0.1),
                       fill=(0.9, 0.9, 0.9), width=1.2)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            shapes = source_shapes(doc.doc, 0)
            assert len(shapes) == 3
            with doc.edit() as d:
                if action == "adopt":
                    assert len(overlays.adopt_source_objects(d, shapes)) == 3
                elif action == "move":
                    assert overlays.move_objects(d, shapes, 0.0, 15.0) == 3
                else:
                    mapping = overlays.adopt_source_objects(d, shapes)
                    first = mapping[shapes[0].key]
                    r = tuple(float(v) for v in first.rect)
                    assert overlays.resize_object(
                        d, first, (r[0], r[1], r[2] + 30.0, r[3] + 20.0))
            drawings = [dr for dr in doc.page(0).get_drawings() if (dr.get("items") or [])]
            assert len(drawings) == 3, \
                f"{action} 后图形数量变化：{[(dr['type'], tuple(dr['rect'])) for dr in drawings]}"
            assert sorted(dr["type"] for dr in drawings) == ["f", "fs", "s"], \
                f"{action} 后图形类型变化：{sorted(dr['type'] for dr in drawings)}"
            for dr in drawings:
                if dr["type"] == "f":
                    assert dr.get("fill") is not None and dr.get("color") is None, \
                        f"仅填充图形被加描边（{action}）：{dr.get('color')}"
                elif dr["type"] == "s":
                    assert dr.get("fill") is None and dr.get("color") is not None, \
                        f"仅描边图形被加填充（{action}）：{dr.get('fill')}"
                else:
                    assert dr.get("fill") is not None and dr.get("color") is not None
        finally:
            doc.close()

    def test_sample_zh_adopt_keeps_title_visible_and_survives_reopen(self, workdir):
        """样例页整页 adopt：背景色块重绘流回到文字下方（白标题仍可见）、像素逐点一致、重开仍一致。"""
        doc = PdfDocument()
        doc.open(copy_sample(workdir, "sample_layering.pdf"))
        out = os.path.join(workdir, "sample_layering_saved.pdf")
        try:
            region = (0, 0, 595, 842)
            head = (0, 0, 595, 64)
            before = clip_bytes(doc.doc, region, dpi=72)
            before_head = clip_bytes(doc.doc, head, dpi=72)
            white_before = white_count(doc.doc, head, dpi=72)
            assert white_before >= 200, "样例顶部色块内应有白色标题文字"
            shapes = source_shapes(doc.doc, 0)
            assert len(shapes) == 3
            with doc.edit() as d:
                assert len(overlays.adopt_source_objects(d, shapes)) == 3
            assert differs(clip_bytes(doc.doc, region, dpi=72), before, threshold=24) == 0, \
                "adopt 后整页像素变化（描边或层级错误）"
            assert clip_bytes(doc.doc, head, dpi=72) == before_head, \
                "顶部色块区域像素变化（白色标题被盖住或色块被加描边）"
            assert white_count(doc.doc, head, dpi=72) == white_before, \
                "顶部白色标题文字像素数变化"
            doc.save(out)
        finally:
            doc.close()

        fresh = PdfDocument()
        fresh.open(out)
        try:
            assert differs(clip_bytes(fresh.doc, region, dpi=72), before, threshold=24) == 0, \
                "保存重开后层级 / 像素发生变化"
            assert clip_bytes(fresh.doc, head, dpi=72) == before_head
            overlay_shapes = [o for o in overlays.list_movable_objects(fresh.doc, 0)
                              if o.kind == overlays.OVERLAY_SHAPE]
            assert len(overlay_shapes) == 3
        finally:
            fresh.close()

    def test_move_shape_is_drawn_on_top_of_original_text(self, workdir):
        """移动原有图形后重绘流追加末尾：图形显示在原有文字上方（文字数据不变、图层可覆盖）。"""
        path = os.path.join(workdir, "move_top.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 100, 200, 160), color=(0.8, 0.1, 0.1),
                       fill=(0.95, 0.85, 0.85), width=1.5)
        page.insert_text((80, 210), "下层文字XYZ", fontname="china-s", fontsize=14,
                         color=(0.1, 0.1, 0.1))
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            text_box = (75, 195, 210, 220)
            assert dark_text_pixels(doc.page(0), text_box) > 300, "初始应有深色文字像素"
            shape = source_shapes(doc.doc, 0)[0]
            with doc.edit() as d:
                assert overlays.move_objects(d, [shape], 0.0, 90.0) == 1
            page = doc.page(0)
            assert "下层文字XYZ" in doc.page_text(0), "移动图形时文字数据被改坏"
            # 图形（浅粉填充 + 红描边）盖住深色文字：近黑像素应为 0（红描边不计入）
            assert dark_text_pixels(page, text_box) == 0, \
                "移动后的图形没有显示在原有文字上方（层级错误）"
            moved = [o for o in overlays.list_movable_objects(doc.doc, 0)
                     if o.kind == overlays.OVERLAY_SHAPE][0]
            assert close(tuple(float(v) for v in moved.rect), (60.0, 190.0, 200.0, 250.0), 1.0)
        finally:
            doc.close()

    def test_align_two_original_shapes_keeps_each_group_intact(self, workdir):
        """多选两个原有图形做对齐（垂直居中使二者重叠）：各自只移动一次，不得重复/合并。"""
        path = os.path.join(workdir, "align_shapes.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 100, 200, 160), color=(0.8, 0.1, 0.1), width=1.2)
        page.draw_rect(pymupdf.Rect(120, 180, 260, 240), color=(0.1, 0.1, 0.8), width=1.2)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            shapes = source_shapes(doc.doc, 0)
            assert len(shapes) == 2
            with doc.edit() as d:
                moved = overlays.align_objects(d, shapes, "center_v")
            assert moved == 2, f"两个图形都应移动：{moved}"
            expected = [(60.0, 140.0, 200.0, 200.0), (120.0, 140.0, 260.0, 200.0)]
            drawings = [dr for dr in doc.page(0).get_drawings() if (dr.get("items") or [])]
            boxes = sorted(tuple(round(float(v), 1) for v in dr["rect"]) for dr in drawings)
            assert len(boxes) == 2, f"对齐后图形被重复绘制 / 丢失：{boxes}"
            assert boxes == expected, f"对齐后图形位置不对：{boxes}"
            movables = [o for o in overlays.list_movable_objects(doc.doc, 0)
                        if o.kind == overlays.OVERLAY_SHAPE]
            got = sorted(tuple(round(float(v), 1) for v in o.rect) for o in movables)
            assert got == expected, f"对齐后对象包围盒不正确（疑似被合并）：{got}"
        finally:
            doc.close()

    def test_move_multiple_original_shapes_landing_adjacent_keeps_both(self, workdir):
        """一次 move_objects 移动两个相贴前的原有图形：不得重复绘制或把两组并成一组。"""
        path = os.path.join(workdir, "move_adjacent.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 100, 200, 160), color=(0.8, 0.1, 0.1), width=1.2)
        page.draw_rect(pymupdf.Rect(60, 200, 200, 260), color=(0.1, 0.1, 0.8), width=1.2)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            shapes = source_shapes(doc.doc, 0)
            assert len(shapes) == 2
            with doc.edit() as d:
                assert overlays.move_objects(d, shapes, 0.0, 40.0) == 2
            expected = [(60.0, 140.0, 200.0, 200.0), (60.0, 240.0, 200.0, 300.0)]
            drawings = [dr for dr in doc.page(0).get_drawings() if (dr.get("items") or [])]
            boxes = sorted(tuple(round(float(v), 1) for v in dr["rect"]) for dr in drawings)
            assert len(boxes) == 2, f"移动后出现重复 / 多余图形：{boxes}"
            assert boxes == expected, f"移动后图形位置不对：{boxes}"
            movables = [o for o in overlays.list_movable_objects(doc.doc, 0)
                        if o.kind == overlays.OVERLAY_SHAPE]
            got = sorted(tuple(round(float(v), 1) for v in o.rect) for o in movables)
            assert got == expected, f"移动后对象包围盒不对（疑似被合并）：{got}"
        finally:
            doc.close()

    def test_redaction_margin_does_not_damage_neighbour_group(self, workdir):
        """两组图形间距很小（1.5pt，处于分组容差之外）：操作一组不影响另一组。"""
        path = os.path.join(workdir, "close_groups.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 100, 200, 200), color=(0.8, 0.1, 0.1), width=1.5)
        page.draw_rect(pymupdf.Rect(201.5, 100, 340, 200), color=(0.1, 0.1, 0.8), width=1.5)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            shapes = source_shapes(doc.doc, 0)
            assert len(shapes) == 2, f"1.5pt 间距应分成 2 组：{len(shapes)}"
            left = [s for s in shapes if s.rect[0] < 150][0]
            right = [s for s in shapes if s.rect[0] > 150][0]
            right_rect = tuple(float(v) for v in right.rect)
            right_pix = clip_bytes(doc.doc, right_rect, dpi=144)
            with doc.edit() as d:
                assert overlays.delete_objects(d, [left]) == 1
            page = doc.page(0)
            assert soft_ink(page, tuple(float(v) for v in left.rect)) == 0, "被删组仍有残留"
            after_pix = clip_bytes(doc.doc, right_rect, dpi=144)
            assert differs(right_pix, after_pix) <= 5, "相邻组被连带删除 / 破坏"
        finally:
            doc.close()

    def test_redaction_detach_failure_raises_and_transaction_rolls_back(self, workdir,
                                                                        monkeypatch):
        """``protect_marked_streams`` 摘流失败：异常上抛，事务回滚，文档 / 渲染 / 撤销步不变。"""
        doc = PdfDocument()
        doc.open(build_pdf(workdir))
        try:
            shape = [s for s in source_shapes(doc.doc, 0) if "矩形" in s.label][0]
            box = tuple(float(v) for v in shape.rect)
            before_bytes = doc.to_bytes()
            before_pix = clip_bytes(doc.doc, box, dpi=144)
            depth_before = doc.undo_depth

            def boom(*_args, **_kwargs):
                raise RuntimeError("模拟摘流失败")

            monkeypatch.setattr(pdfres, "detach_marked_streams", boom)
            with pytest.raises(RuntimeError, match="摘流失败"):
                with doc.edit() as d:
                    overlays.delete_objects(d, [shape])

            assert doc.undo_depth == depth_before, "失败后不应留下撤销步"
            assert doc.is_dirty is False, "失败后不应置脏"
            assert doc.to_bytes() == before_bytes, "失败后文档字节未回滚"
            assert differs(clip_bytes(doc.doc, box, dpi=144), before_pix) == 0, \
                "失败后渲染被破坏"
            assert any("矩形" in s.label for s in source_shapes(doc.doc, 0)), \
                "失败后原图形对象丢失"
        finally:
            doc.close()

    def test_redaction_reattach_failure_raises_and_transaction_rolls_back(self, workdir,
                                                                         monkeypatch):
        """``protect_marked_streams`` 挂回流失败：抛 RuntimeError 让事务回滚，不留下缺流残页。"""
        doc = PdfDocument()
        doc.open(build_pdf(workdir))
        try:
            shape = [s for s in source_shapes(doc.doc, 0) if "表格" in s.label][0]
            box = tuple(float(v) for v in shape.rect)
            before_bytes = doc.to_bytes()
            before_pix = clip_bytes(doc.doc, (0, 0, 595, 500), dpi=72)
            depth_before = doc.undo_depth

            def boom(*_args, **_kwargs):
                raise RuntimeError("模拟挂回车流失败")

            monkeypatch.setattr(pdfres, "reattach_streams", boom)
            with pytest.raises(RuntimeError, match="挂回"):
                with doc.edit() as d:
                    overlays.delete_objects(d, [shape])

            assert doc.undo_depth == depth_before, "失败后不应留下撤销步"
            assert doc.is_dirty is False, "失败后不应置脏"
            assert doc.to_bytes() == before_bytes, "失败后文档字节未回滚"
            assert differs(clip_bytes(doc.doc, (0, 0, 595, 500), dpi=72), before_pix) == 0, \
                "失败后渲染被破坏"
            assert any("表格" in s.label for s in source_shapes(doc.doc, 0)), \
                "失败后表格图形对象丢失"
        finally:
            doc.close()

    def test_thick_stroke_shape_is_fully_removed(self, workdir):
        """粗描边（4~5pt）图形被删除后不残留描边像素。"""
        path = os.path.join(workdir, "thick.pdf")
        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(100, 300, 300, 420), color=(0.0, 0.0, 0.0), width=4.0)
        page.draw_line((100, 600), (300, 600), color=(0.0, 0.0, 0.0), width=5.0)
        pdf.save(path, garbage=3, deflate=True)
        pdf.close()
        doc = PdfDocument()
        doc.open(path)
        try:
            shapes = source_shapes(doc.doc, 0)
            assert len(shapes) == 2
            for shape in shapes:
                box = tuple(float(v) for v in shape.rect)
                padded = (box[0] - 6, box[1] - 6, box[2] + 6, box[3] + 6)
                assert soft_ink(doc.page(0), padded) > 100
                with doc.edit() as d:
                    assert overlays.delete_objects(d, [shape]) == 1
                assert soft_ink(doc.page(0), padded) == 0, \
                    f"粗描边图形删除后有残留（bbox={box}）"
        finally:
            doc.close()


class TestOriginalShapesGui:
    def test_click_table_text_selects_text_and_blank_cell_selects_shape(self, qapp, window, hooks,
                                                                       workdir):
        """点表格内文字选中文字行；点表格空白格不选中任何对象；点表格线条选中表格图形组。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 256, 637)      # “表内文字”
        settle(qapp)
        assert len(window._selected_objects) == 1
        first = window._selected_objects[0]
        assert first.source == overlays.SOURCE_TEXT and "表内文字" in first.text, \
            f"表格内文字应优先选中文字：{first.source} {first.label}"

        # v2.0.0（需求4）：表格空白处不选中 / 不拖动整个表格，光标恢复普通箭头
        click_canvas(window, 0, 460, 690)      # 表格右下空白格
        settle(qapp)
        assert window._selected_objects == [], \
            f"表格空白格不应选中整组表格：{window._selected_objects}"
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtCore import QPointF, QEvent
        canvas = window._page_view.canvas()
        pos = canvas_point(window, 0, 460, 690)
        hover = QMouseEvent(
            QEvent.MouseMove, QPointF(pos), QPointF(canvas.mapToGlobal(pos)),
            Qt.NoButton, Qt.NoButton, Qt.NoModifier,
        )
        QApplication.sendEvent(canvas, hover)
        qapp.processEvents()
        assert canvas.cursor().shape() == Qt.ArrowCursor, "表格空白处悬停应显示普通箭头光标"

        click_canvas(window, 0, 460, 650)      # 表格横线
        settle(qapp)
        assert len(window._selected_objects) == 1
        second = window._selected_objects[0]
        assert second.source == overlays.SOURCE_SHAPE and "表格" in second.label, \
            f"表格线条处应选中表格图形：{second.source} {second.label}"
        assert "原有图形" in window._status_label.text()

    def test_full_page_marquee_and_shift_add_in_gui(self, qapp, window, hooks, workdir):
        """整页框选（真实鼠标）：文字 / 图片 / 图形全部选中；Shift + 空白框保持选区。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        drag_canvas(window, 0, 8, 8, 588, 836, steps=4)
        settle(qapp)
        sources = {o.source for o in window._selected_objects}
        assert {overlays.SOURCE_TEXT, overlays.SOURCE_IMAGE, overlays.SOURCE_SHAPE} <= sources, \
            f"整页框选未覆盖全部原有内容类型：{sources}"
        shapes = [o for o in window._selected_objects if o.source == overlays.SOURCE_SHAPE]
        assert len(shapes) == 3, f"应有 3 组图形被框选：{len(shapes)}"
        count = len(window._selected_objects)
        assert len(marks_of(window)) == count, "框选后选中框数量应等于对象数"

        drag_canvas(window, 0, 500, 760, 590, 790, steps=3, modifier=Qt.ShiftModifier)
        settle(qapp)
        assert len(window._selected_objects) == count, "Shift + 空白框不应清空选区"

    def test_delete_table_shape_via_gui_and_undo(self, qapp, window, hooks, workdir):
        """GUI 选中表格图形后 Delete：图形消失、文字保留、一步撤销。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        before_bytes = window.document.to_bytes()
        click_canvas(window, 0, 460, 650)
        settle(qapp)
        assert window._selected_objects[0].source == overlays.SOURCE_SHAPE
        key_click(window._page_view.canvas(), Qt.Key_Delete)
        settle(qapp)
        assert window.document.undo_depth == 1
        assert "表内文字" in window.document.page_text(0)
        assert soft_ink(window.document.page(0), (239, 599, 481, 606)) == 0
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.to_bytes() == before_bytes

    def test_drag_original_shape_via_gui_and_save_reopen(self, qapp, window, hooks, workdir):
        """GUI 拖动原有矩形图形 → overlay 图形；保存重开后仍可选中 / 移动。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 130, 630)      # 原有矩形
        settle(qapp)
        assert window._selected_objects[0].source == overlays.SOURCE_SHAPE
        before = tuple(float(v) for v in window._selected_objects[0].rect)
        drag_canvas(window, 0, 130, 630, 130, 690, steps=5)
        settle(qapp)
        assert window.document.undo_depth == 1
        moved = window._selected_objects[0]
        assert moved.source == overlays.SOURCE_OVERLAY and moved.kind == overlays.OVERLAY_SHAPE
        assert moved.rect[1] == pytest.approx(before[1] + 60, abs=2.0)

        out = os.path.join(workdir, "shape_moved_saved.pdf")
        window.document.save(out)
        fresh = PdfDocument()
        fresh.open(out)
        try:
            shapes = [o for o in overlays.list_movable_objects(fresh.doc, 0)
                      if o.kind == overlays.OVERLAY_SHAPE]
            assert len(shapes) == 1
            assert close(shapes[0].rect, moved.rect, 1.0)
        finally:
            fresh.close()

    def test_drag_original_shape_out_and_back_cancels_without_undo(self, qapp, window, hooks,
                                                                   workdir):
        """原有图形拖出去再拖回起点：视为“位置未改变”（不占撤销步、不置脏、字节还原、选区回到原有图形）。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 130, 630)      # 原有矩形
        settle(qapp)
        assert window._selected_objects[0].source == overlays.SOURCE_SHAPE
        before_bytes = window.document.to_bytes()
        before_pix = bytes(window.document.render_page(0, 1.0).samples)
        assert window.document.undo_depth == 0

        canvas = window._page_view.canvas()
        start = canvas_point(window, 0, 130, 630)
        out = canvas_point(window, 0, 130, 690)
        press_point(canvas, start)
        for step in (1, 2, 3):
            move_point(canvas, QPoint(start.x() + (out.x() - start.x()) * step // 3,
                                      start.y() + (out.y() - start.y()) * step // 3))
        qapp.processEvents()
        # 中途确实移动过（转换 + 位移都发生了）
        assert window.document.undo_depth == 0, "拖动过程中还不应产生撤销步"
        assert window._selected_objects[0].source == overlays.SOURCE_OVERLAY, \
            "原有图形拖动时应临时转为 overlay 图形"
        for step in (2, 1, 0):
            move_point(canvas, QPoint(start.x() + (out.x() - start.x()) * step // 3,
                                      start.y() + (out.y() - start.y()) * step // 3))
        release_point(canvas, start)
        settle(qapp)

        assert window.document.undo_depth == 0, "拖回起点不应产生撤销步"
        assert window.document.is_dirty is False, "拖回起点不应置脏"
        assert window.document.to_bytes() == before_bytes, "拖回起点后文档字节未还原"
        assert differs(bytes(window.document.render_page(0, 1.0).samples), before_pix) == 0, \
            "拖回起点后渲染发生变化"
        selected = window._selected_objects
        assert len(selected) == 1 and selected[0].source == overlays.SOURCE_SHAPE, \
            f"拖回起点后选区应回到原有图形：{[o.source for o in selected]}"
        leftover = [o for o in overlays.list_movable_objects(window.document.doc, 0)
                    if o.kind == overlays.OVERLAY_SHAPE]
        assert leftover == [], f"拖回起点后仍残留 overlay 图形：{leftover}"

        # 之后再正常拖动一次：仍只占一步撤销，位置正确
        drag_canvas(window, 0, 130, 630, 130, 680, steps=5)
        settle(qapp)
        assert window.document.undo_depth == 1, "正常拖动应只占一步撤销"
        moved = window._selected_objects[0]
        assert moved.source == overlays.SOURCE_OVERLAY and moved.kind == overlays.OVERLAY_SHAPE
        assert moved.rect[1] == pytest.approx(600.0 + 50.0, abs=2.0)
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.to_bytes() == before_bytes

    def test_full_page_marquee_and_group_drag_single_undo(self, qapp, window, hooks, workdir):
        """整页框选后一次拖动：所有对象整组移动、只占一步撤销、撤销字节还原。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        drag_canvas(window, 0, 8, 8, 588, 836, steps=4)
        settle(qapp)
        count = len(window._selected_objects)
        assert count >= 6, f"整页框选对象数过少：{count}"
        before_bytes = window.document.to_bytes()
        depth = window.document.undo_depth
        drag_canvas(window, 0, 180, 450, 200, 470, steps=6)
        settle(qapp)
        assert window.document.undo_depth == depth + 1, "整组拖动只应产生一步撤销"
        assert len(window._selected_objects) == count, "整组拖动后选区对象数变化"
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.to_bytes() == before_bytes

    def test_gui_resize_original_shape_adopts_only_target(self, qapp, window, hooks, workdir):
        """多选（原有文字 + 原有图形）后拖图形角手柄：只转换 / 缩放图形，文字仍是原有对象。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 90, 114)                     # 原有文字
        settle(qapp)
        click_canvas(window, 0, 130, 630, Qt.ShiftModifier)  # 加选原有矩形图形
        settle(qapp)
        assert len(window._selected_objects) == 2
        shape = [o for o in window._selected_objects if o.source == overlays.SOURCE_SHAPE][0]
        text = [o for o in window._selected_objects if o.source == overlays.SOURCE_TEXT][0]
        text_rect = tuple(float(v) for v in text.rect)
        shape_rect = tuple(float(v) for v in shape.rect)
        before_bytes = window.document.to_bytes()

        drag_corner(window, shape_rect, "se", 60, 40, steps=5)
        settle(qapp)
        assert window.document.undo_depth == 1, "拖角缩放应只占一步撤销"
        sources = {o.source for o in window._selected_objects}
        assert overlays.SOURCE_TEXT in sources, "未被缩放的文字不应被转换"
        overlay_shapes = [o for o in window._selected_objects
                          if o.source == overlays.SOURCE_OVERLAY and o.kind == overlays.OVERLAY_SHAPE]
        assert len(overlay_shapes) == 1, f"图形应转换为 overlay 图形：{sources}"
        assert close(tuple(overlay_shapes[0].rect),
                     (shape_rect[0], shape_rect[1], shape_rect[2] + 60, shape_rect[3] + 40), 2.5)
        still_text = [o for o in window._selected_objects if o.source == overlays.SOURCE_TEXT][0]
        assert close(tuple(still_text.rect), text_rect, 0.1), "未被缩放的对象位置被改变"

        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.to_bytes() == before_bytes

    def test_properties_panel_warns_for_original_shape_only(self, qapp, window, hooks, workdir):
        """属性面板对原有图形只展示“不支持修改样式”提示、不写入文档；图层面板不列原有图形。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 460, 650)
        settle(qapp)
        assert window._selected_objects[0].source == overlays.SOURCE_SHAPE
        assert "原有图形" in window._properties._title.text()
        labels = [lb.text() for lb in window._properties.findChildren(QLabel)]
        assert any("原有图形对象" in t and "不支持" in t for t in labels), \
            f"属性面板缺少原有图形提示：{labels}"
        listed = window._layers._objects
        assert all(o.source not in overlays.ORIG_SOURCES for o in listed), \
            f"图层面板不应列出原有对象：{[o.source for o in listed]}"
        overlay_count = len(overlays.list_movable_objects(window.document.doc, 0))
        assert window._layers.count() == overlay_count, \
            f"图层面板应只列 overlay / 批注对象（{overlay_count} 个）：{window._layers.count()}"
        before = window.document.to_bytes()
        depth = window.document.undo_depth
        hooks.warns.clear()
        hooks.errors.clear()
        window._properties._emit_apply()
        qapp.processEvents()
        assert not hooks.errors, f"对原有图形应用属性不应报错：{hooks.errors}"
        assert window.document.to_bytes() == before, "对原有图形应用属性不应改动文档"
        assert window.document.undo_depth == depth, "对原有图形应用属性不应产生撤销步"

    def test_esc_during_original_shape_resize_restores_source(self, qapp, window, hooks, workdir):
        """原有图形缩放中按 Esc：恢复为原有图形、字节还原、不产生撤销步。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        click_canvas(window, 0, 130, 630)
        settle(qapp)
        shape = window._selected_objects[0]
        assert shape.source == overlays.SOURCE_SHAPE
        before_rect = tuple(float(v) for v in shape.rect)
        before_bytes = window.document.to_bytes()
        canvas = window._page_view.canvas()
        press_point(canvas, canvas_point(window, 0, before_rect[2], before_rect[3]))
        for step in (1, 2, 3):
            move_point(canvas, canvas_point(window, 0, before_rect[2] + 20 * step,
                                            before_rect[3] + 15 * step))
        key_click(canvas, Qt.Key_Escape)
        settle(qapp)
        release_point(canvas, canvas_point(window, 0, before_rect[2] + 70, before_rect[3] + 50))
        settle(qapp)
        assert window.document.to_bytes() == before_bytes, "Esc 后字节未还原"
        assert window.document.undo_depth == 0
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].source == overlays.SOURCE_SHAPE, \
            "Esc 后选区应回到原有图形对象"
        assert close(window._selected_objects[0].rect, before_rect, 0.3)

    def test_gui_drag_original_shape_keeps_table_text_in_place(self, qapp, window, hooks, workdir):
        """拖动原有矩形图形时，页面上的文字位置不变（图形移动不牵连文字）。"""
        open_file(qapp, window, build_pdf(workdir))
        select_tool(window, qapp)
        before = [(b[0], b[1], b[2], b[3]) for b in window.document.page(0).get_text("blocks")]
        click_canvas(window, 0, 130, 630)
        settle(qapp)
        drag_canvas(window, 0, 130, 630, 250, 630, steps=5)
        settle(qapp)
        after = [(b[0], b[1], b[2], b[3]) for b in window.document.page(0).get_text("blocks")]
        assert len(after) == len(before)
        for old, new in zip(before, after):
            assert close(old, new, 0.6), f"图形移动后文字位置变化：{old} -> {new}"

    def test_scan_and_marquee_performance(self, qapp, window, hooks, workdir):
        """样例页扫描 / 整页框选 + 一次拖动耗时有界（不出现秒级卡顿）。"""
        open_file(qapp, window, copy_sample(workdir, "perf.pdf"))
        select_tool(window, qapp)
        start = time.perf_counter()
        for _ in range(5):
            overlays.list_selectable_objects(window.document.doc, 0)
        scan = (time.perf_counter() - start) / 5
        assert scan < 0.25, f"单页扫描过慢：{scan:.3f}s"

        start = time.perf_counter()
        drag_canvas(window, 0, 10, 70, 585, 835, steps=4)
        settle(qapp)
        marquee = time.perf_counter() - start
        assert marquee < 3.0, f"整页框选过慢：{marquee:.2f}s"
        assert len(window._selected_objects) >= 28, \
            f"整页框选对象数过少：{len(window._selected_objects)}"
        start = time.perf_counter()
        first = window._selected_objects[0]
        fx = (float(first.rect[0]) + float(first.rect[2])) / 2.0
        fy = (float(first.rect[1]) + float(first.rect[3])) / 2.0
        drag_canvas(window, 0, fx, fy, fx + 10, fy + 10, steps=4)
        settle(qapp)
        drag = time.perf_counter() - start
        assert drag < 4.0, f"整页选区拖动过慢：{drag:.2f}s"
        assert window.document.undo_depth == 1, "整页选区拖动应产生一步撤销"
