"""DOCX → PDF 离线转换（双后端：优先本机 Word 高保真导出，失败回退纯 PyMuPDF）。

本模块不依赖任何 GUI 库，可单独单元测试；界面层只负责拖放 / 菜单入口与提示。

实现要点：
- 双后端（:func:`convert_docx_to_pdf` 的 ``backend`` 参数）：
  - ``"auto"``（默认）：本机 Windows 装有 Microsoft Word 时优先用 Word COM 自动化
    导出 PDF（版式 / 表格 / 字体最接近 Word 原件）；未安装或导出失败（超时 / 非零退出 /
    输出异常）自动回退到 PyMuPDF 内置转换；
  - ``"word"``：只用本机 Microsoft Word（不可用或失败直接抛 :class:`DocxConvertError`）；
  - ``"pymupdf"``：只用 PyMuPDF 内置 DOCX 导入（``pymupdf.open(docx).convert_to_pdf()``）。
  Word 后端不引入新依赖：用 ``subprocess`` 调系统自带 Windows PowerShell 操作
  ``Word.Application`` COM，输入 / 输出路径只经子进程环境变量传入，不拼进脚本。
- 只有 ``os.name == "nt"`` 且注册表登记了 ``Word.Application`` 才探测为可用；
  设置环境变量 ``AYACHI_DOCX_NO_WORD=1`` 可禁用 Word 后端（排障 / 测试用）。
- 转换前严格校验 ``.docx`` 是 Word 2007+ OOXML 包（zip 且含 ``word/document.xml``），
  防止把 PDF / 图片改名 ``.docx`` 被当成 DOCX 转换；损坏 / 加密 / 非 zip 统一抛中文
  :class:`DocxConvertError`。
- 两个后端最终都经同一套校验（能重新打开为 PDF 且 ``page_count > 0``）并写入可识别
  metadata 标记（``creator`` / ``producer`` / ``keywords`` 含 :data:`DOCX_MARKER`），
  下次同名文件若带该标记即视为本软件从 DOCX 转换生成，可直接覆盖更新，避免越拖越多副本；
- 默认输出到 DOCX 同目录的 ``<stem>.pdf``；同名文件已存在且不是本软件转换生成的，则顺延
  ``<stem> (1).pdf``、``<stem> (2).pdf``……；
- 同目录不可写（只读目录 / 文件被占用 / 磁盘满等）时回退到
  ``%LOCALAPPDATA%/AyachiPDF/converted/``（取不到时退到系统临时目录）。
"""

from __future__ import annotations

import gc
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile

import pymupdf

#: 可识别标记：写入转换生成 PDF 的 metadata，用于判断“同名 PDF 是否为本软件转换产物”
DOCX_MARKER = "AyachiPDF-DOCX-Converted"
DOCX_CREATOR = "AyachiPDF DOCX Converter"
DOCX_PRODUCER = "AyachiPDF DOCX Converter (PyMuPDF)"

#: DOCX 支持的扩展名（大小写不敏感）
DOCX_SUFFIX = ".docx"
PDF_SUFFIX = ".pdf"

#: 文件名主干最大长度（给 “ (99).pdf” 与总路径长度留余量）
MAX_STEM_LENGTH = 80
#: 同名顺延的最大尝试次数
MAX_NAME_ATTEMPTS = 1000

#: Microsoft Word COM 导出超时（秒）；超时视为 Word 后端失败（auto 会回退 PyMuPDF）
WORD_TIMEOUT_SECONDS = 90
#: 设为 1 / true / yes / on 时禁用 Word 后端（只用 PyMuPDF，便于排障与测试）
WORD_DISABLE_ENV = "AYACHI_DOCX_NO_WORD"
#: 支持的转换后端
_BACKENDS = ("auto", "word", "pymupdf")

#: Word COM 导出脚本：路径只从环境变量读取（绝不拼接用户输入）；无论成败都在 finally 退出 Word
_WORD_PS_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "$src = $env:AYACHI_DOCX_SRC; "
    "$out = $env:AYACHI_DOCX_OUT; "
    "if (-not $src -or -not $out) { throw 'AYACHI_DOCX_SRC / AYACHI_DOCX_OUT missing' }; "
    "$word = $null; $doc = $null; "
    "try { "
    "$word = New-Object -ComObject Word.Application; "
    "$word.Visible = $false; "
    "$word.DisplayAlerts = 0; "
    "try { $word.AutomationSecurity = 3 } catch { }; "
    "$doc = $word.Documents.Open($src, $false, $true, $false); "
    "$doc.ExportAsFixedFormat($out, 17, $false, 0, 0, 0, 0, 0, $true, $true, 0, $true, $true, $false); "
    "if (-not (Test-Path -LiteralPath $out)) { throw 'Word did not produce a PDF file' } "
    "} finally { "
    "if ($doc -ne $null) { try { $doc.Close($false) } catch { }; "
    "try { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($doc) } catch { } }; "
    "if ($word -ne $null) { try { $word.Quit() } catch { }; "
    "try { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($word) } catch { } }; "
    "[GC]::Collect(); [GC]::WaitForPendingFinalizers() "
    "}"
)

_INVALID_STEM_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

__all__ = [
    "DOCX_MARKER",
    "DOCX_CREATOR",
    "DOCX_PRODUCER",
    "DocxConvertError",
    "is_docx_path",
    "is_pdf_path",
    "is_converted_pdf",
    "sanitize_stem",
    "fallback_converted_dir",
    "convert_docx_to_pdf",
    "is_word_available",
    "WORD_TIMEOUT_SECONDS",
    "WORD_DISABLE_ENV",
]


class DocxConvertError(Exception):
    """DOCX 转换失败（消息为可直接展示给用户的中文原因）。"""


def is_docx_path(path: object) -> bool:
    """路径是否以 ``.docx`` 结尾（大小写不敏感）。"""
    try:
        return os.path.splitext(str(path or ""))[1].lower() == DOCX_SUFFIX
    except Exception:  # noqa: BLE001 - 非法路径按不支持处理
        return False


def is_pdf_path(path: object) -> bool:
    """路径是否以 ``.pdf`` 结尾（大小写不敏感）。"""
    try:
        return os.path.splitext(str(path or ""))[1].lower() == PDF_SUFFIX
    except Exception:  # noqa: BLE001
        return False


def sanitize_stem(name: object, max_length: int = MAX_STEM_LENGTH) -> str:
    """把任意文件名主干清理成 Windows 合法、长度可控的 PDF 文件名主干。

    Args:
        name: 原始文件名主干（不含扩展名）。
        max_length: 清理后最大字符数。

    Returns:
        合法的主干名；全部非法 / 为空时返回 ``"converted"``。
    """
    text = _INVALID_STEM_CHARS.sub("_", str(name or ""))
    # Windows 不允许文件名以空格或点结尾；同时清掉首尾空白
    text = text.strip().rstrip(". ").strip()
    if not text:
        return "converted"
    if text.upper() in _RESERVED_STEMS:
        text = f"_{text}"
    if len(text) > max(1, int(max_length)):
        text = text[:max(1, int(max_length))].rstrip(". ").strip()
    return text or "converted"


def fallback_converted_dir() -> str:
    """同目录不可写时的回退输出目录：``%LOCALAPPDATA%/AyachiPDF/converted``。"""
    base = os.environ.get("LOCALAPPDATA") or ""
    if not base.strip():
        base = tempfile.gettempdir()
    return os.path.join(base, "AyachiPDF", "converted")


def is_converted_pdf(path: object) -> bool:
    """该文件是否为本模块从 DOCX 转换生成的 PDF（检查 metadata 标记）。

    无法打开、不是 PDF 或没有标记都返回 False（按“用户自己的 PDF”保护）。
    """
    try:
        target = str(path or "")
        if not target or not os.path.isfile(target):
            return False
        with pymupdf.open(target) as doc:
            if not doc.is_pdf:
                return False
            meta = doc.metadata or {}
    except Exception:  # noqa: BLE001 - 损坏 / 加密 / 非 PDF 一律不算转换产物
        return False
    for field in ("creator", "producer", "keywords", "subject"):
        value = str(meta.get(field) or "")
        if DOCX_MARKER in value or DOCX_CREATOR in value:
            return True
    return False


def _mark_pdf_metadata(pdf: pymupdf.Document, source_name: str) -> None:
    """给转换得到的 PDF 写入可识别标记与来源信息（失败不影响转换主流程）。"""
    try:
        meta = dict(pdf.metadata or {})
        stem = os.path.splitext(os.path.basename(source_name))[0]
        meta["creator"] = DOCX_CREATOR
        meta["producer"] = DOCX_PRODUCER
        meta["keywords"] = DOCX_MARKER
        meta["subject"] = f"Converted from {os.path.basename(source_name)}"
        if not str(meta.get("title") or "").strip():
            meta["title"] = stem
        pdf.set_metadata(meta)
    except Exception:  # noqa: BLE001 - 写入 metadata 失败不影响产出可用 PDF
        pass


_INVALID_DOCX_MESSAGE = (
    "不是有效的 DOCX 文档（需为 Word 2007+ .docx 格式，不支持旧版 .doc 或加密文档）。"
)


def _validate_docx_package(source: str) -> None:
    """校验文件确实是 Word 2007+ 的 OOXML 包（zip 且含 ``word/document.xml``）。

    仅凭扩展名不足以防住“把 PDF / PNG 改名为 .docx”：MuPDF 会按内容把 PDF / 图片
    当文档转换成功。这里先按 OOXML 包结构严格校验，失败抛中文 :class:`DocxConvertError`。

    Args:
        source: 源文件绝对路径。

    Raises:
        DocxConvertError: 不是有效 zip、加密 / 压缩算法不支持或缺少 ``word/document.xml``。
    """
    try:
        with zipfile.ZipFile(source, "r") as archive:
            names = {str(name).replace("\\", "/").lstrip("/") for name in archive.namelist()}
    except zipfile.BadZipFile as exc:
        raise DocxConvertError(
            f"{_INVALID_DOCX_MESSAGE}\n详细信息：{exc}"
        ) from exc
    except (RuntimeError, NotImplementedError, OSError, EOFError, ValueError) as exc:
        # RuntimeError / NotImplementedError：加密 zip 或不受支持的压缩方式
        raise DocxConvertError(
            f"{_INVALID_DOCX_MESSAGE}\n详细信息：{exc}"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 任何解析异常统一转成中文可读错误
        raise DocxConvertError(
            f"{_INVALID_DOCX_MESSAGE}\n详细信息：{exc}"
        ) from exc
    if "word/document.xml" not in names:
        raise DocxConvertError(
            f"{_INVALID_DOCX_MESSAGE}\n缺少 Word 文档主体（word/document.xml）。"
        )


def _finalize_pdf_bytes(pdf: pymupdf.Document, source: str) -> bytes:
    """校验已打开的转换结果 PDF、写入统一 metadata 标记并序列化为字节。"""
    try:
        if pdf.page_count <= 0:
            raise DocxConvertError("转换失败：转换结果为空（没有生成任何页面）。")
        try:
            _ = pdf[0].rect  # 能取到首页尺寸说明 PDF 结构可正常解析
        except Exception as exc:  # noqa: BLE001
            raise DocxConvertError(f"转换失败：生成的 PDF 无法解析页面。\n详细信息：{exc}") from exc
        _mark_pdf_metadata(pdf, source)
        try:
            output = pdf.tobytes(garbage=3, deflate=True)
        except Exception as exc:  # noqa: BLE001
            raise DocxConvertError(f"转换失败：无法写出 PDF 数据。\n详细信息：{exc}") from exc
    finally:
        try:
            pdf.close()
        except Exception:  # noqa: BLE001
            pass
    if not output:
        raise DocxConvertError("转换失败：生成的 PDF 内容为空。")
    return bytes(output)


def _convert_docx_bytes(source: str) -> bytes:
    """PyMuPDF 内置 DOCX 导入：把 DOCX 转成 PDF 字节串（校验并写入识别标记）。"""
    _validate_docx_package(source)
    try:
        with pymupdf.open(source) as docx_doc:
            if docx_doc.page_count <= 0:
                raise DocxConvertError(
                    "转换失败：DOCX 文档没有任何可显示的页面。\n"
                    "请确认文件是有效的 Word 文档（.docx）。"
                )
            raw = docx_doc.convert_to_pdf()
    except DocxConvertError:
        raise
    except Exception as exc:  # noqa: BLE001 - 损坏 / 非 DOCX / MuPDF 任意异常统一包装
        raise DocxConvertError(
            "无法将 DOCX 转换为 PDF：文件可能已损坏、被加密或不是有效的 Word 文档（.docx）。\n"
            f"详细信息：{exc}"
        ) from exc
    try:
        pdf = pymupdf.open("pdf", raw)
    except Exception as exc:  # noqa: BLE001
        raise DocxConvertError(
            "转换失败：生成的 PDF 无法打开（MuPDF 转换异常）。\n"
            f"详细信息：{exc}"
        ) from exc
    return _finalize_pdf_bytes(pdf, source)


# ======================================================================
# Word COM 后端（仅 Windows + 本机已安装 Microsoft Word）
# ======================================================================
def _find_powershell() -> str:
    """定位 Windows PowerShell 可执行文件（优先系统自带固定路径）。"""
    system_root = (os.environ.get("SystemRoot") or os.environ.get("WINDIR") or "").strip()
    candidates: list[str] = []
    for root in (system_root, r"C:\Windows"):
        if not root:
            continue
        path = os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        if path not in candidates:
            candidates.append(path)
    for path in candidates:
        if os.path.isfile(path):
            return path
    found = shutil.which("powershell.exe") or shutil.which("powershell")
    return str(found or "")


def is_word_available() -> bool:
    """本机是否可用 Microsoft Word 后端（Windows + 已注册 Word.Application + 有 PowerShell）。

    环境变量 :data:`WORD_DISABLE_ENV`（``AYACHI_DOCX_NO_WORD``）设为 1 / true / yes / on
    时强制返回 False（禁用 Word，只用 PyMuPDF）。

    Returns:
        可否使用 Word COM 转换。
    """
    if os.name != "nt":
        return False
    flag = os.environ.get(WORD_DISABLE_ENV, "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return False
    if not _find_powershell():
        return False
    try:
        import winreg
    except Exception:  # noqa: BLE001 - 非 Windows / winreg 不可用
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"Word.Application\CLSID") as key:
            value, _kind = winreg.QueryValueEx(key, "")
            if str(value or "").strip():
                return True
    except OSError:
        pass
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(
                hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\winword.exe"
            ) as key:
                value, _kind = winreg.QueryValueEx(key, "")
                if str(value or "").strip():
                    return True
        except OSError:
            continue
    return False


def _decode_process_bytes(data: bytes | None) -> str:
    """解码 PowerShell 子进程输出（UTF-8 / mbcs / gbk 依次尝试，失败替换非法字节）。"""
    if not data:
        return ""
    for encoding in ("utf-8", "mbcs", "gbk"):
        try:
            return bytes(data).decode(encoding)
        except Exception:  # noqa: BLE001
            continue
    return bytes(data).decode("utf-8", errors="replace")


def _process_output_tail(completed: subprocess.CompletedProcess, limit: int = 300) -> str:
    """取子进程 stdout / stderr 的末尾片段（用于错误提示，避免刷屏）。"""
    parts: list[str] = []
    for stream in (completed.stderr, completed.stdout):
        text = _decode_process_bytes(stream).strip()
        if text:
            parts.append(text)
    detail = "\n".join(parts)
    detail = detail.strip()
    return detail[-limit:] if len(detail) > limit else detail


def _remove_tree_with_retries(path: str, attempts: int = 15) -> None:
    """删除临时工作目录（Windows 下文件占用时回收内存并退避重试，不抛异常）。

    首次调用通常立刻成功；若 Word 进程尚未完全退出（短暂占用 ``out.pdf``）或杀软扫描，
    逐步退避重试（合计约 5 秒），确保调用返回时临时目录已被清掉。

    Args:
        path: 要删除的目录。
        attempts: 最多尝试次数（至少 1 次）。
    """
    if not path:
        return
    tries = max(1, int(attempts))
    for attempt in range(tries):
        try:
            if not os.path.exists(path):
                return
            shutil.rmtree(path, ignore_errors=False)
            return
        except OSError:
            if attempt >= tries - 1:
                break
            gc.collect()
            time.sleep(min(0.05 * (2 ** attempt), 0.5))
    # 最后一次用 ignore_errors 兜底：清理失败不能覆盖 / 吞掉真正的转换结果或异常
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass


def _read_file_bytes(path: str, attempts: int = 5) -> bytes:
    """读取文件为 bytes（短暂占用 / 杀软扫描时退避重试），并确保文件句柄立即关闭。

    Raises:
        OSError: 重试后仍无法读取。
    """
    tries = max(1, int(attempts))
    last_error: OSError | None = None
    for attempt in range(tries):
        try:
            with open(path, "rb") as handle:
                return handle.read()
        except OSError as exc:
            last_error = exc
            if attempt >= tries - 1:
                break
            gc.collect()
            time.sleep(0.05 * (attempt + 1))
    raise last_error if last_error is not None else OSError(f"无法读取文件：{path}")


def _convert_docx_with_word(source: str) -> bytes:
    """用本机 Microsoft Word（PowerShell + COM 自动化）导出 PDF，返回带统一标记的字节串。

    临时目录隔离输出（``tempfile.mkdtemp(prefix="ayachi_word_")`` 下 ``out.pdf``），
    无论成败都清理；用户路径只通过子进程环境变量 `AYACHI_DOCX_SRC` / ``AYACHI_DOCX_OUT``
    传入，不拼进脚本文本。

    Raises:
        DocxConvertError: PowerShell 缺失 / 超时 / 进程失败 / 未产出 PDF / 输出 PDF 非法。
    """
    powershell = _find_powershell()
    if not powershell:
        raise DocxConvertError("无法使用 Microsoft Word 转换：本机未找到 Windows PowerShell。")
    work_dir = tempfile.mkdtemp(prefix="ayachi_word_")
    try:
        out_pdf = os.path.join(work_dir, "out.pdf")
        env = dict(os.environ)
        env["AYACHI_DOCX_SRC"] = source
        env["AYACHI_DOCX_OUT"] = out_pdf
        command = [
            powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-WindowStyle", "Hidden", "-Command", _WORD_PS_SCRIPT,
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            completed = subprocess.run(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=WORD_TIMEOUT_SECONDS,
                creationflags=creationflags,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise DocxConvertError(
                f"Microsoft Word 转换超时（超过 {WORD_TIMEOUT_SECONDS} 秒）：\n"
                f"{os.path.basename(source)}\n"
                "请确认 Word 能正常打开该文档，或改用内置转换（backend=\"pymupdf\"）。"
            ) from exc
        except OSError as exc:
            raise DocxConvertError(
                f"无法启动 Microsoft Word 转换进程：\n详细信息：{exc}"
            ) from exc
        if completed.returncode != 0:
            detail = _process_output_tail(completed)
            raise DocxConvertError(
                f"Microsoft Word 转换失败（退出码 {completed.returncode}）：{os.path.basename(source)}"
                + (f"\n详细信息：{detail}" if detail else "")
            )
        if not os.path.isfile(out_pdf) or os.path.getsize(out_pdf) <= 0:
            raise DocxConvertError(
                f"Microsoft Word 未生成有效的 PDF 输出：{os.path.basename(source)}"
            )
        # 先一次性读入内存并立刻关闭文件句柄，再交给 PyMuPDF 做内存校验：
        # 避免校验失败时 MuPDF 仍持有 out.pdf 的磁盘句柄（Windows WinError 32 导致临时目录清理失败）
        try:
            pdf_data = _read_file_bytes(out_pdf)
        except OSError as exc:
            raise DocxConvertError(
                "Microsoft Word 转换失败：无法读取生成的 PDF 文件。\n"
                f"详细信息：{exc}"
            ) from exc
        if not pdf_data:
            raise DocxConvertError(
                f"Microsoft Word 未生成有效的 PDF 输出：{os.path.basename(source)}"
            )
        try:
            pdf = pymupdf.open("pdf", pdf_data)
        except Exception as exc:  # noqa: BLE001
            raise DocxConvertError(
                "Microsoft Word 转换失败：生成的 PDF 无法打开。\n"
                f"详细信息：{exc}"
            ) from exc
        # _finalize_pdf_bytes 内部保证无论校验 / 序列化是否成功都会 close 该文档对象
        return _finalize_pdf_bytes(pdf, source)
    finally:
        _remove_tree_with_retries(work_dir)


def _normalize_backend(backend: object) -> str:
    """规范化转换后端名称，非法值抛中文 :class:`DocxConvertError`。"""
    name = str(backend or "auto").strip().lower()
    if name not in _BACKENDS:
        raise DocxConvertError(
            f"不支持的 DOCX 转换后端：{backend!r}（可选：auto / word / pymupdf）。"
        )
    return name


def _convert_docx_by_backend(source: str, backend: str) -> bytes:
    """按后端名执行转换：``auto``（Word 优先 + PyMuPDF 回退）/ ``word`` / ``pymupdf``。"""
    if backend == "pymupdf":
        return _convert_docx_bytes(source)
    if backend == "word":
        if not is_word_available():
            raise DocxConvertError(
                "无法使用 Microsoft Word 转换：本机未安装 Microsoft Word，或当前不是 Windows，"
                f"或已被环境变量 {WORD_DISABLE_ENV} 禁用。\n"
                "可改用内置转换（backend=\"pymupdf\"）。"
            )
        return _convert_docx_with_word(source)
    # auto：本机有 Word 时优先高保真导出；未安装或 Word 导出失败自动回退 PyMuPDF
    if is_word_available():
        try:
            return _convert_docx_with_word(source)
        except DocxConvertError:
            pass
    return _convert_docx_bytes(source)


def _resolve_target(directory: str, stem: str) -> str:
    """在 directory 里为 stem 挑选输出路径（保护用户已有 PDF，可覆盖本软件旧转换产物）。"""
    last = os.path.join(directory, f"{stem}{PDF_SUFFIX}")
    for index in range(MAX_NAME_ATTEMPTS):
        name = f"{stem}{PDF_SUFFIX}" if index == 0 else f"{stem} ({index}){PDF_SUFFIX}"
        candidate = os.path.join(directory, name)
        last = candidate
        if not os.path.exists(candidate):
            return candidate
        if is_converted_pdf(candidate):
            return candidate  # 本软件此前从 DOCX 转换生成：安全覆盖更新
    raise DocxConvertError(
        f"输出目录里同名 PDF 过多（已尝试 {MAX_NAME_ATTEMPTS} 个文件名）：\n{last}"
    )


def _write_pdf_atomic(pdf_bytes: bytes, directory: str, stem: str) -> str:
    """把 PDF 字节原子写入 directory（先写同目录临时文件再 ``os.replace``）。

    Raises:
        OSError: 目录不可写 / 文件被占用 / 磁盘满等（由调用方决定是否回退）。
        DocxConvertError: 同名候选耗尽等无法继续的情况。
    """
    target = _resolve_target(directory, stem)
    os.makedirs(directory, exist_ok=True)
    tmp_path = ""
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".ayachi_docx_", suffix=".tmp", dir=directory)
        with os.fdopen(fd, "wb") as handle:
            handle.write(pdf_bytes)
        os.replace(tmp_path, target)
        tmp_path = ""
        return os.path.abspath(target)
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def convert_docx_to_pdf(
    src_path: object,
    output_dir: object | None = None,
    *,
    backend: object = "auto",
) -> str:
    """把 DOCX 文件转换为 PDF 并返回生成的 PDF 绝对路径。

    转换后端（``backend``）：
    - ``"auto"``（默认）：本机 Windows 安装 Microsoft Word 时优先用 Word COM 高保真导出
      （版式 / 表格 / 字体最接近原件）；未安装或 Word 导出失败自动回退 PyMuPDF 内置转换；
    - ``"word"``：只用本机 Microsoft Word，不可用 / 失败直接抛 :class:`DocxConvertError`；
    - ``"pymupdf"``：只用 PyMuPDF 内置 DOCX 导入（原 v1.6.0 行为）。

    输出命名与位置：
    - 默认与 DOCX 同目录，文件名 ``<docx 主干>.pdf``；
    - 同名文件已存在且**不是**本软件从 DOCX 转换生成的（无 :data:`DOCX_MARKER` 标记），
      自动顺延 ``<stem> (1).pdf``、``<stem> (2).pdf``……，不覆盖用户已有 PDF；
    - 同名文件是本软件此前转换生成的，直接覆盖更新（避免重复拖入留下一堆副本）；
    - 目标目录不可写 / 写入失败时回退到 :func:`fallback_converted_dir`（状态栏应提示实际路径）。

    Args:
        src_path: 源 DOCX 路径。
        output_dir: 可选的目标目录（默认 DOCX 所在目录）。
        backend: 转换后端：``"auto"`` / ``"word"`` / ``"pymupdf"``（大小写不敏感）。

    Returns:
        生成的 PDF 绝对路径。

    Raises:
        DocxConvertError: 找不到文件 / 不是 DOCX / 文件损坏 / 后端不可用或转换失败 /
            写入失败（中文可读消息）。
    """
    source = os.path.abspath(os.fspath(src_path)) if src_path is not None else ""
    if not source or not os.path.isfile(source):
        raise DocxConvertError(f"找不到 DOCX 文件：\n{src_path}")
    if not is_docx_path(source):
        raise DocxConvertError(
            f"不是 .docx 文件，无法转换：\n{os.path.basename(source)}"
        )
    backend_name = _normalize_backend(backend)
    # 转换前先校验 OOXML 包结构（非 zip / 缺 word/document.xml 直接中文报错，不启动 Word）
    _validate_docx_package(source)

    pdf_bytes = _convert_docx_by_backend(source, backend_name)
    stem = sanitize_stem(os.path.splitext(os.path.basename(source))[0])

    directories: list[str] = []
    if output_dir:
        directories.append(os.path.abspath(os.fspath(output_dir)))
    else:
        directories.append(os.path.dirname(source))
    fallback = fallback_converted_dir()
    if all(os.path.normcase(os.path.abspath(d)) != os.path.normcase(os.path.abspath(fallback))
           for d in directories):
        directories.append(fallback)

    last_error: Exception | None = None
    for directory in directories:
        try:
            return _write_pdf_atomic(pdf_bytes, directory, stem)
        except DocxConvertError:
            raise
        except OSError as exc:
            last_error = exc
            continue
    raise DocxConvertError(
        "无法写入转换后的 PDF 文件（源文件目录与回退目录均不可写）。\n"
        f"已尝试目录：{os.pathsep.join(directories)}\n"
        f"详细信息：{last_error}"
    )
