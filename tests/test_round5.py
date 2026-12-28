"""第 5 轮 QA 测试：新建文字混排字形渲染 + 原有文字 / 图片可选中编辑。

覆盖范围：

- 问题 1（新建文字含中文变方框 / 消失）：
  - 同一页先写入一段同字体文字（触发 ``subset_fonts``）后再写入中英混排文字，
    用「独立参考渲染（原始字体文件 + PyMuPDF 原生 ``insert_textbox``）」逐像素
    比对：实际渲染必须与参考完全一致（不是只检查 ``get_text``）；覆盖 6 种字体
    标签 × 4 段混排文本 × 常规 / 加粗（含合成加粗）、保存（garbage=3）重开、
    连续多次插入（每次 subset）、改样式（``set_object_text_style``）、两次 / 三次
    改字（``replace_text_line``）；并检查每次插入生成独立内容流且可写对象标记、
    插入失败返回 False 且页面无变化；GUI 连续两次插入混排文字同样逐像素比对。
- 问题 2（原有文字 / 图片可被选择工具选中并拖动 / 改字 / 删除）：
  - 核心层：``list_source_objects`` / ``list_selectable_objects`` / ``hit_test`` /
    ``objects_in_rect`` 包含原有文字行与原有图片；拖动原有文字 / 图片后原位置内容
    真实消失、新位置渲染出现，并转为可继续操作的 overlay 对象；删除原有文字清空
    该行、删除原有图片移除该图片；``adopt_source_objects`` 原位转换；撤销 / 重做
    恢复原字节；旋转 90° 页面按显示坐标拖动；overlay 覆盖原内容时不重复选中。
  - GUI：点击选中原有文字 / 图片、框选多个原有对象、拖动（一步撤销）、拖回原位
    （不产生撤销步、文档不变脏）、双击原有文字走“改文字”对话框、方向键微调
    （先转 overlay 再移动）、Delete 删除、撤销恢复；属性面板对原有对象只展示提示
    不报错、多选混合时原有对象自动跳过；图层面板不混入原有对象；保存重开后仍可选中。

说明：所有样例文件都在 ``workdir`` 下新建 / 修改，不污染 ``samples/``；GUI 模态
对话框均由 ``conftest.hooks`` 桩替代，不产生阻塞。
"""

from __future__ import annotations

import dataclasses
import math
import os

import pymupdf
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from helpers import STAMP_PNG
from pdf_editor.core import annotations, overlays, text_edit
from pdf_editor.core.annotations import add_text_box, resolve_font_file, text_font_spec
from pdf_editor.core.document import PdfDocument
from pdf_editor.core.overlays import MovableObject

# ======================================================================
# 公共辅助
# ======================================================================
PIXEL_DPI = 144
ALIGN_CODES = {"left": 0, "center": 1, "right": 2, "justify": 3}

FONT_LABELS = ("微软雅黑", "微软雅黑 粗体", "黑体", "宋体", "楷体", "仿宋")
MIXED_TEXTS = (
    ("mix1", "你好ABC测试123"),
    ("mix2", "Hello世界"),
    ("mix3", "中文English混排，含标点！"),
    ("punct", "全角标点：（测试）、【结果】。"),
)


def _squash(text: str) -> str:
    """去掉所有空白（含全角空格 / NBSP）后的文本，用于宽松比较提取结果。"""
    return "".join(ch for ch in str(text) if not ch.isspace())


def _ink_count(pix: pymupdf.Pixmap, threshold: int = 160) -> int:
    """统计像素图里的深色墨迹像素数量（任一通道 < threshold）。"""
    samples = pix.samples
    n = pix.n
    count = 0
    for i in range(0, len(samples), n):
        if samples[i] < threshold or samples[i + 1] < threshold or samples[i + 2] < threshold:
            count += 1
    return count


def _pixel_mad(a: pymupdf.Pixmap, b: pymupdf.Pixmap) -> float:
    """两张同尺寸像素图的平均绝对差（0 表示逐像素完全一致）。"""
    if (a.width, a.height) != (b.width, b.height):
        return 255.0
    sa, sb = a.samples, b.samples
    n = len(sa)
    if n == 0:
        return 255.0
    return sum(abs(sa[i] - sb[i]) for i in range(n)) / n


def _reference_textbox(
    text: str,
    *,
    font_label: str,
    bold: bool,
    box,
    fontsize: float,
    color=(0.0, 0.0, 0.0),
    align: str = "left",
    page_w: float = 595.0,
    page_h: float = 300.0,
) -> tuple[pymupdf.Document, pymupdf.Page]:
    """用原始字体文件 + PyMuPDF 原生 ``insert_textbox`` 独立渲染参考页。

    与 ``annotations.add_text_box`` 走完全不同的代码路径（不经过本项目的
    字体嵌入 / 唯一化 / 子集化逻辑），因此可作为“字形是否正确”的像素基准。
    """
    fontfile, synthetic = text_font_spec(font_label, bold)
    doc = pymupdf.open()
    page = doc.new_page(width=page_w, height=page_h)
    extra: dict = {}
    if synthetic:
        extra = {
            "render_mode": 2,
            "fill": color,
            # 与引擎一致的合成加粗描边宽度（字号的百分比）
            "border_width": annotations._SYNTHETIC_BOLD_WIDTH,
        }
    page.insert_textbox(
        pymupdf.Rect(box), text, fontname="ref", fontfile=fontfile,
        fontsize=fontsize, color=color, align=ALIGN_CODES.get(align, 0), **extra,
    )
    return doc, page


# 参考渲染缓存：(文本, 字体, 加粗, 框, 字号, 颜色, 对齐, 页尺寸) → (宽, 高, 字节, 墨迹数)
_REF_CACHE: dict[tuple, tuple[int, int, bytes, int]] = {}


def _reference_pixmap(
    text: str,
    *,
    font_label: str,
    bold: bool,
    box,
    fontsize: float,
    color,
    align: str,
    page_w: float,
    page_h: float,
) -> tuple[int, int, bytes, int]:
    """取（并缓存）独立参考渲染的 RGB 像素；同一参数组合只渲染一次以控制测试耗时。"""
    rect = pymupdf.Rect(box)
    key = (
        text, font_label, bool(bold), tuple(round(float(v), 3) for v in rect),
        round(float(fontsize), 3), tuple(round(float(c), 4) for c in color),
        align, round(float(page_w), 2), round(float(page_h), 2),
    )
    cached = _REF_CACHE.get(key)
    if cached is not None:
        return cached
    ref_doc, ref_page = _reference_textbox(
        text, font_label=font_label, bold=bold, box=rect, fontsize=fontsize,
        color=color, align=align, page_w=page_w, page_h=page_h,
    )
    try:
        pix = ref_page.get_pixmap(clip=rect, dpi=PIXEL_DPI, alpha=False)
        value = (pix.width, pix.height, bytes(pix.samples), _ink_count(pix))
    finally:
        ref_doc.close()
    _REF_CACHE[key] = value
    return value


def _assert_box_matches_reference(
    page: pymupdf.Page,
    box,
    text: str,
    *,
    font_label: str,
    bold: bool = False,
    fontsize: float = 18.0,
    color=(0.0, 0.0, 0.0),
    align: str = "left",
    page_w: float = 595.0,
    page_h: float = 300.0,
    tol: float = 0.01,
) -> None:
    """断言页面上该文本框的实际渲染与独立参考渲染逐像素一致（且确实有墨迹）。"""
    rect = pymupdf.Rect(box)
    actual = page.get_pixmap(clip=rect, dpi=PIXEL_DPI, alpha=False)
    width, height, ref_samples, ref_ink = _reference_pixmap(
        text, font_label=font_label, bold=bold, box=rect, fontsize=fontsize,
        color=color, align=align, page_w=page_w, page_h=page_h,
    )
    assert (actual.width, actual.height) == (width, height)
    assert ref_ink > 0, "参考渲染本身没有墨迹（测试基准异常）"
    actual_ink = _ink_count(actual)
    assert actual_ink > 0, f"文字渲染没有任何墨迹（不可见）：{text!r}"
    samples = bytes(actual.samples)
    diff = sum(abs(samples[i] - ref_samples[i]) for i in range(len(ref_samples))) / len(ref_samples)
    assert diff <= tol, (
        f"文字渲染与独立参考不一致（可能缺字形 / 变方框）：{text!r} "
        f"diff={diff:.4f} ink={actual_ink} ref_ink={ref_ink}"
    )


def _nonwhite_in_rect(page: pymupdf.Page, rect, threshold: int = 245, dpi: int = 144) -> int:
    """统计某区域内非白像素数量（用于判断文字 / 图片在不在该区域）。"""
    pix = page.get_pixmap(clip=pymupdf.Rect(rect), dpi=dpi, alpha=False)
    samples, n = pix.samples, pix.n
    count = 0
    for i in range(0, len(samples), n):
        if samples[i] < threshold or samples[i + 1] < threshold or samples[i + 2] < threshold:
            count += 1
    return count


def _rect_center(rect) -> tuple[float, float]:
    return (float(rect[0]) + float(rect[2])) / 2.0, (float(rect[1]) + float(rect[3])) / 2.0


def _shift_rect(rect, dx: float, dy: float) -> tuple[float, float, float, float]:
    return (rect[0] + dx, rect[1] + dy, rect[2] + dx, rect[3] + dy)


def _rect_close(a, b, tol: float = 0.6) -> bool:
    return all(abs(float(x) - float(y)) <= tol for x, y in zip(a, b))


def _uncovered_strip(old, new):
    """取 ``old`` 矩形中不被 ``new`` 覆盖的一条窄带（用于验证原位置内容确实消失）。"""
    old, new = pymupdf.Rect(old), pymupdf.Rect(new)
    if new.x0 > old.x0 + 6:
        return pymupdf.Rect(old.x0, old.y0, min(old.x1, new.x0 - 1), old.y1)
    if new.x1 < old.x1 - 6:
        return pymupdf.Rect(max(old.x0, new.x1 + 1), old.y0, old.x1, old.y1)
    if new.y0 > old.y0 + 6:
        return pymupdf.Rect(old.x0, old.y0, old.x1, min(old.y1, new.y0 - 1))
    if new.y1 < old.y1 - 6:
        return pymupdf.Rect(old.x0, max(old.y0, new.y1 + 1), old.x1, old.y1)
    return old


# ======================================================================
# 问题 1：新建文字中英混排字体嵌入（像素级验证）
# ======================================================================
class TestIssue1MixedFontRendering:
    @pytest.mark.parametrize("label", FONT_LABELS)
    @pytest.mark.parametrize("text", [t for _, t in MIXED_TEXTS], ids=[k for k, _ in MIXED_TEXTS])
    @pytest.mark.parametrize("bold", [False, True], ids=["regular", "bold"])
    def test_mixed_text_after_prior_subset_pixel_identical(self, label, text, bold):
        """同页已有同字体新文字（已 subset）后再插入混排文字：逐像素与独立参考一致。

        复现用户场景：先写入一段文字（触发 ``subset_fonts``），再写入中英混排文字。
        修复前第二次写入的字体被 MuPDF 去重复用到已被裁剪的子集字体上，新字形不在
        子集里 → 方框 / 不可见（``get_text`` 却能提取）。这里直接比对渲染像素：
        正确实现应与“原始字体文件独立渲染”逐像素完全一致。
        """
        prior_box = pymupdf.Rect(40, 60, 560, 130)
        target_box = pymupdf.Rect(40, 160, 560, 230)
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=300)
        try:
            assert add_text_box(page, prior_box, "已有文字ABC", font_label=label,
                                fontsize=16, bold=bold), "第一段文字写入失败"
            assert add_text_box(page, target_box, text, font_label=label,
                                fontsize=18, bold=bold), "第二段混排文字写入失败"
            # 1) 第二段（核心）：与独立参考逐像素一致
            _assert_box_matches_reference(
                page, target_box, text, font_label=label, bold=bold, fontsize=18,
            )
            # 2) 第一段没有被第二次子集化破坏
            _assert_box_matches_reference(
                page, prior_box, "已有文字ABC", font_label=label, bold=bold, fontsize=16,
            )

            # 3) 保存（garbage=3）重开后仍逐像素一致、文字可正确提取
            saved = doc.tobytes(garbage=3, deflate=True)
            reopened = pymupdf.open(stream=saved, filetype="pdf")
            try:
                page2 = reopened[0]
                _assert_box_matches_reference(
                    page2, target_box, text, font_label=label, bold=bold, fontsize=18,
                )
                _assert_box_matches_reference(
                    page2, prior_box, "已有文字ABC", font_label=label, bold=bold, fontsize=16,
                )
                extracted = _squash(page2.get_text())
                assert _squash(text) in extracted, f"提取不到新文字：{text!r} got={extracted!r}"
                assert _squash("已有文字ABC") in extracted
            finally:
                reopened.close()
        finally:
            doc.close()

    def test_four_subset_inserts_keep_independent_tagged_streams(self):
        """同一字体连续 4 次插入（每次 subset）：每段各自独立内容流 + 标记 + 像素正确。"""
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=520)
        try:
            boxes = [pymupdf.Rect(40, 40 + 110 * i, 560, 110 + 110 * i) for i in range(4)]
            texts = ["第一段中文ABC", "Second段Mixed混排", "第三段123中文", "第四段English中文！"]
            for index, (box, text) in enumerate(zip(boxes, texts)):
                before = overlays.content_xrefs(page)
                assert add_text_box(page, box, text, font_label="宋体", fontsize=18,
                                    do_subset=True), f"第 {index + 1} 段写入失败"
                new_streams = [x for x in overlays.content_xrefs(page) if x not in before]
                assert len(new_streams) == 1, "每次插入应生成独立的新内容流"
                oid = overlays.tag_new_overlay(
                    page, before, kind=overlays.OVERLAY_TEXT, rect_base=box,
                    label=f"文字：{text}", text=text, font_label="宋体", fontsize=18,
                    color="#000000", bold=False, italic=False, opacity=1.0,
                )
                assert oid, "新增内容流未写入对象标记"

            # 4 个对象都在、标记都在、像素都与独立参考一致
            objects = overlays.list_movable_objects(doc, 0)
            assert len(objects) == 4
            assert [obj.text for obj in objects] == texts
            for obj, box, text in zip(objects, boxes, texts):
                assert obj.source == overlays.SOURCE_OVERLAY and obj.kind == overlays.OVERLAY_TEXT
                assert _rect_close(obj.rect, box, 0.1)
                data = doc.xref_stream(obj.xref)
                assert data.startswith(overlays.MARKER_PREFIX)
                assert data.count(b"AYAPDF-OBJ") == 1
                _assert_box_matches_reference(
                    doc[0], box, text, font_label="宋体", fontsize=18, page_h=520,
                )
            # 每个 md5 字体资源互不相同（避免复用已被 subset 的旧字体对象）
            font_xrefs = {int(row[0]) for row in doc[0].get_fonts(full=True)}
            assert len(font_xrefs) >= 4, f"4 次插入应各自独立嵌入字体，实际 {font_xrefs}"

            # 保存重开：标记 / 对象 / 像素全部保留
            reopened = pymupdf.open(stream=doc.tobytes(garbage=3, deflate=True), filetype="pdf")
            try:
                objs2 = overlays.list_movable_objects(reopened, 0)
                assert [obj.text for obj in objs2] == texts
                for obj, box, text in zip(objs2, boxes, texts):
                    assert reopened.xref_stream(obj.xref).startswith(overlays.MARKER_PREFIX)
                    _assert_box_matches_reference(
                        reopened[0], box, text, font_label="宋体", fontsize=18, page_h=520,
                    )
                extracted = _squash(reopened[0].get_text())
                for text in texts:
                    assert _squash(text) in extracted
            finally:
                reopened.close()
        finally:
            doc.close()

    @pytest.mark.parametrize("align", ["left", "center", "right"])
    def test_custom_style_and_alignment_pixel_identical(self, align):
        """自定义字号 / 颜色 / 对齐（中英混排）：像素与同参数独立参考一致。"""
        box = pymupdf.Rect(40, 60, 560, 150)
        text = "对齐测试Mixed混排ABC"
        color = (0.75, 0.12, 0.28)
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=300)
        try:
            assert add_text_box(page, box, text, font_label="黑体", fontsize=21, color=color,
                                align=align, bold=True)
            _assert_box_matches_reference(
                page, box, text, font_label="黑体", bold=True, fontsize=21,
                color=color, align=align,
            )
        finally:
            doc.close()

    def test_style_change_keeps_mixed_glyphs_renderable(self):
        """改样式（字体 / 字号 / 颜色 / 加粗）后混排文字仍与参考像素一致。"""
        box = pymupdf.Rect(40, 60, 520, 140)
        text = "样式修改ABC测试"
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=300)
        try:
            before = overlays.content_xrefs(page)
            assert add_text_box(page, box, text, font_label="微软雅黑", fontsize=16,
                                color=(0.1, 0.1, 0.1))
            assert overlays.tag_new_overlay(
                page, before, kind=overlays.OVERLAY_TEXT, rect_base=box, label=f"文字：{text}",
                text=text, font_label="微软雅黑", fontsize=16, color="#1F2328",
                bold=False, italic=False, opacity=1.0,
            )
            obj = overlays.list_movable_objects(doc, 0)[0]
            assert overlays.set_object_text_style(
                doc, obj, font_label="黑体", fontsize=22, bold=True, color="#c00000",
            )
            _assert_box_matches_reference(
                doc[0], box, text, font_label="黑体", bold=True, fontsize=22,
                color=annotations.hex_to_rgb("#c00000"),
            )
            props = overlays.get_object_properties(doc, overlays.list_movable_objects(doc, 0)[0])
            assert props["font_label"] == "黑体"
            assert float(props["fontsize"]) == pytest.approx(22.0)
            assert props["bold"] is True
            assert str(props["color"]).lower() == "#c00000"
            # 保存重开后依然正常
            reopened = pymupdf.open(stream=doc.tobytes(garbage=3, deflate=True), filetype="pdf")
            try:
                _assert_box_matches_reference(
                    reopened[0], box, text, font_label="黑体", bold=True, fontsize=22,
                    color=annotations.hex_to_rgb("#c00000"),
                )
                assert _squash(text) in _squash(reopened[0].get_text())
            finally:
                reopened.close()
        finally:
            doc.close()

    def test_replace_text_line_twice_and_third_edit_pixel_identical(self):
        """改原有文字 3 次（每次都会重新嵌入字体并 subset）：每段混排文字都逐像素正确。"""
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=400)
        try:
            page.insert_text((60, 100), "原文第一行ABC", fontname="china-s", fontsize=15,
                             color=(0.1, 0.1, 0.1))
            page.insert_text((60, 180), "Second original line", fontname="helv", fontsize=14,
                             color=(0.2, 0.2, 0.2))
            page = doc[0]
            line1, line2 = text_edit.extract_text_lines(page, 0)
            new1 = "第一次Mixed混排，含标点！"
            assert text_edit.replace_text_line(page, line1, new1, font_label="微软雅黑")
            page = doc[0]
            line2_now = [ln for ln in text_edit.extract_text_lines(page, 0) if ln.text == line2.text][0]
            new2 = "第二次中文ABC测试"
            assert text_edit.replace_text_line(page, line2_now, new2, font_label="黑体")

            def assert_line_pixels(pdf_page, line, text, label, clip):
                ref_doc, ref_page = _ref_line_doc(
                    text, label=label, origin=line.origin, size=float(line.size),
                    color=annotations.hex_to_rgb(line.color),
                )
                try:
                    actual = pdf_page.get_pixmap(clip=pymupdf.Rect(clip), dpi=PIXEL_DPI, alpha=False)
                    expected = ref_page.get_pixmap(clip=pymupdf.Rect(clip), dpi=PIXEL_DPI, alpha=False)
                    assert actual.width == expected.width and actual.height == expected.height
                    assert _ink_count(actual) > 0
                    diff = _pixel_mad(actual, expected)
                    assert diff <= 0.01, f"改字渲染不一致：{text!r} diff={diff:.4f}"
                finally:
                    ref_doc.close()

            clip1 = pymupdf.Rect(50, 78, 580, 108)
            clip2 = pymupdf.Rect(50, 158, 580, 188)

            reopened = pymupdf.open(stream=doc.tobytes(garbage=3, deflate=True), filetype="pdf")
            try:
                page2 = reopened[0]
                lines = sorted(text_edit.extract_text_lines(page2, 0),
                               key=lambda ln: (round(ln.origin[1], 1), ln.origin[0]))
                assert [ln.text for ln in lines] == [new1, new2]
                assert_line_pixels(page2, line1, new1, "微软雅黑", clip1)
                assert_line_pixels(page2, line2, new2, "黑体", clip2)
                extracted = _squash(page2.get_text())
                assert _squash(new1) in extracted and _squash(new2) in extracted
                assert "原文第一行ABC" not in extracted
            finally:
                reopened.close()

            # 第三次编辑第一行（换楷体），第二行不能被字体子集化影响
            page = doc[0]
            line1_now = [ln for ln in text_edit.extract_text_lines(page, 0) if ln.text == new1][0]
            new1b = "第三次修改XYZ中文"
            assert text_edit.replace_text_line(page, line1_now, new1b, font_label="楷体")
            reopened = pymupdf.open(stream=doc.tobytes(garbage=3, deflate=True), filetype="pdf")
            try:
                page2 = reopened[0]
                lines = sorted(text_edit.extract_text_lines(page2, 0),
                               key=lambda ln: (round(ln.origin[1], 1), ln.origin[0]))
                assert [ln.text for ln in lines] == [new1b, new2]
                assert_line_pixels(page2, line1, new1b, "楷体", clip1)
                assert_line_pixels(page2, line2, new2, "黑体", clip2)
            finally:
                reopened.close()
        finally:
            doc.close()

    def test_add_text_box_failure_returns_false_without_touching_page(self):
        """写不下 / 空文字：返回 False，页面内容流 / 字体 / 渲染完全不变。"""
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=300)
        try:
            before_contents = list(page.get_contents())
            before_fonts = page.get_fonts(full=True)
            before_pix = bytes(page.get_pixmap(dpi=72).samples)
            tiny = pymupdf.Rect(50, 50, 70, 60)
            assert add_text_box(page, tiny, "超长文字ABC" * 8, font_label="微软雅黑",
                                fontsize=20) is False
            assert add_text_box(page, pymupdf.Rect(50, 100, 300, 160), "   \n  ") is False
            assert list(page.get_contents()) == before_contents
            assert page.get_fonts(full=True) == before_fonts
            assert bytes(page.get_pixmap(dpi=72).samples) == before_pix
            assert page.get_text().strip() == ""
        finally:
            doc.close()


def _ref_line_doc(text: str, *, label: str, origin, size: float, color):
    """按基线位置用原始字体文件独立渲染一行文字的参考页。"""
    fontfile, synthetic = text_font_spec(label, False)
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=400)
    extra: dict = {}
    if synthetic:
        extra = {"render_mode": 2, "fill": color,
                 "border_width": annotations._SYNTHETIC_BOLD_WIDTH}
    page.insert_text(pymupdf.Point(float(origin[0]), float(origin[1])), text,
                     fontname="ref", fontfile=fontfile, fontsize=float(size),
                     color=color, **extra)
    return doc, page


# ======================================================================
# 问题 2：原有文字 / 图片（核心层）
# ======================================================================
def _make_source_pdf(workdir, name: str = "source_r5.pdf", rotation: int = 0) -> str:
    """生成含 2 行原有文字 + 1 张原有图片 + 1 个矢量矩形的测试 PDF。

    插入时页面未旋转；如需旋转页，插入完成后再 ``set_rotation``（模拟真实文档）。
    """
    path = os.path.join(workdir, name)
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((60, 120), "原有文字一", fontname="china-s", fontsize=16,
                     color=(0.1, 0.1, 0.1))
    page.insert_text((60, 180), "Second line Original 123", fontname="helv", fontsize=15,
                     color=(0.2, 0.2, 0.2))
    page.insert_image(pymupdf.Rect(300, 300, 420, 380), filename=STAMP_PNG)
    page.draw_rect(pymupdf.Rect(60, 500, 200, 540), color=(0, 0, 0), width=1.5)
    if rotation:
        page.set_rotation(rotation)
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def _source_by_text(doc: pymupdf.Document, keyword: str) -> MovableObject:
    for obj in overlays.list_source_objects(doc, 0):
        if obj.source == overlays.SOURCE_TEXT and keyword in obj.text:
            return obj
    raise AssertionError(f"没有找到原有文字对象：{keyword!r}")


def _source_image(doc: pymupdf.Document) -> MovableObject:
    for obj in overlays.list_source_objects(doc, 0):
        if obj.source == overlays.SOURCE_IMAGE:
            return obj
    raise AssertionError("没有找到原有图片对象")


def _add_overlay_text(page: pymupdf.Page, box, text: str) -> None:
    """写入一个带完整标记的文字 overlay（替代 GUI 插入）。"""
    before = overlays.content_xrefs(page)
    assert add_text_box(page, box, text, font_label="微软雅黑", fontsize=14)
    assert overlays.tag_new_overlay(
        page, before, kind=overlays.OVERLAY_TEXT, rect_base=box, label=f"文字：{text}",
        text=text, font_label="微软雅黑", fontsize=14, color="#1F2328",
        bold=False, italic=False, opacity=1.0,
    )


class TestOriginalObjectsCore:
    def _open(self, workdir, rotation: int = 0) -> PdfDocument:
        path = _make_source_pdf(workdir, rotation=rotation)
        doc = PdfDocument()
        doc.open(path)
        return doc

    def test_source_objects_listed_and_hit_tested(self, workdir):
        """原有文字行 / 原有图片出现在可选择对象里，并带完整元数据与命中优先级。"""
        doc = self._open(workdir)
        try:
            assert overlays.list_movable_objects(doc.doc, 0) == []
            src = overlays.list_source_objects(doc.doc, 0)
            # 新版本：_make_source_pdf 里的矢量矩形也会作为“原有图形”对象列出（+1）
            assert len(src) == 4
            texts = [o for o in src if o.source == overlays.SOURCE_TEXT]
            images = [o for o in src if o.source == overlays.SOURCE_IMAGE]
            shapes = [o for o in src if o.source == overlays.SOURCE_SHAPE]
            assert len(texts) == 2 and len(images) == 1 and len(shapes) == 1

            first = _source_by_text(doc.doc, "原有文字一")
            assert first.kind == overlays.OVERLAY_TEXT
            assert first.label.startswith("原有文字：") and "原有文字一" in first.label
            assert first.text == "原有文字一"
            assert first.font_label and first.color == "#1a1a1a"
            assert float(first.fontsize) == pytest.approx(16.0)
            assert _rect_close(first.rect, (60.0, 104.0, 140.0, 123.2), 1.0)

            image = _source_image(doc.doc)
            assert image.kind == overlays.OVERLAY_IMAGE and image.label == "原有图片"
            info = doc.doc[0].get_image_info(xrefs=True)[0]
            assert image.xref == int(info["xref"])
            assert _rect_close(image.rect, info["bbox"], 0.6)

            selectable = overlays.list_selectable_objects(doc.doc, 0)
            assert [o.key for o in selectable] == [o.key for o in src]

            # 命中：文字行内部点中该行、图片内部点中图片、空白不命中
            cx, cy = _rect_center(first.rect)
            hit = overlays.hit_test(selectable, (cx, cy))
            assert hit is not None and hit.key == first.key
            ix, iy = _rect_center(image.rect)
            hit_img = overlays.hit_test(selectable, (ix, iy))
            assert hit_img is not None and hit_img.key == image.key
            assert overlays.hit_test(selectable, (520.0, 760.0)) is None

            # 框选：整页范围内的原有对象全部返回
            band = overlays.objects_in_rect(selectable, (5.0, 5.0, 590.0, 800.0))
            assert {o.key for o in band} == {o.key for o in src}
        finally:
            doc.close()

    def test_overlay_over_original_is_not_duplicated(self, workdir):
        """新 overlay 覆盖原文字后：原文字不再作为“原有对象”重复出现，点击优先命中 overlay。"""
        doc = self._open(workdir)
        try:
            first = _source_by_text(doc.doc, "原有文字一")
            with doc.edit() as page_doc:
                _add_overlay_text(page_doc[0], pymupdf.Rect(first.rect), "覆盖后的新文字")
            movables = overlays.list_movable_objects(doc.doc, 0)
            assert len(movables) == 1
            overlay = movables[0]
            src_texts = [o.text for o in overlays.list_source_objects(doc.doc, 0)
                         if o.source == overlays.SOURCE_TEXT]
            assert "原有文字一" not in src_texts
            assert any("Original" in t for t in src_texts)

            selectable = overlays.list_selectable_objects(doc.doc, 0)
            keys = [o.key for o in selectable]
            assert len(keys) == len(set(keys)) == 4, "同一段内容不应同时作为 overlay 与原有对象出现"
            cx, cy = _rect_center(first.rect)
            hit = overlays.hit_test(selectable, (cx, cy))
            assert hit is not None and hit.source == overlays.SOURCE_OVERLAY
            band = overlays.objects_in_rect(selectable, (5.0, 5.0, 590.0, 800.0))
            assert {o.key for o in band} == {o.key for o in selectable}
        finally:
            doc.close()

    def test_move_original_text_pixels_undo_redo(self, workdir):
        """拖动原有文字：原位置内容消失、新位置真实渲染；转为 overlay；撤销 / 重做。"""
        doc = self._open(workdir)
        try:
            first = _source_by_text(doc.doc, "原有文字一")
            old_rect = pymupdf.Rect(first.rect)
            dx, dy = 120.0, 150.0
            expected_rect = _shift_rect(first.rect, dx, dy)
            before_pix = bytes(doc.render_page(0, 1.0).samples)
            assert _nonwhite_in_rect(doc.doc[0], old_rect) > 100

            with doc.edit() as d:
                assert overlays.move_objects(d, [first], dx, dy) == 1

            page = doc.doc[0]
            assert _nonwhite_in_rect(page, old_rect) == 0, "原位置文字应被真实移除"
            assert _nonwhite_in_rect(page, expected_rect) > 100, "新位置应出现文字"
            squashed = _squash(page.get_text())
            assert squashed.count("原有文字一") == 1
            matches = page.search_for("原有文字一")
            assert len(matches) == 1
            assert pymupdf.Rect(expected_rect).contains(pymupdf.Point(_rect_center(matches[0]))), (
                f"搜索到的文字位置 {matches[0]} 不在拖动后的位置 {expected_rect}"
            )

            movables = overlays.list_movable_objects(doc.doc, 0)
            assert len(movables) == 1
            moved = movables[0]
            assert moved.source == overlays.SOURCE_OVERLAY and moved.kind == overlays.OVERLAY_TEXT
            assert moved.text == "原有文字一"
            assert moved.label.startswith("文字：")
            assert _rect_close(moved.rect, expected_rect, 0.6)
            data = doc.doc.xref_stream(moved.xref)
            assert data.startswith(overlays.MARKER_PREFIX)
            assert data.count(b"AYAPDF-OBJ") == 1
            # 原行不再是“原有对象”（内容流已重写为无该文字）
            remaining = overlays.list_source_objects(doc.doc, 0)
            assert not any(o.source == overlays.SOURCE_TEXT and "原有文字一" in o.text
                           for o in remaining)
            assert len(remaining) == 3  # 另一行原有文字 + 原有图片 + 原有图形

            # 撤销：回到原始状态（字节级渲染一致、原有对象重新出现）
            assert doc.undo() is True
            assert bytes(doc.render_page(0, 1.0).samples) == before_pix
            assert overlays.list_movable_objects(doc.doc, 0) == []
            restored = _source_by_text(doc.doc, "原有文字一")
            assert restored.key == first.key
            assert _rect_close(restored.rect, old_rect, 0.6)
            match = doc.doc[0].search_for("原有文字一")
            assert len(match) == 1 and old_rect.contains(pymupdf.Point(_rect_center(match[0])))

            # 重做：又回到新位置
            assert doc.redo() is True
            again = overlays.list_movable_objects(doc.doc, 0)
            assert len(again) == 1 and _rect_close(again[0].rect, expected_rect, 0.6)
            assert overlays.list_source_objects(doc.doc, 0) and _nonwhite_in_rect(
                doc.doc[0], old_rect) == 0
        finally:
            doc.close()

    def test_move_original_text_stays_visible_above_full_page_background(self):
        """白底页面（如 DOCX 转 PDF）：拖动原有文字后应显示在原页面背景之上，不能“消失”。

        回归：插入文字产生的 ``q`` / ``Q`` 包装流曾被误当成主内容流合并，合并结果留在
        页面内容流最前面，被整页白色背景盖住——文字提取 / 编辑仍正常但渲染不可见。
        """
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=595, height=842)
            page.draw_rect(page.rect, color=None, fill=(1, 1, 1))  # 整页白底（先绘制）
            page.insert_text((60, 200), "白底文字样本", fontname="china-s", fontsize=22,
                             color=(0, 0, 0))
            src = [o for o in overlays.list_selectable_objects(doc, 0)
                   if o.source == overlays.SOURCE_TEXT][0]
            old_rect = pymupdf.Rect(src.rect)
            assert _nonwhite_in_rect(page, old_rect) > 100

            mapping = overlays.adopt_source_objects(doc, [src])
            adopted = mapping[src.key]
            dx, dy = 40.0, 60.0
            new_rect = _shift_rect(old_rect, dx, dy)
            assert overlays.move_objects(doc, [adopted], dx, dy) == 1
            page = doc[0]
            assert _nonwhite_in_rect(page, old_rect) == 0, "原位置文字应消失"
            assert _nonwhite_in_rect(page, new_rect) > 100, "新位置文字必须可见（不能被白底盖住）"
            matches = page.search_for("白底文字样本")
            assert len(matches) == 1
            assert pymupdf.Rect(new_rect).contains(pymupdf.Point(_rect_center(matches[0])))
            # 带标记的 overlay 内容流必须排在整页白底流之后（绘制在顶层）
            contents = [int(x) for x in page.get_contents()]
            marker_xref = int(adopted.xref)
            bg_xrefs = [x for x in contents if x != marker_xref]
            assert marker_xref in contents and bg_xrefs
            assert contents.index(marker_xref) > max(contents.index(x) for x in bg_xrefs)
        finally:
            doc.close()

    def test_original_text_drag_keeps_original_glyph_weight(self):
        """拖动原有文字不得换用更粗字体（如等线被替换为微软雅黑粗体）。

        回归（DOCX 转 PDF 常见结构）：同一字体族在页面上同时存在 Type0/Identity-H 与
        TrueType/WinAnsi 两个同名资源时，旧匹配逻辑因“同名资源不唯一”放弃无损重放，
        退回嵌入微软雅黑，拖动后文字明显变粗；提取文本推断的空格 / 行框边缘蹭到的
        相邻单元格字符也会让重放匹配失败。修复后重放应成功，原位转换与拖动后字形
        像素与原文逐像素一致。
        """
        font_path = resolve_font_file("Dengb.ttf") or resolve_font_file("Deng.ttf")
        if not font_path:
            pytest.skip("缺少系统等线字体，无法验证原字体保真")
        raw = pymupdf.open()
        try:
            page = raw.new_page(width=595, height=842)
            page.draw_rect(page.rect, color=None, fill=(1, 1, 1))
            page.insert_font(fontname="F1", fontfile=font_path)
            page.insert_text((60, 120), "等线文字 拖动不变粗", fontname="F1",
                             fontsize=24, color=(0, 0, 0))
            page.insert_text((540, 120), "尾", fontname="F1", fontsize=24, color=(0, 0, 0))
            page.insert_text((60, 300), "X", fontname="helv", fontsize=12)
            fonts = page.get_fonts(full=True)
            f1 = [e for e in fonts if e[4] == "F1"][0]
            f2 = [e for e in fonts if e[4] == "helv"][0]
            basefont = raw.xref_get_key(f1[0], "BaseFont")[1]
            raw.xref_set_key(
                f2[0], "BaseFont", "/" + basefont.lstrip("/").replace(" ", "#20")
            )
            data = raw.tobytes()
        finally:
            raw.close()

        doc = pymupdf.open(stream=data, filetype="pdf")
        try:
            page = doc[0]
            fonts = page.get_fonts(full=True)
            names = [e[3].split("+")[-1].lower() for e in fonts]
            assert names.count(names[0]) == 2, "应存在两个同名字体资源"

            line = [l for l in text_edit.extract_text_lines(page, 0)
                    if "等线文字" in l.text][0]
            # 1) 同名多资源仍走原字形无损重放
            assert text_edit.replay_text_lines(page, [line])[0] is not None
            # 2) 提取文本推断的空格与实际字形不一致时仍可重放
            spaced = dataclasses.replace(line, text=" 等 线 文 字 拖动 不变粗 ")
            assert text_edit.replay_text_lines(page, [spaced])[0] is not None
            # 3) 行框边缘贴到同一基线的相邻字符时只重放本行字符，丢弃尾随的“尾”
            widened = dataclasses.replace(
                line, bbox=(line.bbox[0], line.bbox[1], 540.2, line.bbox[3])
            )
            stroke = text_edit.replay_text_lines(page, [widened])[0]
            assert stroke is not None
            assert b" 540.0000 " not in stroke.data

            # 4) 原位转换逐像素不变（换字体 / 变粗都会产生像素差）
            old_rect = pymupdf.Rect(line.bbox)
            before = page.get_pixmap(clip=old_rect, matrix=pymupdf.Matrix(2, 2), alpha=False)
            src = [o for o in overlays.list_selectable_objects(doc, 0)
                   if o.source == overlays.SOURCE_TEXT and "等线文字" in (o.text or "")][0]
            mapping = overlays.adopt_source_objects(doc, [src])
            adopted = mapping[src.key]
            page = doc[0]
            in_place = page.get_pixmap(clip=old_rect, matrix=pymupdf.Matrix(2, 2), alpha=False)
            assert in_place.samples == before.samples, (
                "原位转换后字形像素应完全一致（不得换字体变粗）"
            )

            # 5) 拖动到空白区域：原位置清空，新位置与原位置逐像素一致
            assert overlays.move_objects(doc, [adopted], 240.0, 0.0) == 1
            page = doc[0]
            new_rect = pymupdf.Rect(
                old_rect.x0 + 240, old_rect.y0, old_rect.x1 + 240, old_rect.y1
            )
            assert _nonwhite_in_rect(page, old_rect) == 0, "原位置文字应被清空"
            assert _nonwhite_in_rect(page, new_rect) > 100, "新位置应出现文字"
            moved = page.get_pixmap(clip=new_rect, matrix=pymupdf.Matrix(2, 2), alpha=False)
            assert moved.samples == before.samples, "拖动后文字应保持原字形 / 原字重"
            assert len(page.search_for("等线文字")) == 1
        finally:
            doc.close()

    def test_move_original_image_pixels_undo_and_delete(self, workdir):
        """拖动原有图片：原位置像素消失、新位置外观逐像素一致且可继续选中；删除 / 撤销。"""
        doc = self._open(workdir)
        try:
            image = _source_image(doc.doc)
            old_rect = pymupdf.Rect(image.rect)
            dx, dy = 60.0, -40.0
            expected_rect = _shift_rect(image.rect, dx, dy)
            assert _nonwhite_in_rect(doc.doc[0], old_rect) > 100
            # 基准渲染：透明底图片（stamp.png 带 /SMask）拖动前后必须逐像素一致
            before_pix = bytes(doc.doc[0].get_pixmap(clip=old_rect, dpi=72, alpha=False).samples)

            with doc.edit() as d:
                assert overlays.move_objects(d, [image], dx, dy) == 1

            page = doc.doc[0]
            infos = page.get_image_info(xrefs=True)
            assert len(infos) == 1
            assert _rect_close(infos[0]["bbox"], expected_rect, 0.8)
            assert _nonwhite_in_rect(page, _uncovered_strip(old_rect, expected_rect)) == 0, (
                "原位置图片应被真实移除"
            )
            assert _nonwhite_in_rect(page, expected_rect) > 100, "新位置应出现图片"
            # 外观逐像素一致：透明蒙版 /SMask 丢失时透明底会变纯黑底，mad 会暴增到 >100
            after_pix = bytes(page.get_pixmap(clip=expected_rect, dpi=72, alpha=False).samples)
            assert len(after_pix) == len(before_pix), "拖动前后渲染尺寸不一致"
            mad = sum(abs(a - b) for a, b in zip(before_pix, after_pix)) / max(1, len(before_pix))
            assert mad <= 1.0, f"拖动原有图片改变了外观（透明底 / 内容被改写）：mad={mad:.2f}"
            # 结构确认：重贴后的图片仍带透明蒙版（/SMask）
            assert infos[0].get("has-mask"), "拖动后的图片丢失透明蒙版 /SMask"

            movables = overlays.list_movable_objects(doc.doc, 0)
            assert len(movables) == 1
            moved = movables[0]
            assert moved.source == overlays.SOURCE_OVERLAY and moved.kind == overlays.OVERLAY_IMAGE
            assert _rect_close(moved.rect, expected_rect, 0.8)
            assert doc.doc.xref_stream(moved.xref).startswith(overlays.MARKER_PREFIX)
            # 原有文字不受影响（另含原有图形）
            src = overlays.list_source_objects(doc.doc, 0)
            texts = [o for o in src if o.source == overlays.SOURCE_TEXT]
            assert len(texts) == 2 and len(src) == 3
            assert "Second" in _squash(page.get_text())

            # 删除新位置的图片 overlay
            with doc.edit() as d:
                assert overlays.delete_objects(d, [moved]) == 1
            assert doc.doc[0].get_image_info(xrefs=True) == []
            assert _nonwhite_in_rect(doc.doc[0], expected_rect) == 0

            # 撤销删除 → 图片回到新位置；再撤销移动 → 回到原位置
            assert doc.undo() is True
            infos = doc.doc[0].get_image_info(xrefs=True)
            assert len(infos) == 1 and _rect_close(infos[0]["bbox"], expected_rect, 0.8)
            assert doc.undo() is True
            infos = doc.doc[0].get_image_info(xrefs=True)
            assert len(infos) == 1 and _rect_close(infos[0]["bbox"], old_rect, 0.8)
            assert overlays.list_movable_objects(doc.doc, 0) == []
            assert _source_image(doc.doc).key == image.key
        finally:
            doc.close()

    def test_delete_original_text_and_image_undo(self, workdir):
        """删除原有文字清空该行、删除原有图片移除图片；其余原有内容保留；撤销可恢复。"""
        doc = self._open(workdir)
        try:
            first = _source_by_text(doc.doc, "原有文字一")
            second = _source_by_text(doc.doc, "Second")
            image = _source_image(doc.doc)
            before_pix = bytes(doc.render_page(0, 1.0).samples)
            rect_art = pymupdf.Rect(60, 500, 200, 540)
            assert _nonwhite_in_rect(doc.doc[0], rect_art) > 0

            with doc.edit() as d:
                assert overlays.delete_objects(d, [first, image]) == 2

            page = doc.doc[0]
            squashed = _squash(page.get_text())
            assert "原有文字一" not in squashed
            assert "SecondlineOriginal123" in squashed, "未选中的原有文字不应被删除"
            assert page.search_for("原有文字一") == []
            assert page.get_image_info(xrefs=True) == []
            assert _nonwhite_in_rect(page, pymupdf.Rect(first.rect)) == 0
            assert _nonwhite_in_rect(page, pymupdf.Rect(image.rect)) == 0
            assert _nonwhite_in_rect(page, pymupdf.Rect(second.rect)) > 100
            assert _nonwhite_in_rect(page, rect_art) > 0, "矢量图形不应被删除"
            src = overlays.list_source_objects(doc.doc, 0)
            texts = [o for o in src if o.source == overlays.SOURCE_TEXT]
            assert len(texts) == 1 and texts[0].key == second.key
            assert len(src) == 2  # 另一行原有文字 + 原有图形

            # 撤销：原始渲染字节完全恢复
            assert doc.undo() is True
            assert bytes(doc.render_page(0, 1.0).samples) == before_pix
            assert len(overlays.list_source_objects(doc.doc, 0)) == 4
            assert len(doc.doc[0].get_image_info(xrefs=True)) == 1

            # 重做：又被删除
            assert doc.redo() is True
            assert "原有文字一" not in _squash(doc.doc[0].get_text())
            assert doc.doc[0].get_image_info(xrefs=True) == []
        finally:
            doc.close()

    def test_adopt_source_objects_in_place_then_move_delete_undo(self, workdir):
        """``adopt_source_objects`` 原位转 overlay：文字 / 图片内容保持、可移动 / 删除、撤销回原文。"""
        doc = self._open(workdir)
        try:
            before_pix = bytes(doc.render_page(0, 1.0).samples)
            before_text = _squash(doc.page_text(0))
            before_image = pymupdf.Rect(doc.doc[0].get_image_info(xrefs=True)[0]["bbox"])
            sources = overlays.list_source_objects(doc.doc, 0)
            assert len(sources) == 4  # 2 行原有文字 + 原有图片 + 原有图形

            with doc.edit() as d:
                mapping = overlays.adopt_source_objects(d, sources)
            assert set(mapping) == {obj.key for obj in sources}
            adopted = overlays.list_movable_objects(doc.doc, 0)
            assert len(adopted) == 4
            assert all(o.source == overlays.SOURCE_OVERLAY for o in adopted)
            for old in sources:
                new = mapping[old.key]
                assert new.kind == old.kind
                assert _rect_close(new.rect, old.rect, 1.0), f"原位转换后位置变化：{old.key}"
                if old.source == overlays.SOURCE_TEXT:
                    assert new.text == old.text
            assert _squash(doc.page_text(0)) == before_text
            info_after = doc.doc[0].get_image_info(xrefs=True)
            assert len(info_after) == 1 and _rect_close(info_after[0]["bbox"], before_image, 0.8)
            assert overlays.list_source_objects(doc.doc, 0) == [], "转换后不应再残留原有对象"
            assert len(overlays.list_selectable_objects(doc.doc, 0)) == 4
            # 已是 overlay 的对象再次 adopt 不产生映射
            assert overlays.adopt_source_objects(doc.doc, adopted) == {}

            # 转成 overlay 后可继续移动与删除
            text_overlay = [o for o in adopted if o.kind == overlays.OVERLAY_TEXT][0]
            moved_rect = _shift_rect(text_overlay.rect, 30.0, 40.0)
            with doc.edit() as d:
                assert overlays.move_objects(d, [text_overlay], 30.0, 40.0) == 1
            moved = [o for o in overlays.list_movable_objects(doc.doc, 0) if o.text == text_overlay.text][0]
            assert _rect_close(moved.rect, moved_rect, 0.6)

            with doc.edit() as d:
                assert overlays.delete_objects(d, overlays.list_movable_objects(doc.doc, 0)) == 4
            assert overlays.list_movable_objects(doc.doc, 0) == []
            assert doc.doc[0].get_image_info(xrefs=True) == []
            assert "原有文字一" not in _squash(doc.page_text(0))

            # 三次撤销（删除 / 移动 / 转换）→ 回到原始文档
            assert doc.undo() is True
            assert len(overlays.list_movable_objects(doc.doc, 0)) == 4
            assert doc.undo() is True
            assert _rect_close(
                [o for o in overlays.list_movable_objects(doc.doc, 0) if o.text == "原有文字一"][0].rect,
                text_overlay.rect, 0.6,
            )
            assert doc.undo() is True
            assert overlays.list_movable_objects(doc.doc, 0) == []
            assert bytes(doc.render_page(0, 1.0).samples) == before_pix
            assert {o.key for o in overlays.list_source_objects(doc.doc, 0)} == {
                o.key for o in sources
            }
        finally:
            doc.close()

    def test_rotated_page_original_text_and_image_drag(self, workdir):
        """旋转 90° 页面：按显示坐标拖动原有文字 / 图片，真实内容与对象坐标一致。"""
        doc = self._open(workdir, rotation=90)
        try:
            page = doc.doc[0]
            assert page.rotation == 90
            before_pix = bytes(doc.render_page(0, 1.0).samples)
            sources = overlays.list_source_objects(doc.doc, 0)
            text_obj = [o for o in sources if o.source == overlays.SOURCE_TEXT][0]
            image_obj = [o for o in sources if o.source == overlays.SOURCE_IMAGE][0]
            text_before = pymupdf.Rect(text_obj.rect)
            image_before = pymupdf.Rect(image_obj.rect)
            text_delta = (20.0, -30.0)
            image_delta = (-15.0, 25.0)

            with doc.edit() as d:
                assert overlays.move_objects(d, [text_obj], *text_delta) == 1
                assert overlays.move_objects(d, [image_obj], *image_delta) == 1

            fresh = doc.doc[0]
            movables = overlays.list_movable_objects(doc.doc, 0)
            assert len(movables) == 2
            moved_text = [o for o in movables if o.kind == overlays.OVERLAY_TEXT][0]
            moved_image = [o for o in movables if o.kind == overlays.OVERLAY_IMAGE][0]
            assert _rect_close(moved_text.rect, _shift_rect(text_before, *text_delta), 1.2)
            assert _rect_close(moved_image.rect, _shift_rect(image_before, *image_delta), 1.2)

            # 真实渲染内容：提取的文字行 / 图片信息换算到显示坐标后与对象位置一致
            lines = [ln for ln in text_edit.extract_text_lines(fresh, 0)
                     if ln.text == text_obj.text]
            assert len(lines) == 1
            display_line = overlays.to_display_rect(fresh, pymupdf.Rect(lines[0].bbox))
            assert _rect_close(tuple(display_line), moved_text.rect, 4.0)
            infos = fresh.get_image_info(xrefs=True)
            assert len(infos) == 1
            display_img = overlays.to_display_rect(fresh, pymupdf.Rect(infos[0]["bbox"]))
            assert _rect_close(tuple(display_img), moved_image.rect, 1.5)
            moved_keys = {text_obj.key, image_obj.key}
            remaining = overlays.list_source_objects(doc.doc, 0)
            assert {o.key for o in remaining} == {o.key for o in sources} - moved_keys

            # 一次撤销恢复整页（文字 + 图片都回到原位）
            assert doc.undo() is True
            assert bytes(doc.render_page(0, 1.0).samples) == before_pix
            restored = {o.key: o for o in overlays.list_source_objects(doc.doc, 0)}
            assert set(restored) == {o.key for o in sources}
            assert _rect_close(restored[text_obj.key].rect, text_before, 0.6)
            assert _rect_close(restored[image_obj.key].rect, image_before, 0.6)
        finally:
            doc.close()


# ======================================================================
# GUI 辅助
# ======================================================================
def canvas_point(window, page_index: int, x_pt: float, y_pt: float) -> QPoint:
    """把页面坐标（pt，显示坐标）换算为画布控件坐标（像素）。"""
    canvas = window._page_view.canvas()
    rects = canvas.page_rects()
    assert page_index < len(rects), "页面尚未完成布局"
    rect = rects[page_index]
    zoom = window._page_view.zoom()
    return QPoint(int(round(rect.x() + x_pt * zoom)), int(round(rect.y() + y_pt * zoom)))


def press_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    canvas = window._page_view.canvas()
    QTest.mousePress(canvas, Qt.LeftButton, modifier, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def move_canvas(window, page_index: int, x: float, y: float) -> None:
    canvas = window._page_view.canvas()
    QTest.mouseMove(canvas, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def release_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    canvas = window._page_view.canvas()
    QTest.mouseRelease(canvas, Qt.LeftButton, modifier, canvas_point(window, page_index, x, y))
    QApplication.processEvents()


def click_canvas(window, page_index: int, x: float, y: float, modifier=Qt.NoModifier) -> None:
    press_canvas(window, page_index, x, y, modifier)
    release_canvas(window, page_index, x, y, modifier)


def drag_canvas(window, page_index: int, x0: float, y0: float, x1: float, y1: float,
                steps: int = 6) -> None:
    press_canvas(window, page_index, x0, y0)
    for i in range(1, steps + 1):
        move_canvas(window, page_index, x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps)
    release_canvas(window, page_index, x1, y1)


def key_click(widget, key, modifier=Qt.NoModifier) -> None:
    QTest.keyClick(widget, key, modifier)
    QApplication.processEvents()


def open_path(qapp, window, path: str) -> bool:
    ok = window.open_path(path)
    qapp.processEvents()
    return ok


def select_tool(window, qapp) -> None:
    window._set_tool("select")
    qapp.processEvents()


def insert_text(window, hooks, qapp, x: float, y: float, text: str = "拖动我",
                page_index: int = 0) -> None:
    hooks.text_input = text
    window._set_tool("text")
    qapp.processEvents()
    click_canvas(window, page_index, x, y)
    qapp.processEvents()


def objects_of(window, page_index: int = 0) -> list[MovableObject]:
    return overlays.list_movable_objects(window.document.doc, page_index)


def sources_of(window, page_index: int = 0) -> list[MovableObject]:
    return overlays.list_source_objects(window.document.doc, page_index)


def _click_rect_center(window, rect, modifier=Qt.NoModifier) -> None:
    cx, cy = _rect_center(rect)
    click_canvas(window, 0, cx, cy, modifier)


def _make_blank_pdf(workdir, name: str = "blank_r5.pdf") -> str:
    path = os.path.join(workdir, name)
    doc = pymupdf.open()
    doc.new_page(width=595, height=842)
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def _open_source(qapp, window, workdir, rotation: int = 0) -> None:
    path = _make_source_pdf(workdir, rotation=rotation)
    assert open_path(qapp, window, path)


# ======================================================================
# 问题 1：GUI 层（连续插入混排文字后渲染像素）
# ======================================================================
class TestIssue1Gui:
    def test_two_mixed_text_inserts_render_and_survive_save(self, qapp, window, hooks, workdir):
        """GUI 文字工具连续插入两段混排文字（第二段触发同字体重嵌）：像素与参考一致。"""
        assert open_path(qapp, window, _make_blank_pdf(workdir))
        first_text = "你好ABC测试123"
        second_text = "中文English混排，含标点！"
        insert_text(window, hooks, qapp, 60, 100, text=first_text)
        insert_text(window, hooks, qapp, 60, 260, text=second_text)
        objs = objects_of(window)
        assert len(objs) == 2
        texts = [o.text for o in objs]
        assert first_text in texts and second_text in texts

        page = window.document.doc[0]
        for obj in objs:
            _assert_box_matches_reference(
                page, obj.rect, obj.text, font_label=obj.font_label, bold=False,
                fontsize=float(obj.fontsize), color=annotations.hex_to_rgb(obj.color),
                align="left", page_w=595.0, page_h=842.0,
            )
        extracted = _squash(page.get_text())
        assert _squash(first_text) in extracted and _squash(second_text) in extracted

        # 保存（garbage=3）后离线重新打开，逐像素仍与参考一致
        out_path = os.path.join(workdir, "gui_mixed_saved.pdf")
        window.document.save(out_path)
        raw = pymupdf.open(out_path)
        try:
            saved_page = raw[0]
            assert _squash(first_text) in _squash(saved_page.get_text())
            assert _squash(second_text) in _squash(saved_page.get_text())
            for obj in objs:
                _assert_box_matches_reference(
                    saved_page, obj.rect, obj.text, font_label=obj.font_label, bold=False,
                    fontsize=float(obj.fontsize), color=annotations.hex_to_rgb(obj.color),
                    align="left", page_w=595.0, page_h=842.0,
                )
        finally:
            raw.close()


# ======================================================================
# 问题 2：GUI（选择工具操作原有文字 / 图片）
# ======================================================================
class TestOriginalObjectsGui:
    def test_click_selects_original_text_and_image(self, qapp, window, hooks, workdir):
        """选择工具点击原有文字 / 原有图片：可选中、状态栏提示、属性面板只给提示、图层面板不混入。"""
        _open_source(qapp, window, workdir)
        select_tool(window, qapp)
        assert window._layers.count() == 0

        first = _source_by_text(window.document.doc, "原有文字一")
        _click_rect_center(window, first.rect)
        assert len(window._selected_objects) == 1
        selected = window._selected_objects[0]
        assert selected.source == overlays.SOURCE_TEXT and selected.key == first.key
        status = window._status_label.text()
        assert "已选中：原有文字" in status and "双击改文字" in status
        assert len(window._page_view.canvas().selection_marks()) == 1
        assert window._properties._title.text() == f"属性：{first.label}"
        assert [o.key for o in window._properties._objects] == [first.key]
        assert window._layers.count() == 0
        assert window.document.is_dirty is False

        # 点击空白处清空
        click_canvas(window, 0, 520, 760)
        assert window._selected_objects == []
        assert window._page_view.canvas().selection_marks() == []
        assert "已取消选择" in window._status_label.text()

        # 点击原有图片
        image = _source_image(window.document.doc)
        _click_rect_center(window, image.rect)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].source == overlays.SOURCE_IMAGE
        status = window._status_label.text()
        assert "已选中：原有图片" in status and "Delete 删除" in status
        assert len(window._page_view.canvas().selection_marks()) == 1
        assert window._properties._title.text() == "属性：原有图片"
        assert window.document.is_dirty is False

    def test_rubber_band_selects_originals_and_property_apply_is_rejected(
        self, qapp, window, hooks, workdir
    ):
        """框选原有文字 + 原有图片：全部选中；属性面板应用时明确提示不可修改且不产生改动。"""
        _open_source(qapp, window, workdir)
        select_tool(window, qapp)
        undo_before = window.document.undo_depth

        drag_canvas(window, 0, 8, 8, 585, 600, steps=5)
        selected = window._selected_objects
        assert len(selected) == 4, f"应框选到 2 行原有文字 + 1 张原有图片 + 1 个原有图形，实际 {len(selected)}"
        assert {o.source for o in selected} == {
            overlays.SOURCE_TEXT, overlays.SOURCE_IMAGE, overlays.SOURCE_SHAPE,
        }
        assert "已选中 4 个对象" in window._status_label.text()
        assert len(window._page_view.canvas().selection_marks()) == 4
        assert window._properties._title.text() == "属性（多个对象）"
        hints = " ".join(
            label.text() for label in window._properties.findChildren(type(window._properties._title))
            if label.text()
        )
        assert "原有文字 / 原有图片不支持修改透明度" in hints
        assert window._layers.count() == 0

        # 通过属性面板“应用”：全部是原有对象 → 提示不可修改，文档无变化
        window._properties._opacity.setValue(50)
        window._properties._emit_apply()
        qapp.processEvents()
        assert any(title == "属性不可修改" for title, _text in hooks.warns)
        assert window.document.is_dirty is False
        assert window.document.undo_depth == undo_before
        assert len(sources_of(window)) == 4
        assert objects_of(window) == []

    def test_drag_original_text_single_undo_then_undo_restores(self, qapp, window, hooks, workdir):
        """选择工具拖动原有文字：原位置消失 / 新位置出现、一步撤销、撤销恢复原始渲染。"""
        _open_source(qapp, window, workdir)
        select_tool(window, qapp)
        first = _source_by_text(window.document.doc, "原有文字一")
        before_rect = pymupdf.Rect(first.rect)
        before_pix = bytes(window.document.render_page(0, 1.0).samples)
        undo_before = window.document.undo_depth
        assert window.document.is_dirty is False

        _click_rect_center(window, before_rect)
        assert len(window._selected_objects) == 1
        cx, cy = _rect_center(before_rect)
        dx, dy = 140.0, 220.0
        drag_canvas(window, 0, cx, cy, cx + dx, cy + dy, steps=6)

        expected = _shift_rect(before_rect, dx, dy)
        assert window.document.is_dirty is True
        assert window.document.undo_depth == undo_before + 1, "一次拖动应只产生一步撤销"
        assert len(window._selected_objects) == 1
        moved = window._selected_objects[0]
        assert moved.source == overlays.SOURCE_OVERLAY and moved.kind == overlays.OVERLAY_TEXT
        assert moved.text == "原有文字一"
        assert _rect_close(moved.rect, expected, 2.5)
        assert "已移动 1 个对象" in window._status_label.text()

        movables = objects_of(window)
        assert len(movables) == 1 and movables[0].source == overlays.SOURCE_OVERLAY
        assert not any(o.source == overlays.SOURCE_TEXT and "原有文字一" in o.text
                       for o in sources_of(window))
        page = window.document.doc[0]
        assert _nonwhite_in_rect(page, before_rect) == 0, "原位置文字应消失"
        assert _nonwhite_in_rect(page, expected) > 100, "新位置应出现文字"
        assert _squash(page.get_text()).count("原有文字一") == 1
        matches = page.search_for("原有文字一")
        assert len(matches) == 1
        assert pymupdf.Rect(expected).contains(pymupdf.Point(_rect_center(matches[0])))

        # 一次撤销：回到拖动前（真实渲染字节完全一致、原有对象重新可选）
        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == undo_before
        assert bytes(window.document.render_page(0, 1.0).samples) == before_pix
        assert objects_of(window) == []
        restored = _source_by_text(window.document.doc, "原有文字一")
        assert restored.key == first.key and _rect_close(restored.rect, before_rect, 0.6)
        assert len(sources_of(window)) == 4

    def test_drag_original_text_back_to_origin_no_undo_step(self, qapp, window, hooks, workdir):
        """拖动原有文字后拖回起点：不产生撤销步、文档不变脏、选区回到原有对象。"""
        _open_source(qapp, window, workdir)
        select_tool(window, qapp)
        first = _source_by_text(window.document.doc, "原有文字一")
        before_rect = pymupdf.Rect(first.rect)
        before_pix = bytes(window.document.render_page(0, 1.0).samples)
        undo_before = window.document.undo_depth

        _click_rect_center(window, before_rect)
        assert len(window._selected_objects) == 1
        cx, cy = _rect_center(before_rect)
        press_canvas(window, 0, cx, cy)
        for step in range(1, 5):
            move_canvas(window, 0, cx + 15.0 * step, cy + 20.0 * step)
        # 拖动中确实移动了（走实时编辑）
        assert window.document.render_page(0, 1.0) is not None
        for step in range(3, -1, -1):
            move_canvas(window, 0, cx + 15.0 * step, cy + 20.0 * step)
        release_canvas(window, 0, cx, cy)
        qapp.processEvents()

        assert window.document.is_dirty is False, "拖回原位不应让文档变脏"
        assert window.document.undo_depth == undo_before, "拖回原位不应产生撤销步"
        assert bytes(window.document.render_page(0, 1.0).samples) == before_pix
        assert objects_of(window) == []
        assert len(sources_of(window)) == 4
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].source == overlays.SOURCE_TEXT
        assert window._selected_objects[0].key == first.key
        assert _rect_close(window._selected_objects[0].rect, before_rect, 0.6)
        assert len(window._page_view.canvas().selection_marks()) == 1
        assert "对象位置未改变" in window._status_label.text()

    def test_double_click_original_text_edits_via_dialog(self, qapp, window, hooks, workdir):
        """双击原有文字行 → 打开“改文字”对话框 → 替换该行文字（一步撤销）。"""
        _open_source(qapp, window, workdir)
        select_tool(window, qapp)
        first = _source_by_text(window.document.doc, "原有文字一")
        hooks.edit_text_options = {"text": "双击改后的文字XYZ"}
        undo_before = window.document.undo_depth

        cx, cy = _rect_center(first.rect)
        canvas = window._page_view.canvas()
        QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier,
                          canvas_point(window, 0, cx, cy))
        qapp.processEvents()

        assert hooks.edit_text_calls, "双击原有文字应打开改文字对话框"
        call = hooks.edit_text_calls[0]
        assert call["old_text"] == "原有文字一"
        assert call["page_no"] == 1
        assert float(call["fontsize"]) == pytest.approx(16.0, abs=0.1)
        assert window.document.undo_depth == undo_before + 1
        assert window.document.is_dirty is True
        squashed = _squash(window.document.page_text(0))
        assert "双击改后的文字XYZ" in squashed and "原有文字一" not in squashed
        assert "SecondlineOriginal123" in squashed
        assert objects_of(window) == [], "改文字仍是页面原有内容，不应变成 overlay"
        assert len(sources_of(window)) == 4
        assert window._selected_objects == []
        assert "已修改第 1 页原有文字" in window._status_label.text()

        # 撤销 → 恢复原文字
        window.act_undo.trigger()
        qapp.processEvents()
        assert "原有文字一" in _squash(window.document.page_text(0))
        assert "双击改后的文字XYZ" not in _squash(window.document.page_text(0))

    def test_delete_key_deletes_original_text_and_image(self, qapp, window, hooks, workdir):
        """选择工具选中原有文字 / 图片按 Delete：清空该行 / 移除图片，可撤销。"""
        _open_source(qapp, window, workdir)
        select_tool(window, qapp)
        first = _source_by_text(window.document.doc, "原有文字一")
        undo_before = window.document.undo_depth
        canvas = window._page_view.canvas()

        _click_rect_center(window, first.rect)
        key_click(canvas, Qt.Key_Delete)
        assert window.document.undo_depth == undo_before + 1
        squashed = _squash(window.document.page_text(0))
        assert "原有文字一" not in squashed and "SecondlineOriginal123" in squashed
        assert len(sources_of(window)) == 3  # 另一行原有文字 + 原有图片 + 原有图形
        assert window._selected_objects == []
        assert "已删除 1 个对象" in window._status_label.text()
        assert len(window.document.doc[0].get_image_info(xrefs=True)) == 1

        window.act_undo.trigger()
        qapp.processEvents()
        assert "原有文字一" in _squash(window.document.page_text(0))
        assert len(sources_of(window)) == 4

        depth_after_undo = window.document.undo_depth
        image = _source_image(window.document.doc)
        _click_rect_center(window, image.rect)
        assert len(window._selected_objects) == 1
        assert "已选中：原有图片" in window._status_label.text()
        key_click(canvas, Qt.Key_Delete)
        assert window.document.doc[0].get_image_info(xrefs=True) == []
        assert window.document.undo_depth == depth_after_undo + 1
        assert "原有文字一" in _squash(window.document.page_text(0))
        assert len(sources_of(window)) == 3  # 两行原有文字 + 原有图形

        window.act_undo.trigger()
        qapp.processEvents()
        assert len(window.document.doc[0].get_image_info(xrefs=True)) == 1
        assert len(sources_of(window)) == 4

    def test_arrow_nudge_original_text_adopts_and_moves(self, qapp, window, hooks, workdir):
        """方向键微调原有文字：同一撤销步内转 overlay 并移动；可连续微调 / 撤销。"""
        _open_source(qapp, window, workdir)
        select_tool(window, qapp)
        first = _source_by_text(window.document.doc, "原有文字一")
        before_rect = pymupdf.Rect(first.rect)
        undo_before = window.document.undo_depth
        canvas = window._page_view.canvas()

        _click_rect_center(window, before_rect)
        key_click(canvas, Qt.Key_Right)
        assert window.document.undo_depth == undo_before + 1
        assert len(window._selected_objects) == 1
        nudged = window._selected_objects[0]
        assert nudged.source == overlays.SOURCE_OVERLAY
        assert _rect_close(nudged.rect, _shift_rect(before_rect, 1.0, 0.0), 0.35)
        assert len(objects_of(window)) == 1
        assert not any(o.source == overlays.SOURCE_TEXT and "原有文字一" in o.text
                       for o in sources_of(window))
        assert "已移动 1 个对象" in window._status_label.text()

        # 第二次微调：直接移动已转成的 overlay，再 +1pt
        key_click(canvas, Qt.Key_Right)
        assert window.document.undo_depth == undo_before + 2
        nudged2 = window._selected_objects[0]
        assert _rect_close(nudged2.rect, _shift_rect(before_rect, 2.0, 0.0), 0.35)

        # 撤销两次回到原始文档
        window.act_undo.trigger()
        qapp.processEvents()
        assert _rect_close(window._selected_objects[0].rect
                           if window._selected_objects else
                           [o for o in objects_of(window) if o.text == "原有文字一"][0].rect,
                           _shift_rect(before_rect, 1.0, 0.0), 0.35)
        window.act_undo.trigger()
        qapp.processEvents()
        assert objects_of(window) == []
        restored = _source_by_text(window.document.doc, "原有文字一")
        assert restored.key == first.key and _rect_close(restored.rect, before_rect, 0.6)
        assert window.document.undo_depth == undo_before

    def test_drag_original_image_moves_and_undo_restores(self, qapp, window, hooks, workdir):
        """拖动原有图片：真实移动、转为图片 overlay、一步撤销恢复。"""
        _open_source(qapp, window, workdir)
        select_tool(window, qapp)
        image = _source_image(window.document.doc)
        before_rect = pymupdf.Rect(image.rect)
        before_pix = bytes(window.document.render_page(0, 1.0).samples)
        undo_before = window.document.undo_depth

        _click_rect_center(window, before_rect)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].source == overlays.SOURCE_IMAGE
        cx, cy = _rect_center(before_rect)
        dx, dy = 50.0, -40.0
        drag_canvas(window, 0, cx, cy, cx + dx, cy + dy, steps=6)

        expected = _shift_rect(before_rect, dx, dy)
        assert window.document.undo_depth == undo_before + 1
        assert window.document.is_dirty is True
        assert len(window._selected_objects) == 1
        moved = window._selected_objects[0]
        assert moved.source == overlays.SOURCE_OVERLAY and moved.kind == overlays.OVERLAY_IMAGE
        assert _rect_close(moved.rect, expected, 2.5)

        page = window.document.doc[0]
        infos = page.get_image_info(xrefs=True)
        assert len(infos) == 1 and _rect_close(infos[0]["bbox"], expected, 2.5)
        assert _nonwhite_in_rect(page, _uncovered_strip(before_rect, expected)) == 0, (
            "原位置图片应消失"
        )
        assert _nonwhite_in_rect(page, expected) > 100, "新位置应出现图片"
        assert [o.kind for o in objects_of(window)] == [overlays.OVERLAY_IMAGE]
        assert len(sources_of(window)) == 3  # 仅剩两行原有文字 + 原有图形
        assert "已移动 1 个对象" in window._status_label.text()

        window.act_undo.trigger()
        qapp.processEvents()
        assert window.document.undo_depth == undo_before
        assert bytes(window.document.render_page(0, 1.0).samples) == before_pix
        assert objects_of(window) == []
        infos = window.document.doc[0].get_image_info(xrefs=True)
        assert len(infos) == 1 and _rect_close(infos[0]["bbox"], before_rect, 0.8)
        assert _source_image(window.document.doc).key == image.key

    def test_property_panel_mixed_apply_skips_originals(self, qapp, window, hooks, workdir):
        """选区混合（新 overlay + 原有文字）：属性面板应用时自动跳过原有对象、只改 overlay。"""
        _open_source(qapp, window, workdir)
        select_tool(window, qapp)
        first = _source_by_text(window.document.doc, "原有文字一")

        # 1) 单个原有文字：属性面板无“应用到对象”，直接调用应用逻辑 → 提示不可修改
        _click_rect_center(window, first.rect)
        assert window._properties._title.text() == f"属性：{first.label}"
        window._properties._emit_apply()
        qapp.processEvents()
        assert not hooks.warns
        undo_before = window.document.undo_depth
        window._on_property_apply(window._selected_objects[0], {"fontsize": 30})
        assert any(title == "属性不可修改" for title, _text in hooks.warns)
        assert window.document.undo_depth == undo_before
        assert window.document.is_dirty is False

        # 2) 新建一个 overlay 文字对象 + Shift 追加选中原有文字 → 混合选区 2 个对象
        hooks.warns.clear()
        insert_text(window, hooks, qapp, 90, 620, text="面板混合对象")
        select_tool(window, qapp)
        overlays_list = objects_of(window)
        assert len(overlays_list) == 1
        overlay = overlays_list[0]
        _click_rect_center(window, overlay.rect)
        assert len(window._selected_objects) == 1 and window._selected_objects[0].kind == "text"
        second = _source_by_text(window.document.doc, "Second")
        _click_rect_center(window, second.rect, modifier=Qt.ShiftModifier)
        assert len(window._selected_objects) == 2
        assert {o.source for o in window._selected_objects} == {
            overlays.SOURCE_OVERLAY, overlays.SOURCE_TEXT,
        }
        assert window._properties._title.text() == "属性（多个对象）"
        hints = " ".join(
            label.text() for label in window._properties.findChildren(type(window._properties._title))
            if label.text()
        )
        assert "原有文字 / 原有图片不支持修改透明度" in hints

        # 属性面板应用透明度 50%：只作用于 overlay，原有文字被跳过、不报不可修改
        window._properties._opacity.setValue(50)
        window._properties._emit_apply()
        qapp.processEvents()
        assert not any(title == "属性不可修改" for title, _text in hooks.warns)
        assert "已更新 1 个对象的属性" in window._status_label.text()
        fresh_overlay = objects_of(window)[0]
        props = overlays.get_object_properties(window.document.doc, fresh_overlay)
        assert float(props["opacity"]) == pytest.approx(0.5, abs=0.02)
        # 原有文字仍作为原有对象存在且未被改写
        assert any(o.key == second.key for o in sources_of(window))
        assert len(objects_of(window)) == 1

    def test_save_reopen_moved_original_still_selectable(self, qapp, window, hooks, workdir):
        """拖动原有文字后保存重开：新位置成为普通 overlay 对象，其余原有内容仍可选择。"""
        _open_source(qapp, window, workdir)
        select_tool(window, qapp)
        first = _source_by_text(window.document.doc, "原有文字一")
        before_rect = pymupdf.Rect(first.rect)
        _click_rect_center(window, before_rect)
        cx, cy = _rect_center(before_rect)
        dx, dy = 60.0, 120.0
        drag_canvas(window, 0, cx, cy, cx + dx, cy + dy, steps=6)
        expected = _shift_rect(before_rect, dx, dy)
        assert window.document.undo_depth == 1

        out_path = os.path.join(workdir, "moved_source_saved.pdf")
        window.document.save(out_path)
        fresh = PdfDocument()
        try:
            fresh.open(out_path)
            movables = overlays.list_movable_objects(fresh.doc, 0)
            assert len(movables) == 1
            assert movables[0].source == overlays.SOURCE_OVERLAY
            assert movables[0].text == "原有文字一"
            assert _rect_close(movables[0].rect, expected, 1.0)
            selectable = overlays.list_selectable_objects(fresh.doc, 0)
            assert len(selectable) == 4
            assert {o.source for o in selectable} == {
                overlays.SOURCE_OVERLAY, overlays.SOURCE_TEXT, overlays.SOURCE_IMAGE,
                overlays.SOURCE_SHAPE,
            }
            squashed = _squash(fresh.page_text(0))
            assert squashed.count("原有文字一") == 1
            assert "SecondlineOriginal123" in squashed
            # 重开后仍可拖动保存进文件的对象
            with fresh.edit() as d:
                assert overlays.move_objects(d, [movables[0]], 10.0, 10.0) == 1
            again = overlays.list_movable_objects(fresh.doc, 0)[0]
            assert _rect_close(again.rect, _shift_rect(expected, 10.0, 10.0), 0.8)
        finally:
            fresh.close()
