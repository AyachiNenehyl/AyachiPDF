"""第 5 轮**最终回归确认**（QA 侧，第二轮；只新增文件，不改源码 / 不改工程师用例）。

覆盖 team-lead 指定的回归风险点：

1. ``text_edit.replay_text_lines`` 无损重放路径的健壮性：
   - 旋转 0/90/180/270 的单行 Identity-H 页面（真重放）：原地转换与拖动后逐像素一致；
   - 内置 / 未嵌入字体（china-s、helv）：走“复用原字体资源”回退，像素一致；
   - 多个同名不同资源（本软件自己多次 ``add_text_box`` 产生的常见页面）：重放按设计
     放弃，回退到新嵌入字体重写，仍然逐像素一致；
   - ``CropBox`` 被裁剪 / 偏移的页面：重放整体放弃（返回 None），回退路径不丢字、
     不错位、可继续拖动与保存重开；
   - ``_trace_style_supported`` 的拒绝条件（半透明 / 非水平 / 描边 / 非 RGB / 竖排）
     逐项校验；半透明原有文字的文件完整性（无丢字 / 无重复）单独验证，
     “透明度丢失”记为 xfail（已知限制，见报告）。
2. ``redact_text_lines`` / ``_line_redact_rects`` 在相邻 / 紧贴 / 重叠行上的行为：
   - 相邻（bbox 不相交、贴边）与紧贴（重叠 ≤ 1pt）行：单行删除 / 单行移动不影响旁行；
   - 整页批量删除：多行同时删除互不干扰；
   - 行框真正重叠（> 1pt）时单行操作会连带旁行：以 xfail 记录（既有局限，见报告）。
3. 拖动后保存（``Doc.save`` 内部 garbage=3）重开：标记完整、重放流可读、位置像素一致、
   可继续拖动、撤销 / 重做的字节与像素语义。
4. ``pdfres.protect_marked_streams`` 三个失败点（摘流 / 挂回 / 恢复资源）抛
   ``RuntimeError`` 后：``document.edit()`` 真的回滚（字节、撤销栈、脏标记、overlay
   对象与原有文字都原样）；GUI 拖动起步时 adopt 抛错同样回滚（选区 / 脏 / 撤销栈干净），
   且随后仍可正常拖动。
5. R3 阈值：0.3pt 位移算作移动，0.2pt 以内算“拖回原位”。
6. 性能：整页 28 行原有文字批量转换 + 连续 move 的耗时；GUI 框选 28 行后一次拖动。
"""

from __future__ import annotations

import hashlib
import math
import os
import shutil
import time
from types import SimpleNamespace

import pymupdf
import pytest
from PySide6.QtCore import Qt

from helpers import SAMPLE_ZH, STAMP_PNG
from pdf_editor.core import annotations, overlays, pdfres, text_edit
from pdf_editor.core.document import PdfDocument

# 复用第 3 轮 QA 已验证过的真实鼠标 / 键盘工具（同样只在 workdir 内操作）
from test_round3_qa import (  # noqa: E402
    canvas_point,
    click_canvas,
    drag_canvas,
    select_tool,
    settle,
)

DPI = 144
SCALE = DPI / 72.0


# ======================================================================
# 辅助：整页 pixmap + 按矩形裁区域（旋转页上 ``get_pixmap(clip=...)`` 语义易踩坑，
# 这里统一用“整页渲染 + 自行切像素”，显示坐标 → 像素坐标只做线性缩放）
# ======================================================================
class Shot:
    """整页渲染结果，可反复裁出任意显示坐标区域做像素比对。"""

    def __init__(self, page: pymupdf.Page, dpi: int = DPI):
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        self.width = int(pix.width)
        self.height = int(pix.height)
        self.n = int(pix.n)
        self.samples = bytes(pix.samples)
        self.scale = dpi / 72.0

    def region(self, rect) -> tuple[int, int, bytes]:
        x0 = max(0, min(self.width, int(round(rect[0] * self.scale))))
        y0 = max(0, min(self.height, int(round(rect[1] * self.scale))))
        x1 = max(0, min(self.width, int(round(rect[2] * self.scale))))
        y1 = max(0, min(self.height, int(round(rect[3] * self.scale))))
        w = max(0, x1 - x0)
        h = max(0, y1 - y0)
        if w <= 0 or h <= 0:
            return 0, 0, b""
        out = bytearray(w * h * self.n)
        row = w * self.n
        for y in range(h):
            start = ((y0 + y) * self.width + x0) * self.n
            out[y * row:(y + 1) * row] = self.samples[start:start + row]
        return w, h, bytes(out)


def mad(a: bytes, b: bytes) -> float:
    """两段等长像素样本的平均绝对差（0~255）。"""
    n = min(len(a), len(b))
    if n <= 0:
        return 0.0
    return sum(abs(a[i] - b[i]) for i in range(n)) / n


def ink_count(samples: bytes, threshold: int = 190) -> int:
    """非白像素数（RGB 三通道任一低于阈值即算有墨）。"""
    count = 0
    for i in range(0, len(samples) - 2, 3):
        if samples[i] < threshold or samples[i + 1] < threshold or samples[i + 2] < threshold:
            count += 1
    return count


def page_md5(page: pymupdf.Page, dpi: int = 72) -> str:
    pix = page.get_pixmap(dpi=dpi, alpha=False)
    return hashlib.md5(bytes(pix.samples)).hexdigest()


def copy_file(workdir: str, name: str, source: str = SAMPLE_ZH) -> str:
    target = os.path.join(workdir, name)
    shutil.copyfile(source, target)
    return target


def int_clip(rect, pad: int = 2) -> pymupdf.Rect:
    """把浮点显示矩形扩成整数边界（保证像素区域尺寸不随位移抖动）。"""
    return pymupdf.Rect(
        math.floor(float(rect[0]) - pad), math.floor(float(rect[1]) - pad),
        math.ceil(float(rect[2]) + pad), math.ceil(float(rect[3]) + pad),
    )


def find_blank_shift(shot: Shot, clip: pymupdf.Rect, page_rect,
                     candidates) -> tuple[float, float] | None:
    """在候选位移中找一个“目标区域整块空白且在页面内”的位移。"""
    for dx, dy in candidates:
        dest = pymupdf.Rect(clip.x0 + dx, clip.y0 + dy, clip.x1 + dx, clip.y1 + dy)
        if dest.x0 < 0 or dest.y0 < 0 or dest.x1 > page_rect.width or dest.y1 > page_rect.height:
            continue
        w, h, samples = shot.region(dest)
        if w <= 0 or h <= 0:
            continue
        if ink_count(samples) == 0:
            return float(dx), float(dy)
    return None


def shift(rect: pymupdf.Rect, dx: float, dy: float) -> pymupdf.Rect:
    return pymupdf.Rect(rect.x0 + dx, rect.y0 + dy, rect.x1 + dx, rect.y1 + dy)


# ======================================================================
# 夹具构造
# ======================================================================
def make_one_line_doc(workdir: str, name: str = "one_line.pdf") -> str:
    """由样例裁出“只剩一行 Identity-H 文字”的干净页面（用于真重放路径的旋转测试）。

    样例页字体为 ``VERFUN+Microsoft YaHei Regular``（Type0 / Identity-H，资源名
    ``samp``）—— 页面上仅此一个字体资源，满足 ``replay_text_lines`` 的可重放条件。
    """
    src = copy_file(workdir, "one_src.pdf")
    d = pymupdf.open(src)
    for index in range(len(d) - 1, 0, -1):
        d.delete_page(index)
    page = d[0]
    lines = text_edit.extract_text_lines(page, 0)
    keep = [ln for ln in lines if ln.text.strip().startswith("第 1 章")][0]
    rest = [ln for ln in lines if ln is not keep]
    assert text_edit.redact_text_lines(page, rest, lines), "测试基准：清理其余文字行失败"
    out = os.path.join(workdir, name)
    d.save(out, garbage=3, deflate=True)
    d.close()
    return out


def make_added_boxes(workdir: str, name: str, spacing: float,
                     fontsize: float = 12.0, color=(0.0, 0.0, 0.0)) -> str:
    """用本软件自己的 ``add_text_box`` 写 3 行文字（字体资源各不相同、basefont 同名）。

    v2.0.0 起相邻行会按自然段合并；这里给每行加 ``1.`` / ``2.`` / ``3.`` 编号前缀，
    使三行虽紧贴（行距 9~13pt）仍各自独立成段，用于验证“只操作其中一段不误伤邻段”。
    """
    path = os.path.join(workdir, name)
    doc = pymupdf.open()
    page = doc.new_page(width=420, height=595)
    base_y = 100.0
    for index, text in enumerate(("紧贴行第一行AAAA", "紧贴行第二行BBBB", "隔开第三行CCCC")):
        top = base_y + index * spacing - fontsize
        ok = annotations.add_text_box(
            page, pymupdf.Rect(60, top, 380, top + fontsize * 1.35), f"{index + 1}.{text}",
            font_label="微软雅黑", fontsize=fontsize, color=color,
        )
        assert ok, "测试基准：add_text_box 写入失败"
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def make_builtin_doc(workdir: str, name: str = "builtin.pdf") -> str:
    """内置字体（china-s / helv）的原有文字 + 矢量图形。"""
    path = os.path.join(workdir, name)
    doc = pymupdf.open()
    page = doc.new_page(width=420, height=595)
    page.insert_text((60, 80), "内置中文字体行ABC", fontname="china-s", fontsize=16, color=(0, 0, 0))
    page.insert_text((60, 130), "Helvetica line 123", fontname="helv", fontsize=14, color=(0.8, 0, 0))
    page.draw_rect(pymupdf.Rect(300, 520, 400, 560), color=(0.1, 0.4, 0.8), width=1.5)
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def make_semitransparent_doc(workdir: str, name: str = "alpha.pdf") -> str:
    """半透明（opacity<1）原有文字：按设计不可重放，必须走回退且不丢字。"""
    path = os.path.join(workdir, name)
    doc = pymupdf.open()
    page = doc.new_page(width=420, height=595)
    page.insert_text((60, 80), "半透明原有文字XY", fontname="china-s", fontsize=16,
                     color=(0, 0, 0), fill_opacity=0.45)
    page.insert_text((60, 130), "普通原有文字ZZ", fontname="china-s", fontsize=14, color=(0, 0, 0))
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def add_marked_overlay(doc: pymupdf.Document, text: str = "新建 overlay 文字") -> str:
    """在 pymupdf 文档第 1 页写一段带 ``% AYAPDF-OBJ`` 标记的 overlay 文字流。"""
    page = doc[0]
    before = overlays.content_xrefs(page)
    rect = pymupdf.Rect(300, 640, 520, 700)
    assert annotations.add_text_box(page, rect, text, font_label="微软雅黑", fontsize=14)
    oid = overlays.tag_new_overlay(
        page, before, kind=overlays.OVERLAY_TEXT, rect_base=rect,
        label="文字：新建", text=text, font_label="微软雅黑", fontsize=14.0,
        color="#000000", bold=False, italic=False, opacity=1.0,
    )
    assert oid, "测试基准：overlay 标记写入失败"
    return oid


def source_texts(doc: PdfDocument, page_index: int = 0) -> list:
    return [o for o in overlays.list_source_objects(doc.doc, page_index)
            if o.source == overlays.SOURCE_TEXT]


def overlay_movables(doc: PdfDocument, page_index: int = 0) -> list:
    return [o for o in overlays.list_movable_objects(doc.doc, page_index)
            if o.source == overlays.SOURCE_OVERLAY]


# ======================================================================
# 1. replay_text_lines：旋转 0/90/180/270 的真重放路径
# ======================================================================
class TestReplayRoundTwo:
    @pytest.mark.parametrize("rotation", (0, 90, 180, 270))
    def test_replay_move_is_pixel_exact_under_rotation(self, workdir, rotation):
        """Identity-H 单行页面：旋转后原地转换与拖动都必须逐像素一致，保存重开亦然。"""
        base = make_one_line_doc(workdir, f"rot_base_{rotation}.pdf")
        path = copy_file(workdir, f"rot_{rotation}.pdf", base)
        doc = PdfDocument()
        doc.open(path)
        try:
            if rotation:
                doc.rotate_pages([0], rotation)
            page = doc.page(0)
            lines = text_edit.extract_text_lines(page, 0)
            strokes = text_edit.replay_text_lines(page, lines)
            assert len(lines) == 1 and strokes[0] is not None, (
                f"rotation={rotation}：示例字体本应可无损重放，实际 {strokes}"
            )
            assert strokes[0].resources == ("samp",)

            targets = source_texts(doc)
            assert len(targets) == 1
            target = targets[0]
            clip = int_clip(target.rect)
            before_shot = Shot(page)
            _w, _h, before = before_shot.region(clip)
            before_ink = ink_count(before)
            assert before_ink > 100, "测试基准：旋转后目标文字没渲染出来"

            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, [target])
            assert len(mapping) == 1
            new_obj = list(mapping.values())[0]
            for old_v, new_v in zip(target.rect, new_obj.rect):
                assert abs(float(old_v) - float(new_v)) <= 0.5, \
                    f"rotation={rotation}：原地转换后包围盒偏移 {target.rect} -> {new_obj.rect}"
            _w2, _h2, after_adopt = Shot(doc.page(0)).region(clip)
            assert (_w2, _h2) == (_w, _h)
            assert mad(before, after_adopt) <= 0.05, \
                f"rotation={rotation}：原地重放改变了渲染（mad={mad(before, after_adopt):.3f}）"

            dest = find_blank_shift(
                before_shot, clip, doc.page(0).rect,
                ((0, 150), (0, -150), (0, 200), (0, -200), (150, 0), (-150, 0)),
            )
            assert dest is not None, f"rotation={rotation}：找不到空白目标区（测试基准问题）"
            dx, dy = dest
            with doc.edit() as edited:
                assert overlays.move_objects(edited, [new_obj], dx, dy) == 1
            after_shot = Shot(doc.page(0))
            old_ink = ink_count(after_shot.region(clip)[2])
            assert old_ink == 0, f"rotation={rotation}：原位置残留 {old_ink} 个墨迹像素"
            _w3, _h3, moved = after_shot.region(shift(clip, dx, dy))
            assert (_w3, _h3) == (_w, _h)
            assert ink_count(moved) == before_ink, \
                f"rotation={rotation}：新位置墨迹量变化 {before_ink} -> {ink_count(moved)}"
            assert mad(before, moved) <= 0.05, \
                f"rotation={rotation}：新位置渲染与原文不一致（mad={mad(before, moved):.3f}）"
            extracted = "".join(doc.page(0).get_text().split())
            assert extracted.count("第1章") == 1, f"rotation={rotation}：提取文本异常 {extracted!r}"

            out = os.path.join(workdir, f"saved_rot_{rotation}.pdf")
            doc.save(out)
            doc.close()

            reopened = PdfDocument()
            reopened.open(out)
            try:
                page2 = reopened.page(0)
                reread = Shot(page2).region(shift(clip, dx, dy))
                assert reread[:2] == (_w, _h)
                assert mad(before, reread[2]) <= 0.05, \
                    f"rotation={rotation}：保存(garbage=3)重开后渲染改变（mad={mad(before, reread[2]):.3f}）"
                movables = overlay_movables(reopened)
                assert len(movables) == 1 and movables[0].kind == overlays.OVERLAY_TEXT
                assert "".join(page2.get_text().split()).count("第1章") == 1
                # 重开后仍可继续拖动
                with reopened.edit() as edited2:
                    assert overlays.move_objects(edited2, movables, -dx * 0.5, -dy * 0.5) == 1
            finally:
                reopened.close()
        finally:
            doc.close()

    def test_replay_offsets_only_shift_text_matrices(self, workdir):
        """重放流不含绝对状态：``offsets`` 只平移逐字 ``Tm``，且不携带对象标记。"""
        path = make_one_line_doc(workdir, "offset_base.pdf")
        d = pymupdf.open(path)
        try:
            page = d[0]
            lines = text_edit.extract_text_lines(page, 0)
            base = text_edit.replay_text_lines(page, lines, [(0.0, 0.0)])[0]
            moved = text_edit.replay_text_lines(page, lines, [(25.0, 40.0)])[0]
            assert base is not None and moved is not None
            assert base.data.startswith(b"q\nBT\n") and base.data.endswith(b"ET\nQ\n")
            assert overlays.MARKER_PREFIX not in base.data, "重放流不应自带 overlay 标记"

            def tm_pairs(data: bytes) -> list[tuple[float, float]]:
                tokens = data.decode("ascii").split()
                pairs: list[tuple[float, float]] = []
                for index, token in enumerate(tokens):
                    if token == "Tm":
                        pairs.append((float(tokens[index - 2]), float(tokens[index - 1])))
                return pairs

            base_pairs = tm_pairs(base.data)
            moved_pairs = tm_pairs(moved.data)
            assert base_pairs and len(base_pairs) == len(moved_pairs)
            for (tx0, ty0), (tx1, ty1) in zip(base_pairs, moved_pairs):
                assert abs((tx1 - tx0) - 25.0) <= 0.01, "Tx 偏移不精确"
                assert abs((ty1 - ty0) + 40.0) <= 0.01, "Ty 偏移符号 / 数值不对（应向上为负 ty 变化）"
        finally:
            d.close()

    def test_builtin_fonts_reuse_resource_and_stay_pixel_exact(self, workdir):
        """china-s / helv（内置字体，扩展名 n/a）：回退为“复用原资源名”，像素一致。"""
        path = make_builtin_doc(workdir)
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            lines = text_edit.extract_text_lines(page, 0)
            assert text_edit.replay_text_lines(page, lines) == [None, None], \
                "测试基准：内置字体本应不可重放（无字体文件可复用）"
            targets = source_texts(doc)
            assert len(targets) == 2
            clips = [int_clip(o.rect) for o in targets]
            shot0 = Shot(page)
            before = [shot0.region(c) for c in clips]
            assert all(ink_count(b[2]) > 100 for b in before)

            # 两个对象分属不同字体：分别验证原地转换
            for target, clip, ref in zip(targets, clips, before):
                with doc.edit() as edited:
                    mapping = overlays.adopt_source_objects(edited, [target])
                assert len(mapping) == 1
                _w, _h, after = Shot(doc.page(0)).region(clip)
                assert mad(ref[2], after) <= 0.05, \
                    f"{target.text!r} 原地转换后渲染改变（mad={mad(ref[2], after):.3f}）"

            movables = overlay_movables(doc)
            assert len(movables) == 2
            with doc.edit() as edited:
                assert overlays.move_objects(edited, movables, 0.0, 300.0) == 2
            shot1 = Shot(doc.page(0))
            for clip, ref in zip(clips, before):
                assert ink_count(shot1.region(clip)[2]) == 0, "原位置没清空"
                _w, _h, after = shot1.region(shift(clip, 0, 300))
                assert mad(ref[2], after) <= 0.05, \
                    f"拖动后渲染改变（mad={mad(ref[2], after):.3f}）"
            text = "".join(doc.page(0).get_text().split())
            assert text.count("内置中文字体行ABC") == 1
            assert text.count("Helveticaline123") == 1
        finally:
            doc.close()

    def test_multiple_same_basefont_resources_fallback_is_exact(self, workdir):
        """本软件多次 add_text_box 的同名不同资源页面：重放整体放弃，回退仍逐像素一致。"""
        path = make_added_boxes(workdir, "multi_res.pdf", spacing=12.5)
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            lines = text_edit.extract_text_lines(page, 0)
            assert len(lines) == 3
            assert all(s is None for s in text_edit.replay_text_lines(page, lines)), \
                "同名多个字体资源时重放必须放弃（否则可能引用到不完整的子集）"
            targets = source_texts(doc)
            assert len(targets) == 3
            clips = [int_clip(o.rect) for o in targets]
            shot0 = Shot(page)
            before = [shot0.region(c) for c in clips]
            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, targets)
            assert len(mapping) == 3
            shot1 = Shot(doc.page(0))
            for target, clip, ref in zip(targets, clips, before):
                _w, _h, after = shot1.region(clip)
                assert mad(ref[2], after) <= 0.05, \
                    f"{target.text!r} 回退重写后渲染改变（mad={mad(ref[2], after):.3f}）"
            assert len(overlay_movables(doc)) == 3
        finally:
            doc.close()

    def test_cropbox_page_replay_disabled_but_adopt_and_move_keep_content(self, workdir):
        """CropBox 偏移（裁剪过的页面）：重放按设计整体返回 None，回退路径不丢字不错位。"""
        src = copy_file(workdir, "crop_src.pdf")
        d = pymupdf.open(src)
        try:
            d[0].set_cropbox(pymupdf.Rect(30, 60, 560, 780))
            path = os.path.join(workdir, "crop.pdf")
            d.save(path, garbage=3, deflate=True)
        finally:
            d.close()

        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            lines = text_edit.extract_text_lines(page, 0)
            assert lines and all(s is None for s in text_edit.replay_text_lines(page, lines)), \
                "CropBox 非整页时重放必须整体放弃"
            targets = [o for o in source_texts(doc) if o.text.strip() in ("第 1 章\u3000示例文档", "本文件由 PDF")]
            assert len(targets) == 2
            clips = [int_clip(o.rect) for o in targets]
            rects = [(float(o.rect[0]), float(o.rect[1]), float(o.rect[2]), float(o.rect[3]))
                     for o in targets]
            shot0 = Shot(page)
            before = [shot0.region(c) for c in clips]

            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, targets)
            assert len(mapping) == 2, "回退路径应把两个对象都转成 overlay"
            for new_obj, rect in zip(mapping.values(), rects):
                for old_v, new_v in zip(rect, new_obj.rect):
                    assert abs(float(old_v) - float(new_v)) <= 1.0, "回退后位置发生了偏移"
            shot1 = Shot(doc.page(0))
            for clip, ref, target in zip(clips, before, targets):
                if ink_count(ref[2]) < 100:
                    continue
                _w, _h, after = shot1.region(clip)
                # 回退可能换用等价系统字体：以墨迹量为主判据（允许少量字形差异）
                ratio = ink_count(after) / max(1, ink_count(ref[2]))
                assert 0.6 <= ratio <= 1.6, f"{target.text!r} 回退后墨迹量异常：{ratio:.2f}"

            movables = overlay_movables(doc)
            assert len(movables) == 2
            with doc.edit() as edited:
                assert overlays.move_objects(edited, movables, 0.0, 30.0) == 2
            text = "".join(doc.page(0).get_text().split())
            assert text.count("第1章示例文档") == 1
            assert text.count("本文件由PDF") == 1

            out = os.path.join(workdir, "crop_saved.pdf")
            doc.save(out)
            doc.close()
            reopened = PdfDocument()
            reopened.open(out)
            try:
                text2 = "".join(reopened.page(0).get_text().split())
                assert text2.count("第1章示例文档") == 1
                assert len(overlay_movables(reopened)) == 2
            finally:
                reopened.close()
        finally:
            doc.close()

    def test_trace_style_gate_rejects_non_replayable_styles(self):
        """``_trace_style_supported`` 的每个拒绝条件（决定是否进入重放路径）。"""
        good = {"dir": (1.0, 0.0), "wmode": 0, "type": 0, "opacity": 1.0, "colorspace": 3}
        assert text_edit._trace_style_supported(dict(good)) is True
        bad_cases = {
            "半透明": {**good, "opacity": 0.45},
            "竖排(wmode=1)": {**good, "wmode": 1},
            "描边/不可见(type!=0)": {**good, "type": 1},
            "非 RGB(colorspace=1)": {**good, "colorspace": 1},
            "旋转文字(dir=(0,1))": {**good, "dir": (0.0, 1.0)},
            "斜向文字": {**good, "dir": (0.707, 0.707)},
            "缺少 dir": {k: v for k, v in good.items() if k != "dir"},
        }
        for label, span in bad_cases.items():
            assert text_edit._trace_style_supported(span) is False, f"{label} 应被重放拒绝"

    def test_semitransparent_original_text_fallback_keeps_text(self, workdir):
        """半透明原有文字：回退路径必须保住文字与位置（外观差异见 xfail 用例）。"""
        path = make_semitransparent_doc(workdir)
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            lines = text_edit.extract_text_lines(page, 0)
            strokes = text_edit.replay_text_lines(page, lines)
            assert strokes[0] is None, "半透明片段必须被重放拒绝"
            targets = source_texts(doc)
            target = [o for o in targets if "半透明" in o.text][0]
            rect = pymupdf.Rect(target.rect)
            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, [target])
            assert len(mapping) == 1
            new_obj = list(mapping.values())[0]
            for old_v, new_v in zip(rect, new_obj.rect):
                assert abs(float(old_v) - float(new_v)) <= 1.5, "回退后位置偏移"
            text = "".join(doc.page(0).get_text().split())
            assert text.count("半透明原有文字XY") == 1, "回退后文字丢失或重复"
            assert text.count("普通原有文字ZZ") == 1
            with doc.edit() as edited:
                assert overlays.move_objects(edited, [new_obj], 0.0, 200.0) == 1
            text2 = "".join(doc.page(0).get_text().split())
            assert text2.count("半透明原有文字XY") == 1
            assert ink_count(Shot(doc.page(0)).region(int_clip(rect))[2]) == 0, "原位置没清空"
        finally:
            doc.close()

    @pytest.mark.xfail(reason="已知限制：半透明原文字走回退路径后不透明度丢失（变深），"
                              "见 text_edit._trace_style_supported / _draw_text", strict=False)
    def test_semitransparent_original_text_keeps_opacity(self, workdir):
        path = make_semitransparent_doc(workdir)
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            target = [o for o in source_texts(doc) if "半透明" in o.text][0]
            clip = int_clip(target.rect)
            before = Shot(page).region(clip)
            with doc.edit() as edited:
                overlays.adopt_source_objects(edited, [target])
            after = Shot(doc.page(0)).region(clip)
            assert mad(before[2], after[2]) <= 3.0, \
                f"半透明文字转换后外观明显改变（mad={mad(before[2], after[2]):.2f}）"
        finally:
            doc.close()


# ======================================================================
# 2. 批量 redaction 的相邻 / 紧贴 / 重叠行行为
# ======================================================================
class TestRedactAdjacentLines:
    @pytest.mark.parametrize("spacing", (13.0, 12.5, 12.0))
    def test_single_delete_keeps_neighbour_lines(self, workdir, spacing):
        """相邻 / 紧贴行（bbox 不相交或重叠 ≤1pt）：删中间一行不误删上下行。"""
        path = make_added_boxes(workdir, f"adj_{spacing}.pdf", spacing=spacing)
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            lines = text_edit.extract_text_lines(page, 0)
            assert len(lines) == 3
            assert text_edit._line_redact_rects(lines[0], lines), "redaction 矩形为空"
            # 隔离判断不变量：与其它行 bbox 都不相交时为 1 个整行矩形，否则逐字符矩形
            for line in lines:
                box = pymupdf.Rect(*[float(v) for v in line.bbox[:4]]).normalize()
                isolated = not any(
                    box.intersects(pymupdf.Rect(*[float(v) for v in other.bbox[:4]]).normalize())
                    for other in lines if other is not line
                )
                rects = text_edit._line_redact_rects(line, lines)
                if isolated:
                    assert len(rects) == 1 and rects[0] == box, "隔离行应只用 1 个整行矩形"
                else:
                    assert len(rects) == len(text_edit._line_chars(line)), "重叠行应退回逐字符矩形"

            shot0 = Shot(page)
            neighbours = {ln.text: int_clip(ln.bbox) for ln in lines
                          if "紧贴行第二行" not in ln.text}
            ink_before = {t: ink_count(shot0.region(c)[2]) for t, c in neighbours.items()}

            middle = [o for o in source_texts(doc) if "紧贴行第二行" in o.text][0]
            with doc.edit() as edited:
                assert overlays.delete_objects(edited, [middle]) == 1
            page = doc.page(0)
            text = "".join(page.get_text().split())
            assert "紧贴行第二行BBBB" not in text, "目标行没删掉"
            assert "紧贴行第一行AAAA" in text, "误删了上一行"
            assert "隔开第三行CCCC" in text, "误删了下一行"
            ink_after = {t: ink_count(Shot(page).region(c)[2]) for t, c in neighbours.items()}
            for key, before_count in ink_before.items():
                assert ink_after[key] >= before_count * 0.8, \
                    f"删除相邻行后 {key} 的墨迹明显减少：{before_count} -> {ink_after[key]}"
        finally:
            doc.close()

    def test_single_move_keeps_tight_neighbours(self, workdir):
        """紧贴行（bbox 重叠 1pt）中只拖走一行：旁行文字与渲染必须原样保留。"""
        path = make_added_boxes(workdir, "adj_move.pdf", spacing=12.0)
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            lines = text_edit.extract_text_lines(page, 0)
            shot0 = Shot(page)
            keep = {ln.text: int_clip(ln.bbox) for ln in lines if "紧贴行第二行" not in ln.text}
            ink_before = {t: ink_count(shot0.region(c)[2]) for t, c in keep.items()}

            target = [o for o in source_texts(doc) if "紧贴行第二行" in o.text][0]
            dest = find_blank_shift(shot0, int_clip(target.rect), page.rect, ((0, 120), (0, 150), (0, 90)))
            assert dest is not None, "测试基准：找不到空白目标区"
            with doc.edit() as edited:
                assert overlays.move_objects(edited, [target], dest[0], dest[1]) == 1
            page = doc.page(0)
            text = "".join(page.get_text().split())
            assert text.count("紧贴行第二行BBBB") == 1, "被拖动的行丢失或重复"
            assert "紧贴行第一行AAAA" in text, "误删了上一行"
            assert "隔开第三行CCCC" in text, "误删了下一行"
            shot1 = Shot(page)
            for key, clip in keep.items():
                after = ink_count(shot1.region(clip)[2])
                assert after >= ink_before[key] * 0.8, \
                    f"拖动相邻行后 {key} 墨迹减少：{ink_before[key]} -> {after}"
        finally:
            doc.close()

    @pytest.mark.parametrize("spacing", (9.0, 12.0))
    def test_adopt_all_tight_lines_is_pixel_exact(self, workdir, spacing):
        """整批选择多行（含行框重叠）一起转换：全部精确还原，不丢字不重复。"""
        path = make_added_boxes(workdir, f"multi_same_{spacing}.pdf", spacing=spacing)
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            lines = text_edit.extract_text_lines(page, 0)
            targets = source_texts(doc)
            assert len(targets) == 3
            clips = {o.text: int_clip(o.rect) for o in targets}
            shot0 = Shot(page)
            before = {t: shot0.region(c) for t, c in clips.items()}
            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, targets)
            assert len(mapping) == 3
            shot1 = Shot(doc.page(0))
            for target in targets:
                _w, _h, after = shot1.region(clips[target.text])
                assert mad(before[target.text][2], after) <= 0.05, \
                    f"spacing={spacing} {target.text!r} 批量转换后渲染改变"
            text = "".join(doc.page(0).get_text().split())
            for name in ("紧贴行第一行AAAA", "紧贴行第二行BBBB", "隔开第三行CCCC"):
                assert text.count(name) == 1, f"spacing={spacing}：{name} 丢失或重复"
        finally:
            doc.close()

    @pytest.mark.xfail(reason="已知局限：两行 bbox 重叠超过 ~1pt（leading < ~0.96em）时，单行"
                              "redaction 矩形会覆盖旁行字形导致旁行被一起删除（text_edit._line_redact_rects）",
                       strict=False)
    def test_overlapping_lines_single_move_keeps_neighbour(self, workdir):
        """行框真正重叠（11.5pt 行距 / 12pt 字号）时只拖一行：旁行应当保留。"""
        path = make_added_boxes(workdir, "overlap_move.pdf", spacing=11.5)
        doc = PdfDocument()
        doc.open(path)
        try:
            target = [o for o in source_texts(doc) if "紧贴行第一行" in o.text][0]
            with doc.edit() as edited:
                overlays.move_objects(edited, [target], 0.0, -40.0)
            text = "".join(doc.page(0).get_text().split())
            assert "紧贴行第二行BBBB" in text, "重叠行距下拖动一行把相邻行一起删掉了"
        finally:
            doc.close()


# ======================================================================
# 3. 保存重开 / 实时编辑（live edit）的字节与像素语义
# ======================================================================
class TestSaveReopenAndLiveEdit:
    def test_move_source_text_save_reopen_roundtrip(self, workdir):
        """重放写回 → 保存（garbage=3）→ 重开：标记、内容流、像素、可拖动性都在。"""
        path = make_one_line_doc(workdir, "roundtrip.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            target = source_texts(doc)[0]
            shot0 = Shot(page)
            clip = int_clip(target.rect)
            before = shot0.region(clip)
            dest = find_blank_shift(shot0, clip, page.rect, ((0, 150), (0, -150), (0, 200)))
            assert dest is not None
            dx, dy = dest
            with doc.edit() as edited:
                assert overlays.move_objects(edited, [target], dx, dy) == 1

            out = os.path.join(workdir, "roundtrip_saved.pdf")
            doc.save(out)
            doc.close()

            reopened = PdfDocument()
            reopened.open(out)
            try:
                page2 = reopened.page(0)
                shot2 = Shot(page2)
                assert ink_count(shot2.region(clip)[2]) == 0, "重开后原位置仍有残留"
                _w, _h, moved = shot2.region(shift(clip, dx, dy))
                assert mad(before[2], moved) <= 0.05, "重开后重放文字渲染与原文不一致"

                movables = overlay_movables(reopened)
                assert len(movables) == 1
                obj = movables[0]
                assert obj.kind == overlays.OVERLAY_TEXT and obj.text.startswith("第 1 章")
                raw = reopened.doc.xref_stream(int(obj.xref))
                assert raw.startswith(overlays.MARKER_PREFIX), "重开后 overlay 标记丢失"
                info = overlays.parse_marker(raw)
                assert info and info.get("text", "").startswith("第 1 章"), "重开后标记内容损坏"
                assert b"BT" in raw and b"Tj" in raw and b"Tm" in raw, "重放内容流不可读"

                # 重开后仍可再拖 + 撤销/重做像素语义
                start_bytes = reopened.to_bytes()
                before_hash = page_md5(reopened.page(0))
                with reopened.edit() as edited2:
                    assert overlays.move_objects(edited2, movables, 0.0, 40.0) == 1
                moved_hash = page_md5(reopened.page(0))
                assert moved_hash != before_hash
                assert reopened.undo() is True
                assert reopened.to_bytes() == start_bytes, "重开后撤销未回到字节一致状态"
                assert page_md5(reopened.page(0)) == before_hash
                assert reopened.redo() is True
                assert page_md5(reopened.page(0)) == moved_hash, "重做后渲染未回到移动后状态"
            finally:
                reopened.close()
        finally:
            doc.close()

    def test_live_edit_cancel_and_commit_byte_semantics(self, workdir):
        """实时编辑：取消 → 字节完全还原；提交 → 一步撤销；撤销/重做像素等价。"""
        path = copy_file(workdir, "live_sample.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            original_bytes = doc.to_bytes()
            original_hash = page_md5(doc.page(0))
            depth0 = doc.undo_depth
            target = [o for o in source_texts(doc) if o.text.startswith("编辑器自带")][0]

            # A) 取消：转换 + 移动后 cancel → 原字节、不脏、不占撤销步
            assert doc.begin_live_edit() is True
            mapping = overlays.adopt_source_objects(doc.doc, [target])
            new_obj = list(mapping.values())[0]
            assert doc.touch_live_edit() is True
            assert overlays.move_objects(doc.doc, [new_obj], 0.0, 40.0) == 1
            assert doc.touch_live_edit() is True
            assert doc.cancel_live_edit() is True
            assert doc.to_bytes() == original_bytes, "取消实时编辑后字节未还原"
            assert doc.undo_depth == depth0 and doc.is_dirty is False
            assert page_md5(doc.page(0)) == original_hash

            # B) 提交：一次手势 = 一步撤销；undo 回到原字节；redo 回到移动后像素
            assert doc.begin_live_edit() is True
            mapping = overlays.adopt_source_objects(doc.doc, [target])
            new_obj = list(mapping.values())[0]
            doc.touch_live_edit()
            assert overlays.move_objects(doc.doc, [new_obj], 0.0, 40.0) == 1
            doc.touch_live_edit()
            moved_hash = page_md5(doc.page(0))
            assert doc.commit_live_edit() is True
            assert doc.undo_depth == depth0 + 1, "一次拖动应只占一步撤销"
            assert doc.is_dirty is True
            assert doc.undo() is True
            assert doc.to_bytes() == original_bytes, "撤销后未回到原字节"
            assert doc.is_dirty is False
            assert page_md5(doc.page(0)) == original_hash
            assert doc.redo() is True
            assert page_md5(doc.page(0)) == moved_hash, "重做后像素未回到移动后状态"
            assert doc.is_dirty is True
        finally:
            doc.close()

    def test_overlay_live_edit_out_and_back_takes_no_undo_step(self, workdir):
        """已转换的 overlay 拖出再拖回原位：字节还原、不占撤销步、不改脏标记。"""
        path = copy_file(workdir, "live_overlay.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            target = [o for o in source_texts(doc) if o.text.startswith("编辑器自带")][0]
            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, [target])
            converted_bytes = doc.to_bytes()
            depth = doc.undo_depth
            dirty = doc.is_dirty

            assert doc.begin_live_edit() is True
            obj = overlay_movables(doc)[0]
            assert overlays.move_objects(doc.doc, [obj], 0.0, 40.0) == 1
            doc.touch_live_edit()
            obj = overlay_movables(doc)[0]
            assert overlays.move_objects(doc.doc, [obj], 0.0, -40.0) == 1
            doc.touch_live_edit()
            assert doc.to_bytes() == converted_bytes, "拖出再拖回后字节未还原"
            assert doc.commit_live_edit() is False, "回到原位不应产生可撤销变化"
            assert doc.undo_depth == depth
            assert doc.is_dirty == dirty
        finally:
            doc.close()


# ======================================================================
# 4. protect_marked_streams 失败 → 上层事务回滚
# ======================================================================
class TestProtectMarkedStreamsRollback:
    @pytest.mark.parametrize("attr", ("detach_marked_streams", "reattach_streams",
                                      "restore_page_resources"))
    def test_failure_rolls_back_edit_transaction(self, workdir, monkeypatch, attr):
        """三个失败点都应抛 RuntimeError，并让 ``document.edit()`` 完全回滚。"""
        path = copy_file(workdir, f"protect_{attr}.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as edited:
                add_marked_overlay(edited)
            assert len(overlay_movables(doc)) == 1, "测试基准：overlay 未创建"
            before_bytes = doc.to_bytes()
            depth_before = doc.undo_depth
            dirty_before = doc.is_dirty
            baseline_sources = len(source_texts(doc))
            targets = source_texts(doc)[:3]
            assert len(targets) == 3

            original = getattr(pdfres, attr)

            def boom(*args, **kwargs):
                raise RuntimeError(f"QA 注入：{attr} 失败")

            monkeypatch.setattr(pdfres, attr, boom)
            try:
                with pytest.raises(RuntimeError):
                    with doc.edit() as edited:
                        overlays.adopt_source_objects(edited, targets)
            finally:
                monkeypatch.setattr(pdfres, attr, original)

            assert doc.to_bytes() == before_bytes, f"{attr} 失败后文档未回滚到原字节"
            assert doc.undo_depth == depth_before, f"{attr} 失败后撤销栈未还原"
            assert doc.is_dirty == dirty_before, f"{attr} 失败后脏标记未还原"
            # 文档内容仍然完整：overlay 还在、原有文字一行不少
            movables = overlay_movables(doc)
            assert len(movables) == 1 and movables[0].text == "新建 overlay 文字", \
                f"{attr} 失败后 overlay 对象损坏：{[(o.source, o.text) for o in movables]}"
            assert len(source_texts(doc)) == baseline_sources, f"{attr} 失败后原有文字对象数量变了"
            text = "".join(doc.page(0).get_text().split())
            assert "示例报告∙第1页" in text and "第1章" in text

            # 恢复正常后仍可转换（文档没被留在半途状态）
            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, source_texts(doc)[:3])
            assert len(mapping) == 3
            assert doc.undo() is True
            assert doc.to_bytes() == before_bytes, "修好后再操作 + 撤销应回到原字节"
        finally:
            doc.close()

    def test_redact_text_lines_propagates_cleanup_failure(self, workdir, monkeypatch):
        """``redact_text_lines`` 不得把清理失败吞成返回值 False/True。"""
        path = make_added_boxes(workdir, "redact_cleanup.pdf", spacing=12.5)
        doc = PdfDocument()
        doc.open(path)
        try:
            with doc.edit() as edited:
                add_marked_overlay(edited)
            page = doc.page(0)
            original = pdfres.restore_page_resources

            def boom(*args, **kwargs):
                raise RuntimeError("QA 注入：恢复资源失败")

            monkeypatch.setattr(pdfres, "restore_page_resources", boom)
            try:
                with pytest.raises(RuntimeError):
                    text_edit.redact_text_lines(page, [text_edit.extract_text_lines(page, 0)[0]])
            finally:
                monkeypatch.setattr(pdfres, "restore_page_resources", original)
        finally:
            doc.close()


# ======================================================================
# 5. R3：0.2pt 阈值（0.3pt 算移动，≤0.2pt 算未移动）
# ======================================================================
class TestReturnToOriginThreshold:
    def test_core_move_accepts_0_3pt(self, workdir):
        """0.3pt 是真实位移：``move_objects`` 必须执行（截图 / 位置都要变）。"""
        path = make_builtin_doc(workdir)
        doc = PdfDocument()
        doc.open(path)
        try:
            target = source_texts(doc)[0]
            before = pymupdf.Rect(target.rect)
            with doc.edit() as edited:
                assert overlays.move_objects(edited, [target], 0.3, 0.0) == 1
            movables = overlay_movables(doc)
            assert len(movables) == 1, "0.3pt 位移应把原有文字转成 overlay 并移动"
            after = pymupdf.Rect(movables[0].rect)
            assert abs(float(after.x0) - float(before.x0) - 0.3) <= 0.02, \
                f"0.3pt 位移未生效：{before} -> {after}"
            # 小于 MOVE_EPS 的位移不产生任何改动
            with doc.edit() as edited:
                assert overlays.move_objects(edited, movables, 1e-5, 0.0) == 0
        finally:
            doc.close()

    def test_gui_drag_return_threshold_is_0_2pt(self, window):
        """GUI 判定：0.2pt 以内算拖回原位；0.3pt 算移动（不得被误判成未移动）。"""
        def obj(page_index: int, rect: tuple[float, float, float, float]):
            return SimpleNamespace(page_index=page_index, rect=rect)

        origin_rect = (10.0, 20.0, 110.0, 40.0)
        window._drag_adopted_source = True
        window._drag_origin_objects = [obj(0, origin_rect)]
        window._selected_objects = [obj(0, origin_rect)]
        assert window._drag_returned_to_origin() is True

        window._selected_objects = [obj(0, (10.15, 20.0, 110.15, 40.0))]
        assert window._drag_returned_to_origin() is True, "0.15pt 应算未移动"
        window._selected_objects = [obj(0, (10.25, 20.0, 110.25, 40.0))]
        assert window._drag_returned_to_origin() is False, "0.25pt 已超过 0.2pt 阈值，应算移动"
        window._selected_objects = [obj(0, (10.3, 20.0, 110.3, 40.0))]
        assert window._drag_returned_to_origin() is False, "0.3pt 必须算作真实移动"
        window._selected_objects = [obj(0, (10.0, 20.3, 110.0, 40.3))]
        assert window._drag_returned_to_origin() is False, "0.3pt 纵向位移也必须算作移动"
        # 页不同 / 数量不同 / 不是转换来的拖动 → 不算回原位
        window._selected_objects = [obj(1, origin_rect)]
        assert window._drag_returned_to_origin() is False
        window._selected_objects = [obj(0, origin_rect), obj(0, origin_rect)]
        assert window._drag_returned_to_origin() is False
        window._selected_objects = [obj(0, origin_rect)]
        window._drag_adopted_source = False
        assert window._drag_returned_to_origin() is False


# ======================================================================
# 6. 性能
# ======================================================================
class TestRoundTwoPerformance:
    def test_full_page_adopt_and_repeated_moves_are_fast(self, workdir):
        """整页原有文字（28 行合并为 27 个自然段）批量转换 + 20 次连续 move 的耗时。

        R1 回归护栏（v2.0.0 起对象粒度由“行”改为“自然段”）。
        """
        path = copy_file(workdir, "perf_sample.pdf")
        doc = PdfDocument()
        doc.open(path)
        try:
            targets = source_texts(doc)
            assert len(targets) == 27, "样例页 28 行文字应按自然段合并为 27 个对象"
            start = time.perf_counter()
            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, targets)
            adopt_cost = time.perf_counter() - start
            assert len(mapping) == 27
            assert adopt_cost < 1.0, f"整页 27 段批量转换过慢：{adopt_cost:.3f}s"

            movables = overlay_movables(doc)
            assert len(movables) == 27
            start = time.perf_counter()
            for index in range(20):
                step = 1.0 if index % 2 == 0 else -1.0
                assert overlays.move_objects(doc.doc, movables, 0.0, step) == 27
                movables = overlay_movables(doc)
            move_cost = time.perf_counter() - start
            assert move_cost < 1.5, f"20 次连续 move（27 对象）过慢：{move_cost:.3f}s"
        finally:
            doc.close()


# ======================================================================
# 7. 损坏图片掩码：跳过而不损坏文档
# ======================================================================
class TestBrokenImageMask:
    def test_broken_smask_skips_image_without_damage(self, workdir):
        """``/SMask`` 尺寸不一致（损坏 PDF）：转换该图失败但不抛错、不损坏其它内容。"""
        path = os.path.join(workdir, "broken_smask.pdf")
        d = pymupdf.open()
        page = d.new_page(width=420, height=595)
        page.insert_text((60, 80), "损坏掩码测试文字", fontname="china-s", fontsize=16)
        pix = pymupdf.Pixmap(STAMP_PNG)
        page.insert_image(pymupdf.Rect(60, 200, 260, 320), pixmap=pix, keep_proportion=False)
        info = page.get_image_info(xrefs=True)[0]
        kind, value = d.xref_get_key(info["xref"], "SMask")
        assert kind == "xref", "测试基准：样例图片应带 /SMask"
        mask_xref = int(str(value).split()[0])
        d.xref_set_key(mask_xref, "Width", "10")
        d.save(path, garbage=3, deflate=True)
        d.close()

        doc = PdfDocument()
        doc.open(path)
        try:
            objs = overlays.list_source_objects(doc.doc, 0)
            image = [o for o in objs if o.source == overlays.SOURCE_IMAGE][0]
            text = [o for o in objs if o.source == overlays.SOURCE_TEXT][0]
            assert overlays._source_image_pixmap(doc.doc, image.xref) is None

            with doc.edit() as edited:
                assert overlays.move_objects(edited, [image], 0.0, 100.0) == 0
            assert len(doc.page(0).get_image_info(xrefs=True)) == 1, "损坏掩码的图片被误删"
            assert "损坏掩码测试文字" in "".join(doc.page(0).get_text().split())

            # 与原有文字混选时：文字照常转换，坏图保持原样（部分成功，不损坏文档）
            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, [text, image])
            assert len(mapping) == 1, "坏图不应进入转换结果"
            assert len(doc.page(0).get_image_info(xrefs=True)) == 1
            text_now = "".join(doc.page(0).get_text().split())
            assert text_now.count("损坏掩码测试文字") == 1
            assert len(overlay_movables(doc)) == 1
        finally:
            doc.close()


# ======================================================================
# 8. GUI：拖动起步时转换失败 → 状态干净 + 可恢复
# ======================================================================
@pytest.fixture
def gui_window(qapp, window, hooks, workdir):
    src = copy_file(workdir, "gui_sample.pdf")
    assert window.open_path(src)
    select_tool(window, qapp)
    settle(qapp)
    return window


class TestGuiRollbackAndPerformance:
    def test_gui_adopt_failure_rolls_back_drag_state(self, qapp, gui_window, hooks, monkeypatch):
        """拖动起步时 adopt 抛错：回滚字节 / 选区 / 脏标记 / 撤销栈，并弹错误提示。"""
        window = gui_window
        target = [o for o in overlays.list_selectable_objects(window.document.doc, 0)
                  if o.source == overlays.SOURCE_TEXT and "第 1 章" in o.text][0]
        cx = (target.rect[0] + target.rect[2]) / 2.0
        cy = (target.rect[1] + target.rect[3]) / 2.0
        click_canvas(window, 0, cx, cy)
        settle(qapp)
        before_bytes = window.document.to_bytes()
        depth = window.document.undo_depth

        original = overlays.adopt_source_objects

        def boom(*args, **kwargs):
            raise RuntimeError("QA 注入：转换原有对象失败")

        monkeypatch.setattr(overlays, "adopt_source_objects", boom)
        try:
            drag_canvas(window, 0, cx, cy, cx, cy + 80, steps=4)
            settle(qapp)
        finally:
            monkeypatch.setattr(overlays, "adopt_source_objects", original)

        assert hooks.errors, "转换失败应弹出错误提示"
        assert "转换原有对象时发生错误" in hooks.errors[-1][1]
        assert window.document.to_bytes() == before_bytes, "失败后文档字节未回滚"
        assert window.document.undo_depth == depth, "失败后不应产生撤销步"
        assert window.document.is_dirty is False, "失败后不应把文档置脏"
        assert window._live_drag_active is False, "失败后拖动状态未复位"
        assert window._drag_adopted_source is False
        assert window._drag_origin_objects == []
        assert window._selected_objects and \
            window._selected_objects[0].source == overlays.SOURCE_TEXT, "选区应留在原有对象上"

        # 故障解除后：同一次会话继续拖动仍正常
        drag_canvas(window, 0, cx, cy, cx, cy + 80, steps=4)
        settle(qapp)
        assert window.document.undo_depth == depth + 1, "恢复后拖动应只占一步撤销"
        assert window.document.is_dirty is True
        assert window._selected_objects[0].source == overlays.SOURCE_OVERLAY
        assert len(overlay_movables(window.document)) == 1
        left = [o for o in overlays.list_source_objects(window.document.doc, 0)
                if o.source == overlays.SOURCE_TEXT and "第 1 章" in o.text]
        assert left == [], "转换成功后原位置的原有文字对象不应还在"

    def test_gui_full_page_select_and_drag_is_responsive(self, qapp, gui_window, hooks):
        """整页原有文字（27 个自然段）框选后一次拖动：耗时有界、状态正确、可撤销。

        第 6 轮起：样例页顶部色块是可被选中的原有图形，框选起点需落在其下方空白处；
        v2.0.0 起文字按自然段合并：框选覆盖 26 段文字 + 2 个原有图形组（表格 / 页脚线），
        再 Shift 点击标题段补回页眉，共 27 段文字；一次拖动会把选中的文字与图形一并
        转换为 overlay。
        """
        window = gui_window
        drag_canvas(window, 0, 10, 70, 585, 835, steps=4)
        settle(qapp)
        header = [o for o in overlays.list_source_objects(window.document.doc, 0)
                  if o.source == overlays.SOURCE_TEXT and "示例报告" in o.text][0]
        hx = (header.rect[0] + header.rect[2]) / 2.0
        hy = (header.rect[1] + header.rect[3]) / 2.0
        click_canvas(window, 0, hx, hy, Qt.ShiftModifier)
        settle(qapp)
        selected = list(window._selected_objects)
        texts = [o for o in selected if o.source == overlays.SOURCE_TEXT]
        shapes = [o for o in selected if o.source == overlays.SOURCE_SHAPE]
        assert len(texts) == 27, f"框选应选中 27 个原有文字自然段，实际 {len(texts)}"
        assert len(shapes) == 2 and len(selected) == 29
        assert {o.source for o in selected} == {overlays.SOURCE_TEXT, overlays.SOURCE_SHAPE}
        before_bytes = window.document.to_bytes()
        depth = window.document.undo_depth

        target = texts[0]
        cx = (target.rect[0] + target.rect[2]) / 2.0
        cy = (target.rect[1] + target.rect[3]) / 2.0
        start = time.perf_counter()
        drag_canvas(window, 0, cx, cy, cx + 10, cy + 20, steps=10)
        settle(qapp)
        elapsed = time.perf_counter() - start
        assert elapsed < 4.0, f"27 段整页拖动耗时过长：{elapsed:.2f}s"
        assert window.document.undo_depth == depth + 1, "一次拖动应只占一步撤销"
        assert len(overlay_movables(window.document)) == 29
        assert source_texts(window.document) == [], "转换后不应再有 27 个原有文字对象"
        assert window.document.is_dirty is True

        window.undo()
        settle(qapp)
        assert window.document.to_bytes() == before_bytes, "整页拖动撤销后字节未还原"
        assert len(source_texts(window.document)) == 27
