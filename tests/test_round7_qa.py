"""第 7 轮 QA 独立验证（v1.6.0 GUI 层）：双击文字改字 + 拖入 DOCX 自动转 PDF。

本文件由 QA 独立编写（真实 ``QTest`` 鼠标事件 + ``QDropEvent``），与工程师的
``tests/test_round7.py``（纯 core）、``tests/_tmp/_selftest_v160.py`` 相互独立：

- 双击改字（选择工具）：
  - 原文 / 新建文字框都在双击后弹“改文字”对话框并写入、一步撤销；
  - 高亮 / 便签 / 矩形与椭圆批注 / 手绘 / 原有图形 / 新建图片 / 用户图形（overlay shape）
    遮挡文字时仍命中文字；新建文字框优先于底下原有文字；
  - 被新建文字框覆盖的原文，点击未覆盖区域时走 ``text_edit.line_at`` 兜底；
  - 旋转页（存盘 90° / 应用内旋转）双击仍定位正确；``_editable_line_at`` 坐标换算直测；
  - 空白 / 纯图片 / 纯图形 / 非文字批注 / 页外双击不弹窗、不改文档、不产生撤销步；
  - 拖动不误触改字；拖动中收到双击会先清手势不残留位移；原有拖动 / 撤销语义保持；
  - 面板 / 状态栏提示含“双击改文字”。
- DOCX 拖入 / 打开对话框 / 命令行入口：
  - 拖入 DOCX 自动转换并打开（中文可提取）、状态栏显示转换来源与实际 PDF 路径与页数、
    最近文件更新、光标恢复；再次拖入覆盖同一产物不增副本；
  - 保护用户已有同名 PDF（顺延 ``(1).pdf``）；大写 ``.DOCX`` 支持；
  - 转换目标目录不可写时回退 ``%LOCALAPPDATA%/AyachiPDF/converted`` 且状态栏显示实际路径；
  - 损坏 DOCX 中文错误提示、保持当前文档、光标恢复、无残留产物；
  - 当前文档未保存且用户取消放弃 → 不转换、不产生产物、不切文档；
  - PDF 拖入行为不变；不支持类型提示更新为 PDF/DOCX；
  - ``open_input_file`` / ``open_file_dialog`` 过滤器与路由 / 命令行首个参数；
  - 端到端：DOCX → 转换 → 打开 → 双击文字改字 → 保存 → 重开校验；
  - 双后端 GUI 端到端（``TestWordBackendGuiEndToEnd``）：拖入 Word 风格 DOCX（样式 +
    表格 + A4 页面设置）→ 本机有 Word 时自动优先 Word COM 导出 → A4 页面 + 全部文字可
    提取 → 双击文字改字 → 保存 → 重开仍为 A4 且保留转换产物标记；再次拖入覆盖同一产物。

约定：所有写入都在 ``workdir``（``tests/_tmp`` 下）；对话框由 ``conftest.hooks`` 桩替代。
除 ``TestWordBackendGuiEndToEnd`` 外，本文件用例统一由 autouse fixture 设置
``AYACHI_DOCX_NO_WORD=1`` 走 PyMuPDF 回退（快速、确定、不依赖本机 Word）；
Word 真实链路专项用例自行解除该变量并在无 Word 的机器上 skip。
"""

from __future__ import annotations

import os
import shutil

import pymupdf
import pytest
from PySide6.QtCore import QEvent, QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from helpers import SAMPLE_ZH, STAMP_PNG
from pdf_editor import APP_NAME
from pdf_editor.core import annotations, docx_convert, overlays, text_edit
from test_round3_qa import (  # 第 3 轮 QA 已验证的真实鼠标 / 键盘工具
    canvas_point,
    click_canvas,
    key_click,
    open_path,
    press_point,
    release_point,
    select_tool,
    settle,
)
from test_round7 import build_docx, write_user_pdf
from test_round7_word import (
    WORD_HEADING as WORD_STYLE_HEADING,
    WORD_PARAGRAPHS as WORD_STYLE_PARAGRAPHS,
    WORD_TABLE as WORD_STYLE_TABLE,
    WORD_TAIL as WORD_STYLE_TAIL,
    build_word_style_docx,
)

TEXT = "双击目标文字XYZ"
TEXT_POS = (60, 120)
TEXT_SIZE = 16.0


@pytest.fixture(autouse=True)
def _pymupdf_gui_default(monkeypatch):
    """默认禁用 Word COM，让 GUI 用例走 PyMuPDF 回退（快速、确定、不依赖本机 Office）。

    真实 Word 双后端 GUI 链路由 ``TestWordBackendGuiEndToEnd`` 显式解除该变量后验证。
    """
    monkeypatch.setenv(docx_convert.WORD_DISABLE_ENV, "1")


# ======================================================================
# 公共辅助
# ======================================================================
def squashed(text: str) -> str:
    """去掉所有空白，便于中文 / 英文混排文本包含判断。"""
    return "".join(str(text or "").split())


def make_overlay_text(
    page: pymupdf.Page, box, text: str = "覆盖文字框", *, font_label: str = "微软雅黑",
    fontsize: float = 14.0, color: str = "#1F2328",
) -> str:
    """写入带完整标记的新建文字框（overlay 文字）。"""
    rect = pymupdf.Rect(box)
    before = overlays.content_xrefs(page)
    assert annotations.add_text_box(
        page, rect, text, font_label=font_label, fontsize=fontsize,
        color=annotations.hex_to_rgb(color),
    )
    oid = overlays.tag_new_overlay(
        page, before, kind=overlays.OVERLAY_TEXT, rect_base=rect, label=f"文字：{text}",
        text=text, font_label=font_label, fontsize=fontsize, color=color,
    )
    assert oid
    return oid


def make_overlay_image(page: pymupdf.Page, box) -> str:
    """写入带完整标记的新建图片（overlay 图片）。"""
    rect = pymupdf.Rect(box)
    before = overlays.content_xrefs(page)
    assert annotations.insert_image_file(page, rect, STAMP_PNG)
    oid = overlays.tag_new_overlay(
        page, before, kind=overlays.OVERLAY_IMAGE, rect_base=rect, label="图片：stamp.png",
    )
    assert oid
    return oid


def _base_text_page() -> tuple[pymupdf.Document, pymupdf.Page, pymupdf.Rect]:
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text(TEXT_POS, TEXT, fontname="china-s", fontsize=TEXT_SIZE,
                     color=(0.1, 0.1, 0.1))
    lines = text_edit.extract_text_lines(page, 0)
    assert lines and lines[0].text == TEXT
    return doc, page, pymupdf.Rect(lines[0].bbox)


def build_text_pdf(workdir: str, name: str, cover: str | None = None) -> str:
    """生成带“遮挡物”的测试 PDF（原有文字固定为 :data:`TEXT`）。

    ``cover`` 可选值：highlight / note / annot_rect / annot_ellipse / ink /
    overlay_image / overlay_shape / source_shape / overlay_text / None。
    """
    doc, page, box = _base_text_page()
    center = ((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
    if cover == "highlight":
        annotations.add_highlight(
            page, [pymupdf.Rect(box.x0 - 2, box.y0 - 1, box.x1 + 2, box.y1 + 1)], content=""
        )
    elif cover == "note":
        annotations.add_note(page, center, "覆盖在文字上的便签")
    elif cover == "annot_rect":
        annotations.add_shape(
            page, "rect", (box.x0 - 6, box.y0 - 4), (box.x1 + 6, box.y1 + 4),
            stroke=(0.8, 0.1, 0.1), fill=None, width=1.5,
        )
    elif cover == "annot_ellipse":
        annotations.add_shape(
            page, "ellipse", (box.x0 - 6, box.y0 - 4), (box.x1 + 6, box.y1 + 4),
            stroke=(0.1, 0.2, 0.8), fill=None, width=1.5,
        )
    elif cover == "ink":
        annotations.add_ink(
            page, [[(box.x0, box.y0 + 3), (box.x1, box.y0 + 3), (box.x1, box.y1 - 3)]],
            color=(0.85, 0.16, 0.16), width=2.0,
        )
    elif cover == "overlay_image":
        make_overlay_image(page, (box.x0 - 4, box.y0 - 4, box.x1 + 4, box.y1 + 4))
    elif cover == "source_shape":
        page.draw_rect(pymupdf.Rect(box.x0 - 10, box.y0 - 6, box.x1 + 10, box.y1 + 6),
                       color=(0.8, 0.1, 0.1), width=1.5)
    elif cover == "overlay_shape":
        # 先画成原有矩形，再在构建阶段把它移动 2pt → 转为“用户图形（overlay shape）”盖在文字上
        page.draw_rect(pymupdf.Rect(box.x0 - 10, box.y0 - 6, box.x1 + 10, box.y1 + 6),
                       color=(0.8, 0.1, 0.1), width=1.5)
    elif cover == "overlay_text":
        make_overlay_text(
            page,
            (box.x0 + box.width * 0.25, box.y0 - 4, box.x1 + 80, box.y1 + 4),
            "覆盖的新建文字框",
        )

    path = os.path.join(workdir, name)
    doc.save(path, garbage=3, deflate=True)
    doc.close()

    if cover == "overlay_shape":
        doc2 = pymupdf.open(path)
        shapes = [o for o in overlays.list_source_objects(doc2, 0)
                  if o.source == overlays.SOURCE_SHAPE]
        assert len(shapes) == 1, "构造测试数据失败：应有 1 个原有图形"
        assert overlays.move_objects(doc2, shapes, 2.0, 0.0) == 1
        tmp_path = path + ".tmp"
        doc2.save(tmp_path, garbage=3, deflate=True)
        doc2.close()
        os.replace(tmp_path, path)
    return path


def build_rotated_text_pdf(workdir: str, name: str = "rotated.pdf") -> str:
    """生成页面自带 90° 旋转的测试 PDF（文字仍是 :data:`TEXT`）。"""
    doc, page, _box = _base_text_page()
    page.set_rotation(90)
    path = os.path.join(workdir, name)
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def text_object(
    window, contains: str, *, source: str | None = overlays.SOURCE_TEXT, page_index: int = 0,
):
    """在当前文档某页的可选对象里找文字包含 ``contains`` 的文字对象。

    ``source=None`` 表示同时接受原有文字与新建文字框（例如原有文字被拖动后会转为 overlay）。
    """
    for obj in overlays.list_selectable_objects(window.document.doc, page_index):
        if source is not None and obj.source != source:
            continue
        if obj.kind != overlays.OVERLAY_TEXT:
            continue
        if contains in str(getattr(obj, "text", "") or ""):
            return obj
    raise AssertionError(
        f"找不到 source={source} text 含 {contains!r} 的对象："
        f"{[(o.source, o.kind, getattr(o, 'text', '')) for o in overlays.list_selectable_objects(window.document.doc, page_index)]}"
    )


def rect_center(rect) -> tuple[float, float]:
    x0, y0, x1, y1 = (float(v) for v in rect[:4])
    return (x0 + x1) / 2.0, (y0 + y1) / 2.0


def double_click(window, qapp, cx: float, cy: float, page_index: int = 0) -> None:
    """在页面坐标（显示坐标 pt）处用真实事件双击左键。"""
    canvas = window._page_view.canvas()
    QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier,
                      canvas_point(window, page_index, cx, cy))
    settle(qapp)


def drop_paths(window, qapp, *paths: str) -> QDropEvent:
    """把本地文件“拖入”主窗口（真实 QDropEvent + QMimeData）。"""
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(path) for path in paths])
    event = QDropEvent(QPointF(80, 80), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    window.dropEvent(event)
    settle(qapp)
    return event


def copy_sample(workdir: str, name: str = "sample_copy.pdf") -> str:
    target = os.path.join(workdir, name)
    shutil.copyfile(SAMPLE_ZH, target)
    return target


def canvas_double_click_event(canvas, point) -> None:
    """直接投递一个 QEvent.MouseButtonDblClick（不引入额外的 press / release 状态）。"""
    event = QMouseEvent(
        QEvent.MouseButtonDblClick, QPointF(point), QPointF(canvas.mapToGlobal(point)),
        Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
    )
    QApplication.sendEvent(canvas, event)
    QApplication.processEvents()


# ======================================================================
# 1. 双击改字（选择工具）
# ======================================================================
class TestDoubleClickEditTextCore:
    def test_double_click_original_text_edits_and_undo_restores(
        self, qapp, window, hooks, workdir
    ):
        path = build_text_pdf(workdir, "plain.pdf")
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        obj = text_object(window, TEXT)
        assert obj.source == overlays.SOURCE_TEXT
        cx, cy = rect_center(obj.rect)
        undo_before = window.document.undo_depth
        assert undo_before == 0 and window.document.is_dirty is False

        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "改字后的新内容999"}
        double_click(window, qapp, cx, cy)

        assert hooks.edit_text_calls, "双击原有文字应弹出改文字对话框"
        call = hooks.edit_text_calls[-1]
        assert call["old_text"] == TEXT
        assert call["page_no"] == 1
        assert float(call["fontsize"]) == pytest.approx(TEXT_SIZE, abs=0.2)
        assert window.document.undo_depth == undo_before + 1
        assert window.document.is_dirty is True
        page_text = squashed(window.document.page_text(0))
        assert "改字后的新内容999" in page_text and TEXT not in page_text
        assert "已修改第 1 页原有文字" in window._status_label.text()

        # 撤销：恢复原文、剥离撤销步、回到干净状态
        window.act_undo.trigger()
        qapp.processEvents()
        restored = squashed(window.document.page_text(0))
        assert TEXT in restored and "改字后的新内容999" not in restored
        assert window.document.undo_depth == undo_before
        assert window.document.is_dirty is False

    def test_double_click_original_text_dialog_cancel_changes_nothing(
        self, qapp, window, hooks, workdir
    ):
        path = build_text_pdf(workdir, "cancel.pdf")
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        before_bytes = window.document.to_bytes()
        obj = text_object(window, TEXT)
        cx, cy = rect_center(obj.rect)

        hooks.edit_text_calls.clear()
        hooks.edit_text_options = None  # 对话框返回 Rejected
        double_click(window, qapp, cx, cy)
        assert hooks.edit_text_calls, "双击仍应弹出对话框"
        assert window.document.undo_depth == 0
        assert window.document.is_dirty is False
        assert window.document.to_bytes() == before_bytes
        assert squashed(window.document.page_text(0)).count(TEXT) == 1

    @pytest.mark.parametrize(
        "cover",
        [
            "highlight",
            "note",
            "annot_rect",
            "annot_ellipse",
            "ink",
            "overlay_image",
            "overlay_shape",
            "source_shape",
        ],
    )
    def test_double_click_text_under_non_text_cover_edits_original(
        self, qapp, window, hooks, workdir, cover
    ):
        path = build_text_pdf(workdir, f"cover_{cover}.pdf", cover)
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        obj = text_object(window, TEXT)
        cx, cy = rect_center(obj.rect)
        undo_before = window.document.undo_depth

        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "遮挡下改字OK"}
        double_click(window, qapp, cx, cy)

        assert hooks.edit_text_calls, f"{cover} 遮挡下双击文字未弹出改字对话框"
        assert hooks.edit_text_calls[-1]["old_text"] == TEXT, f"{cover} 遮挡下命中的不是原文"
        assert window.document.undo_depth == undo_before + 1
        page_text = squashed(window.document.page_text(0))
        assert "遮挡下改字OK" in page_text and TEXT not in page_text, page_text

    def test_double_click_overlay_text_has_priority_over_original_text(
        self, qapp, window, hooks, workdir
    ):
        path = build_text_pdf(workdir, "overlay_text.pdf", "overlay_text")
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        # 原文被新建文字框覆盖 ≥60%，不再作为可选对象列出
        selectable = overlays.list_selectable_objects(window.document.doc, 0)
        assert [o for o in selectable
                if o.source == overlays.SOURCE_TEXT and TEXT in o.text] == [], \
            "被新建文字框覆盖的原文不应重复列为可选对象"
        overlay = text_object(window, "覆盖的新建文字框", source=overlays.SOURCE_OVERLAY)
        overlay_key = overlay.key
        cx, cy = rect_center(overlay.rect)

        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "新建框改字完成"}
        double_click(window, qapp, cx, cy)

        assert hooks.edit_text_calls, "双击新建文字框应弹出改字对话框"
        assert hooks.edit_text_calls[-1]["old_text"] == "覆盖的新建文字框"
        assert window.document.undo_depth == 1
        assert "已修改文字对象（Ctrl+Z 可撤销）" in window._status_label.text()
        page_text = squashed(window.document.page_text(0))
        assert "新建框改字完成" in page_text
        assert TEXT in page_text, "改新建文字框不应改动底下原有文字"
        after = text_object(window, "新建框改字完成", source=overlays.SOURCE_OVERLAY)
        assert after.key == overlay_key, "改新建文字框应保留对象 id"
        assert len([o for o in overlays.list_movable_objects(window.document.doc, 0)
                    if o.kind == overlays.OVERLAY_TEXT]) == 1

    def test_double_click_uncovered_part_of_covered_original_uses_line_fallback(
        self, qapp, window, hooks, workdir
    ):
        """原文被新建文字框覆盖后点击未覆盖区域：对象列表无文字 → line_at 兜底改原文。"""
        path = build_text_pdf(workdir, "overlay_text_fallback.pdf", "overlay_text")
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        # 原始文字行 bbox（未旋转坐标 = 显示坐标）
        line = text_edit.extract_text_lines(window.document.doc[0], 0)[0]
        box = pymupdf.Rect(line.bbox)
        click_pt = (box.x0 + 8.0, (box.y0 + box.y1) / 2.0)

        canvas = window._page_view.canvas()
        editable = canvas._editable_line_at(0, click_pt[0], click_pt[1])
        assert editable is not None and TEXT in editable.text, "line_at 兜底应能定位原文"
        # 该点不在新建文字框（及其容差）内，也不在任何文字对象里
        objects = overlays.list_selectable_objects(window.document.doc, 0)
        assert overlays.hit_text_object(objects, click_pt) is None

        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "兜底改原文888"}
        double_click(window, qapp, click_pt[0], click_pt[1])

        assert hooks.edit_text_calls, "点击被覆盖原文的未覆盖部分应弹改字对话框"
        assert hooks.edit_text_calls[-1]["old_text"] == TEXT
        page_text = squashed(window.document.page_text(0))
        assert "兜底改原文888" in page_text and TEXT not in page_text
        assert "覆盖的新建文字框" in page_text, "兜底改字不应破坏上面的新建文字框"

    def test_editable_line_at_direct_coordinates(self, qapp, window, hooks, workdir):
        path = build_text_pdf(workdir, "line_at.pdf")
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        obj = text_object(window, TEXT)
        cx, cy = rect_center(obj.rect)
        canvas = window._page_view.canvas()

        line = canvas._editable_line_at(0, cx, cy)
        assert line is not None and TEXT in line.text
        assert canvas._editable_line_at(0, 450.0, 720.0) is None, "空白处不应有可编辑文字"
        assert canvas._editable_line_at(99, cx, cy) is None, "越界页序号不应抛异常"
        assert canvas._editable_line_at(-1, cx, cy) is None

    def test_double_click_on_rotated_page_edits_correct_text(
        self, qapp, window, hooks, workdir
    ):
        """页面存盘带 90° 旋转：对象包围盒是显示坐标，双击仍应命中同一行文字。"""
        path = build_rotated_text_pdf(workdir)
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        assert int(window.document.doc[0].rotation) == 90
        obj = text_object(window, TEXT)
        cx, cy = rect_center(obj.rect)
        canvas = window._page_view.canvas()
        line = canvas._editable_line_at(0, cx, cy)
        assert line is not None and TEXT in line.text, "旋转页 line_at 坐标换算失败"

        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "旋转页改字OK"}
        double_click(window, qapp, cx, cy)
        assert hooks.edit_text_calls, "旋转页双击文字未弹出改字对话框"
        assert hooks.edit_text_calls[-1]["old_text"] == TEXT
        page_text = squashed(window.document.page_text(0))
        assert "旋转页改字OK" in page_text and TEXT not in page_text
        assert window.document.undo_depth == 1

    def test_double_click_after_in_app_rotate_pages(self, qapp, window, hooks, workdir):
        """应用内旋转页面后双击仍可改字（旋转产生撤销步，改字再 +1）。"""
        path = build_text_pdf(workdir, "rotate_ui.pdf")
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        window.rotate_pages(90)
        settle(qapp)
        assert int(window.document.doc[0].rotation) == 90
        undo_before = window.document.undo_depth
        assert undo_before == 1

        obj = text_object(window, TEXT)
        cx, cy = rect_center(obj.rect)
        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "界面旋转后改字"}
        double_click(window, qapp, cx, cy)

        assert hooks.edit_text_calls, "应用内旋转页面后双击文字未弹出改字对话框"
        assert hooks.edit_text_calls[-1]["old_text"] == TEXT
        assert "界面旋转后改字" in squashed(window.document.page_text(0))
        assert window.document.undo_depth == undo_before + 1

    def test_double_click_blank_image_shape_or_annotation_is_noop(
        self, qapp, window, hooks, workdir
    ):
        """空白 / 图片 / 图形 / 非文字批注 / 页外双击：不弹窗、不改文档、不产生撤销。"""
        path = os.path.join(workdir, "noop.pdf")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text(TEXT_POS, TEXT, fontname="china-s", fontsize=TEXT_SIZE)
        # 独立原有图片 / 原有图形 / 本软件矩形批注 / 独立便签（均不含文字）
        annotations.insert_image_file(page, pymupdf.Rect(60, 300, 180, 380), STAMP_PNG)
        page.draw_rect(pymupdf.Rect(240, 300, 360, 380), color=(0.1, 0.4, 0.8), width=1.5)
        annotations.add_shape(page, "rect", (60, 500), (200, 560), stroke=(0.8, 0.1, 0.1))
        annotations.add_note(page, (420, 520), "独立便签内容")
        doc.save(path, garbage=3, deflate=True)
        doc.close()

        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        before_bytes = window.document.to_bytes()
        undo_before = window.document.undo_depth

        points = [
            ("原有图片", 120.0, 340.0),
            ("原有图形", 300.0, 300.0),
            ("矩形批注", 130.0, 530.0),
            ("独立便签", 420.0, 520.0),
        ]
        canvas = window._page_view.canvas()
        for label, x, y in points:
            hooks.edit_text_calls.clear()
            hooks.warns.clear()
            hooks.errors.clear()
            hooks.edit_text_options = {"text": "不应写入"}
            double_click(window, qapp, x, y)
            assert hooks.edit_text_calls == [], f"双击{label}不应弹出改字对话框"
            assert hooks.warns == [], f"双击{label}不应弹出警告"
            assert hooks.errors == [], f"双击{label}不应报错"
            assert window.document.undo_depth == undo_before, f"双击{label}不应产生撤销步"
            assert window.document.is_dirty is False
            assert window.document.to_bytes() == before_bytes, f"双击{label}修改了文档"

        # 画布边缘（页外）双击也不应异常 / 弹窗
        hooks.edit_text_calls.clear()
        QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier, canvas_point(window, 0, -30, -30))
        settle(qapp)
        assert hooks.edit_text_calls == []
        assert window.document.undo_depth == undo_before

        # 双击真正的空白处（v2.0.0 新功能）：弹出添加文字输入框并在双击位置写入文字
        hooks.edit_text_calls.clear()
        hooks.warns.clear()
        hooks.errors.clear()
        hooks.text_input = "双击空白添加的文字"
        double_click(window, qapp, 450.0, 720.0)
        settle(qapp)
        assert window.document.undo_depth == undo_before + 1, "双击空白应添加文字并产生一步撤销"
        assert "双击空白添加的文字" in squashed(window.document.page_text(0))
        assert window.document.is_dirty is True
        # 撤销后文档恢复原样
        window.act_undo.trigger()
        settle(qapp)
        assert window.document.undo_depth == undo_before
        assert window.document.to_bytes() == before_bytes

    def test_double_click_only_in_select_tool(self, qapp, window, hooks, workdir):
        """非选择工具下双击文字不触发改字（不干扰原工具语义）。"""
        path = build_text_pdf(workdir, "other_tool.pdf")
        assert open_path(qapp, window, path)
        obj = text_object(window, TEXT)
        cx, cy = rect_center(obj.rect)

        window._set_tool("highlight")
        qapp.processEvents()
        hooks.edit_text_calls.clear()
        double_click(window, qapp, cx, cy)
        assert hooks.edit_text_calls == [], "高亮工具下双击不应弹改字框"
        assert window.document.undo_depth == 0
        assert window.document.is_dirty is False

    def test_drag_does_not_trigger_double_click_and_keeps_drag_semantics(
        self, qapp, window, hooks, workdir
    ):
        """拖动原有文字：只移动不弹窗；撤销 / WASD / 重新点选等语义保持。"""
        path = build_text_pdf(workdir, "drag_text.pdf")
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        obj = text_object(window, TEXT)
        before = tuple(float(v) for v in obj.rect)
        cx, cy = rect_center(before)
        canvas = window._page_view.canvas()

        hooks.edit_text_calls.clear()
        press_point(canvas, canvas_point(window, 0, cx, cy))
        for step in range(1, 5):
            point = canvas_point(window, 0, cx + 8.0 * step, cy + 6.0 * step)
            QTest.mouseMove(canvas, point)
            qapp.processEvents()
        release_point(canvas, canvas_point(window, 0, cx + 32.0, cy + 24.0))
        settle(qapp)

        assert hooks.edit_text_calls == [], "拖动不应弹出改字对话框"
        assert window.document.undo_depth == 1
        # 原有文字被拖动后会重绘为可继续编辑的 overlay 文字（v1.6 既有语义）
        moved = text_object(window, TEXT, source=overlays.SOURCE_OVERLAY)
        assert moved.rect[0] == pytest.approx(before[0] + 32.0, abs=2.5)
        assert moved.rect[1] == pytest.approx(before[1] + 24.0, abs=2.5)

        # 撤销后回到原位（原有文字对象重新可选）
        window.act_undo.trigger()
        qapp.processEvents()
        restored = text_object(window, TEXT, source=overlays.SOURCE_TEXT)
        assert restored.rect[0] == pytest.approx(before[0], abs=0.6)
        assert restored.rect[1] == pytest.approx(before[1], abs=0.6)

        # 拖动后双击仍可改字
        hooks.edit_text_options = {"text": "拖动后再双击改字"}
        obj2 = text_object(window, TEXT)
        cx2, cy2 = rect_center(obj2.rect)
        double_click(window, qapp, cx2, cy2)
        assert hooks.edit_text_calls, "拖动结束后双击文字应能改字"
        assert "拖动后再双击改字" in squashed(window.document.page_text(0))

    def test_pending_drag_gesture_is_reset_by_double_click_without_stray_move(
        self, qapp, window, hooks, workdir
    ):
        """按下后（拖动尚未越过阈值）收到双击：先清手势 → 只产生改字一步，不残留位移。"""
        path = build_text_pdf(workdir, "pending_gesture.pdf")
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        obj = text_object(window, TEXT)
        before = tuple(float(v) for v in obj.rect)
        cx, cy = rect_center(before)
        canvas = window._page_view.canvas()
        point = canvas_point(window, 0, cx, cy)

        press_point(canvas, point)
        assert canvas._obj_press_canvas is not None, "按下文字后应进入对象拖动准备态"
        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "拖动中双击改字"}
        canvas_double_click_event(canvas, point)
        settle(qapp)

        assert hooks.edit_text_calls, "拖动准备态下双击应打开改字对话框"
        assert canvas._obj_press_canvas is None, "双击后应清掉对象拖动手势"
        assert canvas._obj_dragging is False
        release_point(canvas, point)
        settle(qapp)
        assert window.document.undo_depth == 1, "只应有改字一步撤销（松手不应产生位移）"
        after = text_object(window, "拖动中双击改字")
        # 改字重排字体可能改变行包围盒高度（约 2pt），但左边界与基线位置不应发生拖拽位移
        assert after.rect[0] == pytest.approx(before[0], abs=0.6)
        assert after.rect[1] == pytest.approx(before[1], abs=4.0)

    def test_double_click_text_inside_table_cell_edits(self, qapp, window, hooks, workdir):
        """表格内的原有文字是独立对象：周围有表格包围盒时双击仍只改该单元格文字。"""
        path = os.path.join(workdir, "table_cell.pdf")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(240, 600, 480, 700), color=(0.1, 0.1, 0.1), width=1.2)
        page.draw_line((240, 650), (480, 650), color=(0.1, 0.1, 0.1), width=0.8)
        page.insert_text((250, 640), "表内文字", fontname="china-s", fontsize=10,
                         color=(0.1, 0.1, 0.1))
        doc.save(path, garbage=3, deflate=True)
        doc.close()

        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        obj = text_object(window, "表内文字")
        assert obj.source == overlays.SOURCE_TEXT
        cx, cy = rect_center(obj.rect)

        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "表内改字"}
        double_click(window, qapp, cx, cy)

        assert hooks.edit_text_calls, "双击表格内文字应弹出改字对话框"
        assert "表内文字" in hooks.edit_text_calls[-1]["old_text"]
        assert "表内改字" in squashed(window.document.page_text(0))
        assert window.document.undo_depth == 1

    def test_double_click_after_zoom_still_hits_text(self, qapp, window, hooks, workdir):
        """缩放后双击：显示坐标 → 画布像素换算仍能命中原文字。"""
        path = build_text_pdf(workdir, "zoomed.pdf")
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        zoom_before = window._zoom
        window.zoom_in()
        window.zoom_in()
        settle(qapp)
        assert window._zoom > zoom_before

        obj = text_object(window, TEXT)
        cx, cy = rect_center(obj.rect)
        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "缩放后改字OK"}
        double_click(window, qapp, cx, cy)

        assert hooks.edit_text_calls, "缩放后双击文字仍应弹出改字对话框"
        assert hooks.edit_text_calls[-1]["old_text"] == TEXT
        assert "缩放后改字OK" in squashed(window.document.page_text(0))
        assert window.document.undo_depth == 1

    def test_double_click_panel_and_status_hints(self, qapp, window, hooks, workdir):
        path = build_text_pdf(workdir, "hints.pdf")
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        labels = " ".join(label.text() for label in window._tools.findChildren(QLabel))
        assert "双击" in labels and "改文字" in labels, "选择工具面板应提示双击改文字"
        assert "选择" in window._tool_title("select")

        obj = text_object(window, TEXT)
        cx, cy = rect_center(obj.rect)
        click_canvas(window, 0, cx, cy)
        settle(qapp)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].source == overlays.SOURCE_TEXT
        assert "双击改文字" in window._status_label.text()


# ======================================================================
# 2. 拖入 DOCX 自动转换并打开（GUI）
# ======================================================================
class TestDocxDropGui:
    def test_drop_docx_converts_opens_updates_status_and_recent(
        self, qapp, window, hooks, workdir
    ):
        docx_path = build_docx(os.path.join(workdir, "季度报告 终稿.docx"))
        pdf_path = os.path.join(workdir, "季度报告 终稿.pdf")

        drop_paths(window, qapp, docx_path)

        assert os.path.isfile(pdf_path), "拖入 DOCX 后应在同目录生成同名 PDF"
        assert docx_convert.is_converted_pdf(pdf_path)
        assert window.document.is_open
        assert window.document.path == os.path.abspath(pdf_path)
        assert window.document.page_count > 0
        page_text = squashed(window.document.page_text(0))
        assert "你好，世界" in page_text and "第二段" in page_text and "单元格A" in page_text
        assert window.document.is_dirty is False
        assert window.document.undo_depth == 0

        status = window._status_label.text()
        assert "已将" in status and "季度报告 终稿.docx" in status, status
        assert "转为 PDF 并打开" in status and pdf_path in status, status
        assert f"共 {window.document.page_count} 页" in status, status
        assert window._recent and window._recent[0] == os.path.abspath(pdf_path)
        assert window._last_dir == os.path.abspath(workdir)
        assert QApplication.overrideCursor() is None, "转换结束后应恢复等待光标"
        assert hooks.ask_save_calls == [], "无未保存修改时不应询问保存"
        assert hooks.errors == []

    def test_drop_docx_twice_overwrites_same_product_without_copies(
        self, qapp, window, hooks, workdir
    ):
        docx_path = build_docx(os.path.join(workdir, "重复拖入.docx"))
        pdf_path = os.path.join(workdir, "重复拖入.pdf")

        drop_paths(window, qapp, docx_path)
        assert window.document.path == os.path.abspath(pdf_path)
        files_after_first = sorted(os.listdir(workdir))

        drop_paths(window, qapp, docx_path)
        assert window.document.path == os.path.abspath(pdf_path)
        assert sorted(os.listdir(workdir)) == files_after_first, \
            f"重复拖入同一 DOCX 不应新增副本：{os.listdir(workdir)}"
        assert hooks.ask_save_calls == []
        assert window.document.is_open and window.document.is_dirty is False

    def test_drop_docx_protects_existing_user_pdf(self, qapp, window, hooks, workdir):
        docx_path = build_docx(os.path.join(workdir, "报告.docx"))
        user_pdf = write_user_pdf(os.path.join(workdir, "报告.pdf"), "USER OWN PDF")
        with open(user_pdf, "rb") as handle:
            user_bytes = handle.read()

        drop_paths(window, qapp, docx_path)

        numbered = os.path.join(workdir, "报告 (1).pdf")
        assert os.path.isfile(numbered), "用户已有同名 PDF 时应顺延生成 报告 (1).pdf"
        with open(user_pdf, "rb") as handle:
            assert handle.read() == user_bytes, "用户已有同名 PDF 被覆盖"
        assert docx_convert.is_converted_pdf(user_pdf) is False
        assert window.document.path == os.path.abspath(numbered)
        assert "报告 (1).pdf" in window._status_label.text()
        assert "报告.docx" in window._status_label.text()

    def test_drop_uppercase_DOCX_extension_converts(self, qapp, window, hooks, workdir):
        docx_path = build_docx(os.path.join(workdir, "UPPER.DOCX"))
        drop_paths(window, qapp, docx_path)
        pdf_path = os.path.join(workdir, "UPPER.pdf")
        assert os.path.isfile(pdf_path)
        assert window.document.path == os.path.abspath(pdf_path)
        assert "UPPER.DOCX" in window._status_label.text()

    def test_drop_pdf_behaviour_unchanged(self, qapp, window, hooks, workdir):
        pdf_path = copy_sample(workdir)
        before_files = sorted(os.listdir(workdir))
        drop_paths(window, qapp, pdf_path)
        assert window.document.is_open
        assert window.document.path == os.path.abspath(pdf_path)
        assert window.document.page_count == 6
        assert window._status_label.text() == f"已打开：sample_copy.pdf（共 6 页）"
        assert sorted(os.listdir(workdir)) == before_files, "拖入 PDF 不应产生任何文件"
        assert hooks.errors == [] and hooks.warns == []

    def test_drop_unsupported_file_warns_with_pdf_or_docx_hint(
        self, qapp, window, hooks, workdir
    ):
        txt_path = os.path.join(workdir, "note.txt")
        with open(txt_path, "w", encoding="utf-8") as handle:
            handle.write("hello")
        png_path = os.path.join(workdir, "stamp.png")
        shutil.copyfile(STAMP_PNG, png_path)

        for path in (txt_path, png_path):
            drop_paths(window, qapp, path)
            assert hooks.warns, "不支持的类型应给出中文提示"
            title, text = hooks.warns[-1]
            assert title == "无法打开"
            assert text == "请拖入 PDF 或 DOCX 文件（.pdf / .docx）", text
            assert not window.document.is_open, "不支持的文件不应打开任何文档"
            assert hooks.errors == []

    def test_drop_broken_docx_shows_chinese_error_keeps_document_and_cursor(
        self, qapp, window, hooks, workdir
    ):
        base = build_text_pdf(workdir, "base.pdf")
        assert open_path(qapp, window, base)
        undo_before = window.document.undo_depth
        before_bytes = window.document.to_bytes()

        bad = os.path.join(workdir, "坏文件.docx")
        with open(bad, "wb") as handle:
            handle.write(b"not a real docx at all")
        drop_paths(window, qapp, bad)

        assert hooks.errors, "损坏 DOCX 应弹出错误对话框"
        title, text = hooks.errors[-1]
        assert title == "DOCX 转换失败"
        assert "DOCX" in text and any("\u4e00" <= ch <= "\u9fff" for ch in text), text
        assert not os.path.exists(os.path.join(workdir, "坏文件.pdf"))
        assert sorted(os.listdir(workdir)) == ["base.pdf", "坏文件.docx"], \
            f"转换失败不应残留产物：{os.listdir(workdir)}"
        assert window.document.is_open
        assert window.document.path == os.path.abspath(base)
        assert window.document.undo_depth == undo_before
        assert window.document.is_dirty is False
        assert window.document.to_bytes() == before_bytes, "转换失败不应改动当前文档"
        assert QApplication.overrideCursor() is None, "转换失败后应恢复等待光标"
        assert "DOCX 转换失败" in window._status_label.text()

    def test_drop_broken_docx_without_open_document_stays_on_welcome(
        self, qapp, window, hooks, workdir
    ):
        bad = os.path.join(workdir, "损坏文件.docx")
        with open(bad, "wb") as handle:
            handle.write(b"PK\x03\x04 broken")
        drop_paths(window, qapp, bad)
        assert hooks.errors and hooks.errors[-1][0] == "DOCX 转换失败"
        assert not window.document.is_open
        assert window._center.currentWidget() is window._welcome
        assert sorted(os.listdir(workdir)) == ["损坏文件.docx"]

    def test_drop_docx_when_dirty_opens_new_tab_and_keeps_current(
        self, qapp, window, hooks, workdir
    ):
        """v2.0.0 多开语义：当前文档有未保存修改时拖入 DOCX 不再替换 / 要求放弃，而是新开标签保留原文档。"""
        base = build_text_pdf(workdir, "dirty_base.pdf")
        assert open_path(qapp, window, base)
        # 制造未保存修改：文字工具插入新文字框
        hooks.text_input = "未保存的新文字框"
        window._set_tool("text")
        qapp.processEvents()
        click_canvas(window, 0, 320, 520)
        settle(qapp)
        select_tool(window, qapp)
        assert window.document.is_dirty is True
        assert window.document.undo_depth == 1
        dirty_bytes = window.document.to_bytes()

        docx_path = build_docx(os.path.join(workdir, "新标签转换.docx"))
        pdf_path = os.path.join(workdir, "新标签转换.pdf")
        hooks.ask_save = "cancel"
        hooks.ask_save_calls.clear()
        drop_paths(window, qapp, docx_path)

        assert not hooks.ask_save_calls, "拖入新文件新开标签，不应要求放弃当前修改"
        assert os.path.isfile(pdf_path), "应正常转换并打开"
        assert window.document.path == os.path.abspath(pdf_path), "新转换的文档应在当前新标签"
        assert window.document.is_dirty is False
        assert window.document.undo_depth == 0
        assert window._tab_bar.count() == 2
        # 切回原标签：未保存修改原样保留
        window._tab_bar.setCurrentIndex(0)
        settle(qapp)
        assert window.document.path == os.path.abspath(base)
        assert window.document.is_dirty is True
        assert window.document.undo_depth == 1
        assert window.document.to_bytes() == dirty_bytes

    def test_docx_conversion_shows_progress_status_and_wait_cursor(
        self, qapp, window, hooks, monkeypatch, workdir
    ):
        docx_path = build_docx(os.path.join(workdir, "进度提示.docx"))
        pdf_path = os.path.join(workdir, "进度提示.pdf")
        observed: dict = {}
        real_convert = docx_convert.convert_docx_to_pdf

        def spy(src, *args, **kwargs):
            observed["status"] = window._status_label.text()
            observed["cursor"] = QApplication.overrideCursor()
            observed["pdf_mid"] = os.path.exists(pdf_path)
            return real_convert(src, *args, **kwargs)

        monkeypatch.setattr(docx_convert, "convert_docx_to_pdf", spy)
        drop_paths(window, qapp, docx_path)

        assert observed.get("status") == "正在将 进度提示.docx 转换为 PDF…", observed
        cursor = observed.get("cursor")
        assert cursor is not None and cursor.shape() == Qt.WaitCursor, "转换中应显示等待光标"
        assert observed.get("pdf_mid") is False, "转换完成前不应出现目标 PDF"
        assert QApplication.overrideCursor() is None, "转换结束后应恢复光标"
        assert os.path.isfile(pdf_path) and window.document.is_open

    def test_drop_docx_unwritable_source_dir_uses_fallback_and_reports_path(
        self, qapp, window, hooks, monkeypatch, workdir
    ):
        local_dir = os.path.join(workdir, "localappdata")
        monkeypatch.setenv("LOCALAPPDATA", local_dir)
        docx_path = build_docx(os.path.join(workdir, "回退测试.docx"))

        real_write = docx_convert._write_pdf_atomic

        def fake_write(pdf_bytes, directory, stem):
            if os.path.normcase(os.path.abspath(directory)) == os.path.normcase(
                os.path.abspath(workdir)
            ):
                raise PermissionError("模拟源目录只读")
            return real_write(pdf_bytes, directory, stem)

        monkeypatch.setattr(docx_convert, "_write_pdf_atomic", fake_write)

        drop_paths(window, qapp, docx_path)

        expected = os.path.join(local_dir, "AyachiPDF", "converted", "回退测试.pdf")
        assert os.path.isfile(expected), "同目录不可写时应回退到 LOCALAPPDATA 转换目录"
        assert docx_convert.is_converted_pdf(expected)
        assert window.document.is_open
        assert window.document.path == os.path.abspath(expected)
        status = window._status_label.text()
        assert expected in status, f"状态栏应提示实际输出路径：{status}"
        assert "回退测试.docx" in status and "共" in status and "页" in status
        assert not os.path.exists(os.path.join(workdir, "回退测试.pdf"))
        assert sorted(name for name in os.listdir(workdir) if name.endswith(".pdf")) == []

    def test_drop_event_accepts_proposed_action_for_docx_pdf(
        self, qapp, window, hooks, workdir
    ):
        docx_path = build_docx(os.path.join(workdir, "接受拖放.docx"))
        event = drop_paths(window, qapp, docx_path)
        assert event.isAccepted(), "拖入 DOCX 应 acceptProposedAction"

        pdf_path = copy_sample(workdir, "accept_pdf.pdf")
        event2 = drop_paths(window, qapp, pdf_path)
        assert event2.isAccepted(), "拖入 PDF 应 acceptProposedAction"


# ======================================================================
# 3. 打开入口路由：open_input_file / open_file_dialog / 命令行
# ======================================================================
class TestOpenEntryRouting:
    def test_open_input_file_routes_docx_and_pdf(
        self, qapp, window, hooks, monkeypatch, workdir
    ):
        docx_path = build_docx(os.path.join(workdir, "路由 docx.docx"))
        assert window.open_input_file(docx_path) is True
        qapp.processEvents()
        pdf_from_docx = os.path.join(workdir, "路由 docx.pdf")
        assert os.path.isfile(pdf_from_docx)
        assert window.document.path == os.path.abspath(pdf_from_docx)

        # PDF 路径：直接打开，不应触发 DOCX 转换
        pdf_path = copy_sample(workdir, "路由 pdf.pdf")

        def _forbidden(*_args, **_kwargs):
            raise AssertionError("打开 PDF 不应调用 DOCX 转换")

        monkeypatch.setattr(docx_convert, "convert_docx_to_pdf", _forbidden)
        assert window.open_input_file(pdf_path) is True
        qapp.processEvents()
        assert window.document.path == os.path.abspath(pdf_path)
        assert window.document.page_count == 6

    def test_open_input_file_missing_or_empty(self, qapp, window, hooks, workdir):
        assert window.open_input_file("") is False
        assert hooks.errors == []

        missing_docx = os.path.join(workdir, "不存在.docx")
        assert window.open_input_file(missing_docx) is False
        assert hooks.errors, "找不到 DOCX 应弹错误提示"
        title, text = hooks.errors[-1]
        assert title == "DOCX 转换失败"
        assert "找不到 DOCX 文件" in text
        assert not window.document.is_open

    def test_open_file_dialog_filter_and_docx_route(
        self, qapp, window, hooks, monkeypatch, workdir
    ):
        import pdf_editor.ui.main_window as mw_module

        docx_path = build_docx(os.path.join(workdir, "对话框 选择.docx"))
        captured: dict = {}

        class _FakeDialog:
            @staticmethod
            def getOpenFileName(parent, title, start_dir, file_filter):
                captured.update(title=title, file_filter=file_filter, start_dir=start_dir)
                return (docx_path, "PDF 或 DOCX 文件 (*.pdf *.docx)")

        monkeypatch.setattr(mw_module, "QFileDialog", _FakeDialog)
        window.open_file_dialog()
        settle(qapp)

        assert "*.pdf" in captured.get("file_filter", "")
        assert "*.docx" in captured.get("file_filter", ""), \
            f"打开对话框过滤器应包含 *.docx：{captured}"
        assert "DOCX" in captured.get("title", ""), f"对话框标题应说明支持 DOCX：{captured}"
        pdf_path = os.path.join(workdir, "对话框 选择.pdf")
        assert os.path.isfile(pdf_path)
        assert window.document.path == os.path.abspath(pdf_path)
        assert window.document.is_open

    def test_open_file_dialog_cancel_selection_changes_nothing(
        self, qapp, window, hooks, monkeypatch, workdir
    ):
        import pdf_editor.ui.main_window as mw_module

        called = {"count": 0}

        class _FakeDialog:
            @staticmethod
            def getOpenFileName(parent, title, start_dir, file_filter):
                called["count"] += 1
                return ("", "")

        monkeypatch.setattr(mw_module, "QFileDialog", _FakeDialog)
        window.open_file_dialog()
        settle(qapp)
        assert called["count"] == 1
        assert not window.document.is_open
        assert hooks.errors == []

    def test_open_file_dialog_dirty_keeps_current_tab_and_opens_new_tab(
        self, qapp, window, hooks, monkeypatch, workdir
    ):
        """v2.0.0 多开语义：当前文档有未保存修改时打开新文件不再替换当前标签，而是新开标签保留原文档。"""
        import pdf_editor.ui.main_window as mw_module

        base = build_text_pdf(workdir, "dialog_dirty.pdf")
        assert open_path(qapp, window, base)
        hooks.text_input = "未保存修改"
        window._set_tool("text")
        qapp.processEvents()
        click_canvas(window, 0, 300, 520)
        settle(qapp)
        select_tool(window, qapp)
        assert window.document.is_dirty is True

        docx_path = build_docx(os.path.join(workdir, "对话框不转换.docx"))
        opened = {"count": 0}

        class _FakeDialog:
            @staticmethod
            def getOpenFileName(parent, title, start_dir, file_filter):
                opened["count"] += 1
                return (docx_path, "")

        monkeypatch.setattr(mw_module, "QFileDialog", _FakeDialog)
        hooks.ask_save = "cancel"
        window.open_file_dialog()
        settle(qapp)

        assert opened["count"] == 1, "有未保存修改也不应阻止打开新文件（原文档保留在原标签）"
        assert not hooks.ask_save_calls, "新开标签保留当前文档，不应弹保存确认"
        pdf_path = os.path.join(workdir, "对话框不转换.pdf")
        assert os.path.exists(pdf_path)
        assert window.document.path == os.path.abspath(pdf_path)
        assert window._tab_bar.count() == 2
        # 切回原标签：未保存修改仍在
        window._tab_bar.setCurrentIndex(0)
        settle(qapp)
        assert window.document.path == os.path.abspath(base)
        assert window.document.is_dirty is True

    def test_cli_first_argument_routes_docx_and_pdf(
        self, qapp, window, hooks, monkeypatch, workdir
    ):
        """``pdf_editor.app.main``：命令行首个文件参数（跳过选项）交给 open_input_file。"""
        import pdf_editor.app as app_module

        docx_path = build_docx(os.path.join(workdir, "命令行 文档.docx"))
        pdf_path = copy_sample(workdir, "cli.pdf")
        calls = {"opened": [], "shown": 0, "exec": 0, "marker": []}

        class _FakeApp:
            def exec(self):
                calls["exec"] += 1
                return 0

        class _FakeWindow:
            def show(self):
                calls["shown"] += 1

            def open_input_file(self, path, **_kwargs):
                calls["opened"].append(path)
                return True

        class _FakeTimer:
            @staticmethod
            def singleShot(_delay, callback):  # noqa: N802 - 模拟 Qt 静态方法
                callback()

        monkeypatch.setattr(app_module, "install_excepthook", lambda: "")
        monkeypatch.setattr(app_module, "create_application", lambda argv: _FakeApp())
        monkeypatch.setattr(app_module, "MainWindow", lambda: _FakeWindow())
        monkeypatch.setattr(app_module, "QTimer", _FakeTimer)
        monkeypatch.setattr(
            app_module, "write_startup_marker", lambda status: calls["marker"].append(status)
        )

        # 1) 选项在前、DOCX 在首位文件参数
        code = app_module.main(["AyachiPDF编辑器.exe", "--some-option", docx_path])
        assert code == 0
        assert calls["opened"] == [docx_path]
        assert calls["shown"] == 1 and calls["exec"] == 1
        assert "window-shown" in calls["marker"]

        # 2) PDF 首个文件参数
        calls["opened"].clear()
        assert app_module.main(["AyachiPDF编辑器.exe", pdf_path]) == 0
        assert calls["opened"] == [pdf_path]

        # 3) 只有选项 / 不存在的路径：不打开任何文件
        calls["opened"].clear()
        assert app_module.main(["AyachiPDF编辑器.exe", "--help", os.path.join(workdir, "ghost.pdf")]) == 0
        assert calls["opened"] == []

    def test_cli_route_end_to_end_with_real_mainwindow_open(
        self, qapp, window, hooks, monkeypatch, workdir
    ):
        """命令行路由到真实窗口：open_input_file 能把 DOCX 转换并打开（不启动事件循环）。"""
        import pdf_editor.app as app_module

        docx_path = build_docx(os.path.join(workdir, "命令行真实.docx"))
        opened = {"path": []}

        class _FakeApp:
            def exec(self):
                return 0

        class _FakeWindow:
            def show(self):
                pass

            def open_input_file(self, path, **kwargs):
                opened["path"].append(path)
                return window.open_input_file(path, **kwargs)

        class _FakeTimer:
            @staticmethod
            def singleShot(_delay, callback):  # noqa: N802
                callback()

        monkeypatch.setattr(app_module, "install_excepthook", lambda: "")
        monkeypatch.setattr(app_module, "create_application", lambda argv: _FakeApp())
        monkeypatch.setattr(app_module, "MainWindow", lambda: _FakeWindow())
        monkeypatch.setattr(app_module, "QTimer", _FakeTimer)
        monkeypatch.setattr(app_module, "write_startup_marker", lambda status: None)

        assert app_module.main(["AyachiPDF编辑器.exe", docx_path]) == 0
        assert opened["path"] == [docx_path]
        pdf_path = os.path.join(workdir, "命令行真实.pdf")
        assert os.path.isfile(pdf_path)
        assert window.document.is_open and window.document.path == os.path.abspath(pdf_path)


class TestWindowVersionAndStartup:
    def test_window_version_labels_and_about_use_package_version(self, qapp, window, hooks):
        from pdf_editor import APP_VERSION

        labels = " ".join(label.text() for label in window.findChildren(QLabel))
        assert APP_VERSION == "2.0.2"
        assert f"v{APP_VERSION}" in labels, "窗口内版本标识应与 APP_VERSION（2.0.2）一致"
        assert "AyachiNenehyl" in labels, "窗口页脚不应丢失作者署名"

        hooks.about_shown = 0
        window.show_about()
        qapp.processEvents()
        assert hooks.about_shown == 1, "“关于”对话框应能正常弹出"

    def test_startup_marker_written_for_build_smoke(self, qapp, workdir, monkeypatch):
        import pdf_editor.app as app_module

        marker = os.path.join(workdir, "startup_status.txt")
        monkeypatch.setenv("PDF_EDITOR_STATUS_FILE", marker)
        app_module.write_startup_marker("window-shown")
        assert os.path.isfile(marker)
        with open(marker, encoding="utf-8") as handle:
            content = handle.read()
        assert content.startswith("window-shown\t"), content


# ======================================================================
# 4. 端到端：DOCX → 转换 → 打开 → 双击文字改字 → 保存 → 重开
# ======================================================================
class TestEndToEndDocxEdit:
    def test_docx_convert_open_double_click_edit_save_reopen(
        self, qapp, window, hooks, workdir
    ):
        docx_path = build_docx(
            os.path.join(workdir, "端到端 文档.docx"),
            text1="端到端第一段中文",
            text2="第二段 Hello 12345",
            table=True,
        )
        drop_paths(window, qapp, docx_path)
        pdf_path = os.path.join(workdir, "端到端 文档.pdf")
        assert window.document.path == os.path.abspath(pdf_path)
        page_text = squashed(window.document.page_text(0))
        assert "端到端第一段中文" in page_text and "第二段Hello12345" in page_text

        select_tool(window, qapp)
        target = text_object(window, "端到端第一段中文")
        cx, cy = rect_center(target.rect)
        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "编辑后的中文内容688"}
        double_click(window, qapp, cx, cy)

        assert hooks.edit_text_calls, "转换得到的 PDF 中双击文字应弹改字对话框"
        assert "端到端第一段中文" in hooks.edit_text_calls[-1]["old_text"]
        assert window.document.undo_depth == 1
        assert window.document.is_dirty is True
        edited_text = squashed(window.document.page_text(0))
        assert "编辑后的中文内容688" in edited_text
        assert "端到端第一段中文" not in edited_text
        assert "第二段Hello12345" in edited_text

        assert window.save() is True
        qapp.processEvents()
        assert window.document.is_dirty is False
        assert os.path.isfile(pdf_path)

        with pymupdf.open(pdf_path) as saved:
            saved_text = squashed(saved[0].get_text())
            assert "编辑后的中文内容688" in saved_text
            assert "第二段Hello12345" in saved_text


# ======================================================================
# 5. 双后端 GUI 端到端：真实 Microsoft Word 优先导出（无 Word 自动 skip）
# ======================================================================
class TestWordBackendGuiEndToEnd:
    """拖入 Word 风格 DOCX → 默认 auto 走本机 Word 导出 → A4 / 改字 / 保存全链路。

    本机无 Microsoft Word（或非 Windows）时跳过；有 Word 必须实际执行。
    """

    @staticmethod
    def _require_real_word(monkeypatch) -> None:
        monkeypatch.delenv(docx_convert.WORD_DISABLE_ENV, raising=False)
        if not docx_convert.is_word_available():
            pytest.skip("本机未检测到 Microsoft Word（或非 Windows），跳过真实 Word GUI 端到端用例")

    def test_drop_word_style_docx_opens_a4_then_double_click_edit_and_save(
        self, qapp, window, hooks, monkeypatch, workdir
    ):
        self._require_real_word(monkeypatch)
        docx_path = build_word_style_docx(os.path.join(workdir, "Word 风格 季度报告.docx"))
        pdf_path = os.path.join(workdir, "Word 风格 季度报告.pdf")

        drop_paths(window, qapp, docx_path)

        assert os.path.isfile(pdf_path), "拖入 Word 风格 DOCX 应自动转换生成同名 PDF"
        assert window.document.is_open
        assert window.document.path == os.path.abspath(pdf_path)
        assert window.document.is_dirty is False
        assert QApplication.overrideCursor() is None, "转换结束后应恢复等待光标"
        assert hooks.errors == [], f"真实 Word 转换不应报错：{hooks.errors}"
        status = window._status_label.text()
        assert "Word 风格 季度报告.docx" in status and pdf_path in status, status
        assert "转为 PDF 并打开" in status and "共 " in status, status

        # 真实 Word 导出应为 A4（约 595×842），而不是 PyMuPDF 回退的 400×600
        with pymupdf.open(pdf_path) as pdf:
            rect = pdf[0].rect
            assert rect.width > 550 and rect.height > 780, f"应按 Word A4 页面导出：{rect}"
            assert 585 <= rect.width <= 605 and 830 <= rect.height <= 850, \
                f"Word 导出的 A4 尺寸异常（约 595×842）：{rect}"
            page_text = squashed(pdf[0].get_text())
        expected_texts = (
            WORD_STYLE_HEADING,
            *WORD_STYLE_PARAGRAPHS,
            *[cell for row in WORD_STYLE_TABLE for cell in row],
            WORD_STYLE_TAIL,
        )
        for keyword in expected_texts:
            assert squashed(keyword) in page_text, f"Word 导出 PDF 缺少文字：{keyword}"
        assert docx_convert.is_converted_pdf(pdf_path)

        # 应用内已打开同一 A4 页面，文字可被识别
        app_text = squashed(window.document.page_text(0))
        assert squashed(WORD_STYLE_HEADING) in app_text
        assert squashed(WORD_STYLE_PARAGRAPHS[0]) in app_text

        # 双击 Word 导出的原文 → 改文字 → 保存 → 重开校验
        select_tool(window, qapp)
        target = text_object(window, WORD_STYLE_HEADING)
        cx, cy = rect_center(target.rect)
        hooks.edit_text_calls.clear()
        replacement = "修订后的报告标题XYZ"
        hooks.edit_text_options = {"text": replacement}
        double_click(window, qapp, cx, cy)

        assert hooks.edit_text_calls, "Word 导出 PDF 中双击文字应弹改字对话框"
        assert WORD_STYLE_HEADING in hooks.edit_text_calls[-1]["old_text"]
        assert window.document.undo_depth == 1
        assert window.document.is_dirty is True
        edited_text = squashed(window.document.page_text(0))
        assert replacement in edited_text
        assert squashed(WORD_STYLE_HEADING) not in edited_text
        assert squashed(WORD_STYLE_PARAGRAPHS[0]) in edited_text

        assert window.save() is True
        qapp.processEvents()
        assert window.document.is_dirty is False
        with pymupdf.open(pdf_path) as saved:
            assert saved[0].rect.width > 550 and saved[0].rect.height > 780
            saved_text = squashed(saved[0].get_text())
            assert replacement in saved_text
            assert squashed(WORD_STYLE_HEADING) not in saved_text
            assert squashed(WORD_STYLE_TABLE[1][0]) in saved_text
        assert docx_convert.is_converted_pdf(pdf_path), "编辑保存后仍应保留转换产物标记"

    def test_drop_word_style_docx_twice_overwrites_same_pdf_without_copies(
        self, qapp, window, hooks, monkeypatch, workdir
    ):
        self._require_real_word(monkeypatch)
        docx_path = build_word_style_docx(os.path.join(workdir, "Word 风格 重复拖入.docx"))
        pdf_path = os.path.join(workdir, "Word 风格 重复拖入.pdf")

        drop_paths(window, qapp, docx_path)
        assert os.path.isfile(pdf_path) and docx_convert.is_converted_pdf(pdf_path)
        with pymupdf.open(pdf_path) as pdf:
            assert pdf[0].rect.width > 550 and pdf[0].rect.height > 780

        drop_paths(window, qapp, docx_path)
        assert sorted(os.listdir(workdir)) == ["Word 风格 重复拖入.docx", "Word 风格 重复拖入.pdf"], \
            f"重复拖入同一 Word 风格 DOCX 不应新增副本：{os.listdir(workdir)}"
        assert window.document.path == os.path.abspath(pdf_path)
        assert window.document.is_dirty is False
        assert hooks.errors == [] and hooks.ask_save_calls == []
        with pymupdf.open(pdf_path) as pdf:
            assert pdf[0].rect.width > 550 and pdf[0].rect.height > 780
            assert squashed(WORD_STYLE_PARAGRAPHS[1]) in squashed(pdf[0].get_text())
