"""编辑 PDF 原有文字（纯逻辑，不依赖 Qt）。

实现思路：
1. 用 ``page.get_text("rawdict")`` 取每一行文字、每个字符的精确外接框，以及
   字体名、字号、颜色、基线原点；
2. 点击命中某一行后，按字符外接框添加“无填充”的 redaction 注释——只删除文字
   本身，不填充白块、不删线条/图片/背景色；
3. 在原基线位置写入新文字：字体按原文自动匹配系统字体（可手动指定），字号、
   颜色默认沿用原文；过长时可按页面可用宽度自动缩小字号。

局限（与 WPS 等工具的“基础改字”一致）：
- 按行编辑，不做整篇重排：新文字超出原行时不会自动推动其它段落；
- 原 PDF 内嵌的字体通常被子集化，无法可靠复用，改字会用系统字体替换该行，
  字形可能略有差异；
- 扫描件（整页图片）没有可提取的文字，无法编辑。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Sequence

import pymupdf

from pdf_editor.core.annotations import (
    embed_unique_font,
    hex_to_rgb,
    resolve_font_file,
    rgb_to_hex,
    subset_document_fonts,
)
from pdf_editor.core import pdfres

# 字符矩形向内收缩量（pt）：避免误伤相邻行 / 相邻单元格，同时仍能覆盖原字形
_CHAR_SHRINK = 0.15
# 插入文字时页面右侧保留的安全边距（pt）
_RIGHT_MARGIN = 16.0
# 多行新文字的行距倍数
_LINE_HEIGHT_FACTOR = 1.3


@dataclass
class TextLineInfo:
    """一行可编辑文字的完整信息（用于点击命中与原地重写）。"""

    page_index: int
    block_no: int
    line_no: int
    text: str                              # 展示 / 编辑用文本（不间断空格已换成普通空格）
    bbox: tuple[float, float, float, float]
    origin: tuple[float, float]            # 基线起点（PDF pt）
    font: str                              # 原字体名
    size: float                            # 原字号（pt）
    color: str                             # 原颜色（#rrggbb）
    flags: int = 0                         # PyMuPDF span flags
    chars: list[tuple[float, float, float, float]] = field(default_factory=list)


@dataclass
class TextParagraphInfo:
    """一个自然段（由一个或多个文字行组成）的完整信息。

    字段与 :class:`TextLineInfo` 保持同名同义（取段落第一行的值），因此可以直接交给
    :func:`replace_text_line` 等按行编辑的函数做整段替换；``lines`` 保存段内各行
    （用于逐行无损重放 / 精确 redaction）。
    """

    page_index: int
    block_no: int
    line_no: int
    text: str                              # 段落文本（各行用 \n 连接）
    bbox: tuple[float, float, float, float]
    origin: tuple[float, float]            # 第一行基线起点（PDF pt）
    font: str
    size: float
    color: str
    flags: int = 0
    chars: list[tuple[float, float, float, float]] = field(default_factory=list)
    lines: list[TextLineInfo] = field(default_factory=list)


# ----------------------------------------------------------------------
# 文字提取与命中
# ----------------------------------------------------------------------
def _span_rgb(color_value: object) -> str:
    """把 PyMuPDF 的 span 颜色整数（0xRRGGBB）转为 ``#rrggbb``。"""
    try:
        value = int(color_value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "#000000"
    return f"#{value & 0xFFFFFF:06x}"


def extract_text_lines(page: pymupdf.Page, page_index: int = 0) -> list[TextLineInfo]:
    """提取页面中所有含可见文字的行（按文档顺序）。"""
    try:
        raw = page.get_text("rawdict")
    except Exception:  # noqa: BLE001 - 提取失败按“没有可编辑文字”处理
        return []
    lines: list[TextLineInfo] = []
    for block_no, block in enumerate(raw.get("blocks", [])):
        if block.get("type", 0) != 0:
            continue
        for line_no, line in enumerate(block.get("lines", [])):
            spans = line.get("spans") or []
            if not spans:
                continue
            text_parts: list[str] = []
            chars: list[tuple[float, float, float, float]] = []
            for span in spans:
                for char in span.get("chars") or []:
                    ch = str(char.get("c", ""))
                    text_parts.append(ch)
                    box = char.get("bbox")
                    if not box or len(box) < 4:
                        continue
                    x0, y0, x1, y1 = (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
                    if x1 - x0 > 0.2 and y1 - y0 > 0.2:
                        chars.append((x0, y0, x1, y1))
            raw_text = "".join(text_parts)
            if not raw_text.strip() or not chars:
                continue
            display_text = raw_text.replace("\u00a0", " ")
            first_span = spans[0]
            origin = first_span.get("origin") or (0.0, 0.0)
            bbox = line.get("bbox")
            if not bbox or len(bbox) < 4:
                xs0 = min(c[0] for c in chars)
                ys0 = min(c[1] for c in chars)
                xs1 = max(c[2] for c in chars)
                ys1 = max(c[3] for c in chars)
                bbox = (xs0, ys0, xs1, ys1)
            lines.append(
                TextLineInfo(
                    page_index=int(page_index),
                    block_no=block_no,
                    line_no=line_no,
                    text=display_text,
                    bbox=(float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])),
                    origin=(float(origin[0]), float(origin[1])),
                    font=str(first_span.get("font", "") or ""),
                    size=float(first_span.get("size", 0.0) or 0.0),
                    color=_span_rgb(first_span.get("color", 0)),
                    flags=int(first_span.get("flags", 0) or 0),
                    chars=chars,
                )
            )
    return lines


def line_at(
    page: pymupdf.Page,
    point: tuple[float, float] | Sequence[float],
    page_index: int = 0,
    padding: float = 2.0,
) -> TextLineInfo | None:
    """返回包含 / 贴近给定页面坐标点的文字行；没有时返回 None。

    多个行框重叠时优先“点完全落在框内”的行，其次选面积最小的行。
    """
    try:
        px, py = float(point[0]), float(point[1])
    except (TypeError, ValueError, IndexError):
        return None
    best: TextLineInfo | None = None
    best_score: tuple[int, float] | None = None
    for line in extract_text_lines(page, page_index):
        x0, y0, x1, y1 = line.bbox
        if not (x0 - padding <= px <= x1 + padding and y0 - padding <= py <= y1 + padding):
            continue
        inside = x0 <= px <= x1 and y0 <= py <= y1
        area = max(1.0, (x1 - x0) * (y1 - y0))
        score = (0 if inside else 1, area)
        if best_score is None or score < best_score:
            best, best_score = line, score
    return best


def _squash_text(text: object) -> str:
    """空白归一化（不换行空格视作空格、连续空白压成一个）用于文本比对。"""
    return " ".join(str(text or "").replace("\u00a0", " ").split())


def find_line_in(
    lines: Sequence[TextLineInfo],
    text: str,
    bbox: Sequence[float],
) -> TextLineInfo | None:
    """在已提取的文字行列表里按“文本 + 包围盒”定位匹配行（见 :func:`find_line`）。"""
    want = _squash_text(text)
    if not want:
        return None
    try:
        target = pymupdf.Rect(*[float(v) for v in tuple(bbox)[:4]]).normalize()
    except (TypeError, ValueError):
        return None
    best: TextLineInfo | None = None
    best_score = 0.0
    for line in lines:
        if _squash_text(line.text) != want:
            continue
        try:
            rect = pymupdf.Rect(*[float(v) for v in line.bbox[:4]]).normalize()
        except (TypeError, ValueError):
            continue
        inter = rect & target
        if inter.is_empty:
            continue
        score = float(inter.get_area()) / max(1.0, float(rect.get_area()))
        if score > best_score:
            best, best_score = line, score
    if best_score < 0.25:
        return None
    return best


def find_line(
    page: pymupdf.Page,
    text: str,
    bbox: Sequence[float],
    page_index: int = 0,
) -> TextLineInfo | None:
    """按“文本 + 包围盒”重新定位页面上的文字行（对象操作前后比对用）。

    Args:
        page: 目标页面。
        text: 该行文字（空白差异会被忽略）。
        bbox: 该行包围盒（未旋转页面坐标，用于在同文本多行时按重叠度挑最近的一行）。
        page_index: 页序号（写入返回的 :class:`TextLineInfo`）。

    Returns:
        匹配到的文字行；找不到（文字已变化 / 位置已被大幅移动）时返回 None。
    """
    return find_line_in(extract_text_lines(page, page_index), text, bbox)


# ----------------------------------------------------------------------
# 自然段合并（多行文字视为一个段落对象）
# ----------------------------------------------------------------------
# 行首编号 / 条目符号：下一行以这些开头时不并入上一行所在段落
_LIST_START_RE = re.compile(
    r"^\s*(?:\d+\s*[.、．)）]|[（(]\s*\d+\s*[)）]|[一二三四五六七八九十]+\s*[、.．]"
    r"|\[\d+\]|[①-⑳]|[a-zA-Z]\s*[.)）])\s*"
)
# 中文序号小标题（如“三、作业提交时间”）：本身独立成段，不与下一行合并
_HEADING_START_RE = re.compile(r"^\s*[一二三四五六七八九十]+\s*、")
# 仅含编号标记的行（如 “1. ”“2、”“（3）”）：与右侧同一基线的正文行属于同一段
_MARKER_ONLY_RE = re.compile(r"^\s*(?:\d+|[一二三四五六七八九十]+)\s*[.、．)）]\s*$|^\s*[（(]\s*\d+\s*[)）]\s*$")


def _norm_font_key(name: object) -> str:
    """字体名归一化（去子集前缀、只保留字母数字小写），用于判断两行是否同一字体。"""
    text = str(name or "").strip()
    if len(text) > 7 and text[6] == "+":
        text = text[7:]
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _can_merge_lines(prev: TextLineInfo, nxt: TextLineInfo) -> bool:
    """判断同一 block 内相邻两行是否应合并为同一个自然段。"""
    if prev is None or nxt is None:
        return False
    if prev.block_no != nxt.block_no:
        return False
    if not str(prev.text or "").strip() or not str(nxt.text or "").strip():
        return False
    size = max(float(prev.size or 0.0), float(nxt.size or 0.0), 1.0)
    if abs(float(prev.size or 0.0) - float(nxt.size or 0.0)) > max(0.8, 0.12 * size):
        return False
    # 注：不要求字体名 / 粗体完全一致——不少文档的段落首行（含编号 / 强调）用粗体、
    # 续行为常规体；是否同段由字号、行距与对齐几何关系判断
    if _HEADING_START_RE.match(str(prev.text or "")):
        return False
    px0, py0, px1, py1 = (float(v) for v in prev.bbox[:4])
    nx0, ny0, nx1, ny1 = (float(v) for v in nxt.bbox[:4])
    # 下一行必须在下方（排除同一基线的并排分栏）
    try:
        baseline_delta = float(nxt.origin[1]) - float(prev.origin[1])
    except Exception:  # noqa: BLE001
        baseline_delta = ny0 - py0
    if _MARKER_ONLY_RE.match(str(prev.text or "")):
        # 独立的编号标记（如 “1. ”）与同一基线的正文行合并为一段
        if abs(baseline_delta) <= size * 0.4 and -size * 0.5 <= (nx0 - px1) <= size * 3.0:
            return True
        return False
    if baseline_delta < size * 0.7:
        return False
    gap = ny0 - py1
    if gap > max(size * 1.15, 10.5) or gap < -size * 0.6:
        return False
    # 下一行左边界明显右移 → 新段落的首行缩进；明显左移 → 另一栏 / 另一段
    if nx0 > px0 + max(0.6 * size, 3.0):
        return False
    if nx0 < px0 - size * 1.5:
        return False
    # 下一行以编号 / 条目符号开头 → 新段落
    if _LIST_START_RE.match(str(nxt.text or "")):
        return False
    # 上一行明显比下一行短（没排到右侧）→ 上一段已结束；上一行排满 / 接近右侧 → 续行
    if px1 < nx1 - max(2.5 * size, 12.0):
        return False
    return True


def paragraphs_from_lines(lines: Sequence[TextLineInfo]) -> list[TextParagraphInfo]:
    """把已提取的文字行按自然段合并规则归并成段落列表。"""
    paragraphs: list[TextParagraphInfo] = []
    group: list[TextLineInfo] = []

    def flush() -> None:
        if not group:
            return
        first = group[0]
        text_parts = [str(group[0].text or "")]
        for index in range(1, len(group)):
            item, prev_item = group[index], group[index - 1]
            try:
                same_line = abs(float(item.origin[1]) - float(prev_item.origin[1])) < 0.5 * max(1.0, float(item.size or 0.0))
            except Exception:  # noqa: BLE001
                same_line = False
            text_parts.append((("" if same_line else "\n")) + str(item.text or ""))
        text = "".join(text_parts)
        bbox = (
            min(float(item.bbox[0]) for item in group),
            min(float(item.bbox[1]) for item in group),
            max(float(item.bbox[2]) for item in group),
            max(float(item.bbox[3]) for item in group),
        )
        chars: list[tuple[float, float, float, float]] = []
        for item in group:
            chars.extend(item.chars or [])
        paragraphs.append(
            TextParagraphInfo(
                page_index=first.page_index,
                block_no=first.block_no,
                line_no=first.line_no,
                text=text,
                bbox=bbox,
                origin=first.origin,
                font=first.font,
                size=first.size,
                color=first.color,
                flags=first.flags,
                chars=chars,
                lines=list(group),
            )
        )
        group.clear()

    for line in lines:
        if group and _can_merge_lines(group[-1], line):
            group.append(line)
        else:
            flush()
            group.append(line)
    flush()
    return paragraphs


def extract_text_paragraphs(page: pymupdf.Page, page_index: int = 0) -> list[TextParagraphInfo]:
    """提取页面中所有含可见文字的自然段（按文档顺序）。"""
    return paragraphs_from_lines(extract_text_lines(page, page_index))


def paragraph_at(
    page: pymupdf.Page,
    point: tuple[float, float] | Sequence[float],
    page_index: int = 0,
    padding: float = 2.0,
) -> TextParagraphInfo | None:
    """返回包含 / 贴近给定页面坐标点的自然段；没有时返回 None。"""
    try:
        px, py = float(point[0]), float(point[1])
    except (TypeError, ValueError, IndexError):
        return None
    best: TextParagraphInfo | None = None
    best_score: tuple[int, float] | None = None
    for para in extract_text_paragraphs(page, page_index):
        x0, y0, x1, y1 = para.bbox
        if not (x0 - padding <= px <= x1 + padding and y0 - padding <= py <= y1 + padding):
            continue
        inside = x0 <= px <= x1 and y0 <= py <= y1
        area = max(1.0, (x1 - x0) * (y1 - y0))
        score = (0 if inside else 1, area)
        if best_score is None or score < best_score:
            best, best_score = para, score
    return best


def find_paragraph_in(
    paragraphs: Sequence[TextParagraphInfo],
    text: str,
    bbox: Sequence[float],
) -> TextParagraphInfo | None:
    """在已提取的段落列表里按“文本 + 包围盒”定位匹配段落。"""
    want = _squash_text(text)
    if not want:
        return None
    try:
        target = pymupdf.Rect(*[float(v) for v in tuple(bbox)[:4]]).normalize()
    except (TypeError, ValueError):
        return None
    best: TextParagraphInfo | None = None
    best_score = 0.0
    for para in paragraphs:
        if _squash_text(para.text) != want:
            continue
        try:
            rect = pymupdf.Rect(*[float(v) for v in para.bbox[:4]]).normalize()
        except (TypeError, ValueError):
            continue
        inter = rect & target
        if inter.is_empty:
            continue
        score = float(inter.get_area()) / max(1.0, float(rect.get_area()))
        if score > best_score:
            best, best_score = para, score
    if best_score < 0.25:
        return None
    return best


def find_paragraph(
    page: pymupdf.Page,
    text: str,
    bbox: Sequence[float],
    page_index: int = 0,
) -> TextParagraphInfo | None:
    """按“文本 + 包围盒”重新定位页面上的自然段（找不到返回 None）。"""
    return find_paragraph_in(extract_text_paragraphs(page, page_index), text, bbox)


# ----------------------------------------------------------------------
# 字体匹配
# ----------------------------------------------------------------------
def _has_cjk(text: str) -> bool:
    """文本中是否包含中日韩等宽字符。"""
    for ch in text:
        code = ord(ch)
        if (
            0x2E80 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
            or 0xFF00 <= code <= 0xFFEF
            or 0x3000 <= code <= 0x303F
        ):
            return True
    return False


def _auto_cjk_label(font_name: str, bold: bool, flags: int) -> str:
    """按原字体名 / 粗体 / 衬线标记挑选最接近的系统中文字体标签。"""
    name = (font_name or "").lower()
    if "kai" in name or "楷" in name:
        return "楷体"
    if "fang" in name or "仿" in name:
        return "仿宋"
    if "hei" in name or "黑" in name:
        if "yahei" in name or "msyh" in name or "雅黑" in name:
            return "微软雅黑 粗体" if bold else "微软雅黑"
        return "黑体"
    if "yahei" in name or "msyh" in name or "雅黑" in name:
        return "微软雅黑 粗体" if bold else "微软雅黑"
    if "song" in name or "sun" in name or "宋" in name or bool(flags & 4) or "serif" in name:
        return "宋体"
    return "微软雅黑 粗体" if bold else "微软雅黑"


def suggest_font_label(font_name: str, flags: int, text: str = "") -> str:
    """为原文推荐一个 :data:`FONT_CHOICES` 字体标签（用于对话框展示与自动改字）。"""
    name = (font_name or "").lower()
    bold = bool(flags & 16) or any(k in name for k in ("bold", "black", "heavy", "semibold"))
    if _has_cjk(text):
        label = _auto_cjk_label(font_name, bold, flags)
    else:
        # 纯拉丁文字：仍返回一个带中文名的系统字体标签（用于展示默认值）
        if "kai" in name:
            label = "楷体"
        elif "song" in name or "sun" in name or bool(flags & 4) or "serif" in name:
            label = "宋体"
        elif "hei" in name:
            label = "黑体"
        else:
            label = "微软雅黑 粗体" if bold else "微软雅黑"
    if resolve_font_file(label) is None:
        return "微软雅黑"
    return label


def _resolve_insert_font(
    line: TextLineInfo,
    text: str,
    font_label: str | None,
) -> tuple[str, str | None]:
    """决定插入文字使用的 ``(fontname, fontfile)``。

    - 指定了 ``font_label``：优先使用该标签对应的系统字体文件；
    - 未指定（自动）：中文按原字体风格匹配系统中文字体；纯拉丁文尽量用
      PDF 内置的 Helvetica / Times / Courier 系列，保持与原文字接近的观感。
    """
    if font_label:
        fontfile = resolve_font_file(font_label)
        if fontfile:
            stem = "".join(ch for ch in os.path.splitext(os.path.basename(fontfile))[0].lower() if ch.isalnum())
            return f"Fe{stem}", fontfile
    name = (line.font or "").lower()
    bold = bool(line.flags & 16) or any(k in name for k in ("bold", "black", "heavy", "semibold"))
    # DOCX 转出的 PDF 常用“等线 / DengXian”：按原字体名直接用系统等线字体文件，
    # 避免无法无损重放时退回到更粗的微软雅黑（拖动后文字明显变粗）。
    if "dengxian" in name or "等线" in (line.font or ""):
        for filename in (("Dengb.ttf", "Deng.ttf") if bold else ("Deng.ttf", "Dengb.ttf")):
            path = resolve_font_file(filename)
            if path:
                stem = "".join(
                    ch for ch in os.path.splitext(os.path.basename(path))[0].lower() if ch.isalnum()
                )
                return f"Fe{stem}", path
    if _has_cjk(text):
        label = _auto_cjk_label(line.font, bold, line.flags)
        fontfile = resolve_font_file(label)
        if fontfile:
            stem = "".join(ch for ch in os.path.splitext(os.path.basename(fontfile))[0].lower() if ch.isalnum())
            return f"Fe{stem}", fontfile
        return "china-s", None
    mono = bool(line.flags & 8) or any(k in name for k in ("courier", "mono", "consol"))
    serif = bool(line.flags & 4) or any(k in name for k in ("times", "serif", "roman", "georgia"))
    if mono:
        return ("cobo" if bold else "cour"), None
    if serif:
        return ("tibo" if bold else "tiro"), None
    return ("hebo" if bold else "helv"), None


def _measure_width(text: str, fontsize: float, fontname: str, fontfile: str | None) -> float:
    """测量一段（可多行）文字在指定字号下的最大行宽（pt）。"""
    lines = text.split("\n") or [""]
    try:
        font = pymupdf.Font(fontfile=fontfile) if fontfile else pymupdf.Font(fontname=fontname)
        return max(float(font.text_length(ln, fontsize=fontsize)) for ln in lines)
    except Exception:  # noqa: BLE001 - 字体对象不可用时退回估算
        def estimate(ln: str) -> float:
            total = 0.0
            for ch in ln:
                total += 1.0 if ord(ch) >= 0x2E80 else 0.55
            return total * fontsize
        return max(estimate(ln) for ln in lines)


# ----------------------------------------------------------------------
# 原行替换
# ----------------------------------------------------------------------
def _line_chars(line: TextLineInfo) -> list[tuple[float, float, float, float]]:
    """取该行的字符矩形列表（退化时退回整行包围盒）。"""
    chars = [c for c in (line.chars or []) if c[2] - c[0] > 0.2 and c[3] - c[1] > 0.2]
    if chars:
        return chars
    x0, y0, x1, y1 = line.bbox
    if x1 - x0 <= 0.2 or y1 - y0 <= 0.2:
        return []
    return [(x0, y0, x1, y1)]


def _redact_line(page: pymupdf.Page, line: TextLineInfo) -> bool:
    """删除原文字行的字形（字符级无填充 redaction，保留线条 / 图片 / 底色）。

    处理前后会把页面里带对象标记的 overlay 内容流暂时摘下再挂回（并补回 redaction
    重建资源时丢掉的字体 / 图片条目），避免 ``apply_redactions()`` 合并内容流时丢掉
    overlay 的 ``% AYAPDF-OBJ`` 标记、或让 overlay 引用不到自己的字体。
    """
    chars = _line_chars(line)
    if not chars:
        return False
    doc = page.parent
    # 注意：protect_marked_streams 的失败（摘流 / 挂回失败）直接向上抛，由调用方
    # 事务回滚；只有 redaction 本身异常才在这里返回 False
    with pdfres.protect_marked_streams(doc, page):
        try:
            for x0, y0, x1, y1 in chars:
                rect = pymupdf.Rect(x0 + _CHAR_SHRINK, y0 + _CHAR_SHRINK,
                                    x1 - _CHAR_SHRINK, y1 - _CHAR_SHRINK)
                if rect.width <= 0.15 or rect.height <= 0.15:
                    rect = pymupdf.Rect(x0, y0, x1, y1)
                page.add_redact_annot(rect, fill=False)
            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_NONE,
                graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                text=pymupdf.PDF_REDACT_TEXT_REMOVE,
            )
        except Exception:  # noqa: BLE001 - 文档异常时由调用方统一提示
            return False
    return True


def _line_redact_rects(
    line: TextLineInfo, all_lines: Sequence[TextLineInfo]
) -> list[pymupdf.Rect]:
    """单个文字行的 redaction 矩形。

    该行包围盒与页面上任何其它文字行都不相交时直接用整行 bbox（一次 redaction
    只需 1 个注释，整页批量删除从 ~0.2s 降到 ~0.007s）；否则退回逐字符收缩矩形，
    避免误删贴得很近的相邻行文字。
    """
    chars = _line_chars(line)
    if not chars:
        return []
    try:
        box = pymupdf.Rect(*[float(v) for v in line.bbox[:4]]).normalize()
    except (TypeError, ValueError):
        box = pymupdf.Rect()
    isolate = bool(box.width > 0.2 and box.height > 0.2)
    if isolate:
        for other in all_lines:
            if other is line or other is None:
                continue
            try:
                other_box = pymupdf.Rect(*[float(v) for v in other.bbox[:4]]).normalize()
            except (TypeError, ValueError):
                continue
            if box.intersects(other_box):
                isolate = False
                break
    if isolate:
        return [box]
    rects: list[pymupdf.Rect] = []
    for x0, y0, x1, y1 in chars:
        rect = pymupdf.Rect(x0 + _CHAR_SHRINK, y0 + _CHAR_SHRINK,
                            x1 - _CHAR_SHRINK, y1 - _CHAR_SHRINK)
        if rect.width <= 0.15 or rect.height <= 0.15:
            rect = pymupdf.Rect(x0, y0, x1, y1)
        rects.append(rect)
    return rects


def redact_text_lines(
    page: pymupdf.Page,
    lines: Sequence[TextLineInfo],
    all_lines: Sequence[TextLineInfo] | None = None,
) -> bool:
    """在一次 redaction 里批量删除多行原文字（只删文字，保留图形 / 图片 / 底色）。

    Args:
        page: 目标页面。
        lines: 待删除的文字行（来自 :func:`extract_text_lines`）。
        all_lines: 页面上全部文字行（用于判断行框是否与邻行重叠；None 时自动提取）。

    Returns:
        是否执行成功；protect_marked_streams 的致命失败会抛出异常由调用方回滚。
    """
    if page is None:
        return False
    targets = [ln for ln in lines if ln is not None and _line_chars(ln)]
    if not targets:
        return False
    if all_lines is None:
        all_lines = extract_text_lines(page, targets[0].page_index)
    rects: list[pymupdf.Rect] = []
    for line in targets:
        rects.extend(_line_redact_rects(line, all_lines))
    if not rects:
        return False
    doc = page.parent
    with pdfres.protect_marked_streams(doc, page):
        try:
            for rect in rects:
                page.add_redact_annot(rect, fill=False)
            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_NONE,
                graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                text=pymupdf.PDF_REDACT_TEXT_REMOVE,
            )
        except Exception:  # noqa: BLE001 - 文档异常时由调用方统一提示 / 回滚
            return False
    return True


def _draw_text(
    page: pymupdf.Page,
    text: str,
    origin_x: float,
    origin_y: float,
    *,
    line: TextLineInfo,
    font_label: str | None,
    size: float,
    rgb: tuple[float, float, float],
    fit_width: bool,
    fontname: str | None = None,
    line_step: float | None = None,
) -> tuple[bool, list[int]]:
    """在给定基线位置写入文字（自动选字体；每次写入都嵌入全新字体资源）。

    Args:
        page: 目标页面。
        text: 待写入文字（可含换行）。
        origin_x / origin_y: 第一行基线起点（未旋转页面坐标）。
        line: 原文字行（提供原字体名 / 字号等信息用于自动匹配字体）。
        font_label: 指定字体标签；None 表示按原文字体自动匹配。
        size: 字号（pt）。
        rgb: 颜色三元组（0~1）。
        fit_width: 文字超出页面可用宽度时是否自动缩小字号。
        fontname: 直接使用页面已有字体资源名（如可安全复用的内置字体），不嵌入新字体。

    Returns:
        ``(是否写入成功, 新增的内容流 xref 列表)``。
    """
    fontfile: str | None = None
    if fontname:
        resolved = fontname
    else:
        resolved, fontfile = _resolve_insert_font(line, text, font_label)
    if fontfile:
        # 关键：必须嵌入「全新」字体资源。文档里做过一次 subset_fonts() 之后，
        # 再嵌入同一字体文件会被 MuPDF 去重复用到已被裁剪成子集的旧字体对象上，
        # 新字形不在子集里 → 方框 / 不可见（详见 annotations.embed_unique_font）。
        unique = embed_unique_font(page, fontfile=fontfile, prefix="Fe")
        if not unique:
            return False, []
        resolved = unique
    fontname = resolved
    if fit_width:
        available = float(page.rect.width) - origin_x - _RIGHT_MARGIN
        if available > 12.0:
            measured = _measure_width(text, size, fontname, fontfile)
            if measured > available:
                size = max(4.0, size * available / measured)
    step = float(line_step) if line_step and line_step > 0 else size * _LINE_HEIGHT_FACTOR
    try:
        before = {int(x) for x in page.get_contents()}
    except Exception:  # noqa: BLE001 - 读不到内容流时按空集合处理（不影响写入）
        before = set()
    try:
        for index, row_text in enumerate(text.split("\n")):
            if not row_text.strip():
                continue
            point = pymupdf.Point(origin_x, origin_y + index * step)
            page.insert_text(point, row_text, fontname=fontname,
                             fontsize=size, color=rgb, overlay=True)
    except Exception:  # noqa: BLE001 - 插入失败时尽量回滚由上层 edit() 异常处理
        return False, []
    try:
        added = [int(x) for x in page.get_contents() if int(x) not in before]
    except Exception:  # noqa: BLE001
        added = []
    return True, added


def replace_text_line(
    page: pymupdf.Page,
    line: TextLineInfo,
    new_text: str,
    *,
    font_label: str | None = None,
    fontsize: float | None = None,
    color: Sequence[float] | str | None = None,
    fit_width: bool = True,
) -> bool:
    """把原文字行替换为 ``new_text``（原地：基线位置不变）。

    Args:
        page: 目标页面（与 ``line`` 来自同一页、同一版本的文档）。
        line: :func:`line_at` / :func:`extract_text_lines` 返回的行信息。
        new_text: 新文字；可为多行（用 ``\\n`` 分隔）；为空 / 全空白表示删除该行文字。
        font_label: ``None`` 表示按原文字体自动匹配；否则为 :data:`FONT_CHOICES` 标签。
        fontsize: ``None`` 表示沿用原字号；否则使用指定字号（pt）。
        color: ``None`` 表示沿用原颜色；可传 ``(r, g, b)``（0~1）或 ``"#RRGGBB"``。
        fit_width: 文字超出页面可用宽度时是否自动缩小字号。

    Returns:
        是否执行成功。
    """
    if page is None:
        return False
    if not _line_chars(line):
        return False

    # 1) 删除原文字：字符级无填充 redaction（只删文字，保留线条、图片与底色）
    if not _redact_line(page, line):
        return False

    text = (new_text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return True

    # 2) 在原基线位置写入新文字
    size = float(fontsize) if fontsize and fontsize > 0 else float(line.size or 12.0)
    size = max(4.0, min(300.0, size))
    rgb = _normalize_color(color, line.color)
    origin_x, origin_y = float(line.origin[0]), float(line.origin[1])
    if origin_x <= 0 and origin_y <= 0:
        origin_x, origin_y = float(line.bbox[0]), float(line.bbox[3]) - max(1.0, size * 0.2)
    # 段落对象：多行新文字的行距沿用原段落的实际行距（单行对象用默认倍数）
    step: float | None = None
    source_lines = getattr(line, "lines", None) or []
    if len(source_lines) >= 2:
        deltas = []
        for index in range(1, len(source_lines)):
            try:
                delta = float(source_lines[index].origin[1]) - float(source_lines[index - 1].origin[1])
            except Exception:  # noqa: BLE001
                continue
            if delta > 0:
                deltas.append(delta)
        if deltas:
            deltas.sort()
            step = deltas[len(deltas) // 2] * (size / max(1.0, float(line.size or size)))
    ok, _added = _draw_text(
        page, text, origin_x, origin_y,
        line=line, font_label=(font_label or "").strip() or None,
        size=size, rgb=rgb, fit_width=fit_width, line_step=step,
    )
    if not ok:
        return False
    # 3) 嵌入字体子集化，避免只改一行就让 PDF 体积暴涨
    subset_document_fonts(page.parent)
    return True


def move_text_line(
    page: pymupdf.Page,
    line: TextLineInfo,
    dx: float,
    dy: float,
    *,
    font_label: str | None = None,
) -> list[int]:
    """把原有文字行整体搬到新位置：删掉原位置的文字，在新位置按原样貌重写。

    用于“选择工具”拖动原有文字行。基线位置平移 ``(dx, dy)``（未旋转页面坐标），
    字号、颜色沿用原文；字体按原字体自动匹配（可用 ``font_label`` 指定）。

    Args:
        page: 目标页面。
        line: 原文字行信息。
        dx / dy: 位移（未旋转页面坐标，pt；向右 / 向下为正）。
        font_label: 指定字体标签；None 表示按原文字体自动匹配。

    Returns:
        新写入文字所创建的内容流 xref 列表；失败返回空列表
        （失败时原文字可能已被删除，由调用方回滚）。
    """
    if page is None or not _line_chars(line):
        return []
    text = (line.text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return []
    if not _redact_line(page, line):
        return []
    added = draw_text_line(page, line, dx, dy, font_label=font_label)
    if not added:
        return []
    subset_document_fonts(page.parent)
    return added


# ----------------------------------------------------------------------
# 原有文字行：字体资源匹配 / 无损字形重放 / 批量删除与重写
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class ReplayStroke:
    """一条可按原字形逐坐标重放的原有文字行。"""

    data: bytes                    # 内容流字节（不含对象标记；已含调用方给的偏移）
    resources: tuple[str, ...]     # 需要的页面字体资源名（redaction 后需补回）


# 把 texttrace 字符原点归入文字行包围盒时的容差（pt）
_REPLAY_PAD = 0.6


def _norm_font_name(name: object) -> str:
    """字体名归一化：去掉 PDF 子集前缀（``ABCDEF+``）并只保留字母数字小写。"""
    text = str(name or "").strip()
    if len(text) > 7 and text[6] == "+":
        text = text[7:]
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _font_entries(page: pymupdf.Page) -> list[tuple]:
    """页面字体资源条目（``page.get_fonts(full=True)`` 的容错包装）。"""
    try:
        return [tuple(entry) for entry in page.get_fonts(full=True)]
    except Exception:  # noqa: BLE001
        return []


def match_font_resource(
    page: pymupdf.Page,
    line: TextLineInfo,
    entries: Sequence[tuple] | None = None,
) -> tuple[str, str] | None:
    """把文字行匹配到页面现有字体资源：返回 ``(资源名, 扩展名)``；无法唯一匹配返回 None。

    字体名比较忽略 PDF 子集前缀与大小写 / 空白差异；页面内存在多个同名资源时视为
    无法确定（调用方应退回全新字体重写，避免引用到字形不全的子集）。

    Args:
        page: 页面。
        line: 文字行（用 ``line.font`` 匹配）。
        entries: 预取的 ``get_fonts(full=True)`` 结果（批量时避免重复解析）。
    """
    if page is None or line is None:
        return None
    want = _norm_font_name(line.font)
    if not want:
        return None
    if entries is None:
        entries = _font_entries(page)
    found: list[tuple[str, str]] = []
    for entry in entries:
        try:
            basefont = entry[3]
            ext = str(entry[1] or "")
            resource = str(entry[4] or "")
        except Exception:  # noqa: BLE001
            continue
        if not resource or _norm_font_name(basefont) != want:
            continue
        if any(name == resource for name, _ext in found):
            continue
        found.append((resource, ext))
    if len(found) != 1:
        return None
    return found[0]


def _trace_style_supported(span: dict) -> bool:
    """texttrace 片段是否满足“可原样重放”的样式条件（水平、填充、不透明、DeviceRGB）。"""
    try:
        direction = span.get("dir")
        if direction is None:
            return False
        if abs(float(direction[0]) - 1.0) > 1e-6 or abs(float(direction[1])) > 1e-6:
            return False
        if int(span.get("wmode", 0) or 0) != 0:
            return False
        if int(span.get("type", 0) or 0) != 0:
            return False
        if abs(float(span.get("opacity", 1.0)) - 1.0) > 1e-6:
            return False
        if int(span.get("colorspace", 3) or 3) != 3:
            return False
    except Exception:  # noqa: BLE001
        return False
    return True


def replay_text_lines(
    page: pymupdf.Page,
    lines: Sequence[TextLineInfo],
    offsets: Sequence[tuple[float, float]] | None = None,
) -> list[ReplayStroke | None]:
    """为每条原有文字行构造“原字形原坐标”的重放流；无法保证无损时该项返回 None。

    做法：从 ``page.get_texttrace()`` 取每个字符的原始字形 id 与基线原点——对
    Identity-H 的 Type0 字体，内容流里 ``Tj`` 的 2 字节大端编码就是字形 id——再按
    逐字符 ``Tm`` + ``Tj`` 写出新内容流。重放结果与原渲染**逐像素一致**，且不需要
    重新嵌入字体（只复用页面原有字体资源，redaction 后由调用方补回资源条目），
    整页 28 行批量转换耗时从秒级降到毫秒级。

    以下情况该项返回 None，由调用方退回“系统字体重写”路径：内置 / 未嵌入字体、
    非 Identity-H 编码、非水平 / 非填充 / 半透明 / 非 DeviceRGB 的文字、或字符与
    原文字提取结果对不上（例如排版含连字 / 组合字符）。

    Args:
        page: 页面。
        lines: 原文字行。
        offsets: 与 ``lines`` 等长的位移（未旋转页面坐标，pt；None 表示都在原位）。

    Returns:
        与 ``lines`` 等长的列表；可重放项为 :class:`ReplayStroke`。
    """
    result: list[ReplayStroke | None] = [None for _ in lines]
    if page is None or not lines:
        return result
    if offsets is None or len(offsets) != len(lines):
        offsets = [(0.0, 0.0) for _ in lines]
    try:
        mb = page.mediabox
        crop = page.cropbox
        # 只在标准未裁剪页面（MediaBox 原点 (0,0)、CropBox 未偏移）上重放：
        # rawdict / texttrace 的 base 坐标与内容流用户空间只差 y 轴翻转
        if abs(float(mb.x0)) > 1e-6 or abs(float(mb.y0)) > 1e-6:
            return result
        if (abs(float(crop.x0) - float(mb.x0)) > 1e-6
                or abs(float(crop.y0) - float(mb.y0)) > 1e-6
                or abs(float(crop.x1) - float(mb.x1)) > 1e-6
                or abs(float(crop.y1) - float(mb.y1)) > 1e-6):
            return result
    except Exception:  # noqa: BLE001
        return result
    entries = _font_entries(page)
    by_norm: dict[str, list[tuple[str, str]]] = {}
    for entry in entries:
        try:
            basefont, ext, resource = entry[3], str(entry[1] or ""), str(entry[4] or "")
        except Exception:  # noqa: BLE001
            continue
        if not resource or not ext:
            continue
        by_norm.setdefault(_norm_font_name(basefont), []).append((resource, ext))

    def _identity_h_resource(font_name: object) -> str:
        """返回可重放字体的 Identity-H Type0 资源名；不满足条件返回空字符串。

        同名 BaseFont 可能同时存在多个资源（如 DOCX 转出的 PDF 里同一等线粗体既有
        中文用的 ``Type0 / Identity-H`` 资源，又有拉丁字符用的 ``TrueType`` 资源）。
        此时不能因为“同名资源多于一个”就放弃：只在该字体的候选资源中筛选
        ``Type0 / Identity-H`` 的那一个，唯一匹配即可无损重放。
        """
        candidates = by_norm.get(_norm_font_name(font_name), [])
        if not candidates:
            return ""
        matched: list[str] = []
        for resource, ext in candidates:
            if ext in ("n/a", ""):
                continue  # 内置 / 未嵌入字体：调用方走“复用资源名 + insert_text”路径
            for entry in entries:
                try:
                    if (str(entry[4]) == resource and str(entry[2]) == "Type0"
                            and str(entry[5]) == "Identity-H"):
                        matched.append(resource)
                        break
                except Exception:  # noqa: BLE001
                    continue
        if len(matched) != 1:
            return ""
        return matched[0]

    try:
        traces = list(page.get_texttrace())
    except Exception:  # noqa: BLE001
        return result
    chars: list[dict] = []
    for span in traces:
        if not isinstance(span, dict):
            continue
        resource = ""
        ok = _trace_style_supported(span)
        if ok:
            resource = _identity_h_resource(span.get("font"))
            ok = bool(resource)
        try:
            size = float(span.get("size", 0.0))
            color = tuple(float(v) for v in (span.get("color") or (0.0, 0.0, 0.0)))[:3]
        except Exception:  # noqa: BLE001
            ok = False
            size = 0.0
            color = (0.0, 0.0, 0.0)
        for item in span.get("chars") or []:
            try:
                ucs = int(item[0])
                gid = int(item[1])
                origin = item[2]
                ox, oy = float(origin[0]), float(origin[1])
            except Exception:  # noqa: BLE001
                continue
            chars.append({
                "ucs": ucs, "gid": gid, "ox": ox, "oy": oy,
                "size": size, "color": color,
                "resource": resource if ok else "", "ok": bool(ok),
            })
    if not chars:
        return result
    height = float(mb.height)
    for index, line in enumerate(lines):
        if line is None:
            continue
        try:
            box = pymupdf.Rect(*[float(v) for v in line.bbox[:4]]).normalize()
        except (TypeError, ValueError):
            continue
        mine = [
            c for c in chars
            if (box.x0 - _REPLAY_PAD <= c["ox"] <= box.x1 + _REPLAY_PAD
                and box.y0 - _REPLAY_PAD <= c["oy"] <= box.y1 + _REPLAY_PAD)
        ]
        if not mine:
            continue
        # 包围盒边缘可能蹭到上下邻行的字符（例如行箱覆盖到下一行的上伸部），
        # 优先只保留与行基线同一水平基线的字符；但同一显示行也可能混排多个基线
        # （如表格相邻列），因此若基线组匹配不完整，再按横坐标顺序尝试整行。
        try:
            origin_y = float(line.origin[1])
        except Exception:  # noqa: BLE001
            origin_y = None
        # PDF 文本提取会按字距“推断”空格（如 ``5 个`` / ``标准分类``），而实际绘制
        # 可能没有空格字形或在字间有额外空格字形；重放用的是实际字形与坐标，因此
        # 比对时忽略全部空白字符。另外行框边缘可能贴到相邻字符（表格列），按本行
        # 非空白文本逐字匹配，匹配完成后多出的字符舍去。
        want_compact = "".join(str(line.text or "").split())

        def _pick_chars(candidates: list[dict]) -> list[dict] | None:
            picked: list[dict] = []
            matched = 0
            for c in candidates:
                ch = chr(c["ucs"]) if 0 < c["ucs"] < 0x110000 else ""
                if c["ok"] and ch and not ch.isspace():
                    if matched >= len(want_compact) or ch != want_compact[matched]:
                        break
                    matched += 1
                picked.append(c)
            return picked if matched == len(want_compact) else None

        baseline = (
            [c for c in mine if abs(c["oy"] - origin_y) <= 1.0]
            if origin_y is not None else []
        )
        selected = None
        if baseline:
            baseline.sort(key=lambda c: (round(c["oy"], 1), c["ox"]))
            selected = _pick_chars(baseline)
        if selected is None:
            # 多个基线混排（相邻单元格 / 上下标）：按横向阅读顺序逐字匹配，
            # 各字符仍用自己原始基线坐标重放，位置与字号保持原样。
            by_x = sorted(mine, key=lambda c: (c["ox"], c["oy"]))
            selected = _pick_chars(by_x)
        if selected is None:
            continue
        mine = selected
        # 不支持重放的字符只允许是不可见空白（常见：行尾空格由 SimSun / Arial 等
        # 另一种字体绘制）；非空白字符无法无损重放时仍退回通用重写。
        if any(
            not c["ok"]
            for c in mine
            if not (0 < c["ucs"] < 0x110000 and chr(c["ucs"]).isspace())
        ):
            continue
        dx, dy = offsets[index]
        parts: list[bytes] = [b"q\nBT\n"]
        cur_font = ""
        cur_size = 0.0
        cur_color: tuple[float, float, float] | None = None
        valid = True
        for c in mine:
            if not c["ok"]:
                continue  # 已放行的空白字符：不输出字形
            rgb = tuple(c["color"])[:3]
            r, g, b = (float(rgb[0]), float(rgb[1]), float(rgb[2]))
            if c["resource"] != cur_font or abs(c["size"] - cur_size) > 1e-9:
                parts.append(f"/{c['resource']} {c['size']:.4f} Tf\n".encode("ascii"))
                cur_font = c["resource"]
                cur_size = c["size"]
            if cur_color is None or any(
                abs(v - old) > 5e-6 for v, old in zip((r, g, b), cur_color)
            ):
                parts.append(f"{r:.5f} {g:.5f} {b:.5f} rg\n".encode("ascii"))
                cur_color = (r, g, b)
            if not 0 <= c["gid"] <= 0xFFFF:
                valid = False
                break
            tx = float(c["ox"]) + float(dx)
            ty = height - (float(c["oy"]) + float(dy))
            parts.append(
                f"1 0 0 1 {tx:.4f} {ty:.4f} Tm\n<{c['gid']:04X}> Tj\n".encode("ascii")
            )
        if not valid:
            continue
        parts.append(b"ET\nQ\n")
        result[index] = ReplayStroke(
            data=b"".join(parts),
            resources=tuple(sorted({c["resource"] for c in mine if c["ok"]})),
        )
    return result


def draw_text_line(
    page: pymupdf.Page,
    line: TextLineInfo,
    dx: float = 0.0,
    dy: float = 0.0,
    *,
    font_label: str | None = None,
    fontname: str | None = None,
) -> list[int]:
    """把一行原有文字按原字号 / 颜色重写在 ``origin + (dx, dy)`` 处，返回新增内容流。

    Args:
        page: 目标页面（原位置的文字须已由调用方删除）。
        line: 原文字行信息（提供文字 / 字号 / 颜色 / 字体）。
        dx / dy: 相对原基线的位移（未旋转页面坐标，pt；向右 / 向下为正）。
        font_label: 字体标签；None 表示按原字体自动匹配。
        fontname: 直接指定页面已有字体资源名（如可安全复用的内置字体）；None 表示
            按 :func:`_draw_text` 的流程嵌入一个全新字体资源。

    Returns:
        新增的内容流 xref 列表；失败返回空列表。
    """
    if page is None or line is None or not _line_chars(line):
        return []
    text = (line.text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return []
    size = max(4.0, min(300.0, float(line.size or 12.0)))
    rgb = _normalize_color(None, line.color)
    origin_x = float(line.origin[0]) + float(dx)
    origin_y = float(line.origin[1]) + float(dy)
    if float(line.origin[0]) <= 0 and float(line.origin[1]) <= 0:
        origin_x = float(line.bbox[0]) + float(dx)
        origin_y = float(line.bbox[3]) - max(1.0, size * 0.2) + float(dy)
    ok, added = _draw_text(
        page, text, origin_x, origin_y,
        line=line, font_label=(font_label or "").strip() or None,
        size=size, rgb=rgb, fit_width=False, fontname=fontname,
    )
    return added if ok else []


def _normalize_color(color: Sequence[float] | str | None, fallback_hex: str) -> tuple[float, float, float]:
    """把颜色参数统一成 0~1 的 RGB 三元组。"""
    if color is None:
        return hex_to_rgb(fallback_hex)
    if isinstance(color, str):
        return hex_to_rgb(color)
    try:
        values = [max(0.0, min(1.0, float(v))) for v in list(color)[:3]]
    except (TypeError, ValueError):
        return hex_to_rgb(fallback_hex)
    while len(values) < 3:
        values.append(0.0)
    return values[0], values[1], values[2]


def line_color_hex(line: TextLineInfo) -> str:
    """返回行颜色的 ``#rrggbb``（便于对话框预设）。"""
    return line.color or "#000000"


__all__ = [
    "TextLineInfo",
    "TextParagraphInfo",
    "ReplayStroke",
    "extract_text_lines",
    "extract_text_paragraphs",
    "paragraphs_from_lines",
    "line_at",
    "paragraph_at",
    "find_line",
    "find_line_in",
    "find_paragraph",
    "find_paragraph_in",
    "match_font_resource",
    "replay_text_lines",
    "redact_text_lines",
    "draw_text_line",
    "suggest_font_label",
    "replace_text_line",
    "move_text_line",
    "line_color_hex",
    "rgb_to_hex",
]
