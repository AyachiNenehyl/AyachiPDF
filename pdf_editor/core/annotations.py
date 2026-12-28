"""批注与内容编辑（纯逻辑，不依赖 Qt）。

这里定义两类“编辑结果”：

1. **页面内容类**（直接写入页面内容流，质量最佳、可被文本提取/查找）：
   文字文本框（支持系统中文字体、字号、颜色、对齐）、图片/签名。
   这类修改通过文档的撤销栈回退。

2. **PDF 注释类**（标准 PDF Annotation，可被其它阅读器识别、可在批注面板删除）：
   高亮、手绘墨迹、矩形/椭圆/直线/箭头、便签。
   本软件添加的注释统一写入 ``/T``(title) = :data:`APP_MARK`，
   ``/Subj``(subject) = 中文类型名，并写入唯一的 ``/NM``(name) 作为身份标识，
   便于重新打开后识别，也保证“旧 xref / 旧记录”不会误删其它批注。
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from typing import Iterable, Sequence

import pymupdf

from pdf_editor.core import pdfres

APP_MARK = "AyachiPDF编辑器"
# 兼容旧版本（1.0.x）写入的批注：仍然识别为本软件批注
LEGACY_APP_MARKS = ("PDF编辑器",)
APP_MARK_ALIASES = (APP_MARK, *LEGACY_APP_MARKS)

# 本软件写入注释时的 subject（中文类型名）
SUBJECT_HIGHLIGHT = "高亮"
SUBJECT_INK = "手绘"
SUBJECT_RECT = "矩形"
SUBJECT_ELLIPSE = "椭圆"
SUBJECT_LINE = "直线"
SUBJECT_ARROW = "箭头"
SUBJECT_NOTE = "便签"
SUBJECT_NOTE_REPLY = "便签回复"

# PDF 注释原始子类型 -> 中文名称
ANNOT_KIND_NAMES = {
    "Highlight": "高亮",
    "Underline": "下划线",
    "Squiggly": "波浪线",
    "StrikeOut": "删除线",
    "Ink": "手绘",
    "Square": "矩形",
    "Circle": "椭圆",
    "Line": "直线/箭头",
    "Polygon": "多边形",
    "PolyLine": "折线",
    "Text": "便签",
    "FreeText": "文字批注",
    "Stamp": "图章",
    "FileAttachment": "附件",
    "Popup": "弹出批注",
    "Link": "链接",
    "Widget": "表单控件",
    "Redact": "涂改",
}

# 可选字体：标签 -> 候选字体文件名（按顺序探测，第一个存在的生效）
FONT_CHOICES: list[tuple[str, tuple[str, ...]]] = [
    ("微软雅黑", ("msyh.ttc", "msyh.ttf", "simhei.ttf", "simsun.ttc")),
    ("微软雅黑 粗体", ("msyhbd.ttc", "msyhbd.ttf", "simhei.ttf", "simsun.ttc")),
    ("黑体", ("simhei.ttf", "msyh.ttc", "simsun.ttc")),
    ("宋体", ("simsun.ttc", "simsun.ttf", "msyh.ttc")),
    ("楷体", ("simkai.ttf", "simfang.ttf", "simsun.ttc")),
    ("仿宋", ("simfang.ttf", "simkai.ttf", "simsun.ttc")),
]

_FONT_DIRS = [
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
    r"C:\Windows\Fonts",
    "/usr/share/fonts",
]

_font_cache: dict[str, str | None] = {}


@dataclass
class AnnotationInfo:
    """批注面板使用的一条批注记录。"""

    page_index: int
    xref: int
    kind: str
    summary: str
    ours: bool
    content: str = ""
    uid: str = ""  # 批注唯一标识（对应 PDF 的 /NM）；为空表示文档未提供
    parent_xref: int = 0  # 回复批注所回复的父批注 xref（/IRT）；0 表示不是回复
    is_reply: bool = False  # 是否为便签回复


# ----------------------------------------------------------------------
# 批注身份标识（/NM）
# ----------------------------------------------------------------------
def _assign_unique_name(page: pymupdf.Page, annot: pymupdf.Annot) -> str:
    """为批注写入唯一的 ``/NM``（UUID），返回写入的标识。

    用途：批注面板 / 调用方缓存了 (xref, uid)，删除时两者都对上才执行删除，
    即使对象被回收重编号也不会误删其它批注。

    Args:
        page: 批注所在页面。
        annot: 目标批注（已 update 过）。

    Returns:
        写入的唯一标识；写入失败时返回空字符串（不影响批注本身）。
    """
    uid = uuid.uuid4().hex
    try:
        doc = page.parent
    except Exception:  # noqa: BLE001
        return ""
    try:
        doc.xref_set_key(int(annot.xref), "NM", pymupdf.get_pdf_str(uid))
    except Exception:  # noqa: BLE001 - 个别版本 API 差异时退回手工 PDF 字符串字面量
        try:
            doc.xref_set_key(int(annot.xref), "NM", f"({uid})")
        except Exception:  # noqa: BLE001 - 写标识失败仅影响删除时的身份校验
            return ""
    return uid


def _annot_unique_name(doc: pymupdf.Document, annot: pymupdf.Annot) -> str:
    """读取批注的 ``/NM`` 唯一标识；不存在或无法解析时返回空字符串。"""
    try:
        kind, value = doc.xref_get_key(int(annot.xref), "NM")
    except Exception:  # noqa: BLE001
        return ""
    if kind == "string":
        return str(value)
    if kind == "xref":
        try:
            ref = int(str(value).split()[0])
            text = str(doc.xref_object(ref) or "").strip()
        except Exception:  # noqa: BLE001
            return ""
        if len(text) >= 2 and text[0] == "(" and text[-1] == ")":
            return text[1:-1]
        if len(text) >= 2 and text[0] == "<" and text[-1] == ">":
            return text[1:-1]
        return text
    return ""


def annot_uid(doc: pymupdf.Document, annot: pymupdf.Annot) -> str:
    """读取批注的 ``/NM`` 唯一标识（对外公开版本，供对象选中 / 移动模块使用）。"""
    return _annot_unique_name(doc, annot)


def reassign_unique_names(doc: pymupdf.Document, page: pymupdf.Page) -> int:
    """为页面上的本软件批注重新分配 ``/NM`` 唯一标识（复制页面后调用）。

    复制页面得到的新批注对象会连同原批注的 ``/NM`` 一起被拷贝；重新分配后，
    副本与原页的批注身份不再重复（移动 / 删除副本批注只影响副本）。
    第三方批注不做改动。

    Args:
        doc: 文档。
        page: 批注所在页面（副本页的新页对象）。

    Returns:
        重新分配了标识的批注数量。
    """
    try:
        annots = list(page.annots() or [])
    except Exception:  # noqa: BLE001 - 页面没有批注或已失效
        return 0
    changed = 0
    for annot in annots:
        try:
            info = annot.info or {}
        except Exception:  # noqa: BLE001
            continue
        if not is_own_mark(info.get("title")):
            continue
        uid = uuid.uuid4().hex
        try:
            doc.xref_set_key(int(annot.xref), "NM", pymupdf.get_pdf_str(uid))
        except Exception:  # noqa: BLE001 - 个别版本 API 差异时退回手工 PDF 字符串字面量
            try:
                doc.xref_set_key(int(annot.xref), "NM", f"({uid})")
            except Exception:  # noqa: BLE001
                continue
        changed += 1
    return changed


def is_own_mark(title: object) -> bool:
    """判断批注 /T(title) 是否属于本软件（含旧版本标记）。"""
    return str(title or "") in APP_MARK_ALIASES


def _stamp_identity(annot: pymupdf.Annot, page: pymupdf.Page, subject: str, content: str) -> None:
    """统一写入本应用批注的身份信息（标题 / 主题 / 内容 / 唯一标识）并刷新外观。"""
    annot.set_info({"title": APP_MARK, "subject": subject, "content": content})
    annot.update()
    _assign_unique_name(page, annot)


# ----------------------------------------------------------------------
# 颜色工具
# ----------------------------------------------------------------------
def hex_to_rgb(value: str) -> tuple[float, float, float]:
    """``"#FF5C38"`` -> ``(1.0, 0.36, 0.22)``；非法输入返回黑色。"""
    text = (value or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        return (0.0, 0.0, 0.0)
    try:
        r = int(text[0:2], 16) / 255.0
        g = int(text[2:4], 16) / 255.0
        b = int(text[4:6], 16) / 255.0
    except ValueError:
        return (0.0, 0.0, 0.0)
    return (r, g, b)


def rgb_to_hex(rgb: Sequence[float]) -> str:
    """``(1.0, 0.36, 0.22)`` -> ``"#ff5c38"``。"""
    vals = list(rgb)[:3]
    while len(vals) < 3:
        vals.append(0.0)
    return "#" + "".join(f"{max(0, min(255, int(round(float(v) * 255)))):02x}" for v in vals)


# ----------------------------------------------------------------------
# 字体解析
# ----------------------------------------------------------------------
def resolve_font_file(label: str) -> str | None:
    """根据字体标签找到可用的字体文件（支持 TTC）。

    Args:
        label: :data:`FONT_CHOICES` 中的标签，或直接给出字体文件名。

    Returns:
        字体文件的绝对路径；找不到时返回 None。
    """
    key = (label or "").strip()
    if key in _font_cache:
        return _font_cache[key]
    candidates: tuple[str, ...] = ()
    for name, files in FONT_CHOICES:
        if name == key:
            candidates = files
            break
    if not candidates:
        candidates = (key,) if key.lower().endswith((".ttf", ".ttc", ".otf")) else ("msyh.ttc",)
    found: str | None = None
    for dirname in _FONT_DIRS:
        if not dirname or not os.path.isdir(dirname):
            continue
        for filename in candidates:
            path = os.path.join(dirname, filename)
            if os.path.isfile(path):
                found = path
                break
        if found:
            break
    _font_cache[key] = found
    return found


# ----------------------------------------------------------------------
# 文字（写入页面内容）
# ----------------------------------------------------------------------
_ALIGN_CODES = {"left": 0, "center": 1, "right": 2, "justify": 3}

# 合成加粗的描边宽度：insert_textbox 的 border_width 以“字号的百分比”计
# （0.03 = 字号 3%），太大会把文字糊成一坨黑块。
_SYNTHETIC_BOLD_WIDTH = 0.03


def subset_document_fonts(doc: pymupdf.Document, max_pages: int = 300) -> bool:
    """对文档中的嵌入字体做子集化（尽力而为）。

    中文字体文件动辄数 MB，如果不做子集化，只新增一个文本框也会让 PDF 体积暴涨。
    个别字体不支持子集化时静默跳过，不影响其它内容。

    Args:
        doc: 目标文档。
        max_pages: 页数超过该阈值时跳过（避免每次编辑都全量扫描超大文档）。

    Returns:
        是否执行了子集化。
    """
    try:
        if doc is None or doc.page_count > max_pages:
            return False
        doc.subset_fonts()
        return True
    except Exception:  # noqa: BLE001 - 子集化失败仅影响体积，不影响正确性
        return False


def unique_font_resource_name(page: pymupdf.Page, prefix: str = "AyT") -> str:
    """生成页面内尚未使用的字体资源名（纯字母数字）。

    PyMuPDF 的 ``page.insert_font(fontname=N, ...)`` 若发现页面 ``/Resources/Font``
    里已经有同名条目 ``N``，会直接复用已有字体而不会重新嵌入，所以每次写入文字都
    必须使用新的资源名（详见 :func:`embed_unique_font`）。
    """
    used: set[str] = set()
    try:
        for item in page.get_fonts(full=True):
            if len(item) > 4 and item[4]:
                used.add(str(item[4]))
    except Exception:  # noqa: BLE001 - 读取失败时按空集合处理（新名字仍然随机）
        pass
    base = "".join(ch for ch in str(prefix or "AyT") if ch.isalnum()) or "AyT"
    for _ in range(100):
        name = base + uuid.uuid4().hex[:10]
        if name not in used:
            return name
    return base + uuid.uuid4().hex


# 字体程序唯一尾注：让每次嵌入的字体程序字节互不相同（PDF 注释写法，字体解析器忽略）
_FONT_UID_MARK = b"\n%ayapdf-font-uid:"


def _font_program_bytes(fontfile: str | None) -> bytes | None:
    """读取字体文件内容（支持 TTC 集合），失败返回 None。"""
    if not fontfile:
        return None
    try:
        with open(fontfile, "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    return data or None


def embed_unique_font(
    page: pymupdf.Page,
    *,
    fontfile: str | None = None,
    fontbuffer: bytes | None = None,
    prefix: str = "AyT",
) -> str:
    """为本次文字写入嵌入一个**全新**字体资源，返回资源名；失败返回空字符串。

    解决两个实测坑（PyMuPDF 1.28 / MuPDF）：

    1. ``page.insert_font(fontname=N, ...)`` 遇到页面里已存在的同名资源会直接返回
       旧字体条目（不会重新嵌入），所以每次都要用页面内唯一的资源名；
    2. 仅靠换名字**不够**：MuPDF 的 ``pdf_add_cid_font()`` 按**字体程序字节**去重。
       ``doc.subset_fonts()`` 把已嵌入的字体裁剪成“只含当前已用字形”的子集后，
       再次嵌入同一个字体文件（哪怕新名字、新 xref 都不同路径/缓冲区）时，会直接
       复用到那个已被裁剪的旧字体对象上——新文字的字形不在子集里，于是渲染成
       方框或干脆不可见（``get_text()`` 却照常能提取）。
       这里在字体字节末尾追加一段唯一标记，使每次嵌入的字体程序互不相同，
       从而必然新建字体对象，后续 ``subset_fonts()`` 也各自独立裁剪。

    Args:
        page: 目标页面。
        fontfile: 字体文件路径（支持 .ttf/.ttc/.otf）。
        fontbuffer: 字体文件字节（与 ``fontfile`` 二选一）。
        prefix: 资源名前缀。

    Returns:
        已写入页面 ``/Resources/Font`` 的字体资源名；嵌入失败返回 ``""``。
    """
    data = bytes(fontbuffer) if fontbuffer is not None else _font_program_bytes(fontfile)
    if not data:
        return ""
    name = unique_font_resource_name(page, prefix)
    padded = data + _FONT_UID_MARK + uuid.uuid4().hex.encode("ascii")
    try:
        page.insert_font(fontname=name, fontbuffer=padded)
    except Exception:  # noqa: BLE001 - 字体文件异常时由调用方决定是否回退
        return ""
    return name


def text_font_spec(font_label: str, bold: bool = False) -> tuple[str | None, bool]:
    """把（字体标签, 是否加粗）解析为 ``(字体文件, 是否需要合成加粗)``。

    - “微软雅黑”加粗时改用独立的粗体字体文件（msyhbd.ttc）；
    - 其它中文字体没有单独的粗体文件时，返回原字体文件 + ``True``（用描边模拟加粗）；
    - 找不到任何字体文件时返回 ``(None, ...)``，由调用方退回内置中文字体。
    """
    label = (font_label or "微软雅黑").strip() or "微软雅黑"
    target = label
    synthetic = False
    if label == "微软雅黑":
        if bold:
            target = "微软雅黑 粗体"
    elif label == "微软雅黑 粗体":
        if not bold:
            target = "微软雅黑"
    elif bold:
        synthetic = True
    fontfile = resolve_font_file(target)
    if fontfile is None and target != "微软雅黑":
        fontfile = resolve_font_file("微软雅黑")
        synthetic = bool(bold)
    return fontfile, synthetic


def add_text_box(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    text: str,
    *,
    font_label: str = "微软雅黑",
    fontsize: float = 14.0,
    color: Sequence[float] = (0.0, 0.0, 0.0),
    align: str = "left",
    bold: bool = False,
    do_subset: bool = True,
) -> bool:
    """在页面的指定矩形区域内写入多行文字。

    文字被直接写入页面内容流（非注释），因此可被复制、查找，且清晰度最高。
    若文字放不下会逐级缩小字号，仍放不下则返回 False（不产生任何输出）。

    每次调用都会嵌入一个**全新**的字体资源（唯一资源名 + 字体程序唯一尾注）：
    既不复用页面里已有的同名资源，也不让 MuPDF 按字体字节把它去重到已被
    ``subset_fonts()`` 裁剪过的旧字体对象上——复用旧子集正是新字形变成方框的
    根源（详见 :func:`embed_unique_font`）。

    Args:
        page: 目标页面。
        rect: 文本框区域（页面坐标系，pt）。
        text: 文本内容，可含换行。
        font_label: 字体标签（见 :data:`FONT_CHOICES`）。
        fontsize: 字号（pt）。
        color: RGB 颜色（0~1）。
        align: ``left`` / ``center`` / ``right`` / ``justify``。
        bold: 是否加粗（优先使用粗体字体文件，缺失时用描边模拟）。
        do_subset: 写入后是否立即做字体子集化（批量重排时可传 False 稍后统一做）。

    Returns:
        是否成功写入。
    """
    content = (text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip()
    if not content.strip():
        return False
    box = pymupdf.Rect(rect)
    if box.width < 6 or box.height < 6:
        return False
    fontfile, synthetic_bold = text_font_spec(font_label, bold)
    align_code = _ALIGN_CODES.get(align, 0)
    vals = [float(c) for c in list(color)[:3]]
    while len(vals) < 3:
        vals.append(0.0)
    rgb = tuple(max(0.0, min(1.0, v)) for v in vals)

    # 先嵌入一个全新的字体资源（失败时不留下任何内容）；之后所有重试都复用这一个资源名
    if fontfile:
        fontname = embed_unique_font(page, fontfile=fontfile, prefix="AyT")
    else:
        # 极端情况下找不到系统字体文件：嵌入 PyMuPDF 自带的 CJK 回退字体
        fontname = embed_unique_font(page, fontbuffer=pymupdf.Font("cjk").buffer, prefix="AyT")
    if not fontname:
        return False

    size = max(4.0, float(fontsize))
    extra: dict = {}
    if synthetic_bold:
        # 注意：insert_textbox 的 border_width 是**字号的百分比**（0.05 = 字号 5%），
        # 不是绝对 pt。传绝对 pt（例如 0.5）会被理解成 50% 字号，文字糊成一团黑块。
        extra = {"render_mode": 2, "fill": rgb, "border_width": _SYNTHETIC_BOLD_WIDTH}
    for _ in range(7):
        try:
            rc = page.insert_textbox(
                box, content, fontname=fontname, fontsize=size,
                color=rgb, align=align_code, overlay=True, **extra,
            )
        except Exception:  # noqa: BLE001
            rc = -1.0
        if rc >= 0:
            if do_subset:
                subset_document_fonts(page.parent)
            return True
        size = size * 0.82
        if size < 4.0:
            break
    # 所有字号都放不下：移除刚才登记但从未被内容流引用的字体资源，避免文件白白变大
    # （不调用 reload_page：它会令传入的 page 失效，调用方可能还要继续使用它）
    pdfres.remove_font_resource(page.parent, page, fontname)
    return False


# ----------------------------------------------------------------------
# 高亮
# ----------------------------------------------------------------------
def selection_quads(page: pymupdf.Page, rect: pymupdf.Rect) -> list[pymupdf.Rect]:
    """把鼠标拖出的矩形转换为“按行合并”的文字矩形列表。

    区域中没有文字时返回空列表。
    """
    box = pymupdf.Rect(rect).normalize()
    if box.is_empty:
        return []
    try:
        words = page.get_text("words")
    except Exception:  # noqa: BLE001
        return []
    lines: dict[tuple[int, int], pymupdf.Rect] = {}
    order: list[tuple[int, int]] = []
    for item in words:
        try:
            x0, y0, x1, y1, _word, block, line, _wno = item[:8]
        except Exception:  # noqa: BLE001
            continue
        wrect = pymupdf.Rect(x0, y0, x1, y1)
        if not wrect.intersects(box):
            continue
        # 交叉面积过小（只是擦边）的忽略
        inter = wrect & box
        if inter.is_empty or inter.get_area() < wrect.get_area() * 0.25:
            continue
        key = (int(block), int(line))
        if key in lines:
            lines[key] = lines[key] | wrect
        else:
            lines[key] = pymupdf.Rect(wrect)
            order.append(key)
    return [lines[k] for k in order]


def add_highlight(
    page: pymupdf.Page,
    rects: Sequence[pymupdf.Rect],
    *,
    color: Sequence[float] = (1.0, 0.92, 0.23),
    opacity: float = 0.45,
    content: str = "",
) -> bool:
    """为一组矩形区域添加高亮注释。"""
    items = [pymupdf.Rect(r).normalize() for r in rects if not pymupdf.Rect(r).is_empty]
    if not items:
        return False
    annot = page.add_highlight_annot(quads=items)
    annot.set_colors(stroke=tuple(float(c) for c in list(color)[:3]))
    annot.set_opacity(max(0.05, min(1.0, float(opacity))))
    _stamp_identity(annot, page, SUBJECT_HIGHLIGHT, content)
    return True


# ----------------------------------------------------------------------
# 手绘（墨迹）
# ----------------------------------------------------------------------
def add_ink(
    page: pymupdf.Page,
    strokes: Sequence[Sequence[tuple[float, float]]],
    *,
    color: Sequence[float] = (0.85, 0.16, 0.16),
    width: float = 2.0,
    opacity: float = 1.0,
) -> bool:
    """添加手绘墨迹注释。

    Args:
        page: 目标页面。
        strokes: 笔画列表，每一笔是若干 (x, y) 页面坐标点。
        color: 墨迹颜色。
        width: 线宽（pt）。
        opacity: 不透明度。

    Returns:
        是否成功。
    """
    cleaned: list[list[tuple[float, float]]] = []
    for stroke in strokes:
        pts = [(float(p[0]), float(p[1])) for p in stroke]
        if len(pts) == 1:
            # 单点视为极短笔画，补一个点以便渲染出点
            pts.append((pts[0][0] + 0.4, pts[0][1] + 0.4))
        if len(pts) >= 2:
            cleaned.append(pts)
    if not cleaned:
        return False
    annot = page.add_ink_annot(cleaned)
    annot.set_colors(stroke=tuple(float(c) for c in list(color)[:3]))
    annot.set_border(width=max(0.5, float(width)))
    annot.set_opacity(max(0.05, min(1.0, float(opacity))))
    _stamp_identity(annot, page, SUBJECT_INK, f"手绘（{len(cleaned)} 笔）")
    return True


# ----------------------------------------------------------------------
# 形状
# ----------------------------------------------------------------------
def add_shape(
    page: pymupdf.Page,
    kind: str,
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    stroke: Sequence[float] = (0.2, 0.2, 0.2),
    width: float = 2.0,
    fill: Sequence[float] | None = None,
    opacity: float = 1.0,
) -> bool:
    """添加矩形 / 椭圆 / 直线 / 箭头注释。

    Args:
        page: 目标页面。
        kind: ``rect`` / ``ellipse`` / ``line`` / ``arrow``。
        start: 拖拽起点（页面坐标）。
        end: 拖拽终点（页面坐标）。
        stroke: 描边颜色。
        width: 线宽（pt）。
        fill: 填充颜色；None 表示不填充（透明）。
        opacity: 不透明度。

    Returns:
        是否成功。
    """
    p1 = pymupdf.Point(float(start[0]), float(start[1]))
    p2 = pymupdf.Point(float(end[0]), float(end[1]))
    box = pymupdf.Rect(p1, p2).normalize()
    stroke_rgb = tuple(float(c) for c in list(stroke)[:3])
    fill_rgb = tuple(float(c) for c in list(fill)[:3]) if fill else None
    label = SUBJECT_RECT

    if kind in ("line", "arrow"):
        if abs(p2.x - p1.x) < 0.5 and abs(p2.y - p1.y) < 0.5:
            return False
        annot = page.add_line_annot(p1, p2)
        label = SUBJECT_ARROW if kind == "arrow" else SUBJECT_LINE
        annot.set_colors(stroke=stroke_rgb)
        annot.set_border(width=max(0.5, float(width)))
        if kind == "arrow":
            annot.set_line_ends(0, 5)  # PDF 端点样式 5 = 实心箭头
    else:
        if box.width < 1.0 or box.height < 1.0:
            return False
        annot = page.add_rect_annot(box) if kind == "rect" else page.add_circle_annot(box)
        label = SUBJECT_RECT if kind == "rect" else SUBJECT_ELLIPSE
        annot.set_colors(stroke=stroke_rgb, fill=fill_rgb if fill_rgb else [])
        annot.set_border(width=max(0.5, float(width)))

    annot.set_opacity(max(0.05, min(1.0, float(opacity))))
    _stamp_identity(annot, page, label, label)
    return True


# ----------------------------------------------------------------------
# 便签
# ----------------------------------------------------------------------
def add_note(
    page: pymupdf.Page,
    point: tuple[float, float],
    text: str,
    *,
    color: Sequence[float] = (1.0, 0.78, 0.21),
) -> bool:
    """在指定位置插入便签（Sticky Note）注释。"""
    content = (text or "").strip()
    if not content:
        return False
    annot = page.add_text_annot(pymupdf.Point(float(point[0]), float(point[1])), content, icon="Note")
    annot.set_colors(stroke=tuple(float(c) for c in list(color)[:3]))
    _stamp_identity(annot, page, SUBJECT_NOTE, content)
    return True


def _annot_parent_xref(doc: pymupdf.Document, annot: pymupdf.Annot) -> int:
    """读取批注的 ``/IRT``（回复的父批注 xref）；没有时返回 0。"""
    try:
        kind, value = doc.xref_get_key(int(annot.xref), "IRT")
    except Exception:  # noqa: BLE001
        return 0
    if kind == "xref":
        try:
            return int(str(value).split()[0])
        except Exception:  # noqa: BLE001
            return 0
    return 0


def add_note_reply(
    page: pymupdf.Page,
    parent_xref: int,
    text: str,
    *,
    color: Sequence[float] = (1.0, 0.78, 0.21),
) -> bool:
    """在便签下添加一条回复批注（PDF /IRT 回复，隐藏图标不遮挡页面）。"""
    content = (text or "").strip()
    if not content:
        return False
    parent = None
    try:
        for annot in page.annots() or []:
            if int(annot.xref) == int(parent_xref):
                parent = annot
                break
    except Exception:  # noqa: BLE001
        parent = None
    if parent is None:
        return False
    try:
        info = parent.info or {}
        if not is_own_mark(info.get("title")):
            return False
        rect = pyrect = parent.rect
        point = pymupdf.Point(float(pyrect.x0) + 2.0, float(pyrect.y0) + 2.0)
    except Exception:  # noqa: BLE001
        point = pymupdf.Point(20.0, 20.0)
    try:
        annot = page.add_text_annot(point, content, icon="Comment")
        annot.set_colors(stroke=tuple(float(c) for c in list(color)[:3]))
        _stamp_identity(annot, page, SUBJECT_NOTE_REPLY, content)
        doc = page.parent
        doc.xref_set_key(int(annot.xref), "IRT", f"{int(parent_xref)} 0 R")
        # 隐藏回复图标：回复只在便签小窗 / 批注列表里查看，不额外在页面上堆图标
        doc.xref_set_key(int(annot.xref), "F", "2")
        return True
    except Exception:  # noqa: BLE001
        return False


def note_thread(
    doc: pymupdf.Document, page_index: int, note_xref: int
) -> list[AnnotationInfo]:
    """返回某条便签下的所有回复（按出现顺序）。"""
    replies: list[AnnotationInfo] = []
    if page_index < 0 or page_index >= doc.page_count:
        return replies
    page = doc[page_index]
    try:
        annots = list(page.annots() or [])
    except Exception:  # noqa: BLE001
        return replies
    for annot in annots:
        try:
            raw_type = str(annot.type[1])
            if raw_type == "Popup":
                continue
            parent = _annot_parent_xref(doc, annot)
            if parent != int(note_xref):
                continue
            info = annot.info or {}
            content = str(info.get("content") or "")
            replies.append(
                AnnotationInfo(
                    page_index=page_index,
                    xref=int(annot.xref),
                    kind="便签回复",
                    summary=_clip(content, 28) or "回复",
                    ours=is_own_mark(info.get("title")),
                    content=content,
                    uid=_annot_unique_name(doc, annot),
                    parent_xref=parent,
                    is_reply=True,
                )
            )
        except Exception:  # noqa: BLE001
            continue
    return replies


# ----------------------------------------------------------------------
# 图片 / 签名（写入页面内容）
# ----------------------------------------------------------------------
def force_device_rgb(page: pymupdf.Page, image_xref: int) -> bool:
    """把刚插入的图片颜色空间改为纯 DeviceRGB（去掉对 ICC 配置流的依赖）。

    MuPDF 插入 RGB 图片时默认会写出一个 ICCBased 颜色空间；在快照 / 回收等
    复杂流程中该 ICC 对象一旦失效，图片就会静默变为不可见（渲染报
    ``invalid ICC colorspace``）。统一改成 ``/DeviceRGB`` 后不再依赖外部配置流。

    Args:
        page: 图片所在页面。
        image_xref: 图片 XObject 的 xref（``Page.insert_image`` 的返回值）。

    Returns:
        是否已改为 DeviceRGB（失败不影响图片本身，只是保留原颜色空间）。
    """
    try:
        if not image_xref or image_xref <= 0:
            return False
        doc = page.parent
        doc.xref_set_key(int(image_xref), "ColorSpace", "/DeviceRGB")
        return True
    except Exception:  # noqa: BLE001 - 颜色空间改写失败不应中断插入流程
        return False


def insert_image_file(
    page: pymupdf.Page,
    rect: pymupdf.Rect,
    image_path: str,
    *,
    opacity: float = 1.0,
    keep_proportion: bool = True,
) -> bool:
    """把 PNG/JPG 图片写入页面内容（保持透明背景）。

    统一走“解码为 DeviceRGB 像素 → 插入 → 颜色空间规范为 /DeviceRGB”的路径，
    不再直接以文件名插入（避免引入 ICCBased 颜色空间与未转换的原始像素）。

    Args:
        page: 目标页面。
        rect: 放置区域。
        image_path: 图片路径。
        opacity: 不透明度（0~1）。
        keep_proportion: 是否保持宽高比。

    Returns:
        是否成功。
    """
    if not image_path or not os.path.isfile(image_path):
        return False
    box = pymupdf.Rect(rect).normalize()
    if box.width < 2 or box.height < 2:
        return False
    try:
        factor = max(0.0, min(1.0, float(opacity)))
        pix = make_transparent_pixmap(image_path, factor)
        xref = page.insert_image(box, pixmap=pix, keep_proportion=keep_proportion, overlay=True)
        force_device_rgb(page, int(xref) if isinstance(xref, (int, float)) else 0)
        return True
    except Exception:  # noqa: BLE001 - 单张图片失败不应中断编辑流程
        return False


def make_transparent_pixmap(image_path: str, opacity: float) -> pymupdf.Pixmap:
    """读取图片并按给定不透明度生成带 alpha 通道的纯 DeviceRGB Pixmap。

    先转换到 ``pymupdf.csRGB``（丢弃源文件可能携带的 ICC 配置），再叠加 alpha 通道。

    Args:
        image_path: 图片路径（PNG/JPG 等）。
        opacity: 0~1 之间的不透明度。

    Returns:
        带 alpha 通道的 RGB Pixmap（无 ICC 配置）。
    """
    src = pymupdf.Pixmap(image_path)
    rgb = pymupdf.Pixmap(pymupdf.csRGB, src)
    if not rgb.alpha:
        rgba = pymupdf.Pixmap(rgb, 1)  # 增加 alpha 通道（初始全不透明）
    else:
        rgba = rgb
    samples = rgba.samples
    if rgba.n == 4:
        alphas = samples[3::4]
    else:
        alphas = bytes([255]) * (rgba.width * rgba.height)
    factor = max(0.0, min(1.0, float(opacity)))
    scaled = bytes(int(round(a * factor)) for a in alphas)
    rgba.set_alpha(scaled, premultiply=False)
    return rgba


# ----------------------------------------------------------------------
# 批注读取 / 删除
# ----------------------------------------------------------------------
def _annot_kind(annot: pymupdf.Annot) -> str:
    """取注释的中文类型名。"""
    try:
        raw = annot.type[1]
    except Exception:  # noqa: BLE001
        raw = ""
    return ANNOT_KIND_NAMES.get(raw, raw or "批注")


def _annot_summary(annot: pymupdf.Annot, kind: str) -> str:
    """为批注生成简短摘要。"""
    try:
        info = annot.info or {}
    except Exception:  # noqa: BLE001
        info = {}
    content = str(info.get("content") or "").strip()
    if kind == "便签":
        return _clip(content, 28) or "便签"
    if kind == "高亮":
        return _clip(content, 28) or "高亮文本"
    if kind == "手绘":
        return content or "手绘墨迹"
    if kind in ("矩形", "椭圆"):
        try:
            rect = annot.rect
            return f"{kind} {rect.width:.0f}×{rect.height:.0f}pt"
        except Exception:  # noqa: BLE001
            return kind
    if kind == "直线/箭头":
        try:
            return f"直线 {annot.rect.width:.0f}×{annot.rect.height:.0f}pt"
        except Exception:  # noqa: BLE001
            return kind
    return _clip(content, 28) or kind


def _clip(text: str, limit: int) -> str:
    """截断过长文本并追加省略号。"""
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def list_annotations(doc: pymupdf.Document, only_ours: bool = False) -> list[AnnotationInfo]:
    """列出文档中的批注。

    Args:
        doc: PyMuPDF 文档。
        only_ours: 为 True 时只返回本软件写入的批注。

    Returns:
        按“页序 + 出现顺序”排列的批注列表。
    """
    result: list[AnnotationInfo] = []
    for page_index in range(doc.page_count):
        page = doc[page_index]
        try:
            annots = list(page.annots())
        except Exception:  # noqa: BLE001 - 某些损坏文档读取注释会失败
            continue
        for annot in annots:
            try:
                info = annot.info or {}
            except Exception:  # noqa: BLE001
                info = {}
            raw_type = ""
            try:
                raw_type = annot.type[1]
            except Exception:  # noqa: BLE001
                raw_type = ""
            if raw_type == "Popup":
                continue
            ours = is_own_mark(info.get("title"))
            if only_ours and not ours:
                continue
            kind = _annot_kind(annot)
            parent_xref = _annot_parent_xref(doc, annot)
            is_reply = bool(parent_xref) or str(info.get("subject") or "") == SUBJECT_NOTE_REPLY
            if is_reply:
                kind = "便签回复"
            summary = _annot_summary(annot, kind)
            if kind == "便签回复":
                summary = _clip(str(info.get("content") or ""), 28) or "回复"
            result.append(
                AnnotationInfo(
                    page_index=page_index,
                    xref=int(annot.xref),
                    kind=kind,
                    summary=summary,
                    ours=ours,
                    content=str(info.get("content") or ""),
                    uid=_annot_unique_name(doc, annot),
                    parent_xref=parent_xref,
                    is_reply=is_reply,
                )
            )
    return result


def delete_annotation(doc: pymupdf.Document, page_index: int, xref: int, uid: str | None = None) -> bool:
    """删除指定页上的某条批注（按 xref 精确定位，并校验身份）。

    校验规则（全部满足才会删除）：
    - 该页上存在 xref 相同的批注；
    - 该批注的 ``/T``(title) 为本应用标记 :data:`APP_MARK`（兼容旧标记，不删除其它来源批注）；
    - 若调用方提供 ``uid``（批注列表里记录的 ``/NM``），必须与当前批注的 /NM 一致。
      这样即使文档对象被重编号、旧 xref 落到别的批注上，也不会误删。

    Args:
        doc: PyMuPDF 文档。
        page_index: 批注所在页（0 基）。
        xref: 批注对象的 xref。
        uid: 列表记录的唯一标识（``AnnotationInfo.uid``）；None 表示不校验。

    Returns:
        是否找到并删除。
    """
    if page_index < 0 or page_index >= doc.page_count:
        return False
    page = doc[page_index]
    try:
        annots = list(page.annots())
    except Exception:  # noqa: BLE001 - 损坏文档读取注释失败按“未找到”处理
        return False
    for annot in annots:
        try:
            same_xref = int(annot.xref) == int(xref)
        except Exception:  # noqa: BLE001
            continue
        if not same_xref:
            continue
        try:
            info = annot.info or {}
        except Exception:  # noqa: BLE001
            info = {}
        if not is_own_mark(info.get("title")):
            return False
        if uid is not None:
            actual = _annot_unique_name(doc, annot)
            if not uid or actual != uid:
                return False
        try:
            # 删除便签时级联删除它下面的所有回复（/IRT 指向该便签）
            try:
                reply_xrefs = [
                    int(other.xref)
                    for other in list(page.annots() or [])
                    if int(other.xref) != int(annot.xref)
                    and _annot_parent_xref(doc, other) == int(annot.xref)
                ]
            except Exception:  # noqa: BLE001
                reply_xrefs = []
            page.delete_annot(annot)
            for other in list(page.annots() or []):
                if int(other.xref) in reply_xrefs:
                    try:
                        page.delete_annot(other)
                    except Exception:  # noqa: BLE001
                        pass
            return True
        except Exception:  # noqa: BLE001
            return False
    return False


def iter_annot_xrefs(page: pymupdf.Page) -> Iterable[int]:
    """遍历页面上所有注释的 xref（辅助调试 / 测试用）。"""
    try:
        for annot in page.annots():
            yield int(annot.xref)
    except Exception:  # noqa: BLE001
        return
