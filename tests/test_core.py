"""核心层（不依赖 Qt）单元 / 集成测试。

覆盖维度：
- 打开 / 密码认证 / 损坏文件 / 异常类型
- 渲染尺寸、像素非空
- 撤销 / 重做（栈深上限、新操作清空重做、异常回滚、边界）
- 页面管理（旋转 / 删除 / 复制 / 移动 / 重排 / 提取 / 拆分 / 合并 / 插入）
- 批注与内容编辑（文字 / 高亮 / 手绘 / 形状 / 图片 / 便签 / 列表 / 删除 / 持久化）
- 文字 / 图片水印（像素变化、透明度、撤销）
- 查找、导出图片、压缩
- 保存原子性、中文/空格路径、加密保留
"""

from __future__ import annotations

import hashlib
import os
import shutil

import pymupdf
import pytest

from helpers import (
    BROKEN_PDF,
    SAMPLE_B,
    SAMPLE_ENC,
    SAMPLE_ZH,
    STAMP_PNG,
    mean_abs_diff,
    make_numbered_pdf,
    make_transparent_annotation_pdf,
    render_bytes,
)
from pdf_editor.core import annotations, export, search, watermark
from pdf_editor.core.document import (
    PdfDocument,
    PdfError,
    PdfOpenError,
    PdfPageRangeError,
    PdfPasswordError,
    PdfPasswordRequired,
    parse_page_ranges,
)


# ======================================================================
# 辅助
# ======================================================================
def open_sample(password: str | None = None) -> PdfDocument:
    doc = PdfDocument()
    doc.open(SAMPLE_ZH, password)
    return doc


def page_labels(document: PdfDocument) -> list[str]:
    """用每页唯一文本（PAGE1/PAGE2... 或 A1/B1...）表示页面顺序。"""
    labels = []
    for i in range(document.page_count):
        text = document.page_text(i).strip()
        labels.append(text.split()[0] if text else "")
    return labels


def file_sha1(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha1(handle.read()).hexdigest()


def assert_no_save_tmp(folder: str) -> None:
    leftovers = [name for name in os.listdir(folder) if name.startswith(".pdfsave_")]
    assert leftovers == [], f"发现未清理的保存临时文件: {leftovers}"


# ======================================================================
# 页码范围解析
# ======================================================================
class TestParsePageRanges:
    def test_standard_ranges(self):
        assert parse_page_ranges("1-3,5", 6) == [[0, 1, 2], [4]]
        assert parse_page_ranges("2", 6) == [[1]]
        assert parse_page_ranges("4-4", 6) == [[3]]
        assert parse_page_ranges("1-6", 6) == [list(range(6))]

    def test_chinese_separators_and_spaces(self):
        assert parse_page_ranges(" 1 - 2 ， 4 ； 5 ", 6) == [[0, 1], [3], [4]]
        assert parse_page_ranges("1、3", 6) == [[0], [2]]
        assert parse_page_ranges("1~2", 6) == [[0, 1]]

    @pytest.mark.parametrize("spec", ["", "  ", "abc", "0", "7", "3-1", "1-2-3", "1-", "-2", "1,,x"])
    def test_invalid_ranges_raise(self, spec):
        with pytest.raises(PdfPageRangeError):
            parse_page_ranges(spec, 6)

    def test_out_of_range_and_empty_document(self):
        with pytest.raises(PdfPageRangeError):
            parse_page_ranges("1-7", 6)
        with pytest.raises(PdfPageRangeError):
            parse_page_ranges("1", 0)


# ======================================================================
# 打开 / 认证 / 关闭
# ======================================================================
class TestOpenAndAuth:
    def test_open_normal_pdf(self):
        doc = open_sample()
        assert doc.is_open
        assert doc.page_count == 6
        assert doc.is_dirty is False
        assert doc.is_encrypted is False
        assert doc.undo_depth == 0
        assert doc.can_undo is False and doc.can_redo is False
        assert os.path.abspath(doc.path) == os.path.abspath(SAMPLE_ZH)
        assert doc.file_name == "sample_zh.pdf"

    def test_open_missing_file_raises_open_error(self, workdir):
        doc = PdfDocument()
        with pytest.raises(PdfOpenError):
            doc.open(os.path.join(workdir, "不存在.pdf"))
        assert not doc.is_open

    def test_open_directory_raises_open_error(self, workdir):
        doc = PdfDocument()
        with pytest.raises(PdfOpenError):
            doc.open(workdir)

    def test_open_corrupted_file_raises_open_error(self):
        doc = PdfDocument()
        with pytest.raises(PdfOpenError):
            doc.open(BROKEN_PDF)
        assert not doc.is_open

    def test_empty_path_raises(self):
        with pytest.raises(PdfOpenError):
            PdfDocument().open("")

    def test_encrypted_requires_password(self):
        doc = PdfDocument()
        with pytest.raises(PdfPasswordRequired):
            doc.open(SAMPLE_ENC)
        assert not doc.is_open

    def test_encrypted_wrong_password(self):
        doc = PdfDocument()
        with pytest.raises(PdfPasswordError):
            doc.open(SAMPLE_ENC, "wrong-password")
        assert not doc.is_open

    def test_encrypted_right_password(self):
        doc = PdfDocument()
        doc.open(SAMPLE_ENC, "123456")
        assert doc.page_count == 3
        assert doc.is_encrypted is True
        assert doc.page_text(0).strip() != ""

    def test_close_resets_state(self):
        doc = open_sample()
        doc.rotate_pages([0], 90)
        doc.close()
        assert doc.is_open is False
        assert doc.page_count == 0
        assert doc.undo_depth == 0 and doc.can_redo is False
        assert doc.file_name == "未命名.pdf"
        with pytest.raises(PdfError):
            _ = doc.doc

    def test_open_replaces_document_and_clears_history(self):
        doc = open_sample()
        doc.rotate_pages([0], 90)
        doc.open(SAMPLE_B)
        assert doc.page_count == 3
        assert doc.undo_depth == 0
        assert doc.is_dirty is False


# ======================================================================
# 渲染 / 文本
# ======================================================================
class TestRenderAndText:
    def test_render_dimensions_and_pixels(self):
        doc = open_sample()
        pix = doc.render_page(0, 1.0)
        assert abs(pix.width - 595.28) <= 1.5
        assert abs(pix.height - 841.89) <= 1.5
        assert pix.n == 3 and pix.alpha == 0
        data = bytes(pix.samples)
        assert len(data) == pix.width * pix.height * 3
        assert len(set(data[:: 997])) > 10, "渲染结果疑似空白页"
        # 页面顶部有橙色页眉，说明确实是示例内容
        assert max(data) > 200 and min(data) < 60

    def test_render_zoom_scales_dimensions(self):
        doc = open_sample()
        base = doc.render_page(0, 1.0)
        double = doc.render_page(0, 2.0)
        half = doc.render_page(0, 0.5)
        assert abs(double.width - 2 * base.width) <= 2
        assert abs(double.height - 2 * base.height) <= 2
        assert abs(half.width - base.width / 2) <= 2
        assert abs(half.height - base.height / 2) <= 2

    def test_render_dpr_scales_dimensions(self):
        doc = open_sample()
        base = doc.render_page(0, 1.0, dpr=1.0)
        hidpi = doc.render_page(0, 1.0, dpr=2.0)
        assert abs(hidpi.width - 2 * base.width) <= 2
        assert abs(hidpi.height - 2 * base.height) <= 2

    def test_render_invalid_page_raises(self):
        doc = open_sample()
        with pytest.raises(PdfPageRangeError):
            doc.render_page(99, 1.0)
        with pytest.raises(PdfPageRangeError):
            doc.render_page(-1, 1.0)

    def test_page_size_and_sizes(self):
        doc = open_sample()
        w, h = doc.page_size(0)
        assert abs(w - 595.28) <= 1 and abs(h - 841.89) <= 1
        sizes = doc.page_sizes()
        assert len(sizes) == 6
        assert all(abs(s[0] - w) <= 1 for s in sizes)

    def test_page_text_contains_chinese(self):
        doc = open_sample()
        text0 = doc.page_text(0)
        assert "示例报告" in text0
        assert "示例文档" in text0
        assert doc.page_text(1) != text0

    def test_page_label(self):
        doc = open_sample()
        assert "第 1 页" in doc.page_label(0) and "6" in doc.page_label(0)


# ======================================================================
# 撤销 / 重做
# ======================================================================
class TestUndoRedo:
    def test_rotate_undo_redo(self):
        doc = open_sample()
        assert doc.page_size(0)[0] < doc.page_size(0)[1]
        doc.rotate_pages([0], 90)
        assert doc.page(0).rotation == 90
        assert doc.page_size(0)[0] > doc.page_size(0)[1]
        assert doc.is_dirty is True and doc.can_undo and not doc.can_redo

        assert doc.undo() is True
        assert doc.page(0).rotation == 0
        assert doc.can_redo is True

        assert doc.redo() is True
        assert doc.page(0).rotation == 90
        assert doc.can_redo is False

    def test_undo_without_history_returns_false(self):
        doc = open_sample()
        assert doc.undo() is False
        assert doc.redo() is False

    def test_new_edit_clears_redo_stack(self):
        doc = open_sample()
        doc.rotate_pages([0], 90)
        doc.undo()
        assert doc.can_redo is True
        doc.rotate_pages([0], 180)
        assert doc.can_redo is False
        assert doc.page(0).rotation == 180

    def test_undo_depth_capped_at_20(self):
        doc = open_sample()
        for _ in range(25):
            doc.rotate_pages([0], 90)
        assert doc.undo_depth == 20
        undone = 0
        while doc.undo():
            undone += 1
        assert undone == 20
        assert doc.undo() is False

    def test_failed_edit_rolls_back(self):
        doc = open_sample()
        rev = doc.revision
        with pytest.raises(RuntimeError):
            with doc.edit() as pymupdf_doc:
                pymupdf_doc[0].set_rotation(90)
                raise RuntimeError("模拟编辑异常")
        assert doc.page(0).rotation == 0
        assert doc.undo_depth == 0
        assert doc.is_dirty is False
        assert doc.revision >= rev

    def test_watermark_edit_undo_restores_pixels(self):
        doc = open_sample()
        before = render_bytes(doc, 0)
        with doc.edit() as d:
            watermark.add_text_watermark(d, [0], watermark.TextWatermark(text="临时水印"))
        after = render_bytes(doc, 0)
        assert mean_abs_diff(before, after) > 0.01
        doc.undo()
        restored = render_bytes(doc, 0)
        assert mean_abs_diff(before, restored) < 1e-9
        doc.redo()
        assert mean_abs_diff(before, render_bytes(doc, 0)) > 0.01


# ======================================================================
# 页面管理
# ======================================================================
class TestPageManagement:
    def _numbered_doc(self, workdir, count=5, name="num.pdf", prefix="PAGE") -> PdfDocument:
        path = make_numbered_pdf(os.path.join(workdir, name), count=count, prefix=prefix)
        doc = PdfDocument()
        doc.open(path)
        return doc

    def test_labels_sanity(self, workdir):
        doc = self._numbered_doc(workdir)
        assert page_labels(doc) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4", "PAGE5"]

    def test_rotate_multiple_and_back(self, workdir):
        doc = self._numbered_doc(workdir)
        doc.rotate_pages([1, 3], 90)
        assert doc.page(0).rotation == 0
        assert doc.page(1).rotation == 90 and doc.page(3).rotation == 90
        doc.rotate_pages([1, 3], -90)
        assert doc.page(1).rotation == 0 and doc.page(3).rotation == 0
        doc.rotate_pages([0], 360)
        assert doc.page(0).rotation == 0

    def test_rotate_rejects_empty_and_out_of_range(self, workdir):
        doc = self._numbered_doc(workdir)
        with pytest.raises(PdfPageRangeError):
            doc.rotate_pages([], 90)
        with pytest.raises(PdfPageRangeError):
            doc.rotate_pages([9], 90)
        assert doc.undo_depth == 0

    def test_delete_pages_and_keep_order(self, workdir):
        doc = self._numbered_doc(workdir)
        doc.delete_pages([1, 3])
        assert page_labels(doc) == ["PAGE1", "PAGE3", "PAGE5"]
        doc.undo()
        assert page_labels(doc) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4", "PAGE5"]

    def test_delete_all_pages_rejected(self, workdir):
        doc = self._numbered_doc(workdir, count=3)
        with pytest.raises(PdfPageRangeError):
            doc.delete_pages([0, 1, 2])
        assert doc.page_count == 3
        assert doc.undo_depth == 0

    def test_delete_empty_and_out_of_range_rejected(self, workdir):
        doc = self._numbered_doc(workdir, count=3)
        with pytest.raises(PdfPageRangeError):
            doc.delete_pages([])
        with pytest.raises(PdfPageRangeError):
            doc.delete_pages([5])
        assert doc.page_count == 3

    def test_move_up_multiple_preserves_relative_order(self, workdir):
        doc = self._numbered_doc(workdir)
        doc.move_pages([1, 3], -1)
        assert page_labels(doc) == ["PAGE2", "PAGE1", "PAGE4", "PAGE3", "PAGE5"]
        doc.undo()
        assert page_labels(doc) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4", "PAGE5"]

    def test_move_down_multiple_preserves_relative_order(self, workdir):
        doc = self._numbered_doc(workdir)
        doc.move_pages([0, 2], 1)
        assert page_labels(doc) == ["PAGE2", "PAGE1", "PAGE4", "PAGE3", "PAGE5"]

    def test_move_contiguous_block(self, workdir):
        doc = self._numbered_doc(workdir)
        doc.move_pages([2, 3], -1)
        assert page_labels(doc) == ["PAGE1", "PAGE3", "PAGE4", "PAGE2", "PAGE5"]

    def test_move_boundary_keeps_order(self, workdir):
        doc = self._numbered_doc(workdir)
        doc.move_pages([0], -1)
        assert page_labels(doc) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4", "PAGE5"]
        doc.move_pages([4], 1)
        assert page_labels(doc) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4", "PAGE5"]

    def test_move_delta_zero_noop(self, workdir):
        doc = self._numbered_doc(workdir)
        doc.move_pages([0, 1], 0)
        assert page_labels(doc) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4", "PAGE5"]

    def test_move_rejects_empty_and_out_of_range(self, workdir):
        doc = self._numbered_doc(workdir)
        with pytest.raises(PdfPageRangeError):
            doc.move_pages([], -1)
        with pytest.raises(PdfPageRangeError):
            doc.move_pages([10], -1)

    def test_reorder_pages_and_undo(self, workdir):
        doc = self._numbered_doc(workdir)
        doc.reorder_pages([4, 3, 2, 1, 0])
        assert page_labels(doc) == ["PAGE5", "PAGE4", "PAGE3", "PAGE2", "PAGE1"]
        doc.undo()
        assert page_labels(doc) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4", "PAGE5"]

    def test_reorder_invalid_order_rejected(self, workdir):
        doc = self._numbered_doc(workdir)
        for bad in ([0, 0, 1, 2, 3], [0, 1, 2], [0, 1, 2, 3, 9]):
            with pytest.raises(PdfPageRangeError):
                doc.reorder_pages(bad)
        assert page_labels(doc) == ["PAGE1", "PAGE2", "PAGE3", "PAGE4", "PAGE5"]
        assert doc.undo_depth == 0

    def test_duplicate_pages_in_place(self, workdir):
        doc = self._numbered_doc(workdir)
        order = doc.duplicate_pages([0, 2])
        assert doc.page_count == 7
        assert page_labels(doc) == ["PAGE1", "PAGE1", "PAGE2", "PAGE3", "PAGE3", "PAGE4", "PAGE5"]
        assert order == [0, 0, 1, 2, 2, 3, 4]
        doc.undo()
        assert doc.page_count == 5

    def test_duplicate_empty_rejected(self, workdir):
        doc = self._numbered_doc(workdir)
        with pytest.raises(PdfPageRangeError):
            doc.duplicate_pages([])

    def test_append_and_insert_pdf(self, workdir):
        doc = self._numbered_doc(workdir, count=3, name="a.pdf", prefix="A")
        b_path = make_numbered_pdf(os.path.join(workdir, "b.pdf"), count=2, prefix="B")

        added = doc.append_pdf(b_path)
        assert added == 2
        assert page_labels(doc) == ["A1", "A2", "A3", "B1", "B2"]

        added = doc.append_pdf(b_path, start_at=1)
        assert added == 2
        assert page_labels(doc) == ["A1", "B1", "B2", "A2", "A3", "B1", "B2"]

        doc.undo()
        doc.undo()
        assert page_labels(doc) == ["A1", "A2", "A3"]

    def test_insert_documents_keeps_order(self, workdir):
        doc = self._numbered_doc(workdir, count=3, name="main.pdf", prefix="A")
        b_path = make_numbered_pdf(os.path.join(workdir, "b2.pdf"), count=2, prefix="B")
        total = doc.insert_documents([b_path, b_path], start_at=2)
        assert total == 4
        assert page_labels(doc) == ["A1", "A2", "B1", "B2", "B1", "B2", "A3"]

    def test_append_invalid_or_encrypted_pdf_rejected(self, workdir):
        doc = self._numbered_doc(workdir, count=3)
        with pytest.raises(PdfOpenError):
            doc.append_pdf(os.path.join(workdir, "missing.pdf"))
        with pytest.raises(PdfOpenError):
            doc.append_pdf(SAMPLE_ENC)
        assert doc.page_count == 3
        assert doc.undo_depth == 0


# ======================================================================
# 保存
# ======================================================================
class TestSave:
    def test_save_over_opened_file_updates_original(self, workdir):
        """核心场景：打开文件 → 编辑 → Ctrl+S 覆盖保存（Windows 上必须可用）。"""
        target = os.path.join(workdir, "sample_copy.pdf")
        shutil.copyfile(SAMPLE_ZH, target)
        doc = PdfDocument()
        doc.open(target)
        doc.rotate_pages([0], 90)

        written = doc.save()  # 期望覆盖当前已打开的文件

        assert os.path.abspath(written) == os.path.abspath(target)
        assert doc.is_dirty is False
        with pymupdf.open(target) as reopened:
            assert reopened.page_count == 6
            assert reopened[0].rotation == 90
        assert_no_save_tmp(workdir)

    def test_save_as_new_path_preserves_original(self, workdir):
        original = os.path.join(workdir, "orig.pdf")
        shutil.copyfile(SAMPLE_ZH, original)
        sha_before = file_sha1(original)

        doc = PdfDocument()
        doc.open(original)
        doc.rotate_pages([0], 90)
        new_path = os.path.join(workdir, "saved_copy.pdf")
        written = doc.save(new_path)

        assert os.path.abspath(written) == os.path.abspath(new_path)
        assert file_sha1(original) == sha_before, "另存为不应改动原文件"
        assert doc.path == os.path.abspath(new_path)
        assert doc.is_dirty is False
        with pymupdf.open(new_path) as reopened:
            assert reopened.page_count == 6 and reopened[0].rotation == 90
        assert_no_save_tmp(workdir)

    def test_save_adds_pdf_extension(self, workdir):
        doc = open_sample()
        doc.rotate_pages([0], 90)
        written = doc.save(os.path.join(workdir, "无扩展名"))
        assert written.lower().endswith(".pdf")
        assert os.path.isfile(written)

    def test_save_failure_cleans_tmp_and_keeps_state(self, workdir):
        original = os.path.join(workdir, "orig2.pdf")
        shutil.copyfile(SAMPLE_ZH, original)
        doc = PdfDocument()
        doc.open(original)
        doc.rotate_pages([0], 90)

        blocked = os.path.join(workdir, "blocked.pdf")
        os.makedirs(blocked)  # 目标是目录，替换必然失败
        with pytest.raises(PdfError):
            doc.save(blocked)
        assert os.path.isdir(blocked)
        assert_no_save_tmp(workdir)
        assert doc.is_dirty is True
        assert doc.path == os.path.abspath(original)

    def test_encrypted_document_save_keeps_password(self, workdir):
        doc = PdfDocument()
        doc.open(SAMPLE_ENC, "123456")
        doc.rotate_pages([0], 90)
        out = os.path.join(workdir, "enc_copy.pdf")
        doc.save(out)

        fresh = PdfDocument()
        with pytest.raises(PdfPasswordRequired):
            fresh.open(out)
        with pytest.raises(PdfPasswordError):
            fresh.open(out, "wrong")
        fresh.open(out, "123456")
        assert fresh.page_count == 3
        assert fresh.is_encrypted is True
        assert fresh.page(0).rotation == 90

    def test_chinese_and_space_paths(self, workdir):
        folder = os.path.join(workdir, "中文 目录", "第二 层")
        os.makedirs(folder, exist_ok=True)
        source = os.path.join(folder, "示例 文档 副本.pdf")
        shutil.copyfile(SAMPLE_ZH, source)

        doc = PdfDocument()
        doc.open(source)
        with doc.edit() as d:
            assert annotations.add_text_box(d[0], pymupdf.Rect(60, 420, 500, 520), "中文路径测试", fontsize=16)
        target = os.path.join(folder, "新 文档 输出.pdf")
        doc.save(target)
        assert os.path.isfile(target)

        reopened = PdfDocument()
        reopened.open(target)
        assert reopened.page_count == 6
        assert "中文路径测试" in reopened.page_text(0)

    def test_new_blank_document(self, workdir):
        doc = PdfDocument()
        doc.new_blank()
        assert doc.page_count == 1
        assert doc.path is None
        assert doc.is_dirty is True
        assert doc.file_name == "未命名.pdf"
        with pytest.raises(PdfError):
            doc.save()

        out = os.path.join(workdir, "blank.pdf")
        doc.save(out)
        assert doc.is_dirty is False
        with pymupdf.open(out) as reopened:
            assert reopened.page_count == 1
            assert abs(reopened[0].rect.width - 595.28) <= 1

    def test_info_fields(self):
        doc = open_sample()
        info = doc.info()
        assert info.page_count == 6
        assert info.file_size == os.path.getsize(SAMPLE_ZH)
        assert info.is_encrypted is False
        assert "PDF" in info.pdf_version
        assert abs(info.first_page_size[0] - 595.28) <= 1
        assert info.path == os.path.abspath(SAMPLE_ZH)

        enc = PdfDocument()
        enc.open(SAMPLE_ENC, "123456")
        assert enc.info().is_encrypted is True
        assert enc.info().page_count == 3


# ======================================================================
# 批注与内容编辑
# ======================================================================
class TestAnnotations:
    def test_hex_rgb_roundtrip(self):
        rgb = annotations.hex_to_rgb("#FF5C38")
        assert rgb[0] == pytest.approx(1.0)
        assert rgb[1] == pytest.approx(92 / 255)
        assert rgb[2] == pytest.approx(56 / 255)
        assert annotations.hex_to_rgb("#fff") == (1.0, 1.0, 1.0)
        assert annotations.hex_to_rgb("gggggg") == (0.0, 0.0, 0.0)
        assert annotations.hex_to_rgb("") == (0.0, 0.0, 0.0)
        assert annotations.rgb_to_hex(rgb) == "#ff5c38"
        assert annotations.rgb_to_hex((1.0, 0.36, 0.22)) == "#ff5c38"

    def test_chinese_font_resolution(self):
        path = annotations.resolve_font_file("微软雅黑")
        assert path and os.path.isfile(path)
        assert os.path.basename(path).lower().startswith(("msyh", "simhei", "simsun"))
        assert annotations.resolve_font_file("宋体") is not None

    def test_add_text_box_chinese_multiline(self, workdir):
        doc = open_sample()
        base = render_bytes(doc, 0)
        content = "第一行中文测试\n第二行 Mixed 123"
        with doc.edit() as d:
            ok = annotations.add_text_box(
                d[0], pymupdf.Rect(60, 400, 520, 560), content,
                font_label="微软雅黑", fontsize=15, color=(0.8, 0.1, 0.1), align="left",
            )
        assert ok is True
        text = doc.page_text(0)
        assert "第一行中文测试" in text
        assert "第二行" in text and "Mixed" in text
        assert mean_abs_diff(render_bytes(doc, 0), base) > 0.01
        assert doc.is_dirty and doc.undo_depth == 1

        out = os.path.join(workdir, "text_saved.pdf")
        doc.save(out)
        reopened = PdfDocument()
        reopened.open(out)
        assert "第一行中文测试" in reopened.page_text(0)
        assert "Mixed" in reopened.page_text(0)
        assert mean_abs_diff(render_bytes(reopened, 0), base) > 0.01

    def test_text_alignment_changes_layout(self):
        def render_align(align: str) -> bytes:
            doc = open_sample()
            with doc.edit() as d:
                annotations.add_text_box(
                    d[0], pymupdf.Rect(100, 400, 480, 480), "对齐方式测试文本", fontsize=18, align=align,
                )
            return render_bytes(doc, 0)

        left, center, right = render_align("left"), render_align("center"), render_align("right")
        assert mean_abs_diff(left, center) > 0.005
        assert mean_abs_diff(left, right) > 0.005
        assert mean_abs_diff(center, right) > 0.005

    def test_text_box_rejects_invalid_input(self):
        doc = open_sample()
        page = doc.page(0)
        assert annotations.add_text_box(page, pymupdf.Rect(60, 400, 500, 500), "   ") is False
        assert annotations.add_text_box(page, pymupdf.Rect(0, 0, 3, 3), "文字") is False

    def test_text_undo_removes_text(self):
        doc = open_sample()
        with doc.edit() as d:
            assert annotations.add_text_box(d[0], pymupdf.Rect(60, 400, 500, 520), "可撤销文字", fontsize=16)
        assert "可撤销文字" in doc.page_text(0)
        doc.undo()
        assert "可撤销文字" not in doc.page_text(0)

    def test_selection_quads_and_highlight(self):
        doc = open_sample()
        page = doc.page(0)
        quads = annotations.selection_quads(page, pymupdf.Rect(36, 92, 560, 330))
        assert len(quads) >= 1
        assert all(q.width > 0 and q.height > 0 for q in quads)
        assert annotations.selection_quads(page, pymupdf.Rect(0, 0, 1, 1)) == []

        base = render_bytes(doc, 0)
        with doc.edit() as d:
            ok = annotations.add_highlight(
                d[0], quads, color=(1.0, 0.88, 0.3), opacity=0.45, content="高亮测试",
            )
        assert ok is True
        assert mean_abs_diff(render_bytes(doc, 0), base) > 0.005
        items = annotations.list_annotations(doc.doc)
        assert len(items) == 1
        assert items[0].kind == "高亮" and items[0].ours is True
        assert items[0].page_index == 0

    def test_highlight_rejects_empty(self):
        doc = open_sample()
        assert annotations.add_highlight(doc.page(0), []) is False

    def test_ink_annotation(self):
        doc = open_sample()
        base = render_bytes(doc, 0)
        strokes = [[(100, 600), (140, 620), (180, 610)], [(200, 600), (240, 640)]]
        with doc.edit() as d:
            ok = annotations.add_ink(d[0], strokes, color=(0.85, 0.16, 0.16), width=3.0)
        assert ok is True
        assert mean_abs_diff(render_bytes(doc, 0), base) > 0.005
        items = annotations.list_annotations(doc.doc)
        assert len(items) == 1 and items[0].kind == "手绘" and items[0].ours
        # 单点笔画也应生成可见墨迹
        with doc.edit() as d:
            assert annotations.add_ink(d[0], [[(300, 600)]]) is True
        assert len(annotations.list_annotations(doc.doc)) == 2
        assert annotations.add_ink(doc.page(0), []) is False

    @pytest.mark.parametrize(
        "kind,expected",
        [("rect", "矩形"), ("ellipse", "椭圆"), ("line", "直线/箭头"), ("arrow", "直线/箭头")],
    )
    def test_shape_annotations(self, kind, expected):
        doc = open_sample()
        base = render_bytes(doc, 0)
        with doc.edit() as d:
            ok = annotations.add_shape(
                d[0], kind, (100, 400), (280, 520),
                stroke=(0.12, 0.43, 0.92), width=3.0, fill=(1.0, 0.9, 0.3) if kind in ("rect", "ellipse") else None,
            )
        assert ok is True
        assert mean_abs_diff(render_bytes(doc, 0), base) > 0.005
        items = annotations.list_annotations(doc.doc)
        assert len(items) == 1
        assert items[0].kind == expected and items[0].ours is True

    def test_shape_fill_makes_difference(self):
        def render(shape_kind, fill):
            doc = open_sample()
            with doc.edit() as d:
                annotations.add_shape(d[0], shape_kind, (100, 400), (280, 520), stroke=(0.1, 0.1, 0.1), fill=fill)
            return render_bytes(doc, 0)

        assert mean_abs_diff(render("rect", (1.0, 0.9, 0.1)), render("rect", None)) > 0.005
        assert mean_abs_diff(render("ellipse", (1.0, 0.9, 0.1)), render("ellipse", None)) > 0.005

    def test_shape_rejects_degenerate(self):
        doc = open_sample()
        page = doc.page(0)
        assert annotations.add_shape(page, "rect", (10, 10), (10.4, 10.4)) is False
        assert annotations.add_shape(page, "ellipse", (10, 10), (10.4, 10.4)) is False
        assert annotations.add_shape(page, "line", (50, 50), (50, 50)) is False
        assert annotations.add_shape(page, "arrow", (50, 50), (50.1, 50.1)) is False

    def test_note_annotation(self):
        doc = open_sample()
        base = render_bytes(doc, 0)
        with doc.edit() as d:
            ok = annotations.add_note(d[0], (200, 300), "请复核这一段")
        assert ok is True
        assert mean_abs_diff(render_bytes(doc, 0), base) > 0.005
        items = annotations.list_annotations(doc.doc)
        assert len(items) == 1
        assert items[0].kind == "便签" and items[0].ours is True
        assert items[0].content == "请复核这一段"
        assert "请复核" in items[0].summary
        assert annotations.add_note(doc.page(0), (10, 10), "   ") is False

    def test_image_insert_and_opacity(self):
        doc = open_sample()
        base = render_bytes(doc, 0)
        with doc.edit() as d:
            ok = annotations.insert_image_file(d[0], pymupdf.Rect(300, 500, 460, 575), STAMP_PNG)
        assert ok is True
        assert mean_abs_diff(render_bytes(doc, 0), base) > 0.01
        assert len(doc.page(0).get_images(full=True)) == 1

        doc2 = open_sample()
        with doc2.edit() as d:
            assert annotations.insert_image_file(d[0], pymupdf.Rect(300, 500, 460, 575), STAMP_PNG, opacity=0.5) is True
        assert len(doc2.page(0).get_images(full=True)) == 1
        assert mean_abs_diff(render_bytes(doc2, 0), base) > 0.005

    def test_image_insert_rejects_invalid(self, workdir):
        doc = open_sample()
        page = doc.page(0)
        assert annotations.insert_image_file(page, pymupdf.Rect(10, 10, 200, 150), os.path.join(workdir, "no.png")) is False
        assert annotations.insert_image_file(page, pymupdf.Rect(10, 10, 11, 11), STAMP_PNG) is False

    def test_list_and_delete_annotations_and_reopen(self, workdir):
        doc = open_sample()
        with doc.edit() as d:
            annotations.add_highlight(d[0], [pymupdf.Rect(60, 100, 260, 122)], content="重点")
        with doc.edit() as d:
            annotations.add_note(d[0], (120, 660), "便签内容")
        with doc.edit() as d:
            annotations.add_shape(d[0], "rect", (80, 300), (220, 380))

        items = annotations.list_annotations(doc.doc)
        assert [i.kind for i in items] == ["高亮", "便签", "矩形"]
        assert all(i.ours for i in items)
        assert len(annotations.list_annotations(doc.doc, only_ours=True)) == 3

        out = os.path.join(workdir, "annots_saved.pdf")
        doc.save(out)
        reopened = PdfDocument()
        reopened.open(out)
        again = annotations.list_annotations(reopened.doc)
        assert [i.kind for i in again] == ["高亮", "便签", "矩形"]
        assert all(i.ours for i in again)
        assert any(i.content == "便签内容" for i in again)

        # 删除指定批注（首次删除应精确命中）
        target = again[1]
        with reopened.edit() as d:
            assert annotations.delete_annotation(d, target.page_index, target.xref) is True
        remaining = annotations.list_annotations(reopened.doc)
        assert [i.kind for i in remaining] == ["高亮", "矩形"]
        assert annotations.delete_annotation(reopened.doc, 99, target.xref) is False

    def test_delete_stale_xref_must_not_delete_other_annotation(self):
        """删除一条批注后，再用旧的（已失效的）xref 删除，返回 False 且不能误删其它批注。"""
        doc = open_sample()
        with doc.edit() as d:
            annotations.add_highlight(d[0], [pymupdf.Rect(60, 100, 260, 122)], content="重点")
        with doc.edit() as d:
            annotations.add_note(d[0], (120, 660), "便签内容")
        with doc.edit() as d:
            annotations.add_shape(d[0], "rect", (80, 300), (220, 380))
        before = annotations.list_annotations(doc.doc)
        assert [i.kind for i in before] == ["高亮", "便签", "矩形"]
        note_xref = before[1].xref
        with doc.edit() as d:
            assert annotations.delete_annotation(d, 0, note_xref) is True
        assert [i.kind for i in annotations.list_annotations(doc.doc)] == ["高亮", "矩形"]

        # 已删除的 xref 不应再次命中任何批注
        with doc.edit() as d:
            removed = annotations.delete_annotation(d, 0, note_xref)
        assert removed is False, "使用已失效的 xref 删除时不应误删其它批注"
        assert [i.kind for i in annotations.list_annotations(doc.doc)] == ["高亮", "矩形"]

    def test_foreign_annotation_recognition(self, workdir):
        foreign = make_transparent_annotation_pdf(os.path.join(workdir, "foreign.pdf"), count=2)
        doc = PdfDocument()
        doc.open(foreign)
        items = annotations.list_annotations(doc.doc)
        assert len(items) >= 2
        assert all(item.kind == "便签" for item in items)
        assert all(item.ours is False for item in items)
        assert annotations.list_annotations(doc.doc, only_ours=True) == []
        with doc.edit() as d:
            annotations.add_note(d[0], (300, 300), "本应用便签")
        ours = annotations.list_annotations(doc.doc, only_ours=True)
        assert len(ours) == 1 and ours[0].ours and ours[0].content == "本应用便签"


# ======================================================================
# 水印
# ======================================================================
class TestWatermark:
    def test_text_watermark_on_selected_pages(self, workdir):
        doc = open_sample()
        base = {i: render_bytes(doc, i) for i in range(3)}
        with doc.edit() as d:
            touched = watermark.add_text_watermark(
                d, [1, 2],
                watermark.TextWatermark(text="内部资料 请勿外传", font_size=40, opacity=0.35, angle=-30, tile=False),
            )
        assert touched == 2
        assert mean_abs_diff(render_bytes(doc, 0), base[0]) < 1e-9, "未选中的页面不应改变"
        assert mean_abs_diff(render_bytes(doc, 1), base[1]) > 0.005
        assert mean_abs_diff(render_bytes(doc, 2), base[2]) > 0.005

        out = os.path.join(workdir, "wm_text.pdf")
        doc.save(out)
        reopened = PdfDocument()
        reopened.open(out)
        assert mean_abs_diff(render_bytes(reopened, 1), base[1]) > 0.005
        assert os.path.getsize(out) < 2_000_000, "水印字体应做子集化，文件体积不应暴涨"

    def test_text_watermark_rejects_invalid(self):
        doc = open_sample()
        with doc.edit() as d:
            with pytest.raises(ValueError):
                watermark.add_text_watermark(d, [0], watermark.TextWatermark(text="   "))
            with pytest.raises(ValueError):
                watermark.add_text_watermark(d, [], watermark.TextWatermark(text="水印"))
            with pytest.raises(ValueError):
                watermark.add_text_watermark(d, [99], watermark.TextWatermark(text="水印"))

    def test_text_watermark_opacity_effect(self):
        def render_with(opacity: float) -> bytes:
            doc = open_sample()
            with doc.edit() as d:
                watermark.add_text_watermark(
                    d, [0],
                    watermark.TextWatermark(text="透明度测试", font_size=56, opacity=opacity, angle=0, tile=False),
                )
            return render_bytes(doc, 0)

        base = render_bytes(open_sample(), 0)
        low = mean_abs_diff(base, render_with(0.05))
        high = mean_abs_diff(base, render_with(0.9))
        assert low > 0.0
        assert high > low * 2

    def test_text_watermark_tile_position_angle(self):
        def render(**kwargs) -> bytes:
            doc = open_sample()
            opts = watermark.TextWatermark(text="平铺水印", font_size=36, opacity=0.3)
            for key, value in kwargs.items():
                setattr(opts, key, value)
            with doc.edit() as d:
                watermark.add_text_watermark(d, [0], opts)
            return render_bytes(doc, 0)

        base = render_bytes(open_sample(), 0)
        tiled = render(tile=True)
        single = render(tile=False, position=watermark.POSITION_CENTER)
        top_left = render(tile=False, position=watermark.POSITION_TOP_LEFT)
        bottom_right = render(tile=False, position=watermark.POSITION_BOTTOM_RIGHT)
        angled = render(tile=False, angle=-45)

        assert mean_abs_diff(base, tiled) > mean_abs_diff(base, single) * 2
        assert mean_abs_diff(top_left, bottom_right) > 0.0005
        assert mean_abs_diff(single, angled) > 0.0005

    def test_image_watermark_visible_and_opacity(self):
        base = render_bytes(open_sample(), 0)

        def render_with(opacity: float, **extra) -> bytes:
            doc = open_sample()
            opts = watermark.ImageWatermark(image_path=STAMP_PNG, opacity=opacity, scale=0.4, **extra)
            with doc.edit() as d:
                touched = watermark.add_image_watermark(d, [0], opts)
            assert touched == 1
            return render_bytes(doc, 0)

        low = mean_abs_diff(base, render_with(0.1))
        high = mean_abs_diff(base, render_with(0.9))
        assert low > 0.001 and high > low * 2
        # 平铺应比单个覆盖更多像素
        tiled = render_with(0.5, tile=True)
        single = render_with(0.5, tile=False)
        assert mean_abs_diff(base, tiled) > mean_abs_diff(base, single)
        # 旋转 90° 外观应不同
        assert mean_abs_diff(render_with(0.5, rotate=0), render_with(0.5, rotate=90)) > 0.005

    def test_image_watermark_rejects_invalid(self, workdir):
        doc = open_sample()
        with doc.edit() as d:
            with pytest.raises(ValueError):
                watermark.add_image_watermark(d, [0], watermark.ImageWatermark(image_path=os.path.join(workdir, "no.png")))
            with pytest.raises(ValueError):
                watermark.add_image_watermark(d, [], watermark.ImageWatermark(image_path=STAMP_PNG))

    def test_image_watermark_after_annotation_delete_still_visible(self):
        """回归：先插入图片 + 删除批注后，再应用图片水印，水印必须真实可见。"""
        doc = open_sample()
        with doc.edit() as d:
            annotations.add_highlight(d[0], [pymupdf.Rect(60, 100, 260, 122)])
        with doc.edit() as d:
            annotations.insert_image_file(d[0], pymupdf.Rect(300, 500, 460, 575), STAMP_PNG)
        items = annotations.list_annotations(doc.doc)
        assert items
        with doc.edit() as d:
            annotations.delete_annotation(d, items[0].page_index, items[0].xref)

        before = render_bytes(doc, 2)
        with doc.edit() as d:
            touched = watermark.add_image_watermark(
                d, [2], watermark.ImageWatermark(image_path=STAMP_PNG, opacity=0.6, scale=0.5),
            )
        assert touched == 1
        after = render_bytes(doc, 2)
        assert mean_abs_diff(before, after) > 0.005, "图片水印未渲染（疑似颜色空间损坏）"

    def test_text_watermark_merged_opacity_and_undo(self):
        doc = open_sample()
        before = render_bytes(doc, 0)
        with doc.edit() as d:
            watermark.add_text_watermark(d, [0], watermark.TextWatermark(text="撤销水印", opacity=0.4))
        after = render_bytes(doc, 0)
        assert mean_abs_diff(before, after) > 0.005
        doc.undo()
        assert mean_abs_diff(before, render_bytes(doc, 0)) < 1e-9


# ======================================================================
# 查找
# ======================================================================
class TestSearch:
    def test_search_across_pages(self):
        doc = open_sample()
        hits = search.search_document(doc.doc, "示例报告")
        assert len(hits) == 6
        assert {h.page_index for h in hits} == set(range(6))
        for hit in hits:
            x0, y0, x1, y1 = hit.rect
            assert x1 > x0 and y1 > y0
            assert 0 <= x0 and x1 <= 596 and 0 <= y0 and y1 <= 843
            assert "示例报告" in hit.snippet

    def test_search_hits_sorted_and_filtered_by_page(self):
        doc = open_sample()
        hits = search.search_document(doc.doc, "示例")
        assert len(hits) > 20
        pages = [h.page_index for h in hits]
        assert pages == sorted(pages)
        assert set(pages) == set(range(6))
        page2 = search.hits_on_page(hits, 2)
        assert page2 and all(h.page_index == 2 for h in page2)

    def test_search_ascii_is_case_insensitive(self):
        doc = open_sample()
        upper = search.search_document(doc.doc, "PDF")
        lower = search.search_document(doc.doc, "pdf")
        assert len(upper) == len(lower) > 0

    def test_search_with_space_matches_nbsp(self):
        doc = open_sample()
        hits = search.search_document(doc.doc, "第 1 页")
        assert len(hits) >= 2
        assert all(h.page_index == 0 for h in hits)

    def test_search_no_result_and_empty(self):
        doc = open_sample()
        assert search.search_document(doc.doc, "完全不存在的关键词XYZ") == []
        assert search.search_document(doc.doc, "") == []
        assert search.search_document(doc.doc, "   ") == []


# ======================================================================
# 导出 / 提取 / 拆分 / 压缩
# ======================================================================
class TestExportSplitCompress:
    def test_export_png_naming_and_size(self, workdir):
        doc = open_sample()
        out_dir = os.path.join(workdir, "导出 图片")
        files = export.export_pages_as_images(
            doc.doc, [0, 2], out_dir, fmt="png", dpi=150, prefix="示例文档",
        )
        assert [os.path.basename(f) for f in files] == ["示例文档_p001.png", "示例文档_p003.png"]
        for path in files:
            assert os.path.isfile(path) and os.path.getsize(path) > 1000
            pix = pymupdf.Pixmap(path)
            expected_w = 595.28 * 150 / 72
            expected_h = 841.89 * 150 / 72
            assert abs(pix.width - expected_w) <= 2
            assert abs(pix.height - expected_h) <= 2
            assert len(set(bytes(pix.samples)[::997])) > 10

    def test_export_dpi_variants_and_jpg(self, workdir):
        doc = open_sample()
        out_dir = os.path.join(workdir, "out")
        png96 = export.export_pages_as_images(doc.doc, [0], out_dir, fmt="png", dpi=96, prefix="p")[0]
        jpg300 = export.export_pages_as_images(doc.doc, [0], out_dir, fmt="jpg", dpi=300, prefix="q")[0]
        p96 = pymupdf.Pixmap(png96)
        assert abs(p96.width - 595.28 * 96 / 72) <= 2
        assert os.path.basename(jpg300).endswith(".jpg")
        j = pymupdf.Pixmap(jpg300)
        assert abs(j.width - 595.28 * 300 / 72) <= 3
        assert abs(j.height - 841.89 * 300 / 72) <= 3

    def test_export_progress_and_duplicate_names(self, workdir):
        doc = open_sample()
        out_dir = os.path.join(workdir, "out")
        progress = []
        files = export.export_pages_as_images(
            doc.doc, [0, 1], out_dir, fmt="png", dpi=72, prefix="doc",
            progress=lambda done, total: progress.append((done, total)),
        )
        assert progress == [(1, 2), (2, 2)]
        again = export.export_pages_as_images(doc.doc, [0], out_dir, fmt="png", dpi=72, prefix="doc")
        assert os.path.basename(again[0]) == "doc_p001(1).png", "同名文件应自动追加序号，不覆盖旧文件"
        assert files

    def test_export_rejects_invalid(self, workdir):
        doc = open_sample()
        with pytest.raises(PdfError):
            export.export_pages_as_images(doc.doc, [], workdir)
        with pytest.raises(PdfError):
            export.export_pages_as_images(doc.doc, [0], workdir, dpi=10)
        with pytest.raises(PdfError):
            export.export_pages_as_images(doc.doc, [0], workdir, dpi=1200)

    def test_extract_pages(self, workdir):
        numbered_path = make_numbered_pdf(os.path.join(workdir, "src.pdf"), count=5)
        doc = PdfDocument()
        doc.open(numbered_path)
        target = os.path.join(workdir, "提取 结果.pdf")
        written = export.extract_pages(doc.doc, [1, 3], target)
        assert os.path.abspath(written) == os.path.abspath(target)
        with pymupdf.open(target) as out:
            assert out.page_count == 2
            assert "PAGE2" in out[0].get_text()
            assert "PAGE4" in out[1].get_text()

        auto_ext = export.extract_pages(doc.doc, [0], os.path.join(workdir, "无后缀"))
        assert auto_ext.lower().endswith(".pdf") and os.path.isfile(auto_ext)
        with pytest.raises(PdfPageRangeError):
            export.extract_pages(doc.doc, [], target)

    def test_split_by_ranges(self, workdir):
        numbered_path = make_numbered_pdf(os.path.join(workdir, "src.pdf"), count=6)
        doc = PdfDocument()
        doc.open(numbered_path)
        groups = parse_page_ranges("1-3,5", 6)
        out_dir = os.path.join(workdir, "split")
        files = export.split_document(doc.doc, groups, out_dir, "示例")
        assert [os.path.basename(f) for f in files] == ["示例_part1.pdf", "示例_part2.pdf"]
        with pymupdf.open(files[0]) as first:
            assert first.page_count == 3
            assert "PAGE1" in first[0].get_text() and "PAGE3" in first[2].get_text()
        with pymupdf.open(files[1]) as second:
            assert second.page_count == 1 and "PAGE5" in second[0].get_text()
        with pytest.raises(PdfPageRangeError):
            export.split_document(doc.doc, [], out_dir, "doc")

    def test_split_every_n(self, workdir):
        numbered_path = make_numbered_pdf(os.path.join(workdir, "src.pdf"), count=6)
        doc = PdfDocument()
        doc.open(numbered_path)
        out_dir = os.path.join(workdir, "split_every")
        files = export.split_every(doc.doc, 4, out_dir, "doc")
        assert len(files) == 2
        counts = []
        for path in files:
            with pymupdf.open(path) as item:
                counts.append(item.page_count)
        assert counts == [4, 2]
        with pytest.raises(PdfPageRangeError):
            export.split_every(doc.doc, 0, out_dir, "doc")
        single = export.split_every(doc.doc, 100, out_dir, "one")
        assert len(single) == 1
        with pymupdf.open(single[0]) as only:
            assert only.page_count == 6

    def test_compress_document(self, workdir):
        doc = open_sample()
        source_size = os.path.getsize(SAMPLE_ZH)
        out = os.path.join(workdir, "compressed.pdf")
        result = export.compress_document(doc.doc, out, subset_fonts=True, source_size=source_size)
        assert result.output_path == os.path.abspath(out)
        assert result.before_size == source_size
        assert result.after_size == os.path.getsize(out)
        assert result.page_count == 6
        assert result.before_size > 0 and result.after_size > 0
        assert result.after_size <= result.before_size, "示例文档压缩后体积不应增大"
        assert result.saved_bytes == max(0, result.before_size - result.after_size)
        assert 0.0 <= result.saved_percent <= 100.0
        assert result.saved_percent == pytest.approx(result.saved_bytes / result.before_size * 100, abs=0.01)

        with pymupdf.open(out) as reopened:
            assert reopened.page_count == 6
            assert "示例报告" in reopened[0].get_text()

        # 压缩不修改当前打开的文档
        assert doc.page_count == 6

    def test_compress_auto_extension_and_reopen(self, workdir):
        doc = open_sample()
        out = os.path.join(workdir, "无扩展名压缩")
        result = export.compress_document(doc.doc, out, subset_fonts=False)
        assert result.output_path.lower().endswith(".pdf")
        reopened = PdfDocument()
        reopened.open(result.output_path)
        assert reopened.page_count == 6
        assert result.after_size > 0

    def test_unique_path_helper(self, workdir):
        target = os.path.join(workdir, "a.pdf")
        assert export.unique_path(target) == target
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("x")
        assert export.unique_path(target).endswith("a(1).pdf")
        with open(os.path.join(workdir, "a(1).pdf"), "w", encoding="utf-8") as handle:
            handle.write("x")
        assert export.unique_path(target).endswith("a(2).pdf")


# ======================================================================
# 综合：打开-编辑-保存-重开 全链路
# ======================================================================
class TestEndToEndCore:
    def test_full_edit_save_reopen(self, workdir):
        source = os.path.join(workdir, "原始 文档.pdf")
        shutil.copyfile(SAMPLE_ZH, source)
        doc = PdfDocument()
        doc.open(source)

        with doc.edit() as d:
            assert annotations.add_text_box(d[0], pymupdf.Rect(60, 400, 520, 540), "综合测试中文\n第二行", fontsize=15)
        with doc.edit() as d:
            quads = annotations.selection_quads(d[0], pymupdf.Rect(36, 92, 560, 200))
            assert annotations.add_highlight(d[0], quads, content="综合高亮")
        with doc.edit() as d:
            assert annotations.add_ink(d[0], [[(80, 600), (160, 640), (220, 610)]])
        with doc.edit() as d:
            assert annotations.add_shape(d[0], "rect", (320, 400), (460, 480), fill=(1.0, 0.92, 0.3))
        with doc.edit() as d:
            assert annotations.add_note(d[0], (480, 660), "综合便签")
        with doc.edit() as d:
            assert annotations.insert_image_file(d[0], pymupdf.Rect(320, 520, 480, 595), STAMP_PNG)
        with doc.edit() as d:
            watermark.add_text_watermark(d, [0, 1], watermark.TextWatermark(text="内部资料", opacity=0.18))

        assert doc.is_dirty
        target = os.path.join(workdir, "综合 输出.pdf")
        doc.save(target)
        assert doc.is_dirty is False

        reopened = PdfDocument()
        reopened.open(target)
        assert reopened.page_count == 6
        assert "综合测试中文" in reopened.page_text(0)
        kinds = [i.kind for i in annotations.list_annotations(reopened.doc, only_ours=True)]
        assert kinds == ["高亮", "手绘", "矩形", "便签"]
        assert len(reopened.page(0).get_images(full=True)) == 1
        assert len(annotations.list_annotations(reopened.doc)) == 4
        # 水印在重新打开后的页面上仍可见（与未加水印的原页像素不同）
        assert mean_abs_diff(render_bytes(reopened, 1), render_bytes(open_sample(), 1)) > 0.005
