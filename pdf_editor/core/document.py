"""PDF 文档核心模型（纯逻辑，不依赖任何 GUI 库）。

职责：
- 打开 / 密码认证 / 关闭文档，清晰的错误分类；
- 页面渲染（支持缩放与高 DPI 采样，返回 PyMuPDF Pixmap，由 UI 层转 QImage）；
- 基于内存快照的撤销 / 重做（默认最多 20 步，带内存上限保护）；
- 页面管理：旋转、删除、上移/下移、重排、复制、提取、合并、插入；
- 原子保存（临时文件 + os.replace），并保留原有加密状态。

设计约束：
- 任何修改文档的操作都必须通过 ``self.edit()`` 上下文管理器进行，
  这样撤销栈、脏标记与缓存版本号才能保持一致；
- 快照恢复后旧的 ``Page`` 对象全部失效，调用方必须重新从 ``self.page(i)`` 获取。
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from dataclasses import dataclass
from typing import Iterator, Sequence

import pymupdf

# 撤销栈上限：步数与总字节数（防止大文档吃光内存）
MAX_UNDO_STEPS = 20
MAX_UNDO_BYTES = 256 * 1024 * 1024

# 生成快照时统一使用的选项：保留原有加密，开启压缩。
#
# no_new_id=True：禁止每次序列化都改写 trailer 的 /ID（否则同一文档两次 tobytes
# 结果都不同，实时编辑“拖回原位 = 未改变”的字节比较就永远不成立）。
#
# 这里必须使用 garbage=1（仅清理真正无引用的对象），不能使用 garbage>=2：
# MuPDF 的强回收会把仍被图片 /ColorSpace 引用的 ICC 流释放并重编号对象，
# 既会让后续新对象复用旧对象号（图片颜色空间损坏、图片水印静默不可见），
# 也会让存活批注的 xref 变化（缓存了旧 xref 的删除操作就会误删别的批注）。
# 正式保存（save()）不改变内存对象编号，仍可使用 garbage=3 以获得更小体积。
_SNAP_OPTS = {"garbage": 1, "deflate": True, "no_new_id": True,
              "encryption": pymupdf.PDF_ENCRYPT_KEEP}

# 实时编辑“指纹”序列化选项：去掉加密以获得确定性字节。
# 加密文档用 _SNAP_OPTS 的 PDF_ENCRYPT_KEEP 序列化时，每次都会重新生成加密密钥 /
# 盐，同一份未改动的文档连续两次 tobytes 结果都不同，无法用来判断“拖回原位 =
# 未改变”。因此指纹统一用不加密序列化；它只用于比较，不用于恢复（恢复 / 撤销栈
# 仍使用带加密的 _SNAP_OPTS 快照）。
_FINGERPRINT_OPTS = {"garbage": 1, "deflate": True, "no_new_id": True,
                     "encryption": pymupdf.PDF_ENCRYPT_NONE,
                     "owner_pw": "", "user_pw": ""}


class PdfError(Exception):
    """PDF 相关错误的基类。"""


class PdfOpenError(PdfError):
    """无法打开文件（路径不存在、文件损坏、权限不足等）。"""


class PdfPasswordRequired(PdfError):
    """文件已加密，需要用户输入密码。"""


class PdfPasswordError(PdfError):
    """用户输入的密码错误。"""


class PdfPageRangeError(PdfError):
    """页面序号 / 页码范围不合法。"""


@dataclass
class DocInfo:
    """文档属性信息（用于“文档属性”对话框）。"""

    path: str | None = None
    page_count: int = 0
    file_size: int = 0
    is_encrypted: bool = False
    title: str = ""
    author: str = ""
    subject: str = ""
    keywords: str = ""
    creator: str = ""
    producer: str = ""
    pdf_version: str = ""
    first_page_size: tuple[float, float] = (0.0, 0.0)


def parse_page_ranges(spec: str, page_count: int) -> list[list[int]]:
    """把 ``"1-3,5,7-9"`` 形式的范围字符串解析为若干组 0 基页面序号。

    Args:
        spec: 用户输入的范围字符串，支持 ``1-3,5`` 这种逗号分隔的写法，
            也支持中文逗号与空格分隔。
        page_count: 文档总页数，用于越界校验。

    Returns:
        列表的列表，每个子列表表示一个连续范围（组内升序去重）。

    Raises:
        PdfPageRangeError: 语法错误或存在越界页码。
    """
    if page_count <= 0:
        raise PdfPageRangeError("文档没有页面")
    groups: list[list[int]] = []
    normalized = spec.replace("，", ",").replace("；", ",").replace(";", ",").replace("、", ",")
    for raw_part in normalized.split(","):
        part = raw_part.strip()
        if not part:
            continue
        if "-" in part or "~" in part or "—" in part:
            sep = "-" if "-" in part else ("~" if "~" in part else "—")
            pieces = part.split(sep)
            if len(pieces) != 2 or not pieces[0].strip().isdigit() or not pieces[1].strip().isdigit():
                raise PdfPageRangeError(f"无法识别的页码范围：{raw_part.strip()}")
            start, end = int(pieces[0].strip()), int(pieces[1].strip())
            if start > end:
                raise PdfPageRangeError(f"页码范围起止颠倒：{raw_part.strip()}")
            if start < 1 or end > page_count:
                raise PdfPageRangeError(f"页码范围超出文档范围 1-{page_count}：{raw_part.strip()}")
            groups.append(list(range(start - 1, end)))
        else:
            if not part.isdigit():
                raise PdfPageRangeError(f"无法识别的页码：{part}")
            page_no = int(part)
            if page_no < 1 or page_no > page_count:
                raise PdfPageRangeError(f"页码超出文档范围 1-{page_count}：{page_no}")
            groups.append([page_no - 1])
    if not groups:
        raise PdfPageRangeError("请输入页码范围，例如 1-3,5")
    return groups


class PdfDocument:
    """对 ``pymupdf.Document`` 的上层封装：编辑能力 + 撤销重做。"""

    def __init__(self) -> None:
        self._doc: pymupdf.Document | None = None
        self._path: str | None = None
        self._dirty: bool = False
        self._revision: int = 0
        self._encrypted: bool = False
        self._password: str | None = None
        self._undo_stack: list[bytes] = []
        self._redo_stack: list[bytes] = []
        # 最近一次“已保存 / 刚打开”的干净状态对应的撤销栈深度；
        # -1 表示干净状态已无法通过撤销 / 重做回到（如新建未保存文档、或撤销后又做了新编辑）。
        self._save_marker: int = 0
        # 实时编辑（拖动等连续手势）状态：None 表示当前没有进行中的实时编辑
        self._live_snapshot: bytes | None = None
        # 进入实时编辑时的确定性“内容指纹”（去加密序列化，加密文档也稳定可比）
        self._live_fingerprint: bytes | None = None
        self._live_depth_before: int = 0
        self._live_dirty_before: bool = False
        self._live_marker_before: int = 0
        self._live_changed: bool = False

    # ------------------------------------------------------------------
    # 基本状态
    # ------------------------------------------------------------------
    @property
    def is_open(self) -> bool:
        """当前是否已加载文档。"""
        return self._doc is not None and not self._doc.is_closed

    @property
    def doc(self) -> pymupdf.Document:
        """底层 PyMuPDF 文档对象（未打开时抛 PdfError）。"""
        if self._doc is None or self._doc.is_closed:
            raise PdfError("尚未打开任何文档")
        return self._doc

    @property
    def path(self) -> str | None:
        """文档对应的磁盘路径；新建文档时为 None。"""
        return self._path

    @property
    def file_name(self) -> str:
        """用于标题栏显示的文件名。"""
        if self._path:
            return os.path.basename(self._path)
        return "未命名.pdf"

    @property
    def page_count(self) -> int:
        """总页数（未打开文档时为 0）。"""
        if not self.is_open:
            return 0
        return int(self._doc.page_count)

    @property
    def is_dirty(self) -> bool:
        """是否存在未保存的修改。"""
        return self._dirty

    @property
    def revision(self) -> int:
        """内容版本号，每次修改递增，供 UI 缓存失效使用。"""
        return self._revision

    @property
    def is_encrypted(self) -> bool:
        """打开时文档是否带加密。"""
        return self._encrypted

    @property
    def can_undo(self) -> bool:
        """是否可撤销。"""
        return bool(self._undo_stack)

    @property
    def can_redo(self) -> bool:
        """是否可重做。"""
        return bool(self._redo_stack)

    @property
    def undo_depth(self) -> int:
        """当前撤销栈中可用步数。"""
        return len(self._undo_stack)

    # ------------------------------------------------------------------
    # 打开 / 关闭 / 新建
    # ------------------------------------------------------------------
    def open(self, path: str, password: str | None = None) -> None:
        """打开指定 PDF 文件。

        Args:
            path: PDF 文件路径（支持中文、空格路径）。
            password: 加密文档的密码。

        Raises:
            PdfOpenError: 文件不存在、不是 PDF、已损坏或密码错误（密码错误抛
                ``PdfPasswordError``，它是 ``PdfError`` 的子类）。
            PdfPasswordRequired: 文件已加密且未提供密码。
        """
        if not path:
            raise PdfOpenError("文件路径为空")
        if not os.path.exists(path):
            raise PdfOpenError(f"文件不存在：\n{path}")
        if os.path.isdir(path):
            raise PdfOpenError(f"这是一个文件夹，不是 PDF 文件：\n{path}")

        # 读入内存后立即关闭文件句柄：这样文档不再占用磁盘文件，
        # 之后在同一路径上“保存覆盖”时 os.replace 不会被 Windows 拒绝（WinError 5），
        # 也能在保存成功后继续编辑（内存快照 / 保存都不依赖磁盘文件）。
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError as exc:
            raise PdfOpenError(f"无法读取文件：\n{path}\n\n详细信息：{exc}") from exc
        if not data:
            raise PdfOpenError(f"文件内容为空，无法打开：\n{path}")

        doc: pymupdf.Document | None = None
        try:
            doc = pymupdf.open("pdf", data)
        except Exception as exc:  # noqa: BLE001 - 统一转成业务异常
            raise PdfOpenError(f"无法打开该文件，可能不是有效的 PDF：\n{path}\n\n详细信息：{exc}") from exc

        # 注意：认证成功后 PyMuPDF 的 is_encrypted 会变成 False，必须在认证前记录
        encrypted = bool(doc.needs_pass or doc.is_encrypted)

        if doc.needs_pass:
            if not password:
                doc.close()
                raise PdfPasswordRequired("该文件已加密，请输入打开密码")
            try:
                ok = doc.authenticate(password)
            except Exception as exc:  # noqa: BLE001
                doc.close()
                raise PdfOpenError(f"密码校验过程出错：{exc}") from exc
            if not ok:
                doc.close()
                raise PdfPasswordError("密码错误，请重新输入")
        if doc.page_count <= 0:
            doc.close()
            raise PdfOpenError("该 PDF 不包含任何页面，无法打开")

        self._replace_doc(doc)
        self._path = os.path.abspath(path)
        self._encrypted = encrypted
        # 记住打开密码：内存快照（tobytes）仍保留加密，撤销 / 重做重建文档时需要它来认证
        self._password = password if encrypted else None
        self._dirty = False
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._save_marker = 0
        self._revision += 1
        self._clear_live_state()

    def new_blank(self, width: float = 595.28, height: float = 841.89) -> None:
        """新建一份只含一张空白页的文档（A4 尺寸）。"""
        doc = pymupdf.open()
        doc.new_page(width=width, height=height)
        self._replace_doc(doc)
        self._path = None
        self._encrypted = False
        self._password = None
        self._dirty = True
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._save_marker = -1  # 新建文档尚未保存，任何状态都属于“已修改”
        self._revision += 1
        self._clear_live_state()

    def close(self) -> None:
        """关闭文档并清空撤销栈。"""
        if self._doc is not None:
            try:
                self._doc.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响状态清理
                pass
        self._doc = None
        self._path = None
        self._dirty = False
        self._encrypted = False
        self._password = None
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._save_marker = 0
        self._revision += 1
        self._clear_live_state()

    def _clear_live_state(self) -> None:
        """丢弃进行中的实时编辑状态（打开 / 新建 / 关闭文档时调用）。"""
        self._live_snapshot = None
        self._live_fingerprint = None
        self._live_changed = False
        self._live_depth_before = 0
        self._live_dirty_before = False
        self._live_marker_before = 0

    def _replace_doc(self, new_doc: pymupdf.Document) -> None:
        """用新文档对象替换内部文档，并释放旧对象。"""
        old = self._doc
        self._doc = new_doc
        if old is not None and old is not new_doc:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # 渲染 / 页面访问
    # ------------------------------------------------------------------
    def page(self, index: int) -> pymupdf.Page:
        """按 0 基序号取页对象，越界抛 PdfPageRangeError。"""
        doc = self.doc
        if index < 0 or index >= doc.page_count:
            raise PdfPageRangeError(f"页码越界：{index + 1}（共 {doc.page_count} 页）")
        return doc[index]

    def page_size(self, index: int) -> tuple[float, float]:
        """返回指定页在显示坐标系下的宽高（单位 pt，已含页内旋转）。"""
        rect = self.page(index).rect
        return float(rect.width), float(rect.height)

    def page_sizes(self) -> list[tuple[float, float]]:
        """返回所有页面的宽高（pt）。"""
        doc = self.doc
        sizes: list[tuple[float, float]] = []
        for i in range(doc.page_count):
            rect = doc[i].rect
            sizes.append((float(rect.width), float(rect.height)))
        return sizes

    def render_page(self, index: int, zoom: float, dpr: float = 1.0,
                    clip: tuple[float, float, float, float] | None = None) -> pymupdf.Pixmap:
        """渲染指定页。

        Args:
            index: 0 基页序号。
            zoom: 缩放倍数（1.0 表示 72dpi 原始大小）。
            dpr: 设备像素比（高 DPI 屏幕传入 1.25/1.5/2.0 等）。
            clip: 可选裁剪区域 ``(x0, y0, x1, y1)``（显示坐标系 pt，即 ``page.rect`` 空间，
                已含页内旋转）；高倍缩放时只渲染可见分块，控制内存占用。

        Returns:
            不带透明通道的 RGB Pixmap（宽高为 逻辑尺寸 * dpr）。
        """
        page = self.page(index)
        scale = max(0.01, float(zoom) * max(0.1, float(dpr)))
        matrix = pymupdf.Matrix(scale, scale)
        if clip is not None:
            rect = pymupdf.Rect(clip)
            if rect.width > 0 and rect.height > 0:
                return page.get_pixmap(matrix=matrix, clip=rect, alpha=False, annots=True)
        return page.get_pixmap(matrix=matrix, alpha=False, annots=True)

    def page_text(self, index: int) -> str:
        """提取指定页纯文本。"""
        try:
            return self.page(index).get_text("text") or ""
        except Exception:  # noqa: BLE001 - 文本提取失败不应中断主流程
            return ""

    # ------------------------------------------------------------------
    # 快照 / 撤销 / 重做
    # ------------------------------------------------------------------
    def to_bytes(self) -> bytes:
        """把当前文档序列化为 PDF 字节串（保留原有加密状态）。"""
        return self.doc.tobytes(**_SNAP_OPTS)

    @contextlib.contextmanager
    def edit(self) -> Iterator[pymupdf.Document]:
        """编辑上下文：进入时拍快照入撤销栈，异常时自动回滚。

        失败回滚会弹出本次无效快照并恢复文档内容；但 ``_push_undo`` 若已按
        步数 / 内存上限丢弃了更旧的快照（无法恢复），「干净状态」标记必须按
        实际丢弃数前移，否则之后的 ``undo`` / ``redo`` 脏标记判定会整体错位。

        Yields:
            底层 ``pymupdf.Document``，供具体操作使用。
        """
        if self._live_snapshot is not None:
            raise PdfError("正在拖动对象，请先松开鼠标完成当前操作")
        doc = self.doc
        depth_before = len(self._undo_stack)
        snapshot = doc.tobytes(**_SNAP_OPTS)
        was_dirty = self._dirty
        marker_before = self._save_marker
        # 撤销后又做了新编辑：原先的“干净状态”位于被丢弃的重做分支上，之后无法再回到未修改
        if self._save_marker > depth_before:
            self._save_marker = -1
        dropped = self._push_undo(snapshot)
        self._redo_stack.clear()
        try:
            yield doc
        except Exception:
            # 回滚到刚才的快照，并把这次无效快照从撤销栈移除
            if self._undo_stack and self._undo_stack[-1] is snapshot:
                self._undo_stack.pop()
            self._restore_bytes(snapshot)
            self._dirty = was_dirty
            self._save_marker = self._rollback_marker(marker_before, depth_before, dropped)
            raise
        self._dirty = True
        self._revision += 1

    @staticmethod
    def _rollback_marker(marker_before: int, depth_before: int, dropped: int) -> int:
        """计算“失败的编辑”回滚后应恢复的干净状态标记。

        规则（与 ``_drop_oldest_undo`` / ``edit`` 的成功路径保持一致）：
        - ``marker_before < 0``：干净状态本来就不可达 → -1；
        - ``marker_before > depth_before``：干净状态位于本次编辑已清空的重做分支上 → -1；
        - 其余情况把 marker 按 ``dropped`` 次“0 → -1、> 0 减 1”的裁剪规则前移，
          中途变成负数说明干净状态快照本身已被丢弃 → -1。

        Args:
            marker_before: 进入 ``edit()`` 时的干净状态标记。
            depth_before: 进入 ``edit()`` 时的撤销栈深度。
            dropped: ``_push_undo`` 实际丢弃的旧快照数量。

        Returns:
            回滚后的干净状态标记（``-1`` 表示干净状态不可达）。
        """
        if marker_before < 0 or marker_before > depth_before:
            return -1
        marker = marker_before
        for _ in range(dropped):
            if marker <= 0:
                return -1
            marker -= 1
        return marker

    def _drop_oldest_undo(self) -> None:
        """弹出最旧的撤销快照，并同步“干净状态”标记。"""
        self._undo_stack.pop(0)
        if self._save_marker == 0:
            # 干净状态被挤出历史：之后无法靠撤销回到未修改状态
            self._save_marker = -1
        elif self._save_marker > 0:
            self._save_marker -= 1

    def _push_undo(self, snapshot: bytes) -> int:
        """把快照压入撤销栈，并按步数 / 内存上限裁剪最旧记录。

        Returns:
            实际被丢弃的旧快照数量（供失败回滚时修正干净状态标记）。
        """
        self._undo_stack.append(snapshot)
        dropped = 0
        while len(self._undo_stack) > MAX_UNDO_STEPS:
            self._drop_oldest_undo()
            dropped += 1
        while len(self._undo_stack) > 1 and sum(len(b) for b in self._undo_stack) > MAX_UNDO_BYTES:
            self._drop_oldest_undo()
            dropped += 1
        return dropped

    def _restore_bytes(self, data: bytes) -> None:
        """用内存中的 PDF 字节串重建底层文档对象（不修改脏标记，由调用方决定）。"""
        new_doc = pymupdf.open("pdf", data)
        # 加密文档的快照仍带密码保护，重建后必须先用打开时的密码认证才能继续读写
        if new_doc.needs_pass:
            try:
                new_doc.authenticate(self._password or "")
            except Exception:  # noqa: BLE001 - 认证异常不应中断撤销流程
                pass
        self._replace_doc(new_doc)
        self._revision += 1

    def undo(self) -> bool:
        """撤销上一步操作，成功返回 True。

        撤销回到最近一次保存 / 打开时的状态时，脏标记会自动清除；
        离开该状态则重新标记为已修改。
        """
        if self._live_snapshot is not None:
            return False
        if not self._undo_stack:
            return False
        current = self.doc.tobytes(**_SNAP_OPTS)
        data = self._undo_stack.pop()
        self._redo_stack.append(current)
        if len(self._redo_stack) > MAX_UNDO_STEPS:
            self._redo_stack.pop(0)
        self._restore_bytes(data)
        self._dirty = self._save_marker != len(self._undo_stack)
        return True

    def redo(self) -> bool:
        """重做被撤销的操作，成功返回 True。"""
        if self._live_snapshot is not None:
            return False
        if not self._redo_stack:
            return False
        current = self.doc.tobytes(**_SNAP_OPTS)
        data = self._redo_stack.pop()
        self._undo_stack.append(current)
        while len(self._undo_stack) > MAX_UNDO_STEPS:
            self._drop_oldest_undo()
        self._restore_bytes(data)
        self._dirty = self._save_marker != len(self._undo_stack)
        return True

    # ------------------------------------------------------------------
    # 实时编辑（拖动等连续手势：过程实时生效，最终只产生一步撤销）
    # ------------------------------------------------------------------
    @property
    def is_live_editing(self) -> bool:
        """是否正处于实时编辑（拖动对象）过程中。"""
        return self._live_snapshot is not None

    def _fingerprint_bytes(self) -> bytes:
        """返回用于“内容是否变化”比较的确定性字节指纹（加密文档也稳定）。

        加密文档用 :data:`_SNAP_OPTS` 的 ``PDF_ENCRYPT_KEEP`` 序列化时，每次都会
        重新生成加密密钥 / 盐，同一份未改动文档连续两次结果都不同；因此指纹统一用
        不加密序列化。注意不能对加密文档本身直接做去加密序列化（``PDF_ENCRYPT_NONE``
        会把内存中的文档解密，之后保存将不再加密），所以先按带加密方式复制一个独立
        副本，再对副本去加密序列化。该结果只用于比较，不用于恢复
        （恢复仍使用带加密的快照）。
        """
        doc = self.doc
        if self._encrypted or getattr(doc, "needs_pass", 0):
            copy = pymupdf.open("pdf", doc.tobytes(**_SNAP_OPTS))
            try:
                if copy.needs_pass:
                    try:
                        copy.authenticate(self._password or "")
                    except Exception:  # noqa: BLE001 - 副本认证失败时按原样尝试序列化
                        pass
                return copy.tobytes(**_FINGERPRINT_OPTS)
            finally:
                copy.close()
        return doc.tobytes(**_FINGERPRINT_OPTS)

    def begin_live_edit(self) -> bool:
        """进入实时编辑：拍下快照，之后每次 ``touch_live_edit()`` 立即可见。

        与 ``edit()`` 的区别：实时编辑期间文档会被反复修改、界面反复重绘，
        但只有 ``commit_live_edit()`` 时才把**进入时**的快照压入撤销栈
        （一次手势 = 一步撤销）；``cancel_live_edit()`` 原样恢复且不留撤销记录。

        Returns:
            是否成功进入（已在实时编辑中返回 False）。
        """
        if self._live_snapshot is not None:
            return False
        doc = self.doc
        self._live_snapshot = doc.tobytes(**_SNAP_OPTS)
        self._live_depth_before = len(self._undo_stack)
        self._live_dirty_before = self._dirty
        self._live_marker_before = self._save_marker
        self._live_changed = False
        # 指纹在拍完快照之后计算（两次序列化互不影响），供 commit 判断是否回到原位
        try:
            self._live_fingerprint = self._fingerprint_bytes()
        except Exception:  # noqa: BLE001 - 极端情况下取不到指纹时退回“按已变化”处理
            self._live_fingerprint = None
        return True

    def touch_live_edit(self) -> bool:
        """标记实时编辑期间内容已变化：递增版本号（画布据此重渲染）并置脏。

        Returns:
            是否处于实时编辑中（False 表示本次调用无效果）。
        """
        if self._live_snapshot is None:
            return False
        self._live_changed = True
        self._dirty = True
        self._revision += 1
        return True

    def commit_live_edit(self) -> bool:
        """提交实时编辑：把进入时的快照入栈（一次手势只算一步撤销）。

        Returns:
            是否真的产生了可撤销的变化（内容与进入时完全一致、或没有触碰过文档时
            返回 False：不占撤销步、不清空重做栈、不改变脏状态）。
        """
        snapshot = self._live_snapshot
        if snapshot is None:
            return False
        changed = self._live_changed
        depth_before = self._live_depth_before
        dirty_before = self._live_dirty_before
        marker_before = self._live_marker_before
        fingerprint = self._live_fingerprint
        self._live_snapshot = None
        self._live_fingerprint = None
        self._live_changed = False
        if not changed:
            return False
        try:
            current = self._fingerprint_bytes()
        except Exception:  # noqa: BLE001 - 序列化失败按“已变化”处理
            current = None
        if fingerprint is not None and current == fingerprint:
            # 与进入时的确定性指纹完全一致：分两种情况
            # 1. 会话期间底层文档确实被改动过（例如拖出去又拖回原位）：
            #    视为“未改变”，不占撤销步并恢复进入前的脏状态；
            # 2. 底层文档从未被改动（调用方只是调用了 touch_live_edit 声明变化）：
            #    尊重调用方的声明，照常记一步（保持 touch_live_edit 的语义）。
            try:
                doc_touched = bool(self.doc.is_dirty)
            except Exception:  # noqa: BLE001 - 取不到底层状态时按“改动过”处理
                doc_touched = True
            if doc_touched:
                self._dirty = dirty_before
                self._save_marker = marker_before
                return False
        # 与 edit() 成功路径一致：干净状态若已落到被清空的重做分支上则不可达
        if self._save_marker > depth_before:
            self._save_marker = -1
        self._push_undo(snapshot)
        self._redo_stack.clear()
        self._dirty = True
        self._revision += 1
        return True

    def cancel_live_edit(self) -> bool:
        """取消实时编辑：恢复进入时的快照，不产生任何撤销记录。

        Returns:
            是否执行了恢复（未处于实时编辑时返回 False）。
        """
        snapshot = self._live_snapshot
        if snapshot is None:
            return False
        dirty_before = self._live_dirty_before
        marker_before = self._live_marker_before
        self._live_snapshot = None
        self._live_fingerprint = None
        self._live_changed = False
        self._restore_bytes(snapshot)
        self._dirty = dirty_before
        self._save_marker = marker_before
        return True

    # ------------------------------------------------------------------
    # 页面管理
    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_indices(indices: Sequence[int], page_count: int) -> list[int]:
        """去重排序并校验页面序号。"""
        result = sorted({int(i) for i in indices})
        for i in result:
            if i < 0 or i >= page_count:
                raise PdfPageRangeError(f"页码越界：{i + 1}（共 {page_count} 页）")
        return result

    def rotate_pages(self, indices: Sequence[int], degrees: int) -> None:
        """旋转若干页（``degrees`` 为 90 的整数倍，可正可负）。"""
        with self.edit() as doc:
            targets = self._normalize_indices(indices, doc.page_count)
            if not targets:
                raise PdfPageRangeError("请先选择要旋转的页面")
            step = int(degrees)
            for i in targets:
                page = doc[i]
                page.set_rotation((page.rotation + step) % 360)

    def delete_pages(self, indices: Sequence[int]) -> None:
        """删除若干页；不允许把文档删到 0 页。"""
        with self.edit() as doc:
            targets = self._normalize_indices(indices, doc.page_count)
            if not targets:
                raise PdfPageRangeError("请先选择要删除的页面")
            if len(targets) >= doc.page_count:
                raise PdfPageRangeError("不能删除全部页面，文档至少需要保留 1 页")
            doc.delete_pages(targets)

    def move_pages(self, indices: Sequence[int], delta: int) -> list[int]:
        """把选中页整体上移（delta=-1）或下移（delta=+1），保持相对顺序。

        零位移（``delta == 0``）或被边界挡住的移动属于空操作：不会进入
        ``edit()``，因此不标记已修改、不压入撤销栈、不清空重做栈、不改 ``revision``。

        Args:
            indices: 0 基页面序号集合。
            delta: 负数上移，正数下移；0 表示不移动。

        Returns:
            移动完成后被选中的各页对应的新序号（升序）。若被边界挡住未能移动，
            返回与输入相同的序号（调用方据此判断是否真的发生了位移）。
        """
        doc = self.doc  # 未打开文档时仍然抛出 PdfError
        count = doc.page_count
        targets = self._normalize_indices(indices, count)
        if not targets:
            raise PdfPageRangeError("请先选择要移动的页面")
        step = -1 if int(delta) < 0 else (1 if int(delta) > 0 else 0)
        if step == 0:
            return targets
        target_set = set(targets)
        order = list(range(count))
        if step < 0:
            for pos in targets:
                if pos == 0:
                    continue
                prev_token = order[pos - 1]
                if prev_token in target_set:
                    continue
                order[pos - 1], order[pos] = order[pos], order[pos - 1]
        else:
            for pos in sorted(targets, reverse=True):
                if pos == count - 1:
                    continue
                next_token = order[pos + 1]
                if next_token in target_set:
                    continue
                order[pos], order[pos + 1] = order[pos + 1], order[pos]
        if order == list(range(count)):
            # 被边界挡住：没有任何页面位移，直接返回原位置，不进入 edit()（不改任何状态）
            return targets
        with self.edit() as edited:
            edited.select(order)
        new_position = {old: new for new, old in enumerate(order)}
        return [new_position[old] for old in targets]

    def reorder_pages(self, order: Sequence[int]) -> None:
        """按给定的旧序号顺序重排全部页面（必须为 0..n-1 的排列）。"""
        with self.edit() as doc:
            count = doc.page_count
            candidate = [int(i) for i in order]
            if sorted(candidate) != list(range(count)):
                raise PdfPageRangeError("页面顺序不合法")
            doc.select(candidate)

    def duplicate_pages(self, indices: Sequence[int]) -> list[int]:
        """复制选中页（副本紧跟原页之后），返回新文档中所有页面的旧序号映射。

        副本通过临时文档 + ``insert_pdf`` 深拷贝得到：副本拥有独立的页对象、
        内容流、批注与链接（原件与副本互不影响），同时保留原页的内容、批注、
        页内旋转、页面尺寸与链接。复制后还会重新分配副本上的对象身份
        （内容流标记 id 与批注 ``/NM``），让两页上的可移动对象彼此独立。

        Returns:
            插入副本后每个位置对应的“原页序号”列表。
        """
        with self.edit() as doc:
            count = doc.page_count
            targets = set(self._normalize_indices(indices, count))
            if not targets:
                raise PdfPageRangeError("请先选择要复制的页面")
            order: list[int] = []
            for i in range(count):
                order.append(i)
                if i in targets:
                    order.append(i)
            # 从后往前复制：插入点位于源页之后，不会影响前面待复制页的序号
            for index in sorted(targets, reverse=True):
                self._copy_page_independent(doc, index, index + 1)
            return order

    @staticmethod
    def _copy_page_independent(doc: pymupdf.Document, source_index: int, at: int) -> None:
        """把 ``doc`` 的第 ``source_index`` 页深拷贝为 ``at`` 位置上的独立新页。

        用临时单页文档 + ``insert_pdf`` 完成深拷贝（保留内容流结构、批注、
        链接、页内旋转与页面尺寸），再给副本页上的本软件对象重新分配身份。

        Args:
            doc: 目标文档。
            source_index: 源页序号（0 基）。
            at: 副本插入位置（0 基，插到该位置之前）。
        """
        temp = pymupdf.open()
        try:
            temp.insert_pdf(doc, from_page=int(source_index), to_page=int(source_index))
            if temp.page_count <= 0:
                raise PdfError("复制页面失败：未能读取源页内容")
            doc.insert_pdf(temp, from_page=0, to_page=0, start_at=int(at))
        finally:
            temp.close()
        # 延迟导入，避免模块级循环依赖
        from . import annotations as _annotations
        from . import overlays as _overlays
        _overlays.reassign_marker_ids(doc, int(at))
        _annotations.reassign_unique_names(doc, doc[int(at)])

    def append_pdf(self, path: str, start_at: int | None = None) -> int:
        """把另一个 PDF 文件的所有页插入到指定位置（默认追加到末尾）。

        Args:
            path: 要插入的 PDF 路径。
            start_at: 插入位置（0 基，含义为“插到该位置之前”），默认末尾。

        Returns:
            新增的页数。
        """
        if not path or not os.path.exists(path):
            raise PdfOpenError(f"文件不存在：\n{path}")
        with self.edit() as doc:
            try:
                src = pymupdf.open(path)
            except Exception as exc:  # noqa: BLE001
                raise PdfOpenError(f"无法打开要插入的 PDF：\n{path}\n\n详细信息：{exc}") from exc
            try:
                if src.needs_pass and not src.authenticate(""):
                    raise PdfOpenError(f"该文件已加密，无法直接插入：\n{path}")
                added = src.page_count
                if added <= 0:
                    raise PdfOpenError(f"该 PDF 不包含任何页面：\n{path}")
                position = doc.page_count if start_at is None else max(0, min(int(start_at), doc.page_count))
                doc.insert_pdf(src, start_at=position)
            finally:
                src.close()
            return added

    def insert_documents(self, paths: Sequence[str], start_at: int | None = None) -> int:
        """按顺序把多个 PDF 依次插入（用于“合并”对话框）。"""
        total = 0
        position = start_at
        for p in paths:
            added = self.append_pdf(p, position)
            total += added
            if position is not None:
                position += added
        return total

    # ------------------------------------------------------------------
    # 保存
    # ------------------------------------------------------------------
    def save(self, target_path: str | None = None) -> str:
        """原子保存文档。

        流程：写入同目录临时文件 → ``os.replace`` 覆盖目标文件，
        中途失败不会损坏原文件。保存时保留原有加密状态。

        说明：``open()`` 已把文档读入内存（不持有磁盘文件句柄），因此
        “打开文件 → 编辑 → Ctrl+S 覆盖原文件”在 Windows 上也能成功；
        保存后内存文档依旧可用，可继续编辑、撤销与再次保存。

        Args:
            target_path: 目标路径；为 None 时写回当前路径（未命名文档会报错）。

        Returns:
            实际写入的绝对路径。
        """
        doc = self.doc
        target = target_path or self._path
        if not target:
            raise PdfError("请先另存为，指定保存路径")
        target = os.path.abspath(target)
        if not target.lower().endswith(".pdf"):
            target += ".pdf"
        folder = os.path.dirname(target)
        tmp_name = ""  # mkstemp 成功后才会有临时文件需要清理
        try:
            if folder:
                os.makedirs(folder, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".pdfsave_", suffix=".tmp", dir=folder)
            os.close(fd)
            # 正式保存使用强回收（garbage=3）尽量减小体积；这只作用于写出到
            # 临时文件的副本，不会改变内存文档的对象编号，不影响批注 xref / ICC 引用
            doc.save(tmp_name, garbage=3, deflate=True, encryption=pymupdf.PDF_ENCRYPT_KEEP)
            os.replace(tmp_name, target)
        except Exception as exc:  # noqa: BLE001 - 目录创建 / 建临时文件 / 写文件 / 替换失败统一转 PdfError
            if tmp_name:
                with contextlib.suppress(OSError):
                    os.remove(tmp_name)
            raise PdfError(f"保存失败：{exc}\n\n目标路径：{target}") from exc

        self._path = target
        self._dirty = False
        self._save_marker = len(self._undo_stack)  # 当前状态为新的“干净状态”
        return target

    # ------------------------------------------------------------------
    # 文档属性
    # ------------------------------------------------------------------
    def info(self) -> DocInfo:
        """收集文档属性信息。"""
        doc = self.doc
        meta = doc.metadata or {}
        size = 0
        if self._path and os.path.exists(self._path):
            size = os.path.getsize(self._path)
        first_size = (0.0, 0.0)
        if doc.page_count > 0:
            rect = doc[0].rect
            first_size = (float(rect.width), float(rect.height))
        return DocInfo(
            path=self._path,
            page_count=doc.page_count,
            file_size=size,
            is_encrypted=self._encrypted,
            title=str(meta.get("title") or ""),
            author=str(meta.get("author") or ""),
            subject=str(meta.get("subject") or ""),
            keywords=str(meta.get("keywords") or ""),
            creator=str(meta.get("creator") or ""),
            producer=str(meta.get("producer") or ""),
            pdf_version=str(meta.get("format") or ""),
            first_page_size=first_size,
        )

    def page_label(self, index: int) -> str:
        """返回形如 ``第 3 页 / 共 10 页`` 的文本。"""
        return f"第 {index + 1} 页 / 共 {self.page_count} 页"
