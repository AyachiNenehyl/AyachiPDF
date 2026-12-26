"""生成演示 / 自测用的示例 PDF 与图片到 ``samples/`` 目录。

用法::

    .venv/Scripts/python.exe scripts/make_samples.py

生成内容：
- ``samples/sample_zh.pdf``        6 页中文示例文档（含标题、正文、表格）
- ``samples/sample_b.pdf``         3 页中文文档（用于合并 / 插入演示）
- ``samples/sample_encrypted.pdf`` 加密文档（打开密码 123456）
- ``samples/stamp.png``            带透明背景的红色电子签名（用于插入图片 / 图片水印）
- ``samples/broken.pdf``           故意损坏的文件（用于验证错误提示）
"""

from __future__ import annotations

import os
import sys

import pymupdf

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

SAMPLES_DIR = os.path.join(PROJECT_ROOT, "samples")

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
]


def _pick_font() -> str | None:
    """挑选一个可用的中文字体文件。"""
    for path in FONT_CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def _write_paragraph(page: pymupdf.Page, rect: pymupdf.Rect, text: str, fontfile: str | None,
                     fontsize: float = 11.0, color=(0.15, 0.15, 0.15)) -> None:
    """在指定区域写入一段中文（字体缺失时退回内置中文字体）。"""
    if fontfile:
        rc = page.insert_textbox(rect, text, fontname="samp", fontfile=fontfile, fontsize=fontsize, color=color)
        if rc >= 0:
            return
    page.insert_textbox(rect, text, fontname="china-s", fontsize=fontsize, color=color)


def build_chinese_pdf(path: str, page_count: int, title: str) -> None:
    """生成一份多页中文示例 PDF。"""
    fontfile = _pick_font()
    doc = pymupdf.open()
    body_lines = [
        "本文件由 PDF 编辑器自带的示例生成脚本创建，用于验证打开、渲染、缩放、旋转、删除、合并等基础能力。",
        "PDF（Portable Document Format）是一种跨平台的电子文档格式，能够保留字体、矢量图形与版面信息。",
        "中文排版需要嵌入支持中日韩字符的字体，本示例使用系统中的微软雅黑、黑体或宋体字体文件完成嵌入。",
        "在编辑过程中，可以直接在页面上添加文字、高亮、手绘墨迹、形状、图片与便签，并支持撤销与重做。",
    ]
    for index in range(page_count):
        page = doc.new_page(width=595.28, height=841.89)
        # 页眉色条
        page.draw_rect(pymupdf.Rect(0, 0, 595.28, 64), color=None, fill=(1.0, 0.36, 0.22))
        page.insert_textbox(
            pymupdf.Rect(36, 16, 560, 52), f"{title} · 第 {index + 1} 页",
            fontname="samp" if fontfile else "china-s", fontfile=fontfile, fontsize=18,
            color=(1.0, 1.0, 1.0), align=0,
        )
        # 小标题
        _write_paragraph(
            page, pymupdf.Rect(36, 92, 560, 124),
            f"第 {index + 1} 章　示例文档",
            fontfile, fontsize=15.0, color=(0.1, 0.1, 0.1),
        )
        # 正文
        text = "\n".join(body_lines[(index + offset) % len(body_lines)] for offset in range(3))
        _write_paragraph(page, pymupdf.Rect(36, 130, 560, 330), text, fontfile, fontsize=11.0)

        # 伪表格
        top = 350
        page.draw_rect(pymupdf.Rect(36, top, 560, top + 150), color=(0.75, 0.75, 0.75), width=1)
        for row in range(1, 5):
            y = top + row * 30
            page.draw_line((36, y), (560, y), color=(0.82, 0.82, 0.82), width=0.8)
        headers = ["序号", "项目", "数量", "备注"]
        col_x = [44, 120, 300, 420]
        for col, head in enumerate(headers):
            _write_paragraph(
                page, pymupdf.Rect(col_x[col], top + 4, col_x[col] + 170, top + 30),
                head, fontfile, fontsize=10.5, color=(0.1, 0.1, 0.1),
            )
        for row in range(4):
            values = [str(row + 1 + index * 4), "示例条目", f"{10 + row * 5}", "核对无误"]
            for col, value in enumerate(values):
                _write_paragraph(
                    page, pymupdf.Rect(col_x[col], top + 34 + row * 30, col_x[col] + 170, top + 60 + row * 30),
                    value, fontfile, fontsize=10.0, color=(0.2, 0.2, 0.2),
                )

        # 页脚
        page.draw_line((36, 780), (560, 780), color=(0.82, 0.82, 0.82), width=0.8)
        _write_paragraph(
            page, pymupdf.Rect(36, 786, 560, 810),
            f"AyachiPDF编辑器示例文档　第 {index + 1} 页 / 共 {page_count} 页　（关键词：报告、示例、编辑）",
            fontfile, fontsize=9.0, color=(0.45, 0.45, 0.45),
        )
    # 中文字体文件很大，做一次字体子集化让示例文件保持小巧
    try:
        doc.subset_fonts()
    except Exception:  # noqa: BLE001 - 子集化失败不影响示例生成
        pass
    doc.save(path, garbage=4, deflate=True, clean=True)
    doc.close()


def build_stamp_png(path: str) -> None:
    """生成一张带透明背景的红色电子签名 PNG。"""
    fontfile = _pick_font()
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=140)
    page.draw_rect(pymupdf.Rect(6, 6, 294, 134), color=(0.86, 0.16, 0.16), width=6)
    page.insert_textbox(
        pymupdf.Rect(20, 30, 280, 110), "张三 签名",
        fontname="samp" if fontfile else "china-s", fontfile=fontfile, fontsize=40,
        color=(0.86, 0.16, 0.16), align=1,
    )
    pix = page.get_pixmap(dpi=150, alpha=False)
    width, height, samples = pix.width, pix.height, pix.samples
    rgba = bytearray(width * height * 4)
    for i in range(width * height):
        r = samples[i * 3]
        g = samples[i * 3 + 1]
        b = samples[i * 3 + 2]
        is_bg = r > 240 and g > 240 and b > 240
        offset = i * 4
        rgba[offset] = 255
        rgba[offset + 1] = 255
        rgba[offset + 2] = 255
        rgba[offset + 3] = 0 if is_bg else 255
        if not is_bg:
            rgba[offset] = r
            rgba[offset + 1] = g
            rgba[offset + 2] = b
    out = pymupdf.Pixmap(pymupdf.csRGB, width, height, bytes(rgba), True)
    out.save(path)
    doc.close()


def main() -> int:
    """生成全部示例文件。"""
    os.makedirs(SAMPLES_DIR, exist_ok=True)
    sample_zh = os.path.join(SAMPLES_DIR, "sample_zh.pdf")
    sample_b = os.path.join(SAMPLES_DIR, "sample_b.pdf")
    sample_enc = os.path.join(SAMPLES_DIR, "sample_encrypted.pdf")
    sample_broken = os.path.join(SAMPLES_DIR, "broken.pdf")
    stamp = os.path.join(SAMPLES_DIR, "stamp.png")

    build_chinese_pdf(sample_zh, 6, "示例报告")
    build_chinese_pdf(sample_b, 3, "附录文档")

    # 加密文档：打开密码 123456
    doc = pymupdf.open(sample_b)
    doc.save(sample_enc, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="owner123", user_pw="123456")
    doc.close()

    build_stamp_png(stamp)

    with open(sample_broken, "wb") as handle:
        handle.write(b"%PDF-1.7\n% this file is intentionally broken for testing\nnot a real pdf body\n")

    print("示例文件已生成：")
    for item in (sample_zh, sample_b, sample_enc, sample_broken, stamp):
        size = os.path.getsize(item) if os.path.exists(item) else 0
        print(f"  - {item}  ({size} 字节)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
