"""导出、拆分、提取与压缩（纯逻辑，不依赖 Qt）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable, Sequence

import pymupdf

from pdf_editor.core.document import PdfError, PdfPageRangeError


@dataclass
class CompressResult:
    """压缩结果。"""

    output_path: str
    before_size: int
    after_size: int
    page_count: int

    @property
    def saved_bytes(self) -> int:
        """节省的字节数。"""
        return max(0, self.before_size - self.after_size)

    @property
    def saved_percent(self) -> float:
        """压缩率（节省百分比，0~100）。"""
        if self.before_size <= 0:
            return 0.0
        return self.saved_bytes / self.before_size * 100.0


def unique_path(path: str) -> str:
    """若目标文件已存在，则在文件名后追加 ``(1)``、``(2)``… 直到不冲突。"""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    index = 1
    while True:
        candidate = f"{stem}({index}){ext}"
        if not os.path.exists(candidate):
            return candidate
        index += 1


def _safe_name(name: str) -> str:
    """清理文件名中的非法字符。"""
    invalid = '<>:"/\\|?*'
    cleaned = "".join("_" if ch in invalid or ord(ch) < 32 else ch for ch in (name or ""))
    return cleaned.strip().strip(".") or "document"


def export_pages_as_images(
    doc: pymupdf.Document,
    indices: Sequence[int],
    out_dir: str,
    *,
    fmt: str = "png",
    dpi: int = 150,
    prefix: str = "document",
    progress: Callable[[int, int], None] | None = None,
) -> list[str]:
    """把指定页面导出为 PNG/JPG 图片。

    Args:
        doc: 源文档（只读，不会修改）。
        indices: 要导出的 0 基页面序号。
        out_dir: 输出目录（不存在会自动创建）。
        fmt: ``png`` 或 ``jpg``。
        dpi: 分辨率（96 / 150 / 300 等）。
        prefix: 文件名前缀，最终形如 ``前缀_p001.png``。
        progress: 进度回调 ``(已完成, 总数)``。

    Returns:
        生成的文件路径列表。

    Raises:
        PdfError: 参数非法或没有任何页面被导出。
    """
    pages = [int(i) for i in indices if 0 <= int(i) < doc.page_count]
    if not pages:
        raise PdfError("请选择要导出的页面")
    extension = "jpg" if fmt.lower() in ("jpg", "jpeg") else "png"
    dpi_value = int(dpi)
    if dpi_value < 36 or dpi_value > 600:
        raise PdfError("DPI 需在 36 到 600 之间")
    os.makedirs(out_dir, exist_ok=True)
    base = _safe_name(prefix)
    zoom = dpi_value / 72.0
    matrix = pymupdf.Matrix(zoom, zoom)
    outputs: list[str] = []
    total = len(pages)

    for order, page_index in enumerate(pages, start=1):
        page = doc[page_index]
        pixmap = page.get_pixmap(matrix=matrix, alpha=False, annots=True)
        filename = f"{base}_p{page_index + 1:03d}.{extension}"
        target = unique_path(os.path.join(out_dir, filename))
        if extension == "jpg":
            pixmap.save(target, output="jpg", jpg_quality=92)
        else:
            pixmap.save(target, output="png")
        outputs.append(target)
        if progress is not None:
            progress(order, total)
    return outputs


def extract_pages(doc: pymupdf.Document, indices: Sequence[int], out_path: str) -> str:
    """把选中页另存为一份新的 PDF。

    Args:
        doc: 源文档（只读）。
        indices: 0 基页面序号，按给定顺序输出。
        out_path: 输出文件路径。

    Returns:
        实际写入的绝对路径。
    """
    pages = [int(i) for i in indices if 0 <= int(i) < doc.page_count]
    if not pages:
        raise PdfPageRangeError("请选择要提取的页面")
    target = os.path.abspath(out_path)
    if not target.lower().endswith(".pdf"):
        target += ".pdf"
    folder = os.path.dirname(target)
    if folder:
        os.makedirs(folder, exist_ok=True)
    new_doc = pymupdf.open()
    try:
        for page_index in pages:
            new_doc.insert_pdf(doc, from_page=page_index, to_page=page_index)
        try:
            new_doc.save(target, garbage=3, deflate=True)
        except Exception as exc:  # noqa: BLE001
            raise PdfError(f"写入文件失败：{exc}\n{target}") from exc
    finally:
        new_doc.close()
    return target


def split_document(
    doc: pymupdf.Document,
    groups: Sequence[Sequence[int]],
    out_dir: str,
    prefix: str = "document",
) -> list[str]:
    """按给定的页面分组拆分文档，每组输出为一个 PDF 文件。

    Args:
        doc: 源文档（只读）。
        groups: 页面分组，例如 ``[[0,1,2],[4]]``。
        out_dir: 输出目录。
        prefix: 文件名前缀，形如 ``前缀_part1.pdf``。

    Returns:
        生成的文件路径列表。
    """
    if not groups:
        raise PdfPageRangeError("没有可拆分的页面范围")
    os.makedirs(out_dir, exist_ok=True)
    base = _safe_name(prefix)
    outputs: list[str] = []
    for order, group in enumerate(groups, start=1):
        target = unique_path(os.path.join(out_dir, f"{base}_part{order}.pdf"))
        outputs.append(extract_pages(doc, group, target))
    return outputs


def split_every(
    doc: pymupdf.Document,
    pages_per_file: int,
    out_dir: str,
    prefix: str = "document",
) -> list[str]:
    """按“每 N 页一个文件”拆分文档。"""
    count = int(pages_per_file)
    if count < 1:
        raise PdfPageRangeError("每份文件的页数必须大于 0")
    total = doc.page_count
    if total <= 0:
        raise PdfPageRangeError("文档没有页面")
    groups = [list(range(start, min(start + count, total))) for start in range(0, total, count)]
    return split_document(doc, groups, out_dir, prefix)


def compress_document(
    doc: pymupdf.Document,
    out_path: str,
    *,
    subset_fonts: bool = True,
    source_size: int | None = None,
) -> CompressResult:
    """压缩文档并另存为新文件。

    使用 ``garbage=4`` 回收无用对象、``deflate`` 系列压缩流数据、
    ``clean=True`` 清理内容流，可选字体子集化。源文档不会被修改。

    Args:
        doc: 源文档（只读）。
        out_path: 输出文件路径。
        subset_fonts: 是否对嵌入字体做子集化（可显著减小含中文字体的文件）。
        source_size: 原始文件字节数；为 None 时按当前文档序列化大小估算。

    Returns:
        压缩结果（前后大小与压缩率）。

    Raises:
        PdfError: 写入失败。
    """
    target = os.path.abspath(out_path)
    if not target.lower().endswith(".pdf"):
        target += ".pdf"
    folder = os.path.dirname(target)
    if folder:
        os.makedirs(folder, exist_ok=True)

    before = int(source_size) if source_size and source_size > 0 else len(doc.tobytes(garbage=3, deflate=True))
    # 在副本上操作，避免影响当前打开的文档
    work = pymupdf.open("pdf", doc.tobytes(garbage=3, deflate=True, encryption=pymupdf.PDF_ENCRYPT_KEEP))
    try:
        if subset_fonts:
            try:
                work.subset_fonts()
            except Exception:  # noqa: BLE001 - 个别字体无法子集化时跳过，不影响整体压缩
                pass
        try:
            work.save(
                target,
                garbage=4,
                clean=True,
                deflate=True,
                deflate_images=True,
                deflate_fonts=True,
                use_objstms=1,
                encryption=pymupdf.PDF_ENCRYPT_KEEP,
            )
        except Exception as exc:  # noqa: BLE001
            raise PdfError(f"压缩保存失败：{exc}\n{target}") from exc
        after = os.path.getsize(target) if os.path.exists(target) else 0
        page_count = work.page_count
    finally:
        work.close()
    return CompressResult(output_path=target, before_size=before, after_size=after, page_count=page_count)
