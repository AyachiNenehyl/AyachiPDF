"""PDF 页面资源字典的低层辅助（字体资源清理、ExtGState 注入）。

PyMuPDF 没有直接增删 ``/Resources/Font``、``/Resources/ExtGState`` 条目的公开 API，
且页面的 ``/Resources`` 可能是内联字典，也可能是指向独立对象的间接引用，
``/ExtGState`` 本身还可能是指向字典的间接引用。本模块把这几类情况统一成
“先拿到一个可写的字典对象 xref，再改它的键”，供文字插入与可移动对象使用。

所有函数都在原地修改文档；修改直接写入对象字典，当前 Page 立即读到最新内容。
注意：不要在这些流程里调用 ``doc.reload_page(page)``——PyMuPDF 1.28 的 reload_page
会返回新对象并把传入的 page 置为失效，调用方后续还要继续用同一个 page。
"""

from __future__ import annotations

import contextlib
import uuid

import pymupdf

# 本软件写入内容流的对象标记前缀（overlays 模块复用同一常量，避免两处漂移）
OBJECT_MARKER_PREFIX = b"% AYAPDF-OBJ "


def _ref_xref(value: str) -> int | None:
    """把 ``"12 0 R"`` 解析为 12；解析失败返回 None。"""
    parts = str(value or "").split()
    if len(parts) >= 3 and parts[-1] == "R":
        try:
            return int(parts[0])
        except ValueError:
            return None
    return None


def _ensure_dict_xref(doc: pymupdf.Document, parent_xref: int, key: str) -> int | None:
    """确保 ``parent_xref`` 的 ``key`` 是一个可写的间接字典，返回其 xref。

    - 已是间接引用：直接返回该 xref；
    - 是内联字典：转存为新的间接对象并写回父对象（便于后续按单个键读写）；
    - 不存在（null）：新建空字典对象并挂到父对象。
    """
    try:
        kind, value = doc.xref_get_key(int(parent_xref), key)
    except Exception:  # noqa: BLE001
        return None
    if kind == "xref":
        return _ref_xref(value)
    if kind == "dict":
        try:
            new_xref = doc.get_new_xref()
            doc.update_object(new_xref, value)
            doc.xref_set_key(int(parent_xref), key, f"{new_xref} 0 R")
            return int(new_xref)
        except Exception:  # noqa: BLE001
            return None
    if kind == "null":
        try:
            new_xref = doc.get_new_xref()
            doc.update_object(new_xref, "<<>>")
            doc.xref_set_key(int(parent_xref), key, f"{new_xref} 0 R")
            return int(new_xref)
        except Exception:  # noqa: BLE001
            return None
    return None


def page_resources_xref(doc: pymupdf.Document, page: pymupdf.Page) -> int | None:
    """返回页面 ``/Resources`` 字典对象的 xref（必要时把内联字典转为间接对象）。"""
    try:
        kind, value = doc.xref_get_key(page.xref, "Resources")
    except Exception:  # noqa: BLE001
        return None
    if kind == "xref":
        return _ref_xref(value)
    if kind in ("dict", "null"):
        try:
            new_xref = doc.get_new_xref()
            doc.update_object(new_xref, value if kind == "dict" else "<<>>")
            doc.xref_set_key(page.xref, "Resources", f"{new_xref} 0 R")
            return int(new_xref)
        except Exception:  # noqa: BLE001
            return None
    return None


def add_extgstate(doc: pymupdf.Document, page: pymupdf.Page, alpha: float) -> str:
    """为页面新增一个半透明图形状态（``/ca`` 与 ``/CA`` 同时设为 ``alpha``）。

    Args:
        doc: 文档。
        page: 目标页面。
        alpha: 不透明度 0~1。

    Returns:
        写入成功的资源名（如 ``AyGS1a2b3c4d5``）；失败时返回空字符串。
    """
    value = max(0.0, min(1.0, float(alpha)))
    resources = page_resources_xref(doc, page)
    if resources is None:
        return ""
    gs_xref = _ensure_dict_xref(doc, resources, "ExtGState")
    if gs_xref is None:
        return ""
    name = "AyGS" + uuid.uuid4().hex[:10]
    body = f"<< /Type /ExtGState /ca {value:.4f} /CA {value:.4f} >>"
    try:
        doc.xref_set_key(int(gs_xref), name, body)
    except Exception:  # noqa: BLE001
        return ""
    return name


def remove_font_resource(doc: pymupdf.Document, page: pymupdf.Page, name: str) -> bool:
    """从页面 ``/Resources/Font`` 删除一个字体资源条目（不存在时返回 False）。"""
    if not name:
        return False
    try:
        kind, value = doc.xref_get_key(page.xref, "Resources")
    except Exception:  # noqa: BLE001
        return False
    if kind == "null":
        return False
    resources = _ref_xref(value) if kind == "xref" else page_resources_xref(doc, page)
    if resources is None:
        return False
    try:
        font_kind, font_value = doc.xref_get_key(int(resources), "Font")
    except Exception:  # noqa: BLE001
        return False
    if font_kind == "null":
        return False
    font_xref = _ref_xref(font_value) if font_kind == "xref" else _ensure_dict_xref(doc, int(resources), "Font")
    if font_xref is None:
        return False
    try:
        doc.xref_set_key(int(font_xref), name, "null")
    except Exception:  # noqa: BLE001
        return False
    return True


def font_resource_names(doc: pymupdf.Document, page: pymupdf.Page) -> set[str]:
    """返回页面字体资源名字集合（如 ``{"F_pdfed", "AyT..."}``）。"""
    names: set[str] = set()
    try:
        for item in page.get_fonts(full=True):
            if len(item) > 4 and item[4]:
                names.add(str(item[4]))
    except Exception:  # noqa: BLE001
        pass
    return names


# ----------------------------------------------------------------------
# 内容流暂存（redaction 期间保护带对象标记的 overlay 内容流）
# ----------------------------------------------------------------------
def detach_marked_streams(
    doc: pymupdf.Document,
    page: pymupdf.Page,
    prefix: bytes = OBJECT_MARKER_PREFIX,
) -> list[int]:
    """把页面 ``/Contents`` 里带对象标记的内容流暂时摘下来（返回被摘下的 xref 列表）。

    为什么需要：``Page.apply_redactions()``（以及 ``insert_textbox`` 之类的
    内容流重写）会把页面多个内容流合并成一条并丢弃其中的注释行，导致本软件
    overlay 对象的 ``% AYAPDF-OBJ`` 标记消失——对象随之无法被识别、拖动、删除。
    在必须做 redaction 的流程里先用本函数把带标记的流移出 ``/Contents``，
    处理完再 :func:`reattach_streams` 原样挂回，overlay 内容与标记都能保留。

    Args:
        doc: 文档。
        page: 目标页面。
        prefix: 对象标记前缀（默认 :data:`OBJECT_MARKER_PREFIX`）。

    Returns:
        被摘下的内容流 xref 列表（按原顺序）；没有带标记的流时返回空列表。

    Raises:
        RuntimeError: 读不到页面内容流或重写 ``/Contents`` 失败。此时文档保持未改动
            状态，由调用方事务回滚；绝不静默退化成“照常 redaction”（那会让 overlay
            流被合并 / 丢标记）。
    """
    try:
        xrefs = [int(x) for x in page.get_contents()]
    except Exception as exc:  # noqa: BLE001 - 页面内容流读不到就不能安全继续
        raise RuntimeError(f"读取页面内容流失败：{exc}") from exc
    keep: list[int] = []
    detached: list[int] = []
    for xref in xrefs:
        try:
            data = doc.xref_stream(xref)
        except Exception:  # noqa: BLE001 - 损坏流按普通流保留
            keep.append(xref)
            continue
        if data and data.startswith(prefix):
            detached.append(xref)
        else:
            keep.append(xref)
    if not detached:
        return []
    text = "[" + " ".join(f"{x} 0 R" for x in keep) + "]" if keep else "null"
    try:
        # 注意：不能调 ``doc.reload_page(page)``——PyMuPDF 1.28 的 reload_page 会返回
        # 新 Page 并把传入的 page 对象置为失效（page.this = None），调用方后续还要
        # 继续用同一个 page 做 redaction / 重写。``xref_set_key`` 修改页面对象字典
        # 后当前 page 立即读到新的 /Contents，无需重载。
        doc.xref_set_key(page.xref, "Contents", text)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"暂存 overlay 内容流失败：{exc}") from exc
    return detached


def reattach_streams(doc: pymupdf.Document, page: pymupdf.Page, xrefs: list[int]) -> bool:
    """把 :func:`detach_marked_streams` 摘下的内容流按原顺序挂回页面末尾（保持在上层）。

    Raises:
        RuntimeError: 读取当前 ``/Contents`` 或写回失败。调用方必须把它当致命错误处理
            （上层事务回滚），不能静默忽略：否则被摘下的 overlay 流会永久脱离页面。
    """
    if not xrefs:
        return False
    try:
        current = [int(x) for x in page.get_contents()]
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"读取页面内容流失败：{exc}") from exc
    merged = current + [int(x) for x in xrefs if int(x) not in current]
    text = "[" + " ".join(f"{x} 0 R" for x in merged) + "]"
    try:
        doc.xref_set_key(page.xref, "Contents", text)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"挂回 overlay 内容流失败：{exc}") from exc
    return True


def append_content_stream(doc: pymupdf.Document, page: pymupdf.Page, data: bytes) -> int:
    """新建一条内容流并追加到页面 ``/Contents`` 末尾，返回新流 xref；失败返回 0。

    不调用 ``doc.reload_page(page)``（见模块头部说明）；``xref_set_key`` 后当前页立即
    读到新内容流。
    """
    try:
        xref = int(doc.get_new_xref())
        doc.update_object(xref, "<<>>")
        doc.update_stream(xref, bytes(data))
        current = [int(x) for x in page.get_contents()]
        value = "[" + " ".join(f"{x} 0 R" for x in current + [xref]) + "]"
        doc.xref_set_key(page.xref, "Contents", value)
    except Exception:  # noqa: BLE001 - 失败由调用方按“转换失败”处理
        return 0
    return xref


# ----------------------------------------------------------------------
# 页面资源快照 / 补回（redaction 会按“仍在页面上的内容”重建 /Resources）
# ----------------------------------------------------------------------
_RESOURCE_CATEGORIES = (
    "Font", "ExtGState", "XObject", "ColorSpace", "Pattern", "Shading", "Properties",
)


def _resource_value(kind: str, value: str) -> str:
    """把 ``xref_get_key`` 返回的 ``(kind, value)`` 还原成可写回 ``xref_set_key`` 的值串。"""
    text = str(value or "")
    if kind == "name":
        return text if text.startswith("/") else "/" + text
    if kind == "string":
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        return "(" + escaped + ")"
    if kind == "null":
        return "null"
    return text


def snapshot_page_resources(
    doc: pymupdf.Document, page: pymupdf.Page
) -> tuple[int | None, list[tuple[str, str, str, str]]]:
    """记录页面 ``/Resources`` 的资源条目（类别, 资源名, 值类型, 值）。

    同时把内联的类别子字典转成间接对象，便于之后逐条补回。redaction 会按“仍在
    页面上的内容”重建 ``/Resources``，被临时摘下的 overlay 流所引用的字体 / 图片 /
    ExtGState 会因此丢失，需要在流挂回后按本快照补回。

    Returns:
        ``(Resources 对象 xref, 条目列表)``；读取失败时返回 ``(None, [])``。
    """
    entries: list[tuple[str, str, str, str]] = []
    try:
        res_xref = page_resources_xref(doc, page)
    except Exception:  # noqa: BLE001
        return None, entries
    if res_xref is None:
        return None, entries
    for category in _RESOURCE_CATEGORIES:
        try:
            kind, _value = doc.xref_get_key(int(res_xref), category)
        except Exception:  # noqa: BLE001
            continue
        if kind not in ("dict", "xref"):
            continue
        try:
            cat_xref = _ensure_dict_xref(doc, int(res_xref), category)
        except Exception:  # noqa: BLE001
            cat_xref = None
        if cat_xref is None:
            continue
        try:
            keys = list(doc.xref_get_keys(int(cat_xref)))
        except Exception:  # noqa: BLE001
            continue
        for key in keys:
            try:
                entry_kind, entry_value = doc.xref_get_key(int(cat_xref), str(key))
            except Exception:  # noqa: BLE001
                continue
            if entry_kind == "null":
                continue
            entries.append((category, str(key), str(entry_kind), str(entry_value)))
    return int(res_xref), entries


def restore_page_resources(
    doc: pymupdf.Document,
    page: pymupdf.Page,
    snapshot: tuple[int | None, list[tuple[str, str, str, str]]] | None,
) -> int:
    """把快照里在重建后的 ``/Resources`` 中缺失的资源条目补回（返回补回数量）。

    Raises:
        RuntimeError: 页面 ``/Resources`` 不可读写或补回某个条目失败。调用方必须回滚
            整个事务——静默吞掉会让 overlay 流挂回后引用不到自己的字体 / 图片资源。
    """
    if not snapshot:
        return 0
    _old_res, entries = snapshot
    if not entries:
        return 0
    try:
        res_xref = page_resources_xref(doc, page)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"读取页面资源失败：{exc}") from exc
    if res_xref is None:
        raise RuntimeError("页面缺少可写的 /Resources 字典")
    restored = 0
    for category in sorted({cat for cat, *_ in entries}):
        try:
            kind, _value = doc.xref_get_key(int(res_xref), category)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"读取页面资源类别 {category} 失败：{exc}") from exc
        if kind not in ("null", "dict", "xref"):
            continue
        try:
            cat_xref = _ensure_dict_xref(doc, int(res_xref), category)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"准备资源类别 {category} 失败：{exc}") from exc
        if cat_xref is None:
            raise RuntimeError(f"资源类别 {category} 无法写入")
        for cat, name, value_kind, value in entries:
            if cat != category:
                continue
            try:
                existing_kind, _existing = doc.xref_get_key(int(cat_xref), name)
            except Exception:  # noqa: BLE001
                existing_kind = "null"
            if existing_kind != "null":
                continue
            try:
                doc.xref_set_key(int(cat_xref), name, _resource_value(value_kind, value))
                restored += 1
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"恢复资源条目 {category}/{name} 失败：{exc}") from exc
    return restored


@contextlib.contextmanager
def protect_marked_streams(doc: pymupdf.Document, page: pymupdf.Page):
    """上下文：临时摘下带对象标记的 overlay 内容流，退出时挂回并补回被 redaction 丢掉的资源。

    用法::

        with pdfres.protect_marked_streams(doc, page):
            page.add_redact_annot(...)
            page.apply_redactions(...)

    ``apply_redactions`` 会合并页面内容流并丢弃其中的 ``% AYAPDF-OBJ`` 标记，还会按
    仍留在页面上的内容重建 ``/Resources``；本上下文保证 overlay 流及其字体 / 图片 /
    ExtGState 资源在 redaction 前后完全保留。

    失败语义（绝不静默吞掉）：

    - ``detach_marked_streams`` 失败 → 直接抛出 ``RuntimeError``（尚未改动文档）；
    - ``yield`` 体内抛异常 → 原异常继续向上传播（由上层事务回滚整份文档）；
    - 清理（挂回流 / 恢复资源）失败且体内没有异常 → 抛出 ``RuntimeError``，让上层
      回滚，而不是留下被永久摘下 / 缺资源的 overlay。
    """
    detached = detach_marked_streams(doc, page)
    snapshot = snapshot_page_resources(doc, page) if detached else None
    body_error: BaseException | None = None
    try:
        yield detached
    except BaseException as exc:  # noqa: BLE001 - 先记下体内异常，finally 里不掩盖它
        body_error = exc
        raise
    finally:
        if detached:
            failures: list[str] = []
            try:
                reattach_streams(doc, page, detached)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"挂回 overlay 内容流失败：{exc}")
            try:
                restore_page_resources(doc, page, snapshot)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"恢复页面资源失败：{exc}")
            if failures and body_error is None:
                raise RuntimeError("；".join(failures))

