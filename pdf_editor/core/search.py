"""全文查找（纯逻辑，不依赖 Qt）。

在文档的所有页面中查找关键词，返回命中所在的页、矩形与上下文片段。
PyMuPDF 查找到的文本坐标位于页面显示坐标系（已含页内旋转），可直接用于高亮定位。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import pymupdf

MAX_HITS = 1000


@dataclass
class SearchHit:
    """一次命中的信息。"""

    page_index: int
    rect: tuple[float, float, float, float]
    snippet: str = ""

    def as_rect(self) -> pymupdf.Rect:
        """把矩形元组还原为 ``pymupdf.Rect``。"""
        return pymupdf.Rect(*self.rect)


def _page_hits(page: pymupdf.Page, term: str) -> list[pymupdf.Rect]:
    """在单页中查找关键词，返回命中矩形列表。

    部分中文字体导出的文本里空格会被编码为不换行空格（\\xa0），
    因此包含空格的词在首次查找失败时会用替换字符再查一次。
    """
    hits: list[pymupdf.Rect] = []
    variants = [term]
    if " " in term:
        variants.append(term.replace(" ", "\xa0"))
    for variant in variants:
        try:
            found = page.search_for(variant)
        except Exception:  # noqa: BLE001 - 损坏页面可能抛异常，忽略即可
            found = []
        if found:
            hits = [pymupdf.Rect(r) for r in found]
            break
    return hits


def _snippet(page: pymupdf.Page, rect: pymupdf.Rect, limit: int = 42) -> str:
    """取命中位置附近的文字作为摘要。"""
    try:
        box = pymupdf.Rect(rect.x0 - 30, rect.y0 - 2, rect.x1 + 180, rect.y1 + 2)
        text = page.get_textbox(box) or ""
    except Exception:  # noqa: BLE001
        text = ""
    flat = " ".join(text.split())
    if len(flat) > limit:
        flat = flat[: limit - 1] + "…"
    return flat


def search_document(doc: pymupdf.Document, term: str, max_hits: int = MAX_HITS) -> list[SearchHit]:
    """在整篇文档中查找关键词。

    Args:
        doc: PyMuPDF 文档。
        term: 关键词（为空时返回空列表）。
        max_hits: 命中上限。

    Returns:
        按阅读顺序（页序优先）排列的命中列表。
    """
    keyword = (term or "").strip()
    if not keyword:
        return []
    results: list[SearchHit] = []
    for page_index in range(doc.page_count):
        if len(results) >= max_hits:
            break
        try:
            page = doc[page_index]
        except Exception:  # noqa: BLE001
            continue
        for rect in _page_hits(page, keyword):
            rect = rect.normalize()
            results.append(
                SearchHit(
                    page_index=page_index,
                    rect=(float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)),
                    snippet=_snippet(page, rect),
                )
            )
            if len(results) >= max_hits:
                break
    return results


def hits_on_page(hits: Sequence[SearchHit], page_index: int) -> list[SearchHit]:
    """筛选某页上的所有命中。"""
    return [h for h in hits if h.page_index == page_index]
