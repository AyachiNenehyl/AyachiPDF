"""核心层端到端自检脚本（无 GUI，可独立运行）。

用法::

    .venv/Scripts/python.exe scripts/selftest_core.py

覆盖链路：
打开中文 PDF → 渲染 → 页面操作（旋转/删除/上下移/复制/重排/提取/拆分/插入/合并）
→ 撤销/重做 → 文字/高亮/手绘/形状/图片/便签 → 水印 → 查找 → 导出图片 → 压缩
→ 保存并用 PyMuPDF 重新打开校验页数、文字、批注、水印、图片。

任何一项失败都会打印 [FAIL] 并以非 0 退出码结束。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile

import pymupdf

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from pdf_editor.core import annotations as ann  # noqa: E402
from pdf_editor.core import export as export_mod  # noqa: E402
from pdf_editor.core import watermark as wm  # noqa: E402
from pdf_editor.core.document import (  # noqa: E402
    PdfDocument,
    PdfError,
    PdfOpenError,
    PdfPageRangeError,
    PdfPasswordError,
    PdfPasswordRequired,
    parse_page_ranges,
)
from pdf_editor.core.search import search_document  # noqa: E402

SAMPLES = os.path.join(PROJECT_ROOT, "samples")
SAMPLE_ZH = os.path.join(SAMPLES, "sample_zh.pdf")
SAMPLE_B = os.path.join(SAMPLES, "sample_b.pdf")
SAMPLE_ENC = os.path.join(SAMPLES, "sample_encrypted.pdf")
SAMPLE_BROKEN = os.path.join(SAMPLES, "broken.pdf")
STAMP_PNG = os.path.join(SAMPLES, "stamp.png")

_results: list[tuple[bool, str]] = []


def check(condition: bool, message: str) -> None:
    """记录一条断言结果并打印。"""
    _results.append((bool(condition), message))
    print(("  [ OK ] " if condition else "  [FAIL] ") + message)


def section(title: str) -> None:
    """打印分节标题。"""
    print(f"\n=== {title} ===")


def main() -> int:
    """执行全部自检步骤。"""
    workdir = tempfile.mkdtemp(prefix="pdf_editor_selftest_")
    print(f"工作目录：{workdir}")

    # ------------------------------------------------------------------
    section("1. 打开 / 错误处理 / 密码")
    target = os.path.join(workdir, "工作 副本.pdf")
    shutil.copyfile(SAMPLE_ZH, target)

    doc = PdfDocument()
    doc.open(target)
    check(doc.page_count == 6, f"打开示例 PDF，页数 = {doc.page_count}")
    check(doc.path is not None and os.path.samefile(doc.path, target), "文档路径记录正确（含中文与空格）")

    try:
        doc.open(SAMPLE_BROKEN)
        check(False, "损坏文件应抛出 PdfOpenError")
    except PdfOpenError:
        check(True, "损坏文件抛出 PdfOpenError")

    try:
        doc.open(os.path.join(workdir, "不存在的文件.pdf"))
        check(False, "不存在的文件应抛出 PdfOpenError")
    except PdfOpenError:
        check(True, "不存在的文件抛出 PdfOpenError")

    enc = PdfDocument()
    try:
        enc.open(SAMPLE_ENC)
        check(False, "加密文件未提供密码时应抛出 PdfPasswordRequired")
    except PdfPasswordRequired:
        check(True, "加密文件要求输入密码")
    try:
        enc.open(SAMPLE_ENC, "wrong-pass")
        check(False, "错误密码应抛出 PdfPasswordError")
    except PdfPasswordError:
        check(True, "错误密码抛出 PdfPasswordError")
    enc.open(SAMPLE_ENC, "123456")
    check(enc.page_count == 3 and enc.is_encrypted, f"正确密码打开加密文件，页数 = {enc.page_count}，仍标记加密")
    enc.close()

    # ------------------------------------------------------------------
    section("2. 渲染（缩放 / 高 DPI）")
    for zoom, dpr in ((1.0, 1.0), (2.0, 1.0), (1.0, 1.5), (0.25, 2.0), (4.0, 1.0)):
        pix = doc.render_page(0, zoom, dpr)
        expect_w = round(doc.page_size(0)[0] * zoom * dpr)
        check(abs(pix.width - expect_w) <= 1 and pix.n == 3, f"渲染 zoom={zoom} dpr={dpr} → {pix.width}x{pix.height}")

    # ------------------------------------------------------------------
    section("3. 页面操作 + 撤销 / 重做")
    base_pages = doc.page_count
    text0 = doc.page_text(0).strip().splitlines()[0] if doc.page_text(0) else ""

    doc.rotate_pages([0], 90)
    check(doc.page(0).rotation == 90, "旋转第 1 页 90°")
    check(doc.undo() and doc.page(0).rotation == 0, "撤销旋转")
    check(doc.redo() and doc.page(0).rotation == 90, "重做旋转")
    check(doc.undo() and doc.page(0).rotation == 0, "再次撤销旋转")

    doc.delete_pages([5])
    check(doc.page_count == base_pages - 1, f"删除最后一页 → 页数 {doc.page_count}")
    check(doc.undo() and doc.page_count == base_pages, "撤销删除")

    doc.duplicate_pages([0])
    check(doc.page_count == base_pages + 1, f"复制第 1 页 → 页数 {doc.page_count}")
    check(doc.page_text(1).strip().splitlines()[0] == text0, "复制的页面内容与原页一致")
    check(doc.undo() and doc.page_count == base_pages, "撤销复制")

    doc.move_pages([0], 1)
    check(doc.page_text(0).strip().splitlines()[0] != text0, "第 1 页下移后顺序改变")
    check(doc.undo() and doc.page_text(0).strip().splitlines()[0] == text0, "撤销下移")

    doc.reorder_pages(list(reversed(range(doc.page_count))))
    check(doc.page_count == base_pages and doc.page_text(0).strip().splitlines()[0] != text0, "整体重排页面")
    check(doc.undo() and doc.page_text(0).strip().splitlines()[0] == text0, "撤销重排")

    # 提取 / 拆分 / 插入 / 合并（派生文件，不影响当前文档）
    single = export_mod.extract_pages(doc.doc, [0, 1], os.path.join(workdir, "提取.pdf"))
    extracted = pymupdf.open(single)
    check(extracted.page_count == 2, f"提取 2 页为新 PDF（{os.path.basename(single)}）")
    extracted.close()

    groups = parse_page_ranges("1-2,4", doc.page_count)
    check([len(g) for g in groups] == [2, 1], "范围解析 1-2,4 正确")
    split_files = export_mod.split_document(doc.doc, groups, os.path.join(workdir, "拆分"), "报告")
    check(len(split_files) == 2 and all(os.path.exists(f) for f in split_files), f"按范围拆分 → {len(split_files)} 个文件")
    every_files = export_mod.split_every(doc.doc, 4, os.path.join(workdir, "拆分2"), "报告")
    check(len(every_files) == 2, f"每 4 页拆分 → {len(every_files)} 个文件")

    before_count = doc.page_count
    added = doc.append_pdf(SAMPLE_B)
    check(added == 3 and doc.page_count == before_count + 3, f"追加 sample_b → 新增 {added} 页，当前 {doc.page_count} 页")
    check(doc.undo() and doc.page_count == before_count, "撤销追加")

    added = doc.append_pdf(SAMPLE_B, start_at=1)
    check(doc.page_count == before_count + 3 and doc.page(0).get_text() != doc.page(1).get_text(), "在指定位置插入 PDF")
    check(doc.undo() and doc.page_count == before_count, "撤销插入")

    try:
        doc.delete_pages(list(range(doc.page_count)))
        check(False, "删除全部页面应被拒绝")
    except PdfPageRangeError:
        check(True, "拒绝删除全部页面")

    # 撤销步数上限（用独立文档验证，避免干扰主测试流程）
    cap = PdfDocument()
    cap.open(target)
    for _ in range(25):
        cap.rotate_pages([0], 90)
    check(cap.undo_depth == 20, f"撤销栈深度上限 = {cap.undo_depth}")
    while cap.can_undo:
        cap.undo()
    check(cap.page(0).rotation == 90, "超过 20 步的操作只能回退最近 20 步")
    cap.close()

    # 主文档：连续 3 步旋转后全部撤销
    for _ in range(3):
        doc.rotate_pages([0], 90)
    check(doc.page(0).rotation == 270, f"连续旋转 3 次后页内旋转 = {doc.page(0).rotation}")
    while doc.can_undo and doc.page(0).rotation != 0:
        doc.undo()
    check(doc.page(0).rotation == 0, "连续撤销后回到初始状态（未旋转）")

    # ------------------------------------------------------------------
    section("4. 编辑与批注")
    page = doc.page(0)
    ok = ann.add_text_box(
        page, pymupdf.Rect(60, 420, 520, 520), "编辑测试：中文文字 Hello 123\n第二行内容",
        font_label="微软雅黑", fontsize=16, color=ann.hex_to_rgb("#FF5C38"), align="left",
    )
    check(ok, "添加中文文字框（微软雅黑，写入页面内容）")
    check("编辑测试" in doc.page_text(0), "文字已写入页面且可被文本提取")

    # 高亮（按词/行矩形）
    quads = ann.selection_quads(doc.page(0), pymupdf.Rect(30, 90, 560, 130))
    check(len(quads) >= 1, f"高亮选区换算为 {len(quads)} 行文字矩形")
    check(ann.add_highlight(doc.page(0), quads, color=ann.hex_to_rgb("#FFE14D")), "添加高亮批注")

    # 手绘
    strokes = [[(120 + i * 6, 600 + (i % 7) * 4) for i in range(30)]]
    check(ann.add_ink(doc.page(0), strokes, color=(0.85, 0.15, 0.15), width=2.5), "添加手绘墨迹")

    # 形状
    check(ann.add_shape(doc.page(0), "rect", (80, 640), (220, 720), stroke=(0.1, 0.4, 0.9), width=2,
                        fill=(0.2, 0.6, 1.0), opacity=0.5), "添加矩形（带半透明填充）")
    check(ann.add_shape(doc.page(0), "ellipse", (250, 640), (360, 720), stroke=(0.9, 0.4, 0.1), width=2), "添加椭圆")
    check(ann.add_shape(doc.page(0), "arrow", (380, 640), (520, 720), stroke=(0.1, 0.1, 0.1), width=2), "添加箭头")

    # 图片 / 签名
    check(ann.insert_image_file(doc.page(0), pymupdf.Rect(380, 400, 540, 470), STAMP_PNG), "插入透明背景签名图片")

    # 便签
    check(ann.add_note(doc.page(0), (60, 560), "这是一条便签批注"), "添加便签批注")

    items = ann.list_annotations(doc.doc)
    kinds = sorted({i.kind for i in items})
    ours = [i for i in items if i.ours]
    check(len(ours) >= 6, f"批注面板列出 {len(ours)} 条本软件批注，类型：{'、'.join(kinds)}")

    # 删除一条批注（找手绘）
    ink_item = next((i for i in items if i.kind == "手绘"), None)
    if ink_item:
        removed = ann.delete_annotation(doc.doc, ink_item.page_index, ink_item.xref)
        check(removed, "从批注中删除手绘")
        check(len([i for i in ann.list_annotations(doc.doc) if i.kind == "手绘"]) == 0, "删除后手绘不再出现")

    # ------------------------------------------------------------------
    section("5. 水印")
    pix_before = doc.render_page(1, 1.0, 1.0).samples
    options = wm.TextWatermark(
        text="内部资料 禁止外传", font_label="微软雅黑 粗体", font_size=42,
        color=ann.hex_to_rgb("#FF5C38"), opacity=0.18, angle=-35, tile=True,
    )
    touched = wm.add_text_watermark(doc.doc, list(range(doc.page_count)), options)
    check(touched == doc.page_count, f"文字水印平铺应用到 {touched} 页")
    pix_after = doc.render_page(1, 1.0, 1.0).samples
    check(pix_before != pix_after, "水印渲染后页面像素发生变化（即时可见）")

    img_wm = wm.ImageWatermark(image_path=STAMP_PNG, opacity=0.3, scale=0.4, position=wm.POSITION_CENTER)
    touched = wm.add_image_watermark(doc.doc, [0], img_wm)
    check(touched == 1, "图片水印（透明 + 不透明度）应用到第 1 页")

    # ------------------------------------------------------------------
    section("6. 查找")
    hits = search_document(doc.doc, "示例")
    check(len(hits) > 5, f"查找“示例” 共 {len(hits)} 处命中")
    hits_edit = search_document(doc.doc, "编辑测试")
    check(len(hits_edit) == 1 and hits_edit[0].page_index == 0, "查找新插入的中文文字命中 1 处")
    check(search_document(doc.doc, "不存在的关键词XYZ") == [], "查找不存在的关键词返回空")

    # ------------------------------------------------------------------
    section("7. 导出图片 / 压缩")
    png_files = export_mod.export_pages_as_images(
        doc.doc, [0, 1], os.path.join(workdir, "导出图片"), fmt="png", dpi=150, prefix="报告",
    )
    check(len(png_files) == 2 and all(os.path.getsize(f) > 2000 for f in png_files), f"导出 PNG：{len(png_files)} 张")
    jpg_files = export_mod.export_pages_as_images(
        doc.doc, [0], os.path.join(workdir, "导出图片"), fmt="jpg", dpi=96, prefix="报告",
    )
    check(len(jpg_files) == 1 and os.path.getsize(jpg_files[0]) > 1000, "导出 JPG 成功")

    comp_path = os.path.join(workdir, "压缩结果.pdf")
    result = export_mod.compress_document(doc.doc, comp_path, subset_fonts=True)
    reopened = pymupdf.open(comp_path)
    check(reopened.page_count == doc.page_count, f"压缩后文件可打开且页数一致（{reopened.page_count} 页）")
    check(result.after_size > 0 and result.after_size <= result.before_size * 1.05,
          f"压缩 {result.before_size} → {result.after_size} 字节（压缩率 {result.saved_percent:.1f}%）")
    reopened.close()

    # ------------------------------------------------------------------
    section("8. 保存并重新打开校验")
    save_path = os.path.join(workdir, "保存结果.pdf")
    written = doc.save(save_path)
    check(os.path.exists(written) and os.path.getsize(written) > 1000, f"原子保存成功：{written}")
    check(doc.is_dirty is False, "保存后脏标记清零")
    check(not os.path.exists(save_path + ".tmp"), "临时文件已清理")

    check2 = PdfDocument()
    check2.open(save_path)
    check(check2.page_count == doc.page_count, f"重新打开页数一致：{check2.page_count}")
    check("编辑测试" in check2.page_text(0), "重新打开后新加文字仍可提取（中文不乱码）")
    reopened_items = ann.list_annotations(check2.doc)
    reopened_kinds = {i.kind for i in reopened_items}
    expected = {"高亮", "矩形", "椭圆", "直线/箭头", "便签"}
    check(expected.issubset(reopened_kinds), f"重新打开后批注仍在：{'、'.join(sorted(reopened_kinds))}")
    check(all(i.ours for i in reopened_items), "重新打开后批注仍带本软件标记")

    page0 = check2.page(0)
    images = page0.get_images(full=True)
    check(len(images) >= 1, f"重新打开后首页仍包含图片对象 {len(images)} 个")

    pix = check2.render_page(0, 1.0, 1.0)
    check(pix.width > 500 and pix.height > 700, f"重新打开后渲染正常：{pix.width}x{pix.height}")
    check(pix.samples != b"" and any(b != 255 for b in pix.samples[:60000]), "渲染结果非空白（有内容）")

    # 水印文字在保存后仍然可提取（矢量文字）
    full_text = "".join(check2.page_text(i) for i in range(check2.page_count))
    check("内部资料" in full_text, "重新打开后水印文字仍可提取（矢量文字水印）")

    # 保存后文件体积合理
    size = os.path.getsize(save_path)
    check(size < 3 * 1024 * 1024, f"保存文件体积合理：{size / 1024:.0f} KB")

    # ------------------------------------------------------------------
    section("9. 回归：保存覆盖 / 批注身份 / 图片水印 ICC")

    # 9.1 打开文件 → 编辑 → 直接保存覆盖原文件（Windows 上不应再出现 WinError 5）
    overwrite_path = os.path.join(workdir, "覆盖 保存.pdf")
    shutil.copyfile(SAMPLE_ZH, overwrite_path)
    ow = PdfDocument()
    ow.open(overwrite_path)
    ow.rotate_pages([0], 90)
    written_ow = ow.save()
    check(os.path.abspath(written_ow) == os.path.abspath(overwrite_path), "保存覆盖已打开的文件（同一路径）成功")
    check(ow.is_dirty is False and os.path.isfile(overwrite_path), "覆盖保存后脏标记清零且文件存在")
    leftovers = [n for n in os.listdir(workdir) if n.startswith(".pdfsave_")]
    check(not leftovers, "覆盖保存后无临时文件残留")
    ow.rotate_pages([1], 90)
    check(ow.is_dirty is True and ow.undo_depth >= 1, "覆盖保存后仍可继续编辑（撤销栈可用）")
    check(ow.undo() and ow.page(0).rotation == 90 and ow.page(1).rotation == 0, "覆盖保存后撤销回到保存时的状态")
    ow.save()
    with pymupdf.open(overwrite_path) as reopened_ow:
        check(reopened_ow.page_count == 6 and reopened_ow[0].rotation == 90 and reopened_ow[1].rotation == 0,
              "再次覆盖保存后重开校验：页数与旋转正确")
    ow.close()

    # 9.2 加密文档：覆盖保存 + 撤销/重做 + 重开仍需密码
    enc_copy = os.path.join(workdir, "加密 副本.pdf")
    shutil.copyfile(SAMPLE_ENC, enc_copy)
    enc_doc = PdfDocument()
    enc_doc.open(enc_copy, "123456")
    enc_doc.rotate_pages([0], 90)
    enc_doc.undo()
    check(enc_doc.page(0).rotation == 0, "加密文档撤销后仍可读取页面（自动用打开密码重新认证）")
    enc_doc.redo()
    check(enc_doc.page(0).rotation == 90, "加密文档重做后旋转恢复")
    enc_written = enc_doc.save()
    check(os.path.abspath(enc_written) == os.path.abspath(enc_copy) and enc_doc.is_dirty is False,
          "加密文档保存覆盖已打开文件成功")
    enc_doc.close()
    enc_reopen = PdfDocument()
    try:
        enc_reopen.open(enc_copy)
        check(False, "覆盖保存后的加密文件应仍要求密码")
    except PdfPasswordRequired:
        check(True, "覆盖保存后的加密文件仍要求密码")
    enc_reopen.open(enc_copy, "123456")
    check(enc_reopen.is_encrypted and enc_reopen.page(0).rotation == 90, "用原密码打开覆盖保存的加密文件：内容正确且仍为加密")
    enc_reopen.close()

    # 9.3 批注唯一 /NM 身份 + 快照不再重编号（旧 xref 不误删其它批注）
    id_doc = PdfDocument()
    id_doc.open(SAMPLE_ZH)
    for maker in ("highlight", "note", "rect"):
        with id_doc.edit() as d:
            if maker == "highlight":
                ann.add_highlight(d[0], [pymupdf.Rect(60, 100, 260, 122)], content="回归高亮")
            elif maker == "note":
                ann.add_note(d[0], (120, 660), "回归便签")
            else:
                ann.add_shape(d[0], "rect", (80, 300), (220, 380))
    id_items = ann.list_annotations(id_doc.doc)
    check(len(id_items) == 3 and all(i.uid for i in id_items), "新建批注均写入唯一 /NM 标识")
    check(len({i.uid for i in id_items}) == 3, "三条批注的唯一标识互不相同")
    xrefs_before = [i.xref for i in id_items]
    id_doc.rotate_pages([0], 90)
    id_doc.undo()
    check([i.xref for i in ann.list_annotations(id_doc.doc)] == xrefs_before, "编辑 → 撤销后批注 xref 保持不变")
    id_doc.redo()
    id_doc.undo()
    check([i.xref for i in ann.list_annotations(id_doc.doc)] == xrefs_before, "编辑 → 重做 → 撤销后批注 xref 保持不变")
    note_item = id_items[1]
    with id_doc.edit() as d:
        removed_ok = ann.delete_annotation(d, note_item.page_index, note_item.xref, note_item.uid)
    check(removed_ok is True, "按 xref + uid 删除便签成功")
    with id_doc.edit() as d:
        stale = ann.delete_annotation(d, note_item.page_index, note_item.xref, note_item.uid)
    check(stale is False and [i.kind for i in ann.list_annotations(id_doc.doc)] == ["高亮", "矩形"],
          "旧 xref + 旧 uid 不会误删其它批注")
    remain = ann.list_annotations(id_doc.doc)
    with id_doc.edit() as d:
        wrong_uid = ann.delete_annotation(d, remain[0].page_index, remain[0].xref, "不匹配的uid")
        right_uid = ann.delete_annotation(d, remain[0].page_index, remain[0].xref, remain[0].uid)
    check(wrong_uid is False and right_uid is True, "uid 不匹配时拒绝删除，uid 匹配时才删除")
    check([i.kind for i in ann.list_annotations(id_doc.doc)] == ["矩形"], "uid 校验删除后剩余批注正确")
    id_doc.close()

    # 第三方批注（非本软件标记）不允许通过 delete_annotation 删除
    foreign_doc = pymupdf.open()
    foreign_page = foreign_doc.new_page()
    foreign_annot = foreign_page.add_rect_annot(pymupdf.Rect(20, 20, 80, 80))
    foreign_annot.set_info({"title": "其它软件"})
    foreign_annot.update()
    foreign_xref = int(foreign_annot.xref)
    check(ann.delete_annotation(foreign_doc, 0, foreign_xref) is False, "非本软件批注不会被 delete_annotation 删除")
    check(len(list(foreign_page.annots())) == 1, "第三方批注仍保留在页面上")
    foreign_doc.close()

    # 9.4 图片水印 ICC 回归：插图 → 删批注 → 加图片水印 → 保存重开仍可见
    icc_doc = PdfDocument()
    icc_doc.open(SAMPLE_ZH)
    with icc_doc.edit() as d:
        ann.add_highlight(d[0], [pymupdf.Rect(60, 100, 260, 122)], content="ICC 回归")
    with icc_doc.edit() as d:
        inserted = ann.insert_image_file(d[0], pymupdf.Rect(300, 500, 460, 575), STAMP_PNG)
    check(inserted is True, "回归：插入透明背景 PNG")
    icc_cs = [icc_doc.doc.xref_get_key(im[0], "ColorSpace") for im in icc_doc.page(0).get_images(full=True)]
    check(bool(icc_cs) and all(kind == "name" and value == "/DeviceRGB" for kind, value in icc_cs),
          f"插入图片的颜色空间统一为 /DeviceRGB：{icc_cs}")
    icc_items = ann.list_annotations(icc_doc.doc)
    with icc_doc.edit() as d:
        deleted = ann.delete_annotation(d, icc_items[0].page_index, icc_items[0].xref, icc_items[0].uid)
    check(deleted is True, "回归：删除高亮批注")
    before_icc = icc_doc.render_page(2, 1.0, 1.0).samples
    with icc_doc.edit() as d:
        touched_icc = wm.add_image_watermark(d, [2], wm.ImageWatermark(image_path=STAMP_PNG, opacity=0.6, scale=0.5))
    after_icc = icc_doc.render_page(2, 1.0, 1.0).samples
    diff_ratio = sum(1 for a, b in zip(before_icc, after_icc) if a != b) / max(1, len(before_icc))
    check(touched_icc == 1 and diff_ratio > 0.005,
          f"回归：删批注后图片水印立即可见（像素变化 {diff_ratio:.2%}）")
    wm_cs = [icc_doc.doc.xref_get_key(im[0], "ColorSpace") for im in icc_doc.page(2).get_images(full=True)]
    check(bool(wm_cs) and all(kind == "name" and value == "/DeviceRGB" for kind, value in wm_cs),
          f"图片水印的图片颜色空间为 /DeviceRGB：{wm_cs}")
    icc_out = os.path.join(workdir, "ICC回归.pdf")
    icc_doc.save(icc_out)
    icc_doc.close()
    icc_reopen = PdfDocument()
    icc_reopen.open(icc_out)
    reopened_after = icc_reopen.render_page(2, 1.0, 1.0).samples
    diff_reopen = sum(1 for a, b in zip(before_icc, reopened_after) if a != b) / max(1, len(before_icc))
    check(diff_reopen > 0.005, f"回归：保存并重新打开后图片水印仍可见（像素变化 {diff_reopen:.2%}）")
    icc_reopen.close()

    # ------------------------------------------------------------------
    section("10. 回归 D8/D9：无位移移动不改状态 / 保存目录不可创建统一报错")

    # 10.1 保存点脏标记：编辑 → 撤销回到初始状态后应为“干净”
    mv_doc = PdfDocument()
    mv_doc.open(SAMPLE_ZH)
    base_order = [mv_doc.page_text(i).strip()[:16] for i in range(mv_doc.page_count)]
    check(len(set(base_order)) == len(base_order) and all(base_order), f"D8 前置：样张每页文本互不相同：{base_order[:2]}")
    mv_doc.rotate_pages([0], 90)
    check(mv_doc.is_dirty is True and mv_doc.undo_depth == 1, "D8 前置：旋转后标脏且撤销栈深度为 1")
    check(mv_doc.undo() is True and mv_doc.can_redo is True, "D8 前置：撤销成功且可重做")
    check(mv_doc.is_dirty is False and mv_doc.undo_depth == 0, "D8 前置：撤销回到初始状态后脏标记自动清零")

    # 10.2 被边界挡住的移动：不进入 edit()，不改任何状态
    revision_before = mv_doc.revision
    blocked_first = mv_doc.move_pages([0], -1)
    check(blocked_first == [0], f"D8 第一页继续上移返回原位置：{blocked_first}")
    check(mv_doc.is_dirty is False and mv_doc.undo_depth == 0 and mv_doc.can_redo is True,
          "D8 被边界挡住的上移不标脏、不入撤销栈、不清重做栈")
    check(mv_doc.revision == revision_before, "D8 被边界挡住的移动不递增 revision")
    last_index = mv_doc.page_count - 1
    blocked_last = mv_doc.move_pages([last_index], 1)
    check(blocked_last == [last_index] and mv_doc.is_dirty is False and mv_doc.undo_depth == 0,
          f"D8 最后一页继续下移同样不改变状态：{blocked_last}")
    check([mv_doc.page_text(i).strip()[:16] for i in range(mv_doc.page_count)] == base_order, "D8 被挡住的移动后页序不变")

    # 10.3 delta == 0 同样不得修改状态
    zero_move = mv_doc.move_pages([1], 0)
    check(zero_move == [1] and mv_doc.is_dirty is False and mv_doc.undo_depth == 0 and mv_doc.can_redo is True,
          "D8 位移为 0 时不改任何状态")

    # 10.4 真正移动：行为保持（进入 edit()、标脏、清重做栈、返回新位置）
    real_move = mv_doc.move_pages([0], 1)
    check(real_move == [1], f"D8 真正下移返回新位置：{real_move}")
    check(mv_doc.page_text(0).strip()[:16] == base_order[1] and mv_doc.page_text(1).strip()[:16] == base_order[0],
          "D8 真正下移后页序交换正确")
    check(mv_doc.is_dirty is True and mv_doc.undo_depth == 1 and mv_doc.can_redo is False,
          "D8 真正移动后标脏、入撤销栈、清空重做栈")
    check(mv_doc.undo() is True and mv_doc.is_dirty is False and mv_doc.can_redo is True,
          "D8 真正移动撤销后回到保存点（干净）")
    check(mv_doc.redo() is True and mv_doc.is_dirty is True, "D8 重做后再次标脏")

    # 10.5 保存后保存点前移：离开保存点脏、回到保存点干净、干净状态不可达时保持脏
    mv_path = os.path.join(workdir, "D8 移动.pdf")
    mv_doc.save(mv_path)  # 保存点 = 已下移状态（undo 栈深度 1）
    check(mv_doc.is_dirty is False, "D8 保存后脏标记清零")
    mv_doc.undo()
    check(mv_doc.is_dirty is True and mv_doc.can_redo is True, "D8 保存后撤销（离开保存点）标脏且可重做")
    mv_doc.redo()
    check(mv_doc.is_dirty is False, "D8 重做回到保存点后恢复干净")
    mv_doc.undo()
    mv_doc.rotate_pages([0], 180)
    check(mv_doc.is_dirty is True and mv_doc.can_redo is False, "D8 撤销后分支新编辑：标脏且重做栈清空")
    mv_doc.undo()
    check(mv_doc.is_dirty is True, "D8 保存点已不可达时撤销后仍保持脏标记")
    mv_doc.save(mv_path)
    check(mv_doc.is_dirty is False, "D8 重新保存后恢复干净")
    mv_doc.close()

    # 10.6 D9：保存目录无法创建时抛 PdfError（不再是 PermissionError / OSError），且不破坏状态
    d9_doc = PdfDocument()
    d9_doc.open(SAMPLE_ZH)
    d9_doc.rotate_pages([0], 90)
    path_before = d9_doc.path
    dirty_before = d9_doc.is_dirty
    pages_before = d9_doc.page_count
    # 找一个必定无法创建的父目录：优先用不存在的盘符，否则用“把文件当目录”
    blocked_root = "Z:\\" if not os.path.exists("Z:\\") else None
    if blocked_root is not None:
        bad_target = os.path.join(blocked_root, "qa_no_such_drive_9f3a", "out.pdf")
    else:
        blocker = os.path.join(workdir, "blocker.txt")
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("blocker")
        bad_target = os.path.join(blocker, "out.pdf")
    d9_error: Exception | None = None
    try:
        d9_doc.save(bad_target)
    except PdfError as exc:
        d9_error = exc
    except Exception as exc:  # noqa: BLE001 - 用于断言不会被其它异常类型取代
        d9_error = exc
    check(isinstance(d9_error, PdfError), f"D9 保存到无法创建的目录抛 PdfError：{type(d9_error).__name__}")
    check(isinstance(d9_error, PdfError) and "保存失败" in str(d9_error) and "目标路径" in str(d9_error),
          "D9 错误信息为中文并含目标路径")
    check(d9_doc.path == path_before and d9_doc.is_open is True and d9_doc.page_count == pages_before,
          "D9 保存失败后文档路径 / 打开状态 / 页数不变")
    check(d9_doc.is_dirty == dirty_before, "D9 保存失败后脏标记保持不变")
    check(not [n for n in os.listdir(workdir) if n.startswith(".pdfsave_")], "D9 保存失败后无临时文件残留")
    check(d9_doc.render_page(0, 0.5, 0.5).width > 0, "D9 保存失败后文档仍可正常渲染使用")
    d9_ok_path = os.path.join(workdir, "D9 重试.pdf")
    d9_written = d9_doc.save(d9_ok_path)
    check(os.path.isfile(d9_written) and d9_doc.is_dirty is False, "D9 保存失败后仍可正常另存到合法路径")
    d9_doc.close()

    # ------------------------------------------------------------------
    section("11. 回归 D10：撤销栈满 20 步时失败编辑的保存点标记")
    d10_dir = os.path.join(workdir, "D10")
    os.makedirs(d10_dir, exist_ok=True)

    def failed_edit(d10_doc: PdfDocument) -> None:
        """触发一次会被回滚的失败编辑（页码越界）。"""
        try:
            d10_doc.rotate_pages([99], 90)
        except PdfPageRangeError:
            return
        raise AssertionError("越界旋转应当抛出 PdfPageRangeError")

    def annot_count(d10_doc: PdfDocument) -> int:
        """当前文档批注总数。"""
        return len(ann.list_annotations(d10_doc.doc))

    def add_note_edit(d10_doc: PdfDocument, text: str) -> None:
        """做一次“加便签”的编辑。"""
        with d10_doc.edit() as edited:
            ann.add_note(edited[0], (60, 60), text)

    # 11.1 场景 A：20 次编辑（栈满）→ 失败编辑 → 撤销到底，脏标记必须与真实状态一致
    a_doc = PdfDocument()
    a_doc.open(SAMPLE_ZH)
    for i in range(20):
        add_note_edit(a_doc, f"D10-A-{i}")
    check(a_doc.undo_depth == 20 and a_doc._save_marker == 0 and a_doc.is_dirty is True,
          f"D10-A 前置：栈满 20 步、保存点为 0、已标脏（depth={a_doc.undo_depth} marker={a_doc._save_marker}）")
    failed_edit(a_doc)
    check(a_doc.undo_depth == 19, f"D10-A 失败编辑回滚后撤销栈深度 20 → {a_doc.undo_depth}")
    check(a_doc._save_marker == -1 and a_doc.is_dirty is True,
          f"D10-A 保存点快照随丢弃消失，标记正确变为 -1（marker={a_doc._save_marker}）")
    check(annot_count(a_doc) == 20, f"D10-A 失败编辑未留下副作用（批注 {annot_count(a_doc)} 条）")
    undone = 0
    while a_doc.can_undo:
        a_doc.undo()
        undone += 1
    check(undone == 19 and a_doc.undo_depth == 0 and annot_count(a_doc) == 1,
          f"D10-A 撤销到底：{undone} 步、剩 {annot_count(a_doc)} 条便签")
    check(a_doc.is_dirty is True,
          "D10-A 撤销到底内容（1 条便签）≠ 磁盘内容（0 条）→ 必须仍为已修改（不再误报干净）")
    check(a_doc.undo() is False and a_doc.is_dirty is True, "D10-A 到底后再撤销为空操作且标记不变")
    a_doc.close()

    # 11.2 场景 B：保存点在栈中 + 5 次编辑挤掉最旧 → 失败编辑 → 逐次撤销校验 dirty 与内容一致
    b_path = os.path.join(d10_dir, "b.pdf")
    b_doc = PdfDocument()
    b_doc.open(SAMPLE_ZH)
    for i in range(15):
        add_note_edit(b_doc, f"D10-B-{i}")
    b_doc.rotate_pages([0], 270)
    b_doc.save(b_path)
    saved_notes = annot_count(b_doc)
    saved_rotation = b_doc.page(0).rotation
    check(saved_rotation == 270 and b_doc.is_dirty is False and b_doc._save_marker == b_doc.undo_depth,
          f"D10-B 前置：保存后 marker=depth={b_doc.undo_depth}、脏标记清零")
    for i in range(5):
        add_note_edit(b_doc, f"D10-B-ext-{i}")
    check(b_doc.undo_depth == 20 and b_doc._save_marker == b_doc.undo_depth - 5,
          f"D10-B 5 次编辑挤掉最旧快照：marker 随之下移到 {b_doc._save_marker}")
    marker_before_fail = b_doc._save_marker
    depth_before_fail = b_doc.undo_depth
    failed_edit(b_doc)
    check(b_doc.undo_depth == depth_before_fail - 1 and b_doc._save_marker == marker_before_fail - 1,
          f"D10-B 失败编辑后深度 {depth_before_fail}→{b_doc.undo_depth}、marker {marker_before_fail}→{b_doc._save_marker}（按丢弃数同步前移）")
    check(b_doc.is_dirty is True, "D10-B 失败编辑后仍为已修改")
    match_depths: list[int] = []
    mismatch: list[str] = []
    while b_doc.can_undo:
        b_doc.undo()
        same_content = annot_count(b_doc) == saved_notes and b_doc.page(0).rotation == saved_rotation
        if same_content:
            match_depths.append(b_doc.undo_depth)
        expected_dirty = not same_content
        if b_doc.is_dirty is not expected_dirty:
            mismatch.append(f"depth={b_doc.undo_depth} dirty={b_doc.is_dirty} 内容一致={same_content}")
    check(not mismatch, f"D10-B 逐次撤销的 dirty 与“内容是否等于保存内容”完全一致：{mismatch or '全部一致'}")
    check(match_depths == [b_doc._save_marker],
          f"D10-B 只有保存内容所在深度（{match_depths}）判为干净，与 marker={b_doc._save_marker} 相等")
    b_doc.close()

    # 11.3 满栈下连续两次失败编辑：每次只丢 1 个旧快照，标记不能错位
    c_doc = PdfDocument()
    c_doc.open(SAMPLE_ZH)
    for i in range(20):
        add_note_edit(c_doc, f"D10-C-{i}")
    failed_edit(c_doc)
    depth_1, marker_1 = c_doc.undo_depth, c_doc._save_marker
    failed_edit(c_doc)
    check(c_doc.undo_depth == depth_1 == 19 and c_doc._save_marker == -1 and c_doc.is_dirty is True,
          f"D10-C 连续两次失败编辑：depth 保持 {c_doc.undo_depth}、marker 保持 {c_doc._save_marker}")
    check(c_doc.undo_depth == depth_1 and marker_1 == -1, "D10-C 第一次失败后的 depth/marker 已正确")
    while c_doc.can_undo:
        c_doc.undo()
    check(c_doc.undo_depth == 0 and c_doc.is_dirty is True, "D10-C 撤销到底仍为已修改")
    c_doc.close()

    # 11.4 栈未满时失败编辑：marker / depth / dirty 保持原值
    d_doc = PdfDocument()
    d_doc.open(SAMPLE_ZH)
    d_doc.rotate_pages([0], 90)
    d_doc.undo()
    check(d_doc.is_dirty is False and d_doc._save_marker == 0 and d_doc.undo_depth == 0 and d_doc.can_redo is True,
          "D10-D 前置：撤销回未修改状态（干净、可重做）")
    failed_edit(d_doc)
    check(d_doc.undo_depth == 0 and d_doc._save_marker == 0 and d_doc.is_dirty is False,
          "D10-D 栈未满时失败编辑不改变 depth/marker/dirty（保持干净）")
    check(d_doc.can_redo is False, "D10-D 失败编辑与成功编辑一样会清空重做栈（干净标记仍精确对应深度 0）")
    d_doc.rotate_pages([1], 90)
    check(d_doc.page(1).rotation == 90 and d_doc.is_dirty is True and d_doc.undo_depth == 1,
          "D10-D 失败编辑后可继续正常编辑（标脏并进入撤销栈）")
    d_doc.close()

    # 11.4b 保存点位于重做分支（marker > depth）时失败编辑：标记应变为 -1（重做栈已清空）
    g_path = os.path.join(d10_dir, "g.pdf")
    g_doc = PdfDocument()
    g_doc.open(SAMPLE_ZH)
    g_doc.rotate_pages([0], 90)
    g_doc.save(g_path)
    check(g_doc._save_marker == 1 and g_doc.is_dirty is False, "D10-G 前置：保存后 marker=1、干净")
    g_doc.undo()
    check(g_doc.undo_depth == 0 and g_doc._save_marker == 1 and g_doc.is_dirty is True and g_doc.can_redo is True,
          "D10-G 前置：撤销后 depth=0、marker=1 > depth（保存点在重做分支）")
    failed_edit(g_doc)
    check(g_doc._save_marker == -1 and g_doc.is_dirty is True, "D10-G 失败编辑后保存点标记置 -1（重做分支已被清空）")
    g_doc.undo()
    g_doc.undo()
    check(g_doc.undo_depth == 0 and g_doc.is_dirty is True, "D10-G 撤销不再可能误判为干净")
    g_doc.close()

    # 11.5 新建文档（marker=-1）栈满后失败编辑：标记保持 -1，撤销到底仍为已修改
    e_doc = PdfDocument()
    e_doc.new_blank()
    for _ in range(20):
        e_doc.rotate_pages([0], 90)
    check(e_doc.undo_depth == 20 and e_doc._save_marker == -1 and e_doc.is_dirty is True,
          "D10-E 前置：新建文档栈满时 marker 仍为 -1")
    failed_edit(e_doc)
    check(e_doc.undo_depth == 19 and e_doc._save_marker == -1 and e_doc.is_dirty is True,
          "D10-E 失败编辑后 marker 保持 -1")
    while e_doc.can_undo:
        e_doc.undo()
    check(e_doc.undo_depth == 0 and e_doc.is_dirty is True, "D10-E 撤销到底新建未保存文档仍为已修改")
    e_doc.undo()
    check(e_doc.is_dirty is True, "D10-E 到底后继续撤销不会误清脏标记")
    e_doc.close()

    # 11.6 加密文档同样正确（回滚后仍可继续编辑 / 保存）
    f_path = os.path.join(d10_dir, "f.pdf")
    f_doc = PdfDocument()
    f_doc.open(SAMPLE_ENC, "123456")
    for i in range(18):
        add_note_edit(f_doc, f"D10-F-{i}")
    check(f_doc.undo_depth == 18 and f_doc.is_dirty is True, "D10-F 前置：加密文档 18 步编辑")
    failed_edit(f_doc)
    check(f_doc.undo_depth == 18 and f_doc._save_marker == 0 and f_doc.is_dirty is True,
          "D10-F 加密文档栈未满时失败编辑保持 depth/marker/dirty（回滚后仍可读取）")
    while f_doc.can_undo:
        f_doc.undo()
    check(f_doc.undo_depth == 0 and f_doc.is_encrypted is True, "D10-F 加密文档撤销到底后仍可读取（自动重新认证）")
    with f_doc.edit() as edited:
        ann.add_note(edited[0], (80, 80), "D10-F-加密后编辑")
    f_doc.save(f_path)
    f_doc.close()
    f_reopen = PdfDocument()
    try:
        f_reopen.open(f_path)
        check(False, "D10-F 加密文档保存后重开应仍要求密码")
    except PdfPasswordRequired:
        check(True, "D10-F 加密文档失败回滚后仍可编辑并保存（重开仍需密码）")
    f_reopen.close()

    # ------------------------------------------------------------------
    section("12. 撤销栈 / 内存占用")
    print(f"  当前撤销栈深度：{doc.undo_depth}")

    doc.close()
    check2.close()

    failed = [name for ok_flag, name in _results if not ok_flag]
    print("\n" + "=" * 64)
    print(f"共 {len(_results)} 项检查，通过 {len(_results) - len(failed)} 项，失败 {len(failed)} 项")
    if failed:
        for name in failed:
            print("  [FAIL] " + name)
        print("IS_PASS: NO")
        return 1
    print("IS_PASS: YES")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
