"""第 7 轮 QA 补充（v1.6.0 双后端）：Microsoft Word COM 优先 + PyMuPDF 回退专项验证。

本文件由 QA 独立编写，不复用工程师自测脚本，覆盖 ``pdf_editor.core.docx_convert``
新增的 Word COM 后端与 ``backend`` 路由：

- 探测：``is_word_available`` 的 ``AYACHI_DOCX_NO_WORD`` 真值 / 假值、非 Windows、
  缺 PowerShell、注册表缺失等分支；
- 路由：``auto`` 优先 Word、Word 失败 / 超时自动回退 PyMuPDF、``word`` 后端不可用 /
  失败抛中文 ``DocxConvertError``、``pymupdf`` 保持旧行为（400×600）、大小写与空白
  容错、非法 backend 值在转换前被拒绝；
- Word 子进程协议（全部用 mock ``subprocess.run`` 确定性验证，不依赖真实 Office）：
  输入 / 输出路径只经环境变量传递、不拼进命令参数（含特殊字符文件名注入检查）；
  ``timeout`` 使用 ``WORD_TIMEOUT_SECONDS``；超时 / 非零退出 / OSError / 未产出 /
  空输出 / 非法 PDF 输出分别给出中文错误并清理临时目录；成功路径统一写 metadata 标记；
- 严格 OOXML 校验：损坏 docx、缺 ``word/document.xml`` 的 zip、PDF / PNG 改名 ``.docx``
  对 ``auto`` / ``word`` / ``pymupdf`` 均在启动 Word 之前抛中文 ``DocxConvertError``；
- 真实本机 Microsoft Word（有则必须执行）：Word 风格 docx（Heading1 样式 + 表格 +
  多段中文 + 显式 A4 页面设置）经 ``backend="word"`` / 默认 ``auto`` 导出，校验 A4 页面
  （约 595×842）、中文 / 表格文字完整可提取、metadata 标记齐全且 ``is_converted_pdf``；
  特殊字符文件名经环境变量可正常转换；转换结束后无残留 ``ayachi_word_*`` 临时目录与
  新增 ``WINWORD.EXE`` 进程（只清理本次新增的进程，不动用户已有的 Word）。

约定：写入均在 ``workdir``（``tests/_tmp`` 下）；真实 Word 相关用例仅在本机可用时执行。
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import tempfile
import time
import zipfile

import pymupdf
import pytest

from helpers import STAMP_PNG
from pdf_editor.core import docx_convert
from test_round7 import build_docx

WORD_HEADING = "季度报告标题"
WORD_PARAGRAPHS = ("第一段 中文内容 Hello Word 混排", "第二段：多段落与标点符号测试 12345")
WORD_TABLE = (("项目名称", "完成情况"), ("Alpha 模块", "已通过"), ("Beta 模块", "待复核"))
WORD_TAIL = "结尾段落 End"
A4_WIDTH = 595.28
A4_HEIGHT = 841.89
LEGACY_WIDTH = 400.0
LEGACY_HEIGHT = 600.0


# ======================================================================
# 辅助：构造“Word 风格”DOCX / 观察 Word 进程与临时目录
# ======================================================================
def build_word_style_docx(
    path: str,
    *,
    heading: str = WORD_HEADING,
    paragraphs: tuple[str, ...] = WORD_PARAGRAPHS,
    table: tuple[tuple[str, str], ...] = WORD_TABLE,
    tail: str = WORD_TAIL,
    page_size: tuple[int, int] = (11906, 16838),  # A4（twips）：595.3 x 841.9 pt
) -> str:
    """构造带 styles.xml / Heading1 / 表格 / A4 页面设置的“Word 风格”DOCX。"""
    body: list[str] = [
        f'<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
        f"<w:r><w:t>{heading}</w:t></w:r></w:p>"
    ]
    for para in paragraphs:
        body.append(f'<w:p><w:r><w:t xml:space="preserve">{para}</w:t></w:r></w:p>')
    rows: list[str] = []
    for left, right in table:
        rows.append(
            '<w:tr><w:tc><w:tcPr><w:tcW w:w="4000" w:type="dxa"/></w:tcPr>'
            f"<w:p><w:r><w:t>{left}</w:t></w:r></w:p></w:tc>"
            '<w:tc><w:tcPr><w:tcW w:w="4000" w:type="dxa"/></w:tcPr>'
            f"<w:p><w:r><w:t>{right}</w:t></w:r></w:p></w:tc></w:tr>"
        )
    body.append(
        '<w:tbl><w:tblPr><w:tblW w:w="0" w:type="auto"/><w:tblBorders>'
        '<w:top w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
        '<w:left w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
        '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
        '<w:right w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
        '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
        '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="auto"/>'
        "</w:tblBorders></w:tblPr>"
        '<w:tblGrid><w:gridCol w:w="4000"/><w:gridCol w:w="4000"/></w:tblGrid>'
        + "".join(rows)
        + "</w:tbl>"
    )
    body.append(f"<w:p><w:r><w:t>{tail}</w:t></w:r></w:p>")
    body.append(
        f'<w:sectPr><w:pgSz w:w="{int(page_size[0])}" w:h="{int(page_size[1])}"/>'
        '<w:pgMar w:top="1440" w:right="1800" w:bottom="1440" w:left="1800" '
        'w:header="851" w:footer="992" w:gutter="0"/></w:sectPr>'
    )
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<w:body>" + "".join(body) + "</w:body></w:document>"
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:docDefaults><w:rPrDefault><w:rPr>"
        '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="宋体"/>'
        '<w:sz w:val="21"/><w:szCs w:val="21"/>'
        "</w:rPr></w:rPrDefault><w:pPrDefault/></w:docDefaults>"
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        '<w:name w:val="Normal"/><w:qFormat/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1">'
        '<w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
        '<w:qFormat/><w:pPr><w:outlineLvl w:val="0"/></w:pPr>'
        '<w:rPr><w:b/><w:sz w:val="32"/><w:szCs w:val="32"/></w:rPr></w:style>'
        "</w:styles>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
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
    document_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rIdStyles" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
        "</Relationships>"
    )
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("word/document.xml", document_xml)
        archive.writestr("word/styles.xml", styles_xml)
        archive.writestr("word/_rels/document.xml.rels", document_rels)
    return path


def squashed(text: str) -> str:
    """去掉所有空白，便于中文 / 英文混排文本包含判断。"""
    return "".join(str(text or "").split())


def _make_pdf_bytes(width: float, height: float, text: str = "FAKE PDF") -> bytes:
    """生成一份指定尺寸的测试 PDF 字节串（模拟后端产物）。"""
    doc = pymupdf.open()
    page = doc.new_page(width=width, height=height)
    if text:
        page.insert_text((40, 80), text, fontname="helv", fontsize=18)
    data = doc.tobytes()
    doc.close()
    return bytes(data)


def _word_temp_dirs() -> set[str]:
    """当前系统临时目录下的 ``ayachi_word_*`` 工作目录集合。"""
    return set(glob.glob(os.path.join(tempfile.gettempdir(), "ayachi_word_*")))


def winword_pids() -> set[int]:
    """当前运行中的 WINWORD.EXE 进程 PID 集合（非 Windows / 查询失败返回空集）。"""
    if os.name != "nt":
        return set()
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq WINWORD.EXE", "/FO", "CSV", "/NH"],
            capture_output=True, timeout=15, check=False,
        )
    except Exception:  # noqa: BLE001 - 进程查询失败不影响主流程
        return set()
    text = (completed.stdout or b"").decode("mbcs", errors="ignore")
    pids: set[int] = set()
    for line in text.splitlines():
        raw = line.strip()
        if not raw.upper().startswith('"WINWORD.EXE"'):
            continue
        parts = [part.strip().strip('"') for part in raw.split('","')]
        if len(parts) >= 2:
            try:
                pids.add(int(parts[1].strip('"')))
            except ValueError:
                continue
    return pids


def wait_no_new_winword(baseline: set[int], timeout: float = 35.0) -> None:
    """等待本次转换新增的 WINWORD.EXE 退出（Word 可能在 Quit 后延迟数秒才退出）。

    只关注相对 ``baseline`` 新增的 PID（不动用户原本就打开的 Word）。超时仍在则
    结束这些新增进程并让测试失败。
    """
    deadline = time.time() + timeout
    extra = winword_pids() - set(baseline)
    while extra and time.time() < deadline:
        time.sleep(0.5)
        extra = winword_pids() - set(baseline)
    if not extra:
        return
    for pid in extra:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=10)
        except Exception:  # noqa: BLE001 - 清理尽力而为
            pass
    pytest.fail(f"Word 转换结束后仍残留新增的 WINWORD.EXE 进程（已清理）：{sorted(extra)}")


def _require_real_word(monkeypatch) -> None:
    """本机可用真实 Word 时继续；否则跳过（不影响本文件 mock 用例）。"""
    monkeypatch.delenv(docx_convert.WORD_DISABLE_ENV, raising=False)
    if not docx_convert.is_word_available():
        pytest.skip("本机未检测到 Microsoft Word（或非 Windows），跳过真实 Word 导出用例")


@pytest.fixture(scope="module")
def winword_baseline() -> set[int]:
    """本模块开始前的 WINWORD.EXE PID 基线（用户原本就能有已打开的 Word）。"""
    return winword_pids()


@pytest.fixture
def fake_shell(monkeypatch):
    """让 ``_convert_docx_with_word`` 不依赖真实 PowerShell 路径存在。"""
    monkeypatch.setattr(docx_convert, "_find_powershell", lambda: r"C:\fake\shell-host.exe")


@pytest.fixture
def tracked_word_dirs(monkeypatch):
    """记录**本进程**内 ``docx_convert`` 创建的 ``ayachi_word_*`` 临时目录。

    直接比较全局 ``%TEMP%`` 集合会被本机同时运行的其他转换（如并行测试 / 用户手工
    转换）干扰；这里跟踪本次测试进程自己创建的目录，既精确又不依赖全局状态。
    """
    created: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def recording_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        if str(kwargs.get("prefix") or "") == "ayachi_word_":
            created.append(path)
        return path

    monkeypatch.setattr(docx_convert.tempfile, "mkdtemp", recording_mkdtemp)
    return created


def assert_word_temp_cleaned(created: list[str]) -> None:
    """断言本次转换创建过的 ``ayachi_word_*`` 临时目录都已被清理。"""
    leftover = [path for path in created if os.path.exists(path)]
    assert not leftover, f"转换结束后应清理 ayachi_word_* 临时目录：{leftover}"


# ======================================================================
# 1. Word 可用性探测
# ======================================================================
class TestWordDetection:
    @pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "On", "yes "])
    def test_disable_env_truthy_disables_word(self, monkeypatch, value):
        monkeypatch.setenv(docx_convert.WORD_DISABLE_ENV, value)
        assert docx_convert.is_word_available() is False

    @pytest.mark.parametrize("value", ["0", "false", "off", "no", "", "   "])
    def test_disable_env_falsy_keeps_host_detection(self, monkeypatch, value):
        monkeypatch.delenv(docx_convert.WORD_DISABLE_ENV, raising=False)
        baseline = docx_convert.is_word_available()
        monkeypatch.setenv(docx_convert.WORD_DISABLE_ENV, value)
        assert docx_convert.is_word_available() is baseline

    def test_non_windows_returns_false(self, monkeypatch):
        monkeypatch.delenv(docx_convert.WORD_DISABLE_ENV, raising=False)
        with monkeypatch.context() as patch:
            patch.setattr(docx_convert.os, "name", "posix")
            assert docx_convert.is_word_available() is False

    def test_missing_shell_returns_false(self, monkeypatch):
        monkeypatch.delenv(docx_convert.WORD_DISABLE_ENV, raising=False)
        monkeypatch.setattr(docx_convert, "_find_powershell", lambda: "")
        assert docx_convert.is_word_available() is False
        assert docx_convert._find_powershell() == ""

    @pytest.mark.skipif(os.name != "nt", reason="注册表分支仅 Windows 有效")
    def test_registry_missing_returns_false(self, monkeypatch):
        import winreg

        monkeypatch.delenv(docx_convert.WORD_DISABLE_ENV, raising=False)
        monkeypatch.setattr(docx_convert, "_find_powershell", lambda: r"C:\fake\shell-host.exe")

        def _missing(*_args, **_kwargs):
            raise FileNotFoundError("no such registry key")

        monkeypatch.setattr(winreg, "OpenKey", _missing)
        assert docx_convert.is_word_available() is False

    def test_detection_returns_bool(self, monkeypatch):
        monkeypatch.delenv(docx_convert.WORD_DISABLE_ENV, raising=False)
        assert isinstance(docx_convert.is_word_available(), bool)


# ======================================================================
# 2. 后端路由与 Word 子进程协议（mock subprocess.run，确定性）
# ======================================================================
def _spy_word(monkeypatch, *, calls: list | None = None, result=None, error: Exception | None = None):
    """把 ``_convert_docx_with_word`` 替换成记录调用并按需返回 / 抛错。"""
    record = calls if calls is not None else []

    def fake(source: str):
        record.append(source)
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(docx_convert, "_convert_docx_with_word", fake)
    return record


class TestBackendRouting:
    def test_default_backend_is_auto_and_prefers_word_when_available(
        self, monkeypatch, workdir
    ):
        docx_path = build_docx(os.path.join(workdir, "优先word.docx"))
        word_pdf = _make_pdf_bytes(500.0, 700.0, "WORD PATH")
        calls = _spy_word(monkeypatch, result=word_pdf)
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)

        def _forbidden(_source):
            raise AssertionError("Word 成功时不应回退 PyMuPDF")

        monkeypatch.setattr(docx_convert, "_convert_docx_bytes", _forbidden)

        output = docx_convert.convert_docx_to_pdf(docx_path)
        assert calls == [os.path.abspath(docx_path)]
        assert os.path.isfile(output)
        with pymupdf.open(output) as pdf:
            assert pdf.page_count == 1
            assert pdf[0].rect.width == pytest.approx(500.0, abs=1.0)
            assert pdf[0].rect.height == pytest.approx(700.0, abs=1.0)
            assert "WORD PATH" in pdf[0].get_text()

    def test_explicit_uppercase_and_whitespace_backends(self, monkeypatch, workdir):
        docx_path = build_docx(os.path.join(workdir, "后端名 容错.docx"))
        word_pdf = _make_pdf_bytes(500.0, 700.0, "WORD PATH")
        calls = _spy_word(monkeypatch, result=word_pdf)
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)

        out_word = docx_convert.convert_docx_to_pdf(docx_path, backend=" WORD ")
        assert calls == [os.path.abspath(docx_path)]
        with pymupdf.open(out_word) as pdf:
            assert pdf[0].rect.width == pytest.approx(500.0, abs=1.0)

        monkeypatch.setattr(docx_convert, "is_word_available", lambda: False)
        out_auto = docx_convert.convert_docx_to_pdf(docx_path, backend="AUTO")
        assert docx_convert.is_converted_pdf(out_auto)
        with pymupdf.open(out_auto) as pdf:
            assert pdf[0].rect.width == pytest.approx(LEGACY_WIDTH, abs=2.0)
            assert pdf[0].rect.height == pytest.approx(LEGACY_HEIGHT, abs=2.0)

        out_pymupdf = docx_convert.convert_docx_to_pdf(docx_path, backend=" PyMuPDF ")
        assert docx_convert.is_converted_pdf(out_pymupdf)

    @pytest.mark.parametrize("bad", ["unknown", "pdf", "word2", "msword", 123, "  ", "auto,pymupdf"])
    def test_invalid_backend_rejected_before_any_work(self, monkeypatch, workdir, bad):
        docx_path = build_docx(os.path.join(workdir, "非法后端.docx"))
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)
        _spy_word(monkeypatch, error=AssertionError("非法 backend 不应进入转换"))

        def _forbidden(_source):
            raise AssertionError("非法 backend 不应进入转换")

        monkeypatch.setattr(docx_convert, "_convert_docx_bytes", _forbidden)

        with pytest.raises(docx_convert.DocxConvertError) as excinfo:
            docx_convert.convert_docx_to_pdf(docx_path, backend=bad)
        message = str(excinfo.value)
        assert "不支持的 DOCX 转换后端" in message
        assert "auto / word / pymupdf" in message
        assert sorted(os.listdir(workdir)) == ["非法后端.docx"]

    def test_auto_falls_back_to_pymupdf_when_word_raises(self, monkeypatch, workdir):
        docx_path = build_docx(os.path.join(workdir, "回退.docx"))
        calls = _spy_word(
            monkeypatch, error=docx_convert.DocxConvertError("模拟 Word 导出失败")
        )
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)

        output = docx_convert.convert_docx_to_pdf(docx_path)
        assert calls == [os.path.abspath(docx_path)]
        assert output == os.path.join(workdir, "回退.pdf")
        assert docx_convert.is_converted_pdf(output)
        with pymupdf.open(output) as pdf:
            assert pdf[0].rect.width == pytest.approx(LEGACY_WIDTH, abs=2.0)
            assert pdf[0].rect.height == pytest.approx(LEGACY_HEIGHT, abs=2.0)
            text = squashed(pdf[0].get_text())
            assert "你好，世界" in text and "单元格A" in text
            meta = pdf.metadata or {}
            assert meta.get("keywords") == docx_convert.DOCX_MARKER
            assert meta.get("creator") == docx_convert.DOCX_CREATOR

    def test_auto_skips_word_when_disabled_by_env(self, monkeypatch, workdir):
        docx_path = build_docx(os.path.join(workdir, "禁用.docx"))
        monkeypatch.setenv(docx_convert.WORD_DISABLE_ENV, "1")
        _spy_word(monkeypatch, error=AssertionError("禁用 Word 时不应调用 Word 后端"))
        assert docx_convert.is_word_available() is False

        output = docx_convert.convert_docx_to_pdf(docx_path)
        assert docx_convert.is_converted_pdf(output)
        with pymupdf.open(output) as pdf:
            assert pdf[0].rect.width == pytest.approx(LEGACY_WIDTH, abs=2.0)
            assert pdf[0].rect.height == pytest.approx(LEGACY_HEIGHT, abs=2.0)

    def test_word_backend_unavailable_raises_chinese_error(self, monkeypatch, workdir):
        docx_path = build_docx(os.path.join(workdir, "不可用.docx"))
        monkeypatch.setenv(docx_convert.WORD_DISABLE_ENV, "1")
        calls = _spy_word(monkeypatch, error=AssertionError("不可用时不应启动 Word"))

        with pytest.raises(docx_convert.DocxConvertError) as excinfo:
            docx_convert.convert_docx_to_pdf(docx_path, backend="word")
        message = str(excinfo.value)
        assert "Microsoft Word" in message
        assert docx_convert.WORD_DISABLE_ENV in message
        assert "backend=\"pymupdf\"" in message
        assert calls == []
        assert sorted(os.listdir(workdir)) == ["不可用.docx"]

    def test_word_backend_detection_false_raises_without_spawning(self, monkeypatch, workdir):
        docx_path = build_docx(os.path.join(workdir, "未安装.docx"))
        monkeypatch.delenv(docx_convert.WORD_DISABLE_ENV, raising=False)
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: False)
        calls = _spy_word(monkeypatch, error=AssertionError("检测不可用时不应启动 Word"))

        with pytest.raises(docx_convert.DocxConvertError) as excinfo:
            docx_convert.convert_docx_to_pdf(docx_path, backend="word")
        assert "Microsoft Word" in str(excinfo.value)
        assert calls == []
        assert sorted(os.listdir(workdir)) == ["未安装.docx"]

    def test_pymupdf_backend_keeps_legacy_400x600_output(self, monkeypatch, workdir):
        """backend="pymupdf" 必须保持 v1.6.0 旧行为（PyMuPDF 内置导入 400×600）。"""
        docx_path = build_docx(os.path.join(workdir, "旧行为.docx"))
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)
        _spy_word(monkeypatch, error=AssertionError("pymupdf 后端不应调用 Word"))

        output = docx_convert.convert_docx_to_pdf(docx_path, backend="pymupdf")
        with pymupdf.open(output) as pdf:
            assert pdf.page_count >= 1
            assert pdf[0].rect.width == pytest.approx(LEGACY_WIDTH, abs=2.0)
            assert pdf[0].rect.height == pytest.approx(LEGACY_HEIGHT, abs=2.0)
            assert "你好" in "".join(pdf[0].get_text().split())
            meta = pdf.metadata or {}
            assert meta.get("keywords") == docx_convert.DOCX_MARKER
        assert docx_convert.is_converted_pdf(output)

    def test_corrupt_or_fake_docx_never_reaches_word_or_pymupdf(self, monkeypatch, workdir):
        """损坏 / 缺 document.xml / PDF、PNG 改名 .docx：在启动任何后端前中文报错。"""
        cases = {
            "garbage": _write_garbage_docx,
            "zip_without_document": _write_zip_without_document,
            "pdf_renamed": _write_pdf_renamed_docx,
            "png_renamed": _write_png_renamed_docx,
        }
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)
        _spy_word(monkeypatch, error=AssertionError("校验失败时不应进入 Word 后端"))

        def _forbidden(_source):
            raise AssertionError("校验失败时不应进入 PyMuPDF 后端")

        monkeypatch.setattr(docx_convert, "_convert_docx_bytes", _forbidden)

        for case_name, creator in cases.items():
            case_dir = os.path.join(workdir, case_name)
            os.makedirs(case_dir, exist_ok=True)
            bad_path = os.path.join(case_dir, f"坏文件_{case_name}.docx")
            creator(bad_path)
            assert os.path.isfile(bad_path)
            for backend in ("auto", "word", "pymupdf"):
                with pytest.raises(docx_convert.DocxConvertError) as excinfo:
                    docx_convert.convert_docx_to_pdf(bad_path, backend=backend)
                message = str(excinfo.value)
                assert "不是有效的 DOCX 文档" in message, message
                if case_name == "zip_without_document":
                    assert "word/document.xml" in message
                assert sorted(os.listdir(case_dir)) == [os.path.basename(bad_path)], \
                    f"{case_name}/{backend} 失败后不应有产物：{os.listdir(case_dir)}"


def _write_garbage_docx(path: str) -> None:
    _write_file_copy_bytes(path, b"this is not a docx")


def _write_pdf_renamed_docx(path: str) -> str:
    _write_file_copy_bytes(path, _pdf_file_bytes())
    return path


def _write_png_renamed_docx(path: str) -> str:
    shutil.copyfile(STAMP_PNG, path)
    return path


def _write_zip_without_document(path: str) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("hello.txt", "not a real docx")


def _write_file_copy_bytes(path: str, data: bytes) -> None:
    with open(path, "wb") as handle:
        handle.write(data)


def _pdf_file_bytes() -> bytes:
    doc = pymupdf.open()
    doc.new_page(width=200, height=200)
    data = doc.tobytes()
    doc.close()
    return bytes(data)


# ======================================================================
# 3. Word 子进程协议（mock subprocess.run）与临时目录清理
# ======================================================================
class TestWordProcessProtocol:
    def test_timeout_raises_chinese_error_cleans_temp_and_leaves_no_output(
        self, monkeypatch, fake_shell, tracked_word_dirs, workdir
    ):
        docx_path = build_docx(os.path.join(workdir, "超时.docx"))
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)
        monkeypatch.setattr(docx_convert, "WORD_TIMEOUT_SECONDS", 7)
        seen: dict = {}

        def fake_run(command, **kwargs):
            seen["command"] = list(command)
            seen["kwargs"] = kwargs
            seen["work_dir_exists"] = os.path.isdir(
                os.path.dirname(str(kwargs["env"].get("AYACHI_DOCX_OUT", "")))
            )
            raise subprocess.TimeoutExpired(cmd=command, timeout=kwargs.get("timeout"))

        monkeypatch.setattr(docx_convert.subprocess, "run", fake_run)

        with pytest.raises(docx_convert.DocxConvertError) as excinfo:
            docx_convert.convert_docx_to_pdf(docx_path, backend="word")
        message = str(excinfo.value)
        assert "Microsoft Word 转换超时" in message
        assert "7 秒" in message
        assert "backend=\"pymupdf\"" in message
        assert len(tracked_word_dirs) == 1, "应临时创建独立工作目录供 Word 导出"
        assert_word_temp_cleaned(tracked_word_dirs)
        assert sorted(os.listdir(workdir)) == ["超时.docx"]
        assert seen["kwargs"]["timeout"] == 7
        assert seen["work_dir_exists"] is True, "子进程启动时临时工作目录应已创建"
        env = seen["kwargs"]["env"]
        assert env["AYACHI_DOCX_SRC"] == os.path.abspath(docx_path)
        assert env["AYACHI_DOCX_OUT"].endswith("out.pdf")
        assert seen["kwargs"]["stdin"] == subprocess.DEVNULL
        assert seen["kwargs"]["check"] is False

    def test_auto_falls_back_to_pymupdf_after_word_timeout(
        self, monkeypatch, fake_shell, tracked_word_dirs, workdir
    ):
        docx_path = build_docx(os.path.join(workdir, "超时回退.docx"))
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)
        calls: list[dict] = []

        def fake_run(command, **kwargs):
            calls.append(kwargs)
            raise subprocess.TimeoutExpired(cmd=command, timeout=kwargs.get("timeout"))

        monkeypatch.setattr(docx_convert.subprocess, "run", fake_run)

        output = docx_convert.convert_docx_to_pdf(docx_path)
        assert len(calls) == 1, "auto 应先尝试一次 Word"
        assert calls[0]["timeout"] == docx_convert.WORD_TIMEOUT_SECONDS == 90
        assert len(tracked_word_dirs) == 1
        assert_word_temp_cleaned(tracked_word_dirs)
        assert output == os.path.join(workdir, "超时回退.pdf")
        assert docx_convert.is_converted_pdf(output)
        with pymupdf.open(output) as pdf:
            assert pdf[0].rect.width == pytest.approx(LEGACY_WIDTH, abs=2.0)
            assert pdf[0].rect.height == pytest.approx(LEGACY_HEIGHT, abs=2.0)
            assert "你好" in squashed(pdf[0].get_text())

    def test_nonzero_exit_reports_chinese_error_with_output_tail(
        self, monkeypatch, fake_shell, tracked_word_dirs, workdir
    ):
        docx_path = build_docx(os.path.join(workdir, "非零退出.docx"))
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)

        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(
                command, 1, stdout=b"some stdout text", stderr=b"COM export failed boom"
            )

        monkeypatch.setattr(docx_convert.subprocess, "run", fake_run)
        with pytest.raises(docx_convert.DocxConvertError) as excinfo:
            docx_convert.convert_docx_to_pdf(docx_path, backend="word")
        message = str(excinfo.value)
        assert "Microsoft Word 转换失败（退出码 1）" in message
        assert "COM export failed boom" in message
        assert len(tracked_word_dirs) == 1
        assert_word_temp_cleaned(tracked_word_dirs)
        assert sorted(os.listdir(workdir)) == ["非零退出.docx"]

    def test_oserror_launching_shell_reports_chinese_error(
        self, monkeypatch, fake_shell, tracked_word_dirs, workdir
    ):
        docx_path = build_docx(os.path.join(workdir, "无法启动.docx"))
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)

        def fake_run(command, **kwargs):
            raise OSError("cannot spawn process")

        monkeypatch.setattr(docx_convert.subprocess, "run", fake_run)
        with pytest.raises(docx_convert.DocxConvertError) as excinfo:
            docx_convert.convert_docx_to_pdf(docx_path, backend="word")
        message = str(excinfo.value)
        assert "无法启动 Microsoft Word 转换进程" in message
        assert "cannot spawn process" in message
        assert len(tracked_word_dirs) == 1
        assert_word_temp_cleaned(tracked_word_dirs)
        assert sorted(os.listdir(workdir)) == ["无法启动.docx"]

    @pytest.mark.parametrize("variant", ["missing", "empty", "garbage"])
    def test_bad_word_output_file_reports_chinese_error_and_cleans(
        self, monkeypatch, fake_shell, tracked_word_dirs, workdir, variant
    ):
        docx_path = build_docx(os.path.join(workdir, f"坏输出_{variant}.docx"))
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)

        def fake_run(command, **kwargs):
            out_path = kwargs["env"]["AYACHI_DOCX_OUT"]
            if variant == "empty":
                open(out_path, "wb").close()
            elif variant == "garbage":
                with open(out_path, "wb") as handle:
                    handle.write(b"this is not a valid pdf")
            return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")

        monkeypatch.setattr(docx_convert.subprocess, "run", fake_run)
        with pytest.raises(docx_convert.DocxConvertError) as excinfo:
            docx_convert.convert_docx_to_pdf(docx_path, backend="word")
        message = str(excinfo.value)
        if variant == "missing":
            assert "未生成有效的 PDF 输出" in message
        elif variant == "empty":
            assert "未生成有效的 PDF 输出" in message
        else:
            assert "无法打开" in message and "Microsoft Word" in message
        assert len(tracked_word_dirs) == 1
        assert_word_temp_cleaned(tracked_word_dirs)
        assert sorted(os.listdir(workdir)) == [os.path.basename(docx_path)]

    def test_success_via_env_paths_marks_metadata_and_cleans_temp(
        self, monkeypatch, fake_shell, tracked_word_dirs, workdir
    ):
        token = "SECRET_TOKEN_$; & (x)"
        docx_path = build_docx(os.path.join(workdir, f"注入检查 {token}.docx"))
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)
        fake_pdf = _make_pdf_bytes(510.0, 710.0, "MOCK WORD EXPORT")
        captured: dict = {}

        def fake_run(command, **kwargs):
            captured["command"] = list(command)
            captured["kwargs"] = kwargs
            out_path = kwargs["env"]["AYACHI_DOCX_OUT"]
            assert os.path.isfile(kwargs["env"]["AYACHI_DOCX_SRC"])
            assert os.path.isabs(out_path)
            with open(out_path, "wb") as handle:
                handle.write(fake_pdf)
            return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")

        monkeypatch.setattr(docx_convert.subprocess, "run", fake_run)

        output = docx_convert.convert_docx_to_pdf(docx_path, backend="word")
        command = captured["command"]
        kwargs = captured["kwargs"]
        joined = " ".join(str(part) for part in command)
        # 路径 / 特殊字符只走环境变量，绝不拼进命令参数（防 PowerShell 注入）
        assert os.path.abspath(docx_path) not in joined
        assert token not in joined
        assert "SECRET_TOKEN" not in joined
        assert kwargs["env"]["AYACHI_DOCX_SRC"] == os.path.abspath(docx_path)
        out_env = kwargs["env"]["AYACHI_DOCX_OUT"]
        assert os.path.basename(out_env) == "out.pdf"
        assert os.path.basename(os.path.dirname(out_env)).startswith("ayachi_word_")
        assert kwargs["timeout"] == docx_convert.WORD_TIMEOUT_SECONDS
        assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        assert kwargs["stdin"] == subprocess.DEVNULL
        # 固定脚本关键内容存在，且没有任何调用方输入被插入
        assert "Word.Application" in joined
        assert "ExportAsFixedFormat" in joined
        assert "$env:AYACHI_DOCX_SRC" in joined
        assert "$env:AYACHI_DOCX_OUT" in joined

        assert output == os.path.join(workdir, f"注入检查 {token}.pdf")
        assert os.path.isfile(output)
        assert docx_convert.is_converted_pdf(output)
        with pymupdf.open(output) as pdf:
            assert pdf.page_count == 1
            assert pdf[0].rect.width == pytest.approx(510.0, abs=1.0)
            assert pdf[0].rect.height == pytest.approx(710.0, abs=1.0)
            assert "MOCK WORD EXPORT" in pdf[0].get_text()
            meta = pdf.metadata or {}
        assert meta.get("keywords") == docx_convert.DOCX_MARKER
        assert meta.get("creator") == docx_convert.DOCX_CREATOR
        assert meta.get("producer") == docx_convert.DOCX_PRODUCER
        assert os.path.basename(docx_path) in str(meta.get("subject") or "")
        assert str(meta.get("title") or "").strip()
        assert len(tracked_word_dirs) == 1
        assert_word_temp_cleaned(tracked_word_dirs)
        assert not os.path.exists(os.path.dirname(out_env))

    def test_mocked_word_success_respects_numbered_protection(self, monkeypatch, fake_shell, workdir):
        """Word 后端产物与 PyMuPDF 一样走统一命名保护（不覆盖用户 PDF / 可覆盖自己的旧产物）。"""
        from test_round7 import write_user_pdf

        docx_path = build_docx(os.path.join(workdir, "保护.docx"))
        user_pdf = write_user_pdf(os.path.join(workdir, "保护.pdf"), "USER PDF")
        with open(user_pdf, "rb") as handle:
            user_bytes = handle.read()
        monkeypatch.setattr(docx_convert, "is_word_available", lambda: True)
        fake_pdf = _make_pdf_bytes(500.0, 700.0, "WORD 1")

        def fake_run(command, **kwargs):
            with open(kwargs["env"]["AYACHI_DOCX_OUT"], "wb") as handle:
                handle.write(fake_pdf)
            return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")

        monkeypatch.setattr(docx_convert.subprocess, "run", fake_run)
        first = docx_convert.convert_docx_to_pdf(docx_path, backend="word")
        assert os.path.basename(first) == "保护 (1).pdf"
        with open(user_pdf, "rb") as handle:
            assert handle.read() == user_bytes
        assert docx_convert.is_converted_pdf(user_pdf) is False
        assert docx_convert.is_converted_pdf(first) is True
        second = docx_convert.convert_docx_to_pdf(docx_path, backend="word")
        assert second == first, "本软件 Word 产物应可覆盖自身旧文件"
        assert sorted(os.listdir(workdir)) == ["保护 (1).pdf", "保护.docx", "保护.pdf"]


# ======================================================================
# 4. 真实本机 Word 导出（本机有 Word 必须执行）
# ======================================================================
class TestRealWordBackend:
    def test_real_word_exports_a4_rich_docx_with_markers_and_clean_processes(
        self, monkeypatch, tracked_word_dirs, workdir, winword_baseline
    ):
        _require_real_word(monkeypatch)
        docx_path = build_word_style_docx(os.path.join(workdir, "Word 风格 报告.docx"))

        try:
            # 1) backend="word"：高保真导出，A4 页面 + 中文 / 表格文字完整 + 标记齐全
            output = docx_convert.convert_docx_to_pdf(docx_path, backend="word")
            assert output == os.path.join(workdir, "Word 风格 报告.pdf")
            assert os.path.isfile(output)
            assert len(tracked_word_dirs) == 1, "应通过 Word COM 临时目录导出"
            assert_word_temp_cleaned(tracked_word_dirs)
            assert docx_convert.is_converted_pdf(output)
            with pymupdf.open(output) as pdf:
                assert pdf.page_count >= 1
                rect = pdf[0].rect
                assert rect.width > 550 and rect.height > 780, f"应导出 A4 页面：{rect}"
                assert 585 <= rect.width <= 605 and 830 <= rect.height <= 850, \
                    f"Word 导出 A4 尺寸异常（约 595×842）：{rect}"
                text = squashed(pdf[0].get_text())
                for keyword in (
                    WORD_HEADING, WORD_PARAGRAPHS[0], WORD_PARAGRAPHS[1],
                    *[cell for row in WORD_TABLE for cell in row], WORD_TAIL,
                ):
                    assert squashed(keyword) in text, f"Word 导出 PDF 缺少文字：{keyword}"
                meta = pdf.metadata or {}
            assert meta.get("keywords") == docx_convert.DOCX_MARKER
            assert meta.get("creator") == docx_convert.DOCX_CREATOR
            assert meta.get("producer") == docx_convert.DOCX_PRODUCER
            assert os.path.basename(docx_path) in str(meta.get("subject") or "")
            assert str(meta.get("title") or "").strip()

            # 2) 默认 auto：本机 Word 可用时确实走 Word 后端（spy 证实）并覆盖自身旧产物
            calls: list[str] = []
            real_word = docx_convert._convert_docx_with_word

            def spy_word(source: str) -> bytes:
                calls.append(source)
                return real_word(source)

            monkeypatch.setattr(docx_convert, "_convert_docx_with_word", spy_word)
            auto_output = docx_convert.convert_docx_to_pdf(docx_path)
            assert calls == [os.path.abspath(docx_path)], "auto 应优先调用 Word 后端"
            assert auto_output == output, "auto 再次转换应覆盖同一产物，不产生副本"
            assert sorted(os.listdir(workdir)) == ["Word 风格 报告.docx", "Word 风格 报告.pdf"]
            with pymupdf.open(auto_output) as pdf:
                assert pdf[0].rect.width > 550 and pdf[0].rect.height > 780
                assert WORD_HEADING in squashed(pdf[0].get_text())
            monkeypatch.setattr(docx_convert, "_convert_docx_with_word", real_word)

            # 3) 含 PowerShell 特殊字符的文件名经环境变量路径也能经真实 Word 成功转换
            weird_name = "汇总 $env; & (x) 报告.docx"
            weird_path = build_docx(os.path.join(workdir, weird_name))
            weird_out = docx_convert.convert_docx_to_pdf(weird_path, backend="word")
            assert weird_out == os.path.join(workdir, "汇总 $env; & (x) 报告.pdf")
            assert os.path.isfile(weird_out) and docx_convert.is_converted_pdf(weird_out)
            with pymupdf.open(weird_out) as pdf:
                assert "你好" in squashed(pdf[0].get_text())
            assert len(tracked_word_dirs) == 3, "三次真实 Word 转换各使用独立临时目录"
            assert_word_temp_cleaned(tracked_word_dirs)
        finally:
            wait_no_new_winword(winword_baseline)
