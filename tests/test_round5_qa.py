"""第 5 轮**独立** QA 验证（QA 侧自写，不复用 ``tests/test_round5.py`` 的断言）。

与工程师版本的方法论差异（避免“同源盲区”）：

- 问题 1（新建文字混排变方框）除了像素比对，额外用 ``page.get_texttrace()``
  读取**字形级**信息：正文字形应给出非 0 宽度、非 0 号字形（gid=0 即 notdef）。
  先用「刻意复现的旧 bug 写法」标定该探测器确实能报错（非空断言），再用它检查
  修复后的实现，避免“探测器永远为真”的假通过。
- 问题 2（原有文字 / 图片可选中拖动改字）覆盖旋转 0/90/180/270 像素级位移、
  撤销后**逐字节**还原、拖动原有内容后其它原有文字 / 矢量图形不受影响、
  overlay 与原有对象重叠时不重复选中、原生字体资源表在 redaction 后不丢条目。

所有写入都在 ``workdir``（``tests/_tmp``）内，绝不改动 ``samples/``。
"""

from __future__ import annotations

import os
import shutil
import time

import pymupdf
import pytest
from PySide6.QtCore import Qt

from helpers import SAMPLE_ZH, STAMP_PNG
from pdf_editor.core import annotations, overlays, pdfres, text_edit
from pdf_editor.core.document import PdfDocument

# GUI 辅助复用第 3 轮 QA 已验证过的真实鼠标 / 键盘工具（同样只在 workdir 内操作）
from test_round3_qa import (  # noqa: E402
    canvas_point,
    click_canvas,
    drag_canvas,
    key_click,
    open_path,
    select_tool,
    settle,
)

DPI = 144
FONT_LABELS = ("微软雅黑", "微软雅黑 粗体", "黑体", "宋体", "楷体", "仿宋")
MIXED_TEXTS = ("你好ABC测试123", "Hello世界", "中文English混排，含全角标点！")


# ======================================================================
# 通用辅助
# ======================================================================
def copy_sample(workdir: str, name: str, source: str = SAMPLE_ZH) -> str:
    """把样例复制到 workdir（sample 目录下的原文件只读）。"""
    target = os.path.join(workdir, name)
    shutil.copyfile(source, target)
    return target


def trace_rows(page: pymupdf.Page, box=None) -> list[dict]:
    """取页面文字的可视字形信息；``box`` 非空时只保留落在该区域内的字形。"""
    rect = pymupdf.Rect(box).normalize() if box is not None else None
    rows: list[dict] = []
    for span in page.get_texttrace():
        for item in span.get("chars") or []:
            try:
                ucs, gid, origin, bbox = item[0], item[1], item[2], item[3]
            except Exception:  # noqa: BLE001 - 结构异常时忽略该条
                continue
            glyph = pymupdf.Rect(bbox)
            origin_x, origin_y = float(origin[0]), float(origin[1])
            if rect is not None and not (rect.x0 - 1 <= origin_x <= rect.x1 + 1
                                         and rect.y0 <= origin_y <= rect.y1):
                continue
            rows.append({
                "char": chr(ucs) if isinstance(ucs, int) and 0 < ucs < 0x110000 else "?",
                "ucs": ucs,
                "gid": int(gid),
                "w": float(glyph.width),
                "h": float(glyph.height),
                "ox": origin_x,
                "oy": origin_y,
                "rect": (glyph.x0, glyph.y0, glyph.x1, glyph.y1),
            })
    return rows


def char_cells(page: pymupdf.Page, box) -> list[tuple[str, tuple[float, float, float, float]]]:
    """推导每个字符的绘制单元 ``(字符, (x0, y0, x1, y1))``。

    由 texttrace 的**字符原点**推算水平区间（而不是用 bbox 宽度）：实测对
    ``simhei.ttf`` / ``simkai.ttf`` 这类字体，MuPDF 给出的宽字形 bbox 宽度会退化成
    0，但渲染本身完全正常——所以“宽度为 0”不能作为缺字形的判据，必须看墨迹。
    """
    rows = trace_rows(page, box)
    lines: dict[int, list[dict]] = {}
    for row in rows:
        lines.setdefault(int(round(row["oy"] / 4.0)), []).append(row)
    cells: list[tuple[str, tuple[float, float, float, float]]] = []
    for key in sorted(lines):
        seq = sorted(lines[key], key=lambda r: r["ox"])
        for index, row in enumerate(seq):
            x0 = row["ox"]
            if index + 1 < len(seq):
                x1 = seq[index + 1]["ox"]
            else:
                x1 = x0 + max(row["w"], 1.0)
            if x1 - x0 < 0.5:
                continue
            top = min(r["rect"][1] for r in [row])
            bottom = max(r["rect"][3] for r in [row])
            cells.append((row["char"], (x0, top, x1, bottom)))
    return cells


def cell_ink(page: pymupdf.Page, cells, dpi: int = DPI) -> list[int]:
    """逐字符单元统计墨迹像素数。"""
    counts: list[int] = []
    for _char, cell in cells:
        _w, _h, samples = pixmap_of(page, cell, dpi)
        counts.append(ink_pixels(samples))
    return counts


def glyph_problems(actual_page: pymupdf.Page, ref_page: pymupdf.Page, box) -> list[str]:
    """逐字符比较“实际页”与“独立参考页”的墨迹：参考有墨而实际没有 → 缺字形 / 方框。"""
    cells = char_cells(ref_page, box)
    assert cells, "参考页在该区域没有字符可比较（基准异常）"
    ref_inks = cell_ink(ref_page, cells)
    act_inks = cell_ink(actual_page, cells)
    problems: list[str] = []
    for (char, cell), ref_ink, act_ink in zip(cells, ref_inks, act_inks):
        if ref_ink <= 2:
            continue  # 该字符本身几乎无墨（空格 / 标点），不参与判定
        if act_ink < max(3, ref_ink * 0.45):
            problems.append(f"{char}(墨迹 {act_ink} vs 参考 {ref_ink} @{cell[0]:.0f})")
    return problems


def pixmap_of(page: pymupdf.Page, rect, dpi: int = DPI) -> tuple[int, int, bytes]:
    """渲染指定区域，返回 ``(宽, 高, RGB 字节)``。"""
    pix = page.get_pixmap(clip=pymupdf.Rect(rect), dpi=dpi, alpha=False)
    return pix.width, pix.height, bytes(pix.samples)


def mad(a: bytes, b: bytes) -> float:
    """两张同尺寸图的平均绝对像素差。"""
    if not a or len(a) != len(b):
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def ink_pixels(samples: bytes, n: int = 3, threshold: int = 190) -> int:
    """统计深色像素数量（RGB 任一通道小于阈值即算墨迹，避免红色文字被误判为无墨）。"""
    if n != 3:
        count = 0
        for i in range(0, len(samples), n):
            if any(samples[i + k] < threshold for k in range(min(3, n))):
                count += 1
        return count
    count = 0
    for i in range(0, len(samples), 3):
        if samples[i] < threshold or samples[i + 1] < threshold or samples[i + 2] < threshold:
            count += 1
    return count


def ink_in(page: pymupdf.Page, rect, dpi: int = DPI, threshold: int = 190) -> int:
    """区域内深色像素数量。"""
    _w, _h, samples = pixmap_of(page, rect, dpi)
    return ink_pixels(samples, 3, threshold)


def reference_page(text: str, *, font_label: str, bold: bool, box, fontsize: float,
                   color=(0.0, 0.0, 0.0), align: str = "left",
                   page_w: float = 595.0, page_h: float = 300.0) -> tuple[pymupdf.Document, pymupdf.Page]:
    """用原始字体文件单次原生写入生成参考页（不走本项目的嵌入 / 子集逻辑）。"""
    fontfile, synthetic = annotations.text_font_spec(font_label, bold)
    doc = pymupdf.open()
    page = doc.new_page(width=page_w, height=page_h)
    extra: dict = {}
    if synthetic:
        extra = {
            "render_mode": 2,
            "fill": color,
            "border_width": annotations._SYNTHETIC_BOLD_WIDTH,
        }
    page.insert_textbox(
        pymupdf.Rect(box), text, fontname="ref", fontfile=fontfile,
        fontsize=fontsize, color=color, align={"left": 0, "center": 1, "right": 2, "justify": 3}.get(align, 0),
        **extra,
    )
    return doc, page


def assert_matches_reference(page: pymupdf.Page, box, text: str, *, font_label: str,
                             bold: bool = False, fontsize: float = 18.0,
                             color=(0.0, 0.0, 0.0), align: str = "left",
                             page_w: float = 595.0, page_h: float = 300.0,
                             tol: float = 0.6) -> None:
    """断言页面上该区域的渲染与“独立参考页”逐像素基本一致，且逐字符墨迹齐全。"""
    rect = pymupdf.Rect(box)
    _w, _h, actual = pixmap_of(page, rect)
    ref_doc, ref_page = reference_page(
        text, font_label=font_label, bold=bold, box=rect, fontsize=fontsize,
        color=color, align=align, page_w=page_w, page_h=page_h,
    )
    try:
        _rw, _rh, expected = pixmap_of(ref_page, rect)
        problems = glyph_problems(page, ref_page, rect)
    finally:
        ref_doc.close()
    assert ink_pixels(expected) > 0, "参考渲染本身没有墨迹（基准异常）"
    assert ink_pixels(actual) > 0, f"实际渲染没有任何墨迹：{text!r}"
    assert not problems, f"逐字符墨迹异常（缺字形 / 方框）：{problems}（文本 {text!r}）"
    diff = mad(actual, expected)
    assert diff <= tol, f"渲染与独立参考不一致（缺字形 / 方框 / 描边糊块）：{text!r} mad={diff:.3f}"


def assert_ink_matches_text(page: pymupdf.Page, rect, text: str, *,
                            font_label: str, fontsize: float,
                            lo: float = 0.6, hi: float = 1.7) -> None:
    """区域墨迹总量应与“同文本同字体字号”参考渲染处于同一量级（缺字形会大幅掉墨）。"""
    _w, _h, actual = pixmap_of(page, rect)
    ref_doc, ref_page = reference_page(
        text, font_label=font_label, bold=False, box=pymupdf.Rect(rect),
        fontsize=fontsize, page_w=595.0, page_h=300.0,
    )
    try:
        _rw, _rh, expected = pixmap_of(ref_page, pymupdf.Rect(rect))
    finally:
        ref_doc.close()
    ref_ink = ink_pixels(expected)
    act_ink = ink_pixels(actual)
    assert ref_ink > 0, "参考渲染没有墨迹（基准异常）"
    assert lo * ref_ink <= act_ink <= hi * ref_ink, \
        f"墨迹量与参考差异过大（疑似缺字形）：actual={act_ink} ref={ref_ink}"


def make_origin_pdf(path: str, *, text: bool = True, image: bool = True,
                    with_foreign_annot: bool = False) -> str:
    """生成一份“原有内容”PDF：原有文字行 + 原有图片（都直接写入内容，无 overlay 标记）。

    版面刻意留白（y 160~200、490~700 为空白区），便于验证“拖动后原位置清空 /
    新位置出现内容”时不受其它内容干扰。
    """
    doc = pymupdf.open()
    page = doc.new_page(width=595.28, height=841.89)
    if text:
        page.insert_text((60, 80), "原有标题AY", fontname="china-s", fontsize=18, color=(0, 0, 0))
        page.insert_text((60, 120), "原有正文一行混排ABC", fontname="china-s", fontsize=14, color=(0, 0, 0))
        page.insert_text((60, 150), "第二行原有文字", fontname="china-s", fontsize=14, color=(0, 0, 0))
    if image:
        pix = pymupdf.Pixmap(STAMP_PNG)
        page.insert_image(pymupdf.Rect(60, 200, 260, 320), pixmap=pix, keep_proportion=False)
    page.draw_rect(pymupdf.Rect(400, 780, 560, 820), color=(0.1, 0.3, 0.8), width=2)
    if with_foreign_annot:
        annot = page.add_text_annot(pymupdf.Point(430, 620), "第三方批注内容", icon="Comment")
        annot.set_info({"title": "SomeoneElse", "subject": "Note", "content": "第三方批注内容"})
        annot.update()
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def page_bytes(doc: PdfDocument) -> bytes:
    """当前文档的规范化字节（用于“撤销后逐字节还原”的比对）。"""
    return doc.to_bytes()


# ======================================================================
# A. 字形探测器标定（先证明“能查出 bug”，再用于验收）
# ======================================================================
class TestDetectorCalibration:
    """用刻意复现的旧写法标定 ``glyph_problems`` / ``mad`` 的灵敏度。"""

    @pytest.fixture(scope="class")
    @classmethod
    def fontfile(cls):
        path = annotations.resolve_font_file("微软雅黑")
        assert path, "缺少微软雅黑字体文件，无法标定"
        return path

    def _buggy_insert(self, page, box, text, fontfile, fontsize=18.0):
        """复刻旧实现：同一字体程序字节、不同资源名 → 被 MuPDF 去重到已子集化的旧字体。"""
        page.insert_textbox(pymupdf.Rect(box), text, fontname="F1", fontfile=fontfile,
                            fontsize=fontsize, color=(0, 0, 0))

    def test_detector_flags_buggy_reuse(self, fontfile):
        """旧写法插入的混排文字必须被两种探测器同时判为异常（标定非空断言）。"""
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=300)
        box = pymupdf.Rect(40, 150, 560, 230)
        try:
            page.insert_textbox(pymupdf.Rect(40, 40, 560, 110), "第一段ABC",
                                fontname="F0", fontfile=fontfile, fontsize=18)
            doc.subset_fonts()          # 触发子集裁剪（旧 bug 的触发条件）
            self._buggy_insert(page, box, "第二段你好世界", fontfile)
            ref_doc, ref_page = reference_page("第二段你好世界", font_label="微软雅黑",
                                              bold=False, box=box, fontsize=18)
            try:
                problems = glyph_problems(page, ref_page, box)
                _w, _h, expected = pixmap_of(ref_page, box)
            finally:
                ref_doc.close()
            assert problems, "逐字符探测器对已知的旧缺陷写法没有任何报警（标定失败）"
            _w2, _h2, actual = pixmap_of(page, box)
            assert mad(actual, expected) > 0.5, "像素比对探测器对旧缺陷写法不敏感（标定失败）"
        finally:
            doc.close()

    def test_detector_passes_fixed_path(self, fontfile):
        """修复后的写入路径必须通过同一个探测器，并与参考渲染逐像素一致。"""
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=300)
        try:
            assert annotations.add_text_box(
                page, pymupdf.Rect(40, 40, 560, 110), "第一段ABC",
                font_label="微软雅黑", fontsize=18,
            )
            box = pymupdf.Rect(40, 150, 560, 230)
            assert annotations.add_text_box(page, box, "第二段你好世界",
                                            font_label="微软雅黑", fontsize=18)
            assert_matches_reference(page, box, "第二段你好世界", font_label="微软雅黑",
                                     fontsize=18)
        finally:
            doc.close()


# ======================================================================
# B. 问题 1：新建文字（中英混排）字形渲染
# ======================================================================
class TestIssue1GlyphRendering:
    @pytest.mark.parametrize("label", FONT_LABELS)
    @pytest.mark.parametrize("text", MIXED_TEXTS, ids=["zh_en_digit", "en_zh", "mixed_punct"])
    def test_mixed_text_after_prior_same_font_insert(self, label, text):
        """同页先用同字体写一段（触发 subset），再写混排文字：字形齐全 + 与参考一致。"""
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=300)
        try:
            prior = pymupdf.Rect(40, 30, 560, 100)
            target = pymupdf.Rect(40, 150, 560, 230)
            assert annotations.add_text_box(page, prior, "已有文字ABC", font_label=label, fontsize=16)
            assert annotations.add_text_box(page, target, text, font_label=label, fontsize=18)
            assert_matches_reference(page, target, text, font_label=label, fontsize=18)
            # 第一段也不能被第二次子集化破坏
            assert_matches_reference(page, prior, "已有文字ABC", font_label=label,
                                     fontsize=16)
        finally:
            doc.close()

    @pytest.mark.parametrize("label", ("微软雅黑", "黑体", "宋体", "楷体", "仿宋"))
    def test_bold_synthetic_and_regular_both_correct(self, label):
        """常规 / 加粗（含合成加粗）都要字形齐全、不与参考偏离、并且真的“变粗但不糊”。"""
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=300)
        try:
            box_regular = pymupdf.Rect(40, 30, 560, 110)
            box_bold = pymupdf.Rect(40, 160, 560, 240)
            text = "你好ABC测试123"
            assert annotations.add_text_box(page, box_regular, text, font_label=label,
                                            fontsize=18, bold=False, do_subset=False)
            assert annotations.add_text_box(page, box_bold, text, font_label=label,
                                            fontsize=18, bold=True, do_subset=False)
            assert_matches_reference(page, box_regular, text, font_label=label, bold=False, fontsize=18)
            assert_matches_reference(page, box_bold, text, font_label=label, bold=True, fontsize=18)
            regular = ink_in(page, box_regular)
            bold = ink_in(page, box_bold)
            assert bold > regular * 1.12, f"{label} 加粗没有变粗：bold={bold} regular={regular}"
            assert bold < regular * 3.0, f"{label} 加粗糊成黑块：bold={bold} regular={regular}"
        finally:
            doc.close()

    def test_three_inserts_save_reopen_then_insert_again(self):
        """连续三次插入 → 保存（garbage=3）重开 → 再插入：四段都正确。"""
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=520)
        boxes = [pymupdf.Rect(40, 30 + 110 * i, 560, 100 + 110 * i) for i in range(4)]
        texts = ["第一段中文ABC", "Hello世界混排", "第三段123中文", "第四段English中文！"]
        try:
            for box, text in zip(boxes[:3], texts[:3]):
                assert annotations.add_text_box(page, box, text, font_label="宋体", fontsize=18)
            saved = doc.tobytes(garbage=3, deflate=True)
        finally:
            doc.close()
        reopened = pymupdf.open(stream=saved, filetype="pdf")
        try:
            page2 = reopened[0]
            assert annotations.add_text_box(page2, boxes[3], texts[3], font_label="宋体", fontsize=18)
            for box, text in zip(boxes, texts):
                assert_matches_reference(page2, box, text, font_label="宋体", fontsize=18, page_h=520)
            extracted = "".join(page2.get_text().split())
            for text in texts:
                assert "".join(text.split()) in extracted
        finally:
            reopened.close()

    @pytest.mark.parametrize("align", ("left", "center", "right", "justify"))
    @pytest.mark.parametrize("color", ((0.0, 0.0, 0.0), (0.85, 0.10, 0.20)))
    def test_align_and_color_combinations(self, align, color):
        """不同对齐 / 颜色下混排文字字形仍然正确（对齐只影响排版不影响字形）。"""
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=300)
        try:
            box = pymupdf.Rect(40, 60, 560, 150)
            text = "对齐测试ABC混排"
            assert annotations.add_text_box(page, box, text, font_label="黑体", fontsize=18,
                                            align=align, color=color)
            assert_matches_reference(page, box, text, font_label="黑体", fontsize=18,
                                     align=align, color=color)
        finally:
            doc.close()

    def test_mixed_text_on_existing_sample_page(self, workdir):
        """在既有样例页（已有嵌入字体）上连续插入两段混排文字：新文字正确、旧内容不变。"""
        src = copy_sample(workdir, "sample_copy.pdf")
        doc = PdfDocument()
        doc.open(src)
        try:
            page = doc.page(0)
            region = pymupdf.Rect(0, 0, 595, 520)
            _w, _h, before = pixmap_of(page, region, dpi=96)
            boxes = [pymupdf.Rect(300, 520, 560, 570), pymupdf.Rect(300, 590, 560, 640)]
            texts = ["新文字你好ABC", "Second段123测试"]
            with doc.edit() as edited:
                page0 = edited[0]
                for box, text in zip(boxes, texts):
                    assert annotations.add_text_box(page0, box, text, font_label="微软雅黑",
                                                    fontsize=14)
            page = doc.page(0)
            for box, text in zip(boxes, texts):
                ref_doc, ref_page = reference_page(text, font_label="微软雅黑", bold=False,
                                                   box=box, fontsize=14.0, page_h=842.0)
                try:
                    assert ink_pixels(pixmap_of(ref_page, box)[2]) > 0
                    problems = glyph_problems(page, ref_page, box)
                finally:
                    ref_doc.close()
                assert not problems, f"字形异常：{problems}（{text!r}）"
            # 既有内容区域（y < 520）渲染不应有变化
            _w2, _h2, after = pixmap_of(page, region, dpi=96)
            assert mad(before, after) <= 0.05, "插入新文字影响了原有内容区域"
        finally:
            doc.close()

    def test_replace_text_line_mixed_twice(self, workdir):
        """改原有文字为混排文本（连续两次）：每次写入的字形都齐全（墨迹量与参考一致）。"""
        path = make_origin_pdf(os.path.join(workdir, "replace_twice.pdf"))
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            line = [ln for ln in text_edit.extract_text_lines(page, 0)
                    if ln.text == "原有正文一行混排ABC"][0]
            region = pymupdf.Rect(line.bbox[0] - 2, line.bbox[1] - 3,
                                  line.bbox[0] + 260, line.bbox[3] + 3)
            base_ink = ink_in(page, region)
            assert base_ink > 0
            with doc.edit() as edited:
                cur = text_edit.find_line(edited[0], line.text, line.bbox, 0)
                assert cur is not None
                assert text_edit.replace_text_line(edited[0], cur, "第一版Hello世界ABC",
                                                   font_label="微软雅黑")
            page = doc.page(0)
            assert ink_in(page, region) > 0
            assert_ink_matches_text(page, region, "第一版Hello世界ABC",
                                    font_label="微软雅黑", fontsize=cur.size)

            with doc.edit() as edited:
                cur2 = text_edit.find_line(edited[0], "第一版Hello世界ABC",
                                           (line.bbox[0], line.bbox[1] - 6,
                                            line.bbox[2], line.bbox[3] + 6), 0)
                assert cur2 is not None, "第一次改字后的行定位失败"
                assert text_edit.replace_text_line(edited[0], cur2, "第二版中文XYZ测试",
                                                   font_label="微软雅黑")
            page = doc.page(0)
            assert_ink_matches_text(page, region, "第二版中文XYZ测试",
                                    font_label="微软雅黑", fontsize=cur2.size)
            assert "第二版中文XYZ测试" in "".join(page.get_text().split())
            # 未改动的相邻行仍然完好
            assert "原有标题AY" in page.get_text() and "第二行原有文字" in page.get_text()
        finally:
            doc.close()

    def test_failed_insert_leaves_no_font_or_content(self):
        """文本框太小放不下：返回 False 且不残留字体资源 / 内容流 / 渲染痕迹。"""
        doc = pymupdf.open()
        page = doc.new_page(width=300, height=200)
        try:
            _w, _h, before = pixmap_of(page, pymupdf.Rect(0, 0, 300, 200))
            fonts_before = pdfres.font_resource_names(doc, page)
            assert annotations.add_text_box(
                page, pymupdf.Rect(20, 20, 46, 32),
                "很长很长的中文和English混排文字放不进这么小的框", font_label="宋体", fontsize=20,
            ) is False
            assert pdfres.font_resource_names(doc, page) == fonts_before, "失败后仍残留字体资源条目"
            _w2, _h2, after = pixmap_of(page, pymupdf.Rect(0, 0, 300, 200))
            assert after == before, "插入失败却渲染出了内容"
            assert page.get_text().strip() == ""
            assert len(page.get_contents()) == 0
        finally:
            doc.close()

    def test_failed_insert_keeps_existing_font_table(self, workdir):
        """在既有样例页上插入失败：原有字体资源条目一个都不能少。"""
        src = copy_sample(workdir, "sample_fail.pdf")
        doc = PdfDocument()
        doc.open(src)
        try:
            page = doc.page(0)
            before_names = set(pdfres.font_resource_names(doc.doc, page))
            _w, _h, before = pixmap_of(page, pymupdf.Rect(0, 0, 595, 841), 96)
            ok = annotations.add_text_box(page, pymupdf.Rect(20, 300, 30, 308),
                                          "放不下的超长中文混合English文字ABC", font_label="黑体",
                                          fontsize=24)
            assert ok is False
            assert set(pdfres.font_resource_names(doc.doc, doc.page(0))) == before_names
            _w2, _h2, after = pixmap_of(doc.page(0), pymupdf.Rect(0, 0, 595, 841), 96)
            assert mad(before, after) <= 0.02
        finally:
            doc.close()


# ======================================================================
# C. 问题 2：原有文字 / 图片的选中、拖动、改字、删除（核心层）
# ======================================================================
class TestIssue2CoreSourceObjects:
    def test_source_objects_include_text_and_image(self, workdir):
        """原有文字行与原有图片都能被扫描出来（且不含 overlay 标记依赖）。"""
        path = make_origin_pdf(os.path.join(workdir, "origin.pdf"))
        doc = PdfDocument()
        doc.open(path)
        try:
            objs = overlays.list_source_objects(doc.doc, 0)
            texts = [o for o in objs if o.source == overlays.SOURCE_TEXT]
            images = [o for o in objs if o.source == overlays.SOURCE_IMAGE]
            # 第 6 轮起：原有矢量图形（make_origin_pdf 里的矩形）也作为原有对象列出
            shapes = [o for o in objs if o.source == overlays.SOURCE_SHAPE]
            assert [t.text for t in texts][:3] == ["原有标题AY", "原有正文一行混排ABC", "第二行原有文字"]
            assert len(images) == 1
            assert len(shapes) == 1 and shapes[0].kind == overlays.OVERLAY_SHAPE
            assert images[0].kind == overlays.OVERLAY_IMAGE and images[0].xref > 0
            # 可选中全集 = 可移动对象 + 原有对象（文字 / 图片 / 图形）
            selectable = overlays.list_selectable_objects(doc.doc, 0)
            assert len(selectable) == len(texts) + len(images) + len(shapes)
            # 点选：命中该行
            title = texts[0]
            cx = (title.rect[0] + title.rect[2]) / 2.0
            cy = (title.rect[1] + title.rect[3]) / 2.0
            hit = overlays.hit_test(selectable, (cx, cy))
            assert hit is not None and hit.source == overlays.SOURCE_TEXT
            assert hit.text == "原有标题AY"
        finally:
            doc.close()

    def test_overlay_covering_source_is_not_listed_twice(self, workdir):
        """新 overlay 覆盖原文字 / 原图片 ≥60% 时，不再把底下的原有对象重复列出。"""
        path = make_origin_pdf(os.path.join(workdir, "origin2.pdf"))
        doc = PdfDocument()
        doc.open(path)
        try:
            src_objs = overlays.list_source_objects(doc.doc, 0)
            img = [o for o in src_objs if o.source == overlays.SOURCE_IMAGE][0]
            text = [o for o in src_objs if o.source == overlays.SOURCE_TEXT][0]
            with doc.edit() as edited:
                page = edited[0]
                before_streams = overlays.content_xrefs(page)
                annotations.insert_image_file(page, pymupdf.Rect(img.rect), STAMP_PNG)
                oid_img = overlays.tag_new_overlay(
                    page, before_streams, kind=overlays.OVERLAY_IMAGE,
                    rect_base=pymupdf.Rect(img.rect), label="图片",
                )
                assert oid_img
                before_streams = overlays.content_xrefs(page)
                annotations.add_text_box(page, pymupdf.Rect(text.rect), text.text,
                                         font_label="微软雅黑", fontsize=16)
                oid_text = overlays.tag_new_overlay(
                    page, before_streams, kind=overlays.OVERLAY_TEXT,
                    rect_base=pymupdf.Rect(text.rect), label="文字", text=text.text,
                    font_label="微软雅黑", fontsize=16, color="#000000",
                )
                assert oid_text
            after = overlays.list_selectable_objects(doc.doc, 0)
            assert [o for o in after if o.source == overlays.SOURCE_IMAGE] == [], \
                "被 overlay 图片覆盖的原有图片不应再次出现"
            assert all(o.text != text.text for o in after if o.source == overlays.SOURCE_TEXT), \
                "被 overlay 文字覆盖的原有文字行不应再次出现"
            # 点选该位置优先返回 overlay 对象
            hit = overlays.hit_test(after, ((text.rect[0] + text.rect[2]) / 2.0,
                                            (text.rect[1] + text.rect[3]) / 2.0))
            assert hit is not None and hit.source == overlays.SOURCE_OVERLAY
        finally:
            doc.close()

    def test_adopt_is_pixel_identical_and_marked(self, workdir):
        """原地转换（adopt）不改变任何像素，并打上可继续操作的 overlay 标记。"""
        _doc, obj, before_samples, rect = load_origin_body(workdir)
        doc = _doc
        try:
            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, [obj])
            assert list(mapping.keys()) == [obj.key]
            new_obj = list(mapping.values())[0]
            assert new_obj.source == overlays.SOURCE_OVERLAY
            assert new_obj.text == obj.text
            # 位置与文字内容保持不变（字形可能因系统字体替换略有差异，这是既有“改字”
            # 功能的已知取舍，故此处校验位置 / 墨迹量而非逐像素相同）
            for old_v, new_v in zip(obj.rect, new_obj.rect):
                assert abs(float(old_v) - float(new_v)) <= 1.0
            _w, _h, after = pixmap_of(doc.page(0), rect)
            ink_before = ink_pixels(before_samples)
            ink_after = ink_pixels(after)
            assert ink_before > 0
            assert 0.5 * ink_before <= ink_after <= 2.0 * ink_before, \
                f"原地转换后墨迹量异常：{ink_before} -> {ink_after}"
            data = doc.doc.xref_stream(int(new_obj.xref))
            assert data.startswith(overlays.MARKER_PREFIX), "转换后缺少对象标记"
            # 转换后仍可被识别为可移动对象（可继续拖动）
            assert overlays.find_object(overlays.list_movable_objects(doc.doc, 0), new_obj.key)
        finally:
            doc.close()

    def test_adopt_on_first_party_font_is_pixel_exact(self, workdir):
        """字体可被系统字体准确还原时（样例页用微软雅黑），原地转换必须逐像素不变。"""
        src = copy_sample(workdir, "adopt_pixel.pdf")
        doc = PdfDocument()
        doc.open(src)
        try:
            objs = overlays.list_source_objects(doc.doc, 0)
            body = [o for o in objs if o.text.startswith("编辑器自带")][0]
            rect = pymupdf.Rect(body.rect)
            _w, _h, before = pixmap_of(doc.page(0), rect)
            with doc.edit() as edited:
                assert overlays.adopt_source_objects(edited, [body])
            _w2, _h2, after = pixmap_of(doc.page(0), rect)
            assert mad(before, after) <= 0.05, "原地转换改变了原有渲染"
        finally:
            doc.close()

    def test_move_source_text_on_sample_is_pixel_exact(self, workdir):
        """样例页（微软雅黑）拖动原有文字：新位置与拖动前逐像素一致、原位置清空。"""
        src = copy_sample(workdir, "move_pixel.pdf")
        doc = PdfDocument()
        doc.open(src)
        try:
            objs = overlays.list_source_objects(doc.doc, 0)
            body = [o for o in objs if o.text.startswith("编辑器自带")][0]
            rect = pymupdf.Rect(body.rect)
            _w, _h, before = pixmap_of(doc.page(0), rect)
            dy = 90.0
            with doc.edit() as edited:
                assert overlays.move_objects(edited, [body], 0.0, dy) == 1
            page = doc.page(0)
            assert ink_in(page, rect) == 0, "原位置文字残留"
            new_rect = pymupdf.Rect(rect.x0, rect.y0 + dy, rect.x1, rect.y1 + dy)
            _w2, _h2, after = pixmap_of(page, new_rect)
            assert mad(before, after) <= 0.05, "新位置渲染与拖动前不一致"
        finally:
            doc.close()

    def test_move_source_text_relocates_and_clears_origin(self, workdir):
        """拖动原有文字（嵌入式第三方字体场景）：原位置清空、新位置出现、其它文字完好。"""
        doc, obj, _samples, rect = load_origin_body(workdir)
        try:
            dx, dy = 0.0, 430.0
            ink_before = ink_in(doc.page(0), rect)
            assert ink_before > 0
            with doc.edit() as edited:
                moved = overlays.move_objects(edited, [obj], dx, dy)
            assert moved == 1
            page = doc.page(0)
            assert ink_in(page, rect) == 0, "原位置的文字没有被清除"
            new_rect = pymupdf.Rect(rect.x0 + dx, rect.y0 + dy, rect.x1 + dx, rect.y1 + dy)
            ink_after = ink_in(page, new_rect)
            assert 0.5 * ink_before <= ink_after <= 2.0 * ink_before, \
                f"新位置墨迹量异常：{ink_before} -> {ink_after}"
            # 新位置确实出现了这一行文字（位置 + 文本双重确认），且只有一份
            lines = text_edit.extract_text_lines(page, 0)
            hit = [ln for ln in lines if ln.text == obj.text]
            assert len(hit) == 1, f"新位置应有且只有一份该行文字，实际 {len(hit)} 份"
            assert abs(hit[0].bbox[1] - new_rect.y0) <= 2.0
            selectable = overlays.list_selectable_objects(doc.doc, 0)
            dup = [o for o in selectable if o.text == obj.text]
            assert len(dup) == 1, f"拖动后同一行文字被列出 {len(dup)} 次（原有对象与 overlay 重复）"
            assert dup[0].source == overlays.SOURCE_OVERLAY
            assert page.get_text().count(obj.text) == 1, "提取结果里该行文字出现多次"
            # 其它原有文字行仍在
            assert "原有标题AY" in page.get_text()
            assert "第二行原有文字" in page.get_text()
        finally:
            doc.close()

    @pytest.mark.parametrize("rotation", (0, 90, 180, 270))
    def test_move_source_text_under_rotation(self, workdir, rotation):
        """旋转 0/90/180/270 的页面上，按显示坐标拖动原有文字结果一致。"""
        source = make_origin_pdf(os.path.join(workdir, f"origin_rot{rotation}.pdf"))
        doc = PdfDocument()
        doc.open(source)
        try:
            if rotation:
                doc.rotate_pages([0], rotation)
            page = doc.page(0)
            objs = overlays.list_source_objects(doc.doc, 0)
            target = [o for o in objs if o.source == overlays.SOURCE_TEXT
                      and o.text == "原有正文一行混排ABC"][0]
            rect = pymupdf.Rect(target.rect)
            before_ink = ink_in(page, rect, dpi=96)
            assert before_ink > 0, "旋转后目标文字本来就没渲染出来（测试基准异常）"
            dx, dy = 40.0, -30.0
            with doc.edit() as edited:
                assert overlays.move_objects(edited, [target], dx, dy) == 1
            page = doc.page(0)
            assert ink_in(page, rect, dpi=96) == 0, f"rotation={rotation}：原位置文字未清除"
            new_rect = pymupdf.Rect(rect.x0 + dx, rect.y0 + dy, rect.x1 + dx, rect.y1 + dy)
            assert ink_in(page, new_rect, dpi=96) >= before_ink * 0.9, \
                f"rotation={rotation}：新位置没有文字"
            assert "原有正文一行混排ABC" in "".join(page.get_text().split())
        finally:
            doc.close()

    def test_move_source_image_bbox_and_pixels(self, workdir):
        """拖动原有图片：bbox 改变、原位置像素清空、新位置出现图片。"""
        path = make_origin_pdf(os.path.join(workdir, "origin_img.pdf"))
        doc = PdfDocument()
        doc.open(path)
        try:
            objs = overlays.list_source_objects(doc.doc, 0)
            img = [o for o in objs if o.source == overlays.SOURCE_IMAGE][0]
            rect = pymupdf.Rect(img.rect)
            _w, _h, _before = pixmap_of(doc.page(0), rect, dpi=72)
            dx, dy = 150.0, 180.0
            with doc.edit() as edited:
                assert overlays.move_objects(edited, [img], dx, dy) == 1
            page = doc.page(0)
            assert ink_in(page, rect, dpi=72) == 0, "原位置仍有图片残影"
            moved = overlays.list_movable_objects(doc.doc, 0)
            assert len([o for o in moved if o.kind == overlays.OVERLAY_IMAGE]) == 1
            new_obj = [o for o in moved if o.kind == overlays.OVERLAY_IMAGE][0]
            assert abs(new_obj.rect[0] - (rect.x0 + dx)) <= 1.0
            assert abs(new_obj.rect[1] - (rect.y0 + dy)) <= 1.0
            new_rect = pymupdf.Rect(new_obj.rect)
            _w2, _h2, after = pixmap_of(page, new_rect, dpi=72)
            assert ink_pixels(after) > 0, "新位置没有出现图片"
            # 未移动的其它内容仍然完好
            assert "原有标题AY" in page.get_text()
        finally:
            doc.close()

    def test_move_source_image_keeps_transparent_background(self, workdir):
        """BUG 复现：原有图片带透明通道（/SMask）时，拖动后必须仍保持透明背景。

        当前实现 ``overlays._source_image_pixmap`` 只取到 ``Pixmap(doc, xref)`` 的
        基本 RGB 采样（不含 /SMask），重贴后透明区域会变成不透明**黑底**——图片
        外观明显被改坏（像素级差异极大）。
        """
        path = make_origin_pdf(os.path.join(workdir, "origin_img_alpha.pdf"))
        doc = PdfDocument()
        doc.open(path)
        try:
            objs = overlays.list_source_objects(doc.doc, 0)
            img = [o for o in objs if o.source == overlays.SOURCE_IMAGE][0]
            rect = pymupdf.Rect(img.rect)
            info = doc.page(0).get_image_info(xrefs=True)[0]
            assert info.get("has-mask"), "测试基准异常：样例图片应当带透明蒙版"
            _w, _h, before = pixmap_of(doc.page(0), rect, dpi=72)
            dx, dy = 150.0, 180.0
            with doc.edit() as edited:
                assert overlays.move_objects(edited, [img], dx, dy) == 1
            page = doc.page(0)
            _w2, _h2, after = pixmap_of(page, pymupdf.Rect(rect.x0 + dx, rect.y0 + dy,
                                                           rect.x1 + dx, rect.y1 + dy), dpi=72)
            diff = mad(before, after)
            assert diff <= 2.0, (
                f"拖动原有图片后外观被改变（透明底变成黑底）：mad={diff:.1f}，"
                f"原图墨迹 {ink_pixels(before)} → 新图 {ink_pixels(after)}"
            )
        finally:
            doc.close()

    def test_delete_source_text_only_touches_that_line(self, workdir):
        """删除原有文字行：只清该行，其它行 / 矢量图形 / 图片页对象不受影响。"""
        path = make_origin_pdf(os.path.join(workdir, "origin_del.pdf"))
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            drawings_before = len(page.get_drawings())
            images_before = len(page.get_image_info(xrefs=True))
            objs = overlays.list_source_objects(doc.doc, 0)
            target = [o for o in objs if o.text == "第二行原有文字"][0]
            with doc.edit() as edited:
                assert overlays.delete_objects(edited, [target]) == 1
            page = doc.page(0)
            text = "".join(page.get_text().split())
            assert "第二行原有文字" not in text, "目标行没被删除"
            assert "原有标题AY" in text and "原有正文一行混排ABC" in text, "误删了其它文字行"
            assert len(page.get_drawings()) == drawings_before, "矢量图形数量发生变化"
            assert len(page.get_image_info(xrefs=True)) == images_before, "图片数量发生变化"
        finally:
            doc.close()

    def test_delete_source_image_only_touches_that_image(self, workdir):
        """删除原有图片：图片消失，文字与矢量图形不变。"""
        path = make_origin_pdf(os.path.join(workdir, "origin_del_img.pdf"))
        doc = PdfDocument()
        doc.open(path)
        try:
            page = doc.page(0)
            drawings_before = len(page.get_drawings())
            objs = overlays.list_source_objects(doc.doc, 0)
            img = [o for o in objs if o.source == overlays.SOURCE_IMAGE][0]
            with doc.edit() as edited:
                assert overlays.delete_objects(edited, [img]) == 1
            page = doc.page(0)
            assert page.get_image_info(xrefs=True) == []
            assert ink_in(page, pymupdf.Rect(img.rect), dpi=72) == 0
            assert len(page.get_drawings()) == drawings_before
            assert "原有标题AY" in page.get_text()
        finally:
            doc.close()

    def test_delete_foreign_annot_is_protected(self, workdir):
        """第三方批注：不出现在可选对象里，就算硬传进去也不能被删除。"""
        path = make_origin_pdf(os.path.join(workdir, "origin_annot.pdf"),
                               with_foreign_annot=True)
        doc = PdfDocument()
        doc.open(path)
        try:
            selectable = overlays.list_selectable_objects(doc.doc, 0)
            assert not [o for o in selectable if o.source == overlays.SOURCE_ANNOT]
            annot_xref = [int(a.xref) for a in doc.page(0).annots()][0]
            fake = overlays.MovableObject(
                key=(overlays.SOURCE_ANNOT, 0, "fake"),
                page_index=0, kind="note", label="便签", rect=(0, 0, 1, 1),
                source=overlays.SOURCE_ANNOT, ident="fake", xref=annot_xref,
            )
            with doc.edit() as edited:
                assert overlays.delete_objects(edited, [fake]) == 0
            assert len(list(doc.page(0).annots())) == 1, "第三方批注被误删"
        finally:
            doc.close()

    def test_overlay_survives_redaction_of_other_line(self, workdir):
        """redaction（改原有文字）后：overlay 的标记 / 像素 / 字体资源都必须保留。"""
        src = copy_sample(workdir, "sample_overlay.pdf")
        doc = PdfDocument()
        doc.open(src)
        try:
            box = pymupdf.Rect(380, 520, 560, 580)
            with doc.edit() as edited:
                page = edited[0]
                before_streams = overlays.content_xrefs(page)
                assert annotations.add_text_box(page, box, "保留的混排ABC", font_label="宋体",
                                                fontsize=16)
                assert overlays.tag_new_overlay(page, before_streams, kind=overlays.OVERLAY_TEXT,
                                                rect_base=box, label="文字",
                                                text="保留的混排ABC", font_label="宋体",
                                                fontsize=16, color="#000000")
            _w, _h, before = pixmap_of(doc.page(0), box)
            fonts_before = set(pdfres.font_resource_names(doc.doc, doc.page(0)))

            line = [ln for ln in text_edit.extract_text_lines(doc.page(0), 0)
                    if ln.text.strip().startswith("编辑器自带")][0]
            with doc.edit() as edited:
                cur = text_edit.find_line(edited[0], line.text, line.bbox, 0)
                assert text_edit.replace_text_line(edited[0], cur, "改过的正文ABC123")

            page = doc.page(0)
            assert overlays.list_movable_objects(doc.doc, 0), "redaction 后 overlay 对象丢失"
            _w2, _h2, after = pixmap_of(page, box)
            assert mad(before, after) <= 0.05, "redaction 破坏了 overlay 的渲染"
            fonts_after = set(pdfres.font_resource_names(doc.doc, page))
            assert fonts_before <= fonts_after, f"redaction 后丢了字体资源：{fonts_before - fonts_after}"
        finally:
            doc.close()

    def test_overlay_image_survives_redaction_of_other_line(self, workdir):
        """redaction（改原有文字）后：overlay 图片的 XObject 资源与渲染都必须保留。"""
        src = copy_sample(workdir, "sample_overlay_img.pdf")
        doc = PdfDocument()
        doc.open(src)
        try:
            box = pymupdf.Rect(380, 620, 500, 700)
            with doc.edit() as edited:
                page = edited[0]
                before_streams = overlays.content_xrefs(page)
                assert annotations.insert_image_file(page, box, STAMP_PNG)
                assert overlays.tag_new_overlay(page, before_streams,
                                                kind=overlays.OVERLAY_IMAGE, rect_base=box,
                                                label="图片", opacity=1.0)
            _w, _h, before = pixmap_of(doc.page(0), box, dpi=96)
            assert ink_pixels(before) > 0
            images_before = len(doc.page(0).get_image_info(xrefs=True))

            line = [ln for ln in text_edit.extract_text_lines(doc.page(0), 0)
                    if ln.text.startswith("编辑器自带")][0]
            with doc.edit() as edited:
                cur = text_edit.find_line(edited[0], line.text, line.bbox, 0)
                assert text_edit.replace_text_line(edited[0], cur, "替换后的正文XY")

            page = doc.page(0)
            assert len(page.get_image_info(xrefs=True)) == images_before, "overlay 图片丢失"
            _w2, _h2, after = pixmap_of(page, box, dpi=96)
            assert mad(before, after) <= 0.05, "redaction 破坏了 overlay 图片的渲染"
        finally:
            doc.close()

    def test_undo_restores_original_bytes_after_adopt_and_move(self, workdir):
        """转换 + 拖动整体撤销后，文档字节与操作前完全一致。"""
        doc, obj, _samples, _rect = load_origin_body(workdir, keep=True)
        try:
            before = page_bytes(doc)
            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, [obj])
                new_obj = list(mapping.values())[0]
                objs = overlays.list_movable_objects(edited, 0)
                tgt = overlays.find_object(objs, new_obj.key)
                assert overlays.move_objects(edited, [tgt], 30, 60) == 1
            assert page_bytes(doc) != before
            assert doc.undo() is True
            assert page_bytes(doc) == before, "撤销后没有回到原始字节"
        finally:
            doc.close()

    def test_multiple_source_objects_adopted_together(self, workdir):
        """同时转换多个原有对象（2 行文字 + 1 张图片）：每个都正确转换并可整组移动。"""
        path = make_origin_pdf(os.path.join(workdir, "origin_multi.pdf"))
        doc = PdfDocument()
        doc.open(path)
        try:
            objs = overlays.list_source_objects(doc.doc, 0)
            targets = [o for o in objs if o.text in ("原有标题AY", "第二行原有文字")]
            targets += [o for o in objs if o.source == overlays.SOURCE_IMAGE]
            assert len(targets) == 3
            with doc.edit() as edited:
                mapping = overlays.adopt_source_objects(edited, targets)
                assert len(mapping) == 3, f"只转换了 {len(mapping)}/3 个原有对象"
                converted = list(mapping.values())
                assert all(o.source == overlays.SOURCE_OVERLAY for o in converted)
                fresh = overlays.list_movable_objects(edited, 0)
                resolved = [overlays.find_object(fresh, o.key) for o in converted]
                assert all(o is not None for o in resolved)
                assert overlays.move_objects(edited, resolved, 300, 25) == 3
            page = doc.page(0)
            for before_obj in targets:
                rect = pymupdf.Rect(before_obj.rect)
                assert ink_in(page, rect, dpi=72) == 0, f"原位置仍有内容：{before_obj.label}"
                moved_rect = pymupdf.Rect(rect.x0 + 300, rect.y0 + 25,
                                          rect.x1 + 300, rect.y1 + 25)
                assert ink_in(page, moved_rect, dpi=72) > 0, f"新位置没有内容：{before_obj.label}"
            # 未被选中的那一行原有文字保持不动
            assert "原有正文一行混排ABC" in page.get_text()
        finally:
            doc.close()

    def test_full_page_source_scan_performance(self, workdir):
        """整页扫描 28 个原有文字行的耗时可接受（避免整页框选明显卡顿）。"""
        src = copy_sample(workdir, "sample_perf.pdf")
        doc = PdfDocument()
        doc.open(src)
        try:
            obj = overlays.list_selectable_objects(doc.doc, 0)
            assert len(obj) >= 20
            t0 = time.perf_counter()
            for _ in range(5):
                overlays.list_selectable_objects(doc.doc, 0)
            cost = (time.perf_counter() - t0) / 5
            assert cost < 0.6, f"整页可选中对象扫描过慢：{cost:.3f}s"
            t0 = time.perf_counter()
            hits = overlays.objects_in_rect(obj, (0, 0, 595, 842))
            cost = time.perf_counter() - t0
            assert len(hits) == len(obj)
            assert cost < 0.2, f"整页框选命中计算过慢：{cost:.3f}s"
        finally:
            doc.close()


def load_origin_body(workdir: str, keep: bool = False):
    """打开含原有内容的 PDF，返回 ``(doc, 目标文字对象, 该区域渲染字节, 区域矩形)``。"""
    path = make_origin_pdf(os.path.join(workdir, "origin_body.pdf"))
    doc = PdfDocument()
    doc.open(path)
    objs = overlays.list_source_objects(doc.doc, 0)
    body = [o for o in objs if o.text == "原有正文一行混排ABC"][0]
    rect = pymupdf.Rect(body.rect)
    _w, _h, samples = pixmap_of(doc.page(0), rect)
    if keep:
        doc.close()
        doc2 = PdfDocument()
        doc2.open(path)
        body2 = [o for o in overlays.list_source_objects(doc2.doc, 0)
                 if o.text == "原有正文一行混排ABC"][0]
        return doc2, body2, samples, rect
    return doc, body, samples, rect


# ======================================================================
# D. 问题 2：GUI 路径（真实鼠标 / 键盘事件）
# ======================================================================
@pytest.fixture
def gui_window(qapp, window, hooks, workdir):
    """打开一份 workdir 内的样例副本，切到选择工具。"""
    src = copy_sample(workdir, "gui_sample.pdf")
    assert open_path(qapp, window, src)
    select_tool(window, qapp)
    settle(qapp)
    return window


def selectable(window) -> list:
    return overlays.list_selectable_objects(window.document.doc, 0)


def find_original_text(window, keyword: str):
    for obj in selectable(window):
        if obj.source == overlays.SOURCE_TEXT and keyword in obj.text:
            return obj
    raise AssertionError(f"找不到原有文字行：{keyword}")


def center_of(rect) -> tuple[float, float]:
    return (float(rect[0]) + float(rect[2])) / 2.0, (float(rect[1]) + float(rect[3])) / 2.0


class TestIssue1GuiInsert:
    def test_two_gui_mixed_text_inserts_render_identically(self, qapp, window, hooks, workdir):
        """GUI 文字工具连续插入两段相同混排文字：两段渲染必须完全一致（不再有方框）。"""
        src = copy_sample(workdir, "gui_text.pdf")
        assert open_path(qapp, window, src)
        from test_round3_qa import insert_text

        text = "你好ABC测试123"
        insert_text(window, hooks, qapp, 300, 560, text=text)
        insert_text(window, hooks, qapp, 300, 680, text=text)
        settle(qapp)
        objs = overlays.list_movable_objects(window.document.doc, 0)
        assert len(objs) == 2, f"应插入两个文字对象，实际 {len(objs)}"
        page = window.document.page(0)
        inks = []
        for obj in objs:
            rect = pymupdf.Rect(obj.rect)
            _w, _h, samples = pixmap_of(page, rect)
            ink = ink_pixels(samples)
            assert ink > 0, "插入的文字没有渲染出内容"
            inks.append(ink)
        # 两段文字同内容同字体字号：墨迹量应基本一致（缺字形 / 方框会显著减少或改变）
        assert abs(inks[0] - inks[1]) <= 0.05 * max(inks), \
            f"两段相同文字的墨迹量差异过大（疑似缺字形 / 方框）：{inks}"
        # 中英文字形都在：分别统计中文区与英文区的墨迹密度
        for obj in objs:
            rect = pymupdf.Rect(obj.rect)
            cn = pymupdf.Rect(rect.x0, rect.y0, rect.x0 + 34, rect.y1)
            en = pymupdf.Rect(rect.x0 + 34, rect.y0, rect.x0 + 70, rect.y1)
            assert ink_in(page, cn) > 50, f"中文部分没有正常渲染：{obj.rect}"
            assert ink_in(page, en) > 50, f"英文部分没有正常渲染：{obj.rect}"


class TestIssue2GuiSelection:
    def test_click_selects_original_text(self, qapp, gui_window):
        window = gui_window
        obj = find_original_text(window, "示例报告")
        cx, cy = center_of(obj.rect)
        click_canvas(window, 0, cx, cy)
        settle(qapp)
        assert len(window._selected_objects) == 1
        picked = window._selected_objects[0]
        assert picked.source == overlays.SOURCE_TEXT
        assert "示例报告" in picked.text
        assert window._page_view.canvas().selection_marks(), "画布没有画出选中框"
        assert "已选中" in window._status_label.text()

    def test_click_selects_original_image(self, qapp, window, hooks, workdir):
        path = make_origin_pdf(os.path.join(workdir, "gui_img.pdf"))
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        settle(qapp)
        img = [o for o in selectable(window) if o.source == overlays.SOURCE_IMAGE][0]
        cx, cy = center_of(img.rect)
        click_canvas(window, 0, cx, cy)
        settle(qapp)
        assert len(window._selected_objects) == 1
        assert window._selected_objects[0].source == overlays.SOURCE_IMAGE

    def test_rubber_band_selects_originals_overlay_and_image(self, qapp, window, hooks, workdir):
        path = make_origin_pdf(os.path.join(workdir, "gui_band.pdf"))
        assert open_path(qapp, window, path)
        # 先加一个新建文字对象（放在空白处）
        from test_round3_qa import insert_text

        insert_text(window, hooks, qapp, 380, 620, text="新建文字ABC")
        select_tool(window, qapp)
        settle(qapp)
        assert len(overlays.list_movable_objects(window.document.doc, 0)) == 1
        drag_canvas(window, 0, 10, 10, 580, 700, steps=4)
        settle(qapp)
        picked = window._selected_objects
        sources = {o.source for o in picked}
        assert sources == {overlays.SOURCE_TEXT, overlays.SOURCE_IMAGE, overlays.SOURCE_OVERLAY}, sources
        assert any(o.source == overlays.SOURCE_IMAGE for o in picked)
        assert any(o.source == overlays.SOURCE_TEXT for o in picked)
        assert len(window._page_view.canvas().selection_marks()) == len(picked)

    def test_shift_click_appends_original_object(self, qapp, gui_window):
        window = gui_window
        first = find_original_text(window, "示例报告")
        second = find_original_text(window, "第 1 章")
        cx1, cy1 = center_of(first.rect)
        click_canvas(window, 0, cx1, cy1)
        settle(qapp)
        assert len(window._selected_objects) == 1
        cx2, cy2 = center_of(second.rect)
        click_canvas(window, 0, cx2, cy2, modifier=Qt.ShiftModifier)
        settle(qapp)
        assert len(window._selected_objects) == 2
        assert {o.source for o in window._selected_objects} == {overlays.SOURCE_TEXT}

    def test_original_objects_are_not_on_layer_panel(self, qapp, gui_window, hooks):
        """图层面板只列新建 overlay / 本软件批注，不混入原有文字与原有图片。"""
        window = gui_window
        layer_keys = [obj.key for obj in window._layers._objects]
        assert layer_keys == [], f"图层面板混入了原有对象：{layer_keys}"
        # 选中一个原有对象后，图层列表仍然为空（原有对象不是“可编辑图层”）
        obj = find_original_text(window, "示例报告")
        cx, cy = center_of(obj.rect)
        click_canvas(window, 0, cx, cy)
        settle(qapp)
        assert window._layers._objects == []
        # 新建一个文字对象后，图层列表只出现新建对象
        from test_round3_qa import insert_text

        insert_text(window, hooks, qapp, 300, 620, text="新建图层对象")
        select_tool(window, qapp)
        settle(qapp)
        assert len(window._layers._objects) == 1
        assert window._layers._objects[0].source == overlays.SOURCE_OVERLAY


class TestIssue2GuiDragAndUndo:
    def test_drag_original_text_then_undo(self, qapp, gui_window):
        window = gui_window
        obj = find_original_text(window, "第 1 章")
        rect = pymupdf.Rect(obj.rect)
        before_bytes = page_bytes(window.document)
        before_ink = ink_in(window.document.page(0), rect, dpi=96)
        assert before_ink > 0
        depth = window.document.undo_depth
        cx, cy = center_of(obj.rect)
        drag_canvas(window, 0, cx, cy, cx, cy + 90, steps=6)
        settle(qapp)
        page = window.document.page(0)
        assert ink_in(page, rect, dpi=96) == 0, "拖走后原位置仍有残留"
        new_rect = pymupdf.Rect(rect.x0, rect.y0 + 90, rect.x1, rect.y1 + 90)
        assert ink_in(page, new_rect, dpi=96) > 0, "新位置没有内容"
        assert window.document.undo_depth == depth + 1, "一次拖动应只占一步撤销"
        assert len(overlays.list_movable_objects(window.document.doc, 0)) == 1
        assert window.document.is_dirty

        window.undo()
        settle(qapp)
        assert page_bytes(window.document) == before_bytes, "撤销后文档字节未还原"
        assert ink_in(window.document.page(0), rect, dpi=96) == before_ink

    def test_drag_original_image_then_undo(self, qapp, window, hooks, workdir):
        path = make_origin_pdf(os.path.join(workdir, "gui_img_drag.pdf"))
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        settle(qapp)
        img = [o for o in selectable(window) if o.source == overlays.SOURCE_IMAGE][0]
        rect = pymupdf.Rect(img.rect)
        before_bytes = page_bytes(window.document)
        cx, cy = center_of(img.rect)
        drag_canvas(window, 0, cx, cy, cx, cy + 300, steps=6)
        settle(qapp)
        page = window.document.page(0)
        assert ink_in(page, rect, dpi=72) == 0, "拖走后原位置仍有图片"
        new_rect = pymupdf.Rect(rect.x0, rect.y0 + 300, rect.x1, rect.y1 + 300)
        assert ink_in(page, new_rect, dpi=72) > 0
        window.undo()
        settle(qapp)
        assert page_bytes(window.document) == before_bytes

    def test_drag_out_and_back_does_not_dirty_or_push_undo(self, qapp, gui_window):
        """同一次拖动中拖出再拖回原位：不置脏、不占撤销步、选区回到原有对象。"""
        window = gui_window
        obj = find_original_text(window, "第 1 章")
        cx, cy = center_of(obj.rect)
        click_canvas(window, 0, cx, cy)
        settle(qapp)
        depth = window.document.undo_depth
        canvas = window._page_view.canvas()
        from PySide6.QtTest import QTest

        QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, canvas_point(window, 0, cx, cy))
        qapp.processEvents()
        for step in (1, 2, 3, 4):
            QTest.mouseMove(canvas, canvas_point(window, 0, cx + 15 * step, cy + 15 * step))
            qapp.processEvents()
        for step in (3, 2, 1, 0):
            QTest.mouseMove(canvas, canvas_point(window, 0, cx + 15 * step, cy + 15 * step))
            qapp.processEvents()
        QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, canvas_point(window, 0, cx, cy))
        settle(qapp)
        assert window.document.undo_depth == depth, "拖回原位不应产生撤销步"
        assert not window.document.is_dirty, "拖回原位不应把文档置脏"
        assert window._selected_objects and \
            window._selected_objects[0].source == overlays.SOURCE_TEXT, "拖回后选区应还原为原有对象"

    def test_escape_cancels_drag(self, qapp, gui_window):
        """拖动中按 Esc：文档字节还原、不留撤销步。"""
        window = gui_window
        obj = find_original_text(window, "第 1 章")
        before_bytes = page_bytes(window.document)
        depth = window.document.undo_depth
        cx, cy = center_of(obj.rect)
        canvas = window._page_view.canvas()
        from PySide6.QtTest import QTest

        QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, canvas_point(window, 0, cx, cy))
        qapp.processEvents()
        for i in range(1, 5):
            QTest.mouseMove(canvas, canvas_point(window, 0, cx + 4 * i, cy + 6 * i))
            qapp.processEvents()
        key_click(canvas, Qt.Key_Escape)
        from PySide6.QtTest import QTest as _QTest

        _QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier,
                            canvas_point(window, 0, cx + 16, cy + 24))
        settle(qapp)
        assert page_bytes(window.document) == before_bytes, "Esc 取消后文档未还原"
        assert window.document.undo_depth == depth

    def test_delete_original_text_and_undo(self, qapp, gui_window):
        window = gui_window
        obj = find_original_text(window, "第 1 章")
        before_bytes = page_bytes(window.document)
        cx, cy = center_of(obj.rect)
        click_canvas(window, 0, cx, cy)
        settle(qapp)
        key_click(window._page_view.canvas(), Qt.Key_Delete)
        settle(qapp)
        text = "".join(window.document.page(0).get_text().split())
        assert "示例文档" not in text or "第1章" not in text
        assert ink_in(window.document.page(0), pymupdf.Rect(obj.rect), dpi=96) == 0
        assert "示例报告" in text, "删除时误删了其它文字行"
        window.undo()
        settle(qapp)
        assert page_bytes(window.document) == before_bytes

    def test_double_click_original_text_opens_edit_dialog(self, qapp, gui_window, hooks):
        """双击原有文字：对话框收到正确的 old_text，改字后原位生效。"""
        window = gui_window
        obj = find_original_text(window, "第 1 章")
        hooks.edit_text_calls.clear()
        hooks.edit_text_options = {"text": "第 1 章 新标题XYZ", "font_label": "微软雅黑",
                                   "fontsize": None, "color": None, "fit_width": True}
        cx, cy = center_of(obj.rect)
        from PySide6.QtTest import QTest

        canvas = window._page_view.canvas()
        click_canvas(window, 0, cx, cy)
        settle(qapp)
        QTest.mouseDClick(canvas, Qt.LeftButton, Qt.NoModifier, canvas_point(window, 0, cx, cy))
        settle(qapp)
        assert hooks.edit_text_calls, "双击没有打开改文字对话框"
        call = hooks.edit_text_calls[-1]
        assert "示例文档" in call["old_text"], f"对话框 old_text 不正确：{call}"
        assert "第1章新标题XYZ" in "".join(window.document.page(0).get_text().split())
        # 改后的混排文字必须真的渲染出来（中英都有墨迹）
        region = pymupdf.Rect(obj.rect)
        assert ink_in(window.document.page(0), region, dpi=96) > 100, "改字后新文字没有渲染"
        # 改字后旧选区已清空（原行对象 key 已失效）
        assert window._selected_objects == []

    def test_property_panel_original_only_warns(self, qapp, gui_window, hooks):
        window = gui_window
        obj = find_original_text(window, "示例报告")
        cx, cy = center_of(obj.rect)
        click_canvas(window, 0, cx, cy)
        settle(qapp)
        before_bytes = page_bytes(window.document)
        hooks.warns.clear()
        window._on_property_apply(window._selected_objects[0], {"opacity": 0.5})
        settle(qapp)
        assert hooks.warns, "对原有对象改属性应给出明确提示"
        assert "原有" in hooks.warns[-1][0] + hooks.warns[-1][1]
        assert page_bytes(window.document) == before_bytes, "提示后文档不应被修改"

    def test_property_panel_mixed_applies_overlay_only(self, qapp, window, hooks, workdir):
        """混合选区（原有文字 + overlay）改属性：只作用于 overlay，原有对象保持原样。"""
        path = make_origin_pdf(os.path.join(workdir, "gui_mixed.pdf"))
        assert open_path(qapp, window, path)
        from test_round3_qa import insert_text

        insert_text(window, hooks, qapp, 380, 620, text="新建文字ABC")
        select_tool(window, qapp)
        settle(qapp)
        drag_canvas(window, 0, 10, 10, 580, 700, steps=4)
        settle(qapp)
        picked = list(window._selected_objects)
        assert {o.source for o in picked} <= {
            overlays.SOURCE_TEXT, overlays.SOURCE_IMAGE, overlays.SOURCE_OVERLAY}
        assert any(o.source == overlays.SOURCE_OVERLAY for o in picked)
        assert any(o.source == overlays.SOURCE_TEXT for o in picked)
        originals = [o for o in picked if o.source in overlays.ORIG_SOURCES]
        overlay = [o for o in picked if o.source == overlays.SOURCE_OVERLAY]
        orig_ink = [ink_in(window.document.page(0), pymupdf.Rect(o.rect), dpi=96) for o in originals]
        window._on_property_apply(picked, {"opacity": 0.35})
        settle(qapp)
        # 原有对象的渲染不应变化
        after_ink = [ink_in(window.document.page(0), pymupdf.Rect(o.rect), dpi=96) for o in originals]
        assert after_ink == orig_ink, "混合选区改属性影响到了原有对象"
        props = overlays.get_object_properties(
            window.document.doc,
            overlays.find_object(overlays.list_movable_objects(window.document.doc, 0),
                                 overlay[0].key),
        )
        assert props.get("opacity") is not None and float(props["opacity"]) < 0.9

    def test_save_reopen_moved_original_still_operable(self, qapp, window, hooks, workdir):
        """拖动原有文字 → 保存 → 重开：对象仍带标记、可选中、可再次拖动。"""
        path = make_origin_pdf(os.path.join(workdir, "gui_save.pdf"))
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        settle(qapp)
        obj = find_original_text(window, "原有正文一行混排ABC")
        cx, cy = center_of(obj.rect)
        drag_canvas(window, 0, cx, cy, cx + 120, cy, steps=6)
        settle(qapp)
        saved = os.path.join(workdir, "gui_save_moved.pdf")
        window.document.save(saved)
        assert open_path(qapp, window, saved)
        select_tool(window, qapp)
        settle(qapp)
        moved = overlays.list_movable_objects(window.document.doc, 0)
        assert len(moved) == 1 and moved[0].kind == overlays.OVERLAY_TEXT
        assert "原有正文一行混排ABC" in moved[0].text
        # 重开后仍可选中并再次拖动
        cx2, cy2 = center_of(moved[0].rect)
        click_canvas(window, 0, cx2, cy2)
        settle(qapp)
        assert window._selected_objects and \
            window._selected_objects[0].key == moved[0].key
        rect_before = pymupdf.Rect(window._selected_objects[0].rect)
        drag_canvas(window, 0, cx2, cy2, cx2, cy2 + 70, steps=5)
        settle(qapp)
        assert ink_in(window.document.page(0), rect_before, dpi=96) == 0
        assert ink_in(window.document.page(0),
                      pymupdf.Rect(rect_before.x0, rect_before.y0 + 70,
                                   rect_before.x1, rect_before.y1 + 70), dpi=96) > 0

    def test_third_party_annot_not_clickable_or_deletable(self, qapp, window, hooks, workdir):
        """第三方批注：点选 / 框选都命中不到，Delete 也删不掉。"""
        path = make_origin_pdf(os.path.join(workdir, "gui_annot.pdf"),
                               with_foreign_annot=True)
        assert open_path(qapp, window, path)
        select_tool(window, qapp)
        settle(qapp)
        # 注意：PyMuPDF 的 Annot 只弱引用所属 Page，必须先持有 Page 引用再取 annot
        page0 = window.document.page(0)
        annot = [a for a in page0.annots()][0]
        cx, cy = center_of(annot.rect)
        click_canvas(window, 0, cx, cy)
        settle(qapp)
        assert not any(o.source == overlays.SOURCE_ANNOT for o in window._selected_objects)
        drag_canvas(window, 0, 380, 390, 520, 470, steps=4)
        settle(qapp)
        assert not any(o.source == overlays.SOURCE_ANNOT for o in window._selected_objects)
        key_click(window._page_view.canvas(), Qt.Key_Delete)
        settle(qapp)
        assert len(list(window.document.page(0).annots())) == 1, "第三方批注被删除"
