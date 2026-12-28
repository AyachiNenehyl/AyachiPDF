"""第 7 轮 QA 独立验证（v1.6.0 核心层）：DOCX → PDF 离线转换 + 双击改字命中规则。

本文件由 QA 独立编写（不依赖 Qt，也不复用工程师自测脚本），覆盖：

- ``pdf_editor.core.docx_convert``：
  - 路径判断（大小写不敏感 / 非法输入）、文件名主干清理（非法字符 / 保留设备名 / 超长）；
  - 用 ``zipfile`` 现场构造的最小合法 DOCX（中文、多段、表格、图片关系、罕见扩展名）
    经 ``convert_docx_to_pdf`` 生成可打开、可提取中文、页数 > 0 的 PDF；
  - 输出位置与命名：同目录 ``<stem>.pdf``、不覆盖用户已有同名 PDF（顺延 ``(1)`` / ``(2)``）、
    可覆盖本软件带标记的旧产物、``output_dir``、目标名耗尽；
  - 失败路径：损坏 / 空文件 / 缺少 ``document.xml`` / 非 DOCX 后缀 / 不存在 /
    所有目录不可写 → 抛中文 ``DocxConvertError`` 且不残留 PDF / 临时文件；
  - 回退目录：``%LOCALAPPDATA%/AyachiPDF/converted``（及环境变量缺失时退到系统临时目录）；
  - metadata 标记与 ``is_converted_pdf`` 判定；
  - 中文 / 空格路径与超长文件名。
- ``pdf_editor.core.overlays.hit_text_object`` / ``is_editable_text_object``：
  - 高亮 / 便签 / 矩形批注 / 图片 / 用户图形（overlay shape）/ 原有图形遮挡文字时仍命中文字；
  - 新建文字框优先于底下原有文字；隐藏 / 畸形对象被忽略；容差边界；
  - 真实 PDF 上（含「被新建文字框覆盖的原文被排除」场景）的命中与兜底前提验证。
- 版本文档一致性（APP_VERSION / README / dist 使用说明）。

约定：所有写入都在 ``workdir``（``tests/_tmp`` 下），不触碰 ``samples/`` 与用户目录。
"""

from __future__ import annotations

import os
import re
import zipfile

import pymupdf
import pytest

from helpers import PROJECT_ROOT, STAMP_PNG
from pdf_editor import APP_BRAND_LINE, APP_NAME, APP_VERSION
from pdf_editor.core import annotations, docx_convert, overlays, text_edit
from pdf_editor.core.overlays import MovableObject


@pytest.fixture(autouse=True)
def _pymupdf_only(monkeypatch):
    """本文件聚焦 PyMuPDF 后端与通用行为：默认禁用 Word COM，保证快速、确定。

    Word COM 后端专项（探测 / 回退 / 真实 Word 导出）见 ``tests/test_round7_word.py``。
    """
    monkeypatch.setenv(docx_convert.WORD_DISABLE_ENV, "1")


DOCX_TEXT_1 = "你好，世界 Hello DOCX 中文测试"
DOCX_TEXT_2 = "第二段：多段落内容 12345"
TABLE_CELL_A = "单元格A"
TABLE_CELL_B = "单元格B"


# ======================================================================
# 公共辅助：构造最小合法 DOCX（不依赖 Word / LibreOffice）
# ======================================================================
def build_docx(
    path: str,
    *,
    text1: str = DOCX_TEXT_1,
    text2: str = DOCX_TEXT_2,
    table: bool = True,
    image: bool = False,
) -> str:
    """在 ``path`` 写一个最小合法 DOCX（中文多段 + 可选表格 / 图片关系）。

    ``python-docx`` 不列入依赖，这里直接写 OOXML 结构（[Content_Types].xml、
    _rels/.rels、word/document.xml、word/_rels/document.xml.rels 必须同时存在，
    否则 MuPDF 的 DOCX 导入会直接报 FileDataError）。
    """
    body = (
        f"<w:p><w:r><w:t>{text1}</w:t></w:r></w:p>"
        f"<w:p><w:r><w:t>{text2}</w:t></w:r></w:p>"
    )
    if table:
        body += (
            "<w:tbl><w:tr>"
            f"<w:tc><w:p><w:r><w:t>{TABLE_CELL_A}</w:t></w:r></w:p></w:tc>"
            f"<w:tc><w:p><w:r><w:t>{TABLE_CELL_B}</w:t></w:r></w:p></w:tc>"
            "</w:tr></w:tbl>"
        )
    if image:
        body += (
            "<w:p><w:r><w:drawing><wp:inline>"
            '<wp:extent cx="914400" cy="914400"/><wp:docPr id="1" name="Picture 1"/>'
            '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            "<pic:pic><pic:nvPicPr>"
            '<pic:cNvPr id="0" name="image1.png"/><pic:cNvPicPr/>'
            "</pic:nvPicPr><pic:blipFill>"
            '<a:blip r:embed="rIdImg"/><a:stretch><a:fillRect/></a:stretch>'
            "</pic:blipFill><pic:spPr>"
            '<a:xfrm><a:off x="0" y="0"/><a:ext cx="914400" cy="914400"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
            "</pic:spPr></pic:pic>"
            "</a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"
        )

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        ' xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"'
        ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
        ' xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        f"<w:body>{body}</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="png" ContentType="image/png"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    doc_rels_items = ""
    if image:
        doc_rels_items += (
            '<Relationship Id="rIdImg" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
            'Target="media/image1.png"/>'
        )
    document_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{doc_rels_items}</Relationships>"
    )
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("word/document.xml", document_xml)
        archive.writestr("word/_rels/document.xml.rels", document_rels)
        if image and os.path.isfile(STAMP_PNG):
            with open(STAMP_PNG, "rb") as handle:
                archive.writestr("word/media/image1.png", handle.read())
    return path


def write_user_pdf(path: str, text: str = "USER PDF") -> str:
    """写一份“用户自己的 PDF”（无本软件转换标记）。"""
    doc = pymupdf.open()
    page = doc.new_page(width=400, height=300)
    page.insert_text((40, 80), text, fontname="helv", fontsize=14)
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def dir_files(directory: str) -> list[str]:
    """目录下的条目名（排序；不递归）。"""
    return sorted(os.listdir(directory))


def _has_chinese(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


# ======================================================================
# 1. 路径判断 / 文件名清理 / 回退目录
# ======================================================================
class TestDocxHelpers:
    def test_is_docx_and_pdf_path_case_insensitive_and_robust(self):
        for value in ("a.docx", "A.DOCX", "C:/目录/报表.DocX", "  spaced.docx"):
            assert docx_convert.is_docx_path(value) is True, value
        for value in ("a.pdf", "b.txt", "c.docx.txt", "docx", "", None, 123, "a.doc"):
            assert docx_convert.is_docx_path(value) is False, value
        for value in ("a.pdf", "A.PDF", "C:/目录/报表.PDF"):
            assert docx_convert.is_pdf_path(value) is True, value
        for value in ("a.docx", "a.txt", "", None, "pdf"):
            assert docx_convert.is_pdf_path(value) is False, value

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ('a<b>c:d"e/f\\g|h?i*j', "a_b_c_d_e_f_g_h_i_j"),
            ("bad\x00\x01control", "bad__control"),
            ("  前后空白  ", "前后空白"),
            ("尾部点与空格. . ", "尾部点与空格"),
            ("正常文件名 (终稿)", "正常文件名 (终稿)"),
            ("", "converted"),
            ("   ", "converted"),
            ("...", "converted"),
            (". . .", "converted"),
            (None, "converted"),
        ],
    )
    def test_sanitize_stem_illegal_chars_and_blank(self, raw, expected):
        assert docx_convert.sanitize_stem(raw) == expected

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("CON", "_CON"),
            ("con", "_con"),
            ("PRN", "_PRN"),
            ("AUX", "_AUX"),
            ("NUL", "_NUL"),
            ("COM1", "_COM1"),
            ("com9", "_com9"),
            ("LPT1", "_LPT1"),
            ("lpt9", "_lpt9"),
        ],
    )
    def test_sanitize_stem_reserved_device_names(self, raw, expected):
        assert docx_convert.sanitize_stem(raw) == expected

    def test_sanitize_stem_non_reserved_lookalikes_kept(self):
        for name in ("COM0", "COM10", "LPT0", "CONSOLE", "NULL"):
            assert docx_convert.sanitize_stem(name) == name

    def test_sanitize_stem_truncates_long_names(self):
        long_name = "长" * 200
        cleaned = docx_convert.sanitize_stem(long_name)
        assert len(cleaned) == docx_convert.MAX_STEM_LENGTH
        assert cleaned == "长" * docx_convert.MAX_STEM_LENGTH
        # 截断后不得以点 / 空格结尾（Windows 不允许）
        trailing = "x" * (docx_convert.MAX_STEM_LENGTH - 1) + "..yz"
        trimmed = docx_convert.sanitize_stem(trailing)
        assert len(trimmed) <= docx_convert.MAX_STEM_LENGTH
        assert not trimmed.endswith((".", " "))
        # 自定义上限
        assert docx_convert.sanitize_stem("abcdef", max_length=3) == "abc"

    def test_fallback_converted_dir_uses_localappdata(self, monkeypatch, workdir):
        fake_local = os.path.join(workdir, "LocalAppData")
        monkeypatch.setenv("LOCALAPPDATA", fake_local)
        assert docx_convert.fallback_converted_dir() == os.path.join(
            fake_local, "AyachiPDF", "converted"
        )

    def test_fallback_converted_dir_without_env_uses_tempdir(self, monkeypatch):
        import tempfile

        monkeypatch.delenv("LOCALAPPDATA", raising=False)
        assert docx_convert.fallback_converted_dir() == os.path.join(
            tempfile.gettempdir(), "AyachiPDF", "converted"
        )
        monkeypatch.setenv("LOCALAPPDATA", "   ")
        assert docx_convert.fallback_converted_dir() == os.path.join(
            tempfile.gettempdir(), "AyachiPDF", "converted"
        )


# ======================================================================
# 2. DOCX → PDF 转换（成功路径 / 命名保护 / metadata）
# ======================================================================
class TestDocxConvertSuccess:
    def test_convert_chinese_docx_produces_openable_pdf_with_text(self, workdir):
        folder = os.path.join(workdir, "含空格 的目录")
        os.makedirs(folder, exist_ok=True)
        docx_path = build_docx(os.path.join(folder, "中文 报告.docx"))

        output = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")

        expected = os.path.join(folder, "中文 报告.pdf")
        assert output == os.path.abspath(expected)
        assert os.path.isfile(output)
        assert dir_files(folder) == sorted(["中文 报告.docx", "中文 报告.pdf"]), \
            f"转换目录不应出现多余产物：{dir_files(folder)}"

        with pymupdf.open(output) as pdf:
            assert pdf.page_count > 0
            assert pdf.is_pdf
            rect = pdf[0].rect
            assert rect.width > 50 and rect.height > 50
            page_text = pdf[0].get_text()
            squashed = "".join(page_text.split())
            assert "你好，世界" in squashed and "HelloDOCX中文测试" in squashed, page_text
            assert "第二段" in squashed, page_text
            # 表格单元格文字（MuPDF 的 DOCX 导入会把表格展开为文字）
            assert TABLE_CELL_A in squashed and TABLE_CELL_B in squashed, page_text

    def test_convert_marks_metadata_as_own_product(self, workdir):
        docx_path = build_docx(os.path.join(workdir, "标记测试.docx"))
        output = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        with pymupdf.open(output) as pdf:
            meta = pdf.metadata or {}
        assert meta.get("keywords") == docx_convert.DOCX_MARKER
        assert meta.get("creator") == docx_convert.DOCX_CREATOR
        assert meta.get("producer") == docx_convert.DOCX_PRODUCER
        assert "标记测试.docx" in str(meta.get("subject") or "")
        assert str(meta.get("title") or "") == "标记测试"
        assert docx_convert.is_converted_pdf(output) is True

    def test_is_converted_pdf_rejects_user_pdf_and_invalid_inputs(self, workdir):
        user_pdf = write_user_pdf(os.path.join(workdir, "user.pdf"))
        assert docx_convert.is_converted_pdf(user_pdf) is False

        text_file = os.path.join(workdir, "note.txt")
        with open(text_file, "w", encoding="utf-8") as handle:
            handle.write("not a pdf")
        assert docx_convert.is_converted_pdf(text_file) is False

        broken = os.path.join(workdir, "broken.pdf")
        with open(broken, "wb") as handle:
            handle.write(b"%PDF-1.7 garbage")
        assert docx_convert.is_converted_pdf(broken) is False

        assert docx_convert.is_converted_pdf(os.path.join(workdir, "missing.pdf")) is False
        assert docx_convert.is_converted_pdf(workdir) is False  # 目录
        assert docx_convert.is_converted_pdf("") is False
        assert docx_convert.is_converted_pdf(None) is False

    def test_uppercase_extension_converts_and_reconvert_reuses_same_file(self, workdir):
        docx_path = build_docx(os.path.join(workdir, "REPORT.DOCX"))
        first = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        assert os.path.basename(first) == "REPORT.pdf"
        assert docx_convert.is_converted_pdf(first)

        second = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        assert second == first, "重复转换本软件产物应覆盖同一个 PDF"
        assert dir_files(workdir) == ["REPORT.DOCX", "REPORT.pdf"]

    def test_reconvert_overwrites_own_previous_output_with_new_content(self, workdir):
        docx_path = build_docx(os.path.join(workdir, "更新.docx"), text1="第一版内容")
        first = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        with pymupdf.open(first) as pdf:
            assert "第一版内容" in "".join(pdf[0].get_text().split())
        first_mtime = os.path.getmtime(first)

        build_docx(docx_path, text1="第二版内容")
        second = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        assert second == first
        with pymupdf.open(second) as pdf:
            text = "".join(pdf[0].get_text().split())
        assert "第二版内容" in text and "第一版内容" not in text, text
        assert os.path.getmtime(second) >= first_mtime
        assert dir_files(workdir) == ["更新.docx", "更新.pdf"]

    def test_existing_user_pdf_is_protected_and_numbered(self, workdir):
        docx_path = build_docx(os.path.join(workdir, "报告.docx"))
        user_pdf = write_user_pdf(os.path.join(workdir, "报告.pdf"), "USER ORIGINAL")
        with open(user_pdf, "rb") as handle:
            original_bytes = handle.read()

        output = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        assert output == os.path.join(workdir, "报告 (1).pdf")
        with open(user_pdf, "rb") as handle:
            assert handle.read() == original_bytes, "用户已有同名 PDF 被覆盖"
        assert docx_convert.is_converted_pdf(user_pdf) is False
        assert docx_convert.is_converted_pdf(output) is True

        # 再占住 (1)，应继续顺延到 (2)
        user_pdf_1 = write_user_pdf(os.path.join(workdir, "报告 (1).pdf"), "USER ONE")
        with open(user_pdf_1, "rb") as handle:
            one_bytes = handle.read()
        output_2 = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        assert output_2 == os.path.join(workdir, "报告 (2).pdf")
        with open(user_pdf_1, "rb") as handle:
            assert handle.read() == one_bytes

    def test_output_dir_parameter_used_instead_of_source_dir(self, workdir):
        source_dir = os.path.join(workdir, "src")
        target_dir = os.path.join(workdir, "out", "nested")
        os.makedirs(source_dir, exist_ok=True)
        docx_path = build_docx(os.path.join(source_dir, "指定目录.docx"))

        output = docx_convert.convert_docx_to_pdf(docx_path, output_dir=target_dir, backend="pymupdf")
        assert output == os.path.join(target_dir, "指定目录.pdf")
        assert os.path.isfile(output)
        assert dir_files(source_dir) == ["指定目录.docx"], "指定 output_dir 时源目录不应有产物"

    def test_docx_with_image_relationship_converts(self, workdir):
        """带图片关系 / drawing 标记的 DOCX 也应能稳定转换（不崩溃、文字仍可提取）。"""
        docx_path = build_docx(os.path.join(workdir, "带图.docx"), image=True)
        output = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        assert os.path.isfile(output) and docx_convert.is_converted_pdf(output)
        with pymupdf.open(output) as pdf:
            assert pdf.page_count > 0
            assert "你好" in "".join(pdf[0].get_text().split())

    def test_long_filename_and_spaces_are_sanitized(self, workdir):
        long_stem = "长文件名" * 30  # 120 个字符
        docx_path = build_docx(os.path.join(workdir, f"{long_stem}.docx"))
        output = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        stem = os.path.splitext(os.path.basename(output))[0]
        assert len(stem) <= docx_convert.MAX_STEM_LENGTH
        assert output.endswith(".pdf") and os.path.isfile(output)
        assert docx_convert.is_converted_pdf(output)
        assert os.path.dirname(output) == os.path.abspath(workdir)

        tricky = build_docx(os.path.join(workdir, "季度 报告 (终稿) v2.docx"))
        out2 = docx_convert.convert_docx_to_pdf(tricky, backend="pymupdf")
        assert os.path.basename(out2) == "季度 报告 (终稿) v2.pdf"

    def test_exhausted_name_attempts_raises_docx_convert_error(self, monkeypatch, workdir):
        monkeypatch.setattr(docx_convert, "MAX_NAME_ATTEMPTS", 1)
        write_user_pdf(os.path.join(workdir, "占用.pdf"))
        docx_path = build_docx(os.path.join(workdir, "占用.docx"))

        with pytest.raises(docx_convert.DocxConvertError) as excinfo:
            docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        assert "同名 PDF 过多" in str(excinfo.value)
        assert dir_files(workdir) == sorted(["占用.docx", "占用.pdf"])


# ======================================================================
# 3. DOCX 转换失败路径与回退目录
# ======================================================================
class TestDocxConvertFailures:
    @pytest.mark.parametrize(
        "case",
        ["garbage", "empty", "zip_without_document", "malformed_document_xml"],
    )
    def test_broken_docx_raises_chinese_error_without_artifact(self, workdir, case):
        docx_path = os.path.join(workdir, f"坏文件_{case}.docx")
        if case == "garbage":
            with open(docx_path, "wb") as handle:
                handle.write(b"this is definitely not a docx file")
        elif case == "empty":
            with open(docx_path, "wb"):
                pass
        elif case == "zip_without_document":
            with zipfile.ZipFile(docx_path, "w") as archive:
                archive.writestr("hello.txt", "not a real docx")
        else:
            with zipfile.ZipFile(docx_path, "w") as archive:
                archive.writestr("word/document.xml", "<w:document><unclosed>")
                archive.writestr("_rels/.rels", "<Relationships/>")

        with pytest.raises(docx_convert.DocxConvertError) as excinfo:
            docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        message = str(excinfo.value)
        assert message.strip()
        assert _has_chinese(message), f"错误信息应为中文可读提示：{message!r}"
        # 不得留下任何 PDF / 临时文件
        remaining = dir_files(workdir)
        assert remaining == [os.path.basename(docx_path)], f"失败后残留产物：{remaining}"

    def test_missing_and_non_docx_inputs_raise(self, workdir):
        with pytest.raises(docx_convert.DocxConvertError) as excinfo:
            docx_convert.convert_docx_to_pdf(os.path.join(workdir, "不存在.docx"))
        assert "找不到" in str(excinfo.value)

        for name in ("普通.pdf", "说明.txt", "noext"):
            path = os.path.join(workdir, name)
            with open(path, "wb") as handle:
                handle.write(b"hello")
            with pytest.raises(docx_convert.DocxConvertError) as excinfo:
                docx_convert.convert_docx_to_pdf(path)
            message = str(excinfo.value)
            assert ".docx" in message, f"应说明只接受 DOCX：{message!r}"
            assert _has_chinese(message)
        assert dir_files(workdir) == sorted(["普通.pdf", "说明.txt", "noext"])

    def test_unwritable_source_dir_falls_back_to_localappdata(self, monkeypatch, workdir):
        local_dir = os.path.join(workdir, "localappdata")
        monkeypatch.setenv("LOCALAPPDATA", local_dir)
        source_dir = os.path.join(workdir, "只读源目录")
        docx_path = build_docx(os.path.join(source_dir, "回退 文档.docx"))

        real_write = docx_convert._write_pdf_atomic

        def fake_write(pdf_bytes, directory, stem):
            if os.path.normcase(os.path.abspath(directory)) == os.path.normcase(
                os.path.abspath(source_dir)
            ):
                raise PermissionError("模拟只读目录：拒绝写入")
            return real_write(pdf_bytes, directory, stem)

        monkeypatch.setattr(docx_convert, "_write_pdf_atomic", fake_write)

        output = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        expected_dir = os.path.join(local_dir, "AyachiPDF", "converted")
        assert os.path.dirname(output) == os.path.abspath(expected_dir)
        assert os.path.basename(output) == "回退 文档.pdf"
        assert os.path.isfile(output) and docx_convert.is_converted_pdf(output)
        assert dir_files(source_dir) == ["回退 文档.docx"], "不可写目录不应留下半成品"
        assert [name for name in os.listdir(expected_dir) if name.startswith(".ayachi")] == []

    def test_all_directories_unwritable_raises_chinese_error(self, monkeypatch, workdir):
        local_dir = os.path.join(workdir, "localappdata")
        monkeypatch.setenv("LOCALAPPDATA", local_dir)
        docx_path = build_docx(os.path.join(workdir, "全失败.docx"))

        def always_fail(pdf_bytes, directory, stem):
            raise PermissionError("模拟目录不可写")

        monkeypatch.setattr(docx_convert, "_write_pdf_atomic", always_fail)

        with pytest.raises(docx_convert.DocxConvertError) as excinfo:
            docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        message = str(excinfo.value)
        assert "无法写入" in message and "模拟目录不可写" in message, message
        assert workdir in message
        assert os.path.join(local_dir, "AyachiPDF", "converted") in message
        assert dir_files(workdir) == ["全失败.docx"]


# ======================================================================
# 4. 双击改字核心：hit_text_object / is_editable_text_object
# ======================================================================
def _make_obj(
    kind: str,
    rect,
    *,
    source: str,
    key: str = "k",
    hidden: bool = False,
    text: str = "",
) -> MovableObject:
    return MovableObject(
        key=(source, 0, key),
        page_index=0,
        kind=kind,
        label=kind,
        rect=tuple(float(v) for v in rect),
        source=source,
        ident=key,
        hidden=hidden,
        text=text,
    )


class TestHitTextObjectCore:
    def test_is_editable_text_object_rules(self):
        cases = [
            (_make_obj("text", (0, 0, 10, 10), source=overlays.SOURCE_OVERLAY), True),
            (_make_obj("text", (0, 0, 10, 10), source=overlays.SOURCE_TEXT), True),
            (_make_obj("image", (0, 0, 10, 10), source=overlays.SOURCE_OVERLAY), False),
            (_make_obj("shape", (0, 0, 10, 10), source=overlays.SOURCE_OVERLAY), False),
            (_make_obj("highlight", (0, 0, 10, 10), source=overlays.SOURCE_ANNOT), False),
            (_make_obj("note", (0, 0, 10, 10), source=overlays.SOURCE_ANNOT), False),
            (_make_obj("image", (0, 0, 10, 10), source=overlays.SOURCE_IMAGE), False),
            (_make_obj("shape", (0, 0, 10, 10), source=overlays.SOURCE_SHAPE), False),
            (_make_obj("text", (0, 0, 10, 10), source=overlays.SOURCE_TEXT, hidden=True), False),
            (_make_obj("text", (0, 0, 10, 10), source=overlays.SOURCE_OVERLAY, hidden=True), False),
            (None, False),
        ]
        for obj, expected in cases:
            assert overlays.is_editable_text_object(obj) is expected, obj

    @pytest.mark.parametrize(
        "cover_obj",
        [
            _make_obj("highlight", (0, 0, 200, 60), source=overlays.SOURCE_ANNOT, key="h"),
            _make_obj("rect", (0, 0, 200, 60), source=overlays.SOURCE_ANNOT, key="r"),
            _make_obj("note", (0, 0, 200, 60), source=overlays.SOURCE_ANNOT, key="n"),
            _make_obj("ink", (0, 0, 200, 60), source=overlays.SOURCE_ANNOT, key="i"),
            _make_obj("image", (0, 0, 200, 60), source=overlays.SOURCE_OVERLAY, key="oi"),
            _make_obj("shape", (0, 0, 200, 60), source=overlays.SOURCE_OVERLAY, key="os"),
            _make_obj("image", (0, 0, 200, 60), source=overlays.SOURCE_IMAGE, key="si"),
            _make_obj("shape", (0, 0, 200, 60), source=overlays.SOURCE_SHAPE, key="ss"),
        ],
    )
    def test_hit_text_object_ignores_covering_non_text_objects(self, cover_obj):
        text = _make_obj("text", (20, 20, 120, 40), source=overlays.SOURCE_TEXT, key="t")
        objects = [cover_obj, text]
        hit = overlays.hit_text_object(objects, (50, 30))
        assert hit is not None and hit.key == (overlays.SOURCE_TEXT, 0, "t")
        # 没有文字时同一位置不应返回非文字对象（这是“对图片/图形/批注双击不弹窗”的核心）
        assert overlays.hit_text_object([cover_obj], (50, 30)) is None

    def test_overlay_text_has_priority_over_source_text(self):
        source_text = _make_obj("text", (10, 10, 150, 40), source=overlays.SOURCE_TEXT, key="t")
        overlay_text = _make_obj("text", (10, 10, 150, 40), source=overlays.SOURCE_OVERLAY, key="o")
        # overlay 面积更大也应优先于原有文字（只按类型优先级，不按面积跨级比较）
        big_overlay = _make_obj(
            "text", (0, 0, 300, 120), source=overlays.SOURCE_OVERLAY, key="big"
        )
        for objects in ([source_text, overlay_text], [source_text, big_overlay]):
            hit = overlays.hit_text_object(objects, (40, 20))
            assert hit is not None and hit.source == overlays.SOURCE_OVERLAY

    def test_same_priority_picks_smallest_area(self):
        big = _make_obj("text", (10, 10, 210, 60), source=overlays.SOURCE_TEXT, key="big")
        small = _make_obj("text", (12, 14, 80, 30), source=overlays.SOURCE_TEXT, key="small")
        hit = overlays.hit_text_object([big, small], (40, 22))
        assert hit is not None and hit.key == (overlays.SOURCE_TEXT, 0, "small")

        o_big = _make_obj("text", (10, 10, 210, 60), source=overlays.SOURCE_OVERLAY, key="obig")
        o_small = _make_obj("text", (12, 14, 80, 30), source=overlays.SOURCE_OVERLAY, key="osmall")
        hit2 = overlays.hit_text_object([o_big, o_small], (40, 22))
        assert hit2 is not None and hit2.key == (overlays.SOURCE_OVERLAY, 0, "osmall")

    def test_hidden_and_malformed_objects_are_skipped(self):
        hidden_overlay = _make_obj(
            "text", (10, 10, 150, 40), source=overlays.SOURCE_OVERLAY, key="ho", hidden=True
        )
        source_text = _make_obj("text", (20, 12, 140, 38), source=overlays.SOURCE_TEXT, key="t")
        hit = overlays.hit_text_object([hidden_overlay, source_text], (60, 25))
        assert hit is not None and hit.source == overlays.SOURCE_TEXT

        hidden_source = _make_obj(
            "text", (20, 12, 140, 38), source=overlays.SOURCE_TEXT, key="ht", hidden=True
        )
        assert overlays.hit_text_object([hidden_overlay, hidden_source], (60, 25)) is None

        class _BrokenRect:
            source = overlays.SOURCE_TEXT
            kind = "text"
            hidden = False
            key = ("origtext", 0, "broken")
            rect = ("bad", None, 1)

        assert overlays.hit_text_object([_BrokenRect()], (60, 25)) is None

        class _ShortRect:
            source = overlays.SOURCE_OVERLAY
            kind = "text"
            hidden = False
            key = ("overlay", 0, "short")
            rect = (1.0, 2.0)  # 字段不足：应被安全跳过

        class _BadRect:
            source = overlays.SOURCE_OVERLAY
            kind = "text"
            hidden = False
            key = ("overlay", 0, "bad")
            rect = "not-a-rect"

        assert overlays.hit_text_object([_ShortRect(), _BadRect()], (60, 25)) is None

    def test_tolerance_boundary_and_empty_inputs(self):
        text = _make_obj("text", (10, 10, 110, 40), source=overlays.SOURCE_TEXT, key="t")
        tol = overlays.HIT_TOLERANCE
        assert overlays.hit_text_object([text], (10 - tol + 0.1, 25)) is not None
        assert overlays.hit_text_object([text], (110 + tol - 0.1, 25)) is not None
        assert overlays.hit_text_object([text], (25, 40 + tol - 0.1)) is not None
        assert overlays.hit_text_object([text], (10 - tol - 1.0, 25)) is None
        assert overlays.hit_text_object([text], (25, 40 + tol + 1.0)) is None
        assert overlays.hit_text_object([], (25, 25)) is None
        assert overlays.hit_text_object(None, (25, 25)) is None

    def test_real_pdf_annotations_covering_text_still_resolve_to_text(self, workdir):
        """真实 PDF：高亮 + 矩形批注 + 便签盖在原有文字上，hit_text_object 仍返回原文。"""
        path = os.path.join(workdir, "covered_by_annots.pdf")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((60, 120), "被批注遮挡的文字", fontname="china-s", fontsize=16)
        line = text_edit.extract_text_lines(page, 0)[0]
        box = pymupdf.Rect(line.bbox)
        annotations.add_highlight(page, [pymupdf.Rect(box.x0 - 2, box.y0 - 1, box.x1 + 2, box.y1 + 1)])
        annotations.add_shape(page, "rect", (box.x0 - 6, box.y0 - 4), (box.x1 + 6, box.y1 + 4))
        annotations.add_note(page, ((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2), "遮挡便签")
        doc.save(path, garbage=3, deflate=True)
        doc.close()

        doc = pymupdf.open(path)
        try:
            objects = overlays.list_selectable_objects(doc, 0)
            center = ((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
            texts = [o for o in objects if o.source == overlays.SOURCE_TEXT]
            assert len(texts) == 1 and texts[0].text == "被批注遮挡的文字"
            hit = overlays.hit_text_object(objects, center)
            assert hit is not None and hit.source == overlays.SOURCE_TEXT
            # 旧 hit_test 会被批注（非原有对象）抢走命中，说明双击改字必须走 hit_text_object
            legacy = overlays.hit_test(objects, center)
            assert legacy is not None and legacy.source != overlays.SOURCE_TEXT
        finally:
            doc.close()

    def test_real_pdf_only_non_text_objects_returns_none(self, workdir):
        path = os.path.join(workdir, "only_non_text.pdf")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(60, 60, 260, 160), color=(0.8, 0.1, 0.1), fill=(0.95, 0.85, 0.85))
        annotations.insert_image_file(page, pymupdf.Rect(320, 60, 470, 180), STAMP_PNG)
        annotations.add_shape(page, "rect", (100, 300), (260, 380), stroke=(0.1, 0.2, 0.8))
        annotations.add_note(page, (480, 300), "独立的便签")
        doc.save(path, garbage=3, deflate=True)
        doc.close()

        doc = pymupdf.open(path)
        try:
            objects = overlays.list_selectable_objects(doc, 0)
            for point in ((160, 110), (400, 120), (180, 340), (480, 300)):
                assert overlays.hit_text_object(objects, point) is None, f"点 {point} 不应命中文字"
        finally:
            doc.close()

    def test_real_pdf_overlay_text_covers_original_and_fallback_condition(self, workdir):
        """新建文字框覆盖原有文字：原文不再列入可选对象；点击未覆盖区域需靠 line_at 兜底。"""
        path = os.path.join(workdir, "overlay_text_cover.pdf")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((60, 120), "原有文字ABCDEFG", fontname="china-s", fontsize=16)
        line = text_edit.extract_text_lines(page, 0)[0]
        box = pymupdf.Rect(line.bbox)
        overlay_rect = pymupdf.Rect(box.x0 + box.width * 0.25, box.y0 - 4, box.x1 + 80, box.y1 + 4)
        before = overlays.content_xrefs(page)
        assert annotations.add_text_box(
            page, overlay_rect, "覆盖的新建文字框", font_label="微软雅黑", fontsize=14.0,
            color=annotations.hex_to_rgb("#1F2328"),
        )
        assert overlays.tag_new_overlay(
            page, before, kind=overlays.OVERLAY_TEXT, rect_base=overlay_rect,
            label="文字：覆盖的新建文字框", text="覆盖的新建文字框",
            font_label="微软雅黑", fontsize=14.0, color="#1F2328",
        )
        doc.save(path, garbage=3, deflate=True)
        doc.close()

        doc = pymupdf.open(path)
        try:
            objects = overlays.list_selectable_objects(doc, 0)
            sources = [o for o in objects if o.source == overlays.SOURCE_TEXT]
            overlay_texts = [o for o in objects if o.source == overlays.SOURCE_OVERLAY and o.kind == "text"]
            assert overlay_texts, "新建文字框应被列出"
            assert sources == [], "被新建文字框覆盖 ≥60% 的原文不应重复列为可选对象"

            center = ((overlay_rect.x0 + overlay_rect.x1) / 2, (overlay_rect.y0 + overlay_rect.y1) / 2)
            hit_center = overlays.hit_text_object(objects, center)
            assert hit_center is not None and hit_center.source == overlays.SOURCE_OVERLAY

            # 点击原文最左侧（新建文字框左边界之外）：对象列表里没有文字对象可命中
            left_point = (box.x0 + 8, (box.y0 + box.y1) / 2)
            assert overlays.hit_text_object(objects, left_point) is None
            # 但 text_edit.line_at 仍能定位到原文 —— 这就是交互层兜底的前提
            page = doc[0]
            line_at = text_edit.line_at(page, left_point, 0)
            assert line_at is not None and "原有文字" in line_at.text
        finally:
            doc.close()

    def test_real_pdf_overlay_shape_covering_text_still_hits_original_text(self, workdir):
        """用户图形（由原有图形拖动转为 overlay shape）盖住文字时，双击仍应命中文字。"""
        path = os.path.join(workdir, "overlay_shape_cover.pdf")
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((60, 120), "图形遮挡下的原文字", fontname="china-s", fontsize=16)
        page.draw_rect(pymupdf.Rect(40, 96, 300, 142), color=(0.8, 0.1, 0.1), width=1.5)
        doc.save(path, garbage=3, deflate=True)
        doc.close()

        doc = pymupdf.open(path)
        try:
            shapes = [o for o in overlays.list_source_objects(doc, 0)
                      if o.source == overlays.SOURCE_SHAPE]
            assert len(shapes) == 1
            assert overlays.move_objects(doc, shapes, 2.0, 0.0) == 1
            objects = overlays.list_selectable_objects(doc, 0)
            overlay_shapes = [o for o in objects
                              if o.source == overlays.SOURCE_OVERLAY and o.kind == overlays.OVERLAY_SHAPE]
            assert len(overlay_shapes) == 1, "移动后的图形应转为 overlay 图形对象"
            hit = overlays.hit_text_object(objects, (120, 114))
            assert hit is not None and hit.source == overlays.SOURCE_TEXT
            assert hit.text == "图形遮挡下的原文字"
        finally:
            doc.close()


# ======================================================================
# 5. 版本 / 文档一致性（无 GUI 即可校验的部分）
# ======================================================================
class TestVersionAndDocs:
    def test_versions_match_1_6_0(self):
        assert APP_VERSION == "2.0.2"
        assert APP_NAME == "AyachiPDF编辑器"
        assert APP_BRAND_LINE == "本软件由AyachiNenehyl制作"

    def test_readme_mentions_v160_features(self):
        with open(os.path.join(PROJECT_ROOT, "README.md"), encoding="utf-8") as handle:
            readme = handle.read()
        assert "1.6.0" in readme
        for keyword in ("双击", "改文字", "DOCX", ".docx", "AyachiPDF-DOCX-Converted", "1.6.0"):
            assert keyword in readme, f"README 缺少 v1.6.0 相关说明：{keyword}"
        assert "PDF 或 DOCX" in readme

    def test_dist_usage_notes_updated(self):
        note = os.path.join(PROJECT_ROOT, "dist", "AyachiPDF编辑器", "使用说明.txt")
        assert os.path.isfile(note), "缺少 dist 使用说明"
        with open(note, encoding="utf-8") as handle:
            content = handle.read()
        assert "2.0.2" in content
        for keyword in ("DOCX", "双击", "改文字"):
            assert keyword in content, f"使用说明缺少：{keyword}"
