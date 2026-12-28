"""可移动对象（页面内容流 overlay 与本软件批注）的识别、移动与删除（纯逻辑，不依赖 Qt）。

适用对象（“可移动对象”范围）：

1. 本软件用“文字”工具写入页面内容流的文本框（overlay，``kind = "text"``）；
2. 本软件用“图片”工具写入页面内容流的图片（overlay，``kind = "image"``）；
3. 本软件自己插入的批注（``annotations.is_own_mark()`` 为真）：高亮 / 手绘 /
   矩形 / 椭圆 / 直线 / 箭头 / 便签。

文档原有的文字、图片与第三方批注既不会出现在 :func:`list_movable_objects` 的结果里，
:func:`move_objects` / :func:`delete_objects` 也只作用于传入列表中的对象（批注还要再做
``/Title`` 与 ``/NM`` 身份校验），因此不会被误移动或误删除。

识别方式（overlay）
------------------
PyMuPDF 每次 ``insert_textbox(..., overlay=True)`` 或 ``insert_image(..., overlay=True)``
都会新增一个独立的内容流，因此插入成功后在该流开头写入一行 PDF 注释作为标记
（注释在渲染时被忽略）::

    % AYAPDF-OBJ {"id": "...", "kind": "text", "bbox": [x0, y0, x1, y1], "label": "文字：…"}

``bbox`` 保存为**未旋转页面坐标**（用 ``page.derotation_matrix`` /
``page.rotation_matrix`` 与显示坐标互转），因此旋转页面后选区仍与对象对齐。
标记随内容流一起被保存 / 撤销 / 重做，所以任何时候都可以重新扫描页面内容流得到对象
列表，不依赖缓存的 xref（对象重编号也不受影响）。

移动方式（overlay）
------------------
不重新插入，只在该流外层包一层平移矩阵::

    q 1 0 0 1 dx dy cm
    <原有内容流>
    Q

位移使用未旋转页面坐标；重复移动会先把外层包装还原、再按累计位移重写，因此反复拖动
不会让内容流无限变长。

移动方式（批注）
--------------
直接平移 PDF 里的坐标数组（``/Rect``、``/QuadPoints``、``/InkList``、``/L``、
``/Vertices``、``/CL``）。批注几何一律位于未旋转的 PDF 用户空间（y 轴向上），与页面
是否旋转无关；平移后外观流（``/AP``）按新的 ``/Rect`` 自动套用，不需要重建，
也不需要调用 ``annot.update()``（MuPDF 的 update 会按旧几何重算 ``/Rect``，
对手绘等类型反而会写坏矩形）。

坐标约定
--------
- **显示坐标**：``page.rect`` 空间（已含页内旋转，GUI 画布与鼠标使用这一套）；
- **未旋转页面坐标（base）**：``page`` 的内部坐标，y 轴向下，不随页内旋转变化；
  ``page.get_text()`` 与 ``insert_textbox()`` / ``insert_image()`` / ``add_*_annot()``
  使用的都是这一套；
- **PDF 用户空间**：内容流与批注字典里的坐标，y 轴向上 = 未旋转页面坐标的 y 取反。
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from typing import Iterable, Sequence

import pymupdf

from pdf_editor.core import annotations
from pdf_editor.core import pdfres
from pdf_editor.core import text_edit

# 内容流里写对象标记：PDF 注释行，渲染时被忽略
MARKER_PREFIX = pdfres.OBJECT_MARKER_PREFIX

SOURCE_OVERLAY = "overlay"
SOURCE_ANNOT = "annot"
# 文档原有内容：即时从页面内容提取，不是持久化对象
SOURCE_TEXT = "origtext"
SOURCE_IMAGE = "origimage"
SOURCE_SHAPE = "origshape"
ORIG_SOURCES = (SOURCE_TEXT, SOURCE_IMAGE, SOURCE_SHAPE)

OVERLAY_TEXT = "text"
OVERLAY_IMAGE = "image"
OVERLAY_SHAPE = "shape"

# 批注里需要随平移一起改写的坐标数组键
_ANNOT_SHIFT_KEYS = ("Rect", "QuadPoints", "InkList", "L", "Vertices", "CL")

# 平移包装层的头部/尾部（必须与 _wrap_body 完全一致，_unwrap_body 才能正确还原）
_WRAP_HEAD = b"q 1 0 0 1 "
_WRAP_TAIL = b"\nQ"

# 命中容差（pt）
HIT_TOLERANCE = 4.0

# 位移可见阈值（pt）：小于该量的位移（例如页面宽 595.28003 与对象边界 595.28 之间
# 的 3e-5pt 浮点残差）视为“没有移动”，避免在页面边界处反复产生空撤销步 / 置脏。
MOVE_EPS = 1e-4

# 缩放的最小尺寸（pt）：文字对象至少 10×10，其它对象至少 6×6，防止被缩没。
MIN_TEXT_WIDTH = 10.0
MIN_TEXT_HEIGHT = 10.0
MIN_SHAPE_WIDTH = 6.0
MIN_SHAPE_HEIGHT = 6.0

# 原有矢量图形分组的接触容差（pt）：两图形的包围盒相交 / 接触即视为同一组
# （例如表格外框矩形与内部横线 / 竖线会合并成一个“原有表格”对象）。
SHAPE_GROUP_TOLERANCE = 1.0

# 缩放判断“回到起始尺寸”的容差（pt）
RESIZE_EPS = 0.2

# 吸附阈值（pt）：对象边缘 / 中心线与其它对象对齐线距离小于该值时发生吸附
SNAP_THRESHOLD = 5.0

# 脱离吸附的容差（pt）：对象在拖动**开始前**就已与某条对齐线重合（差距小于该值）时，
# 视为“正在离开已有对齐”，不再反向吸附回去，避免对象被“粘住”无法拖离。
SNAP_LEAVE_EPS = 0.5

# 合成斜体使用的水平剪切系数（PDF 用户空间：x' = x + k*y，正值向右倾）
ITALIC_SKEW = 0.25

# PDF 批注 /F 标志位（PDF 32000-1 规范）
ANNOT_FLAG_INVISIBLE = 1
ANNOT_FLAG_HIDDEN = 2          # Hidden：不在屏幕显示
ANNOT_FLAG_NO_VIEW = 32        # NoView：不显示
ANNOT_FLAG_LOCKED = 128        # Locked：禁止交互（移动 / 删除）

# overlay 装饰包装（渲染层）的固定头尾；装饰顺序（外→内）：隐藏裁剪 → 透明度 gs → 斜体
_HIDDEN_HEAD = b"q 0 0 m 0 0 l W n\n"
_HIDDEN_TAIL = b"\nQ"
_OPACITY_HEAD = b"q\n/"
_OPACITY_TAIL = b"\nQ"
# 斜体标记：真正的倾斜改写正文中各文本矩阵 Tm 的 c 分量（围绕文字自身基线），
# 外层仅用可识别的注释 + q/Q 作标记，避免对整页做剪切导致文字被平移出原包围盒。
_ITALIC_HEAD = b"q %AYA-ITALIC\n"
_ITALIC_TAIL = b"\nQ"
# 旧版斜体包装头（整页剪切矩阵）：仅用于兼容读取旧文档
_LEGACY_ITALIC_HEAD = b"q 1 0 0.25 1 0 0 cm\n"


@dataclass(frozen=True)
class MovableObject:
    """一个可移动对象的描述（不可变，可作字典键使用）。"""

    key: tuple[str, int, str]           # ("overlay"|"annot", 页序号, 唯一标识)
    page_index: int                     # 所在页（0 基）
    kind: str                           # text / image / highlight / ink / rect / ellipse / line / note
    label: str                          # 中文说明（状态栏与提示使用）
    rect: tuple[float, float, float, float]  # 显示坐标下的包围盒（x0, y0, x1, y1）
    source: str = SOURCE_OVERLAY        # overlay（内容流）或 annot（PDF 批注）
    ident: str = ""                     # overlay id 或批注 /NM（唯一标识）
    xref: int = 0                       # 内容流 xref 或批注 xref（仅供定位，可能随保存变化）
    hidden: bool = False                # 已隐藏（不渲染、不可命中）
    locked: bool = False                # 已锁定（不可拖动 / 删除）
    text: str = ""                      # overlay 文字对象原文（旧标记可能为空）
    font_label: str = ""                # overlay 文字字体标签
    fontsize: float = 0.0               # overlay 文字字号（pt）
    color: str = ""                     # overlay 文字颜色 #rrggbb
    bold: bool = False                  # overlay 文字加粗
    italic: bool = False                # overlay 文字斜体
    opacity: float = 1.0                # 不透明度（1.0 表示不透明）
    # 图形对象的可命中笔画线段（显示坐标，(x0, y0, x1, y1) 列表）：非空时点选 / 悬停
    # 只命中线段附近（容差内），包围盒内部的空白处不算命中（避免点表格空白处选中整表）
    hit_strokes: tuple = ()


# ======================================================================
# 坐标换算
# ======================================================================
def to_base_rect(page: pymupdf.Page, rect: Sequence[float]) -> pymupdf.Rect:
    """显示坐标矩形 → 未旋转页面坐标矩形（页面未旋转时原样返回）。"""
    box = pymupdf.Rect(*[float(v) for v in rect[:4]]).normalize()
    try:
        if not int(page.rotation):
            return box
        return (box * page.derotation_matrix).normalize()
    except Exception:  # noqa: BLE001 - 换算失败时退回原坐标（不影响未旋转页面）
        return box


def to_display_rect(page: pymupdf.Page, rect: Sequence[float]) -> pymupdf.Rect:
    """未旋转页面坐标矩形 → 显示坐标矩形（页面未旋转时原样返回）。"""
    box = pymupdf.Rect(*[float(v) for v in rect[:4]]).normalize()
    try:
        if not int(page.rotation):
            return box
        return (box * page.rotation_matrix).normalize()
    except Exception:  # noqa: BLE001
        return box


def to_base_point(page: pymupdf.Page, point: Sequence[float]) -> tuple[float, float]:
    """显示坐标点 → 未旋转页面坐标点。"""
    x, y = float(point[0]), float(point[1])
    try:
        if not int(page.rotation):
            return x, y
        base = pymupdf.Point(x, y) * page.derotation_matrix
        return float(base.x), float(base.y)
    except Exception:  # noqa: BLE001
        return x, y


def to_base_vector(page: pymupdf.Page, dx: float, dy: float) -> tuple[float, float]:
    """显示坐标位移 → 未旋转页面坐标位移（只取旋转/缩放部分，不含平移）。"""
    fx, fy = float(dx), float(dy)
    try:
        if not int(page.rotation):
            return fx, fy
        matrix = page.derotation_matrix
        vec = pymupdf.Point(fx, fy) * matrix - pymupdf.Point(0.0, 0.0) * matrix
        return float(vec.x), float(vec.y)
    except Exception:  # noqa: BLE001
        return fx, fy


def to_display_vector(page: pymupdf.Page, dx: float, dy: float) -> tuple[float, float]:
    """未旋转页面坐标位移 → 显示坐标位移（反向换算，供需要时使用）。"""
    fx, fy = float(dx), float(dy)
    try:
        if not int(page.rotation):
            return fx, fy
        matrix = page.rotation_matrix
        vec = pymupdf.Point(fx, fy) * matrix - pymupdf.Point(0.0, 0.0) * matrix
        return float(vec.x), float(vec.y)
    except Exception:  # noqa: BLE001
        return fx, fy


def _rect_tuple(rect: pymupdf.Rect) -> tuple[float, float, float, float]:
    """矩形 → (x0, y0, x1, y1) 元组。"""
    box = pymupdf.Rect(rect).normalize()
    return float(box.x0), float(box.y0), float(box.x1), float(box.y1)


def _safe_page(doc: pymupdf.Document, page_index: int) -> pymupdf.Page | None:
    """按页序号取页对象，越界或取页失败时返回 None。"""
    try:
        if doc is None or doc.is_closed:
            return None
        if page_index < 0 or page_index >= doc.page_count:
            return None
        return doc[page_index]
    except Exception:  # noqa: BLE001
        return None


# ======================================================================
# 标记（marker）读写
# ======================================================================
def _marker_bytes(info: dict) -> bytes:
    """把标记字典序列化为一行 PDF 注释（纯 ASCII）。"""
    payload = json.dumps(info, ensure_ascii=True, sort_keys=True)
    return MARKER_PREFIX + payload.encode("ascii", "replace") + b"\n"


def parse_marker(data: bytes) -> dict | None:
    """从内容流字节中解析对象标记；没有标记或解析失败返回 None。"""
    if not data or not data.startswith(MARKER_PREFIX):
        return None
    end = data.find(b"\n")
    line = data[len(MARKER_PREFIX):] if end < 0 else data[len(MARKER_PREFIX):end]
    try:
        info = json.loads(line.decode("ascii", "ignore"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(info, dict):
        return None
    if not info.get("id"):
        return None
    bbox = info.get("bbox")
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return None
    try:
        for value in bbox:
            float(value)
    except (TypeError, ValueError):
        return None
    return info


def split_stream(data: bytes) -> tuple[dict | None, bytes]:
    """把内容流拆成 (标记, 正文)；没有标记时返回 (None, 原字节)。

    正文去掉了标记行（保留原始内容，供平移包装与再次写入使用）。
    """
    info = parse_marker(data)
    if info is None:
        return None, data
    end = data.find(b"\n")
    if end < 0:
        return info, b""
    return info, data[end + 1:]


def tag_overlay_stream(
    doc: pymupdf.Document,
    xref: int,
    *,
    kind: str,
    rect_base: Sequence[float],
    label: str = "",
    overlay_id: str | None = None,
    text: str | None = None,
    font_label: str | None = None,
    fontsize: float | None = None,
    color: str | None = None,
    bold: bool | None = None,
    italic: bool | None = None,
    opacity: float | None = None,
    hidden: bool | None = None,
    locked: bool | None = None,
    shape: dict | None = None,
) -> str:
    """给内容流写入（或更新）对象标记，返回对象唯一标识；失败返回空字符串。

    Args:
        doc: 文档。
        xref: 内容流 xref。
        kind: 对象类型（``text`` / ``image`` / ``shape``）。
        rect_base: 对象包围盒（未旋转页面坐标）。
        label: 人类可读说明（如 ``文字：xxx``）。
        overlay_id: 指定对象 id（不传则沿用流里已有 id 或新建 uuid）。
        text: 文字对象原文（仅 kind="text" 有意义；旧标记可能没有）。
        font_label / fontsize / color / bold / italic / opacity: 文字样式元数据。
        hidden / locked: 显隐 / 锁定状态。
        shape: 图形对象（kind="shape"）的归一化矢量数据（可缩放重绘）。
    """
    try:
        data = doc.xref_stream(int(xref))
    except Exception:  # noqa: BLE001 - 不是流或对象已失效
        return ""
    existing, body = split_stream(data)
    oid = overlay_id or (str(existing.get("id")) if existing else "") or uuid.uuid4().hex
    box = pymupdf.Rect(*[float(v) for v in rect_base[:4]]).normalize()
    info = {
        "id": oid,
        "kind": str(kind or OVERLAY_TEXT),
        "bbox": [round(float(box.x0), 3), round(float(box.y0), 3),
                 round(float(box.x1), 3), round(float(box.y1), 3)],
        "label": str(label or ""),
    }
    if text is not None:
        info["text"] = str(text)
    if font_label is not None:
        info["font_label"] = str(font_label)
    if fontsize is not None:
        info["fontsize"] = round(_safe_float(fontsize, 14.0), 2)
    if color is not None:
        info["color"] = str(color)
    if bold is not None:
        info["bold"] = bool(bold)
    if italic is not None:
        info["italic"] = bool(italic)
    if opacity is not None:
        info["opacity"] = round(_safe_opacity(opacity), 3)
    if hidden is not None:
        info["hidden"] = bool(hidden)
    if locked is not None:
        info["locked"] = bool(locked)
    if shape is not None:
        info["shape"] = shape
    try:
        doc.update_stream(int(xref), _marker_bytes(info) + body)
    except Exception:  # noqa: BLE001
        return ""
    return oid


def content_xrefs(page: pymupdf.Page) -> list[int]:
    """返回页面内容流 xref 列表（失败时返回空列表）。"""
    try:
        return [int(x) for x in page.get_contents()]
    except Exception:  # noqa: BLE001
        return []


def tag_new_overlay(
    page: pymupdf.Page,
    before_xrefs: Iterable[int],
    *,
    kind: str,
    rect_base: Sequence[float],
    label: str = "",
    **extra,
) -> str:
    """在一次插入操作之后，为新增的内容流写入标记。

    Args:
        page: 目标页面。
        before_xrefs: 插入前 ``content_xrefs(page)`` 的结果。
        kind: 对象类型。
        rect_base: 对象包围盒（未旋转页面坐标）。
        label: 人类可读说明。
        extra: 透传给 :func:`tag_overlay_stream` 的额外标记字段（文字内容、样式等）。

    Returns:
        新对象 id；没有新增内容流或写入失败时返回空字符串。
    """
    before = {int(x) for x in before_xrefs}
    added = [x for x in content_xrefs(page) if x not in before]
    if not added:
        return ""
    try:
        doc = page.parent
    except Exception:  # noqa: BLE001
        return ""
    return tag_overlay_stream(doc, added[-1], kind=kind, rect_base=rect_base, label=label, **extra)


def reassign_marker_ids(doc: pymupdf.Document, page_index: int) -> int:
    """为某页所有带对象标记的内容流分配新的对象 id（复制页面后调用）。

    复制页面得到的副本内容流里仍带着原页的 marker id；若副本与原页共用同一个 id，
    两个页面的“对象身份”就会重复。复制完成后调用本函数重新分配 id，
    其余字段（类型 / 包围盒 / 说明）保持不变。

    Args:
        doc: 文档。
        page_index: 页序号（0 基）。

    Returns:
        重新分配了 id 的内容流数量（没有标记或失败时返回 0）。
    """
    page = _safe_page(doc, page_index)
    if page is None:
        return 0
    changed = 0
    for xref in content_xrefs(page):
        try:
            data = doc.xref_stream(int(xref))
        except Exception:  # noqa: BLE001
            continue
        info, body = split_stream(data)
        if not info:
            continue
        new_info = dict(info)
        new_info["id"] = uuid.uuid4().hex
        try:
            doc.update_stream(int(xref), _marker_bytes(new_info) + body)
        except Exception:  # noqa: BLE001
            continue
        changed += 1
    return changed


# ======================================================================
# 扫描可移动对象
# ======================================================================
def _annot_kind_label(annot: pymupdf.Annot, raw_type: str) -> tuple[str, str]:
    """批注 → (kind, 中文说明)。"""
    mapping = {
        "Highlight": ("highlight", "高亮"),
        "Ink": ("ink", "手绘"),
        "Square": ("rect", "矩形"),
        "Circle": ("ellipse", "椭圆"),
        "Line": ("line", "直线/箭头"),
        "Text": ("note", "便签"),
    }
    kind, label = mapping.get(raw_type, ("annot", raw_type or "批注"))
    try:
        info = annot.info or {}
    except Exception:  # noqa: BLE001
        info = {}
    content = str(info.get("content") or "").strip()
    if kind == "note" and content:
        label = f"便签：{_clip_label(content, 16)}"
    elif kind == "highlight" and content:
        label = f"高亮：{_clip_label(content, 16)}"
    return kind, label


def _clip_label(text: str, limit: int = 16) -> str:
    """把过长的说明文字截断为单行。"""
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def _safe_float(value: object, default: float = 0.0) -> float:
    """把任意值安全转换为 float；失败返回默认值。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_opacity(value: object) -> float:
    """把标记里的透明度字段安全地夹取到 0~1。"""
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 1.0


def _read_annot_flags(doc: pymupdf.Document, xref: int) -> int:
    """读取批注 ``/F`` 标志位（不存在或解析失败返回 0）。"""
    try:
        kind, value = doc.xref_get_key(int(xref), "F")
    except Exception:  # noqa: BLE001
        return 0
    text = str(value or "").strip()
    try:
        return int(text)
    except ValueError:
        return 0


def _annot_hidden(doc: pymupdf.Document, annot: pymupdf.Annot) -> bool:
    """批注是否被隐藏（Hidden 或 NoView 任一置位）。"""
    try:
        flags = _read_annot_flags(doc, int(annot.xref))
    except Exception:  # noqa: BLE001
        return False
    return bool(flags & (ANNOT_FLAG_HIDDEN | ANNOT_FLAG_NO_VIEW))


def _annot_locked(doc: pymupdf.Document, annot: pymupdf.Annot) -> bool:
    """批注是否被锁定（Locked 置位）。"""
    try:
        flags = _read_annot_flags(doc, int(annot.xref))
    except Exception:  # noqa: BLE001
        return False
    return bool(flags & ANNOT_FLAG_LOCKED)


def list_movable_objects(doc: pymupdf.Document, page_index: int) -> list[MovableObject]:
    """列出某页上所有可移动对象（内容流 overlay 在前，批注在后）。

    Args:
        doc: 文档。
        page_index: 页序号（0 基）。

    Returns:
        对象列表；页序号越界或读取失败时返回空列表。
    """
    page = _safe_page(doc, page_index)
    if page is None:
        return []
    objects: list[MovableObject] = []

    # 1) 内容流 overlay（本软件插入的文字框 / 图片）
    for xref in content_xrefs(page):
        try:
            data = doc.xref_stream(xref)
        except Exception:  # noqa: BLE001 - 损坏或已失效的流直接跳过
            continue
        info = parse_marker(data)
        if not info:
            continue
        ident = str(info.get("id") or "")
        if not ident:
            continue
        try:
            base_box = pymupdf.Rect(*[float(v) for v in info.get("bbox")]).normalize()
        except Exception:  # noqa: BLE001
            continue
        kind = str(info.get("kind") or OVERLAY_TEXT)
        label = str(info.get("label") or "") or ("图片" if kind == OVERLAY_IMAGE else "文字")
        hit_strokes: tuple = ()
        if kind == OVERLAY_SHAPE:
            shape_data = info.get("shape")
            shape_drawings = shape_data.get("drawings") if isinstance(shape_data, dict) else None
            if (isinstance(shape_drawings, list) and shape_drawings
                    and not _drawings_have_fill(shape_drawings, base_box)):
                hit_strokes = _shape_hit_strokes(shape_drawings, page, base_box)
        objects.append(
            MovableObject(
                key=(SOURCE_OVERLAY, page_index, ident),
                page_index=page_index,
                kind=kind,
                label=label,
                rect=_rect_tuple(to_display_rect(page, base_box)),
                source=SOURCE_OVERLAY,
                ident=ident,
                xref=int(xref),
                hidden=bool(info.get("hidden")),
                locked=bool(info.get("locked")),
                text=str(info.get("text") or ""),
                font_label=str(info.get("font_label") or ""),
                fontsize=_safe_float(info.get("fontsize")),
                color=str(info.get("color") or ""),
                bold=bool(info.get("bold")),
                italic=bool(info.get("italic")),
                opacity=_safe_opacity(info.get("opacity")),
                hit_strokes=hit_strokes,
            )
        )

    # 2) 本软件插入的批注
    try:
        annots = list(page.annots())
    except Exception:  # noqa: BLE001 - 文档损坏时读不到批注
        annots = []
    for annot in annots:
        try:
            info = annot.info or {}
        except Exception:  # noqa: BLE001
            continue
        if not annotations.is_own_mark(info.get("title")):
            continue
        try:
            raw_type = str(annot.type[1])
        except Exception:  # noqa: BLE001
            raw_type = ""
        if raw_type == "Popup":
            continue
        try:
            base_box = pymupdf.Rect(annot.rect)
        except Exception:  # noqa: BLE001 - 个别损坏批注读不到矩形
            continue
        if base_box.is_empty or base_box.is_infinite:
            continue
        kind, label = _annot_kind_label(annot, raw_type)
        uid = annotations.annot_uid(doc, annot)
        object_xref = int(annot.xref)
        objects.append(
            MovableObject(
                key=(SOURCE_ANNOT, page_index, uid or f"xref:{object_xref}"),
                page_index=page_index,
                kind=kind,
                label=label,
                rect=_rect_tuple(to_display_rect(page, base_box)),
                source=SOURCE_ANNOT,
                ident=uid,
                xref=object_xref,
                hidden=_annot_hidden(doc, annot),
                locked=_annot_locked(doc, annot),
            )
        )
    return objects


def _overlap_ratio(inner: pymupdf.Rect, outer: pymupdf.Rect) -> float:
    """``inner`` 与 ``outer`` 的交集面积占 ``inner`` 面积的比例（0~1）。

    退化矩形（零宽 / 零高的线段，例如页脚横线）没有面积：只要整段都落在
    ``outer`` 内（含 0.5pt 容差）就视为完全覆盖，避免同一线段同时作为
    overlay 对象与“原有图形”重复出现。
    """
    if inner.is_empty or outer.is_empty:
        # 零面积矩形不被 is_empty 之外的判断当空：仅在真正无尺寸时按退化处理
        pass
    if inner.is_infinite or outer.is_infinite:
        return 0.0
    inner_area = float(inner.get_area())
    if inner_area <= 1e-9:
        if (inner.x0 >= outer.x0 - 0.5 and inner.x1 <= outer.x1 + 0.5
                and inner.y0 >= outer.y0 - 0.5 and inner.y1 <= outer.y1 + 0.5):
            return 1.0
        return 0.0
    if outer.get_area() <= 1e-9:
        return 0.0
    inter = inner & outer
    if inter.is_empty:
        return 0.0
    return float(inter.get_area()) / inner_area


def _covered_by(box: pymupdf.Rect, rects: Sequence[pymupdf.Rect], ratio: float = 0.6) -> bool:
    """``box`` 是否被 ``rects`` 中某个矩形覆盖到 ``ratio`` 以上。"""
    return any(_overlap_ratio(box, rect) >= ratio for rect in rects)


# ======================================================================
# 原有矢量图形（矩形 / 表格 / 线条等）
# ======================================================================
def _rect_distance(a: pymupdf.Rect, b: pymupdf.Rect) -> float:
    """两矩形之间的最短距离（相交 / 接触时为 0）。"""
    dx = max(0.0, max(float(a.x0), float(b.x0)) - min(float(a.x1), float(b.x1)))
    dy = max(0.0, max(float(a.y0), float(b.y0)) - min(float(a.y1), float(b.y1)))
    return (dx * dx + dy * dy) ** 0.5


def _drawing_bbox(drawing: dict) -> pymupdf.Rect | None:
    """取一个 drawing 的包围盒（失败返回 None）。"""
    try:
        box = pymupdf.Rect(drawing.get("rect")).normalize()
    except Exception:  # noqa: BLE001
        return None
    if box.is_infinite:
        return None
    if box.width <= 0.0 and box.height <= 0.0 and not (drawing.get("items") or []):
        return None
    return box


def _page_annot_rects(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """当前页所有批注的矩形（未旋转页面坐标；读取失败返回空列表）。

    PyMuPDF 1.28 的 ``get_drawings()`` 会连带返回批注的外观绘制；这些绘制属于批注
    对象本身，既不能混入“原有图形”分组（否则表格里的高亮外观会被并进表格组），
    也不能作为原有图形列出。
    """
    rects: list[pymupdf.Rect] = []
    try:
        annots = list(page.annots() or [])
    except Exception:  # noqa: BLE001 - 批注读取失败按没有批注处理
        return rects
    for annot in annots:
        try:
            box = pymupdf.Rect(annot.rect).normalize()
        except Exception:  # noqa: BLE001
            continue
        if not box.is_empty and not box.is_infinite:
            rects.append(box)
    return rects


def _overlay_shape_rects(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """本软件 overlay 图形对象（``kind="shape"`` 标记流）的当前包围盒列表。

    ``Page.get_drawings()`` 会把本软件自己重绘 / 新建的 overlay 图形一并返回，
    但它们属于 overlay 对象本身，不是“页面原有图形”。若不排除，把原有图形移动到
    与另一原有图形相邻（距离 ≤ :data:`SHAPE_GROUP_TOLERANCE`）后，重绘出的 overlay
    图形会与原图形被并查集并成一组，后续定位 / 重绘会把整组（含已移动的 overlay
    图形）再画一遍，出现“幽灵图形”与跨组包围盒错乱（见 BUG-2）。

    标记里的 ``bbox`` 即该 overlay 图形的当前位置（新建时为目标矩形，移动 / 缩放时
    同步更新），坐标与 ``get_drawings()`` 一致（均为未旋转页面坐标）。

    Returns:
        包围盒列表；读取失败返回空列表。
    """
    try:
        doc = page.parent
    except Exception:  # noqa: BLE001 - 页面已失效
        return []
    if doc is None:
        return []
    rects: list[pymupdf.Rect] = []
    for xref in content_xrefs(page):
        try:
            data = doc.xref_stream(int(xref))
        except Exception:  # noqa: BLE001 - 不是流 / 对象已失效
            continue
        info = parse_marker(data)
        if not info or str(info.get("kind") or "") != OVERLAY_SHAPE:
            continue
        try:
            box = pymupdf.Rect(*[float(v) for v in info.get("bbox")]).normalize()
        except Exception:  # noqa: BLE001 - 标记 bbox 异常：忽略该对象
            continue
        if box.is_infinite:
            continue
        rects.append(box)
    return rects


def _is_page_background_drawing(drawing: dict, page: pymupdf.Page) -> bool:
    """判断一个 ``get_drawings()`` 图形是否为“整页背景矩形”（如 DOCX 转 PDF 的白底）。

    这类背景``type='f'``、单个矩形、纯填充无描边、不透明，且覆盖页面绝大部分
    （≥90% 宽高）。它必须排除在“原有图形”之外：否则会与页面上所有表格 / 横线
    相交并把它们并成整页一组；拖动 / 缩放重绘时背景被按新包围盒重画（或随图形
    升到顶层），把框内原有文字整片盖住（表现为文字被覆盖 / 消失）。
    """
    if not isinstance(drawing, dict):
        return False
    if str(drawing.get("type") or "").strip().lower() != "f":
        return False
    if drawing.get("color"):
        return False  # 有描边：不是纯背景
    fill = drawing.get("fill")
    if not fill:
        return False
    if drawing.get("fill_opacity") is not None:
        if _safe_opacity(drawing.get("fill_opacity")) < 0.99:
            return False
    items = drawing.get("items") or []
    if len(items) != 1 or not items[0] or str(items[0][0]) != "re":
        return False
    box = _drawing_bbox(drawing)
    if box is None:
        return False
    try:
        mb = pymupdf.Rect(page.mediabox)
    except Exception:  # noqa: BLE001 - 页面失效
        return False
    pw, ph = float(mb.width), float(mb.height)
    if pw <= 1.0 or ph <= 1.0:
        return False
    return (
        float(box.width) >= pw * 0.9
        and float(box.height) >= ph * 0.9
        and float(box.x0) <= float(mb.x0) + pw * 0.05
        and float(box.y0) <= float(mb.y0) + ph * 0.05
        and float(box.x1) >= float(mb.x1) - pw * 0.05
        and float(box.y1) >= float(mb.y1) - ph * 0.05
    )


def _is_normalized_background_drawing(drawing: dict) -> bool:
    """判断 overlay 标记里保存的归一化图形项是否为整页白底（兼容旧版本保存的文档）。

    旧版本把整页白底连同表格 / 横线一起保存进了 ``shape.drawings``：白色纯填充、
    占满整个组包围盒（归一化坐标 0~1）。重绘时排除它即可让已损坏的文档在再次缩放
    后恢复正常显示。
    """
    if not isinstance(drawing, dict):
        return False
    if str(drawing.get("type") or "").strip().lower() != "f":
        return False
    if drawing.get("color"):
        return False
    fill = drawing.get("fill")
    try:
        rgb = [float(c) for c in list(fill or [])[:3]]
    except (TypeError, ValueError):
        return False
    if len(rgb) < 3 or any(c < 0.97 for c in rgb):
        return False
    if drawing.get("fill_opacity") is not None:
        if _safe_opacity(drawing.get("fill_opacity")) < 0.99:
            return False
    items = drawing.get("items") or []
    if len(items) != 1 or not items[0] or str(items[0][0]) != "re":
        return False
    item = items[0]
    try:
        x0, y0, x1, y1 = (float(item[1]), float(item[2]), float(item[3]), float(item[4]))
    except (IndexError, TypeError, ValueError):
        return False
    return x0 <= 0.02 and y0 <= 0.02 and x1 >= 0.98 and y1 >= 0.98


def _page_shape_groups(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, list[dict]]]:
    """把 ``page.get_drawings()`` 的矢量图形按“包围盒相交 / 接触”合并成组。

    整页背景矩形（:func:`_is_page_background_drawing`）只用于连通分组、不进入组的
    图形数据与组包围盒，避免它被选中 / 重绘时盖住原有文字（见该函数说明）。

    Returns:
        ``[(组包围盒（未旋转页面坐标）, [drawing dict, ...]), ...]``，按 (y0, x0) 排序；
        读取失败返回空列表。批注外观绘制与本软件 overlay 图形会被跳过（它们分别归属
        批注对象 / overlay 对象本身）。
    """
    try:
        raw = list(page.get_drawings() or [])
    except Exception:  # noqa: BLE001 - 图形提取失败按“没有原有图形”处理
        return []
    annot_rects = _page_annot_rects(page)
    overlay_shape_rects = _overlay_shape_rects(page)
    entries: list[tuple[pymupdf.Rect, dict, bool]] = []
    for drawing in raw:
        if not isinstance(drawing, dict):
            continue
        if not (drawing.get("items") or []):
            continue
        box = _drawing_bbox(drawing)
        if box is None:
            continue
        if annot_rects and _covered_by(box, annot_rects, ratio=0.8):
            continue  # 批注外观：不是页面原有图形
        if overlay_shape_rects and _covered_by(box, overlay_shape_rects, ratio=0.9):
            continue  # 本软件 overlay 图形：不是页面原有图形（避免与实际相邻的组被并组）
        entries.append((box, drawing, _is_page_background_drawing(drawing, page)))
    if not entries:
        return []
    count = len(entries)
    parent = list(range(count))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        root_l, root_r = find(left), find(right)
        if root_l != root_r:
            parent[root_r] = root_l

    tolerance = float(SHAPE_GROUP_TOLERANCE)
    for i in range(count):
        box_i = entries[i][0]
        for j in range(i + 1, count):
            if _rect_distance(box_i, entries[j][0]) <= tolerance:
                union(i, j)
    groups: dict[int, list[int]] = {}
    for index in range(count):
        groups.setdefault(find(index), []).append(index)
    result: list[tuple[pymupdf.Rect, list[dict]]] = []
    for indices in groups.values():
        indices.sort()
        content = [i for i in indices if not entries[i][2]]
        if not content:
            continue  # 整页背景单成一组：不属于可选择的原有图形
        boxes = [entries[i][0] for i in content]
        merged = pymupdf.Rect(
            min(b.x0 for b in boxes), min(b.y0 for b in boxes),
            max(b.x1 for b in boxes), max(b.y1 for b in boxes),
        )
        result.append((merged, [entries[i][1] for i in content]))
    result.sort(key=lambda item: (round(item[0].y0, 2), round(item[0].x0, 2)))
    return result


def _describe_drawings(drawings: Sequence[dict]) -> str:
    """按图形构成给出一句可读说明（表格 / 矩形 / 线条 / 图形）。"""
    rects = 0
    lines = 0
    curves = 0
    for drawing in drawings:
        for item in drawing.get("items") or []:
            if not item:
                continue
            tag = str(item[0])
            if tag in ("re", "qu"):
                rects += 1
            elif tag == "l":
                lines += 1
            elif tag == "c":
                curves += 1
    if rects >= 1 and lines >= 1:
        return "表格"
    if rects == 0 and curves == 0 and lines >= 1:
        return "线条"
    if rects == 1 and lines == 0 and curves == 0:
        return "矩形"
    if rects > 1 and lines == 0 and curves == 0:
        return "矩形组合"
    return "图形"


def _numeric_items(drawing: dict) -> list[tuple]:
    """把 ``get_drawings()`` 的 items 转成纯数值元组（绝对坐标）。"""
    out: list[tuple] = []
    for item in drawing.get("items") or []:
        if not item:
            continue
        tag = str(item[0])
        try:
            if tag == "re":
                r = pymupdf.Rect(item[1]).normalize()
                out.append(("re", float(r.x0), float(r.y0), float(r.x1), float(r.y1)))
            elif tag == "l":
                p1, p2 = item[1], item[2]
                out.append(("l", float(p1.x), float(p1.y), float(p2.x), float(p2.y)))
            elif tag == "qu":
                q = item[1]
                out.append((
                    "qu", float(q.ul.x), float(q.ul.y), float(q.ur.x), float(q.ur.y),
                    float(q.ll.x), float(q.ll.y), float(q.lr.x), float(q.lr.y),
                ))
            elif tag == "c":
                p1, p2, p3, p4 = item[1], item[2], item[3], item[4]
                out.append((
                    "c", float(p1.x), float(p1.y), float(p2.x), float(p2.y),
                    float(p3.x), float(p3.y), float(p4.x), float(p4.y),
                ))
        except Exception:  # noqa: BLE001 - 个别非法路径项跳过
            continue
    return out


def _segments_from_items(
    items: Sequence[tuple], width: float, mapper
) -> list[tuple[float, float, float, float]]:
    """把一组路径项转成可命中线段列表（坐标经 ``mapper(x, y)`` 映射）。

    规则：
    - ``l``（直线段）：线段本身；
    - ``re``（矩形）：细条（宽或高 ≤ 2pt + 线宽，常见于表格线的填充细矩形）取中心线；
      大矩形只取四条边框（内部空白不算命中）；
    - ``qu``（四边形）：四条边；
    - ``c``（三次贝塞尔）：采样 8 段折线近似。
    """
    segs: list[tuple[float, float, float, float]] = []
    pad = 2.0 + min(4.0, max(0.0, float(width or 0.0)))
    for item in items:
        tag = str(item[0])
        try:
            if tag == "re":
                x0, y0, x1, y1 = (float(item[1]), float(item[2]), float(item[3]), float(item[4]))
                if x1 < x0:
                    x0, x1 = x1, x0
                if y1 < y0:
                    y0, y1 = y1, y0
                ax0, ay0 = mapper(x0, y0)
                ax1, ay1 = mapper(x1, y1)
                tw, th = abs(ax1 - ax0), abs(ay1 - ay0)
                if th <= pad or tw <= pad:
                    if th <= pad and tw > pad:
                        cy = (ay0 + ay1) / 2.0
                        segs.append((ax0, cy, ax1, cy))
                    elif tw <= pad and th > pad:
                        cx = (ax0 + ax1) / 2.0
                        segs.append((cx, ay0, cx, ay1))
                    else:
                        cx, cy = (ax0 + ax1) / 2.0, (ay0 + ay1) / 2.0
                        segs.append((cx, cy, cx, cy))
                else:
                    segs.append((ax0, ay0, ax1, ay0))
                    segs.append((ax1, ay0, ax1, ay1))
                    segs.append((ax1, ay1, ax0, ay1))
                    segs.append((ax0, ay1, ax0, ay0))
            elif tag == "l":
                ax0, ay0 = mapper(float(item[1]), float(item[2]))
                ax1, ay1 = mapper(float(item[3]), float(item[4]))
                segs.append((ax0, ay0, ax1, ay1))
            elif tag == "qu" and len(item) >= 10:
                pts = [mapper(float(item[i]), float(item[i + 1])) for i in (1, 3, 5, 7)]
                for index in range(4):
                    p, q = pts[index], pts[(index + 1) % 4]
                    segs.append((p[0], p[1], q[0], q[1]))
            elif tag == "c" and len(item) >= 10:
                p0 = mapper(float(item[1]), float(item[2]))
                p1 = mapper(float(item[3]), float(item[4]))
                p2 = mapper(float(item[5]), float(item[6]))
                p3 = mapper(float(item[7]), float(item[8]))
                prev = p0
                for step in range(1, 9):
                    t = step / 8.0
                    mt = 1.0 - t
                    bx = mt ** 3 * p0[0] + 3 * mt * mt * t * p1[0] + 3 * mt * t * t * p2[0] + t ** 3 * p3[0]
                    by = mt ** 3 * p0[1] + 3 * mt * mt * t * p1[1] + 3 * mt * t * t * p2[1] + t ** 3 * p3[1]
                    segs.append((prev[0], prev[1], bx, by))
                    prev = (bx, by)
        except Exception:  # noqa: BLE001
            continue
    return segs


def _drawings_have_fill(drawings: Sequence[dict], bbox: pymupdf.Rect | None = None) -> bool:
    """图形组是否包含“实质填充”的可见区域（填充形状内部也可命中 / 框选）。

    只把占包围盒面积 ≥ 12% 的非白色填充视为实心图形：表格线常以很细的填充矩形
    表示（面积占比极小），带白色背景的整页图形也不应让整页任意空白都能被点中。
    """
    if bbox is None:
        return False
    total = float(bbox.width) * float(bbox.height)
    if total <= 1e-9:
        return False

    def drawing_area(drawing: dict) -> float:
        rect = drawing.get("rect")
        if rect is not None:
            try:
                box = pymupdf.Rect(rect)
                return max(0.0, float(box.width) * float(box.height))
            except Exception:  # noqa: BLE001
                pass
        # 归一化图形数据：按各路径项在包围盒内的相对坐标估算面积
        min_u = min_v = float("inf")
        max_u = max_v = float("-inf")
        for item in drawing.get("items") or []:
            if not item:
                continue
            tag = str(item[0])
            try:
                if tag in ("re", "l"):
                    xs, ys = [float(item[1]), float(item[3])], [float(item[2]), float(item[4])]
                elif tag in ("qu", "c"):
                    xs = [float(v) for v in item[1:9:2]]
                    ys = [float(v) for v in item[2:9:2]]
                else:
                    continue
            except Exception:  # noqa: BLE001
                continue
            min_u, max_u = min(min_u, min(xs)), max(max_u, max(xs))
            min_v, max_v = min(min_v, min(ys)), max(max_v, max(ys))
        if min_u == float("inf"):
            return 0.0
        return max(0.0, (max_u - min_u) * (max_v - min_v)) * total

    for drawing in drawings or []:
        if not isinstance(drawing, dict):
            continue
        fill = drawing.get("fill")
        if fill is None:
            continue
        try:
            vals = [float(v) for v in fill]
        except (TypeError, ValueError):
            continue
        if vals and min(vals[:3]) < 0.95 and drawing_area(drawing) >= 0.12 * total:
            return True
    return False


def _shape_hit_strokes(
    drawings: Sequence[dict], page: pymupdf.Page, bbox: pymupdf.Rect | None = None
) -> tuple:
    """计算一组图形的可命中笔画线段（显示坐标）；``bbox`` 给出时 drawings 为归一化数据。"""
    try:
        rotated = int(page.rotation)
    except Exception:  # noqa: BLE001
        rotated = 0
    matrix = page.rotation_matrix if rotated else None
    height = float(page.mediabox.height) if matrix is not None else 0.0

    if bbox is None:
        def mapper(x: float, y: float) -> tuple[float, float]:
            if matrix is None:
                return x, y
            pt = pymupdf.Point(x, y) * matrix
            return float(pt.x), float(pt.y)
        source_items = None
    else:
        bx0, by0, bw, bh = float(bbox.x0), float(bbox.y0), float(bbox.width), float(bbox.height)

        def mapper(u: float, v: float) -> tuple[float, float]:  # type: ignore[misc]
            x, y = bx0 + u * bw, by0 + v * bh
            if matrix is None:
                return x, y
            pt = pymupdf.Point(x, y) * matrix
            return float(pt.x), float(pt.y)
        source_items = "normalized"

    segs: list[tuple[float, float, float, float]] = []
    for drawing in drawings or []:
        if not isinstance(drawing, dict):
            continue
        width = _safe_float(drawing.get("width"), 0.0) or 0.0
        if source_items is None:
            items = _numeric_items(drawing)
        else:
            items = []
            for item in drawing.get("items") or []:
                if not item:
                    continue
                tag = str(item[0])
                try:
                    if tag == "re":
                        items.append(("re", float(item[1]), float(item[2]), float(item[3]), float(item[4])))
                    elif tag == "l":
                        items.append(("l", float(item[1]), float(item[2]), float(item[3]), float(item[4])))
                    elif tag == "qu":
                        items.append(("qu",) + tuple(float(v) for v in item[1:9]))
                    elif tag == "c":
                        items.append(("c",) + tuple(float(v) for v in item[1:9]))
                except Exception:  # noqa: BLE001
                    continue
        segs.extend(_segments_from_items(items, width, mapper))
    return tuple(segs)


def _point_segment_distance(px: float, py: float, seg: Sequence[float]) -> float:
    """点到线段的距离（线段为 ``(x0, y0, x1, y1)``）。"""
    x0, y0, x1, y1 = float(seg[0]), float(seg[1]), float(seg[2]), float(seg[3])
    dx, dy = x1 - x0, y1 - y0
    length_sq = dx * dx + dy * dy
    if length_sq <= 1e-12:
        return ((px - x0) ** 2 + (py - y0) ** 2) ** 0.5
    t = ((px - x0) * dx + (py - y0) * dy) / length_sq
    t = max(0.0, min(1.0, t))
    return ((px - (x0 + t * dx)) ** 2 + (py - (y0 + t * dy)) ** 2) ** 0.5


def _near_strokes(strokes: Sequence[Sequence[float]], px: float, py: float, tolerance: float) -> bool:
    """点是否落在任一笔画线段的容差范围内。"""
    for seg in strokes:
        if _point_segment_distance(px, py, seg) <= tolerance:
            return True
    return False


def list_source_objects(doc: pymupdf.Document, page_index: int) -> list[MovableObject]:
    """列出该页的**原有内容**对象：原有文字行 + 原有图片 + 原有矢量图形。

    这些对象不是持久化标记，而是每次即时从页面内容提取（保存 / 重开文档后依然
    能重新扫出来）；因此 ``ident`` 由内容位置推导，文档变化导致找不到时选区自动失效。

    - 原有文字行：来自 :func:`text_edit.extract_text_lines`，``kind="text"``，
      字段 ``text`` / ``font_label`` / ``fontsize`` / ``color`` 供“改文字”与拖动重写使用；
    - 原有图片：来自 ``Page.get_image_info(xrefs=True)``，``kind="image"``，
      ``xref`` 指向图片 XObject（拖动 / 删除后重新插入时按它取像素）；
    - 原有矢量图形（矩形 / 表格 / 线条等）：来自 ``Page.get_drawings()``，
      ``kind="shape"``；包围盒相交或接触（容差 :data:`SHAPE_GROUP_TOLERANCE`）的
      drawing 合并为一组（如表格外框 + 内部横线 = 一个“原有表格”对象）。

    被本软件 overlay 覆盖（同一位置）的文字 / 图片 / 图形会被排除，避免“新对象 +
    原内容”重复选中同一段内容。

    Args:
        doc: 文档。
        page_index: 页序号（0 基）。

    Returns:
        对象列表；页序号越界或提取失败时返回空列表。
    """
    page = _safe_page(doc, page_index)
    if page is None:
        return []
    known = list_movable_objects(doc, page_index)
    text_overlay_rects = [
        to_base_rect(page, obj.rect) for obj in known
        if obj.source == SOURCE_OVERLAY and obj.kind == OVERLAY_TEXT
    ]
    image_overlay_rects = [
        to_base_rect(page, obj.rect) for obj in known
        if obj.source == SOURCE_OVERLAY and obj.kind == OVERLAY_IMAGE
    ]
    objects: list[MovableObject] = []

    # 1) 原有文字（按自然段：同一段落的多行合并为一个对象，框选 / 改字 / 拖动都按段）
    try:
        lines = text_edit.extract_text_paragraphs(page, page_index)
    except Exception:  # noqa: BLE001 - 文字提取失败按“没有原有文字”处理
        lines = []
    for line in lines:
        text = str(line.text or "")
        if not text.strip():
            continue
        try:
            base_box = pymupdf.Rect(*[float(v) for v in line.bbox[:4]]).normalize()
        except Exception:  # noqa: BLE001
            continue
        if base_box.width < 1.0 or base_box.height < 1.0:
            continue
        if _covered_by(base_box, text_overlay_rects):
            continue
        ident = f"t:{base_box.x0:.1f}:{base_box.y0:.1f}:{len(text)}"
        objects.append(
            MovableObject(
                key=(SOURCE_TEXT, page_index, ident),
                page_index=page_index,
                kind=OVERLAY_TEXT,
                label=f"原有文字：{_clip_label(text)}",
                rect=_rect_tuple(to_display_rect(page, base_box)),
                source=SOURCE_TEXT,
                ident=ident,
                xref=0,
                font_label=text_edit.suggest_font_label(line.font, line.flags, text),
                fontsize=float(line.size or 0.0),
                color=str(line.color or "#000000"),
                text=text,
            )
        )

    # 2) 原有图片
    try:
        infos = list(page.get_image_info(xrefs=True) or [])
    except Exception:  # noqa: BLE001 - 读取图片信息失败按“没有原有图片”处理
        infos = []
    seen: dict[int, int] = {}
    for info in infos:
        if not isinstance(info, dict):
            continue
        try:
            xref = int(info.get("xref") or 0)
            base_box = pymupdf.Rect(*[float(v) for v in info.get("bbox")[:4]]).normalize()
        except Exception:  # noqa: BLE001
            continue
        if xref <= 0 or base_box.width < 1.0 or base_box.height < 1.0:
            continue
        if _covered_by(base_box, image_overlay_rects):
            continue
        seq = seen.get(xref, 0)
        seen[xref] = seq + 1
        ident = f"i:{xref}:{seq}"
        objects.append(
            MovableObject(
                key=(SOURCE_IMAGE, page_index, ident),
                page_index=page_index,
                kind=OVERLAY_IMAGE,
                label="原有图片",
                rect=_rect_tuple(to_display_rect(page, base_box)),
                source=SOURCE_IMAGE,
                ident=ident,
                xref=xref,
            )
        )

    # 3) 原有矢量图形（矩形 / 表格 / 线条等，按相交 / 接触分组合并）
    overlay_rects = [
        to_base_rect(page, obj.rect) for obj in known if obj.source == SOURCE_OVERLAY
    ]
    # 批注（本软件与第三方）的外观绘制也可能被 get_drawings() 一并返回：它们属于
    # 批注对象本身，不能当作“原有图形”重复列出（否则高亮 / 手绘会多出一个图形对象）。
    annot_rects = _page_annot_rects(page)
    seen_groups: dict[str, int] = {}
    for group_box, drawings in _page_shape_groups(page):
        if group_box.width <= 0.0 and group_box.height <= 0.0:
            continue
        if _covered_by(group_box, overlay_rects):
            continue  # 已被本软件 overlay 覆盖：不重复选中
        if _covered_by(group_box, annot_rects):
            continue  # 批注外观：归批注对象本身，不重复列为原有图形
        base_ident = f"s:{group_box.x0:.1f}:{group_box.y0:.1f}"
        seq = seen_groups.get(base_ident, 0)
        seen_groups[base_ident] = seq + 1
        ident = f"{base_ident}:{seq}"
        objects.append(
            MovableObject(
                key=(SOURCE_SHAPE, page_index, ident),
                page_index=page_index,
                kind=OVERLAY_SHAPE,
                label=f"原有图形：{_describe_drawings(drawings)}",
                rect=_rect_tuple(to_display_rect(page, group_box)),
                source=SOURCE_SHAPE,
                ident=ident,
                xref=0,
                hit_strokes=(() if _drawings_have_fill(drawings, group_box)
                             else _shape_hit_strokes(drawings, page)),
            )
        )
    return objects


def list_selectable_objects(doc: pymupdf.Document, page_index: int) -> list[MovableObject]:
    """“选择”工具的可选中对象全集：新建 overlay + 本软件批注 + 原有文字 / 图片 / 图形。

    新建对象与批注排在前面（命中优先级更高，见 :func:`hit_test`）。
    """
    return list_movable_objects(doc, page_index) + list_source_objects(doc, page_index)


def hit_test(objects: Sequence[MovableObject], point: Sequence[float],
             tolerance: float = HIT_TOLERANCE) -> MovableObject | None:
    """返回包含该点（含容差）的对象。

    命中优先级：新建对象 / 批注（``overlay`` / ``annot``）优先于文档原有内容
    （原有文字行 / 原有图片）；同一优先级内多个对象重叠时取面积最小者（更精确的命中）。
    """
    px, py = float(point[0]), float(point[1])
    best: MovableObject | None = None
    best_area = 0.0
    fallback: MovableObject | None = None
    fallback_area = 0.0
    for obj in objects:
        if getattr(obj, "hidden", False):
            continue
        x0, y0, x1, y1 = obj.rect
        if px < x0 - tolerance or px > x1 + tolerance:
            continue
        if py < y0 - tolerance or py > y1 + tolerance:
            continue
        strokes = getattr(obj, "hit_strokes", ()) or ()
        if strokes and getattr(obj, "kind", "") == OVERLAY_SHAPE:
            # 图形对象（原有表格 / 线条 / overlay 图形）只在线条笔画附近命中：
            # 表格单元格内部的空白处不算命中，点空白不会选中 / 拖动整个表格
            if not _near_strokes(strokes, px, py, tolerance + 0.75):
                continue
        area = max(1e-6, (x1 - x0) * (y1 - y0))
        if getattr(obj, "source", "") in ORIG_SOURCES:
            if fallback is None or area <= fallback_area + 1e-9:
                fallback, fallback_area = obj, area
        elif best is None or area <= best_area + 1e-9:
            best, best_area = obj, area
    return best if best is not None else fallback


def is_editable_text_object(obj: object) -> bool:
    """该对象是否为可双击“改文字”的文字对象（新建文字框 / 原有文字行）。

    只认两类：新建文字框（``SOURCE_OVERLAY`` 且 ``kind == OVERLAY_TEXT``）与
    原有文字行（``SOURCE_TEXT``）；隐藏对象不可命中。

    Args:
        obj: 待判断的对象（可为 None）。

    Returns:
        是否可作为双击改字目标。
    """
    if obj is None or getattr(obj, "hidden", False):
        return False
    source = getattr(obj, "source", "")
    if source == SOURCE_TEXT:
        return True
    return source == SOURCE_OVERLAY and getattr(obj, "kind", "") == OVERLAY_TEXT


def hit_text_object(
    objects: Sequence[MovableObject],
    point: Sequence[float],
    tolerance: float = HIT_TOLERANCE,
) -> MovableObject | None:
    """在点附近寻找可编辑文字对象，忽略高亮 / 批注 / 图片 / 图形等非文字遮挡。

    与 :func:`hit_test` 不同：这里完全不看非文字对象的命中优先级，只要点击位置有
    可编辑文字（哪怕上面盖着高亮、批注、图片或图形包围盒）就返回该文字对象。
    新建文字框（``SOURCE_OVERLAY`` + ``OVERLAY_TEXT``）优先于底下的原有文字行
    （``SOURCE_TEXT``）；同一优先级内取面积最小者（更精确的命中）。

    Args:
        objects: 候选对象（通常来自 :func:`list_movable_objects` / :func:`list_selectable_objects`）。
        point: 指针位置（显示坐标 pt）。
        tolerance: 命中容差（pt）。

    Returns:
        命中的文字对象；附近没有可编辑文字时返回 None。
    """
    px, py = float(point[0]), float(point[1])
    best_overlay: MovableObject | None = None
    best_overlay_area = 0.0
    best_source: MovableObject | None = None
    best_source_area = 0.0
    for obj in objects or []:
        if not is_editable_text_object(obj):
            continue
        try:
            raw_rect = obj.rect
        except Exception:  # noqa: BLE001 - 缺 rect / 属性读取异常的对象安全跳过
            continue
        if raw_rect is None:
            continue
        try:
            values = [float(v) for v in tuple(raw_rect)[:4]]
        except (TypeError, ValueError):
            continue
        if len(values) < 4:
            continue
        x0, y0, x1, y1 = values
        if px < x0 - tolerance or px > x1 + tolerance:
            continue
        if py < y0 - tolerance or py > y1 + tolerance:
            continue
        area = max(1e-6, (x1 - x0) * (y1 - y0))
        if getattr(obj, "source", "") == SOURCE_TEXT:
            if best_source is None or area <= best_source_area + 1e-9:
                best_source, best_source_area = obj, area
        else:
            if best_overlay is None or area <= best_overlay_area + 1e-9:
                best_overlay, best_overlay_area = obj, area
    return best_overlay if best_overlay is not None else best_source


def _segment_hits_box(seg: Sequence[float], bx0: float, by0: float, bx1: float, by1: float) -> bool:
    """线段 ``(x0, y0, x1, y1)`` 是否与矩形相交（Liang-Barsky 裁剪）。"""
    sx0, sy0, sx1, sy1 = float(seg[0]), float(seg[1]), float(seg[2]), float(seg[3])
    dx, dy = sx1 - sx0, sy1 - sy0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, sx0 - bx0), (dx, bx1 - sx0), (-dy, sy0 - by0), (dy, by1 - sy0)):
        if abs(p) < 1e-12:
            if q < 0:
                return False
            continue
        r = q / p
        if p < 0:
            if r > t1:
                return False
            if r > t0:
                t0 = r
        else:
            if r < t0:
                return False
            if r < t1:
                t1 = r
    return t0 <= t1


def objects_in_rect(objects: Sequence[MovableObject], rect: Sequence[float]) -> list[MovableObject]:
    """返回与给定矩形（显示坐标）相交 / 接触的所有对象。

    零宽 / 零高的退化包围盒（例如原有页脚横线）没有面积，``Rect.intersects`` 会把
    它们当成空矩形而漏掉；这里统一用坐标区间重叠判断，保证线段状图形也能被框选。
    图形对象（表格 / 线条）若带可命中笔画，则只有选框真正碰到某条笔画线时才被选中
    （只框住表格内部的空白区域不会选中整张表）。
    """
    box = pymupdf.Rect(*[float(v) for v in rect[:4]]).normalize()
    if box.is_empty and box.width <= 0.0 and box.height <= 0.0:
        return []
    bx0, by0, bx1, by1 = float(box.x0), float(box.y0), float(box.x1), float(box.y1)
    hits: list[MovableObject] = []
    for obj in objects:
        if getattr(obj, "hidden", False):
            continue
        x0, y0, x1, y1 = [float(v) for v in obj.rect[:4]]
        x0, x1 = min(x0, x1), max(x0, x1)
        y0, y1 = min(y0, y1), max(y0, y1)
        if bx0 > x1 or bx1 < x0 or by0 > y1 or by1 < y0:
            continue
        strokes = getattr(obj, "hit_strokes", ()) or ()
        if strokes and getattr(obj, "kind", "") == OVERLAY_SHAPE:
            if not any(_segment_hits_box(seg, bx0, by0, bx1, by1) for seg in strokes):
                continue
        hits.append(obj)
    return hits


def find_object(objects: Sequence[MovableObject], key: tuple) -> MovableObject | None:
    """按 key 在列表里查找对象。"""
    for obj in objects:
        if obj.key == key:
            return obj
    return None


# ======================================================================
# 平移
# ======================================================================
def clamp_delta(doc: pymupdf.Document, objects: Sequence[MovableObject],
                dx: float, dy: float) -> tuple[float, float]:
    """把位移裁剪到“所有对象都留在各自页面内”的范围。

    多个对象（可能跨页、跨不同旋转角）必须使用**同一个**位移，因此取各对象允许区间的
    交集；交集为空（例如某个对象比页面还大）时该方向不做位移。
    """
    fx, fy = float(dx), float(dy)
    if not objects:
        return 0.0, 0.0
    low_x, high_x = float("-inf"), float("inf")
    low_y, high_y = float("-inf"), float("inf")
    for obj in objects:
        page = _safe_page(doc, obj.page_index)
        if page is None:
            continue
        try:
            rect = page.rect
            width, height = float(rect.width), float(rect.height)
        except Exception:  # noqa: BLE001
            continue
        x0, y0, x1, y1 = obj.rect
        low_x = max(low_x, -x0)
        high_x = min(high_x, width - x1)
        low_y = max(low_y, -y0)
        high_y = min(high_y, height - y1)
    if low_x > high_x:
        cx = 0.0
    else:
        cx = min(max(fx, low_x), high_x)
    if low_y > high_y:
        cy = 0.0
    else:
        cy = min(max(fy, low_y), high_y)
    # 边界处的浮点误差：被裁剪后的残余位移小于可见阈值时直接归零，
    # 否则每次方向键 / 拖动都会产生一步“什么都没变”的撤销步
    if abs(cx) < MOVE_EPS:
        cx = 0.0
    if abs(cy) < MOVE_EPS:
        cy = 0.0
    return cx, cy


def _wrap_body(body: bytes, dx: float, dy: float) -> bytes:
    """用平移矩阵包装内容流正文。"""
    head = _WRAP_HEAD + (f"{dx:.4f} {dy:.4f} cm").encode("ascii") + b"\n"
    return head + body + _WRAP_TAIL


def _unwrap_body(body: bytes) -> tuple[bytes, float, float]:
    """还原被 :func:`_wrap_body` 包装过的正文。

    Returns:
        ``(原正文, 累计 dx, 累计 dy)``；其中位移已换算为**未旋转页面坐标**
        （y 轴向下），与标记里的 ``bbox`` 以及 :func:`move_objects` 的位移同一套约定。
    """
    if not body.startswith(_WRAP_HEAD) or not body.endswith(_WRAP_TAIL):
        return body, 0.0, 0.0
    newline = body.find(b"\n")
    if newline <= 0:
        return body, 0.0, 0.0
    parts = body[:newline].split()
    if len(parts) != 8 or parts[0] != b"q" or parts[-1] != b"cm":
        return body, 0.0, 0.0
    try:
        cm_dx = float(parts[5])
        cm_dy = float(parts[6])
    except (TypeError, ValueError):
        return body, 0.0, 0.0
    inner = body[newline + 1: len(body) - len(_WRAP_TAIL)]
    # cm 使用 PDF 用户空间（y 轴向上）：换成页面坐标（y 轴向下）需取反
    return inner, cm_dx, -cm_dy


def _shift_pdf_array(doc: pymupdf.Document, xref: int, key: str, dx: float, dy: float) -> bool:
    """把批注对象里某个数值数组的坐标整体平移（递归处理嵌套数组）。"""
    try:
        kind, value = doc.xref_get_key(int(xref), key)
    except Exception:  # noqa: BLE001
        return False
    if kind != "array":
        return False
    tokens = str(value).strip()
    if not tokens.startswith("[") or not tokens.endswith("]"):
        return False
    body = tokens[1:-1].replace("[", " ").replace("]", " ")
    numbers: list[float] = []
    for token in body.split():
        try:
            numbers.append(float(token))
        except ValueError:
            return False
    if len(numbers) < 2 or len(numbers) % 2 != 0:
        return False
    for index in range(0, len(numbers), 2):
        numbers[index] += dx
        numbers[index + 1] += dy
    text = "[" + " ".join(repr(round(v, 4)) for v in numbers) + "]"
    try:
        doc.xref_set_key(int(xref), key, text)
    except Exception:  # noqa: BLE001
        return False
    return True


def _move_overlay(doc: pymupdf.Document, page: pymupdf.Page, obj: MovableObject,
                  bdx: float, bdy: float) -> bool:
    """平移一个内容流 overlay（写入累计平移矩阵并同步标记里的 bbox）。

    标记里额外维护一个临时字段 ``ob``（初始未位移包围盒）：累计位移不为零时
    用它加上累计位移算出 ``bbox``，避免多步拖动累积舍入误差；位移回到原点时
    去掉该字段并把正文还原成未包装形式，使内容流字节与最初完全一致。
    """
    try:
        data = doc.xref_stream(int(obj.xref))
    except Exception:  # noqa: BLE001
        return False
    info, body = split_stream(data)
    if not info or str(info.get("id")) != obj.ident:
        return False  # xref 已不是该对象：跳过，避免误改其它内容
    try:
        bbox = [float(v) for v in info.get("bbox")]
    except Exception:  # noqa: BLE001
        return False
    inner, old_dx, old_dy = _unwrap_body(body)
    origin: list[float] | None = None
    stored = info.get("ob")
    if isinstance(stored, (list, tuple)) and len(stored) == 4:
        try:
            origin = [float(v) for v in stored]
        except (TypeError, ValueError):
            origin = None
    if origin is None:
        if abs(old_dx) < MOVE_EPS and abs(old_dy) < MOVE_EPS:
            origin = list(bbox)
        else:
            origin = [round(bbox[0] - old_dx, 3), round(bbox[1] - old_dy, 3),
                      round(bbox[2] - old_dx, 3), round(bbox[3] - old_dy, 3)]
    new_dx, new_dy = old_dx + bdx, old_dy + bdy
    if abs(new_dx) < MOVE_EPS:
        new_dx = 0.0
    if abs(new_dy) < MOVE_EPS:
        new_dy = 0.0
    new_info = dict(info)
    if new_dx == 0.0 and new_dy == 0.0:
        # 累计位移回到原点：还原成未包装正文 + 初始 bbox（去掉临时字段），
        # 使内容流字节与拖动前完全一致（commit_live_edit 据此判定“未改变”）
        wrapped = inner
        new_info["bbox"] = [round(v, 3) for v in origin]
        new_info.pop("ob", None)
    else:
        # PDF 用户空间 y 轴向上：未旋转页面坐标的 dy 在 cm 里取相反数
        wrapped = _wrap_body(inner, new_dx, -new_dy)
        new_info["bbox"] = [round(origin[0] + new_dx, 3), round(origin[1] + new_dy, 3),
                            round(origin[2] + new_dx, 3), round(origin[3] + new_dy, 3)]
        new_info["ob"] = [round(v, 3) for v in origin]
    try:
        doc.update_stream(int(obj.xref), _marker_bytes(new_info) + wrapped)
    except Exception:  # noqa: BLE001
        return False
    return True


def _move_annot(doc: pymupdf.Document, obj: MovableObject, bdx: float, bdy: float) -> bool:
    """平移一个本软件批注（直接改写 PDF 坐标数组，不重建外观流）。"""
    if abs(bdx) < MOVE_EPS and abs(bdy) < MOVE_EPS:
        return False  # 位移小于可见阈值：不算移动，避免边界处反复产生空撤销
    xref = int(obj.xref)
    # 再次校验身份，避免 xref 漂移后改到别的批注
    try:
        kind, value = doc.xref_get_key(xref, "T")
        title = str(value) if kind == "string" else ""
    except Exception:  # noqa: BLE001
        return False
    if not annotations.is_own_mark(title):
        return False
    if obj.ident:
        try:
            annot = _find_annot(doc, obj.page_index, xref)
        except Exception:  # noqa: BLE001
            annot = None
        if annot is None:
            return False
        if annotations.annot_uid(doc, annot) != obj.ident:
            return False
    # PDF 用户空间 y 轴向上
    pdf_dx, pdf_dy = bdx, -bdy
    changed = False
    for key in _ANNOT_SHIFT_KEYS:
        if _shift_pdf_array(doc, xref, key, pdf_dx, pdf_dy):
            changed = True
    return changed


def _find_annot(doc: pymupdf.Document, page_index: int, xref: int) -> pymupdf.Annot | None:
    """在指定页上按 xref 找批注对象。"""
    page = _safe_page(doc, page_index)
    if page is None:
        return None
    return _annot_on_page(page, xref)


def _annot_on_page(page: pymupdf.Page, xref: int) -> pymupdf.Annot | None:
    """在**给定页对象**上按 xref 找批注（调用方需保持 page 存活）。

    PyMuPDF 的 ``Annot`` 只对所属 ``Page`` 持有弱引用，一旦 Page 对象被回收，
    ``annot.set_colors()`` / ``annot.update()`` 等会抛 ``ReferenceError``。因此
    需要写回批注的调用方必须把 Page 保存在局部作用域里，再通过本函数取 annot。
    """
    try:
        for annot in page.annots():
            if int(annot.xref) == int(xref):
                return annot
    except Exception:  # noqa: BLE001
        return None
    return None


# ======================================================================
# 原有内容对象（原有文字行 / 原有图片）：定位、移动、删除
# ======================================================================
def _info_lines(info: object) -> list[text_edit.TextLineInfo]:
    """取文字信息包含的行列表（段落 → 各行；单行 → 自身）。"""
    sub = getattr(info, "lines", None)
    if sub:
        return list(sub)
    return [info] if info is not None else []


def find_source_text_line(doc: pymupdf.Document, obj: MovableObject):
    """按原有文字对象（``source == SOURCE_TEXT``）定位页面当前对应的文字（段落或行）。"""
    if obj is None or obj.source != SOURCE_TEXT:
        return None
    page = _safe_page(doc, obj.page_index)
    if page is None:
        return None
    base = to_base_rect(page, obj.rect)
    para = text_edit.find_paragraph(page, obj.text, base, obj.page_index)
    if para is not None:
        return para
    return text_edit.find_line(page, obj.text, base, obj.page_index)


def _tag_new_streams(
    doc: pymupdf.Document,
    page: pymupdf.Page,
    added_xrefs: Iterable[int],
    *,
    kind: str,
    rect_base: Sequence[float],
    label: str,
    **extra,
) -> str:
    """把本次操作新增的内容流（显式给出）合并成一条并写入对象标记，返回对象 id。

    只合并调用方明确指定的新流（新写入的文字 / 新插入的图片），绝不把 redaction
    重写出的原页面内容流混进来——否则移动 overlay 时会把原页面内容一起拖走。
    """
    current = {int(x) for x in content_xrefs(page)}
    added: list[int] = []
    seen: set[int] = set()
    for raw in added_xrefs:
        xref = int(raw)
        if xref in current and xref not in seen:
            seen.add(xref)
            added.append(xref)
    if not added:
        return ""
    # PyMuPDF 在已有内容的页面上写入新内容时，会额外在页首 / 新内容前插入只含
    # ``q`` / ``Q`` 的图形状态包装流，真正的新内容流在它们之后。必须排除这些
    # 包装流再合并：若把页首的 ``q`` 当作 primary，合并后的新内容会留在页面最前，
    # 被原页面内容（如整页白底）盖住，表现为“拖动后文字消失但还能提取 / 编辑”。
    content: list[int] = []
    for xref in added:
        try:
            body = bytes(doc.xref_stream(int(xref)) or b"").strip()
        except Exception:  # noqa: BLE001
            body = b""
        if body in (b"q", b"Q"):
            continue
        content.append(xref)
    if not content:
        content = added
    primary = content[0]
    if len(content) > 1:
        # 多条新增内容流（例如多行文字）合并成一条，作为同一个对象移动 / 删除；
        # 包装流保持原位，合并流留在原页面内容之后（顶层显示）。
        try:
            merged = b"\n".join(bytes(doc.xref_stream(int(x)) or b"") for x in content)
            doc.update_stream(int(primary), merged)
        except Exception:  # noqa: BLE001
            return ""
        drop = {int(x) for x in content[1:]}
        remaining = [x for x in content_xrefs(page) if int(x) not in drop]
        _set_page_contents(doc, page, remaining)
    return tag_overlay_stream(
        doc, primary, kind=kind, rect_base=rect_base, label=label, **extra
    )


def _restore_font_resources(
    doc: pymupdf.Document,
    page: pymupdf.Page,
    snapshot: tuple[int | None, list[tuple[str, str, str, str]]] | None,
    names: Iterable[str],
) -> int:
    """从页面资源快照里只补回指定名字的 ``/Font`` 条目（redaction 后复用原字体用）。"""
    if not snapshot or not names:
        return 0
    res_xref, entries = snapshot
    wanted = {str(name) for name in names if name}
    if not wanted:
        return 0
    filtered = [
        entry for entry in entries
        if entry and entry[0] == "Font" and str(entry[1]) in wanted
    ]
    if not filtered:
        return 0
    return pdfres.restore_page_resources(doc, page, (res_xref, filtered))


def _write_replay_stream(
    doc: pymupdf.Document,
    page: pymupdf.Page,
    stroke: text_edit.ReplayStroke,
    *,
    base_rect: pymupdf.Rect,
    obj: MovableObject,
) -> bool:
    """把一条无损重放流追加到页面并打上 overlay 文字标记。"""
    xref = pdfres.append_content_stream(doc, page, stroke.data)
    if not xref:
        return False
    oid = tag_overlay_stream(
        doc, xref, kind=OVERLAY_TEXT, rect_base=base_rect,
        label=f"文字：{_clip_label(obj.text)}", text=obj.text,
        font_label=obj.font_label or "", fontsize=float(obj.fontsize or 0.0),
        color=str(obj.color or ""), bold=False, italic=False, opacity=1.0,
    )
    return bool(oid)


def _merge_replay_strokes(strokes: Sequence[text_edit.ReplayStroke]) -> text_edit.ReplayStroke:
    """把多行重放流合并成一条（同一段落的多行作为一个对象写回）。"""
    data = b"".join(stroke.data for stroke in strokes)
    resources = tuple(sorted({name for stroke in strokes for name in stroke.resources}))
    return text_edit.ReplayStroke(data=data, resources=resources)


def _move_source_text(
    doc: pymupdf.Document, page: pymupdf.Page, obj: MovableObject, bdx: float, bdy: float
) -> bool:
    """移动原有文字（段落 / 行）：删原位置文字 → 新位置按原样貌重写 → 打 overlay 标记。

    重写优先级：
    1. **无损字形重放**（Identity-H 嵌入式字体）：复用原字体资源、按原始字形 id 与
       基线坐标逐字写回，渲染与原文逐像素一致且毫秒级完成（段落内各行逐行重放后合并）；
    2. **内置 / 未嵌入字体**：redaction 后补回原字体资源条目，直接用原资源名重写；
    3. 其余情况退回“嵌入全新系统字体”的通用重写路径。
    """
    info = find_source_text_line(doc, obj)
    if info is None:
        return False
    sub_lines = _info_lines(info)
    base = to_base_rect(page, obj.rect)
    new_base = pymupdf.Rect(base.x0 + bdx, base.y0 + bdy, base.x1 + bdx, base.y1 + bdy)
    extra = dict(
        text=obj.text, font_label=obj.font_label or "",
        fontsize=float(obj.fontsize or 0.0), color=str(obj.color or ""),
        bold=False, italic=False, opacity=1.0,
    )
    label = f"文字：{_clip_label(obj.text)}"
    # 1) 无损字形重放（段落：逐行重放后合并为一条流）
    offsets = [(bdx, bdy) for _ in sub_lines]
    strokes = text_edit.replay_text_lines(page, sub_lines, offsets)
    if strokes and all(stroke is not None for stroke in strokes):
        combined = _merge_replay_strokes([stroke for stroke in strokes if stroke is not None])
        snapshot = pdfres.snapshot_page_resources(doc, page)
        if not text_edit.redact_text_lines(page, sub_lines):
            raise RuntimeError("移动原有文字失败：无法删除原位置文字")
        _restore_font_resources(doc, page, snapshot, combined.resources)
        if not _write_replay_stream(doc, page, combined, base_rect=new_base, obj=obj):
            raise RuntimeError("移动原有文字失败：写入重放内容流失败")
        return True
    # 2) 内置 / 未嵌入字体：复用页面原字体资源
    matched = text_edit.match_font_resource(page, sub_lines[0])
    if matched is not None and matched[1] in ("n/a", ""):
        snapshot = pdfres.snapshot_page_resources(doc, page)
        if not text_edit.redact_text_lines(page, sub_lines):
            raise RuntimeError("移动原有文字失败：无法删除原位置文字")
        _restore_font_resources(doc, page, snapshot, {matched[0]})
        added: list[int] = []
        for sub in sub_lines:
            added.extend(
                text_edit.draw_text_line(page, sub, bdx, bdy, fontname=matched[0]) or []
            )
        if not added:
            return False
        return bool(_tag_new_streams(
            doc, page, added, kind=OVERLAY_TEXT, rect_base=new_base, label=label, **extra
        ))
    # 3) 通用重写：嵌入全新字体资源（避免复用已被 subset_fonts 裁剪的旧子集）
    added = []
    for sub in sub_lines:
        added.extend(
            text_edit.move_text_line(page, sub, bdx, bdy, font_label=obj.font_label or None) or []
        )
    if not added:
        return False
    return bool(_tag_new_streams(
        doc, page, added, kind=OVERLAY_TEXT, rect_base=new_base, label=label, **extra
    ))


def _pixmap_add_mask(
    doc: pymupdf.Document, pix: pymupdf.Pixmap, mask_value: str
) -> pymupdf.Pixmap | None:
    """把 xref 形式的蒙版图（/SMask 或显式 /Mask）合成为 ``pix`` 的 alpha 通道。"""
    mask_xref = int(pdfres._ref_xref(mask_value) or 0)
    if mask_xref <= 0:
        return None
    try:
        mask = pymupdf.Pixmap(doc, mask_xref)
        if mask.width != pix.width or mask.height != pix.height:
            return None
        if mask.n != 1 or getattr(mask, "alpha", 0):
            mask = pymupdf.Pixmap(pymupdf.csGRAY, mask)
        return pymupdf.Pixmap(pix, mask)
    except Exception:  # noqa: BLE001
        return None


def _pixmap_color_key_mask(
    doc: pymupdf.Document, xref: int, pix: pymupdf.Pixmap, mask_text: str
) -> pymupdf.Pixmap | None:
    """按 ``/Mask`` 颜色键数组生成 alpha 通道（匹配颜色键的像素为透明）。

    颜色键格式 ``[min1 max1 ... minN maxN]``（N 为颜色分量数）；命中（所有分量都落在
    对应区间内）的像素 alpha=0，其余 alpha=255。
    """
    try:
        body = str(mask_text or "").strip()
        if body.startswith("[") and body.endswith("]"):
            body = body[1:-1]
        numbers = [float(token) for token in body.split()]
    except Exception:  # noqa: BLE001
        return None
    components = int(getattr(pix, "n", 0) or 0)
    if components <= 0 or len(numbers) < 2 * components:
        return None
    scale = 1.0
    try:
        bp_kind, bp_value = doc.xref_get_key(int(xref), "BitsPerComponent")
        if bp_kind in ("int", "float"):
            bpc = int(float(bp_value))
            if 1 <= bpc < 8:
                scale = 255.0 / float((1 << bpc) - 1)
    except Exception:  # noqa: BLE001
        scale = 1.0
    ranges = [
        (numbers[2 * i] * scale - 1e-6, numbers[2 * i + 1] * scale + 1e-6)
        for i in range(components)
    ]
    try:
        samples = pix.samples
        total = pix.width * pix.height
        if len(samples) < total * components:
            return None
        alpha = bytearray(total)
        for index in range(total):
            base = index * components
            transparent = True
            for c in range(components):
                value = samples[base + c]
                low, high = ranges[c]
                if value < low or value > high:
                    transparent = False
                    break
            alpha[index] = 0 if transparent else 255
        gray = pymupdf.Pixmap(pymupdf.csGRAY, pix.width, pix.height, bytes(alpha), 0)
        return pymupdf.Pixmap(pix, gray)
    except Exception:  # noqa: BLE001
        return None


def _source_image_pixmap(doc: pymupdf.Document, xref: int) -> pymupdf.Pixmap | None:
    """取图片 XObject 的像素（统一成 DeviceRGB，保留透明通道）；失败返回 None。

    不能只用 ``pymupdf.Pixmap(doc, xref)``：它只返回图片的基础采样，**不含** PDF
    透明蒙版——``/SMask``（灰度软蒙版）或 ``/Mask``（颜色键数组 / 显式蒙版图）。
    直接重贴会把原本透明的区域画成不透明黑底。这里先取基础像素并统一成
    DeviceRGB，再把蒙版合成成 alpha 通道（``Pixmap(base, mask)`` → n=4）；
    ``insert_image(pixmap=...)`` 重插后 MuPDF 会自动写出对应的 /SMask。
    """
    try:
        xref = int(xref)
        pix = pymupdf.Pixmap(doc, xref)
    except Exception:  # noqa: BLE001
        return None
    try:
        cs = pix.colorspace
        if cs is None:
            return None
        if getattr(pix, "alpha", 0):
            # 非常规：基础像素已自带 alpha。仅接受已是 RGB+alpha 的情形
            if cs.name == pymupdf.csRGB.name and pix.n == 4:
                return pix
            return None
        if cs.n != 3 or cs.name != pymupdf.csRGB.name:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    except Exception:  # noqa: BLE001
        return None
    # 1) /SMask 软蒙版（优先级最高）
    try:
        kind, value = doc.xref_get_key(xref, "SMask")
    except Exception:  # noqa: BLE001
        kind, value = "null", "null"
    if kind == "xref":
        return _pixmap_add_mask(doc, pix, value)
    if kind not in ("null", ""):
        return None  # 结构异常的 SMask：宁可失败也不丢透明
    # 2) /Mask：颜色键数组或显式蒙版图
    try:
        mkind, mvalue = doc.xref_get_key(xref, "Mask")
    except Exception:  # noqa: BLE001
        mkind, mvalue = "null", "null"
    if mkind == "array":
        return _pixmap_color_key_mask(doc, xref, pix, mvalue)
    if mkind == "xref":
        return _pixmap_add_mask(doc, pix, mvalue)
    return pix


def _redact_image(doc: pymupdf.Document, page: pymupdf.Page, base_rect: pymupdf.Rect) -> bool:
    """用 redaction 移除指定矩形内的图片（保留文字与线条，不动带标记的 overlay 流）。

    注意：``protect_marked_streams`` 的致命失败（摘流 / 暂存失败）直接向上抛，由上层
    事务回滚；只有 redaction 本身异常才返回 False。
    """
    with pdfres.protect_marked_streams(doc, page):
        try:
            page.add_redact_annot(pymupdf.Rect(base_rect), fill=False)
            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_REMOVE,
                graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                text=pymupdf.PDF_REDACT_TEXT_NONE,
            )
        except Exception:  # noqa: BLE001 - 文档异常时由调用方统一提示
            return False
    return True


def _move_source_image(
    doc: pymupdf.Document, page: pymupdf.Page, obj: MovableObject, bdx: float, bdy: float
) -> bool:
    """移动原有图片：redaction 移除原位置图片 → 在新位置重新插入并打 overlay 标记。"""
    pix = _source_image_pixmap(doc, obj.xref)
    if pix is None:
        return False
    base = to_base_rect(page, obj.rect)
    new_base = pymupdf.Rect(base.x0 + bdx, base.y0 + bdy, base.x1 + bdx, base.y1 + bdy)
    if not _redact_image(doc, page, base):
        return False
    before = content_xrefs(page)
    try:
        new_xref = page.insert_image(
            new_base, pixmap=pix, keep_proportion=False, overlay=True
        )
    except Exception:  # noqa: BLE001
        return False
    if isinstance(new_xref, (int, float)):
        annotations.force_device_rgb(doc, int(new_xref))
    added = [x for x in content_xrefs(page) if x not in set(before)]
    return bool(
        _tag_new_streams(
            doc, page, added,
            kind=OVERLAY_IMAGE, rect_base=new_base, label="图片", opacity=1.0,
        )
    )


def _finish_dashes(value: object) -> str | None:
    """把 ``get_drawings()`` 的 dashes 字符串转成 ``Shape.finish`` 接受的格式。"""
    text = str(value or "").strip()
    if not text or text.startswith("[]"):
        return None
    if "] " in text:
        pattern, phase = text.split("]", 1)
        inner = " ".join(pattern.strip("[ ").split())
        if not inner:
            return None
        suffix = phase.strip() or "0"
        return f"[{inner}] {suffix}"
    return text


def _normalize_drawings(drawings: Sequence[dict], bbox: pymupdf.Rect) -> list[dict]:
    """把 ``get_drawings()`` 的结果转成相对 ``bbox`` 归一化（0~1）的可序列化数据。

    归一化后的图形数据保存在 overlay 标记的 ``"shape"`` 字段里：移动只平移包围盒、
    缩放按新包围盒重新映射坐标重绘（线宽 / 样式保持不变），因此同一份数据可用于
    任意大小的重绘。
    """
    width = float(bbox.width)
    height = float(bbox.height)

    def nx(value: object) -> float:
        if width <= 1e-6:
            return 0.5
        return round((_safe_float(value) - float(bbox.x0)) / width, 5)

    def ny(value: object) -> float:
        if height <= 1e-6:
            return 0.5
        return round((_safe_float(value) - float(bbox.y0)) / height, 5)

    def color_or_none(value: object) -> list[float] | None:
        if not value:
            return None
        try:
            return [round(float(c), 4) for c in list(value)[:3]]
        except Exception:  # noqa: BLE001
            return None

    def opacity_or_none(value: object) -> float | None:
        if value is None:
            return None
        return round(_safe_opacity(value), 4)

    out: list[dict] = []
    for drawing in drawings:
        if not isinstance(drawing, dict):
            continue
        items: list[list] = []
        for item in drawing.get("items") or []:
            if not item:
                continue
            tag = str(item[0])
            try:
                if tag == "re":
                    r = pymupdf.Rect(item[1]).normalize()
                    orientation = int(item[2]) if len(item) > 2 else 1
                    items.append(["re", nx(r.x0), ny(r.y0), nx(r.x1), ny(r.y1), orientation])
                elif tag == "l":
                    p1, p2 = item[1], item[2]
                    items.append(["l", nx(p1.x), ny(p1.y), nx(p2.x), ny(p2.y)])
                elif tag == "qu":
                    quad = item[1]
                    items.append([
                        "qu", nx(quad.ul.x), ny(quad.ul.y), nx(quad.ur.x), ny(quad.ur.y),
                        nx(quad.ll.x), ny(quad.ll.y), nx(quad.lr.x), ny(quad.lr.y),
                    ])
                elif tag == "c":
                    p1, p2, p3, p4 = item[1:5]
                    items.append([
                        "c", nx(p1.x), ny(p1.y), nx(p2.x), ny(p2.y),
                        nx(p3.x), ny(p3.y), nx(p4.x), ny(p4.y),
                    ])
            except Exception:  # noqa: BLE001 - 个别非法路径项跳过
                continue
        if not items:
            continue
        cap = drawing.get("lineCap")
        try:
            cap_int = int(cap[0]) if isinstance(cap, (list, tuple)) and cap else int(cap or 0)
        except Exception:  # noqa: BLE001
            cap_int = 0
        draw_type = str(drawing.get("type") or "").strip().lower()
        if draw_type not in ("f", "s", "fs"):
            draw_type = ""
        out.append({
            "type": draw_type,
            "fill": color_or_none(drawing.get("fill")),
            "color": color_or_none(drawing.get("color")),
            "width": round(max(0.0, _safe_float(drawing.get("width"), 0.0)), 4),
            "dashes": str(drawing.get("dashes") or ""),
            "lineCap": cap_int,
            "lineJoin": int(_safe_float(drawing.get("lineJoin"), 0.0)),
            "fill_opacity": opacity_or_none(drawing.get("fill_opacity")),
            "stroke_opacity": opacity_or_none(drawing.get("stroke_opacity")),
            "closePath": bool(drawing.get("closePath")),
            "even_odd": bool(drawing.get("even_odd")),
            "items": items,
        })
    return out


def _draw_shape_drawings(page: pymupdf.Page, drawings: Sequence[dict], bbox: pymupdf.Rect) -> bool:
    """按归一化图形数据在页面 ``bbox``（未旋转页面坐标）处重绘矢量图形。"""
    if not drawings:
        return False
    try:
        shape = page.new_shape()
    except Exception:  # noqa: BLE001
        return False
    width = float(bbox.width)
    height = float(bbox.height)

    def px(u: object) -> float:
        return float(bbox.x0) + float(u) * width

    def py(v: object) -> float:
        return float(bbox.y0) + float(v) * height

    drew = False
    for drawing in drawings:
        if not isinstance(drawing, dict):
            continue
        drawn = 0
        for item in drawing.get("items") or []:
            if not item:
                continue
            tag = str(item[0])
            try:
                if tag == "re":
                    shape.draw_rect(pymupdf.Rect(px(item[1]), py(item[2]),
                                                 px(item[3]), py(item[4])))
                    drawn += 1
                elif tag == "l":
                    shape.draw_line(
                        pymupdf.Point(px(item[1]), py(item[2])),
                        pymupdf.Point(px(item[3]), py(item[4])),
                    )
                    drawn += 1
                elif tag == "qu":
                    quad = pymupdf.Quad(
                        pymupdf.Point(px(item[1]), py(item[2])),
                        pymupdf.Point(px(item[3]), py(item[4])),
                        pymupdf.Point(px(item[5]), py(item[6])),
                        pymupdf.Point(px(item[7]), py(item[8])),
                    )
                    shape.draw_quad(quad)
                    drawn += 1
                elif tag == "c":
                    shape.draw_bezier(
                        pymupdf.Point(px(item[1]), py(item[2])),
                        pymupdf.Point(px(item[3]), py(item[4])),
                        pymupdf.Point(px(item[5]), py(item[6])),
                        pymupdf.Point(px(item[7]), py(item[8])),
                    )
                    drawn += 1
            except Exception:  # noqa: BLE001
                continue
        if drawn <= 0:
            continue
        fill = tuple(drawing["fill"]) if drawing.get("fill") else None
        color = tuple(drawing["color"]) if drawing.get("color") else None
        draw_type = str(drawing.get("type") or "").strip().lower()
        if draw_type in ("f", "s", "fs"):
            # 以原 drawing 的 type 为准：f=仅填充，s=仅描边，fs=填充+描边
            if "f" not in draw_type:
                fill = None
            if "s" not in draw_type:
                color = None
        if fill is None and color is None:
            # 旧标记（无 type 字段）且无颜色信息 / 异常数据：退回黑色描边
            color = (0.0, 0.0, 0.0)
        # 显式传 color（含 None）：PyMuPDF Shape.finish 默认按黑色 (0,0,0)、1pt 描边，
        # 仅填充图形（type='f'）若不传 color=None 会被多画一圈黑边
        kwargs: dict = {
            "lineCap": int(drawing.get("lineCap") or 0),
            "lineJoin": int(drawing.get("lineJoin") or 0),
            "closePath": bool(drawing.get("closePath")),
            "even_odd": bool(drawing.get("even_odd")),
            "color": color,
        }
        if fill is not None:
            kwargs["fill"] = fill
        if color is not None:
            kwargs["width"] = max(0.05, _safe_float(drawing.get("width"), 1.0) or 1.0)
            dashes = _finish_dashes(drawing.get("dashes"))
            if dashes:
                kwargs["dashes"] = dashes
            if drawing.get("stroke_opacity") is not None:
                kwargs["stroke_opacity"] = max(0.0, min(1.0, float(drawing["stroke_opacity"])))
        if fill is not None and drawing.get("fill_opacity") is not None:
            kwargs["fill_opacity"] = max(0.0, min(1.0, float(drawing["fill_opacity"])))
        try:
            shape.finish(**kwargs)
            drew = True
        except Exception:  # noqa: BLE001 - 单段样式失败不影响其它段
            continue
    if not drew:
        return False
    try:
        shape.commit(overlay=True)
    except Exception:  # noqa: BLE001
        return False
    return True


def _redact_line_art(doc: pymupdf.Document, page: pymupdf.Page,
                     boxes: Sequence[pymupdf.Rect], *, margin: float = 0.25) -> bool:
    """用 redaction 移除给定矩形范围内的矢量图形（保留文字与图片，不动带标记流）。

    使用 ``PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED`` 而不是 ``..._IF_COVERED``：
    ``get_drawings()`` 的组包围盒是**路径几何**范围，不含描边线宽与斜接延伸；线宽
    ≥1pt 的图形（如 1.5pt 边框）在 ``IF_COVERED`` 下只扩 ``width/2`` 才能完全覆盖，
    而扩太多又可能误删相邻图形组。图形组之间按 :data:`SHAPE_GROUP_TOLERANCE`（1pt）
    合并，因此用小于该容差的 ``margin`` 配合 IF_TOUCHED 恰好只移除该组自身。

    注意：``protect_marked_streams`` 的致命失败（摘流 / 暂存失败）直接向上抛，由上层
    事务回滚；只有 redaction 本身异常才返回 False。
    """
    targets = []
    for box in boxes or []:
        try:
            rect = pymupdf.Rect(box).normalize()
        except Exception:  # noqa: BLE001
            continue
        rect = pymupdf.Rect(rect.x0 - margin, rect.y0 - margin,
                            rect.x1 + margin, rect.y1 + margin)
        if rect.is_infinite:
            continue
        targets.append(rect)
    if not targets:
        return False
    with pdfres.protect_marked_streams(doc, page):
        try:
            for rect in targets:
                page.add_redact_annot(rect, fill=False)
            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_NONE,
                graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                text=pymupdf.PDF_REDACT_TEXT_NONE,
            )
        except Exception:  # noqa: BLE001 - 文档异常时由调用方统一提示
            return False
    return True


def _locate_shape_group(page: pymupdf.Page, obj: MovableObject
                        ) -> tuple[pymupdf.Rect, list[dict]] | None:
    """按对象当前包围盒在页面 drawings 中定位其图形组。"""
    base = to_base_rect(page, obj.rect)
    groups = _page_shape_groups(page)
    if not groups:
        return None
    best: tuple[pymupdf.Rect, list[dict]] | None = None
    best_ratio = 0.0
    for group_box, drawings in groups:
        if (abs(group_box.x0 - base.x0) <= 1.5 and abs(group_box.y0 - base.y0) <= 1.5
                and abs(group_box.x1 - base.x1) <= 1.5 and abs(group_box.y1 - base.y1) <= 1.5):
            return group_box, drawings
        ratio = _overlap_ratio(base, group_box)
        if ratio > best_ratio:
            best, best_ratio = (group_box, drawings), ratio
    if best is not None and best_ratio >= 0.6:
        return best
    return None


def _replace_stream_keep_position(
    doc: pymupdf.Document, page: pymupdf.Page, old_xref: int, new_xref: int
) -> None:
    """用新内容流替换旧流，并保持旧流在页面内容流列表中的绘制层级。

    图形重绘（缩放）默认会把新流追加到页面末尾（最顶层）。若图形原本在底层
    （如 adopt 后的背景色块 / 表格 / 横线），缩放后会突然盖到原有文字上面；
    这里按旧流所在位置放回新流，保持图形原有层级（底层仍在底层、顶层仍在顶层）。
    """
    try:
        old_id, new_id = int(old_xref), int(new_xref)
        current = [int(x) for x in content_xrefs(page)]
        if new_id not in current:
            return
        try:
            position = current.index(old_id)
        except ValueError:
            return
        remaining = [x for x in current if x not in (old_id, new_id)]
        insert_at = min(max(position, 0), len(remaining))
        ordered = remaining[:insert_at] + [new_id] + remaining[insert_at:]
        if ordered != current:
            _set_page_contents(doc, page, ordered)
    except Exception:  # noqa: BLE001 - 层级调整失败不影响图形本身存在
        return


def _redraw_shape_group(
    doc: pymupdf.Document,
    page: pymupdf.Page,
    drawings: Sequence[dict],
    source_bbox: pymupdf.Rect,
    target_rect: pymupdf.Rect,
    *,
    label: str = "图形",
    collected: list[int] | None = None,
) -> bool:
    """归一化图形组并在 ``target_rect`` 处重绘 + 打 overlay shape 标记。

    Args:
        collected: 可选列表；成功后把新内容流 xref 追加进去，供调用方调整层级。
    """
    normalized = _normalize_drawings(drawings, source_bbox)
    if not normalized:
        return False
    before = content_xrefs(page)
    if not _draw_shape_drawings(page, normalized, target_rect):
        return False
    added = [x for x in content_xrefs(page) if x not in before]
    if not added:
        return False
    new_xref = added[-1]
    oid = tag_overlay_stream(
        doc, new_xref, kind=OVERLAY_SHAPE, rect_base=target_rect, label=label,
        shape={"drawings": normalized},
    )
    if not oid:
        return False
    if collected is not None:
        collected.append(int(new_xref))
    return True


def _move_source_shape(
    doc: pymupdf.Document, page: pymupdf.Page, obj: MovableObject, bdx: float, bdy: float
) -> bool:
    """移动原有矢量图形组：redaction 移除原位图形 → 新位置重绘 → 打 overlay shape 标记。"""
    located = _locate_shape_group(page, obj)
    if located is None:
        return False
    group_box, drawings = located
    if not _redact_line_art(doc, page, [group_box]):
        return False
    target = pymupdf.Rect(group_box.x0 + bdx, group_box.y0 + bdy,
                          group_box.x1 + bdx, group_box.y1 + bdy)
    return _redraw_shape_group(doc, page, drawings, group_box, target, label="图形")


def _delete_source_object(doc: pymupdf.Document, obj: MovableObject) -> bool:
    """删除一个原有内容对象：原有文字行清空该行文字；原有图片移除该图片；原有图形移除该组。"""
    page = _safe_page(doc, obj.page_index)
    if page is None:
        return False
    if obj.source == SOURCE_TEXT:
        line = text_edit.find_line(page, obj.text, to_base_rect(page, obj.rect), obj.page_index)
        if line is None:
            return False
        return bool(text_edit.replace_text_line(page, line, ""))
    if obj.source == SOURCE_IMAGE:
        return _redact_image(doc, page, to_base_rect(page, obj.rect))
    if obj.source == SOURCE_SHAPE:
        located = _locate_shape_group(page, obj)
        if located is None:
            return False
        return _redact_line_art(doc, page, [located[0]])
    return False


def _adopt_page_group(
    doc: pymupdf.Document, page_index: int, group: Sequence[MovableObject]
) -> list[tuple[MovableObject, pymupdf.Rect]]:
    """批量把一页上的原有对象原地转成 overlay 对象，返回 ``[(旧对象, 原 base 矩形)]``。

    原有文字行合并为**一次** redaction 批量删除（每个行框不与其它行重叠时只需 1 个
    redaction 注释，整页 28 行 ~0.006s），随后逐行优先走“无损字形重放”写回原位置，
    不再为每行分别融合 / 解析内容流，也不再每行重新嵌入系统字体 — 整页批量转换
    约 15ms（此前逐行 ~200ms/行）。

    任一匹配到原文字行的对象在删除后重写失败都会抛出 ``RuntimeError``：调用方事务
    （``edit()`` / 实时编辑）负责整体回滚，绝不留下“原文字被删掉却没写回”的残页。
    """
    results: list[tuple[MovableObject, pymupdf.Rect]] = []
    page = _safe_page(doc, page_index)
    if page is None:
        return results
    text_targets = [o for o in group if o is not None and o.source == SOURCE_TEXT]
    image_targets = [o for o in group if o is not None and o.source == SOURCE_IMAGE]

    if text_targets:
        all_lines = text_edit.extract_text_lines(page, page_index)
        paragraphs = text_edit.paragraphs_from_lines(all_lines)
        # 每个待转换文字对象 → (对象, 定位到的信息, 原 base 矩形, 段内各行)
        matched: list[tuple[MovableObject, object, pymupdf.Rect, list[text_edit.TextLineInfo]]] = []
        for obj in text_targets:
            base = to_base_rect(page, obj.rect)
            para = text_edit.find_paragraph_in(paragraphs, obj.text, base)
            if para is not None:
                matched.append((obj, para, base, list(para.lines)))
                continue
            line = text_edit.find_line_in(all_lines, obj.text, base)
            if line is not None:
                matched.append((obj, line, base, [line]))
        if matched:
            # 段落按行展开后统一批量删除 + 逐行无损重放（保持原字形逐像素一致）
            flat_lines = [sub for item in matched for sub in item[3]]
            flat_offsets = [(0.0, 0.0) for _ in flat_lines]
            flat_strokes = text_edit.replay_text_lines(page, flat_lines, flat_offsets)
            entries = text_edit._font_entries(page)
            groups: list[tuple[MovableObject, object, pymupdf.Rect, list[text_edit.TextLineInfo],
                               list[text_edit.ReplayStroke | None], list[str]]] = []
            cursor = 0
            for obj, info, base, sub_lines in matched:
                count = len(sub_lines)
                sub_strokes = flat_strokes[cursor:cursor + count]
                reuse_name: list[str] = []
                for sub, stroke in zip(sub_lines, sub_strokes):
                    name = ""
                    if stroke is None:
                        found = text_edit.match_font_resource(page, sub, entries)
                        if found is not None and found[1] in ("n/a", ""):
                            name = found[0]
                    reuse_name.append(name)
                groups.append((obj, info, base, sub_lines, sub_strokes, reuse_name))
                cursor += count
            needed: set[str] = set()
            for entry in groups:
                for stroke, name in zip(entry[4], entry[5]):
                    if stroke is not None:
                        needed.update(stroke.resources)
                    elif name:
                        needed.add(name)
            snapshot = pdfres.snapshot_page_resources(doc, page) if needed else None
            if not text_edit.redact_text_lines(page, flat_lines, all_lines):
                raise RuntimeError("转换原有文字失败：无法删除原位置文字")
            if needed and snapshot is not None:
                _restore_font_resources(doc, page, snapshot, needed)
            needs_subset = False
            converted: list[tuple[MovableObject, pymupdf.Rect]] = []
            for obj, info, base, sub_lines, sub_strokes, reuse_name in groups:
                extra = dict(
                    text=obj.text, font_label=obj.font_label or "",
                    fontsize=float(obj.fontsize or 0.0), color=str(obj.color or ""),
                    bold=False, italic=False, opacity=1.0,
                )
                ok = False
                if sub_strokes and all(stroke is not None for stroke in sub_strokes):
                    combined = _merge_replay_strokes(
                        [stroke for stroke in sub_strokes if stroke is not None]
                    )
                    ok = _write_replay_stream(doc, page, combined, base_rect=base, obj=obj)
                    if ok and len(sub_strokes) > 1:
                        # 合并后的单条流替换掉被合并掉的流：_write_replay_stream 只挂一条流，
                        # 无需额外清理（每行一条 replay stream 已合并在同一条 data 中）
                        pass
                else:
                    added_all: list[int] = []
                    any_new_font = False
                    for sub, name in zip(sub_lines, reuse_name):
                        added = text_edit.draw_text_line(
                            page, sub, 0.0, 0.0,
                            font_label=obj.font_label or None,
                            fontname=name or None,
                        )
                        if added:
                            added_all.extend(added)
                            if not name:
                                any_new_font = True
                    if any_new_font:
                        needs_subset = True  # 走了“嵌入全新系统字体”的重写路径
                    if added_all:
                        ok = bool(_tag_new_streams(
                            doc, page, added_all, kind=OVERLAY_TEXT, rect_base=base,
                            label=f"文字：{_clip_label(obj.text)}", **extra,
                        ))
                if not ok:
                    raise RuntimeError(
                        f"转换原有文字失败：{_clip_label(obj.text)!r}"
                    )
                converted.append((obj, base))
            if needs_subset:
                annotations.subset_document_fonts(doc)
            results.extend(converted)

    for obj in image_targets:
        page = _safe_page(doc, page_index)
        if page is None:
            break
        base = to_base_rect(page, obj.rect)
        if _move_source_image(doc, page, obj, 0.0, 0.0):
            results.append((obj, base))

    # 原有矢量图形：整页所有待转换图形组合并成一次 redaction 移除，再逐组原地重绘
    shape_targets = [o for o in group if o is not None and o.source == SOURCE_SHAPE]
    if shape_targets:
        page = _safe_page(doc, page_index)
        if page is not None:
            located_list: list[tuple[MovableObject, pymupdf.Rect, list[dict]]] = []
            for obj in shape_targets:
                located = _locate_shape_group(page, obj)
                if located is not None:
                    located_list.append((obj, located[0], located[1]))
            if located_list:
                if not _redact_line_art(doc, page, [item[1] for item in located_list]):
                    raise RuntimeError("转换原有图形失败：无法移除原位置图形")
                added_shape_xrefs: list[int] = []
                for obj, group_box, drawings in located_list:
                    base = to_base_rect(page, obj.rect)
                    if not _redraw_shape_group(
                        doc, page, drawings, group_box, group_box, label="图形",
                        collected=added_shape_xrefs,
                    ):
                        raise RuntimeError(f"转换原有图形失败：{obj.label!r}")
                    results.append((obj, base))
                if added_shape_xrefs:
                    # 原地转换要保持原有渲染层级：把重绘图形流移到最前面（例如顶部
                    # 色块原本画在标题文字下方，追加到末尾会盖住原有文字 / 图片）。
                    current = content_xrefs(page)
                    shape_set = {int(x) for x in added_shape_xrefs}
                    ordered = [int(x) for x in added_shape_xrefs if int(x) in set(current)]
                    ordered += [int(x) for x in current if int(x) not in shape_set]
                    if ordered:
                        _set_page_contents(doc, page, ordered)
    return results


def adopt_source_objects(
    doc: pymupdf.Document, objects: Sequence[MovableObject]
) -> dict[tuple, MovableObject]:
    """把原有内容对象（原有文字行 / 原有图片）原地转成普通 overlay 对象。

    转换会在原位置执行 redact + 原位重写（文字）或移除 + 原位重插（图片），并把
    重写出的内容流打上 overlay 标记；转换后的对象可以像新建对象一样拖动 / 删除 /
    改样式。调用方负责把本函数放在撤销上下文（``edit()`` / 实时编辑）里。

    同页的原有文字行按批处理：一次 redaction 删除全部行文字，再逐行重放（原字体 /
    原字形 / 原基线坐标）；任一步失败会抛异常让调用方回滚事务。

    Args:
        doc: 文档。
        objects: 待转换对象（其中非原有对象会被忽略）。

    Returns:
        ``{旧对象 key: 新 overlay 对象}``；转换失败 / 非原有对象不出现在结果里。

    Raises:
        RuntimeError: 批量转换过程中删除 / 重写失败（文档需回滚）。
    """
    targets = [obj for obj in objects if obj is not None and obj.source in ORIG_SOURCES]
    result: dict[tuple, MovableObject] = {}
    if not targets:
        return result
    by_page: dict[int, list[MovableObject]] = {}
    for obj in targets:
        by_page.setdefault(int(obj.page_index), []).append(obj)
    for page_index, group in by_page.items():
        if _safe_page(doc, page_index) is None:
            continue
        try:
            before_keys = {o.key for o in list_movable_objects(doc, page_index)}
        except Exception:  # noqa: BLE001
            before_keys = set()
        converted = _adopt_page_group(doc, page_index, group)
        if not converted:
            continue
        try:
            page = _safe_page(doc, page_index)
            fresh = (
                [o for o in list_movable_objects(doc, page_index) if o.key not in before_keys]
                if page is not None else []
            )
        except Exception:  # noqa: BLE001
            fresh = []
        for old_obj, base in converted:
            page = _safe_page(doc, page_index)
            if page is None:
                break
            want = to_display_rect(page, base)
            wcx, wcy = (want.x0 + want.x1) / 2.0, (want.y0 + want.y1) / 2.0
            best: MovableObject | None = None
            best_dist = float("inf")
            for cand in fresh:
                if cand.kind != old_obj.kind or cand.source != SOURCE_OVERLAY:
                    continue
                if old_obj.kind == OVERLAY_TEXT and (
                    str(getattr(cand, "text", "") or "") != str(getattr(old_obj, "text", "") or "")
                ):
                    continue
                cx = (cand.rect[0] + cand.rect[2]) / 2.0
                cy = (cand.rect[1] + cand.rect[3]) / 2.0
                dist = max(abs(cx - wcx), abs(cy - wcy))
                if dist < best_dist:
                    best, best_dist = cand, dist
            if best is not None and best_dist <= 4.0:
                result[old_obj.key] = best
                fresh.remove(best)
    return result


def move_objects(doc: pymupdf.Document, objects: Sequence[MovableObject],
                 dx: float, dy: float) -> int:
    """按显示坐标位移 ``(dx, dy)`` 平移对象（自动裁剪到页面内，整组使用同一位移）。

    Args:
        doc: 文档（调用方负责放在撤销上下文 / 实时编辑里）。
        objects: 要移动的对象列表（来自 :func:`list_movable_objects`）。
        dx: 水平位移（显示坐标 pt，向右为正）。
        dy: 垂直位移（显示坐标 pt，向下为正）。

    Returns:
        实际发生位移的对象数量（0 表示位移小于可见阈值 :data:`MOVE_EPS`、
        被页面边界挡住、对象已不存在、或对象被隐藏 / 锁定）。
    """
    targets = [
        obj for obj in objects
        if obj is not None and not getattr(obj, "hidden", False) and not getattr(obj, "locked", False)
    ]
    if not targets:
        return 0
    delta_x, delta_y = clamp_delta(doc, targets, dx, dy)
    if abs(delta_x) < MOVE_EPS and abs(delta_y) < MOVE_EPS:
        return 0
    moved = 0
    for obj in targets:
        page = _safe_page(doc, obj.page_index)
        if page is None:
            continue
        bdx, bdy = to_base_vector(page, delta_x, delta_y)
        if abs(bdx) < MOVE_EPS and abs(bdy) < MOVE_EPS:
            continue
        if obj.source == SOURCE_ANNOT:
            ok = _move_annot(doc, obj, bdx, bdy)
        elif obj.source == SOURCE_TEXT:
            ok = _move_source_text(doc, page, obj, bdx, bdy)
        elif obj.source == SOURCE_IMAGE:
            ok = _move_source_image(doc, page, obj, bdx, bdy)
        elif obj.source == SOURCE_SHAPE:
            ok = _move_source_shape(doc, page, obj, bdx, bdy)
        else:
            ok = _move_overlay(doc, page, obj, bdx, bdy)
        if ok:
            moved += 1
    return moved


# ======================================================================
# 删除
# ======================================================================
def _set_page_contents(doc: pymupdf.Document, page: pymupdf.Page, xrefs: Sequence[int]) -> None:
    """重写页面的 ``/Contents``（顺序保持；为空时写 null）。"""
    if xrefs:
        value = "[" + " ".join(f"{int(x)} 0 R" for x in xrefs) + "]"
    else:
        value = "null"
    try:
        # 不调用 doc.reload_page(page)：PyMuPDF 1.28 的 reload_page 会把传入的 page
        # 置为失效，而调用方（多对象批量移动 / 删除循环）还会继续使用同一个 page。
        # xref_set_key 后当前 page 立即读到新 /Contents。
        doc.xref_set_key(page.xref, "Contents", value)
    except Exception:  # noqa: BLE001
        return


def delete_objects(doc: pymupdf.Document, objects: Sequence[MovableObject]) -> int:
    """删除对象（overlay 移除内容流，批注按身份校验后删除）。

    也支持原有内容对象：原有文字行清空该行文字，原有图片移除该图片
    （均按“删原位置内容”处理，不产生可再次选中的对象）。

    Args:
        doc: 文档（调用方负责放在撤销上下文里）。
        objects: 要删除的对象列表。

    Returns:
        实际删除的对象数量。
    """
    # 锁定的对象不可删除；隐藏对象仍可被显式删除（如从图层面板删除）。
    targets = [obj for obj in objects if obj is not None and not getattr(obj, "locked", False)]
    if not targets:
        return 0
    removed = 0
    remove_streams: dict[int, set[int]] = {}

    # 原有文字 / 原有图片：按“清空 / 移除原位置内容”处理
    for obj in targets:
        if obj.source in ORIG_SOURCES:
            if _delete_source_object(doc, obj):
                removed += 1

    # 批注：走带身份校验的删除实现（绝不删第三方批注）
    for obj in targets:
        if obj.source == SOURCE_ANNOT:
            if annotations.delete_annotation(doc, obj.page_index, obj.xref, obj.ident or None):
                removed += 1

    # 内容流：先校验流里的标记确实属于该对象，再按页一次性重写 /Contents
    for obj in targets:
        if obj.source != SOURCE_OVERLAY:
            continue
        try:
            data = doc.xref_stream(int(obj.xref))
        except Exception:  # noqa: BLE001
            continue
        info = parse_marker(data)
        if not info or str(info.get("id")) != obj.ident:
            continue
        remove_streams.setdefault(int(obj.page_index), set()).add(int(obj.xref))

    for page_index, xrefs in remove_streams.items():
        page = _safe_page(doc, page_index)
        if page is None:
            continue
        remaining = [x for x in content_xrefs(page) if int(x) not in xrefs]
        removed += len(xrefs)
        _set_page_contents(doc, page, remaining)

    return removed


# ======================================================================
# 对齐 / 分布 / 吸附
# ======================================================================
def _active_objects(objects: Sequence[MovableObject]) -> list[MovableObject]:
    """过滤出可操作（未隐藏、未锁定）的对象。"""
    return [
        obj for obj in objects
        if obj is not None and not getattr(obj, "hidden", False) and not getattr(obj, "locked", False)
    ]


def _group_bbox(group: Sequence[MovableObject]) -> tuple[float, float, float, float]:
    """一组对象在显示坐标下的整体包围盒。"""
    x0 = min(o.rect[0] for o in group)
    y0 = min(o.rect[1] for o in group)
    x1 = max(o.rect[2] for o in group)
    y1 = max(o.rect[3] for o in group)
    return x0, y0, x1, y1


def align_objects(doc: pymupdf.Document, objects: Sequence[MovableObject], mode: str) -> int:
    """按选区包围盒对齐多选对象。

    对齐基准为“同页对象组的整体包围盒”的某条边 / 中心线；不同页各自成组处理。
    支持 ``left`` / ``center_h`` / ``right`` / ``top`` / ``center_v`` / ``bottom``。

    Returns:
        实际发生位移的对象数量。
    """
    if mode not in ("left", "center_h", "right", "top", "center_v", "bottom"):
        return 0
    groups: dict[int, list[MovableObject]] = {}
    for obj in _active_objects(objects):
        groups.setdefault(obj.page_index, []).append(obj)

    moved = 0
    for group in groups.values():
        if len(group) < 2:
            continue
        x0, y0, x1, y1 = _group_bbox(group)
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        for obj in group:
            ox0, oy0, ox1, oy1 = obj.rect
            dx = dy = 0.0
            if mode == "left":
                dx = x0 - ox0
            elif mode == "right":
                dx = x1 - ox1
            elif mode == "center_h":
                dx = cx - (ox0 + ox1) / 2.0
            elif mode == "top":
                dy = y0 - oy0
            elif mode == "bottom":
                dy = y1 - oy1
            elif mode == "center_v":
                dy = cy - (oy0 + oy1) / 2.0
            moved += move_objects(doc, [obj], dx, dy)
    return moved


def distribute_objects(doc: pymupdf.Document, objects: Sequence[MovableObject], axis: str) -> int:
    """按当前顺序对多选对象做等间距分布。

    ``axis="horizontal"`` 时按水平方向等分各对象中心；``axis="vertical"`` 时按垂直方向。
    首尾对象保持不动，中间对象依次落到等分点上。

    Returns:
        实际发生位移的对象数量。
    """
    if axis not in ("horizontal", "vertical"):
        return 0
    groups: dict[int, list[MovableObject]] = {}
    for obj in _active_objects(objects):
        groups.setdefault(obj.page_index, []).append(obj)

    moved = 0
    for group in groups.values():
        if len(group) < 3:
            continue
        if axis == "horizontal":
            ordered = sorted(group, key=lambda o: (o.rect[0], o.rect[1]))
            centers = [(o.rect[0] + o.rect[2]) / 2.0 for o in ordered]
        else:
            ordered = sorted(group, key=lambda o: (o.rect[1], o.rect[0]))
            centers = [(o.rect[1] + o.rect[3]) / 2.0 for o in ordered]
        step = (centers[-1] - centers[0]) / (len(ordered) - 1)
        for index, obj in enumerate(ordered):
            if index in (0, len(ordered) - 1):
                continue
            target = centers[0] + step * index
            if axis == "horizontal":
                current = (obj.rect[0] + obj.rect[2]) / 2.0
                moved += move_objects(doc, [obj], target - current, 0.0)
            else:
                current = (obj.rect[1] + obj.rect[3]) / 2.0
                moved += move_objects(doc, [obj], 0.0, target - current)
    return moved


def snap_offset(
    doc: pymupdf.Document,
    objects: Sequence[MovableObject],
    dx: float,
    dy: float,
    threshold: float = SNAP_THRESHOLD,
) -> tuple[float, float, list[tuple[str, float]]]:
    """计算拖动吸附后的位移与参考线。

    把“拖动后的对象组”的左 / 中心 / 右（以及上 / 中 / 下）与同页其它可移动对象的
    对齐线比较，取最近的一条做吸附。参考线用 ``(orientation, pos)`` 表示，
    orientation 为 ``"h"``（水平线 y=pos）或 ``"v"``（垂直线 x=pos），均为显示坐标。

    Args:
        doc: 文档。
        objects: 正在拖动的对象（应同页；多页时只按第一页计算）。
        dx: 原始水平位移增量。
        dy: 原始垂直位移增量。
        threshold: 吸附阈值（pt）。

    Returns:
        ``(新dx, 新dy, 参考线列表)``。
    """
    fx, fy = float(dx), float(dy)
    targets = [o for o in objects if o is not None and not getattr(o, "hidden", False)]
    if not targets:
        return fx, fy, []
    page_index = targets[0].page_index
    selected_keys = {o.key for o in targets}
    others: list[MovableObject] = []
    try:
        for obj in list_movable_objects(doc, page_index):
            if obj.key in selected_keys or getattr(obj, "hidden", False):
                continue
            others.append(obj)
    except Exception:  # noqa: BLE001
        others = []
    if not others:
        return fx, fy, []

    # 拖动开始前的对象组位置：用于识别“正在离开已有对齐”的场景，
    # 此时不再把对象吸附回那条已经重合的对齐线。
    current = [pymupdf.Rect(*o.rect) for o in targets]
    cgx0 = min(r.x0 for r in current)
    cgx1 = max(r.x1 for r in current)
    cgy0 = min(r.y0 for r in current)
    cgy1 = max(r.y1 for r in current)
    cur_group_xs = (cgx0, (cgx0 + cgx1) / 2.0, cgx1)
    cur_group_ys = (cgy0, (cgy0 + cgy1) / 2.0, cgy1)

    shifted = [
        pymupdf.Rect(o.rect[0] + fx, o.rect[1] + fy, o.rect[2] + fx, o.rect[3] + fy)
        for o in targets
    ]
    gx0 = min(r.x0 for r in shifted)
    gx1 = max(r.x1 for r in shifted)
    gy0 = min(r.y0 for r in shifted)
    gy1 = max(r.y1 for r in shifted)
    group_xs = (gx0, (gx0 + gx1) / 2.0, gx1)
    group_ys = (gy0, (gy0 + gy1) / 2.0, gy1)

    target_xs: set[float] = set()
    target_ys: set[float] = set()
    for obj in others:
        x0, y0, x1, y1 = obj.rect
        target_xs.update((x0, (x0 + x1) / 2.0, x1))
        target_ys.update((y0, (y0 + y1) / 2.0, y1))

    best_dx, best_dy = fx, fy
    best_x_gap = threshold + 1e-6
    best_y_gap = threshold + 1e-6
    guide_x: float | None = None
    guide_y: float | None = None
    for gx, cgx in zip(group_xs, cur_group_xs):
        for tx in target_xs:
            if abs(cgx - tx) <= SNAP_LEAVE_EPS:
                continue
            gap = gx - tx
            if abs(gap) <= threshold and abs(gap) < best_x_gap:
                best_x_gap = abs(gap)
                best_dx = fx - gap
                guide_x = float(tx)
    for gy, cgy in zip(group_ys, cur_group_ys):
        for ty in target_ys:
            if abs(cgy - ty) <= SNAP_LEAVE_EPS:
                continue
            gap = gy - ty
            if abs(gap) <= threshold and abs(gap) < best_y_gap:
                best_y_gap = abs(gap)
                best_dy = fy - gap
                guide_y = float(ty)

    guides: list[tuple[str, float]] = []
    if guide_x is not None:
        guides.append(("v", guide_x))
    if guide_y is not None:
        guides.append(("h", guide_y))
    return best_dx, best_dy, guides


# ======================================================================
# 装饰包装（隐藏裁剪 / 透明度 gs / 合成斜体）
# ======================================================================
def _unwrap_hidden(body: bytes) -> tuple[bytes, bool]:
    """去掉隐藏裁剪包装（空裁剪路径使内容不可见）。"""
    if body.startswith(_HIDDEN_HEAD) and body.endswith(_HIDDEN_TAIL):
        return body[len(_HIDDEN_HEAD): len(body) - len(_HIDDEN_TAIL)], True
    return body, False


def _wrap_hidden(body: bytes) -> bytes:
    """加隐藏裁剪包装。"""
    return _HIDDEN_HEAD + body + _HIDDEN_TAIL


def _unwrap_opacity(body: bytes) -> tuple[bytes, bool]:
    """去掉透明度 ``q /Name gs ... Q`` 包装。"""
    if not body.startswith(_OPACITY_HEAD) or not body.endswith(_OPACITY_TAIL):
        return body, False
    end = body.find(b"\n")
    if end <= 0:
        return body, False
    line = body[2:end].split()
    if len(line) != 2 or line[1] != b"gs":
        return body, False
    return body[end + 1: len(body) - len(_OPACITY_TAIL)], True


def _wrap_opacity(body: bytes, name: str) -> bytes:
    """加透明度 ``q /Name gs ... Q`` 包装。"""
    return b"q\n/" + name.encode("ascii", "ignore") + b" gs\n" + body + _OPACITY_TAIL


_TM_RE = re.compile(
    rb"([-+]?[\d.]+)\s+([-+]?[\d.]+)\s+([-+]?[\d.]+)\s+"
    rb"([-+]?[\d.]+)\s+([-+]?[\d.]+)\s+([-+]?[\d.]+)\s+Tm\b"
)


def _skew_text_matrices(core: bytes, delta: float) -> bytes:
    """把正文中各文本矩阵 ``Tm`` 的 ``c`` 分量加上 ``delta * a``（围绕各自基线倾斜）。

    PDF 文本矩阵 ``[a b c d e f]`` 把字形坐标映射到用户空间：``x = a*tx + c*ty + e``。
    只改 ``c`` 不会改变文本原点 ``(e, f)``，因此文字仍在原包围盒内，不会被平移。
    """
    def _replace(match: "re.Match[bytes]") -> bytes:
        try:
            a = float(match.group(1))
            c = float(match.group(3))
        except ValueError:
            return match.group(0)
        new_c = c + float(delta) * a
        return (
            match.group(1) + b" " + match.group(2) + b" "
            + f"{new_c:.4f}".encode("ascii") + b" "
            + match.group(4) + b" " + match.group(5) + b" " + match.group(6) + b" Tm"
        )

    return _TM_RE.sub(_replace, core)


def _unwrap_italic(body: bytes) -> tuple[bytes, bool]:
    """去掉合成斜体标记并还原文本倾斜（兼容读取旧版整页剪切包装）。"""
    if body.startswith(_ITALIC_HEAD) and body.endswith(_ITALIC_TAIL):
        inner = body[len(_ITALIC_HEAD): len(body) - len(_ITALIC_TAIL)]
        return _skew_text_matrices(inner, -ITALIC_SKEW), True
    if body.startswith(_LEGACY_ITALIC_HEAD) and body.endswith(_ITALIC_TAIL):
        return body[len(_LEGACY_ITALIC_HEAD): len(body) - len(_ITALIC_TAIL)], True
    return body, False


def _wrap_italic(body: bytes) -> bytes:
    """加合成斜体：围绕每段文字自身基线倾斜，并套上可剥除的标记包装。"""
    return _ITALIC_HEAD + _skew_text_matrices(body, ITALIC_SKEW) + _ITALIC_TAIL


def _peel_decorations(body: bytes) -> tuple[bytes, bool, bool, bool]:
    """把正文里的装饰包装全部剥掉，返回 ``(核心正文, 是否隐藏, 是否有透明度, 是否斜体)``。"""
    core = body
    hidden = False
    has_opacity = False
    italic = False
    changed = True
    while changed:
        changed = False
        peeled, found = _unwrap_hidden(core)
        if found:
            core, hidden, changed = peeled, True, True
            continue
        peeled, found = _unwrap_opacity(core)
        if found:
            core, has_opacity, changed = peeled, True, True
            continue
        peeled, found = _unwrap_italic(core)
        if found:
            core, italic, changed = peeled, True, True
            continue
    return core, hidden, has_opacity, italic


def _wrap_decorations(core: bytes, *, hidden: bool, has_opacity: bool, italic: bool,
                      gs_name: str = "") -> bytes:
    """按固定顺序（外→内：隐藏 → 透明度 → 斜体）把装饰包装套回核心正文。"""
    body = core
    if italic:
        body = _wrap_italic(body)
    if has_opacity and gs_name:
        body = _wrap_opacity(body, gs_name)
    if hidden:
        body = _wrap_hidden(body)
    return body


def _overlay_state(doc: pymupdf.Document, obj: MovableObject) -> tuple | None:
    """读取 overlay 对象的当前状态。

    Returns:
        ``(info, core, dx, dy, hidden, has_opacity, italic)``；不是本对象时返回 None。
        ``dx/dy`` 为未旋转页面坐标累计位移，``core`` 为剥掉平移与装饰后的核心正文。
    """
    try:
        data = doc.xref_stream(int(obj.xref))
    except Exception:  # noqa: BLE001
        return None
    info, body = split_stream(data)
    if not info or str(info.get("id")) != obj.ident:
        return None
    inner, dx, dy = _unwrap_body(body)
    core, hidden, has_opacity, italic = _peel_decorations(inner)
    return info, core, dx, dy, hidden, has_opacity, italic


def _rewrite_overlay_decor(
    doc: pymupdf.Document,
    obj: MovableObject,
    *,
    hidden: bool | None = None,
    locked: bool | None = None,
    opacity: float | None = None,
) -> bool:
    """修改 overlay 的显隐 / 锁定 / 透明度标记，并按需重写渲染包装。"""
    page = _safe_page(doc, obj.page_index)
    if page is None:
        return False
    state = _overlay_state(doc, obj)
    if state is None:
        return False
    info, core, dx, dy, was_hidden, has_opacity, italic = state

    new_hidden = was_hidden if hidden is None else bool(hidden)
    new_locked = bool(info.get("locked")) if locked is None else bool(locked)
    alpha = _safe_opacity(info.get("opacity", 1.0)) if opacity is None else _safe_opacity(opacity)
    new_has_opacity = has_opacity if opacity is None else (alpha < 0.999)

    gs_name = ""
    if new_has_opacity:
        gs_name = pdfres.add_extgstate(page.parent, page, alpha)
        if not gs_name:
            return False
    body = _wrap_decorations(
        core, hidden=new_hidden, has_opacity=new_has_opacity, italic=italic, gs_name=gs_name
    )
    if dx != 0.0 or dy != 0.0:
        body = _wrap_body(body, dx, -dy)

    new_info = dict(info)
    if hidden is not None:
        new_info["hidden"] = bool(hidden)
    if locked is not None:
        new_info["locked"] = bool(locked)
    if opacity is not None:
        if alpha >= 0.999:
            new_info.pop("opacity", None)
        else:
            new_info["opacity"] = round(alpha, 3)
    try:
        doc.update_stream(int(obj.xref), _marker_bytes(new_info) + body)
    except Exception:  # noqa: BLE001
        return False
    return True


def _set_annot_flag(doc: pymupdf.Document, obj: MovableObject, mask: int, value: bool) -> bool:
    """设置批注 ``/F`` 标志位中的某一位（隐藏 / 锁定）。"""
    annot = _find_annot(doc, obj.page_index, obj.xref)
    if annot is None:
        return False
    try:
        info = annot.info or {}
    except Exception:  # noqa: BLE001
        return False
    if not annotations.is_own_mark(info.get("title")):
        return False
    if obj.ident and annotations.annot_uid(doc, annot) != obj.ident:
        return False
    flags = _read_annot_flags(doc, int(obj.xref))
    flags = (flags | mask) if value else (flags & ~mask)
    try:
        doc.xref_set_key(int(obj.xref), "F", str(int(flags)))
    except Exception:  # noqa: BLE001
        return False
    return True


# ======================================================================
# 显隐 / 锁定 / 透明度 / 样式编辑
# ======================================================================
def set_object_hidden(doc: pymupdf.Document, obj: MovableObject, hidden: bool) -> bool:
    """设置对象显隐。overlay 用标记 + 空裁剪包装，批注用 ``/F`` 标志。返回是否成功。"""
    if obj is None:
        return False
    if obj.source == SOURCE_ANNOT:
        return _set_annot_flag(doc, obj, ANNOT_FLAG_HIDDEN | ANNOT_FLAG_NO_VIEW, bool(hidden))
    return _rewrite_overlay_decor(doc, obj, hidden=bool(hidden))


def set_object_locked(doc: pymupdf.Document, obj: MovableObject, locked: bool) -> bool:
    """设置对象锁定状态。锁定后不可拖动 / 删除。返回是否成功。"""
    if obj is None:
        return False
    if obj.source == SOURCE_ANNOT:
        return _set_annot_flag(doc, obj, ANNOT_FLAG_LOCKED, bool(locked))
    return _rewrite_overlay_decor(doc, obj, locked=bool(locked))


def set_object_opacity(doc: pymupdf.Document, obj: MovableObject, opacity: float) -> bool:
    """设置对象不透明度。overlay 用 ExtGState 包装，批注用 ``set_opacity``。"""
    if obj is None:
        return False
    alpha = max(0.05, min(1.0, _safe_opacity(opacity)))
    if obj.source == SOURCE_ANNOT:
        page = _safe_page(doc, obj.page_index)
        if page is None:
            return False
        annot = _annot_on_page(page, obj.xref)
        if annot is None:
            return False
        try:
            info = annot.info or {}
        except Exception:  # noqa: BLE001
            return False
        if not annotations.is_own_mark(info.get("title")):
            return False
        if obj.ident and annotations.annot_uid(doc, annot) != obj.ident:
            return False
        try:
            annot.set_opacity(alpha)
            annot.update()
            return True
        except Exception:  # noqa: BLE001
            return False
    return _rewrite_overlay_decor(doc, obj, opacity=alpha)


def set_object_text_style(
    doc: pymupdf.Document,
    obj: MovableObject,
    *,
    font_label: str | None = None,
    fontsize: float | None = None,
    color: str | None = None,
    bold: bool | None = None,
    italic: bool | None = None,
) -> bool:
    """重写 overlay 文字对象的字体 / 字号 / 颜色 / 加粗 / 斜体。

    旧标记（没有 ``text`` 字段）无法安全重写，返回 False 表示不适用。重写后对象 id、
    说明文字、隐藏 / 锁定 / 透明度状态保持不变。
    """
    if obj is None or obj.source != SOURCE_OVERLAY or obj.kind != OVERLAY_TEXT:
        return False
    page = _safe_page(doc, obj.page_index)
    if page is None:
        return False
    try:
        data = doc.xref_stream(int(obj.xref))
    except Exception:  # noqa: BLE001
        return False
    info, _body = split_stream(data)
    if not info or str(info.get("id")) != obj.ident:
        return False
    text = str(info.get("text") or "").strip()
    if not text:
        return False
    try:
        base_rect = pymupdf.Rect(*[float(v) for v in info.get("bbox")]).normalize()
    except Exception:  # noqa: BLE001
        return False
    if base_rect.is_empty:
        return False

    new_font = str(font_label) if font_label is not None else str(info.get("font_label") or "微软雅黑")
    current_size = _safe_float(info.get("fontsize"), 14.0)
    new_size = _safe_float(fontsize, current_size) if fontsize is not None else current_size
    new_size = max(4.0, min(300.0, new_size))
    new_color = str(color) if color is not None else str(info.get("color") or "#1F2328")
    new_bold = bool(bold) if bold is not None else bool(info.get("bold"))
    new_italic = bool(italic) if italic is not None else bool(info.get("italic"))
    new_font = new_font or "微软雅黑"

    hidden = bool(info.get("hidden"))
    locked = bool(info.get("locked"))
    opacity = _safe_opacity(info.get("opacity", 1.0))
    label = str(info.get("label") or "")
    oid = str(info.get("id") or "")

    # 1) 先按新样式在当前包围盒处写入新文字（保留旧流，避免 /Contents 变成 null 后无法再插入）
    before = content_xrefs(page)
    ok = annotations.add_text_box(
        page, base_rect, text,
        font_label=new_font, fontsize=new_size,
        color=annotations.hex_to_rgb(new_color),
        bold=new_bold, do_subset=True,
    )
    if not ok:
        return False
    added = [x for x in content_xrefs(page) if x not in before]
    if not added:
        return False
    new_xref = added[-1]

    # 2) 给新内容流写入带样式元数据的标记，并按需套上斜体 / 透明度 / 隐藏包装
    new_info = {
        "id": oid,
        "kind": OVERLAY_TEXT,
        "bbox": [round(float(base_rect.x0), 3), round(float(base_rect.y0), 3),
                 round(float(base_rect.x1), 3), round(float(base_rect.y1), 3)],
        "label": label,
        "text": text,
        "font_label": new_font,
        "fontsize": round(new_size, 2),
        "color": new_color,
        "bold": new_bold,
        "italic": new_italic,
        "opacity": round(opacity, 3),
    }
    if hidden:
        new_info["hidden"] = True
    if locked:
        new_info["locked"] = True
    try:
        raw = doc.xref_stream(int(new_xref))
    except Exception:  # noqa: BLE001
        return False
    _info, body = split_stream(raw)
    core = body
    if new_italic:
        core = _wrap_italic(core)
    if opacity < 0.999:
        gs_name = pdfres.add_extgstate(page.parent, page, opacity)
        if not gs_name:
            return False
        core = _wrap_opacity(core, gs_name)
    if hidden:
        core = _wrap_hidden(core)
    try:
        doc.update_stream(int(new_xref), _marker_bytes(new_info) + core)
    except Exception:  # noqa: BLE001
        return False

    # 3) 移除旧内容流（此时 /Contents 仍保留新流，不会变 null）
    remaining = [x for x in content_xrefs(page) if int(x) != int(obj.xref)]
    _set_page_contents(doc, page, remaining)
    return True


def set_object_annot_style(
    doc: pymupdf.Document,
    obj: MovableObject,
    *,
    stroke: str | None = None,
    fill: str | None = None,
    width: float | None = None,
    opacity: float | None = None,
) -> bool:
    """设置批注（形状 / 手绘 / 高亮等）的描边颜色、填充颜色、线宽与不透明度。"""
    if obj is None or obj.source != SOURCE_ANNOT:
        return False
    page = _safe_page(doc, obj.page_index)
    if page is None:
        return False
    annot = _annot_on_page(page, obj.xref)
    if annot is None:
        return False
    try:
        info = annot.info or {}
    except Exception:  # noqa: BLE001
        return False
    if not annotations.is_own_mark(info.get("title")):
        return False
    if obj.ident and annotations.annot_uid(doc, annot) != obj.ident:
        return False
    try:
        color_kwargs: dict = {}
        if stroke is not None:
            color_kwargs["stroke"] = annotations.hex_to_rgb(stroke)
        if fill is not None:
            color_kwargs["fill"] = [] if not fill else annotations.hex_to_rgb(fill)
        if color_kwargs:
            annot.set_colors(**color_kwargs)
        if width is not None:
            annot.set_border(width=max(0.5, float(width)))
        if opacity is not None:
            annot.set_opacity(max(0.05, min(1.0, float(opacity))))
        annot.update()
        return True
    except Exception:  # noqa: BLE001
        return False


def get_object_properties(doc: pymupdf.Document, obj: MovableObject) -> dict:
    """读取对象的属性（供属性面板展示与编辑）。"""
    if obj is None:
        return {}
    if obj.source == SOURCE_ANNOT:
        return _annot_properties(doc, obj)
    props: dict = {"kind": obj.kind, "opacity": _safe_opacity(getattr(obj, "opacity", 1.0))}
    if obj.kind == OVERLAY_TEXT:
        fontsize = _safe_float(getattr(obj, "fontsize", 0.0))
        if fontsize <= 0.0:
            fontsize = 14.0
        props.update({
            "text": getattr(obj, "text", "") or "",
            "font_label": getattr(obj, "font_label", "") or "微软雅黑",
            "fontsize": fontsize,
            "color": getattr(obj, "color", "") or "#1F2328",
            "bold": bool(getattr(obj, "bold", False)),
            "italic": bool(getattr(obj, "italic", False)),
        })
    return props


def _annot_properties(doc: pymupdf.Document, obj: MovableObject) -> dict:
    """读取批注的描边 / 填充 / 线宽 / 不透明度。"""
    props: dict = {"kind": obj.kind}
    page = _safe_page(doc, obj.page_index)
    if page is None:
        return props
    annot = _annot_on_page(page, obj.xref)
    if annot is None:
        return props
    try:
        colors = annot.colors or {}
        stroke = colors.get("stroke")
        fill = colors.get("fill")
    except Exception:  # noqa: BLE001
        stroke = fill = None
    props["stroke"] = annotations.rgb_to_hex(stroke) if stroke else ""
    props["fill"] = annotations.rgb_to_hex(fill) if fill else ""
    try:
        # PyMuPDF 用 -1 表示“未设置透明度”，对用户而言等价于不透明（1.0）
        raw_opacity = float(annot.opacity)
        props["opacity"] = 1.0 if raw_opacity < 0.0 else _safe_opacity(raw_opacity)
    except Exception:  # noqa: BLE001
        props["opacity"] = 1.0
    try:
        border = annot.border or {}
        props["width"] = _safe_float(border.get("width"), 0.0)
    except Exception:  # noqa: BLE001
        props["width"] = 0.0
    return props


# ======================================================================
# 图层：层级重排
# ======================================================================
def _parse_xref_array(text: str) -> list[int]:
    """解析 ``[N 0 R M 0 R ...]`` 形式的 xref 数组。"""
    body = (text or "").strip()
    if not body.startswith("[") or not body.endswith("]"):
        return []
    tokens = body[1:-1].split()
    result: list[int] = []
    i = 0
    while i + 2 < len(tokens):
        if tokens[i + 2] == "R" and tokens[i].isdigit():
            result.append(int(tokens[i]))
            i += 3
        else:
            i += 1
    return result


def _ref_number(value: str) -> int:
    """把 ``"12 0 R"`` 解析成 12；失败返回 0。"""
    parts = str(value or "").split()
    if parts and parts[0].isdigit():
        return int(parts[0])
    return 0


def _annots_xrefs(doc: pymupdf.Document, page: pymupdf.Page) -> list[int]:
    """读取页面 ``/Annots`` 数组中的批注 xref（处理内联数组与间接引用）。"""
    try:
        kind, value = doc.xref_get_key(page.xref, "Annots")
    except Exception:  # noqa: BLE001
        return []
    text = str(value or "")
    if kind == "xref":
        ref = _ref_number(text)
        if ref <= 0:
            return []
        try:
            text = str(doc.xref_object(ref) or "")
        except Exception:  # noqa: BLE001
            return []
    elif kind != "array":
        return []
    return _parse_xref_array(text)


def _set_annots_xrefs(doc: pymupdf.Document, page: pymupdf.Page, xrefs: Sequence[int]) -> bool:
    """把 ``/Annots`` 重写为给定 xref 顺序（写内联数组）。"""
    text = "null" if not xrefs else "[" + " ".join(f"{int(x)} 0 R" for x in xrefs) + "]"
    try:
        doc.xref_set_key(page.xref, "Annots", text)
    except Exception:  # noqa: BLE001
        return False
    return True


def reorder_object(doc: pymupdf.Document, obj: MovableObject, direction: int) -> bool:
    """上移 / 下移对象层级。``direction > 0`` 上移（更靠上），``< 0`` 下移。返回是否成功。

    overlay 通过重排页面 ``/Contents`` 顺序实现（靠后的流在上层）；批注通过重排
    ``/Annots`` 顺序实现（靠后的批注在上层）。
    """
    if obj is None or int(direction) == 0:
        return False
    page = _safe_page(doc, obj.page_index)
    if page is None:
        return False
    step = 1 if int(direction) > 0 else -1
    if obj.source == SOURCE_OVERLAY:
        xrefs = content_xrefs(page)
        try:
            idx = xrefs.index(int(obj.xref))
        except ValueError:
            return False
        new_idx = idx + step
        if new_idx < 0 or new_idx >= len(xrefs):
            return False
        xrefs[idx], xrefs[new_idx] = xrefs[new_idx], xrefs[idx]
        _set_page_contents(doc, page, xrefs)
        return True

    xrefs = _annots_xrefs(doc, page)
    try:
        idx = xrefs.index(int(obj.xref))
    except ValueError:
        return False
    new_idx = idx + step
    if new_idx < 0 or new_idx >= len(xrefs):
        return False
    xrefs[idx], xrefs[new_idx] = xrefs[new_idx], xrefs[idx]
    return _set_annots_xrefs(doc, page, xrefs)


# ======================================================================
# 字数统计
# ======================================================================
def count_chars(doc: pymupdf.Document, page_indices: Sequence[int] | None = None) -> int:
    """统计文档（或指定页）所有文本的非空白字符数。"""
    if doc is None:
        return 0
    try:
        total_pages = int(doc.page_count)
    except Exception:  # noqa: BLE001
        return 0
    indices = list(range(total_pages)) if page_indices is None else [int(i) for i in page_indices]
    total = 0
    for index in indices:
        if index < 0 or index >= total_pages:
            continue
        try:
            text = doc[index].get_text("text") or ""
        except Exception:  # noqa: BLE001
            continue
        total += len("".join(text.split()))
    return total


def object_text(doc: pymupdf.Document, obj: MovableObject) -> str:
    """返回对象的文本内容（文字 overlay / 原有文字取 text；批注取 /Contents）。"""
    if obj is None:
        return ""
    if obj.source in (SOURCE_OVERLAY, SOURCE_TEXT):
        return str(getattr(obj, "text", "") or "")
    annot = _find_annot(doc, obj.page_index, obj.xref)
    if annot is None:
        return ""
    try:
        info = annot.info or {}
    except Exception:  # noqa: BLE001
        return ""
    return str(info.get("content") or "")


def count_object_chars(doc: pymupdf.Document, objects: Sequence[MovableObject]) -> int:
    """统计选中对象的文本字符数（去空白）。"""
    total = 0
    for obj in objects or []:
        total += len("".join(object_text(doc, obj).split()))
    return total


# ======================================================================
# 缩放：几何纯函数（不依赖 Qt，可直接单测）
# ======================================================================
RESIZE_CORNERS = ("nw", "ne", "se", "sw")
_CORNER_SIGNS = {"nw": (-1, -1), "ne": (1, -1), "se": (1, 1), "sw": (-1, 1)}


def corner_points(rect: Sequence[float]) -> dict[str, tuple[float, float]]:
    """包围盒的四角坐标（显示坐标）：``{"nw": (x, y), ...}``。"""
    x0, y0, x1, y1 = [float(v) for v in list(rect)[:4]]
    return {"nw": (x0, y0), "ne": (x1, y0), "se": (x1, y1), "sw": (x0, y1)}


def resize_rect(
    rect: Sequence[float],
    corner: str,
    dx: float,
    dy: float,
    *,
    min_width: float = MIN_SHAPE_WIDTH,
    min_height: float = MIN_SHAPE_HEIGHT,
    keep_aspect: bool = False,
    bounds: Sequence[float] | None = None,
) -> tuple[float, float, float, float]:
    """按拖动某个角计算新的包围盒（显示坐标；对角固定、不小于最小尺寸、限制在边界内）。

    Args:
        rect: 起始包围盒 ``(x0, y0, x1, y1)``。
        corner: 被拖动的角：``nw`` / ``ne`` / ``se`` / ``sw``。
        dx: 该角相对起始位置的水平位移（pt，向右为正）。
        dy: 该角相对起始位置的垂直位移（pt，向下为正）。
        min_width / min_height: 最小宽高（pt）；拖过对角时钳制到该尺寸而不翻转。
        keep_aspect: 是否保持起始宽高比（等比缩放）。
        bounds: 允许的活动范围 ``(x0, y0, x1, y1)``（通常为页面矩形）；不传则不限。

    Returns:
        新包围盒 ``(x0, y0, x1, y1)``。
    """
    raw = [float(v) for v in list(rect)[:4]]
    x0, x1 = sorted((raw[0], raw[2]))
    y0, y1 = sorted((raw[1], raw[3]))
    orig_w = max(1e-6, x1 - x0)
    orig_h = max(1e-6, y1 - y0)
    min_w = max(0.5, float(min_width))
    min_h = max(0.5, float(min_height))
    key = corner if corner in _CORNER_SIGNS else "se"
    sign_x, sign_y = _CORNER_SIGNS[key]
    anchor_x = x0 if sign_x > 0 else x1
    anchor_y = y0 if sign_y > 0 else y1
    moving_x = x1 if sign_x > 0 else x0
    moving_y = y1 if sign_y > 0 else y0
    raw_w = (moving_x + float(dx) - anchor_x) * sign_x
    raw_h = (moving_y + float(dy) - anchor_y) * sign_y
    bounds_box: tuple[float, float, float, float] | None = None
    if bounds is not None:
        try:
            bx0, by0, bx1, by1 = [float(v) for v in list(bounds)[:4]]
            bounds_box = (min(bx0, bx1), min(by0, by1), max(bx0, bx1), max(by0, by1))
        except Exception:  # noqa: BLE001
            bounds_box = None

    if keep_aspect:
        rel_w = (raw_w - orig_w) / orig_w
        rel_h = (raw_h - orig_h) / orig_h
        scale = (1.0 + rel_w) if abs(rel_w) >= abs(rel_h) else (1.0 + rel_h)
        min_scale = max(min_w / orig_w, min_h / orig_h)
        scale = max(scale, min_scale)
        if bounds_box is not None:
            bx0, by0, bx1, by1 = bounds_box
            avail_w = (bx1 - anchor_x) if sign_x > 0 else (anchor_x - bx0)
            avail_h = (by1 - anchor_y) if sign_y > 0 else (anchor_y - by0)
            max_scale = min(max(avail_w, 0.0) / orig_w, max(avail_h, 0.0) / orig_h)
            if max_scale > 0.0:
                scale = min(scale, max_scale)
            scale = max(scale, min_scale)
        new_w = orig_w * scale
        new_h = orig_h * scale
    else:
        new_w = max(min_w, raw_w)
        new_h = max(min_h, raw_h)
        if bounds_box is not None:
            bx0, by0, bx1, by1 = bounds_box
            avail_w = (bx1 - anchor_x) if sign_x > 0 else (anchor_x - bx0)
            avail_h = (by1 - anchor_y) if sign_y > 0 else (anchor_y - by0)
            if avail_w > 0.0:
                new_w = min(new_w, max(min_w, avail_w)) if avail_w >= min_w else max(0.5, avail_w)
            if avail_h > 0.0:
                new_h = min(new_h, max(min_h, avail_h)) if avail_h >= min_h else max(0.5, avail_h)
    if sign_x > 0:
        nx0, nx1 = anchor_x, anchor_x + new_w
    else:
        nx0, nx1 = anchor_x - new_w, anchor_x
    if sign_y > 0:
        ny0, ny1 = anchor_y, anchor_y + new_h
    else:
        ny0, ny1 = anchor_y - new_h, anchor_y
    return nx0, ny0, nx1, ny1


def resize_min_size(obj: MovableObject) -> tuple[float, float]:
    """对象缩放的最小宽高（pt）：文字对象 10×10，其余（图片 / 批注 / 图形）6×6。"""
    if obj is not None and getattr(obj, "kind", "") == OVERLAY_TEXT:
        return MIN_TEXT_WIDTH, MIN_TEXT_HEIGHT
    return MIN_SHAPE_WIDTH, MIN_SHAPE_HEIGHT


def resize_keep_aspect(obj: MovableObject, shift: bool = False) -> bool:
    """是否等比缩放：图片默认等比（按住 Shift 取消），其余默认自由（按住 Shift 等比）。"""
    is_image = obj is not None and getattr(obj, "kind", "") == OVERLAY_IMAGE
    return (not shift) if is_image else bool(shift)


def handle_hit_test(
    objects: Sequence[MovableObject],
    point: Sequence[float],
    *,
    page_index: int | None = None,
    tolerance: float = 8.0,
) -> tuple[tuple, str] | None:
    """悬停 / 按下时优先命中已选对象（``objects``）的四角手柄。

    Args:
        objects: 已选中的对象（显示坐标包围盒）。
        point: 指针位置（显示坐标）。
        page_index: 只检查该页的对象（None 表示不限制）。
        tolerance: 命中容差（pt / 逻辑像素）。

    Returns:
        命中的 ``(对象 key, 角)``（角为 ``nw`` / ``ne`` / ``se`` / ``sw``）；
        多选时取距离最近的手柄；没有命中返回 None。
    """
    px, py = float(point[0]), float(point[1])
    best: tuple[tuple, str] | None = None
    best_dist = float("inf")
    for obj in objects or []:
        if obj is None:
            continue
        if page_index is not None and int(getattr(obj, "page_index", -1)) != int(page_index):
            continue
        for corner, (cx, cy) in corner_points(obj.rect).items():
            dist = ((px - cx) ** 2 + (py - cy) ** 2) ** 0.5
            if dist <= float(tolerance) and dist < best_dist:
                best, best_dist = (obj.key, corner), dist
    return best


# ======================================================================
# 缩放：落地实现（overlay 文字 / 图片 / 图形、批注）
# ======================================================================
def _scale_image_core(page: pymupdf.Page, core: bytes, base_rect: pymupdf.Rect) -> bytes | None:
    """把 overlay 图片内容流里的 ``cm`` 矩阵改写成新包围盒（保留像素与蒙版）。"""
    base_height = float(page.mediabox.height)
    matrix = "{:.4f} 0 0 {:.4f} {:.4f} {:.4f} cm".format(
        float(base_rect.width), float(base_rect.height),
        float(base_rect.x0), base_height - float(base_rect.y1),
    ).encode("ascii")
    pattern = re.compile(
        rb"(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+"
        rb"(-?[\d.]+)\s+(-?[\d.]+)\s+cm(?=\s*/[^\s/]+\s+Do)"
    )
    new_core, count = pattern.subn(lambda _match: matrix, core, count=1)
    if count <= 0:
        return None
    return new_core


def _resize_overlay_image(
    doc: pymupdf.Document, page: pymupdf.Page, obj: MovableObject, base_rect: pymupdf.Rect
) -> bool:
    """缩放 overlay 图片：改写绘制矩阵（保持原像素数据 / 透明度 / 隐藏 / 锁定）。"""
    state = _overlay_state(doc, obj)
    if state is None:
        return False
    info, core, _dx, _dy, hidden, has_opacity, _italic = state
    scaled = _scale_image_core(page, core, base_rect)
    if scaled is None:
        return False
    alpha = _safe_opacity(info.get("opacity", 1.0))
    need_opacity = bool(has_opacity) or alpha < 0.999
    gs_name = ""
    if need_opacity:
        gs_name = pdfres.add_extgstate(doc, page, alpha)
        if not gs_name:
            return False
    body = _wrap_decorations(
        scaled, hidden=hidden, has_opacity=need_opacity, italic=False, gs_name=gs_name
    )
    new_info = dict(info)
    new_info["bbox"] = [round(float(base_rect.x0), 3), round(float(base_rect.y0), 3),
                        round(float(base_rect.x1), 3), round(float(base_rect.y1), 3)]
    new_info.pop("ob", None)
    try:
        doc.update_stream(int(obj.xref), _marker_bytes(new_info) + body)
    except Exception:  # noqa: BLE001
        return False
    return True


def _rewrite_overlay_text(
    doc: pymupdf.Document,
    page: pymupdf.Page,
    obj: MovableObject,
    info: dict,
    *,
    base_rect: pymupdf.Rect,
    text: str,
    font_label: str,
    fontsize: float,
    color: str,
    bold: bool,
    italic: bool,
) -> bool:
    """在原包围盒处写入新的 overlay 文字内容 / 样式，保留对象 id 与全部状态。"""
    before = content_xrefs(page)
    ok = annotations.add_text_box(
        page, base_rect, text, font_label=font_label, fontsize=fontsize,
        color=annotations.hex_to_rgb(color), bold=bold, do_subset=True,
    )
    if not ok:
        return False
    added = [x for x in content_xrefs(page) if x not in before]
    if not added:
        return False
    new_xref = added[-1]
    opacity = _safe_opacity(info.get("opacity", 1.0))
    hidden = bool(info.get("hidden"))
    locked = bool(info.get("locked"))
    label = str(info.get("label") or f"文字：{_clip_label(text)}")
    oid = str(info.get("id") or obj.ident)
    new_info = {
        "id": oid,
        "kind": OVERLAY_TEXT,
        "bbox": [round(float(base_rect.x0), 3), round(float(base_rect.y0), 3),
                 round(float(base_rect.x1), 3), round(float(base_rect.y1), 3)],
        "label": label,
        "text": text,
        "font_label": font_label,
        "fontsize": round(max(4.0, min(300.0, float(fontsize))), 2),
        "color": color,
        "bold": bool(bold),
        "italic": bool(italic),
        "opacity": round(opacity, 3),
    }
    if hidden:
        new_info["hidden"] = True
    if locked:
        new_info["locked"] = True
    try:
        raw = doc.xref_stream(int(new_xref))
    except Exception:  # noqa: BLE001
        return False
    _info, body = split_stream(raw)
    core = body
    if italic:
        core = _wrap_italic(core)
    if opacity < 0.999:
        gs_name = pdfres.add_extgstate(doc, page, opacity)
        if not gs_name:
            return False
        core = _wrap_opacity(core, gs_name)
    if hidden:
        core = _wrap_hidden(core)
    try:
        doc.update_stream(int(new_xref), _marker_bytes(new_info) + core)
    except Exception:  # noqa: BLE001
        return False
    # 移除旧内容流（此时 /Contents 仍保留新流，不会变成 null）
    remaining = [x for x in content_xrefs(page) if int(x) != int(obj.xref)]
    _set_page_contents(doc, page, remaining)
    return True


def _resize_overlay_text(
    doc: pymupdf.Document, page: pymupdf.Page, obj: MovableObject, base_rect: pymupdf.Rect
) -> bool:
    """缩放 overlay 文字：在新包围盒内重排（保留 id / 全部样式与状态）。"""
    try:
        data = doc.xref_stream(int(obj.xref))
    except Exception:  # noqa: BLE001
        return False
    info, _body = split_stream(data)
    if not info or str(info.get("id")) != obj.ident:
        return False
    text = str(info.get("text") or "")
    if not text.strip():
        return False  # 旧标记（没有原文）无法安全重排
    return _rewrite_overlay_text(
        doc, page, obj, info, base_rect=base_rect, text=text,
        font_label=str(info.get("font_label") or "微软雅黑") or "微软雅黑",
        fontsize=max(4.0, _safe_float(info.get("fontsize"), 14.0)),
        color=str(info.get("color") or "#1F2328"),
        bold=bool(info.get("bold")), italic=bool(info.get("italic")),
    )


def _resize_overlay_shape(
    doc: pymupdf.Document, page: pymupdf.Page, obj: MovableObject, base_rect: pymupdf.Rect
) -> bool:
    """缩放 overlay 图形：按标记里保存的归一化图形数据在新包围盒处重绘。"""
    state = _overlay_state(doc, obj)
    if state is None:
        return False
    info, _core, _dx, _dy, hidden, has_opacity, _italic = state
    shape_data = info.get("shape")
    drawings = shape_data.get("drawings") if isinstance(shape_data, dict) else None
    if not isinstance(drawings, list) or not drawings:
        return False
    # 旧版本保存的图形组可能带整页白底（归一化后占满整个组包围盒）：缩放重绘时
    # 排除它，否则白底会按新包围盒盖住该区域内的原有文字。
    drawings = [
        d for d in drawings
        if isinstance(d, dict) and not _is_normalized_background_drawing(d)
    ]
    if not drawings:
        return False
    before = content_xrefs(page)
    if not _draw_shape_drawings(page, drawings, base_rect):
        return False
    added = [x for x in content_xrefs(page) if x not in before]
    if not added:
        return False
    new_xref = added[-1]
    alpha = _safe_opacity(info.get("opacity", 1.0))
    need_opacity = bool(has_opacity) or alpha < 0.999
    try:
        raw = doc.xref_stream(int(new_xref))
    except Exception:  # noqa: BLE001
        return False
    _info, body = split_stream(raw)
    core = body
    if need_opacity:
        gs_name = pdfres.add_extgstate(doc, page, alpha)
        if not gs_name:
            return False
        core = _wrap_opacity(core, gs_name)
    if hidden:
        core = _wrap_hidden(core)
    new_info = dict(info)
    new_info["bbox"] = [round(float(base_rect.x0), 3), round(float(base_rect.y0), 3),
                        round(float(base_rect.x1), 3), round(float(base_rect.y1), 3)]
    new_info.pop("ob", None)
    if isinstance(shape_data, dict):
        cleaned = dict(shape_data)
        cleaned["drawings"] = drawings
        new_info["shape"] = cleaned
    try:
        doc.update_stream(int(new_xref), _marker_bytes(new_info) + core)
    except Exception:  # noqa: BLE001
        return False
    _replace_stream_keep_position(doc, page, int(obj.xref), int(new_xref))
    return True


def replace_overlay_text(
    doc: pymupdf.Document,
    obj: MovableObject,
    text: str,
    *,
    font_label: str | None = None,
    fontsize: float | None = None,
    color: str | None = None,
    fit_width: bool = True,
) -> bool:
    """改写 overlay 文字对象的文字内容与可选样式（保留 id / 透明度 / 隐藏 / 锁定）。

    Args:
        doc: 文档（调用方负责放在撤销上下文里）。
        obj: 文字 overlay 对象（``source == "overlay"``、``kind == "text"``）。
        text: 新文字（空文字返回 False，不修改文档）。
        font_label / fontsize / color: 新样式；None 表示沿用原样式。
        fit_width: 是否自动适配原包围盒宽度（False 时按行数向下扩展包围盒高度）。

    Returns:
        是否成功改写；对象不存在 / 不是文字 overlay / 空文字时返回 False。
    """
    if obj is None or obj.source != SOURCE_OVERLAY or obj.kind != OVERLAY_TEXT:
        return False
    page = _safe_page(doc, obj.page_index)
    if page is None:
        return False
    try:
        data = doc.xref_stream(int(obj.xref))
    except Exception:  # noqa: BLE001
        return False
    info, _body = split_stream(data)
    if not info or str(info.get("id")) != obj.ident:
        return False
    content = str(text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip()
    if not content.strip():
        return False
    try:
        base_rect = pymupdf.Rect(*[float(v) for v in info.get("bbox")]).normalize()
    except Exception:  # noqa: BLE001
        return False
    if base_rect.is_empty:
        return False
    new_font = str(font_label) if font_label else str(info.get("font_label") or "微软雅黑")
    new_font = new_font or "微软雅黑"
    current_size = _safe_float(info.get("fontsize"), 14.0)
    if fontsize is not None:
        new_size = _safe_float(fontsize, current_size)
    else:
        new_size = current_size
    new_size = max(4.0, min(300.0, new_size))
    new_color = str(color) if color else str(info.get("color") or "#1F2328")
    if not fit_width:
        line_count = max(1, content.count("\n") + 1)
        needed = line_count * new_size * 1.45 + 2.0
        if needed > base_rect.height:
            base_rect = pymupdf.Rect(base_rect.x0, base_rect.y0,
                                     base_rect.x1, base_rect.y0 + needed)
    return _rewrite_overlay_text(
        doc, page, obj, info, base_rect=base_rect, text=content,
        font_label=new_font, fontsize=new_size, color=new_color,
        bold=bool(info.get("bold")), italic=bool(info.get("italic")),
    )


# ======================================================================
# 缩放：批注几何改写
# ======================================================================
def _parse_pdf_number_array(text: str) -> list:
    """把 PDF 数组字符串解析成嵌套 Python 列表（数值转 float）。"""
    tokens = str(text).replace("[", " [ ").replace("]", " ] ").split()
    stack: list[list] = [[]]
    for token in tokens:
        if token == "[":
            stack.append([])
        elif token == "]":
            if len(stack) <= 1:
                raise ValueError("括号不匹配")
            item = stack.pop()
            stack[-1].append(item)
        else:
            stack[-1].append(float(token))
    if len(stack) != 1 or len(stack[0]) != 1 or not isinstance(stack[0][0], list):
        raise ValueError("非法数组")
    return stack[0][0]


def _map_point_tree(node: list, mapper) -> list:
    """对嵌套的坐标数组（每两个数为一个点）逐点应用 ``mapper(x, y)``。"""
    if not isinstance(node, list):
        raise ValueError("非法节点")
    if node and isinstance(node[0], list):
        return [_map_point_tree(child, mapper) for child in node]
    if len(node) % 2 != 0:
        return list(node)
    out = list(node)
    for index in range(0, len(out), 2):
        out[index], out[index + 1] = mapper(out[index], out[index + 1])
    return out


def _format_pdf_number_array(node: list) -> str:
    """把嵌套数值列表格式化回 PDF 数组字符串。"""
    if node and isinstance(node[0], list):
        return "[" + " ".join(_format_pdf_number_array(child) for child in node) + "]"
    return "[" + " ".join(repr(round(float(v), 4)) for v in node) + "]"


def _resize_annot(
    doc: pymupdf.Document, page: pymupdf.Page, obj: MovableObject, new_base: pymupdf.Rect
) -> bool:
    """缩放本软件批注：按类型改写几何并刷新外观流。

    - 矩形 / 椭圆 / 便签：``set_rect`` + ``update()``；
    - 直线 / 箭头 / 高亮 / 手绘：按仿射缩放 ``/L``、``/QuadPoints``、``/InkList``
      （PDF 用户空间 y 轴向上）后 ``update()`` 重建外观流与 ``/Rect``。
    """
    annot = _annot_on_page(page, int(obj.xref))
    if annot is None:
        return False
    try:
        info = annot.info or {}
    except Exception:  # noqa: BLE001
        return False
    if not annotations.is_own_mark(info.get("title")):
        return False
    if obj.ident and annotations.annot_uid(doc, annot) != obj.ident:
        return False
    try:
        old_base = pymupdf.Rect(annot.rect).normalize()
    except Exception:  # noqa: BLE001
        return False
    try:
        raw_type = str(annot.type[1])
    except Exception:  # noqa: BLE001
        raw_type = ""
    try:
        if raw_type == "Text":
            # 便签（Sticky Note）：MuPDF 按固定图标尺寸绘制（/Rect 会被强制收敛到图标框），
            # 缩放不会改变其外观，直接视为不支持缩放（仍可移动 / 删除）。
            return False
        if raw_type in ("Square", "Circle", "FreeText"):
            annot.set_rect(pymupdf.Rect(new_base))
            annot.update()
            return True
        # 直线 / 箭头 / 高亮 / 手绘：以几何点（/L、/QuadPoints、/InkList）的实际包围盒
        # 作为映射基准；外观流 padding 会让 update() 后的 /Rect 比内容包围盒大
        # （高亮、手绘等），因此迭代修正目标内容框，使最终 /Rect 紧贴请求的新包围盒。
        base_height = float(page.mediabox.height)
        trees: list[tuple[str, list]] = []
        for key in ("L", "QuadPoints", "InkList"):
            try:
                kind, value = doc.xref_get_key(int(annot.xref), key)
            except Exception:  # noqa: BLE001
                continue
            if kind != "array":
                continue
            try:
                trees.append((key, _parse_pdf_number_array(str(value))))
            except Exception:  # noqa: BLE001
                continue
        if not trees:
            return False

        def _collect_pairs(node: list, out: list[tuple[float, float]]) -> None:
            if not isinstance(node, list):
                raise ValueError("非法节点")
            if node and isinstance(node[0], list):
                for child in node:
                    _collect_pairs(child, out)
                return
            if len(node) % 2 != 0:
                return
            for index in range(0, len(node), 2):
                out.append((float(node[index]), float(node[index + 1])))

        xs: list[float] = []
        ys: list[float] = []
        for _key, tree in trees:
            pairs: list[tuple[float, float]] = []
            _collect_pairs(tree, pairs)
            for x, y in pairs:
                xs.append(x)
                ys.append(base_height - y)
        if not xs or not ys:
            return False
        cb_x0, cb_x1 = min(xs), max(xs)
        cb_y0, cb_y1 = min(ys), max(ys)
        span_x = cb_x1 - cb_x0
        span_y = cb_y1 - cb_y0
        has_x = span_x > 1e-4
        has_y = span_y > 1e-4

        def _apply(target: pymupdf.Rect) -> pymupdf.Rect | None:
            """把原始几何点映射到 ``target`` 内容框并 update()，返回更新后的 /Rect。"""
            mid_x = (target.x0 + target.x1) / 2.0
            mid_y = (target.y0 + target.y1) / 2.0
            sx = (target.x1 - target.x0) / span_x if has_x else 0.0
            sy = (target.y1 - target.y0) / span_y if has_y else 0.0

            def map_point(x: float, y: float) -> tuple[float, float]:
                bx = (target.x0 + (x - cb_x0) * sx) if has_x else mid_x
                by = (target.y0 + ((base_height - y) - cb_y0) * sy) if has_y else mid_y
                return bx, base_height - by

            for key, tree in trees:
                mapped = _map_point_tree(tree, map_point)
                doc.xref_set_key(int(annot.xref), key, _format_pdf_number_array(mapped))
            annot.update()
            kind, value = doc.xref_get_key(int(annot.xref), "Rect")
            if kind != "array":
                return None
            nums = [float(token) for token in re.findall(r"-?\d+(?:\.\d+)?", str(value))]
            if len(nums) < 4:
                return None
            # /Rect 为 PDF 用户空间（y 轴向上）：换算成未旋转页面坐标（y 轴向下）
            return pymupdf.Rect(
                nums[0], base_height - nums[3], nums[2], base_height - nums[1]
            ).normalize()

        target = pymupdf.Rect(new_base)
        prev_err = float("inf")
        for _ in range(5):
            rect_now = _apply(target)
            if rect_now is None:
                return False
            errs: list[float] = []
            if has_x:
                errs.extend((float(new_base.x0) - rect_now.x0, float(new_base.x1) - rect_now.x1))
            if has_y:
                errs.extend((float(new_base.y0) - rect_now.y0, float(new_base.y1) - rect_now.y1))
            err = max((abs(value) for value in errs), default=0.0)
            if err <= 0.05 or err >= prev_err - 1e-4:
                break
            prev_err = err
            nxt = pymupdf.Rect(target)
            if has_x:
                nxt.x0 = target.x0 + (float(new_base.x0) - rect_now.x0)
                nxt.x1 = target.x1 + (float(new_base.x1) - rect_now.x1)
            if has_y:
                nxt.y0 = target.y0 + (float(new_base.y0) - rect_now.y0)
                nxt.y1 = target.y1 + (float(new_base.y1) - rect_now.y1)
            if nxt.x1 - nxt.x0 < 0.2 or nxt.y1 - nxt.y0 < 0.2:
                break
            target = nxt
        return True
    except Exception:  # noqa: BLE001
        return False


def resize_object(
    doc: pymupdf.Document, obj: MovableObject, new_rect: Sequence[float]
) -> bool:
    """把一个对象缩放到新的显示坐标包围盒（覆盖 overlay 文字 / 图片 / 图形与批注）。

    Args:
        doc: 文档（调用方负责放在撤销上下文 / 实时编辑里）。
        obj: 要缩放的对象（原有文字 / 图片 / 图形需先转成 overlay 对象）。
        new_rect: 新包围盒 ``(x0, y0, x1, y1)``（显示坐标 pt）。

    Returns:
        是否成功缩放；对象不支持 / 已不存在 / 新包围盒非法时返回 False。
    """
    if obj is None:
        return False
    page = _safe_page(doc, obj.page_index)
    if page is None:
        return False
    try:
        base = to_base_rect(page, new_rect)
    except Exception:  # noqa: BLE001
        return False
    if base.width < 0.5 or base.height < 0.5:
        return False
    if obj.source == SOURCE_ANNOT:
        return _resize_annot(doc, page, obj, base)
    if obj.source != SOURCE_OVERLAY:
        return False
    if obj.kind == OVERLAY_TEXT:
        return _resize_overlay_text(doc, page, obj, base)
    if obj.kind == OVERLAY_IMAGE:
        return _resize_overlay_image(doc, page, obj, base)
    if obj.kind == OVERLAY_SHAPE:
        return _resize_overlay_shape(doc, page, obj, base)
    return False
