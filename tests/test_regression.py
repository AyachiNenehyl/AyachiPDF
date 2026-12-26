"""第 2 轮 QA 回归测试（针对 D1-D7 修复的独立验证）。

说明：
- 本文件由 QA 编写，仅用于验证工程师第 2 轮修复是否真正生效且未引入回归；
- 覆盖 D1 覆盖保存/加密保存/只读失败、D2 批注 uid 身份校验、D3 图片水印与
  DeviceRGB 颜色空间、D4 拆分对话框互斥、D5 状态栏反馈、D6 选择跟随与收敛、
  D7 欢迎页新建，以及若干边界与鲁棒性用例；
- 第 3 轮（最终回归）：D8、D9 已由工程师修复，D8 用例已移除 xfail(strict=True) 改为普通必过用例，
  D9 用例收紧为必须抛 PdfError；另新增“保存点（_save_marker）”语义回归用例
  （TestSavePointSemantics），覆盖打开/新建/保存/撤销/重做/栈裁剪各组合下的脏标记正确性；
- 第 4 轮（D10 收尾回归）：新增 TestD10StackFullFailedEditRegression，覆盖“撤销栈满
  20 步 + 一次失败编辑”边界下保存点标记按实际丢弃快照数前移的正确性（含场景 A/B、
  栈未满不回归、new_blank / 加密 / GUI 可达路径）；不含任何对源码的放宽或排除标记；
- 所有文件写入均限制在 pytest 的 workdir（tests/_tmp 下）内。
"""

from __future__ import annotations

import os
import shutil
import stat

import pymupdf
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from helpers import (
    SAMPLE_ENC,
    SAMPLE_ZH,
    STAMP_PNG,
    make_numbered_pdf,
    make_transparent_annotation_pdf,
    mean_abs_diff,
    render_bytes,
)
from pdf_editor.core import annotations, watermark
from pdf_editor.core.document import (
    PdfDocument,
    PdfError,
    PdfPageRangeError,
    PdfPasswordError,
    PdfPasswordRequired,
)
from pdf_editor.core.export import compress_document, split_document, split_every
from pdf_editor.core.search import search_document

ENC_PASSWORD = "123456"


# ======================================================================
# 公共辅助
# ======================================================================
def copy_sample(src: str, dst: str) -> str:
    shutil.copyfile(src, dst)
    return dst


def no_save_tmp(folder: str) -> list[str]:
    return [name for name in os.listdir(folder) if name.startswith(".pdfsave_")]


def page_labels(document: PdfDocument) -> list[str]:
    labels = []
    for i in range(document.page_count):
        text = document.page_text(i).strip()
        labels.append(text.split()[0] if text else "")
    return labels


def annot_snapshot(doc: PdfDocument) -> list[tuple[str, int, str]]:
    """返回 (类型, xref, uid) 列表，便于比较批注集合。"""
    return [(i.kind, i.xref, i.uid) for i in annotations.list_annotations(doc.doc)]


def add_mixed_annotations(doc: PdfDocument, page: int = 0) -> None:
    """在一次编辑里添加 3 条本应用批注（高亮 / 矩形 / 便签）。"""
    with doc.edit() as d:
        annotations.add_highlight(d[page], [pymupdf.Rect(60, 100, 260, 122)], content="回归高亮")
        annotations.add_shape(d[page], "rect", (100, 300), (220, 380))
        annotations.add_note(d[page], (300, 500), "回归便签")


# ---- GUI 辅助（与 test_gui.py 同思路，保持最小重复） ----
def canvas_point(window, page_index: int, x_pt: float, y_pt: float) -> QPoint:
    canvas = window._page_view.canvas()
    rects = canvas.page_rects()
    assert page_index < len(rects), "页面尚未完成布局"
    rect = rects[page_index]
    zoom = window._page_view.zoom()
    return QPoint(int(round(rect.x() + x_pt * zoom)), int(round(rect.y() + y_pt * zoom)))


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


def open_path(qapp, window, path: str) -> bool:
    ok = window.open_path(path)
    qapp.processEvents()
    return ok


# ======================================================================
# D1 保存覆盖 / 加密覆盖 / 失败恢复
# ======================================================================
class TestD1SaveRegression:
    def test_open_does_not_hold_file_handle(self, workdir):
        """D1 根因回归：打开后不应再占用磁盘文件（Windows 上可直接删除/替换）。"""
        path = make_numbered_pdf(os.path.join(workdir, "handle.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            os.remove(path)
        finally:
            doc.close()
        assert not os.path.exists(path), "打开后仍占用文件句柄，无法删除/覆盖"

    def test_save_over_opened_file_updates_content(self, workdir):
        """D1 核心：打开 → 旋转 → 保存覆盖原文件成功，内容真的落盘，无 tmp 残留。"""
        path = make_numbered_pdf(os.path.join(workdir, "save_over.pdf"), count=4)
        before = open(path, "rb").read()
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as d:
                d[0].set_rotation(90)
            assert doc.is_dirty is True
            written = doc.save()
            assert written == os.path.abspath(path)
            assert doc.path == os.path.abspath(path)
            assert doc.is_dirty is False
            assert no_save_tmp(workdir) == []
        finally:
            doc.close()

        assert open(path, "rb").read() != before, "保存后磁盘文件未变化"
        fresh = PdfDocument()
        fresh.open(path)
        try:
            assert fresh.page_count == 4
            assert fresh.page(0).rotation == 90
            assert page_labels(fresh) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4"]
        finally:
            fresh.close()

    def test_save_then_continue_editing_and_save_again(self, workdir):
        """保存后继续编辑并再次保存：两轮修改都应落盘。"""
        path = make_numbered_pdf(os.path.join(workdir, "twice.pdf"), count=3)
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as d:
                d[0].set_rotation(90)
            doc.save()
            # 第二轮编辑：删除第 3 页
            doc.delete_pages([2])
            assert doc.page_count == 2
            assert doc.is_dirty is True
            doc.save()
            assert doc.is_dirty is False
            assert no_save_tmp(workdir) == []
        finally:
            doc.close()
        fresh = PdfDocument()
        fresh.open(path)
        try:
            assert fresh.page_count == 2
            assert fresh.page(0).rotation == 90
        finally:
            fresh.close()

    def test_undo_redo_after_save(self, workdir):
        """保存后撤销 / 重做仍正常，且再次保存结果与内存状态一致。"""
        path = make_numbered_pdf(os.path.join(workdir, "undo_after_save.pdf"), count=3)
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as d:
                d[0].set_rotation(90)
            doc.save()
            assert doc.undo() is True
            assert doc.page(0).rotation == 0
            assert doc.redo() is True
            assert doc.page(0).rotation == 90
            # 撤销一次后保存：磁盘应回到未旋转状态
            assert doc.undo() is True
            doc.save()
            assert no_save_tmp(workdir) == []
        finally:
            doc.close()
        fresh = PdfDocument()
        fresh.open(path)
        try:
            assert fresh.page(0).rotation == 0
        finally:
            fresh.close()

    def test_save_as_then_overwrite_new_path(self, workdir):
        """另存为到新路径后继续编辑并保存：应覆盖新路径，且原文件不被改动。"""
        src = make_numbered_pdf(os.path.join(workdir, "src.pdf"), count=3)
        original = open(src, "rb").read()
        target = os.path.join(workdir, "另存 副本.pdf")
        doc = PdfDocument()
        doc.open(src)
        try:
            with doc.edit() as d:
                d[0].set_rotation(90)
            doc.save(target)
            assert doc.path == os.path.abspath(target)
            with doc.edit() as d:
                d[1].set_rotation(180)
            doc.save()
            assert doc.path == os.path.abspath(target)
            assert doc.is_dirty is False
            assert no_save_tmp(workdir) == []
        finally:
            doc.close()
        assert open(src, "rb").read() == original, "另存为不应改动源文件"
        fresh = PdfDocument()
        fresh.open(target)
        try:
            assert fresh.page(0).rotation == 90
            assert fresh.page(1).rotation == 180
        finally:
            fresh.close()

    def test_encrypted_overwrite_keeps_password_and_updates_content(self, workdir):
        """加密 PDF 覆盖保存：重开仍需密码，认证后内容已更新；保存/撤销/重做正常。"""
        path = copy_sample(SAMPLE_ENC, os.path.join(workdir, "enc_copy.pdf"))
        doc = PdfDocument()
        doc.open(path, ENC_PASSWORD)
        try:
            assert doc.is_encrypted is True
            with doc.edit() as d:
                d[0].set_rotation(90)
            doc.save()
            assert doc.is_dirty is False
            assert no_save_tmp(workdir) == []

            # 保存后撤销 / 重做（加密快照需自动认证）
            assert doc.undo() is True
            assert doc.page(0).rotation == 0
            assert doc.redo() is True
            assert doc.page(0).rotation == 90
        finally:
            doc.close()

        probe = PdfDocument()
        with pytest.raises(PdfPasswordRequired):
            probe.open(path)
        with pytest.raises(PdfPasswordError):
            probe.open(path, "wrong-password")
        probe.open(path, ENC_PASSWORD)
        try:
            assert probe.is_encrypted is True
            assert probe.page(0).rotation == 90
            assert probe.page_count == 3
        finally:
            probe.close()

    def test_save_to_readonly_target_fails_cleanly(self, workdir):
        """目标文件只读时保存失败：原文件不被破坏、无 tmp 残留、文档仍可用。"""
        path = make_numbered_pdf(os.path.join(workdir, "readonly.pdf"), count=2)
        original = open(path, "rb").read()
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as d:
                d[0].set_rotation(90)
            os.chmod(path, stat.S_IREAD)
            try:
                with pytest.raises(PdfError):
                    doc.save()
                assert open(path, "rb").read() == original
                assert no_save_tmp(workdir) == []
                assert doc.is_dirty is True, "保存失败后不应误清脏标记"
                assert doc.is_open is True
                # 失败后继续编辑仍可用
                with doc.edit() as d:
                    d[1].set_rotation(180)
                assert doc.page(1).rotation == 180
            finally:
                os.chmod(path, stat.S_IWRITE)
            written = doc.save()
            assert written and doc.is_dirty is False
            assert no_save_tmp(workdir) == []
        finally:
            doc.close()
        fresh = PdfDocument()
        fresh.open(path)
        try:
            assert fresh.page(0).rotation == 90
            assert fresh.page(1).rotation == 180
        finally:
            fresh.close()

    def test_save_to_uncreatable_folder_fails_without_damage(self, workdir):
        """D9 回归：保存目录无法创建（不存在的盘符）必须抛 PdfError，且不破坏任何状态。

        说明：Windows 下用不存在的盘符模拟不可写目录最稳妥；只读文件场景由
        test_save_to_readonly_target_fails_cleanly 覆盖。
        第 3 轮起工程师已把 makedirs/mkstemp/doc.save/os.replace 统一纳入 try 并
        包装为 PdfError，故此处收紧为“必须抛 PdfError”，并校验无 tmp、路径/页数/
        脏标记不变、之后仍可另存。
        """
        path = make_numbered_pdf(os.path.join(workdir, "bad_target.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            if os.path.exists("Z:////"):
                pytest.skip("本机存在 Z 盘，无法用不存在的盘符模拟不可写路径")
            with doc.edit() as d:
                d[0].set_rotation(90)
            with pytest.raises(PdfError):
                doc.save("Z:////qa_no_such_drive_9f3a////out.pdf")
            assert doc.path == os.path.abspath(path), "保存失败不应改变当前路径"
            assert doc.is_open is True
            assert doc.page_count == 2
            assert doc.is_dirty is True, "保存失败后不应误清脏标记"
            assert no_save_tmp(workdir) == []
            out = os.path.join(workdir, "after_fail.pdf")
            assert doc.save(out) == os.path.abspath(out)
            assert doc.is_dirty is False
            assert os.path.isfile(out)
        finally:
            doc.close()

    def test_gui_save_over_opened_file_updates_title_and_status(self, qapp, window, hooks, workdir):
        """D1 GUI：Ctrl+S 覆盖保存成功、标题清除星号、无错误弹窗、状态栏提示已保存。"""
        path = make_numbered_pdf(os.path.join(workdir, "gui_save.pdf"), count=3)
        assert open_path(qapp, window, path)
        window.rotate_pages(90)
        qapp.processEvents()
        assert window.windowTitle().startswith("* ")
        hooks.reset()
        assert window.save() is True
        qapp.processEvents()
        assert hooks.errors == []
        assert not window.windowTitle().startswith("*")
        assert "gui_save.pdf" in window.windowTitle()
        assert "已保存" in window._status_label.text()
        assert window.document.is_dirty is False
        assert no_save_tmp(workdir) == []

    def test_gui_save_failure_keeps_dirty_and_allows_save_as(self, qapp, window, hooks, workdir):
        """D1 GUI：只读目标保存失败后保留星号，改走另存为可恢复。"""
        path = make_numbered_pdf(os.path.join(workdir, "gui_ro.pdf"), count=2)
        assert open_path(qapp, window, path)
        window.rotate_pages(90)
        qapp.processEvents()
        os.chmod(path, stat.S_IREAD)
        try:
            hooks.reset()
            assert window.save() is False
            qapp.processEvents()
            assert len(hooks.errors) == 1 and hooks.errors[0][0] == "保存失败"
            assert window.windowTitle().startswith("* ")
            assert window.document.is_dirty is True
            assert no_save_tmp(workdir) == []
        finally:
            os.chmod(path, stat.S_IWRITE)
        new_path = os.path.join(workdir, "gui_ro_另存.pdf")
        hooks.save_file_results = [new_path]
        assert window.save_as() is True
        qapp.processEvents()
        assert os.path.isfile(new_path)
        assert not window.windowTitle().startswith("*")
        assert window.document.path == os.path.abspath(new_path)


# ======================================================================
# D2 批注 uid 身份校验
# ======================================================================
class TestD2AnnotationIdentityRegression:
    def test_all_annotations_have_unique_uid(self, workdir):
        """本应用写入的各类批注都应带非空且唯一的 uid（/NM）。"""
        path = make_numbered_pdf(os.path.join(workdir, "uids.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as d:
                annotations.add_highlight(d[0], [pymupdf.Rect(60, 100, 260, 122)], content="A")
                annotations.add_shape(d[0], "ellipse", (80, 300), (200, 380))
                annotations.add_note(d[0], (300, 500), "B")
                annotations.add_ink(d[0], [[(100, 600), (180, 640), (240, 610)]])
            items = annotations.list_annotations(doc.doc)
            assert len(items) == 4
            assert all(i.ours for i in items)
            uids = [i.uid for i in items]
            assert all(uid and len(uid) >= 8 for uid in uids), f"uid 异常：{uids}"
            assert len(set(uids)) == len(uids), f"uid 不唯一：{uids}"
        finally:
            doc.close()

    def test_delete_uses_xref_and_uid_and_rejects_stale_pair(self, workdir):
        """删除目标后，用旧的 (xref, uid) 再删必须返回 False 且不误删其它批注。"""
        path = make_numbered_pdf(os.path.join(workdir, "stale.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            add_mixed_annotations(doc)
            items = annotations.list_annotations(doc.doc)
            assert [i.kind for i in items] == ["高亮", "矩形", "便签"]
            first = items[0]
            with doc.edit() as d:
                assert annotations.delete_annotation(d, first.page_index, first.xref, first.uid) is True
            remaining = annot_snapshot(doc)
            assert [k for k, _, _ in remaining] == ["矩形", "便签"]
            # 关键断言：旧 (xref, uid) 不应命中任何其它批注
            with doc.edit() as d:
                assert annotations.delete_annotation(d, first.page_index, first.xref, first.uid) is False
            assert annot_snapshot(doc) == remaining, "使用旧 (xref, uid) 删除时发生了误删"
        finally:
            doc.close()

    def test_delete_rejects_uid_mismatch(self, workdir):
        """xref 命中了本应用批注，但 uid 不匹配时拒绝删除。"""
        path = make_numbered_pdf(os.path.join(workdir, "mismatch.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            add_mixed_annotations(doc)
            items = annotations.list_annotations(doc.doc)
            before = annot_snapshot(doc)
            with doc.edit() as d:
                assert annotations.delete_annotation(d, items[0].page_index, items[0].xref, items[1].uid) is False
                assert annotations.delete_annotation(d, items[0].page_index, items[0].xref, "不存在的标识") is False
            assert annot_snapshot(doc) == before
        finally:
            doc.close()

    def test_delete_rejects_foreign_annotation(self, workdir):
        """其它软件写入的批注（title 非本应用）不允许删除，即使 xref 完全正确。"""
        path = make_transparent_annotation_pdf(os.path.join(workdir, "foreign.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            items = annotations.list_annotations(doc.doc)
            assert len(items) == 2
            assert all(not i.ours for i in items)
            before = annot_snapshot(doc)
            with doc.edit() as d:
                assert annotations.delete_annotation(d, items[0].page_index, items[0].xref) is False
                assert annotations.delete_annotation(d, items[0].page_index, items[0].xref, items[0].uid) is False
                assert annotations.delete_annotation(d, items[0].page_index, items[0].xref, "") is False
            assert annot_snapshot(doc) == before, "其它来源的批注被误删"
        finally:
            doc.close()

    def test_delete_without_uid_still_works_for_own_annotation(self, workdir):
        """兼容路径：不传 uid 时，xref 命中且 title 为本应用批注仍可删除。"""
        path = make_numbered_pdf(os.path.join(workdir, "nouid.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            add_mixed_annotations(doc)
            items = annotations.list_annotations(doc.doc)
            with doc.edit() as d:
                assert annotations.delete_annotation(d, items[0].page_index, items[0].xref) is True
            assert [i.kind for i in annotations.list_annotations(doc.doc)] == ["矩形", "便签"]
        finally:
            doc.close()

    def test_delete_invalid_arguments_return_false(self, workdir):
        """非法页号 / 错误 xref / 空参数不应抛异常，统一返回 False。"""
        path = make_numbered_pdf(os.path.join(workdir, "badargs.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            add_mixed_annotations(doc)
            before = annot_snapshot(doc)
            with doc.edit() as d:
                assert annotations.delete_annotation(d, -1, 1) is False
                assert annotations.delete_annotation(d, 99, 1) is False
                assert annotations.delete_annotation(d, 0, 0) is False
                assert annotations.delete_annotation(d, 0, 99999) is False
            assert annot_snapshot(doc) == before
        finally:
            doc.close()

    def test_sequential_deletes_remove_exact_targets(self, workdir):
        """循环“取列表 → 删第 1 条”：每次都应删掉正确的目标，直到清空。"""
        path = make_numbered_pdf(os.path.join(workdir, "seq.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            add_mixed_annotations(doc)
            expected = ["高亮", "矩形", "便签"]
            while expected:
                items = annotations.list_annotations(doc.doc)
                assert [i.kind for i in items] == expected, f"删除前的批注集合不符：{[i.kind for i in items]}"
                target = items[0]
                with doc.edit() as d:
                    assert annotations.delete_annotation(
                        d, target.page_index, target.xref, target.uid
                    ) is True
                expected = expected[1:]
                assert [i.kind for i in annotations.list_annotations(doc.doc)] == expected
            assert annotations.list_annotations(doc.doc) == []
        finally:
            doc.close()

    def test_undo_restores_annotation_and_uid(self, workdir):
        """撤销删除后批注恢复，且 uid 与删除前一致、可再次按 (xref, uid) 删除。"""
        path = make_numbered_pdf(os.path.join(workdir, "undo_del.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            add_mixed_annotations(doc)
            before = annotations.list_annotations(doc.doc)
            target = before[0]
            with doc.edit() as d:
                assert annotations.delete_annotation(d, target.page_index, target.xref, target.uid) is True
            assert len(annotations.list_annotations(doc.doc)) == 2
            assert doc.undo() is True
            restored = annotations.list_annotations(doc.doc)
            assert [(i.kind, i.uid) for i in restored] == [(i.kind, i.uid) for i in before]
            again = restored[0]
            with doc.edit() as d:
                assert annotations.delete_annotation(d, again.page_index, again.xref, again.uid) is True
            assert len(annotations.list_annotations(doc.doc)) == 2
        finally:
            doc.close()

    def test_uid_survives_save_and_reopen(self, workdir):
        """保存（garbage=3）并重开后 uid 保持有效：新 (xref, uid) 可删除，旧组合不误删。"""
        path = make_numbered_pdf(os.path.join(workdir, "persist.pdf"), count=2)
        out = os.path.join(workdir, "persist_saved.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            add_mixed_annotations(doc)
            before = annotations.list_annotations(doc.doc)
            doc.save(out)
        finally:
            doc.close()

        fresh = PdfDocument()
        fresh.open(out)
        try:
            after = annotations.list_annotations(fresh.doc)
            assert [i.kind for i in after] == [i.kind for i in before]
            assert [i.uid for i in after] == [i.uid for i in before], "保存重开后 uid 发生变化"
            # 用旧 xref + 新 uid 的组合（模拟重编号后的错误配对）应拒绝
            old, new = before[0], after[0]
            snapshot = annot_snapshot(fresh)
            if old.xref != new.xref or old.xref == after[1].xref:
                with fresh.edit() as d:
                    assert annotations.delete_annotation(d, old.page_index, old.xref, old.uid) is False
                assert annot_snapshot(fresh) == snapshot
            # 用重开后重新枚举到的 (xref, uid) 应能精确删除
            with fresh.edit() as d:
                assert annotations.delete_annotation(d, new.page_index, new.xref, new.uid) is True
            assert [i.kind for i in annotations.list_annotations(fresh.doc)] == ["矩形", "便签"]
            # 再删第二条（用旧 uid + 新 xref 列表里的数据）
            items = annotations.list_annotations(fresh.doc)
            with fresh.edit() as d:
                assert annotations.delete_annotation(d, items[0].page_index, items[0].xref, items[0].uid) is True
            assert [i.kind for i in annotations.list_annotations(fresh.doc)] == ["便签"]
        finally:
            fresh.close()

    def test_uid_still_valid_after_compress(self, workdir):
        """压缩另存后的 PDF 里 uid 不变，且可以按新列表精确删除。"""
        path = make_numbered_pdf(os.path.join(workdir, "comp.pdf"), count=2)
        out = os.path.join(workdir, "comp_out.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            add_mixed_annotations(doc)
            before = annotations.list_annotations(doc.doc)
            result = compress_document(doc.doc, out, source_size=os.path.getsize(path))
            assert os.path.isfile(result.output_path)
        finally:
            doc.close()

        fresh = PdfDocument()
        fresh.open(out)
        try:
            after = annotations.list_annotations(fresh.doc)
            assert [i.uid for i in after] == [i.uid for i in before]
            target = after[-1]
            with fresh.edit() as d:
                assert annotations.delete_annotation(d, target.page_index, target.xref, target.uid) is True
            assert [i.kind for i in annotations.list_annotations(fresh.doc)] == ["高亮", "矩形"]
        finally:
            fresh.close()

    def test_gui_annotation_panel_three_deletes_in_a_row(self, qapp, window, workdir):
        """D2 GUI：批注面板连续删除 3 条，每次都删对目标、计数同步。"""
        path = make_numbered_pdf(os.path.join(workdir, "panel3.pdf"), count=2)
        assert open_path(qapp, window, path)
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
        assert [i.kind for i in annotations.list_annotations(window.document.doc)] == ["高亮", "矩形"]
        assert panel.count() == 2

        panel = window._annotations
        panel._list.setCurrentRow(1)  # 矩形
        panel._delete_current()
        qapp.processEvents()
        assert [i.kind for i in annotations.list_annotations(window.document.doc)] == ["高亮"]
        assert panel.count() == 1

        panel._list.setCurrentRow(0)
        panel._delete_current()
        qapp.processEvents()
        assert annotations.list_annotations(window.document.doc) == []
        assert window._annotations.count() == 0

        # 撤销两步应恢复到 ["高亮","矩形"]
        window.undo()
        window.undo()
        qapp.processEvents()
        assert [i.kind for i in annotations.list_annotations(window.document.doc)] == ["高亮", "矩形"]
        assert window._annotations.count() == 2


# ======================================================================
# D3 图片水印 / DeviceRGB 颜色空间
# ======================================================================
class TestD3WatermarkRegression:
    def test_insert_image_colorspace_is_device_rgb(self, workdir):
        """插图后被强制改为 /DeviceRGB，get_images 中颜色空间名也为 DeviceRGB。"""
        path = make_numbered_pdf(os.path.join(workdir, "cs.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as d:
                assert annotations.insert_image_file(d[0], pymupdf.Rect(300, 500, 460, 575), STAMP_PNG) is True
            images = doc.page(0).get_images(full=True)
            assert len(images) == 1
            assert images[0][5] == "DeviceRGB", f"图片颜色空间不是 DeviceRGB：{images[0][5]}"
            kind, value = doc.doc.xref_get_key(int(images[0][0]), "ColorSpace")
            assert kind == "name" and value == "/DeviceRGB"
        finally:
            doc.close()

    def test_image_watermark_visible_after_insert_and_delete_sequence(self, workdir):
        """D3 核心序列：插图（含透明）→ 删批注 → 图片水印：像素必须有变化、颜色空间为 DeviceRGB。"""
        path = make_numbered_pdf(os.path.join(workdir, "seq_wm.pdf"), count=3)
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as d:
                annotations.add_highlight(d[0], [pymupdf.Rect(60, 100, 260, 122)], content="触发序列")
            with doc.edit() as d:
                assert annotations.insert_image_file(d[0], pymupdf.Rect(300, 500, 460, 575), STAMP_PNG) is True
            items = annotations.list_annotations(doc.doc)
            with doc.edit() as d:
                assert annotations.delete_annotation(d, items[0].page_index, items[0].xref, items[0].uid) is True

            base_p2 = render_bytes(doc, 1)
            options = watermark.ImageWatermark(image_path=STAMP_PNG, opacity=0.6, scale=0.35)
            with doc.edit() as d:
                touched = watermark.add_image_watermark(d, [1], options)
            assert touched == 1
            assert mean_abs_diff(render_bytes(doc, 1), base_p2) > 0.005, "图片水印未渲染"
            for image in doc.page(1).get_images(full=True):
                assert image[5] == "DeviceRGB"
        finally:
            doc.close()

    def test_image_watermark_survives_save_and_reopen(self, workdir):
        """同一序列后保存，重开文件仍能看到图片水印（与加水印前基线对比）。"""
        path = make_numbered_pdf(os.path.join(workdir, "seq_wm_save.pdf"), count=3)
        out = os.path.join(workdir, "seq_wm_saved.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as d:
                annotations.add_highlight(d[0], [pymupdf.Rect(60, 100, 260, 122)], content="触发序列")
            with doc.edit() as d:
                annotations.insert_image_file(d[0], pymupdf.Rect(300, 500, 460, 575), STAMP_PNG)
            items = annotations.list_annotations(doc.doc)
            with doc.edit() as d:
                annotations.delete_annotation(d, items[0].page_index, items[0].xref, items[0].uid)
            base_p2 = render_bytes(doc, 1)
            options = watermark.ImageWatermark(image_path=STAMP_PNG, opacity=0.6, scale=0.35)
            with doc.edit() as d:
                assert watermark.add_image_watermark(d, [1], options) == 1
            doc.save(out)
        finally:
            doc.close()

        fresh = PdfDocument()
        fresh.open(out)
        try:
            assert mean_abs_diff(render_bytes(fresh, 1), base_p2) > 0.005, "保存重开后图片水印消失"
            for image in fresh.page(1).get_images(full=True):
                assert image[5] == "DeviceRGB"
        finally:
            fresh.close()

    def test_image_watermark_undo_restores_pixels(self, workdir):
        """图片水印可撤销：撤销后像素与加水印前完全一致。"""
        path = make_numbered_pdf(os.path.join(workdir, "wm_undo.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            base = render_bytes(doc, 0)
            options = watermark.ImageWatermark(image_path=STAMP_PNG, opacity=0.5, scale=0.4)
            with doc.edit() as d:
                assert watermark.add_image_watermark(d, [0], options) == 1
            assert mean_abs_diff(render_bytes(doc, 0), base) > 0.005
            assert doc.undo() is True
            assert mean_abs_diff(render_bytes(doc, 0), base) == 0.0
            assert doc.redo() is True
            assert mean_abs_diff(render_bytes(doc, 0), base) > 0.005
        finally:
            doc.close()

    def test_text_watermark_regression(self, workdir):
        """文字水印回归：像素变化、平铺更密、空文字拒绝、可撤销。"""
        path = make_numbered_pdf(os.path.join(workdir, "twm.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            base = render_bytes(doc, 0)
            with pytest.raises(ValueError):
                with doc.edit() as d:
                    watermark.add_text_watermark(d, [0], watermark.TextWatermark(text="   "))
            # 注意：TextWatermark.tile 默认值为 True，这里必须显式关闭才是“单个居中水印”
            single = watermark.TextWatermark(
                text="内部资料 请勿外传", opacity=0.25, angle=-30.0, tile=False
            )
            with doc.edit() as d:
                assert watermark.add_text_watermark(d, [0], single) == 1
            diff_single = mean_abs_diff(render_bytes(doc, 0), base)
            assert diff_single > 0.001
            assert doc.undo() is True
            assert mean_abs_diff(render_bytes(doc, 0), base) == 0.0

            tiled = watermark.TextWatermark(
                text="内部资料 请勿外传", opacity=0.25, angle=-30.0, tile=True
            )
            with doc.edit() as d:
                assert watermark.add_text_watermark(d, [0], tiled) == 1
            assert mean_abs_diff(render_bytes(doc, 0), base) > diff_single * 1.5
        finally:
            doc.close()


# ======================================================================
# D4 拆分对话框互斥与两种拆分模式
# ======================================================================
class TestD4SplitDialogRegression:
    def test_radio_buttons_are_mutually_exclusive(self, qapp, window, hooks):
        """D4 核心：两个单选框应互斥，并联动启用/禁用输入控件、options() 正确。"""
        dialog = hooks.real_dialogs["SplitDialog"](window, 6)
        try:
            assert dialog._range_radio.isChecked() is True
            assert dialog._every_radio.isChecked() is False
            assert dialog.options()["mode"] == "ranges"
            assert dialog._range_edit.isEnabled() is True
            assert dialog._every_spin.isEnabled() is False

            dialog._every_radio.click()
            qapp.processEvents()
            assert dialog._every_radio.isChecked() is True
            assert dialog._range_radio.isChecked() is False, "单选框未互斥"
            assert dialog.options()["mode"] == "every"
            assert dialog._range_edit.isEnabled() is False
            assert dialog._every_spin.isEnabled() is True
            dialog._every_spin.setValue(2)
            options = dialog.options()
            assert options["mode"] == "every" and options["every"] == 2

            dialog._range_radio.click()
            qapp.processEvents()
            assert dialog._range_radio.isChecked() is True
            assert dialog._every_radio.isChecked() is False
            assert dialog.options()["mode"] == "ranges"
            assert dialog._range_edit.isEnabled() is True
            assert dialog._every_spin.isEnabled() is False
        finally:
            dialog.deleteLater()
            qapp.processEvents()

    def test_split_every_mode_produces_expected_files(self, qapp, window, hooks, workdir):
        """按“每 2 页一个文件”拆分 6 页文档 → 3 个文件，每个 2 页且页序正确。"""
        path = make_numbered_pdf(os.path.join(workdir, "split_every.pdf"), count=6)
        assert open_path(qapp, window, path)
        out_dir = os.path.join(workdir, "every_out")
        hooks.reset()
        hooks.split_options = {"mode": "every", "ranges": "1-3,4-6", "every": 2, "out_dir": out_dir}
        window.split_pdf()
        qapp.processEvents()
        assert hooks.errors == []
        assert "已拆分为 3 个文件" in window._status_label.text()
        files = sorted(name for name in os.listdir(out_dir) if name.endswith(".pdf"))
        assert len(files) == 3, files
        first_pages = []
        for name in files:
            with pymupdf.open(os.path.join(out_dir, name)) as d:
                assert d.page_count == 2
                first_pages.append(d[0].get_text("text").strip().split()[0])
        assert first_pages == ["PAGE1", "PAGE3", "PAGE5"]

    def test_split_ranges_mode_still_works(self, qapp, window, hooks, workdir):
        """切回按范围拆分（1-3,4-6）仍生成 2 个文件，各 3 页。"""
        path = make_numbered_pdf(os.path.join(workdir, "split_ranges.pdf"), count=6)
        assert open_path(qapp, window, path)
        out_dir = os.path.join(workdir, "ranges_out")
        hooks.reset()
        hooks.split_options = {"mode": "ranges", "ranges": "1-3,4-6", "every": 1, "out_dir": out_dir}
        window.split_pdf()
        qapp.processEvents()
        assert hooks.errors == []
        files = sorted(name for name in os.listdir(out_dir) if name.endswith(".pdf"))
        assert len(files) == 2, files
        for name in files:
            with pymupdf.open(os.path.join(out_dir, name)) as d:
                assert d.page_count == 3


# ======================================================================
# D5 状态栏操作反馈
# ======================================================================
class TestD5StatusRegression:
    def test_status_feedback_retained_for_all_operations(self, qapp, window, hooks):
        """D5：旋转 / 高亮 / 水印 / 删除 / 撤销 / 重做 / 新建 的反馈都不应被“就绪”覆盖。"""
        assert open_path(qapp, window, SAMPLE_ZH)
        assert window._status_label.text() == "已打开：sample_zh.pdf（共 6 页）"

        window.rotate_pages(90)
        qapp.processEvents()
        assert "旋转" in window._status_label.text(), window._status_label.text()

        window._set_tool("highlight")
        drag_canvas(window, 0, 40, 95, 540, 200)
        qapp.processEvents()
        assert "高亮" in window._status_label.text(), window._status_label.text()

        window._set_tool("watermark")
        window._tools._emit_watermark("text")
        qapp.processEvents()
        status = window._status_label.text()
        assert "水印" in status, status

        window.delete_pages()
        qapp.processEvents()
        status = window._status_label.text()
        assert "删除" in status, status

        window.undo()
        qapp.processEvents()
        assert "撤销" in window._status_label.text(), window._status_label.text()

        window.redo()
        qapp.processEvents()
        assert "重做" in window._status_label.text(), window._status_label.text()

    def test_open_message_kept_after_switching_documents(self, qapp, window, hooks, workdir):
        """打开第二份文档后状态栏显示新文档名与页数，不被“就绪”覆盖。"""
        first = make_numbered_pdf(os.path.join(workdir, "first.pdf"), count=2)
        second = make_numbered_pdf(os.path.join(workdir, "第二份.pdf"), count=5)
        assert open_path(qapp, window, first)
        assert window._status_label.text() == "已打开：first.pdf（共 2 页）"
        window.rotate_pages(90)
        qapp.processEvents()
        assert open_path(qapp, window, second)
        assert window._status_label.text() == "已打开：第二份.pdf（共 5 页）"


# ======================================================================
# D6 缩略图选择跟随与收敛
# ======================================================================
class TestD6SelectionRegression:
    def test_move_up_follows_selection(self, qapp, window, workdir):
        """D6：选中索引 2 上移后 selection == [1]，页序与画布选中态一致。"""
        path = make_numbered_pdf(os.path.join(workdir, "sel_up.pdf"), count=4)
        assert open_path(qapp, window, path)
        panel = window._thumbnails
        panel.select_pages([2])
        window._on_thumb_selection_changed([2])
        window.move_pages(-1)
        qapp.processEvents()
        assert page_labels(window.document) == ["PAGE1", "PAGE3", "PAGE2", "PAGE4"]
        assert panel.selected_pages() == [1], "上移后选中项未跟随"
        assert window._page_view.canvas()._selected_pages == {1}

    def test_move_down_follows_selection_and_multi_selection(self, qapp, window, workdir):
        """D6：多选 [1,3] 下移 → [2,4]，再上移 → [1,3]。"""
        path = make_numbered_pdf(os.path.join(workdir, "sel_down.pdf"), count=5)
        assert open_path(qapp, window, path)
        panel = window._thumbnails
        panel.select_pages([1, 3])
        window._on_thumb_selection_changed([1, 3])
        window.move_pages(1)
        qapp.processEvents()
        assert page_labels(window.document) == ["PAGE1", "PAGE3", "PAGE2", "PAGE5", "PAGE4"]
        assert panel.selected_pages() == [2, 4]
        window.move_pages(-1)
        qapp.processEvents()
        assert page_labels(window.document) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4", "PAGE5"]
        assert panel.selected_pages() == [1, 3]

    def test_multi_selection_preserved_after_rotate_and_watermark(self, qapp, window, workdir):
        """D6：多选后旋转、应用水印，多选不应被清成当前页。"""
        path = make_numbered_pdf(os.path.join(workdir, "multi.pdf"), count=6)
        assert open_path(qapp, window, path)
        panel = window._thumbnails
        panel.select_pages([1, 3])
        window._on_thumb_selection_changed([1, 3])

        window.rotate_pages(90)
        qapp.processEvents()
        assert panel.selected_pages() == [1, 3]
        assert window._page_view.canvas()._selected_pages == {1, 3}

        window._set_tool("watermark")
        window._tools._emit_watermark("text")
        qapp.processEvents()
        assert panel.selected_pages() == [1, 3], "应用水印后多选丢失"
        assert window.document.page(1).rotation == 90

    def test_goto_page_converges_selection(self, qapp, window, workdir):
        """D6：显式跳转（goto_page / 缩略图点击 / 页码框）后选中态收敛为当前页。"""
        path = make_numbered_pdf(os.path.join(workdir, "goto.pdf"), count=6)
        assert open_path(qapp, window, path)
        panel = window._thumbnails
        panel.select_pages([1, 3])
        window._on_thumb_selection_changed([1, 3])

        window.goto_page(4)
        qapp.processEvents()
        assert window._current_page == 4
        assert panel.selected_pages() == [4]
        assert window._page_view.canvas()._selected_pages == {4}

        # 缩略图点击
        panel.select_pages([0, 1, 2])
        window._on_thumb_selection_changed([0, 1, 2])
        window._on_thumb_clicked(2)
        qapp.processEvents()
        assert window._current_page == 2
        assert panel.selected_pages() == [2]

        # 页码输入框跳转
        window._page_spin.setValue(6)
        qapp.processEvents()
        assert window._current_page == 5
        assert panel.selected_pages() == [5]

    def test_annotation_delete_and_undo_keep_selection_valid(self, qapp, window, workdir):
        """D6：批注面板删除/撤销后，当前页与选中项仍在合法范围内且不被意外改写。"""
        path = make_numbered_pdf(os.path.join(workdir, "ann_sel.pdf"), count=6)
        assert open_path(qapp, window, path)
        window.goto_page(2)
        qapp.processEvents()
        window._thumbnails.select_pages([4])
        window._on_thumb_selection_changed([4])
        add_mixed_annotations(window.document)
        window._after_document_changed()
        qapp.processEvents()
        assert window._thumbnails.selected_pages() == [4]
        assert window._current_page == 2

        window._annotations._list.setCurrentRow(1)  # 矩形
        window._annotations._delete_current()
        qapp.processEvents()
        assert [i.kind for i in annotations.list_annotations(window.document.doc)] == ["高亮", "便签"]
        assert window._annotations.count() == 2
        assert window._thumbnails.selected_pages() == [4]
        assert window._current_page == 2

        window.undo()
        qapp.processEvents()
        assert [i.kind for i in annotations.list_annotations(window.document.doc)] == ["高亮", "矩形", "便签"]
        assert window._thumbnails.selected_pages() == [4]
        assert 0 <= window._current_page < window.document.page_count
        assert all(0 <= p < window.document.page_count for p in window._thumbnails.selected_pages())

    def test_delete_pages_clamps_selection_and_current(self, qapp, window, workdir):
        """D6：删除页面后当前页与选中项不越界。"""
        path = make_numbered_pdf(os.path.join(workdir, "del_sel.pdf"), count=4)
        assert open_path(qapp, window, path)
        window.goto_page(3)
        qapp.processEvents()
        window._thumbnails.select_pages([2, 3])
        window._on_thumb_selection_changed([2, 3])
        window.delete_pages()
        qapp.processEvents()
        assert window.document.page_count == 2
        assert 0 <= window._current_page < 2
        assert all(0 <= p < 2 for p in window._thumbnails.selected_pages())
        assert window._page_spin.value() <= 2


# ======================================================================
# D7 欢迎页新建空白文档
# ======================================================================
class TestD7NewDocumentRegression:
    def test_new_document_enabled_without_open_document(self, qapp, window):
        """D7：无文档时“新建空白文档”可用，触发后得到 1 页空白文档与正确标题/状态。"""
        assert window.act_new.isEnabled() is True
        assert window.act_open.isEnabled() is True
        assert window.act_save.isEnabled() is False
        window.act_new.trigger()
        qapp.processEvents()
        assert window.document.is_open is True
        assert window.document.page_count == 1
        assert window.document.is_dirty is True
        assert window.windowTitle().startswith("* ")
        assert "未命名.pdf" in window.windowTitle()
        assert "已新建空白文档" in window._status_label.text()
        assert window._page_total_label.text() == "/ 共 1 页"
        assert window.act_save.isEnabled() is True
        assert window._thumbnails._list.count() == 1
        assert window._center.currentWidget() is window._page_view

    def test_new_document_first_save_goes_through_save_as(self, qapp, window, hooks, workdir):
        """D7：空白文档首次保存走“另存为”，落盘后可继续编辑与保存。"""
        target = os.path.join(workdir, "新建 空白.pdf")
        window.act_new.trigger()
        qapp.processEvents()
        with window.document.edit() as d:
            annotations.add_note(d[0], (200, 300), "空白文档上的便签")
        qapp.processEvents()
        hooks.reset()
        hooks.save_file_results = [target]
        assert window.save() is True
        qapp.processEvents()
        assert os.path.isfile(target)
        assert window.document.path == os.path.abspath(target)
        assert not window.windowTitle().startswith("*")
        assert "已保存" in window._status_label.text()
        with pymupdf.open(target) as d:
            assert d.page_count == 1
            assert len(list(d[0].annots())) == 1

        # 继续编辑后保存覆盖新路径
        window.rotate_pages(90)
        qapp.processEvents()
        assert window.save() is True
        qapp.processEvents()
        with pymupdf.open(target) as d:
            assert d[0].rotation == 90

    def test_new_document_undo_and_page_ops(self, qapp, window, hooks):
        """D7：新建文档后撤销/重做、旋转与非法操作都不崩溃。"""
        window.act_new.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == 0
        window.rotate_pages(90)
        qapp.processEvents()
        assert window.document.page(0).rotation == 90
        window.undo()
        qapp.processEvents()
        assert window.document.page(0).rotation == 0
        window.redo()
        qapp.processEvents()
        assert window.document.page(0).rotation == 90
        # 单页文档删除应被拒绝，并给出提示，不崩溃
        hooks.reset()
        window.delete_pages()
        qapp.processEvents()
        assert window.document.page_count == 1
        # 无页面可移动时也不应崩溃
        window.move_pages(-1)
        qapp.processEvents()
        assert window.document.page_count == 1


# ======================================================================
# 边界与鲁棒性抽查
# ======================================================================
class TestRobustnessRegression:
    def test_delete_last_page_rejected_and_doc_usable(self, workdir):
        """删到 0 页被拒后，文档状态、撤销栈与后续编辑都应正常。"""
        path = make_numbered_pdf(os.path.join(workdir, "one.pdf"), count=1)
        doc = PdfDocument()
        doc.open(path)
        try:
            with pytest.raises(PdfPageRangeError):
                doc.delete_pages([0])
            assert doc.page_count == 1
            assert doc.is_dirty is False
            assert doc.undo_depth == 0
            with doc.edit() as d:
                annotations.add_note(d[0], (150, 200), "仍可编辑")
            assert len(annotations.list_annotations(doc.doc)) == 1
            assert doc.undo() is True
            assert annotations.list_annotations(doc.doc) == []
            assert doc.redo() is True
            assert len(annotations.list_annotations(doc.doc)) == 1
        finally:
            doc.close()

    def test_invalid_operations_do_not_break_document(self, workdir):
        """非法页号 / 非法拆分参数 / 空页列表都不应破坏文档状态。"""
        path = make_numbered_pdf(os.path.join(workdir, "invalid.pdf"), count=3)
        doc = PdfDocument()
        doc.open(path)
        try:
            with pytest.raises(PdfPageRangeError):
                doc.rotate_pages([0, 9], 90)
            with pytest.raises(PdfPageRangeError):
                doc.move_pages([], 1)
            with pytest.raises(PdfPageRangeError):
                doc.reorder_pages([0, 0, 1])
            assert doc.page_count == 3
            assert doc.undo_depth == 0
            assert doc.is_dirty is False
            assert doc.page(0).rotation == 0
            with pytest.raises(PdfPageRangeError):
                split_document(doc.doc, [[0, 1], []], workdir, "bad")
            with pytest.raises(PdfPageRangeError):
                split_every(doc.doc, 0, workdir, "bad")
        finally:
            doc.close()

    def test_encrypted_undo_redo_after_multiple_edits(self, workdir):
        """加密文档连续编辑 + 多次撤销/重做：每次恢复后仍需可用（自动认证）。"""
        path = copy_sample(SAMPLE_ENC, os.path.join(workdir, "enc_undo.pdf"))
        doc = PdfDocument()
        doc.open(path, ENC_PASSWORD)
        try:
            with doc.edit() as d:
                d[0].set_rotation(90)
            with doc.edit() as d:
                d[1].set_rotation(180)
            with doc.edit() as d:
                annotations.add_note(d[0], (200, 300), "加密文档批注")
            assert doc.undo_depth == 3
            assert doc.undo() is True  # 撤销批注
            assert annotations.list_annotations(doc.doc) == []
            assert doc.undo() is True  # 撤销第 2 页旋转
            assert doc.page(1).rotation == 0
            assert doc.redo() is True
            assert doc.page(1).rotation == 180
            assert doc.is_encrypted is True
            # 撤销到底后仍可渲染与搜索
            doc.undo()
            doc.undo()
            assert doc.page(0).rotation == 0
            assert doc.page_count == 3
            pix = doc.render_page(0, 0.5)
            assert pix.width > 0 and pix.height > 0
        finally:
            doc.close()

    def test_encrypted_save_and_search_after_edits(self, workdir):
        """加密文档编辑后保存、重开、搜索都正常，内容与内存一致。"""
        path = copy_sample(SAMPLE_ENC, os.path.join(workdir, "enc_save.pdf"))
        out = os.path.join(workdir, "enc_saved.pdf")
        doc = PdfDocument()
        doc.open(path, ENC_PASSWORD)
        try:
            with doc.edit() as d:
                annotations.add_text_box(d[0], pymupdf.Rect(60, 600, 500, 660), "加密文档新增文字", fontsize=16)
            doc.save(out)
        finally:
            doc.close()
        fresh = PdfDocument()
        with pytest.raises(PdfPasswordRequired):
            fresh.open(out)
        fresh.open(out, ENC_PASSWORD)
        try:
            assert fresh.is_encrypted is True
            hits = search_document(fresh.doc, "加密文档新增文字")
            assert len(hits) >= 1, "加密保存后新增文字不可搜索"
        finally:
            fresh.close()

    def test_search_and_save_with_spaces_and_chinese_path(self, workdir):
        """含空格与中文的路径下：打开→编辑→覆盖保存→查找 全链路正常。"""
        path = make_numbered_pdf(os.path.join(workdir, "带 空格 的 文件.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as d:
                annotations.add_text_box(d[0], pymupdf.Rect(60, 600, 500, 660), "路径回归文字", fontsize=16)
            doc.save()
            assert no_save_tmp(workdir) == []
            assert doc.is_dirty is False
            hits = search_document(doc.doc, "路径回归文字")
            assert len(hits) >= 1
        finally:
            doc.close()

    def test_blocked_move_should_not_mark_dirty_or_clear_redo(self, workdir):
        """D8 回归（第 3 轮解除 xfail）：边界挡住的移动属于空操作，不得改任何状态。

        期望：is_dirty 不变、undo_depth 不变、重做栈不被清空、revision 不变。
        """
        path = make_numbered_pdf(os.path.join(workdir, "blocked_move.pdf"), count=3)
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as d:
                d[0].set_rotation(90)
            assert doc.undo() is True  # 产生一个 redo 记录
            assert doc.can_redo is True
            undo_before = doc.undo_depth
            assert doc.move_pages([0], -1) == [0]
            assert doc.is_dirty is False, "空移动不应把文档标记为已修改"
            assert doc.undo_depth == undo_before, "空移动不应压入撤销栈"
            assert doc.can_redo is True, "空移动不应清空重做栈"
        finally:
            doc.close()

    def test_blocked_move_second_redundant_check(self, workdir):
        """补强：边界移动不影响页面顺序与内容（不依赖脏标记语义）。"""
        path = make_numbered_pdf(os.path.join(workdir, "blocked_move2.pdf"), count=3)
        doc = PdfDocument()
        doc.open(path)
        try:
            before = page_labels(doc)
            assert doc.move_pages([0], -1) == [0]
            assert doc.move_pages([2], 1) == [2]
            assert page_labels(doc) == before
        finally:
            doc.close()

# ======================================================================
# 可选改进回归（第 1 轮视觉审查提出的建议是否落实）
# ======================================================================
class TestOptionalUiImprovements:
    def test_properties_dialog_long_path_wrapped_without_losing_text(self, qapp, window, hooks):
        """属性对话框：超长路径会折行显示、可复制、tooltip 保留完整路径。"""
        from PySide6.QtWidgets import QLabel

        from pdf_editor.core.document import DocInfo

        long_path = "D:////qa_workspace////long_path_check////非常长的目录名称用于验证折行效果////子目录////" + "a" * 40 + "\\示例文档.pdf"
        info = DocInfo(path=long_path, page_count=6, file_size=1024 * 100, first_page_size=(595.3, 841.9))
        dialog = hooks.real_dialogs["PropertiesDialog"](window, info)
        try:
            labels = dialog.findChildren(QLabel)
            path_labels = [lbl for lbl in labels if long_path[:12] in lbl.text()]
            assert path_labels, "未找到显示路径的标签"
            label = path_labels[0]
            assert "\n" in label.text(), "超长路径未折行"
            assert label.text().replace("\n", "") == long_path, "折行后丢失了路径字符"
            assert label.toolTip() == long_path
            assert bool(label.textInteractionFlags() & Qt.TextSelectableByMouse)
        finally:
            dialog.deleteLater()
            qapp.processEvents()

    def test_annotation_panel_has_reasonable_minimum_height(self, qapp, window):
        """批注列表应有足够默认高度（第 1 轮建议：至少能完整显示多条批注）。"""
        assert window._annotations._list.minimumHeight() >= 150
# ======================================================================
# 第 3 轮新增：保存点（_save_marker）语义回归
# ======================================================================
class TestSavePointSemantics:
    """验证“保存点”语义（is_dirty 跟随撤销栈深度）在常规与边界组合下的正确性。"""

    @staticmethod
    def _edit_n(doc: PdfDocument, n: int, page_index: int = 0) -> None:
        for _ in range(n):
            with doc.edit() as d:
                d[page_index].set_rotation((d[page_index].rotation + 90) % 360)

    @staticmethod
    def _note_n(doc: PdfDocument, n: int, start: int = 0) -> None:
        for k in range(start, start + n):
            with doc.edit() as d:
                annotations.add_note(d[0], (60 + (k % 10) * 18, 120 + (k // 10) * 24), f"n{k}")
        return

    @staticmethod
    def _note_count(doc: PdfDocument) -> int:
        return len(annotations.list_annotations(doc.doc))

    def test_open_then_save_without_edit_stays_clean(self, workdir):
        """打开即干净；未编辑直接保存后仍干净、栈深为 0。"""
        path = make_numbered_pdf(os.path.join(workdir, "clean.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            assert doc.is_dirty is False
            assert doc.undo_depth == 0
            doc.save()
            assert doc.is_dirty is False
            assert doc.undo_depth == 0
        finally:
            doc.close()

    def test_undo_redo_around_save_point(self, workdir):
        """保存后：撤销离开保存点变脏、重做回保存点变干净。"""
        path = make_numbered_pdf(os.path.join(workdir, "marker.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._edit_n(doc, 1)
            assert doc.is_dirty is True
            doc.save()
            assert doc.is_dirty is False
            assert doc.undo() is True
            assert doc.is_dirty is True, "离开保存点应重新变脏"
            assert doc.redo() is True
            assert doc.is_dirty is False, "重做回保存点应恢复干净"
        finally:
            doc.close()

    def test_save_then_more_edits_undo_back_to_save_point(self, workdir):
        """保存后再编辑 2 步：撤销 2 步正好回到保存点应干净，再撤销 1 步变脏。"""
        path = make_numbered_pdf(os.path.join(workdir, "back.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._edit_n(doc, 1)
            doc.save()  # 保存点：depth == 1
            self._edit_n(doc, 2)  # depth == 3
            assert doc.undo_depth == 3
            assert doc.undo() is True  # depth 2
            assert doc.is_dirty is True
            assert doc.undo() is True  # depth 1：回到保存点
            assert doc.is_dirty is False, "撤销回保存点应干净"
            assert doc.undo() is True  # depth 0：越过保存点
            assert doc.is_dirty is True
            assert doc.redo() is True  # depth 1
            assert doc.is_dirty is False
        finally:
            doc.close()

    def test_new_blank_always_dirty_until_saved(self, workdir):
        """新建空白文档保存前任何状态都是脏的（含撤销到底）；保存后才干净。"""
        doc = PdfDocument()
        doc.new_blank()
        try:
            assert doc.is_dirty is True
            self._edit_n(doc, 2)
            assert doc.undo() is True
            assert doc.undo() is True
            assert doc.undo_depth == 0
            assert doc.is_dirty is True, "新建未保存文档撤销到底仍应为已修改"
            target = os.path.join(workdir, "blank_saved.pdf")
            doc.save(target)  # 保存点：depth == 0
            assert doc.is_dirty is False
            self._edit_n(doc, 1)
            assert doc.is_dirty is True
            assert doc.undo() is True
            assert doc.is_dirty is False, "回到已保存的空白状态应干净"
            assert doc.redo() is True
            assert doc.is_dirty is True
        finally:
            doc.close()

    def test_new_edit_after_undo_below_save_point_makes_clean_unreachable(self, workdir):
        """保存后撤销到保存点之下再做新编辑：原保存点在丢弃的重做分支上，之后不可再干净。"""
        path = make_numbered_pdf(os.path.join(workdir, "branch.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._edit_n(doc, 2)
            doc.save()  # 保存点：depth == 2
            assert doc.undo() is True  # depth 1（保存点之下）
            assert doc.is_dirty is True
            self._edit_n(doc, 1)  # 新编辑丢弃重做分支 → 保存点不可达
            assert doc.undo_depth == 2
            assert doc.is_dirty is True
            assert doc.undo() is True  # depth 1
            assert doc.is_dirty is True, "保存点已在被丢弃的分支上，不能再显示为干净"
            # 即使再重做，也不应出现“干净”
            assert doc.redo() is True
            assert doc.is_dirty is True
        finally:
            doc.close()

    def test_trimmed_undo_stack_keeps_save_point_correct(self, workdir):
        """撤销栈满 20 步后继续编辑（发生裁剪）时保存点仍然正确。"""
        path = make_numbered_pdf(os.path.join(workdir, "trim.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._edit_n(doc, 20)
            assert doc.undo_depth == 20
            doc.save()
            assert doc.is_dirty is False
            self._edit_n(doc, 1)  # 第 21 步：压栈时裁剪最旧快照
            assert doc.undo_depth == 20
            assert doc.is_dirty is True
            assert doc.undo() is True
            assert doc.is_dirty is False, "裁剪后撤销 1 步应正好回到保存点"
            assert doc.undo() is True
            assert doc.is_dirty is True
            assert doc.redo() is True
            assert doc.is_dirty is False
        finally:
            doc.close()

    def test_save_point_trimmed_out_of_history(self, workdir):
        """保存点被裁剪出历史后的行为：撤销到底不再显示干净（内容也不等于保存时）。"""
        path = make_numbered_pdf(os.path.join(workdir, "evict.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._note_n(doc, 5)  # 5 条便签
            doc.save()
            assert self._note_count(doc) == 5
            self._note_n(doc, 21, start=5)  # 共 26 条，栈满后裁剪 6 次，保存点（depth 5）被挤出
            assert doc.undo_depth == 20
            while doc.can_undo:
                doc.undo()
            assert doc.undo_depth == 0
            assert self._note_count(doc) == 6, "撤销到底应停在裁剪后最旧的历史状态（6 条便签）"
            assert doc.is_dirty is True, "保存点已被挤出历史，撤销到底不应显示干净"
        finally:
            doc.close()

    def test_failed_save_does_not_move_save_point(self, workdir):
        """保存失败不改变保存点：失败后再撤销回原保存点仍应干净。"""
        import stat as _stat

        path = make_numbered_pdf(os.path.join(workdir, "failsave.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._edit_n(doc, 1)
            doc.save()
            self._edit_n(doc, 1)
            os.chmod(path, _stat.S_IREAD)
            try:
                with pytest.raises(PdfError):
                    doc.save()
                assert doc.is_dirty is True
            finally:
                os.chmod(path, _stat.S_IWRITE)
            assert doc.undo() is True
            assert doc.is_dirty is False, "失败的保存不应移动保存点"
        finally:
            doc.close()

    def test_save_as_moves_save_point_to_new_file(self, workdir):
        """另存为成功后保存点更新到新路径对应状态。"""
        path = make_numbered_pdf(os.path.join(workdir, "sa_src.pdf"), count=2)
        target = os.path.join(workdir, "sa_dst.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            self._edit_n(doc, 2)
            doc.save(target)
            assert doc.is_dirty is False
            assert doc.path == os.path.abspath(target)
            self._edit_n(doc, 1)
            assert doc.undo() is True
            assert doc.is_dirty is False
        finally:
            doc.close()

    def test_encrypted_document_save_point_semantics(self, workdir):
        """加密文档同样遵守保存点语义（撤销/重做后脏标记正确、认证不受影响）。"""
        path = copy_sample(SAMPLE_ENC, os.path.join(workdir, "enc_marker.pdf"))
        doc = PdfDocument()
        doc.open(path, ENC_PASSWORD)
        try:
            self._edit_n(doc, 1)
            doc.save()
            assert doc.is_dirty is False
            assert doc.undo() is True
            assert doc.is_dirty is True
            assert doc.page(0).rotation == 0
            assert doc.redo() is True
            assert doc.is_dirty is False
            assert doc.page(0).rotation == 90
            assert doc.is_encrypted is True
        finally:
            doc.close()

    def test_gui_star_follows_save_point(self, qapp, window, hooks, workdir):
        """GUI：保存后编辑出现星号，撤销回保存点星号自动消失，重做再次出现。"""
        path = make_numbered_pdf(os.path.join(workdir, "star.pdf"), count=2)
        assert open_path(qapp, window, path)
        assert not window.windowTitle().startswith("*")
        window.rotate_pages(90)
        qapp.processEvents()
        assert window.windowTitle().startswith("* ")
        assert window.save() is True  # 保存点：depth == 1
        qapp.processEvents()
        assert not window.windowTitle().startswith("*"), "保存后标题应无星号"
        window.rotate_pages(90)  # depth 2
        qapp.processEvents()
        assert window.windowTitle().startswith("* ")
        window.undo()  # depth 1：回到保存点
        qapp.processEvents()
        assert not window.windowTitle().startswith("*"), "撤销回保存点后星号应消失"
        assert window.document.is_dirty is False
        window.redo()  # depth 2
        qapp.processEvents()
        assert window.windowTitle().startswith("* "), "重做离开保存点后星号应再次出现"
        assert window.document.is_dirty is True

        # 在保存点之下做新编辑 → 保存点不可达，不应再出现“干净”
        window.undo()  # depth 1
        qapp.processEvents()
        assert not window.windowTitle().startswith("*")
        window.rotate_pages(90)  # depth 2（保存点之上）
        qapp.processEvents()
        assert window.save() is True  # 新的保存点：depth == 2
        qapp.processEvents()
        assert not window.windowTitle().startswith("*")
        window.undo()  # depth 1（新保存点之下）
        qapp.processEvents()
        assert window.windowTitle().startswith("* ")
        window.rotate_pages(90)  # 新编辑：丢弃重做分支 → 保存点不可达，depth 2
        qapp.processEvents()
        assert window.windowTitle().startswith("* ")
        window.undo()  # depth 1
        qapp.processEvents()
        assert window.document.is_dirty is True
        assert window.windowTitle().startswith("* "), "保存点已在被丢弃分支上，不应显示干净"


# ======================================================================
# 第 4 轮新增：D10 回归（撤销栈满 20 步 + 一次失败编辑后的保存点标记）
# ======================================================================
class TestD10StackFullFailedEditRegression:
    """栈满时执行一次失败编辑：_push_undo 会裁剪最旧快照，干净状态标记必须同步前移。

    修复前的现象：异常回滚只把 marker 恢复为进入 edit() 前的值，被裁剪的最旧快照
    没有对应修正，之后 undo/redo 的脏标记整体错位（内容与磁盘不同却显示干净、
    或内容一致却显示已修改）。用例用“便签条数”唯一标识历史状态，避免旋转 4 次
    回绕造成的内容巧合。
    """

    MAX_STEPS = 20

    @staticmethod
    def _note_n(doc: PdfDocument, n: int, start: int = 0) -> None:
        """连续添加 n 条便签（每次 1 步编辑），便签条数即历史深度标识。"""
        for k in range(start, start + n):
            with doc.edit() as d:
                annotations.add_note(d[0], (60 + (k % 10) * 18, 120 + (k // 10) * 24), f"n{k}")

    @staticmethod
    def _notes(doc: PdfDocument) -> int:
        return len(annotations.list_annotations(doc.doc))

    @staticmethod
    def _fail_rotate(doc: PdfDocument) -> None:
        """执行一次必然失败的编辑：页码越界，在 edit() 上下文内抛出。"""
        with pytest.raises(PdfError):
            doc.rotate_pages([99], 90)

    @staticmethod
    def _undo_all(doc: PdfDocument) -> int:
        """连续撤销到底，返回撤销步数。"""
        steps = 0
        while doc.can_undo:
            assert doc.undo() is True
            steps += 1
            assert steps <= 64, "撤销步数异常，可能存在死循环"
        assert doc.undo_depth == 0
        return steps

    @pytest.mark.parametrize(
        ("marker", "depth", "dropped", "expected"),
        [
            (0, 20, 1, -1),  # 干净状态本身（最旧快照）被裁剪 → 不可达
            (1, 20, 1, 0),  # 干净状态前移一位
            (15, 20, 1, 14),
            (20, 20, 1, 19),
            (2, 20, 2, 0),
            (1, 20, 2, -1),  # 丢弃数超过干净状态深度 → 不可达
            (5, 3, 0, -1),  # 保存点位于被清空的重做分支上
            (-1, 5, 0, -1),  # 本来就不可达
            (0, 5, 0, 0),  # 栈未满且干净 → 保持不变
        ],
    )
    def test_rollback_marker_rules(self, marker, depth, dropped, expected):
        """回滚标记计算表：裁剪 dropped 个旧快照后 marker 的期望值。"""
        assert PdfDocument._rollback_marker(marker, depth, dropped) == expected

    def test_failed_edit_at_full_stack_keeps_marker_synced(self, workdir):
        """栈满 + 失败编辑：内容不变、深度按实际丢弃变为 19、撤销/重做标记一致。"""
        path = make_numbered_pdf(os.path.join(workdir, "d10_full.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._note_n(doc, self.MAX_STEPS)
            assert doc.undo_depth == self.MAX_STEPS
            assert self._notes(doc) == self.MAX_STEPS
            assert doc.is_dirty is True
            self._fail_rotate(doc)
            assert self._notes(doc) == self.MAX_STEPS, "失败的编辑不应改动文档内容"
            assert doc.is_dirty is True
            # 入栈时裁剪了最旧快照（S0），失败后又弹出本次无效快照 → 深度 19
            assert doc.undo_depth == self.MAX_STEPS - 1
            assert doc.undo() is True
            assert doc.undo_depth == self.MAX_STEPS - 2
            assert self._notes(doc) == self.MAX_STEPS - 1
            assert doc.is_dirty is True
            assert doc.redo() is True
            assert doc.undo_depth == self.MAX_STEPS - 1
            assert self._notes(doc) == self.MAX_STEPS
            assert doc.is_dirty is True
        finally:
            doc.close()

    def test_scenario_a_undo_to_bottom_after_failed_edit_stays_dirty(self, workdir):
        """场景 A：打开（磁盘 0 条便签）→ 20 次编辑 → 失败操作 → 撤销到底必须为已修改。"""
        path = make_numbered_pdf(os.path.join(workdir, "d10_a.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            assert self._notes(doc) == 0
            self._note_n(doc, self.MAX_STEPS)
            self._fail_rotate(doc)
            assert self._notes(doc) == self.MAX_STEPS
            steps = self._undo_all(doc)
            assert steps == self.MAX_STEPS - 1, "最旧快照已在栈满入栈时被裁剪，只剩 19 步可撤销"
            assert self._notes(doc) == 1, "撤销到底停在“第一次编辑之后”的状态（1 条便签）"
            assert doc.is_dirty is True, "内容（1 条便签）与磁盘（0 条）不同，必须显示为已修改"
            redo_steps = 0
            while doc.can_redo:
                assert doc.redo() is True
                redo_steps += 1
                assert redo_steps <= 64
            assert redo_steps == steps
            assert doc.undo_depth == self.MAX_STEPS - 1
            assert self._notes(doc) == self.MAX_STEPS
            assert doc.is_dirty is True
        finally:
            doc.close()

    def test_scenario_b_saved_state_still_reachable_as_clean(self, workdir):
        """场景 B：15 次编辑后保存 → 再 5 次编辑 → 失败操作 → 撤销 5 步回保存内容应为干净。"""
        path = make_numbered_pdf(os.path.join(workdir, "d10_b.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._note_n(doc, 15)
            doc.save()  # 保存点：depth 15，磁盘 15 条便签
            assert doc.is_dirty is False
            self._note_n(doc, 5, start=15)  # 20 条便签，depth 20
            assert doc.undo_depth == self.MAX_STEPS
            assert self._notes(doc) == self.MAX_STEPS
            assert doc.is_dirty is True
            self._fail_rotate(doc)
            assert self._notes(doc) == self.MAX_STEPS
            assert doc.is_dirty is True
            assert doc.undo_depth == self.MAX_STEPS - 1
            # 前 4 次撤销：16~19 条便签（与磁盘 15 条不同）→ 仍为已修改
            for _ in range(4):
                assert doc.undo() is True
                assert doc.is_dirty is True
            assert doc.undo_depth == 15
            assert self._notes(doc) == 16
            # 第 5 次撤销：回到保存时的 15 条便签 → 干净
            assert doc.undo() is True
            assert doc.undo_depth == 14
            assert self._notes(doc) == 15
            assert doc.is_dirty is False, "回到保存内容时必须为干净"
            # 确认磁盘内容确实是 15 条便签
            disk = PdfDocument()
            disk.open(path)
            try:
                assert self._notes(disk) == 15
            finally:
                disk.close()
            # 越过保存点继续撤销 → 再次变脏；重做回保存点 → 干净
            assert doc.undo() is True
            assert self._notes(doc) == 14
            assert doc.is_dirty is True
            assert doc.redo() is True
            assert self._notes(doc) == 15
            assert doc.is_dirty is False
            assert doc.redo() is True
            assert doc.is_dirty is True
        finally:
            doc.close()

    def test_dirty_flag_matches_saved_content_through_undo_chain(self, workdir):
        """保存于 15 条便签后栈满 + 失败：整条撤销 / 重做链上脏标记都必须与内容一致。"""
        path = make_numbered_pdf(os.path.join(workdir, "d10_chain.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._note_n(doc, 15)
            doc.save()
            self._note_n(doc, 5, start=15)
            self._fail_rotate(doc)
            assert doc.is_dirty == (self._notes(doc) != 15)
            while doc.can_undo:
                assert doc.undo() is True
                assert doc.is_dirty == (self._notes(doc) != 15), (
                    f"撤销后脏标记错位：深度 {doc.undo_depth}、{self._notes(doc)} 条便签"
                )
            assert self._notes(doc) == 1
            assert doc.is_dirty is True
            while doc.can_redo:
                assert doc.redo() is True
                assert doc.is_dirty == (self._notes(doc) != 15), (
                    f"重做后脏标记错位：深度 {doc.undo_depth}、{self._notes(doc)} 条便签"
                )
            assert self._notes(doc) == 20
            assert doc.is_dirty is True
        finally:
            doc.close()

    def test_failed_edit_without_full_stack_preserves_history_and_save_point(self, workdir):
        """栈未满（7 步）时失败编辑不丢历史：深度不变、保存点不变、可回到干净状态。"""
        path = make_numbered_pdf(os.path.join(workdir, "d10_small.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._note_n(doc, 5)
            doc.save()  # 保存点：depth 5
            self._note_n(doc, 2, start=5)  # depth 7
            revision_before = doc.revision
            self._fail_rotate(doc)
            assert doc.undo_depth == 7, "栈未满时失败编辑不应丢弃任何历史"
            assert self._notes(doc) == 7
            assert doc.is_dirty is True
            assert doc.revision >= revision_before
            # 撤销 2 步回到保存点 → 干净
            assert doc.undo() is True
            assert doc.is_dirty is True
            assert doc.undo() is True
            assert doc.undo_depth == 5
            assert self._notes(doc) == 5
            assert doc.is_dirty is False
            # 完整历史仍在：可一直撤销到打开时的 0 条便签
            for _ in range(5):
                assert doc.undo() is True
            assert doc.undo_depth == 0
            assert self._notes(doc) == 0
            assert doc.is_dirty is True, "磁盘已被保存为 5 条便签，回到 0 条当然仍是已修改"
            for _ in range(5):
                assert doc.redo() is True
            assert doc.undo_depth == 5
            assert self._notes(doc) == 5
            assert doc.is_dirty is False
            for _ in range(2):
                assert doc.redo() is True
            assert doc.undo_depth == 7
            assert doc.is_dirty is True
        finally:
            doc.close()

    def test_failed_edit_on_untouched_document_keeps_clean_and_empty_history(self, workdir):
        """未编辑过的文档执行失败编辑：仍干净、栈仍为空、撤销/重做都不可用。"""
        path = make_numbered_pdf(os.path.join(workdir, "d10_clean.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._fail_rotate(doc)
            assert doc.undo_depth == 0
            assert doc.can_undo is False
            assert doc.can_redo is False
            assert doc.is_dirty is False
            assert self._notes(doc) == 0
        finally:
            doc.close()

    def test_failed_edit_below_save_point_keeps_clean_state_unreachable(self, workdir):
        """保存后撤销到保存点之下再失败编辑：原保存点已在被丢弃的重做分支上，之后不可再干净。"""
        path = make_numbered_pdf(os.path.join(workdir, "d10_branch.pdf"), count=2)
        doc = PdfDocument()
        doc.open(path)
        try:
            self._note_n(doc, 2)
            doc.save()  # 保存点：depth 2
            assert doc.undo() is True  # depth 1（保存点之下）
            assert self._notes(doc) == 1
            assert doc.is_dirty is True
            self._fail_rotate(doc)
            assert doc.undo_depth == 1
            assert self._notes(doc) == 1
            assert doc.is_dirty is True
            assert doc.undo() is True  # depth 0
            assert doc.undo_depth == 0
            assert self._notes(doc) == 0
            assert doc.is_dirty is True, "保存点在失败编辑清空的重做分支上，撤销到底也不应显示干净"
        finally:
            doc.close()

    def test_new_blank_full_stack_failed_edit_stays_dirty(self, workdir):
        """new_blank（未保存过）栈满 + 失败编辑：撤销到底仍必须为已修改，保存后恢复常规语义。"""
        doc = PdfDocument()
        doc.new_blank()
        try:
            self._note_n(doc, self.MAX_STEPS)
            assert doc.undo_depth == self.MAX_STEPS
            assert doc.is_dirty is True
            self._fail_rotate(doc)  # 新建文档只有 1 页，页码 99 越界
            assert doc.undo_depth == self.MAX_STEPS - 1
            assert self._notes(doc) == self.MAX_STEPS
            assert doc.is_dirty is True
            steps = self._undo_all(doc)
            assert steps == self.MAX_STEPS - 1
            assert self._notes(doc) == 1
            assert doc.is_dirty is True, "新建文档从未保存，任何状态都不能显示为干净"
            # 保存后遵守保存点语义
            self._note_n(doc, 1, start=99)  # depth 1，2 条便签
            target = os.path.join(workdir, "d10_blank_saved.pdf")
            doc.save(target)
            assert doc.is_dirty is False
            assert doc.undo() is True
            assert self._notes(doc) == 1
            assert doc.is_dirty is True
            assert doc.redo() is True
            assert doc.is_dirty is False
        finally:
            doc.close()

    def test_encrypted_full_stack_failed_edit_keeps_marker_synced(self, workdir):
        """加密文档栈满 + 失败编辑：标记与内容一致，失败后仍可正常保存/撤销。"""
        path = copy_sample(SAMPLE_ENC, os.path.join(workdir, "enc_d10.pdf"))
        doc = PdfDocument()
        doc.open(path, ENC_PASSWORD)
        try:
            self._note_n(doc, self.MAX_STEPS)
            assert doc.undo_depth == self.MAX_STEPS
            self._fail_rotate(doc)
            assert doc.undo_depth == self.MAX_STEPS - 1
            assert self._notes(doc) == self.MAX_STEPS
            assert doc.is_dirty is True
            steps = self._undo_all(doc)
            assert steps == self.MAX_STEPS - 1
            assert self._notes(doc) == 1
            assert doc.is_dirty is True, "内容（1 条便签）与磁盘（0 条）不同，必须为已修改"
            assert doc.is_encrypted is True
            target = os.path.join(workdir, "enc_d10_saved.pdf")
            doc.save(target)
            assert doc.is_dirty is False
            self._note_n(doc, 1, start=99)
            assert doc.undo() is True
            assert self._notes(doc) == 1
            assert doc.is_dirty is False, "撤销回刚保存的状态应为干净"
            assert doc.redo() is True
            assert doc.is_dirty is True
            assert doc.is_encrypted is True
        finally:
            doc.close()

    def test_gui_failed_watermark_at_full_stack_keeps_title_star(self, qapp, window, hooks, workdir):
        """GUI 可达路径：栈满 20 步后以空文字应用水印（edit() 内抛 ValueError），
        撤销到底时标题星号必须保持（内容与磁盘不同，不能显示为未修改）。"""
        path = make_numbered_pdf(os.path.join(workdir, "d10_gui.pdf"), count=2)
        assert open_path(qapp, window, path)
        assert not window.windowTitle().startswith("*")
        for _ in range(self.MAX_STEPS):
            window.rotate_pages(90)
        qapp.processEvents()
        assert window.document.undo_depth == self.MAX_STEPS
        assert window.windowTitle().startswith("* ")
        warns_before = len(hooks.warns)
        window._on_watermark_requested({"kind": "text", "text": "", "scope": "all"})
        qapp.processEvents()
        assert len(hooks.warns) == warns_before + 1
        title, message = hooks.warns[-1]
        assert title == "水印参数有误"
        assert "请输入水印文字" in message
        assert window.document.undo_depth == self.MAX_STEPS - 1
        assert window.document.is_dirty is True
        assert window.windowTitle().startswith("* "), "失败的编辑后标题仍应带星号"
        # 撤销到底：第 0 页停在旋转 90°（磁盘为 0°）→ 必须仍带星号
        for _ in range(self.MAX_STEPS - 1):
            window.undo()
            qapp.processEvents()
            assert window.windowTitle().startswith("* ")
        assert window.document.undo_depth == 0
        assert window.document.page(0).rotation == 90
        assert window.document.is_dirty is True
        assert window.windowTitle().startswith("* "), "内容与磁盘不同，撤销到底也不应去掉星号"
