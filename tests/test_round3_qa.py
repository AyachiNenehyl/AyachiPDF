"""第 3 轮 QA 独立验证（v1.2.0 选择工具：点选 / 拖动 / 框选 / 删除 / 微调）。

本文件由 QA 独立编写，与工程师的 ``tests/test_round3.py`` 相互独立：

- 核心层：实时编辑（live edit）安全性、保存点（脏标记）语义、加密文档、
  旧的无标记内容、第三方批注防护、重复页对象隔离（BUG-1 回归）；
- GUI 层：全部通过 ``QTest`` 真实鼠标 / 键盘事件操作画布（点选、拖动、框选、
  删除、微调、Esc 取消），并做**像素级**校验（旧位置无残留、新位置有内容）、
  缩放 / 滚动后的坐标命中、旋转页面对齐、多页隔离、保存重开后再次移动 / 删除；
- 视觉检查：截图保存到 ``tests/_tmp/qa_*.png``；
- 回归：README / 版本号 / 品牌署名一致性。

说明：模态对话框由 ``conftest.hooks`` 桩替代；所有写入都在 ``workdir`` 内。
"""

from __future__ import annotations

import os
import time

import pymupdf
import pytest
from PySide6.QtCore import QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from helpers import (
    PROJECT_ROOT,
    SAMPLE_ENC,
    SAMPLE_ZH,
    STAMP_PNG,
    make_numbered_pdf,
    make_transparent_annotation_pdf,
)
from pdf_editor.core import annotations, overlays
from pdf_editor.core.document import PdfDocument, PdfError
from pdf_editor.core.overlays import MovableObject

TEXT_BOX = (90.0, 500.0, 270.0, 560.0)      # 文字工具单击放置的文本框（默认 180x60）
TEXT_LABEL = "拖动我"
TMP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp")


# ======================================================================
# 真实鼠标 / 键盘操作辅助（全部走 QTest，不直接调用内部方法）
# ======================================================================
def canvas_point(window, page_index: int, x_pt: float, y_pt: float) -> QPoint:
    """页面坐标（pt，显示坐标）→ 画布控件坐标（像素）。"""
    canvas = window._page_view.canvas()
    rects = canvas.page_rects()
    assert page_index < len(rects), "页面尚未完成布局"
    rect = rects[page_index]
    zoom = window._page_view.zoom()
    return QPoint(int(round(rect.x() + x_pt * zoom)), int(round(rect.y() + y_pt * zoom)))


def press_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    """在页面坐标 (x, y) 处按下左键。"""
    canvas = window._page_view.canvas()
    QTest.mousePress(canvas, Qt.LeftButton, modifier, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def move_canvas(window, page_index: int, x: float, y: float) -> None:
    """把鼠标移动到页面坐标 (x, y)。"""
    canvas = window._page_view.canvas()
    QTest.mouseMove(canvas, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def release_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    """在页面坐标 (x, y) 处松开左键。"""
    canvas = window._page_view.canvas()
    QTest.mouseRelease(canvas, Qt.LeftButton, modifier, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def click_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    """在页面坐标 (x, y) 处完成一次点击。"""
    press_canvas(window, page_index, x, y, modifier)
    release_canvas(window, page_index, x, y, modifier)


def drain_events(rounds: int = 2, pause: float = 0.005) -> None:
    """开始一次真实鼠标拖动前，把挂起的布局 / 滚动恢复定时器跑完。

    ``QTest.mouseMove`` 在 Windows 上走真实光标位置（全局坐标映射回控件）：若按下与
    移动之间滚动条被异步的 ``PageView._restore_offset`` 改掉，控件收到的局部坐标会
    整体平移，模拟拖动看起来像“瞬移”（曾观察到 1 次偶发：重试拖动落点完全不对）。
    这里在拖动开始前把事件队列排空，避免测试自身与异步布局/滚动恢复的时序抖动。
    """
    app = QApplication.instance()
    if app is None:
        return
    for _ in range(rounds):
        app.processEvents()
        time.sleep(pause)
    app.processEvents()


def drag_canvas(window, page_index: int, x0: float, y0: float, x1: float, y1: float,
                steps: int = 8, modifier=Qt.NoModifier) -> None:
    """从 (x0, y0) 拖动到 (x1, y1)（页面坐标，pt），中途分 ``steps`` 步。"""
    drain_events()
    press_canvas(window, page_index, x0, y0, modifier)
    for i in range(1, steps + 1):
        move_canvas(window, page_index, x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps)
    release_canvas(window, page_index, x1, y1, modifier)


def settle(qapp, rounds: int = 3) -> None:
    """把挂起的 ``QTimer.singleShot(0, ...)``（缩放 / 刷新后的滚动恢复）跑完。

    ``PageView.set_zoom`` / ``refresh`` 都用 ``singleShot(0)`` 异步恢复滚动位置，
    若在定时器触发前就取坐标，可能拿到布局更新前的中间状态（偶发坐标偏移）。
    """
    for _ in range(rounds):
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()


def key_click(widget, key, modifier=Qt.NoModifier) -> None:
    """向控件发送一次按键。"""
    QTest.keyClick(widget, key, modifier)
    QApplication.processEvents()


def open_path(qapp, window, path: str) -> bool:
    """打开文件并处理事件。"""
    ok = window.open_path(path)
    qapp.processEvents()
    return ok


def insert_text(window, hooks, qapp, x: float, y: float, text: str = TEXT_LABEL,
                page_index: int = 0) -> None:
    """文字工具在页面坐标 (x, y) 处单击插入一段文字。"""
    hooks.text_input = text
    window._set_tool("text")
    qapp.processEvents()
    click_canvas(window, page_index, x, y)
    qapp.processEvents()


def insert_image(window, qapp, x0: float = 320, y0: float = 620,
                 x1: float = 470, y1: float = 700, page_index: int = 0) -> None:
    """图片工具拖出区域插入图片。"""
    window._tools.set_image_path(STAMP_PNG)
    window._set_tool("image")
    qapp.processEvents()
    drag_canvas(window, page_index, x0, y0, x1, y1)
    qapp.processEvents()


def add_highlight(window, qapp, x0: float, y0: float, x1: float, y1: float,
                  page_index: int = 0) -> None:
    """高亮工具拖过文字区域添加高亮批注。"""
    window._set_tool("highlight")
    qapp.processEvents()
    drag_canvas(window, page_index, x0, y0, x1, y1)
    qapp.processEvents()


def select_tool(window, qapp) -> None:
    """切换到“选择/浏览”工具。"""
    window._set_tool("select")
    qapp.processEvents()


def objects_of(window, page_index: int = 0) -> list[MovableObject]:
    """当前文档某页的可移动对象。"""
    return overlays.list_movable_objects(window.document.doc, page_index)


def by_kind(window, kind: str, page_index: int = 0) -> list[MovableObject]:
    """按 kind 过滤某页的可移动对象。"""
    return [obj for obj in objects_of(window, page_index) if obj.kind == kind]


def one_object(window, kind: str = overlays.OVERLAY_TEXT, page_index: int = 0) -> MovableObject:
    """取指定 kind 的唯一对象。"""
    items = by_kind(window, kind, page_index)
    assert len(items) == 1, f"期望恰好 1 个 {kind} 对象，实际 {len(items)}"
    return items[0]


def rendered_block_rect(doc: PdfDocument, keyword: str, page_index: int = 0) -> pymupdf.Rect:
    """实际渲染文字块矩形（未旋转页面坐标 / base 坐标）。"""
    for block in doc.page(page_index).get_text("blocks"):
        if keyword in "".join(str(block[4]).split()):
            return pymupdf.Rect(block[:4])
    raise AssertionError(f"渲染结果里找不到文字：{keyword}")


def display_block_rect(doc: PdfDocument, keyword: str, page_index: int = 0) -> pymupdf.Rect:
    """实际渲染文字块矩形换算到显示坐标（含页内旋转）。"""
    page = doc.page(page_index)
    base = rendered_block_rect(doc, keyword, page_index)
    if not int(page.rotation):
        return base
    return (base * page.rotation_matrix).normalize()


# ======================================================================
# 像素比较辅助（纯 Python；只取需要的区域，行级 bytes 比较很快）
# ======================================================================
def render_rgb(doc: PdfDocument, page_index: int = 0, zoom: float = 1.0):
    """渲染某页，返回 (RGB 字节串, 宽度, 高度)。"""
    pix = doc.render_page(page_index, zoom)
    return bytes(pix.samples), pix.width, pix.height


def region_differs(a: bytes, b: bytes, width: int, x0: int, y0: int, x1: int, y1: int,
                   threshold: int = 12) -> bool:
    """两块图像在给定区域内是否存在“明显”不同的像素。

    逐行先做字节相等快路径；不等时按像素比较三个通道的绝对差之和，超过 ``threshold``
    才算不同（MuPDF 在页面存在批注时页面边缘像素会有 ±1 的抗锯齿差异，需要容差）。
    """
    for y in range(max(0, int(y0)), int(y1)):
        left = max(0, int(x0))
        i0 = (y * width + left) * 3
        i1 = (y * width + int(x1)) * 3
        if a[i0:i1] == b[i0:i1]:
            continue
        for i in range(i0, i1 - 2, 3):
            if abs(a[i] - b[i]) + abs(a[i + 1] - b[i + 1]) + abs(a[i + 2] - b[i + 2]) > threshold:
                return True
    return False


def rect_px(rect, zoom: float = 1.0, pad: int = 2):
    """页面坐标矩形 → 像素矩形（整数，向外扩 pad）。"""
    x0, y0, x1, y1 = rect
    return (int(x0 * zoom) - pad, int(y0 * zoom) - pad,
            int(x1 * zoom) + pad, int(y1 * zoom) + pad)


def region_has_content(a: bytes, baseline: bytes, width: int, rect, zoom: float = 1.0,
                       pad: int = 2) -> bool:
    """区域内渲染结果与基线有差异（说明区域内有内容）。"""
    x0, y0, x1, y1 = rect_px(rect, zoom, pad)
    return region_differs(a, baseline, width, x0, y0, x1, y1)


def region_is_clean(a: bytes, baseline: bytes, width: int, rect, zoom: float = 1.0,
                    pad: int = 2) -> bool:
    """区域内渲染结果与基线完全一致（说明没有残留）。"""
    x0, y0, x1, y1 = rect_px(rect, zoom, pad)
    return not region_differs(a, baseline, width, x0, y0, x1, y1)


# ======================================================================
# 核心层辅助
# ======================================================================
def add_tagged_text(doc: PdfDocument, box=(90.0, 300.0, 270.0, 360.0), text: str = "核心文字") -> str:
    """在 0 页写入一个带对象标记的文字框，返回对象 id。"""
    with doc.edit() as d:
        page = d[0]
        before = overlays.content_xrefs(page)
        ok = annotations.add_text_box(page, pymupdf.Rect(*box), text,
                                     font_label="微软雅黑", fontsize=16)
        assert ok, "文字写入失败"
        oid = overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_TEXT,
                                       rect_base=pymupdf.Rect(*box), label=f"文字：{text}")
        assert oid, "未写入对象标记"
    return oid


def add_tagged_image(doc: PdfDocument, box=(300.0, 300.0, 430.0, 380.0)) -> str:
    """在 0 页插入一张带对象标记的图片，返回对象 id。"""
    with doc.edit() as d:
        page = d[0]
        before = overlays.content_xrefs(page)
        ok = annotations.insert_image_file(page, pymupdf.Rect(*box), STAMP_PNG)
        assert ok, "图片插入失败"
        oid = overlays.tag_new_overlay(page, before, kind=overlays.OVERLAY_IMAGE,
                                       rect_base=pymupdf.Rect(*box), label="图片：stamp.png")
        assert oid, "未写入对象标记"
    return oid


def overlay_objects(doc: PdfDocument, page_index: int = 0) -> list[MovableObject]:
    """某页的 overlay 对象（内容流）。"""
    return [obj for obj in overlays.list_movable_objects(doc.doc, page_index)
            if obj.source == overlays.SOURCE_OVERLAY]


def annot_objects(doc: PdfDocument, page_index: int = 0) -> list[MovableObject]:
    """某页的本软件批注对象。"""
    return [obj for obj in overlays.list_movable_objects(doc.doc, page_index)
            if obj.source == overlays.SOURCE_ANNOT]


# ======================================================================
# 1. 实时编辑（live edit）API 安全性
# ======================================================================
class TestLiveEditApi:
    def test_guards_during_live_edit(self, workdir):
        """live 期间 edit() 抛错、undo/redo 返回 False、重复 begin 返回 False。"""
        doc = PdfDocument()
        doc.new_blank()
        add_tagged_text(doc)
        obj = overlay_objects(doc)[0]
        depth = doc.undo_depth

        assert doc.begin_live_edit() is True
        assert doc.is_live_editing
        assert doc.begin_live_edit() is False, "已在实时编辑中，重复进入应返回 False"
        with pytest.raises(PdfError):
            with doc.edit():
                pass
        assert doc.undo() is False
        assert doc.redo() is False
        # 期间直接改动 + touch：立刻可见（脏 + 版本号变化）
        revision = doc.revision
        assert overlays.move_objects(doc.doc, [obj], 30, 10) == 1
        assert doc.touch_live_edit() is True
        assert doc.touch_live_edit() is True  # 可重复调用
        assert doc.revision > revision
        assert doc.is_dirty
        assert doc.undo_depth == depth, "实时编辑期间不应提前压入撤销栈"
        assert doc.commit_live_edit() is True
        assert not doc.is_live_editing
        assert doc.undo_depth == depth + 1, "一次手势只产生一步撤销"
        assert not doc.commit_live_edit(), "重复 commit 应返回 False"
        assert doc.touch_live_edit() is False, "非实时编辑期间 touch 无效"
        assert doc.cancel_live_edit() is False

    def test_commit_without_change_is_noop(self, workdir):
        """没 touch 过就 commit：不占撤销步、不清空重做栈、不改脏状态。"""
        path = make_numbered_pdf(os.path.join(workdir, "src.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        add_tagged_text(doc)
        doc.save(os.path.join(workdir, "out.pdf"))
        assert not doc.is_dirty
        depth = doc.undo_depth
        assert doc.begin_live_edit()
        assert doc.commit_live_edit() is False
        assert doc.undo_depth == depth
        assert not doc.is_dirty
        assert not doc.is_live_editing

    def test_cancel_restores_everything(self, workdir):
        """cancel：内容、脏标记、撤销栈、保存点标记都回到进入前。"""
        path = make_numbered_pdf(os.path.join(workdir, "src.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        add_tagged_text(doc)
        doc.save(os.path.join(workdir, "out.pdf"))
        assert not doc.is_dirty
        depth = doc.undo_depth
        before = overlay_objects(doc)[0].rect

        assert doc.begin_live_edit()
        assert overlays.move_objects(doc.doc, [overlay_objects(doc)[0]], 60, 40) == 1
        assert doc.touch_live_edit()
        assert doc.is_dirty
        assert overlay_objects(doc)[0].rect != before
        assert doc.cancel_live_edit() is True
        assert not doc.is_dirty, "取消后应回到“与磁盘一致”的干净状态"
        assert doc.undo_depth == depth
        assert overlay_objects(doc)[0].rect == pytest.approx(before, abs=0.01)

    def test_save_marker_semantics_after_live_commit(self, workdir):
        """保存点语义：保存 → 拖动 → 撤销 回干净；重做 回已修改；撤销后再拖动标记前移。"""
        path = make_numbered_pdf(os.path.join(workdir, "src.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        assert not doc.is_dirty
        add_tagged_text(doc)
        assert doc.is_dirty
        doc.save(os.path.join(workdir, "out.pdf"))
        assert not doc.is_dirty
        marker_depth = doc.undo_depth
        assert marker_depth == 1

        # 第 1 次拖动（live）
        assert doc.begin_live_edit()
        assert overlays.move_objects(doc.doc, [overlay_objects(doc)[0]], 20, 10) == 1
        assert doc.touch_live_edit()
        assert doc.commit_live_edit() is True
        assert doc.is_dirty and doc.undo_depth == marker_depth + 1

        # 撤销回保存点 → 干净
        assert doc.undo() is True
        assert not doc.is_dirty, "撤销回到保存时的状态应不再是“已修改”"
        assert doc.undo_depth == marker_depth
        # 重做 → 又变成已修改
        assert doc.redo() is True
        assert doc.is_dirty
        assert doc.undo_depth == marker_depth + 1

        # 撤销到保存点后再做新拖动：原保存点仍可达 → 撤销回干净
        assert doc.undo() is True
        assert not doc.is_dirty
        assert doc.begin_live_edit()
        assert overlays.move_objects(doc.doc, [overlay_objects(doc)[0]], -15, 5) == 1
        assert doc.touch_live_edit()
        assert doc.commit_live_edit() is True
        assert doc.is_dirty and doc.undo_depth == marker_depth + 1
        assert doc.undo() is True
        assert not doc.is_dirty, "保存点未被挤出，撤销应回到干净状态"

        # 再撤销一步（撤掉插入文字）、然后新拖动：保存点进入被清空的重做分支 → 永远回不到干净
        assert doc.undo() is True
        assert doc.undo_depth == 0
        assert doc.is_dirty
        assert doc.begin_live_edit()
        assert doc.touch_live_edit()
        assert doc.commit_live_edit() is True
        assert doc.is_dirty
        assert doc.undo() is True
        assert doc.undo_depth == 0
        assert doc.is_dirty, "干净状态已在被清空的重做分支上，撤销后仍应标记为已修改"

    def test_live_exception_mid_drag_rolls_back(self, workdir, monkeypatch):
        """拖动过程中发生异常：文档回滚、不产生撤销步、不崩溃。"""
        doc = PdfDocument()
        doc.new_blank()
        add_tagged_text(doc)
        depth = doc.undo_depth
        before = overlay_objects(doc)[0].rect
        pixels_before = render_rgb(doc)
        assert doc.begin_live_edit()
        assert overlays.move_objects(doc.doc, [overlay_objects(doc)[0]], 10, 10) == 1
        assert doc.touch_live_edit()
        # 模拟异常：调用方捕获后回滚
        doc.cancel_live_edit()
        assert render_rgb(doc) == pixels_before, "回滚后渲染结果应与拖动前完全一致"
        assert doc.undo_depth == depth
        assert overlay_objects(doc)[0].rect == pytest.approx(before, abs=0.01)


# ======================================================================
# 2. 核心层：加密文档 / 旧内容 / 第三方批注 / 安全性
# ======================================================================
class TestCoreDocuments:
    def test_encrypted_doc_move_delete_save_reopen(self, workdir):
        """加密文档：移动 / 删除对象后保存，可用原密码重开且对象状态正确。"""
        doc = PdfDocument()
        doc.open(SAMPLE_ENC, password="123456")
        assert doc.is_encrypted
        add_tagged_text(doc, box=(80.0, 480.0, 280.0, 540.0), text="机密文字")
        with doc.edit() as d:
            assert annotations.add_highlight(d[0], [pymupdf.Rect(80, 100, 300, 130)])
        text_obj = overlay_objects(doc)[0]
        assert text_obj.rect == pytest.approx((80.0, 480.0, 280.0, 540.0), abs=0.01)

        with doc.edit() as d:
            assert overlays.move_objects(d, [text_obj], 40, 20) == 1
        with doc.edit() as d:
            assert overlays.move_objects(d, annot_objects(doc), 25, 15) == 1
        moved_text = overlay_objects(doc)[0].rect
        assert moved_text == pytest.approx((120.0, 500.0, 320.0, 560.0), abs=0.01)
        moved_annot = annot_objects(doc)[0].rect
        assert moved_annot == pytest.approx((97.9, 113.1, 332.1, 146.9), abs=0.5)

        out = os.path.join(workdir, "enc_moved.pdf")
        doc.save(out)
        doc.close()

        # 独立用 PyMuPDF 打开：仍需密码，且对象在新位置
        raw = pymupdf.open(out)
        assert raw.needs_pass, "保存后应保持加密"
        assert raw.authenticate("123456")
        assert raw.page_count == 3
        rect = None
        for block in raw[0].get_text("blocks"):
            if "机密文字" in "".join(str(block[4]).split()):
                rect = pymupdf.Rect(block[:4])
        assert rect is not None, "保存后文字应仍在"
        # 文字实际渲染位置落在移动后的框内
        assert rect.x0 >= 118 and rect.y0 >= 498, f"文字未移动到新位置：{rect}"
        saved = overlay_objects_from_pdf(raw)
        saved_overlays = [o for o in saved if o.source == overlays.SOURCE_OVERLAY]
        saved_annots = [o for o in saved if o.source == overlays.SOURCE_ANNOT]
        assert len(saved_overlays) == 1, "对象标记应随文件一起保存"
        assert rt(saved_overlays[0].rect) == pytest.approx(rt(moved_text), abs=0.05)
        assert len(saved_annots) == 1 and saved_annots[0].kind == "highlight"
        assert rt(saved_annots[0].rect) == pytest.approx(
            rt(moved_annot), abs=0.5), "高亮批注应随文件保存并保持在移动后的位置"
        raw.close()

        # 用本软件重新打开（原密码）：对象可继续拖动 / 删除
        doc2 = PdfDocument()
        doc2.open(out, password="123456")
        assert doc2.is_encrypted
        obj2 = overlay_objects(doc2)[0]
        assert obj2.rect == pytest.approx(moved_text, abs=0.05)
        with doc2.edit() as d:
            assert overlays.move_objects(d, [obj2], 10, 10) == 1
        assert overlay_objects(doc2)[0].rect == pytest.approx(
            tuple(v + 10 for v in moved_text), abs=0.05)
        with doc2.edit() as d:
            assert overlays.delete_objects(d, overlay_objects(doc2)) == 1
        assert overlay_objects(doc2) == []
        out2 = os.path.join(workdir, "enc_deleted.pdf")
        doc2.save(out2)
        doc2.close()
        raw2 = pymupdf.open(out2)
        assert raw2.authenticate("123456")
        assert "机密文字" not in raw2[0].get_text()
        raw2.close()

    def test_legacy_untagged_content_untouched(self, workdir):
        """旧版本写入的无标记内容：不被识别为可移动对象，也不受移动 / 删除影响。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            page = d[0]
            # 模拟 v1.1 写入的文字（没有对象标记）
            assert annotations.add_text_box(page, pymupdf.Rect(60, 100, 260, 160),
                                            "旧文字", font_label="微软雅黑", fontsize=16)
        assert overlays.list_movable_objects(doc.doc, 0) == [], "无标记内容不应被识别"

        add_tagged_text(doc, box=(60.0, 400.0, 260.0, 460.0), text="新文字")
        objs = overlay_objects(doc)
        assert len(objs) == 1
        old_before = rendered_block_rect(doc, "旧文字")
        with doc.edit() as d:
            assert overlays.move_objects(d, objs, 80, 60) == 1
        assert rt(rendered_block_rect(doc, "旧文字")) == pytest.approx(rt(old_before), abs=0.01), \
            "旧的无标记文字不应被移动"
        with doc.edit() as d:
            assert overlays.delete_objects(d, overlay_objects(doc)) == 1
        assert "旧文字" in doc.page_text(0), "删除新对象不应影响旧内容"

    def test_foreign_annotation_cannot_be_deleted_or_moved(self, workdir):
        """第三方批注：不出现在可移动对象里；即使伪造对象描述也不能删 / 改。"""
        path = make_transparent_annotation_pdf(os.path.join(workdir, "foreign.pdf"))
        doc = PdfDocument()
        doc.open(path)
        assert overlays.list_movable_objects(doc.doc, 0) == []
        with doc.edit() as d:
            assert annotations.add_highlight(d[0], [pymupdf.Rect(80, 300, 300, 330)])
        ours = annot_objects(doc)
        assert len(ours) == 1 and ours[0].kind == "highlight"

        # 伪造一个指向第三方批注的 MovableObject
        page = doc.page(0)
        foreign_xref = None
        for annot in page.annots():
            if not annotations.is_own_mark(annot.info.get("title")):
                foreign_xref = int(annot.xref)
                break
        assert foreign_xref is not None
        fake = MovableObject(
            key=(overlays.SOURCE_ANNOT, 0, "fake"), page_index=0, kind="note",
            label="伪造", rect=(90.0, 190.0, 140.0, 240.0),
            source=overlays.SOURCE_ANNOT, ident="", xref=foreign_xref,
        )
        foreign_rect_before = pymupdf.Rect(
            next(a for a in page.annots() if int(a.xref) == foreign_xref).rect)
        with doc.edit() as d:
            assert overlays.move_objects(d, [fake], 30, 30) == 0, "第三方批注不应被移动"
            assert overlays.delete_objects(d, [fake]) == 0, "第三方批注不应被删除"
        page = doc.page(0)
        still = [a for a in page.annots() if int(a.xref) == foreign_xref]
        assert len(still) == 1, "第三方批注应原样保留"
        assert rt(still[0].rect) == pytest.approx(rt(foreign_rect_before), abs=0.01)

    def test_stale_object_descriptor_is_rejected(self, workdir):
        """xref 漂移 / id 不匹配的旧对象描述：移动、删除都返回 0，且不改动任何内容。"""
        doc = PdfDocument()
        doc.new_blank()
        add_tagged_text(doc)
        add_tagged_text(doc, box=(300.0, 400.0, 480.0, 460.0), text="第二个")
        objs = overlay_objects(doc)
        assert len(objs) == 2
        # 用对象 A 的 xref 配对象 B 的 ident（模拟保存 / 重编号后缓存失效）
        forged = MovableObject(
            key=(overlays.SOURCE_OVERLAY, 0, objs[1].ident), page_index=0, kind="text",
            label="x", rect=objs[1].rect, source=overlays.SOURCE_OVERLAY,
            ident=objs[1].ident, xref=objs[0].xref,
        )
        snapshot = render_rgb(doc)
        with doc.edit() as d:
            assert overlays.move_objects(d, [forged], 20, 20) == 0
            assert overlays.delete_objects(d, [forged]) == 0
        assert render_rgb(doc) == snapshot, "身份校验失败时不应改动文档内容"
        assert len(overlay_objects(doc)) == 2

    def test_delete_last_content_stream_then_continue_editing(self, workdir):
        """页面唯一内容流就是被删对象时：/Contents 变 null，页面仍可渲染并继续编辑。"""
        doc = PdfDocument()
        doc.new_blank()
        page0 = doc.page(0)
        assert overlays.content_xrefs(page0) == [], "空白新页应没有内容流"
        add_tagged_text(doc, box=(80.0, 200.0, 260.0, 260.0))
        assert len(overlays.content_xrefs(doc.page(0))) == 1
        with doc.edit() as d:
            assert overlays.delete_objects(d, overlay_objects(doc)) == 1
        assert overlays.content_xrefs(doc.page(0)) == []
        pix = doc.render_page(0, 1.0)
        assert pix.width > 0 and pix.height > 0
        # 删除后仍能继续插入 / 添加批注 / 撤销重做
        add_tagged_text(doc, box=(80.0, 300.0, 260.0, 360.0), text="再插一次")
        assert len(overlay_objects(doc)) == 1
        with doc.edit() as d:
            assert annotations.add_highlight(d[0], [pymupdf.Rect(80, 300, 260, 330)])
        assert len(annot_objects(doc)) == 1
        assert doc.undo() is True
        assert annot_objects(doc) == [], "撤销应撤掉刚加的批注"
        assert len(overlay_objects(doc)) == 1
        assert doc.undo() is True
        assert overlay_objects(doc) == [], "再撤销应撤掉文字"
        assert doc.redo() is True
        assert len(overlay_objects(doc)) == 1, "重做应恢复文字"
        doc.save(os.path.join(workdir, "null_contents.pdf"))

    def test_duplicated_page_objects_are_independent(self, workdir):
        """复制页面后，两页上的对象应互相独立（移动 / 删除互不影响）。"""
        doc = PdfDocument()
        doc.new_blank()
        add_tagged_text(doc)
        with doc.edit() as d:
            assert annotations.add_highlight(d[0], [pymupdf.Rect(80, 600, 300, 630)])
        doc.duplicate_pages([0])
        assert doc.page_count == 2
        assert len(overlay_objects(doc, 1)) == 1
        page1_before = overlay_objects(doc, 1)[0].rect
        page1_annot_before = annot_objects(doc, 1)[0].rect

        with doc.edit() as d:
            assert overlays.move_objects(d, overlay_objects(doc, 0), 40, 20) == 1
        assert overlay_objects(doc, 1)[0].rect == pytest.approx(page1_before, abs=0.01), \
            "第 1 页移动对象不应影响第 2 页"
        with doc.edit() as d:
            assert overlays.delete_objects(d, annot_objects(doc, 0)) == 1
        assert annot_objects(doc, 1), "第 1 页删除批注不应删掉第 2 页的批注"
        assert annot_objects(doc, 1)[0].rect == pytest.approx(page1_annot_before, abs=0.01)


def rt(rect) -> tuple[float, float, float, float]:
    """把 Rect / 序列归一化为 (x0, y0, x1, y1) 元组（便于与 pytest.approx 比较）。"""
    box = pymupdf.Rect(rect).normalize()
    return (float(box.x0), float(box.y0), float(box.x1), float(box.y1))


def overlay_objects_from_pdf(pdf: pymupdf.Document, page_index: int = 0) -> list[MovableObject]:
    """对裸 ``pymupdf.Document`` 扫描可移动对象（独立校验保存结果用）。"""
    return overlays.list_movable_objects(pdf, page_index)


# ======================================================================
# 3. GUI：真实鼠标点选 / 拖动 / 像素级校验
# ======================================================================
def marks_of(window) -> list[tuple[int, tuple[float, float, float, float]]]:
    """画布当前的选中框（页序号 + 页面坐标矩形元组）。"""
    result = []
    for page_index, rect in window._page_view.canvas().selection_marks():
        result.append((page_index, (rect.x(), rect.y(), rect.right(), rect.bottom())))
    return result


def marks_origin(window) -> list[tuple[int, tuple[float, float]]]:
    """画布选中框的左上角（页序号 + (x, y) 页面坐标）。"""
    return [(page, (rect[0], rect[1])) for page, rect in marks_of(window)]


def press_point(canvas, point: QPoint, modifier=Qt.NoModifier) -> None:
    """在画布坐标 point 处按下左键。"""
    QTest.mousePress(canvas, Qt.LeftButton, modifier, point)
    QApplication.processEvents()


def move_point(canvas, point: QPoint) -> None:
    """把鼠标移动到画布坐标 point。"""
    QTest.mouseMove(canvas, point)
    QApplication.processEvents()


def release_point(canvas, point: QPoint, modifier=Qt.NoModifier) -> None:
    """在画布坐标 point 处松开左键。"""
    QTest.mouseRelease(canvas, Qt.LeftButton, modifier, point)
    QApplication.processEvents()


def drag_points(window, start: QPoint, end: QPoint, steps: int = 10, grab_at: int = -1):
    """按画布像素坐标拖动；``grab_at`` 指定在中途第几步时抓图（返回 QPixmap）。"""
    drain_events()
    canvas = window._page_view.canvas()
    shot = None
    press_point(canvas, start)
    for i in range(1, steps + 1):
        pt = QPoint(int(round(start.x() + (end.x() - start.x()) * i / steps)),
                    int(round(start.y() + (end.y() - start.y()) * i / steps)))
        move_point(canvas, pt)
        if i == grab_at:
            shot = canvas.grab()
    release_point(canvas, end)
    return shot


class TestGuiRealDrag:
    def test_drag_120px_pixels_no_residue_and_single_undo(self, qapp, window, hooks):
        """真实鼠标拖动 120pt/80pt：渲染像素真的搬走、原处无残留、松手只 1 步撤销。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        pixel_base, w, h = render_rgb(window.document, 0)   # 未插入任何对象时的基线
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1

        before = rt(one_object(window).rect)
        block_before = rt(rendered_block_rect(window.document, TEXT_LABEL))
        depth_before = window.document.undo_depth
        pixel_before_drag, _, _ = render_rgb(window.document, 0)

        press_canvas(window, 0, 150, 520)
        for i in range(1, 11):
            move_canvas(window, 0, 150 + 120 * i / 10, 520 + 80 * i / 10)
            if i == 5:
                mid = rt(one_object(window).rect)
                assert mid[0] > before[0] + 40, "拖动过程中对象应实时跟随鼠标"
        release_canvas(window, 0, 270, 600)
        qapp.processEvents()

        after = rt(one_object(window).rect)
        expected = (before[0] + 120, before[1] + 80, before[2] + 120, before[3] + 80)
        assert after == pytest.approx(expected, abs=2.0), f"拖动后位置不对：{after} vs {expected}"

        # 文字仍只出现一次，原有内容完好
        text = window.document.page_text(0)
        assert text.count(TEXT_LABEL) == 1, f"拖动后文字出现次数异常：{text.count(TEXT_LABEL)}"
        assert "示例报告" in text

        # 实际渲染的文字块跟着搬了
        block_after = rt(rendered_block_rect(window.document, TEXT_LABEL))
        assert block_after == pytest.approx(
            (block_before[0] + 120, block_before[1] + 80, block_before[2] + 120, block_before[3] + 80),
            abs=1.5)

        # 像素级：新位置有内容、旧位置与基线完全一致（无残留）
        pixel_after, w2, h2 = render_rgb(window.document, 0)
        assert region_has_content(pixel_after, pixel_base, w2, after), "新位置应出现文字像素"
        assert region_is_clean(pixel_after, pixel_base, w2, before), "原位置不应留有残影"

        # 选中框跟随对象（左上角与页序号；完整几何见 TestGuiSelectionFrame）
        origin = marks_origin(window)
        assert len(origin) == 1 and origin[0][0] == 0
        assert origin[0][1] == pytest.approx(after[:2], abs=0.5)

        # 松手只多一步撤销，且脏标记正确
        assert window.document.undo_depth == depth_before + 1
        assert window.document.is_dirty
        assert "已移动" in window._status_label.text()

        # 一步撤销：位置、渲染、选区全部复位；重做复原
        window.act_undo.trigger()
        qapp.processEvents()
        assert rt(one_object(window).rect) == pytest.approx(before, abs=0.6)
        assert render_rgb(window.document, 0)[0] == pixel_before_drag, "撤销后渲染应与拖动前完全一致"
        assert marks_origin(window)[0][1] == pytest.approx(before[:2], abs=0.6), \
            "撤销后选中框应跟着回到原位置"
        assert len(window._selected_objects) == 1, "撤销不应丢掉选区"
        assert window.document.undo_depth == depth_before

        window.act_redo.trigger()
        qapp.processEvents()
        assert rt(one_object(window).rect) == pytest.approx(after, abs=1.0)
        assert render_rgb(window.document, 0)[0] == pixel_after, "重做后渲染应与拖动结束一致"

    def test_many_small_steps_keep_stream_compact(self, qapp, window, hooks):
        """拖 40 小步：内容流不会无限变长（重复平移是覆盖而非叠加）。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        obj = one_object(window)
        stream_once = len(window.document.doc.xref_stream(obj.xref))

        press_canvas(window, 0, 150, 520)
        for i in range(1, 41):
            move_canvas(window, 0, 150 + 2 * i, 520 + i)
        release_canvas(window, 0, 230, 560)
        qapp.processEvents()

        obj_after = one_object(window)
        stream_after = len(window.document.doc.xref_stream(obj_after.xref))
        assert stream_after < stream_once * 2 + 256, \
            f"内容流疑似叠加膨胀：{stream_once} -> {stream_after}"
        assert window.document.page_text(0).count(TEXT_LABEL) == 1, "反复拖动不应复制文字"
        assert rt(obj_after.rect)[0] > obj.rect[0] + 60
        assert window.document.undo_depth == 2, "40 步拖动仍只算一步撤销（含插入那一步）"

    def test_click_in_place_no_undo_no_dirty(self, qapp, window, hooks, workdir):
        """干净文档里点选 + 原地按下松手：不产生撤销步、不置脏。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        assert not window.document.is_dirty
        insert_text(window, hooks, qapp, 90, 500)
        out = os.path.join(workdir, "saved_for_click.pdf")
        assert window.document.save(out) == out, "另存到临时文件（不能覆盖样例）"
        assert open_path(qapp, window, out)
        assert not window.document.is_dirty and window.document.undo_depth == 0

        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        depth = window.document.undo_depth
        press_canvas(window, 0, 150, 520)
        release_canvas(window, 0, 150, 520)
        assert window.document.undo_depth == depth, "原地点击不应产生撤销步骤"
        assert not window.document.is_dirty, "原地点击不应把文档标记为已修改"
        assert len(window._selected_objects) == 1

    def test_small_jitter_does_not_start_drag(self, qapp, window, hooks):
        """按下后仅移动 2px（< 3px 阈值）再松手：不移动对象、不产生撤销步。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        before = rt(one_object(window).rect)
        depth = window.document.undo_depth
        canvas = window._page_view.canvas()
        pos = canvas_point(window, 0, 150, 520)
        press_point(canvas, pos)
        move_point(canvas, QPoint(pos.x() + 2, pos.y() + 1))
        release_point(canvas, QPoint(pos.x() + 2, pos.y() + 1))
        assert rt(one_object(window).rect) == pytest.approx(before, abs=0.05)
        assert window.document.undo_depth == depth, "抖动不应产生撤销步骤"
        assert "已移动" not in window._status_label.text()

    def test_drag_back_to_start_is_not_a_change(self, qapp, window, hooks):
        """拖出去再原路拖回起点：位置未变 → 不应占用撤销步、不应置脏。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        before = rt(one_object(window).rect)
        depth = window.document.undo_depth
        press_canvas(window, 0, 150, 520)
        for i in range(1, 6):
            move_canvas(window, 0, 150 + 15 * i, 520 + 8 * i)
        for i in range(1, 6):
            move_canvas(window, 0, 225 - 15 * i, 560 - 8 * i)
        release_canvas(window, 0, 150, 520)
        qapp.processEvents()
        assert rt(one_object(window).rect) == pytest.approx(before, abs=1.0)
        assert window.document.undo_depth == depth, \
            "回到原位的手势不应占用撤销步（commit_live_edit 文档承诺“回到原位不占步”）"


class TestGuiEdges:
    def test_drag_clamped_at_page_corners(self, qapp, window, hooks):
        """拖出页面：对象始终被限制在页面内（右下角 / 左上角）。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 390, 770)
        obj = one_object(window)
        assert rt(obj.rect) == pytest.approx((390.0, 770.0, 570.0, 830.0), abs=1.0)
        select_tool(window, qapp)
        click_canvas(window, 0, 480, 800)
        assert len(window._selected_objects) == 1

        # 向右下猛拖 300pt
        drag_canvas(window, 0, 480, 800, 480 + 300, 800 + 300, steps=8)
        after = rt(one_object(window).rect)
        assert after[2] <= 595.28 + 0.01 and after[3] <= 841.89 + 0.01, f"对象越出页面：{after}"
        assert after == pytest.approx((415.28, 781.89, 595.28, 841.89), abs=1.5)

        # 选中框左上角与对象一致
        assert marks_origin(window)[0][1] == pytest.approx(after[:2], abs=0.6)

        # 再向左上猛拖，贴到左上角
        center = ((after[0] + after[2]) / 2, (after[1] + after[3]) / 2)
        drag_canvas(window, 0, center[0], center[1], 0, 0, steps=8)
        after2 = rt(one_object(window).rect)
        assert after2[0] >= -0.01 and after2[1] >= -0.01, f"对象越出页面左上角：{after2}"
        assert after2[0] == pytest.approx(0.0, abs=1.5)
        assert after2[1] == pytest.approx(0.0, abs=1.5)

    def test_group_drag_clamped_uses_single_delta(self, qapp, window, hooks):
        """多选整组拖到边界：整组一起停住，相对位置不变，任何对象都不越界。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 390, 640)     # 文字框 (390,640,570,700)
        insert_image(window, qapp, 420, 600, 540, 660)
        assert len(objects_of(window)) == 2
        select_tool(window, qapp)
        # 框选范围避开样例页原有的表格文字行（y<=488）、原有表格图形（y<=500）与页脚线（y=780），
        # 只框 [380,600]-[590,720] 的空白区域，仅覆盖新插入的文字与图片
        drag_canvas(window, 0, 380, 600, 590, 720, steps=5)   # 框选两个对象
        assert len(window._selected_objects) == 2

        rects_before = sorted(rt(obj.rect) for obj in objects_of(window))
        drag_canvas(window, 0, 480, 650, 480 + 200, 650 + 200, steps=8)

        rects_after = sorted(rt(obj.rect) for obj in objects_of(window))
        deltas = [(b[0] - a[0], b[1] - a[1]) for a, b in zip(rects_before, rects_after)]
        assert deltas[0] == pytest.approx(deltas[1], abs=0.7), f"整组位移应一致：{deltas}"
        assert deltas[0][0] > 1.0 and deltas[0][1] > 1.0, "应至少移动了一点（被边界挡住后停在页内）"
        for rect in rects_after:
            assert rect[0] >= -0.01 and rect[1] >= -0.01
            assert rect[2] <= 595.28 + 0.01 and rect[3] <= 841.89 + 0.01
        # 相对位置不变
        gap_before = rects_before[1][0] - rects_before[0][0], rects_before[1][1] - rects_before[0][1]
        gap_after = rects_after[1][0] - rects_after[0][0], rects_after[1][1] - rects_after[0][1]
        assert gap_after == pytest.approx(gap_before, abs=0.7)
        assert window.document.undo_depth == 3, "框选不动文档；插入 2 次 + 拖动 1 步 = 3"

    def test_nudge_multiselect_and_boundary(self, qapp, window, hooks):
        """方向键微调：多选一起动；Shift 10pt；顶到边界后不再动、也不产生撤销步。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        insert_image(window, qapp, 320, 620, 470, 700)
        select_tool(window, qapp)
        # 框选范围避开样例页原有表格文字行（y<=488），只覆盖新插入的两个对象
        # 起手 y=505：避开第 6 轮新增的原有表格图形 bbox（y<=500），否则按下点落在图形上会变成拖动
        drag_canvas(window, 0, 80, 505, 520, 730, steps=5)   # 框选两个对象
        assert len(window._selected_objects) == 2
        rects_before = sorted(rt(obj.rect) for obj in objects_of(window))
        depth = window.document.undo_depth
        canvas = window._page_view.canvas()

        key_click(canvas, Qt.Key_Right)
        rects = sorted(rt(obj.rect) for obj in objects_of(window))
        for old, new in zip(rects_before, rects):
            assert new == pytest.approx((old[0] + 1, old[1], old[2] + 1, old[3]), abs=0.05), \
                "方向键应移动全部选中对象 1pt"
        rects_mid = rects
        key_click(canvas, Qt.Key_Down, Qt.ShiftModifier)
        rects = sorted(rt(obj.rect) for obj in objects_of(window))
        for old, new in zip(rects_mid, rects):
            assert new == pytest.approx((old[0], old[1] + 10, old[2], old[3] + 10), abs=0.05), \
                "Shift + 方向键应移动 10pt"
        assert window.document.undo_depth == depth + 2, "每次微调各算一步撤销"

        # 一路按 Shift + Right 顶到右边界：任何时刻都不能越界，最终停在右边界
        for _ in range(30):
            key_click(canvas, Qt.Key_Right, Qt.ShiftModifier)
            current = sorted(rt(o.rect) for o in objects_of(window))
            assert all(r[2] <= 595.28 + 0.01 for r in current), f"微调越界：{current}"
        stopped = sorted(rt(o.rect) for o in objects_of(window))
        assert max(r[2] for r in stopped) == pytest.approx(595.28, abs=0.6), \
            f"连续微调应停在右边界：{stopped}"

    def test_nudge_and_drag_at_boundary_do_not_add_undo_steps(self, qapp, window, hooks):
        """对象已贴右边界时：继续按方向键 / 向内向外拖动都不应再产生撤销步骤。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 390, 770)
        select_tool(window, qapp)
        click_canvas(window, 0, 480, 800)
        canvas = window._page_view.canvas()
        for _ in range(8):
            key_click(canvas, Qt.Key_Right, Qt.ShiftModifier)
        rect_at_edge = rt(one_object(window).rect)
        assert rect_at_edge[2] == pytest.approx(595.28, abs=0.6)

        depth = window.document.undo_depth
        for _ in range(5):
            key_click(canvas, Qt.Key_Right, Qt.ShiftModifier)
        assert rt(one_object(window).rect) == rect_at_edge
        assert window.document.undo_depth == depth, "贴着边界按方向键不应再产生撤销步"

        # 直接向外拖，同样不应产生撤销步
        depth = window.document.undo_depth
        drag_canvas(window, 0, 480, 800, 590, 800, steps=6)
        assert rt(one_object(window).rect) == rect_at_edge
        assert window.document.undo_depth == depth, "贴着边界向外拖不应产生撤销步"


# ======================================================================
# 4. 选中框几何（BUG-2 取证）
# ======================================================================
class TestGuiSelectionFrame:
    def test_selection_frame_matches_object_box(self, qapp, window, hooks):
        """选中框几何应与对象包围盒完全一致（文字 / 图片 / 批注）。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        insert_image(window, qapp, 320, 620, 470, 700)
        add_highlight(window, qapp, 60, 382, 300, 400)
        select_tool(window, qapp)
        for kind in ("text", "image", "highlight"):
            obj = one_object(window, kind)
            cx = (obj.rect[0] + obj.rect[2]) / 2
            cy = (obj.rect[1] + obj.rect[3]) / 2
            click_canvas(window, 0, cx, cy)
            assert len(window._selected_objects) == 1, f"没能选中 {kind}"
            marks = marks_of(window)
            assert len(marks) == 1 and marks[0][0] == 0
            assert marks[0][1] == pytest.approx(rt(obj.rect), abs=0.5), \
                f"{kind} 选中框几何错误：{marks[0][1]} vs {rt(obj.rect)}"


# ======================================================================
# 5. 框选（橡皮筋）
# ======================================================================
class TestGuiRubberBand:
    def test_rubber_band_selects_text_image_annot_then_group_drag(self, qapp, window, hooks):
        """空白拖动框选：一次选中文字 + 图片 + 高亮批注，再整组拖动。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        insert_image(window, qapp, 320, 620, 470, 700)
        # 高亮放在新文字上（空白区域），框选范围即可避开样例页原有表格文字行
        add_highlight(window, qapp, 100, 520, 260, 545)
        select_tool(window, qapp)
        assert len(objects_of(window)) == 3
        assert window.document.undo_depth == 3  # 三次插入

        # 起手 y=505：避开新增的原有表格图形 bbox（y<=500）
        drag_canvas(window, 0, 20, 505, 500, 730, steps=6)
        assert len(window._selected_objects) == 3, "框选应同时选中文字 / 图片 / 批注"
        assert {o.kind for o in window._selected_objects} == {"text", "image", "highlight"}
        assert "已选中 3 个对象" in window._status_label.text()
        assert len(marks_of(window)) == 3
        assert all(page == 0 for page, _rect in marks_of(window))
        assert window.document.undo_depth == 3, "框选本身不应产生撤销步骤"

        before = sorted(rt(obj.rect) for obj in objects_of(window))
        text_rect = one_object(window, "text").rect
        drag_canvas(window, 0, (text_rect[0] + text_rect[2]) / 2, (text_rect[1] + text_rect[3]) / 2,
                    (text_rect[0] + text_rect[2]) / 2 + 40, (text_rect[1] + text_rect[3]) / 2 + 30,
                    steps=6)
        after = sorted(rt(obj.rect) for obj in objects_of(window))
        for old, new in zip(before, after):
            assert new == pytest.approx(tuple(v + d for v, d in zip(old, (40, 30, 40, 30))), abs=1.5), \
                "整组对象应使用同一位移"
        assert len(window._selected_objects) == 3, "整组拖动后应保持多选"
        assert window.document.undo_depth == 4, "整组拖动只产生一步撤销"

    def test_shift_rubber_band_appends_and_empty_band_clears(self, qapp, window, hooks):
        """Shift + 框选追加；Shift + 空框不清空；普通空框清空。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        insert_image(window, qapp, 320, 620, 470, 700)
        select_tool(window, qapp)

        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1

        # Shift + 框选只覆盖图片
        drag_canvas(window, 0, 300, 600, 500, 720, steps=5, modifier=Qt.ShiftModifier)
        assert len(window._selected_objects) == 2, "Shift + 框选应追加"
        kinds = {o.kind for o in window._selected_objects}
        assert kinds == {"text", "image"}

        # Shift + 空框（样例页 220~340 的空白区域，不含任何原有文字 / 新对象）：保持原选区
        drag_canvas(window, 0, 200, 240, 300, 300, steps=4, modifier=Qt.ShiftModifier)
        assert len(window._selected_objects) == 2, "Shift + 空框不应清空选择"

        # 普通空框：清空
        drag_canvas(window, 0, 200, 240, 300, 300, steps=4)
        assert window._selected_objects == []
        assert marks_of(window) == []
        assert "已取消选择" in window._status_label.text()

    def test_rubber_band_started_outside_page_changes_nothing(self, qapp, window, hooks):
        """从页面外（左侧空白 / 页间空隙）起手拖动：不崩溃、不改变选区、不选中任何对象。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1

        canvas = window._page_view.canvas()
        rect0 = canvas.page_rects()[0]
        # 左侧画布空白（页面矩形之外）
        left_pt = QPoint(int(rect0.left()) - 8, int(rect0.top()) + 200)
        assert left_pt.x() >= 0
        press_point(canvas, left_pt)
        move_point(canvas, QPoint(left_pt.x() + 300, left_pt.y() + 260))
        release_point(canvas, QPoint(left_pt.x() + 300, left_pt.y() + 260))
        assert len(window._selected_objects) == 1, "页面外起手不应改变选区"
        assert len(objects_of(window)) == 1

        # 第 1 页与第 2 页之间的空隙
        gap_pt = QPoint(int(rect0.center().x()), int(rect0.bottom()) + 6)
        press_point(canvas, gap_pt)
        move_point(canvas, QPoint(gap_pt.x() + 60, gap_pt.y() + 120))
        release_point(canvas, QPoint(gap_pt.x() + 60, gap_pt.y() + 120))
        assert len(window._selected_objects) == 1, "页间空隙起手不应改变选区"
        assert window._page_view.current_page() == 0

    def test_rubber_band_dragged_beyond_page_edge(self, qapp, window, hooks):
        """框选拖出页面边界（右侧 / 下方之外）：仍正确选中页面内相交对象。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        # 放在页面右侧空白区（避开原有表格 / 页脚文字行），框选起来只命中这两个新对象
        insert_text(window, hooks, qapp, 390, 500)
        insert_image(window, qapp, 400, 620, 550, 700)
        select_tool(window, qapp)
        canvas = window._page_view.canvas()
        rect0 = canvas.page_rects()[0]
        # 起手 y=505：避开新增的原有表格图形 bbox（y<=500）
        start = canvas_point(window, 0, 380, 505)
        end = QPoint(int(rect0.right()) + 140, int(rect0.bottom()) + 60)
        press_point(canvas, start)
        for i in (2, 4, 6, 8, 10):
            move_point(canvas, QPoint(start.x() + (end.x() - start.x()) * i // 10,
                                      start.y() + (end.y() - start.y()) * i // 10))
        release_point(canvas, end)
        # 拖到页面右下方之外：覆盖页面内的新文字、新图片，以及横跨页面的原有页脚线条图形
        assert len(window._selected_objects) == 3, "拖出页面边界也应选中页面内对象"
        assert {o.kind for o in window._selected_objects} == {"text", "image", "shape"}

    def test_rubber_band_does_not_cross_pages(self, qapp, window, hooks, workdir):
        """多页文档：框选只在起手页生效，跨页拖动不会选中其它页的对象。"""
        path = make_numbered_pdf(os.path.join(workdir, "pages.pdf"), count=3)
        assert open_path(qapp, window, path)
        insert_text(window, hooks, qapp, 90, 500, text="第一页")
        window.goto_page(1)
        qapp.processEvents()
        insert_text(window, hooks, qapp, 90, 500, text="第二页", page_index=1)
        select_tool(window, qapp)
        assert len(objects_of(window, 0)) == 1 and len(objects_of(window, 1)) == 1

        canvas = window._page_view.canvas()
        r1 = canvas.page_rects()[1]
        start = canvas_point(window, 0, 20, 400)
        end = QPoint(int(r1.center().x()), int(r1.center().y()))   # 终点落在第 2 页上
        press_point(canvas, start)
        for i in range(1, 9):
            move_point(canvas, QPoint(int(start.x() + (end.x() - start.x()) * i / 8),
                                      int(start.y() + (end.y() - start.y()) * i / 8)))
        release_point(canvas, end)
        assert [o.page_index for o in window._selected_objects] == [0], \
            "框选应只选中起手页（第 1 页）的对象"
        assert all(page == 0 for page, _r in marks_of(window))

        # 在第 2 页内框选：只选第 2 页对象
        window.goto_page(1)
        qapp.processEvents()
        drag_canvas(window, 1, 20, 400, 320, 620, steps=5)
        assert [o.page_index for o in window._selected_objects] == [1]
        assert len(objects_of(window, 0)) == 1, "第 1 页对象不应受影响"


# ======================================================================
# 6. 缩放 / 滚动后的坐标映射
# ======================================================================
class TestGuiZoomAndScroll:
    @pytest.mark.parametrize("zoom", [0.5, 1.5])
    def test_zoom_hit_and_drag_in_page_units(self, qapp, window, hooks, zoom):
        """缩放到 50% / 150%：点选命中与拖动位移都按页面 pt 正确换算。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        window._set_zoom(zoom)
        settle(qapp)
        assert window._page_view.canvas().zoom() == pytest.approx(zoom)

        canvas = window._page_view.canvas()
        cp = canvas_point(window, 0, 150, 520)
        viewport = window._page_view.viewport()
        assert canvas.mapFrom(viewport, canvas.mapTo(viewport, cp)) == cp, "缩放后坐标换算自相矛盾"

        press_point(canvas, cp)
        release_point(canvas, cp)
        assert len(window._selected_objects) == 1, f"缩放 {zoom} 下点选失败"

        before = rt(one_object(window).rect)
        end = QPoint(cp.x() + 100, cp.y() + 40)
        drag_points(window, cp, end, steps=8)
        after = rt(one_object(window).rect)
        expected = (before[0] + 100 / zoom, before[1] + 40 / zoom,
                    before[2] + 100 / zoom, before[3] + 40 / zoom)
        assert after == pytest.approx(expected, abs=2.5 / zoom + 0.5), \
            f"缩放 {zoom} 下拖动位移不对：{after} vs {expected}"

    def test_scrolled_view_hit_and_drag(self, qapp, window, hooks, workdir):
        """滚动到页面下部后：从视口坐标换算回画布仍能准确命中并拖动。"""
        path = make_numbered_pdf(os.path.join(workdir, "scroll.pdf"), count=4)
        assert open_path(qapp, window, path)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        window._set_zoom(1.2)
        settle(qapp)

        canvas = window._page_view.canvas()
        viewport = window._page_view.viewport()
        cp = canvas_point(window, 0, 150, 520)
        vbar = window._page_view.verticalScrollBar()
        vbar.setValue(max(0, int(cp.y() - viewport.height() * 0.6)))
        qapp.processEvents()
        assert vbar.value() > 0, "测试前提：页面应已向下滚动"

        vp_pt = canvas.mapTo(viewport, cp)
        assert viewport.rect().contains(vp_pt), "对象应滚动到可见区域内"
        zoom = window._page_view.zoom()
        rect0 = canvas.page_rects()[0]
        assert vp_pt.x() == pytest.approx(
            rect0.x() + 150 * zoom - window._page_view.horizontalScrollBar().value(), abs=1.0)
        assert vp_pt.y() == pytest.approx(rect0.y() + 520 * zoom - vbar.value(), abs=1.0)
        target = canvas.mapFrom(viewport, vp_pt)
        assert target == cp

        press_point(canvas, target)
        release_point(canvas, target)
        assert len(window._selected_objects) == 1, "滚动后点选应命中对象"

        before = rt(one_object(window).rect)
        drag_points(window, target, QPoint(target.x() + 60, target.y() + 30), steps=6)
        after = rt(one_object(window).rect)
        assert after == pytest.approx(
            (before[0] + 60 / zoom, before[1] + 30 / zoom,
             before[2] + 60 / zoom, before[3] + 30 / zoom), abs=2.0 / zoom + 0.5)


# ======================================================================
# 7. 旋转页面：点选 / 拖动视觉对齐
# ======================================================================
class TestGuiRotatedPage:
    @pytest.mark.parametrize("degrees", [90, 180, 270])
    def test_click_and_drag_on_rotated_page(self, qapp, window, hooks, degrees):
        """先插文字再旋转：显示矩形随旋转更新，点选与拖动按显示坐标真实对齐。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        window.rotate_pages(degrees)
        settle(qapp)
        assert window.document.page(0).rotation == degrees

        width, height = window.document.page_size(0)
        if degrees in (90, 270):
            assert width > height, "90/270 度旋转后页面宽高应互换"
        obj = one_object(window)
        rect = rt(obj.rect)
        assert 0 <= rect[0] and rect[2] <= width + 0.5
        assert 0 <= rect[1] and rect[3] <= height + 0.5, f"旋转后显示矩形越界：{rect}"

        # 旋转后文字的实际显示位置应落在显示矩形内（换算正确，不只是数值好看）
        drawn = rt(display_block_rect(window.document, TEXT_LABEL))
        assert rect[0] - 1.5 <= drawn[0] and drawn[2] <= rect[2] + 1.5, \
            f"旋转 {degrees} 后文字显示位置与对象框不重合：{drawn} vs {rect}"

        # 点选：点对象显示中心
        cx, cy = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
        click_canvas(window, 0, cx, cy)
        assert len(window._selected_objects) == 1, f"旋转 {degrees} 后点选失败"
        assert marks_origin(window)[0][1] == pytest.approx(rect[:2], abs=0.6)

        # 拖动 (40, 22) 显示 pt：显示矩形与实际文字都要按这个方向移动
        drag_canvas(window, 0, cx, cy, cx + 40, cy + 22, steps=8)
        moved = rt(one_object(window).rect)
        assert moved == pytest.approx(
            (rect[0] + 40, rect[1] + 22, rect[2] + 40, rect[3] + 22), abs=2.5), \
            f"旋转 {degrees} 后拖动方向/距离不对：{moved} vs {rect}"
        drawn_after = rt(display_block_rect(window.document, TEXT_LABEL))
        assert drawn_after == pytest.approx((drawn[0] + 40, drawn[1] + 22,
                                             drawn[2] + 40, drawn[3] + 22), abs=2.5), \
            "旋转后文字实际渲染位置没有跟着鼠标移动"

    def test_rotated_page_annotation_drag(self, qapp, window, hooks):
        """旋转后的高亮批注：点选命中与拖动位移都对齐。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        add_highlight(window, qapp, 60, 382, 300, 400)
        select_tool(window, qapp)
        window.rotate_pages(90)
        settle(qapp)
        obj = one_object(window, "highlight")
        rect = rt(obj.rect)
        cx, cy = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2

        click_canvas(window, 0, cx, cy)
        assert len(window._selected_objects) == 1, "旋转后高亮批注应仍可点选"
        drag_canvas(window, 0, cx, cy, cx + 30, cy - 18, steps=8)
        moved = rt(one_object(window, "highlight").rect)
        assert moved == pytest.approx(
            (rect[0] + 30, rect[1] - 18, rect[2] + 30, rect[3] - 18), abs=3.0)
        assert window.document.undo_depth == 3, "高亮插入 + 旋转 + 拖动 = 3 步"


# ======================================================================
# 8. 批注对象：移动 / 删除 / 面板刷新
# ======================================================================
class TestGuiAnnotations:
    def test_highlight_drag_follows_text_and_pixels(self, qapp, window, hooks):
        """高亮拖到下一行：批注框覆盖到下一行的文字，渲染像素随之平移、原处无残留。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        pixel_plain, width, height = render_rgb(window.document, 0)

        words = window.document.page(0).get_text("words")
        row1 = [pymupdf.Rect(w[:4]) for w in words if 128.0 <= w[1] <= 144.0]
        row2 = [pymupdf.Rect(w[:4]) for w in words if 144.5 <= w[1] <= 160.0]
        assert row1 and row2, "样例第 1 页应有正文两行"
        dy = float(row2[0].y0 - row1[0].y0)
        assert dy > 5

        add_highlight(window, qapp, 34, 129, 112, 146)   # 只覆盖第 1 行左侧两个词
        select_tool(window, qapp)
        annot = one_object(window, "highlight")
        old = rt(annot.rect)
        assert row1[0].y0 <= (old[1] + old[3]) / 2 <= row1[0].y1, "高亮应压在第 1 行文字上"
        assert any(min(old[2], r.x1) - max(old[0], r.x0) > 5 for r in row1), \
            "高亮应覆盖到第 1 行的文字（横向有重叠）"

        click_canvas(window, 0, (old[0] + old[2]) / 2, (old[1] + old[3]) / 2)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].kind == "highlight"

        drag_canvas(window, 0, (old[0] + old[2]) / 2, (old[1] + old[3]) / 2,
                    (old[0] + old[2]) / 2, (old[1] + old[3]) / 2 + dy, steps=8)
        new = rt(one_object(window, "highlight").rect)
        assert new == pytest.approx((old[0], old[1] + dy, old[2], old[3] + dy), abs=1.5)
        new_cy = (new[1] + new[3]) / 2
        assert row2[0].y0 <= new_cy <= row2[0].y1, "移动后高亮应压在第 2 行文字上"
        assert any(min(new[2], r.x1) - max(new[0], r.x0) > 5 for r in row2), \
            "移动后高亮应覆盖到第 2 行的文字（横向有重叠）"
        assert not (row1[0].y0 <= new_cy <= row1[0].y1), "移动后不应还压在第 1 行上"

        # 像素校验：新位置有高亮、原位置恢复成“没有高亮”的基线
        pixel_after, w2, h2 = render_rgb(window.document, 0)
        assert region_has_content(pixel_after, pixel_plain, w2, new), "新位置应有高亮像素"
        # 旧位置与新位置在竖直方向略有重叠（高亮框比文字行略高）：只检查“旧位置独有”的条带
        clean_strip = (old[0], old[1], old[2], new[1] - 1.0)
        assert clean_strip[3] - clean_strip[1] > 4.0
        assert region_is_clean(pixel_after, pixel_plain, w2, clean_strip, pad=0), \
            "原位置不应残留高亮像素"
        assert "已移动" in window._status_label.text()

    def test_delete_annotation_updates_panel(self, qapp, window, hooks):
        """删除选中的批注：批注面板同步刷新，可用 Ctrl+Z 恢复。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        add_highlight(window, qapp, 60, 382, 300, 400)
        hooks.text_input = "便签内容"
        window._set_tool("note")
        qapp.processEvents()
        click_canvas(window, 0, 480, 200)
        qapp.processEvents()
        assert window._annotations.count() == 2
        assert len(annotations.list_annotations(window.document.doc)) == 2

        select_tool(window, qapp)
        annot = one_object(window, "highlight")
        cx, cy = (annot.rect[0] + annot.rect[2]) / 2, (annot.rect[1] + annot.rect[3]) / 2
        click_canvas(window, 0, cx, cy)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].kind == "highlight"

        canvas = window._page_view.canvas()
        key_click(canvas, Qt.Key_Delete)
        assert window._annotations.count() == 1, "批注面板应刷新为 1 条"
        assert [i.kind for i in annotations.list_annotations(window.document.doc)] == ["便签"]
        assert [o.kind for o in objects_of(window)] == ["note"]
        assert window._selected_objects == []

        window.act_undo.trigger()
        qapp.processEvents()
        assert window._annotations.count() == 2, "撤销后批注面板应恢复 2 条"
        assert sorted(o.kind for o in objects_of(window)) == ["highlight", "note"]

    def test_annotation_panel_excludes_inserted_text_and_image(self, qapp, window, hooks):
        """插入的文字 / 图片写入内容流：批注面板与 list_annotations 都不应包含它们。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        insert_image(window, qapp, 320, 620, 470, 700)
        assert window._annotations.count() == 0
        assert annotations.list_annotations(window.document.doc) == []
        assert len(objects_of(window)) == 2
        # 移动后仍不属于批注
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        drag_canvas(window, 0, 150, 520, 200, 560, steps=6)
        assert window._annotations.count() == 0
        assert annotations.list_annotations(window.document.doc) == []


# ======================================================================
# 9. 保存 / 重开 / 脏标记 / 重复插入
# ======================================================================
class TestGuiPersistence:
    def test_save_reopen_then_move_and_delete(self, qapp, window, hooks, workdir):
        """保存（内部 garbage=3）→ 重开：对象仍在且位置正确，可继续移动 / 删除。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        insert_image(window, qapp, 320, 620, 470, 700)
        add_highlight(window, qapp, 60, 382, 300, 400)
        assert window._annotations.count() == 1

        select_tool(window, qapp)
        t = one_object(window, "text").rect
        drag_canvas(window, 0, (t[0] + t[2]) / 2, (t[1] + t[3]) / 2,
                    (t[0] + t[2]) / 2 + 50, (t[1] + t[3]) / 2 + 30, steps=6)
        moved_text = rt(one_object(window, "text").rect)
        assert moved_text == pytest.approx((140.0, 530.0, 320.0, 590.0), abs=2.0)

        target = os.path.join(workdir, "saved_objects.pdf")
        assert window.document.save(target) == target
        window._after_save(target)
        qapp.processEvents()
        assert not window.document.is_dirty

        # 独立用 PyMuPDF 检查落盘结果
        raw = pymupdf.open(target)
        page = raw[0]
        text = page.get_text()
        assert text.count(TEXT_LABEL) == 1, "保存后文字应只出现一次"
        block = next(b for b in page.get_text("blocks") if TEXT_LABEL in "".join(str(b[4]).split()))
        assert pymupdf.Rect(block[:4]).x0 >= moved_text[0] - 1.5, "保存后文字应在新位置"
        marked = [x for x in page.get_contents() if raw.xref_stream(x).startswith(overlays.MARKER_PREFIX)]
        assert len(marked) == 2, "文字 / 图片的对象标记应随文件保存"
        assert len(list(raw[0].annots())) >= 1, "高亮批注应随文件保存"
        assert page.get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False).width > 0
        raw.close()

        # 用主窗口重新打开
        assert open_path(qapp, window, target)
        assert sorted(o.kind for o in objects_of(window)) == ["highlight", "image", "text"]
        assert window._annotations.count() == 1
        reopened = one_object(window, "text").rect
        assert rt(reopened) == pytest.approx(moved_text, abs=0.5)

        # 重开后再次拖动
        select_tool(window, qapp)
        click_canvas(window, 0, (reopened[0] + reopened[2]) / 2, (reopened[1] + reopened[3]) / 2)
        assert len(window._selected_objects) == 1
        drag_canvas(window, 0, (reopened[0] + reopened[2]) / 2, (reopened[1] + reopened[3]) / 2,
                    (reopened[0] + reopened[2]) / 2 + 30, (reopened[1] + reopened[3]) / 2 + 20, steps=6)
        moved_again = rt(one_object(window, "text").rect)
        assert moved_again == pytest.approx(
            (moved_text[0] + 30, moved_text[1] + 20, moved_text[2] + 30, moved_text[3] + 20), abs=2.0)

        # 重开后删除图片：其余对象保留
        img = one_object(window, "image").rect
        click_canvas(window, 0, (img[0] + img[2]) / 2, (img[1] + img[3]) / 2)
        assert len(window._selected_objects) == 1 and window._selected_objects[0].kind == "image"
        key_click(window._page_view.canvas(), Qt.Key_Delete)
        assert by_kind(window, "image") == []
        assert len(objects_of(window)) == 2

        assert window.document.save(target) == target
        window._after_save(target)
        assert open_path(qapp, window, target)
        assert sorted(o.kind for o in objects_of(window)) == ["highlight", "text"]
        assert window.document.page_text(0).count(TEXT_LABEL) == 1

    def test_dirty_semantics_after_save_undo_redo(self, qapp, window, hooks, workdir):
        """保存 → 拖动 → 撤销 / 重做：脏标记在保存点两侧正确翻转。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        assert not window.document.is_dirty
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        drag_canvas(window, 0, 150, 520, 190, 550, steps=6)
        assert window.document.undo_depth == 2
        assert window.document.is_dirty

        target = os.path.join(workdir, "dirty_semantics.pdf")
        assert window.document.save(target) == target
        window._after_save(target)
        qapp.processEvents()
        assert not window.document.is_dirty

        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 1
        assert window.document.is_dirty, "撤销越过保存点应重新标记为已修改"
        window.act_redo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 2
        assert not window.document.is_dirty, "重做回到保存点应恢复干净"

        window.act_undo.trigger()
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 0
        assert window.document.is_dirty
        window.act_redo.trigger()
        window.act_redo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 2
        assert not window.document.is_dirty

    def test_same_text_twice_drag_delete_only_target(self, qapp, window, hooks):
        """同一文本插入两次：拖动 / 删除只影响目标对象。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500, text="相同文字")
        insert_text(window, hooks, qapp, 350, 300, text="相同文字")
        objs = by_kind(window, "text")
        assert len(objs) == 2
        assert window.document.page_text(0).count("相同文字") == 2
        first = rt(objs[0].rect)
        second = rt(objs[1].rect)
        assert first == pytest.approx((90.0, 500.0, 270.0, 560.0), abs=1.0)
        assert second == pytest.approx((350.0, 300.0, 530.0, 360.0), abs=1.0)

        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        drag_canvas(window, 0, 150, 520, 190, 540, steps=6)
        after = sorted(rt(o.rect) for o in by_kind(window, "text"))
        assert after[0] == pytest.approx(
            (first[0] + 40, first[1] + 20, first[2] + 40, first[3] + 20), abs=1.5), \
            "被拖动的那个应移动 (40,20)"
        assert after[1] == pytest.approx(second, abs=1.0), "未选中的同文本对象不应移动"

        # 删除选中的那个（拖动后仍选中）
        key_click(window._page_view.canvas(), Qt.Key_Delete)
        remaining = by_kind(window, "text")
        assert len(remaining) == 1
        assert rt(remaining[0].rect) == pytest.approx(second, abs=0.5), "留下的应是未动的那个"
        assert window.document.page_text(0).count("相同文字") == 1

    def test_same_image_twice_delete_only_target(self, qapp, window, hooks):
        """同一图片插入两次：删除其中一张后，另一张仍在、仍可拖动、原处无残留。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        pixel_plain, width, height = render_rgb(window.document, 0)
        insert_image(window, qapp, 320, 620, 470, 700)
        insert_image(window, qapp, 60, 200, 200, 300)
        imgs = by_kind(window, "image")
        assert len(imgs) == 2
        first = rt(imgs[0].rect)
        second = rt(imgs[1].rect)

        select_tool(window, qapp)
        click_canvas(window, 0, (first[0] + first[2]) / 2, (first[1] + first[3]) / 2)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].kind == "image"
        key_click(window._page_view.canvas(), Qt.Key_Delete)

        remaining = by_kind(window, "image")
        assert len(remaining) == 1
        assert rt(remaining[0].rect) == pytest.approx(second, abs=0.5), "留下的应是另一张图片"

        # 被删图片的区域恢复成基线（无残留像素）
        pixel_after, w2, h2 = render_rgb(window.document, 0)
        assert region_is_clean(pixel_after, pixel_plain, w2, first), "被删图片处不应有残影"
        assert region_has_content(pixel_after, pixel_plain, w2, second), "留下的图片应仍可见"

        # 留下的图片仍可点选并拖动
        click_canvas(window, 0, (second[0] + second[2]) / 2, (second[1] + second[3]) / 2)
        assert len(window._selected_objects) == 1
        drag_canvas(window, 0, (second[0] + second[2]) / 2, (second[1] + second[3]) / 2,
                    (second[0] + second[2]) / 2 + 25, (second[1] + second[3]) / 2 + 15, steps=6)
        moved = rt(one_object(window, "image").rect)
        assert moved == pytest.approx(
            (second[0] + 25, second[1] + 15, second[2] + 25, second[3] + 15), abs=2.0)


# ======================================================================
# 10. 核心层：带 Popup 的便签
# ======================================================================
class TestCorePopupNote:
    def test_note_with_popup_lists_and_deletes_cleanly(self):
        """便签的 /Popup 子批注不被当作可移动对象；删除便签后页面不残留孤立批注。"""
        doc = PdfDocument()
        doc.new_blank()
        with doc.edit() as d:
            assert annotations.add_note(d[0], (300, 300), "带弹窗的便签")
        raw = [tuple(item) for item in doc.page(0).annot_xrefs()]
        assert any(item[1] == 0 for item in raw), "应存在 Text 便签批注"
        assert any(item[1] == 16 for item in raw), "MuPDF 会为便签建立 Popup 子批注（类型 16）"

        movable = annot_objects(doc)
        assert [o.kind for o in movable] == ["note"], "Popup 不应出现在可移动对象里"
        assert len(annotations.list_annotations(doc.doc)) == 1, "Popup 也不应出现在批注列表里"

        with doc.edit() as d:
            assert overlays.delete_objects(d, movable) == 1
        assert [tuple(item) for item in doc.page(0).annot_xrefs()] == [], \
            "删除便签后不应在 /Annots 里残留 Popup"
        assert annotations.list_annotations(doc.doc) == []
        assert doc.render_page(0, 1.0).width > 0

        # 删除后仍可继续添加便签（撤销栈也正常）
        with doc.edit() as d:
            assert annotations.add_note(d[0], (320, 320), "再放一个便签")
        assert [o.kind for o in annot_objects(doc)] == ["note"]
        assert len(annotations.list_annotations(doc.doc)) == 1
        assert doc.undo() is True
        assert annot_objects(doc) == []


# ======================================================================
# 11. 选区在文档变化 / 切换工具 / 出错时的收敛
# ======================================================================
class TestSelectionLifecycle:
    def test_tool_switch_clears_selection_and_delete_key_inert(self, qapp, window, hooks):
        """切换到其它工具后选区清空，Delete / Backspace 不再作用于对象，也不会误删页面。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1

        window._set_tool("text")
        qapp.processEvents()
        assert window._selected_objects == []
        assert marks_of(window) == []

        canvas = window._page_view.canvas()
        key_click(canvas, Qt.Key_Delete)
        key_click(canvas, Qt.Key_Backspace)
        assert len(objects_of(window)) == 1, "文字工具下 Delete 不应删除对象"
        assert window.document.page_count == 6, "任何工具下 Delete 都不应误删页面"

        select_tool(window, qapp)
        key_click(window._page_view.canvas(), Qt.Key_Delete)
        assert window.document.page_count == 6
        assert len(objects_of(window)) == 1, "没有选中对象时 Delete 不应删除任何对象"
        assert window._selected_objects == []
        # 直接调用删除入口也必须有“无选中就什么都不做”的保护
        window._delete_selected_objects()
        qapp.processEvents()
        assert len(objects_of(window)) == 1
        assert window.document.page_count == 6
        assert "没有选中" in window._status_label.text()

    def test_undo_of_insertion_drops_selection(self, qapp, window, hooks):
        """撤销掉被选中对象的插入：选区自动剔除、不崩溃，后续按键安全。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1

        window.act_undo.trigger()
        qapp.processEvents()
        assert objects_of(window) == []
        assert window._selected_objects == []
        assert marks_of(window) == []

        canvas = window._page_view.canvas()
        key_click(canvas, Qt.Key_Delete)
        key_click(canvas, Qt.Key_Left)
        key_click(canvas, Qt.Key_Escape)
        assert window.document.page_count == 6

    def test_delete_page_with_selected_object(self, qapp, window, hooks, workdir):
        """删除含选中对象的页面：选区收敛、不崩溃；撤销后页面回来仍可重新选中。"""
        path = make_numbered_pdf(os.path.join(workdir, "pages.pdf"), count=3)
        assert open_path(qapp, window, path)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1

        hooks.confirm_result = True
        window._thumbnails.select_pages([0])
        window.delete_pages()
        qapp.processEvents()
        assert window.document.page_count == 2
        assert window._selected_objects == []
        assert marks_of(window) == []

        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.page_count == 3
        assert window._selected_objects == []
        assert len(objects_of(window, 0)) == 1, "撤销后第 1 页与对象都应回来"

        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1, "撤销后应能重新选中对象"

    def test_reorder_pages_drops_stale_selection(self, qapp, window, hooks, workdir):
        """页面重排：旧选区（按页序号索引）自动剔除，不崩溃；新页序下仍可正常选中。"""
        path = make_numbered_pdf(os.path.join(workdir, "reorder.pdf"), count=2)
        assert open_path(qapp, window, path)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1

        window._on_pages_reordered([1, 0])
        qapp.processEvents()
        assert window.document.page_count == 2
        assert objects_of(window, 0) == [] and len(objects_of(window, 1)) == 1
        assert window._selected_objects == [], "页序号变化后旧选区应被剔除"
        assert marks_of(window) == []

        window.goto_page(1)
        qapp.processEvents()
        click_canvas(window, 1, 150, 520)
        assert len(window._selected_objects) == 1, "新页序下应能重新选中对象"

    def test_drag_error_rolls_back_and_allows_retry(self, qapp, window, hooks, monkeypatch):
        """拖动过程中 move_objects 抛异常：提示错误、回滚原位、不留撤销步，恢复后仍可拖动。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        before = rt(one_object(window).rect)
        depth = window.document.undo_depth
        dirty_before = window.document.is_dirty

        def boom(*_args, **_kwargs):
            raise RuntimeError("模拟移动失败")

        monkeypatch.setattr(overlays, "move_objects", boom)
        press_canvas(window, 0, 150, 520)
        move_canvas(window, 0, 190, 545)
        assert hooks.errors, "应通过错误对话框回报"
        assert "移动对象失败" in hooks.errors[-1][0]
        assert not window.document.is_live_editing, "异常后必须结束实时编辑状态"
        assert rt(one_object(window).rect) == pytest.approx(before, abs=0.05)
        assert window.document.undo_depth == depth
        assert window.document.is_dirty == dirty_before

        release_canvas(window, 0, 190, 545)
        assert window.document.undo_depth == depth, "松手也不应补记一步撤销"
        assert len(window._selected_objects) == 1, "出错后选区应保留，便于重试"

        # 恢复正常实现后重试拖动
        monkeypatch.undo()
        drag_canvas(window, 0, 150, 520, 200, 550, steps=6)
        assert rt(one_object(window).rect) == pytest.approx(
            (before[0] + 50, before[1] + 30, before[2] + 50, before[3] + 30), abs=2.0)
        assert window.document.undo_depth == depth + 1


# ======================================================================
# 12. 视觉检查（截图）与文档 / 版本一致性
# ======================================================================
class TestVisualAndDocs:
    def test_screenshots_for_visual_review(self, qapp, window, hooks):
        """把选中框、框选橡皮筋、多选、整组拖动、旋转页选区落盘供人工目视检查。"""
        os.makedirs(TMP_DIR, exist_ok=True)
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        insert_image(window, qapp, 320, 620, 470, 700)
        select_tool(window, qapp)
        canvas = window._page_view.canvas()
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1

        grab_rect = QRect(0, 0, min(canvas.width(), 860), min(canvas.height(), 1040))
        shots: dict[str, str] = {}

        def shot(name: str, rect: QRect | None = None) -> str:
            path = os.path.join(TMP_DIR, name)
            assert canvas.grab(rect or grab_rect).save(path), f"截图失败：{path}"
            shots[name] = path
            return path

        shot("qa_select_text.png")

        # 框选进行中（按住不松手截图；范围避开样例页原有表格文字行，只框新对象）
        # 起手 y=505：避开新增的原有表格图形 bbox（y<=500）
        start = canvas_point(window, 0, 80, 505)
        end = canvas_point(window, 0, 520, 730)
        press_point(canvas, start)
        for i in range(1, 6):
            move_point(canvas, QPoint(int(start.x() + (end.x() - start.x()) * i / 6),
                                      int(start.y() + (end.y() - start.y()) * i / 6)))
        shot("qa_rubber_band.png")
        for i in range(6, 9):
            move_point(canvas, QPoint(int(start.x() + (end.x() - start.x()) * i / 9),
                                      int(start.y() + (end.y() - start.y()) * i / 9)))
        release_point(canvas, end)
        assert len(window._selected_objects) == 2, "框选应选中文字与图片"
        shot("qa_multi_selected.png")

        # 整组拖动后截图
        t = one_object(window, "text").rect
        drag_canvas(window, 0, (t[0] + t[2]) / 2, (t[1] + t[3]) / 2,
                    (t[0] + t[2]) / 2 + 60, (t[1] + t[3]) / 2 + 40, steps=6)
        shot("qa_after_group_drag.png")

        # 旋转 90 度后：重新点选并截图
        window.rotate_pages(90)
        qapp.processEvents()
        obj = one_object(window, "text")
        cx, cy = (obj.rect[0] + obj.rect[2]) / 2, (obj.rect[1] + obj.rect[3]) / 2
        key_click(canvas, Qt.Key_Escape)          # 先清掉整组选区
        assert window._selected_objects == []
        click_canvas(window, 0, cx, cy)
        assert len(window._selected_objects) == 1, "旋转后应能再次点选对象"
        r0 = canvas.page_rects()[0]
        rotated_rect = QRect(int(max(0, r0.x())), int(max(0, r0.y())),
                             min(760, max(120, canvas.width() - int(max(0, r0.x())))),
                             min(560, max(120, canvas.height() - int(max(0, r0.y())))))
        shot("qa_rotated_selected.png", rotated_rect)

        for name, path in shots.items():
            assert os.path.getsize(path) > 1500, f"截图内容异常（过小）：{name} = {path}"

    def test_version_docs_and_branding(self, qapp, window):
        """版本号 / README / 工具面板文案 / 作者署名保持一致。"""
        import pdf_editor
        from PySide6.QtWidgets import QLabel

        assert pdf_editor.APP_VERSION == "2.0.2"
        assert pdf_editor.APP_NAME == "AyachiPDF编辑器"
        assert pdf_editor.APP_BRAND_LINE == "本软件由AyachiNenehyl制作"

        with open(os.path.join(PROJECT_ROOT, "README.md"), encoding="utf-8") as handle:
            readme = handle.read()
        assert "2.0.2" in readme and "2.0.0" in readme, "README 应说明 2.0.2 修复与 2.0.0 新功能"
        assert "AyachiNenehyl" in readme, "README 不应丢失作者署名"
        for keyword in ("框选", "拖动", "Delete", "方向键", "Esc", "AYAPDF-OBJ"):
            assert keyword in readme, f"README 缺少“{keyword}”相关说明"

        assert open_path(qapp, window, SAMPLE_ZH)
        window._set_tool("select")
        qapp.processEvents()
        panel_texts = " ".join(label.text() for label in window._tools.findChildren(QLabel))
        for keyword in ("拖动", "框选", "Delete", "方向键", "Esc", "Shift"):
            assert keyword in panel_texts, f"选择工具面板缺少“{keyword}”说明"
        assert "拖动" in window._tool_title("select")
        assert "拖动" in window._tool_actions["select"].toolTip()
        # 应用标题 / 窗口标题带软件名与作者信息
        assert pdf_editor.APP_NAME in window.windowTitle() or window.windowTitle() == pdf_editor.APP_NAME


# ======================================================================
# 13. Round 3 复核：BUG-1 / BUG-2 / BUG-3 / BUG-3b 修复后的独立复检
# ======================================================================
def page_tag(pdf: pymupdf.Document, page_index: int) -> str:
    """取某页的首个单词（``make_numbered_pdf`` 生成的 PAGE1、PAGE2…）。"""
    words = pdf[page_index].get_text("words")
    return words[0][4] if words else ""


def drag_out_and_back(window, x: float, y: float, steps: int = 3,
                      dx: float = 25.0, dy: float = 12.0) -> None:
    """鼠标从页面坐标 (x, y) 拖出 (dx*steps, dy*steps) 再原路拖回并松手。"""
    drain_events()
    press_canvas(window, 0, x, y)
    for i in range(1, steps + 1):
        move_canvas(window, 0, x + dx * i, y + dy * i)
    for i in range(1, steps + 1):
        move_canvas(window, 0, x + dx * steps - dx * i, y + dy * steps - dy * i)
    release_canvas(window, 0, x, y)
    QApplication.processEvents()


class TestDuplicatePagesFix:
    """BUG-1 复核：duplicate_pages 深拷贝后的页序映射 / 信息保留 / 对象独立性。"""

    def test_duplicate_multi_pages_mapping_and_repeat_indices(self, workdir):
        """6 页文档复制 [0, 2, 2]（重复序号去重）：页数、页序映射与内容都要对。"""
        path = make_numbered_pdf(os.path.join(workdir, "dup6.pdf"), count=6)
        doc = PdfDocument()
        doc.open(path)
        assert doc.page_count == 6

        order = doc.duplicate_pages([0, 2, 2])
        assert order == [0, 0, 1, 2, 2, 3, 4, 5], f"返回的旧页序号映射不对：{order}"
        assert doc.page_count == 8
        tags = [page_tag(doc.doc, i) for i in range(8)]
        assert tags == ["PAGE1", "PAGE1", "PAGE2", "PAGE3", "PAGE3",
                        "PAGE4", "PAGE5", "PAGE6"], tags

        # 一次复制（无论多少页）= 一步撤销；撤销 / 重做都能复原
        assert doc.undo_depth == 1
        assert doc.undo() is True
        assert doc.page_count == 6
        assert [page_tag(doc.doc, i) for i in range(6)] == [f"PAGE{i + 1}" for i in range(6)]
        assert doc.redo() is True
        assert doc.page_count == 8
        assert [page_tag(doc.doc, i) for i in range(8)] == tags

        # 全选复制：每页都紧跟一份副本
        doc2 = PdfDocument()
        doc2.open(path)
        doc2.duplicate_pages([0, 1, 2, 3, 4, 5])
        assert doc2.page_count == 12
        assert [page_tag(doc2.doc, i) for i in range(12)] == [f"PAGE{i // 2 + 1}" for i in range(12)]

        # 复制“副本页”：链式复制后仍然正确
        doc2.duplicate_pages([1])
        assert doc2.page_count == 13
        assert [page_tag(doc2.doc, i) for i in range(4)] == ["PAGE1", "PAGE1", "PAGE1", "PAGE2"]
        assert [page_tag(doc2.doc, i) for i in range(4, 13)] == [
            "PAGE2", "PAGE3", "PAGE3", "PAGE4", "PAGE4", "PAGE5", "PAGE5", "PAGE6", "PAGE6"]

    def test_duplicate_preserves_rotation_size_crop_and_links(self, workdir):
        """复制页保留页内旋转 / 页面尺寸 / 裁切框 / 链接；内容流与链接对象独立。"""
        path = os.path.join(workdir, "dup_rich.pdf")
        raw = pymupdf.open()
        page = raw.new_page(width=500, height=700)
        page.insert_text((60, 100), "LINKPAGE", fontsize=28)
        page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(60, 80, 260, 120),
                          "uri": "https://example.com/link"})
        page.set_rotation(90)
        page.set_cropbox(pymupdf.Rect(20, 30, 480, 680))
        raw.save(path)
        raw.close()

        doc = PdfDocument()
        doc.open(path)
        src = doc.page(0)
        src_rect, src_rot = rt(src.rect), int(src.rotation)
        src_crop, src_media = rt(src.cropbox), rt(src.mediabox)
        src_links = src.get_links()
        src_text = src.get_text()
        src_page_xref = int(doc.doc[0].xref)

        doc.duplicate_pages([0])
        assert doc.page_count == 2
        copy = doc.page(1)
        assert int(doc.doc[1].xref) != src_page_xref, "副本应有独立的页对象"
        assert rt(copy.rect) == pytest.approx(src_rect, abs=0.01)
        assert int(copy.rotation) == src_rot == 90
        assert rt(copy.cropbox) == pytest.approx(src_crop, abs=0.01)
        assert rt(copy.mediabox) == pytest.approx(src_media, abs=0.01)
        assert copy.get_text() == src_text
        copy_links = copy.get_links()
        assert [lk.get("uri") for lk in copy_links] == [lk.get("uri") for lk in src_links]
        assert copy_links and src_links and int(copy_links[0]["xref"]) != int(src_links[0]["xref"]), \
            "链接注解也应复制成独立对象"
        assert doc.doc[0].get_contents() != doc.doc[1].get_contents(), "内容流应各自独立"

        # 只在副本页加批注：原页不受影响
        with doc.edit() as d:
            assert annotations.add_highlight(d[1], [pymupdf.Rect(60, 150, 260, 190)])
        assert len(list(doc.page(0).annots())) == 0
        assert len(list(doc.page(1).annots())) == 1

        out = os.path.join(workdir, "dup_rich_saved.pdf")
        assert doc.save(out) == out
        reopened = pymupdf.open(out)
        try:
            assert reopened.page_count == 2
            assert int(reopened[1].rotation) == 90
            assert rt(reopened[1].cropbox) == pytest.approx(src_crop, abs=0.01)
            assert [lk.get("uri") for lk in reopened[1].get_links()] == ["https://example.com/link"]
            assert len(list(reopened[1].annots())) == 1
            assert len(list(reopened[0].annots())) == 0
        finally:
            reopened.close()

    def test_duplicate_rotated_page_with_objects(self, workdir):
        """带旋转页 + 对象：复制后旋转保留、对象显示矩形一致，移动副本不影响原页。"""
        doc = PdfDocument()
        doc.new_blank()
        add_tagged_text(doc)
        doc.rotate_pages([0], 90)
        base = rt(overlay_objects(doc, 0)[0].rect)

        doc.duplicate_pages([0])
        assert int(doc.page(0).rotation) == 90 and int(doc.page(1).rotation) == 90
        copy_rect = rt(overlay_objects(doc, 1)[0].rect)
        assert copy_rect == pytest.approx(base, abs=0.05), \
            f"副本对象的显示矩形应与原页一致：{copy_rect} vs {base}"

        with doc.edit() as d:
            assert overlays.move_objects(d, overlay_objects(doc, 1), 30, 15) == 1
        assert rt(overlay_objects(doc, 0)[0].rect) == pytest.approx(base, abs=0.05)
        assert rt(overlay_objects(doc, 1)[0].rect) == pytest.approx(
            (base[0] + 30, base[1] + 15, base[2] + 30, base[3] + 15), abs=0.1)

    def test_duplicated_page_all_objects_independent(self, workdir):
        """复制带文字 / 图片 / 高亮 / 手绘 / 便签的页面：标识唯一，移动 / 删除互不影响。"""
        doc = PdfDocument()
        doc.new_blank()
        add_tagged_text(doc, text="核心文字")
        add_tagged_image(doc)
        with doc.edit() as d:
            page = d[0]
            assert annotations.add_highlight(page, [pymupdf.Rect(80, 600, 300, 630)], content="高亮一")
            assert annotations.add_ink(page, [[(60, 650), (140, 670), (200, 655)]])
            assert annotations.add_note(page, (420, 640), "便签一")
        assert sorted(o.kind for o in overlay_objects(doc, 0)) == ["image", "text"]
        assert sorted(o.kind for o in annot_objects(doc, 0)) == ["highlight", "ink", "note"]

        doc.duplicate_pages([0])
        assert doc.page_count == 2
        page0_objs = overlays.list_movable_objects(doc.doc, 0)
        page1_objs = overlays.list_movable_objects(doc.doc, 1)
        assert len(page0_objs) == 5 and len(page1_objs) == 5
        ids0, ids1 = [o.ident for o in page0_objs], [o.ident for o in page1_objs]
        assert all(ids0) and all(ids1), "每个对象都应有非空唯一标识"
        assert len(set(ids0)) == 5 and len(set(ids1)) == 5
        assert set(ids0).isdisjoint(ids1), f"复制后对象标识重复：{set(ids0) & set(ids1)}"
        assert not (set(doc.doc[0].get_contents()) & set(doc.doc[1].get_contents()))
        assert {o.xref for o in page0_objs}.isdisjoint({o.xref for o in page1_objs})

        def obj_of(objs, kind):
            match = [o for o in objs if o.kind == kind]
            assert len(match) == 1, f"应恰好有 1 个 {kind}：{[o.kind for o in objs]}"
            return match[0]

        text0 = rt(obj_of(overlay_objects(doc, 0), "text").rect)
        text1 = rt(obj_of(overlay_objects(doc, 1), "text").rect)
        hl0 = rt(obj_of(annot_objects(doc, 0), "highlight").rect)

        # 移动副本文字 → 原页文字不动；副本文字移动到位
        with doc.edit() as d:
            assert overlays.move_objects(d, [obj_of(overlay_objects(doc, 1), "text")], 40, 20) == 1
        assert rt(obj_of(overlay_objects(doc, 1), "text").rect) == pytest.approx(
            (text1[0] + 40, text1[1] + 20, text1[2] + 40, text1[3] + 20), abs=0.05)
        assert rt(obj_of(overlay_objects(doc, 0), "text").rect) == pytest.approx(text0, abs=0.05)

        # 删除原页图片 → 副本图片仍在
        with doc.edit() as d:
            assert overlays.delete_objects(d, [obj_of(overlay_objects(doc, 0), "image")]) == 1
        assert [o.kind for o in overlay_objects(doc, 0)] == ["text"]
        assert obj_of(overlay_objects(doc, 1), "image").kind == "image"

        # 删除原页手绘 → 副本手绘仍在
        with doc.edit() as d:
            assert overlays.delete_objects(d, [obj_of(annot_objects(doc, 0), "ink")]) == 1
        assert [o.kind for o in annot_objects(doc, 0)] == ["highlight", "note"]
        assert sorted(o.kind for o in annot_objects(doc, 1)) == ["highlight", "ink", "note"]

        # 移动原页高亮 → 副本高亮不动；撤销能复原
        with doc.edit() as d:
            assert overlays.move_objects(d, [obj_of(annot_objects(doc, 0), "highlight")], 30, 10) == 1
        assert rt(obj_of(annot_objects(doc, 1), "highlight").rect) == pytest.approx(hl0, abs=0.05)
        assert rt(obj_of(annot_objects(doc, 0), "highlight").rect) == pytest.approx(
            (hl0[0] + 30, hl0[1] + 10, hl0[2] + 30, hl0[3] + 10), abs=0.05)
        assert doc.undo() is True
        assert rt(obj_of(annot_objects(doc, 0), "highlight").rect) == pytest.approx(hl0, abs=0.05)
        assert doc.redo() is True

        # 删除副本文字 → 原页仍保留文字内容
        with doc.edit() as d:
            assert overlays.delete_objects(d, [obj_of(overlay_objects(doc, 1), "text")]) == 1
        assert "核心文字" in doc.page(0).get_text()
        assert "核心文字" not in doc.page(1).get_text()

        # 保存（garbage=3）重开：两页仍独立、标识仍唯一
        out = os.path.join(workdir, "dup_objects_saved.pdf")
        assert doc.save(out) == out
        saved = pymupdf.open(out)
        try:
            saved0 = overlays.list_movable_objects(saved, 0)
            saved1 = overlays.list_movable_objects(saved, 1)
            assert len(saved0) == 3 and len(saved1) == 4
            assert {o.ident for o in saved0}.isdisjoint({o.ident for o in saved1})
            assert "核心文字" in saved[0].get_text()
            assert "核心文字" not in saved[1].get_text()
        finally:
            saved.close()


class TestMoveEpsAndSnapshot:
    """BUG-3 / BUG-3b 复核（核心层）：MOVE_EPS 阈值、快照字节确定性、加密文档拖回原位。"""

    def test_below_threshold_move_is_noop_and_small_real_move_works(self):
        """小于 MOVE_EPS 的位移不重写内容流；稍大一点的真实位移仍然有效。

        注意：``edit()`` 进入时总会入栈一步（既有设计），所以这里只断言
        “内容流字节未被重写 / 位置未动”，不把 edit() 的固定入栈当作位移。
        """
        doc = PdfDocument()
        doc.new_blank()
        add_tagged_text(doc)
        obj = overlay_objects(doc)[0]
        rect0 = rt(obj.rect)
        stream0 = doc.doc.xref_stream(obj.xref)

        with doc.edit() as d:
            assert overlays.move_objects(d, [obj], 5e-5, 0.0) == 0
        assert rt(overlay_objects(doc)[0].rect) == pytest.approx(rect0, abs=1e-6)
        assert doc.doc.xref_stream(overlay_objects(doc)[0].xref) == stream0, \
            "亚阈值位移不应重写内容流（否则会制造空撤销）"

        with doc.edit() as d:
            assert overlays.move_objects(d, [overlay_objects(doc)[0]], 0.5, 0.0) == 1
        assert rt(overlay_objects(doc)[0].rect) == pytest.approx(
            (rect0[0] + 0.5, rect0[1], rect0[2] + 0.5, rect0[3]), abs=0.01)

    def test_snapshot_bytes_are_deterministic(self):
        """同一文档连续快照字节必须一致（no_new_id 固定 /ID），否则“拖回原位”永远判为已改。"""
        doc = PdfDocument()
        doc.new_blank()
        add_tagged_text(doc)
        first = doc.to_bytes()
        assert first == doc.to_bytes(), "连续两次快照字节不一致"

    def test_encrypted_doc_fingerprint_and_live_ops_keep_encryption(self, workdir):
        """BUG-4 复核（副作用）：指纹确定、取指纹不解密；拖动 / 取消 / 拖回后保存仍加密。"""
        doc = PdfDocument()
        doc.open(SAMPLE_ENC, password="123456")
        assert doc.is_encrypted
        f1 = doc._fingerprint_bytes()
        f2 = doc._fingerprint_bytes()
        assert f1 and f1 == f2, "加密文档的确定性指纹两次应一致"
        assert b"%PDF" == f1[:4], "指纹本身应是一份可读的 PDF 字节流"
        try:
            probe = pymupdf.open("pdf", f1)
            assert probe.page_count == 3 and probe.needs_pass == 0, "指纹应是去加密的完整文档"
            probe.close()
        except Exception as exc:  # noqa: BLE001
            pytest.fail(f"指纹字节不是有效 PDF：{exc}")
        # 取指纹不能把原文档解密：保存出来的文件必须仍然需要密码
        out0 = os.path.join(workdir, "enc_after_fp.pdf")
        assert doc.save(out0) == out0
        raw0 = pymupdf.open(out0)
        assert raw0.needs_pass, "取指纹后保存的文件仍应加密"
        assert raw0.authenticate("123456")
        raw0.close()

        add_tagged_text(doc, box=(80.0, 480.0, 280.0, 540.0), text="机密文字")
        start = rt(overlay_objects(doc)[0].rect)
        depth = doc.undo_depth

        # 1) 正常拖动：+1 步并置脏；撤销回到原位置
        assert doc.begin_live_edit() is True
        assert overlays.move_objects(doc.doc, [overlay_objects(doc)[0]], 20, 10) == 1
        assert doc.touch_live_edit() is True
        assert doc.commit_live_edit() is True, "真实拖动应记一步"
        assert doc.undo_depth == depth + 1 and doc.is_dirty
        assert rt(overlay_objects(doc)[0].rect) == pytest.approx(
            (start[0] + 20, start[1] + 10, start[2] + 20, start[3] + 10), abs=0.05)
        assert doc.undo() is True
        assert doc.undo_depth == depth
        assert rt(overlay_objects(doc)[0].rect) == pytest.approx(start, abs=0.05)
        assert doc.is_encrypted

        # 2) live 中取消：恢复原位、不占步、仍加密
        assert doc.begin_live_edit() is True
        assert overlays.move_objects(doc.doc, [overlay_objects(doc)[0]], 30, 15) == 1
        assert doc.touch_live_edit() is True
        assert doc.cancel_live_edit() is True
        assert rt(overlay_objects(doc)[0].rect) == pytest.approx(start, abs=0.05)
        assert doc.undo_depth == depth
        assert doc.is_encrypted

        # 3) 拖出再拖回：不占步、不置脏
        dirty_before = doc.is_dirty
        assert doc.begin_live_edit() is True
        assert overlays.move_objects(doc.doc, [overlay_objects(doc)[0]], 25, 12) == 1
        assert doc.touch_live_edit() is True
        assert overlays.move_objects(doc.doc, [overlay_objects(doc)[0]], -25, -12) == 1
        assert doc.commit_live_edit() is False, "拖回原位应判定为未改变"
        assert doc.undo_depth == depth and doc.is_dirty == dirty_before

        # 保存：仍加密、原密码可开、文字仍在
        out = os.path.join(workdir, "enc_after_live.pdf")
        assert doc.save(out) == out
        doc.close()
        raw = pymupdf.open(out)
        assert raw.needs_pass, "保存后必须仍带加密"
        assert raw.authenticate("123456")
        assert "机密文字" in raw[0].get_text()
        raw.close()

    def test_live_drag_back_on_encrypted_doc_is_not_a_change(self, workdir):
        """加密文档：live 拖出去再拖回，不占撤销步、不改脏；保存后仍需密码。"""
        doc = PdfDocument()
        doc.open(SAMPLE_ENC, password="123456")
        add_tagged_text(doc, box=(80.0, 480.0, 280.0, 540.0), text="机密文字")
        obj = overlay_objects(doc)[0]
        start = rt(obj.rect)
        depth, dirty = doc.undo_depth, doc.is_dirty

        assert doc.begin_live_edit() is True
        assert overlays.move_objects(doc.doc, [obj], 25, 12) == 1
        assert doc.touch_live_edit() is True
        moved = overlay_objects(doc)[0]
        assert rt(moved.rect) == pytest.approx(
            (start[0] + 25, start[1] + 12, start[2] + 25, start[3] + 12), abs=0.05)
        assert overlays.move_objects(doc.doc, [moved], -25, -12) == 1
        assert rt(overlay_objects(doc)[0].rect) == pytest.approx(start, abs=0.05)
        assert doc.commit_live_edit() is False, "回到原位应判定为未改变（加密文档同样适用）"
        assert doc.undo_depth == depth and doc.is_dirty == dirty

        out = os.path.join(workdir, "enc_back.pdf")
        assert doc.save(out) == out
        doc.close()
        raw = pymupdf.open(out)
        assert raw.needs_pass, "保存后应保持加密"
        assert raw.authenticate("123456")
        assert "机密文字" in raw[0].get_text()
        raw.close()


class TestGuiDragBackSemantics:
    """BUG-3 复核（GUI）：拖出再拖回不占步、不改脏、不动保存点 / 重做栈；正常拖动仍 +1 步。"""

    def test_drag_out_and_back_keeps_clean_dirty_and_save_point(self, qapp, window, hooks, workdir):
        """干净状态：拖回原位不占步不置脏；正常拖动 +1 步且撤销回到保存点。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        target = os.path.join(workdir, "drag_back.pdf")
        assert window.document.save(target) == target
        window._after_save(target)
        qapp.processEvents()
        assert not window.document.is_dirty, "前提：保存后文档应为干净"
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        before = rt(one_object(window).rect)
        depth = window.document.undo_depth

        for _ in range(3):
            drag_out_and_back(window, 150, 520)
            assert rt(one_object(window).rect) == pytest.approx(before, abs=1.0)
            assert window.document.undo_depth == depth, "连续拖出拖回都不应占撤销步"
            assert not window.document.is_dirty, "干净状态下拖回原位不应把文档置脏"
            assert len(window._selected_objects) == 1, "拖回后选区应保留，便于继续操作"
            assert "未改变" in window._status_label.text(), \
                f"应提示位置未改变：{window._status_label.text()}"

        # 正常拖动（不回原位）：仍应恰好 +1 步、置脏；撤销后回到保存点并恢复干净
        drag_canvas(window, 0, 150, 520, 190, 550, steps=6)
        assert window.document.undo_depth == depth + 1
        assert window.document.is_dirty
        assert rt(one_object(window).rect) == pytest.approx(
            (before[0] + 40, before[1] + 30, before[2] + 40, before[3] + 30), abs=2.0)
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == depth
        assert not window.document.is_dirty, "撤销回到保存点应恢复干净"
        assert rt(one_object(window).rect) == pytest.approx(before, abs=1.0)

        # 已脏状态：再插一张图片（变脏）后拖出拖回 → 仍已脏、不多占步
        insert_image(window, qapp, 320, 620, 470, 700)
        assert window.document.is_dirty
        depth = window.document.undo_depth
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        drag_out_and_back(window, 150, 520)
        assert rt(one_object(window, "text").rect) == pytest.approx(before, abs=1.0)
        assert window.document.undo_depth == depth, "已脏状态下拖回原位也不应多占步"
        assert window.document.is_dirty, "已脏状态不应被恢复成干净"

    def test_drag_back_to_session_start_after_real_move_is_not_a_change(self, qapp, window, hooks):
        """对象已经真的被移过一次后：再从新位置拖出并拖回“本次起点”也不算改变。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        drag_canvas(window, 0, 150, 520, 190, 550, steps=6)
        assert window.document.undo_depth == 2
        anchor = rt(one_object(window).rect)
        assert anchor[0] > 100.0, f"前提：对象应已真的位移过：{anchor}"
        cx, cy = (anchor[0] + anchor[2]) / 2, (anchor[1] + anchor[3]) / 2
        depth = window.document.undo_depth
        for _ in range(2):
            drag_out_and_back(window, cx, cy)
            assert rt(one_object(window).rect) == pytest.approx(anchor, abs=1.0)
            assert window.document.undo_depth == depth, \
                "从已位移位置再拖出拖回“本次起点”不应再占撤销步"

    def test_drag_out_and_back_keeps_redo_stack(self, qapp, window, hooks):
        """拖回原位“未改变”时不应清空重做栈：撤销后的重做仍然可用。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        before = rt(one_object(window).rect)
        drag_canvas(window, 0, 150, 520, 190, 550, steps=6)
        assert window.document.undo_depth == 2

        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 1
        assert window.document.can_redo, "前提：撤销后应可重做"
        assert rt(one_object(window).rect) == pytest.approx(before, abs=1.0)

        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        drag_out_and_back(window, 150, 520)
        assert window.document.undo_depth == 1
        assert window.document.can_redo, "未改变的拖回不应清空重做栈"

        window.act_redo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 2
        assert rt(one_object(window).rect) == pytest.approx(
            (before[0] + 40, before[1] + 30, before[2] + 40, before[3] + 30), abs=2.0)


class TestGuiSelectionFrameGeometry:
    """BUG-2 复核：选中框几何（含缩放 / 旋转 / 多选）与像素级位置。"""

    def test_selection_frame_geometry_under_zoom_rotation_and_multiselect(self, qapp, window, hooks):
        """缩放 0.5 / 1.5、框选多选、旋转 90° 后，选中框几何都应与对象显示矩形一致。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        insert_image(window, qapp, 320, 620, 470, 700)
        select_tool(window, qapp)

        for zoom in (0.5, 1.5):
            window._set_zoom(zoom)
            settle(qapp)
            assert window._page_view.canvas().zoom() == pytest.approx(zoom)
            obj = one_object(window, "text")
            click_canvas(window, 0, (obj.rect[0] + obj.rect[2]) / 2, (obj.rect[1] + obj.rect[3]) / 2)
            assert len(window._selected_objects) == 1, f"缩放 {zoom} 下点选失败"
            marks = marks_of(window)
            assert len(marks) == 1 and marks[0][0] == 0
            assert marks[0][1] == pytest.approx(rt(one_object(window, "text").rect), abs=0.5), \
                f"缩放 {zoom} 下选中框几何不对：{marks[0][1]}"
        window._set_zoom(1.0)
        settle(qapp)

        # 框选两个对象：每个对象一个框，逐一吻合（范围避开样例页原有表格文字行）
        key_click(window._page_view.canvas(), Qt.Key_Escape)
        assert window._selected_objects == [] and marks_of(window) == []
        # 起手 y=505：避开新增的原有表格图形 bbox（y<=500）
        drag_canvas(window, 0, 80, 505, 520, 730, steps=5)
        assert len(window._selected_objects) == 2
        got = sorted(m[1] for m in marks_of(window))
        assert len(got) == 2
        want = sorted(rt(o.rect) for o in window._selected_objects)
        for g, w in zip(got, want):
            assert g == pytest.approx(w, abs=0.5), f"多选框几何不对：{got} vs {want}"

        # 旋转 90°：选区随显示矩形更新
        window.rotate_pages(90)
        settle(qapp)
        want = sorted(rt(o.rect) for o in window._selected_objects)
        got = sorted(m[1] for m in marks_of(window))
        assert len(got) == len(want) == 2, f"旋转后选区/选框丢失：{marks_of(window)}"
        for g, w in zip(got, want):
            assert g == pytest.approx(w, abs=0.5), f"旋转后选框未跟随显示矩形：{got} vs {want}"

    def test_selection_frame_pixels_tight_around_object(self, qapp, window, hooks):
        """像素级：橙色选中框实际绘制在对象四周（四个角都闭合，不是画到页面外）。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        assert len(window._selected_objects) == 1
        canvas = window._page_view.canvas()
        obj = rt(one_object(window).rect)
        pr = canvas.page_rects()[0]
        zoom = window._page_view.zoom()
        expected = (pr.x() + obj[0] * zoom, pr.y() + obj[1] * zoom,
                    pr.x() + obj[2] * zoom, pr.y() + obj[3] * zoom)

        pad = 12
        region = QRect(int(expected[0]) - pad, int(expected[1]) - pad,
                       int(expected[2] - expected[0]) + 2 * pad,
                       int(expected[3] - expected[1]) + 2 * pad)
        bbox = orange_bbox(canvas.grab(region))
        got = (region.x() + bbox[0], region.y() + bbox[1],
               region.x() + bbox[2], region.y() + bbox[3])
        # 允许描边线宽 + 四角手柄（7px 小方块）外扩约 4px
        assert got == pytest.approx(expected, abs=5.0), \
            f"橙框像素位置与对象框不符：{got} vs {expected}"
        assert (got[2] - got[0]) == pytest.approx(expected[2] - expected[0], abs=10.0), \
            "橙框宽度与对象不一致（应紧贴对象左右边）"
        assert (got[3] - got[1]) == pytest.approx(expected[3] - expected[1], abs=10.0), \
            "橙框高度与对象不一致（应紧贴对象上下边）"


class TestGuiEdgesAfterFix:
    """BUG-3b 复核：贴边不再产生空撤销；反向微调 / 慢速小步移动仍有效。"""

    def test_nudge_inward_after_blocked_and_no_extra_steps(self, qapp, window, hooks):
        """贴边被挡住后：不占步且有提示；反向（向内）微调仍能移动并 +1 步。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 390, 770)
        select_tool(window, qapp)
        click_canvas(window, 0, 480, 800)
        canvas = window._page_view.canvas()
        for _ in range(10):
            key_click(canvas, Qt.Key_Right, Qt.ShiftModifier)
        at_edge = rt(one_object(window).rect)
        assert at_edge[2] == pytest.approx(595.28, abs=0.6)
        depth = window.document.undo_depth

        key_click(canvas, Qt.Key_Right, Qt.ShiftModifier)
        assert rt(one_object(window).rect) == at_edge
        assert window.document.undo_depth == depth
        assert "边界" in window._status_label.text(), \
            f"贴边继续移动应提示已到边界：{window._status_label.text()}"

        key_click(canvas, Qt.Key_Left)
        moved = rt(one_object(window).rect)
        assert moved == pytest.approx(
            (at_edge[0] - 1, at_edge[1], at_edge[2] - 1, at_edge[3]), abs=0.05)
        assert window.document.undo_depth == depth + 1

    def test_slow_small_drag_moves_and_uses_single_undo(self, qapp, window, hooks):
        """慢速小步拖动（每次约 1.5px）：不被 MOVE_EPS 吞掉，位移正确且整次只占 1 步。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        insert_text(window, hooks, qapp, 90, 500)
        select_tool(window, qapp)
        click_canvas(window, 0, 150, 520)
        before = rt(one_object(window).rect)
        depth = window.document.undo_depth
        canvas = window._page_view.canvas()
        zoom = window._page_view.zoom()
        start = canvas_point(window, 0, 150, 520)
        press_point(canvas, start)
        for i in range(1, 13):
            move_point(canvas, QPoint(int(round(start.x() + 1.5 * i)), start.y()))
        release_point(canvas, QPoint(int(round(start.x() + 18)), start.y()))
        after = rt(one_object(window).rect)
        assert after[0] - before[0] == pytest.approx(18 / zoom, abs=1.5), \
            f"慢速小步拖动位移不对：{after} vs {before}（zoom={zoom}）"
        assert after[1] == pytest.approx(before[1], abs=1.0)
        assert window.document.undo_depth == depth + 1, "整次拖动只应占 1 步撤销"


def orange_bbox(pixmap) -> tuple[float, float, float, float]:
    """截图中“橙色选中框”像素的包围盒（换算成逻辑像素坐标）。

    高 DPI 下 ``grab()`` 返回的像素图是设备像素（devicePixelRatio 可能 1.5 / 2），
    必须除回比例才能与控件坐标（区域 x/y）相加。
    """
    dpr = float(pixmap.devicePixelRatio() or 1.0)
    image = pixmap.toImage().convertToFormat(QImage.Format_RGB888)
    width, height = image.width(), image.height()
    raw = bytes(image.constBits())
    stride = image.bytesPerLine()
    xs: list[int] = []
    ys: list[int] = []
    for y in range(height):
        base = y * stride
        for x in range(width):
            i = base + x * 3
            r, g, b = raw[i], raw[i + 1], raw[i + 2]
            if r >= 195 and g <= 175 and b <= 150 and r - g >= 55:
                xs.append(x)
                ys.append(y)
    assert xs, "截图中找不到橙色选中框像素"
    return (min(xs) / dpr, min(ys) / dpr, max(xs) / dpr, max(ys) / dpr)
