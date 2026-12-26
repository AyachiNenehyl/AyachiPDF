"""核心层公共入口。

core 包内所有模块都不得 import PySide6 / Qt，保证可以无界面运行单元测试。
"""

from pdf_editor.core.document import (
    DocInfo,
    PdfDocument,
    PdfError,
    PdfOpenError,
    PdfPasswordError,
    PdfPasswordRequired,
    parse_page_ranges,
)

__all__ = [
    "DocInfo",
    "PdfDocument",
    "PdfError",
    "PdfOpenError",
    "PdfPasswordError",
    "PdfPasswordRequired",
    "parse_page_ranges",
]
