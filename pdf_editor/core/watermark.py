"""水印：文字水印与图片水印（纯逻辑，不依赖 Qt）。

实现思路：为每一页生成一张与页面同尺寸的“透明叠加页”，
在叠加页上用 ``TextWriter`` 绘制（支持透明、旋转、平铺），
最后通过 ``Page.show_pdf_page(overlay=True)`` 合并进目标页。
这样得到的是真正的矢量文字水印，清晰、可缩放、可被撤销。
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Sequence

import pymupdf

from pdf_editor.core.annotations import (
    force_device_rgb,
    make_transparent_pixmap,
    resolve_font_file,
    subset_document_fonts,
)

# 单个水印的位置选项（值 -> 中文标签由 UI 提供）
POSITION_CENTER = "center"
POSITION_TOP_LEFT = "top_left"
POSITION_TOP_RIGHT = "top_right"
POSITION_BOTTOM_LEFT = "bottom_left"
POSITION_BOTTOM_RIGHT = "bottom_right"
POSITION_TILE = "tile"


@dataclass
class TextWatermark:
    """文字水印参数。"""

    text: str = "内部资料"
    font_label: str = "微软雅黑 粗体"
    font_size: float = 48.0
    color: tuple[float, float, float] = (1.0, 0.36, 0.22)
    opacity: float = 0.18
    angle: float = -35.0
    tile: bool = True
    position: str = POSITION_CENTER


@dataclass
class ImageWatermark:
    """图片水印参数。"""

    image_path: str = ""
    opacity: float = 0.25
    scale: float = 0.45
    position: str = POSITION_CENTER
    tile: bool = False
    rotate: int = 0


def _load_font(font_label: str) -> pymupdf.Font:
    """加载字体；找不到字体文件时退回内置中文字体。"""
    path = resolve_font_file(font_label)
    if path:
        try:
            return pymupdf.Font(fontfile=path)
        except Exception:  # noqa: BLE001 - 字体文件异常时回退
            pass
    try:
        return pymupdf.Font(fontname="china-s")
    except Exception:  # noqa: BLE001
        return pymupdf.Font("helv")


def add_text_watermark(doc: pymupdf.Document, page_indices: Sequence[int], options: TextWatermark) -> int:
    """给指定页面添加文字水印。

    Args:
        doc: 目标文档（会被直接修改）。
        page_indices: 0 基页面序号列表。
        options: 文字水印参数。

    Returns:
        实际处理的页数。

    Raises:
        ValueError: 水印文字为空或没有有效页面。
    """
    text = (options.text or "").strip()
    if not text:
        raise ValueError("请输入水印文字")
    pages = [int(i) for i in page_indices if 0 <= int(i) < doc.page_count]
    if not pages:
        raise ValueError("没有可添加水印的页面")

    font = _load_font(options.font_label)
    font_size = max(6.0, float(options.font_size))
    color = tuple(float(c) for c in list(options.color)[:3])
    opacity = max(0.02, min(1.0, float(options.opacity)))
    angle = float(options.angle)
    text_width = max(1.0, float(font.text_length(text, fontsize=font_size)))
    touched = 0

    for page_index in pages:
        page = doc[page_index]
        width, height = float(page.rect.width), float(page.rect.height)
        if width < 4 or height < 4:
            continue
        overlay_doc = pymupdf.open()
        try:
            overlay_page = overlay_doc.new_page(width=width, height=height)
            writer = pymupdf.TextWriter(overlay_page.rect)
            cx, cy = width / 2.0, height / 2.0

            if options.tile:
                diagonal = math.hypot(width, height)
                step_x = max(text_width * 1.45, 80.0)
                step_y = max(font_size * 3.2, 60.0)
                nx = int(diagonal / step_x) + 1
                ny = int(diagonal / step_y) + 1
                for iy in range(-ny, ny + 1):
                    for ix in range(-nx, nx + 1):
                        x = cx + ix * step_x - text_width / 2.0 + (step_x * 0.5 if iy % 2 else 0.0)
                        baseline = cy + iy * step_y
                        writer.append((x, baseline), text, font=font, fontsize=font_size)
                pivot = pymupdf.Point(cx, cy)
                writer.write_text(
                    overlay_page, color=color, opacity=opacity,
                    morph=(pivot, pymupdf.Matrix(angle)),
                )
            else:
                margin_x = max(10.0, width * 0.06)
                margin_y = max(10.0, height * 0.06)
                x, baseline = cx - text_width / 2.0, cy + font_size * 0.35
                if options.position == POSITION_TOP_LEFT:
                    x, baseline = margin_x, margin_y + font_size
                elif options.position == POSITION_TOP_RIGHT:
                    x, baseline = width - margin_x - text_width, margin_y + font_size
                elif options.position == POSITION_BOTTOM_LEFT:
                    x, baseline = margin_x, height - margin_y
                elif options.position == POSITION_BOTTOM_RIGHT:
                    x, baseline = width - margin_x - text_width, height - margin_y
                writer.append((x, baseline), text, font=font, fontsize=font_size)
                pivot = pymupdf.Point(x + text_width / 2.0, baseline - font_size * 0.35)
                if abs(angle) > 0.01:
                    writer.write_text(
                        overlay_page, color=color, opacity=opacity,
                        morph=(pivot, pymupdf.Matrix(angle)),
                    )
                else:
                    writer.write_text(overlay_page, color=color, opacity=opacity)

            page.show_pdf_page(page.rect, overlay_doc, 0, overlay=True)
            touched += 1
        finally:
            overlay_doc.close()

    # 每页的叠加层都会带入一份字体，这里统一子集化，避免文件因水印字体暴涨
    if touched:
        subset_document_fonts(doc)
    return touched


def _insert_watermark_image(page: pymupdf.Page, rect: pymupdf.Rect, pixmap: pymupdf.Pixmap, rotate: int) -> None:
    """把水印图片贴到页面上，并把颜色空间规范为纯 DeviceRGB（不依赖 ICC 流）。"""
    xref = page.insert_image(rect, pixmap=pixmap, keep_proportion=True, overlay=True, rotate=rotate)
    if isinstance(xref, int):
        force_device_rgb(page, xref)


def add_image_watermark(doc: pymupdf.Document, page_indices: Sequence[int], options: ImageWatermark) -> int:
    """给指定页面添加图片水印（保留透明通道，可设置不透明度）。

    Args:
        doc: 目标文档（会被直接修改）。
        page_indices: 0 基页面序号列表。
        options: 图片水印参数。

    Returns:
        实际处理的页数。

    Raises:
        ValueError: 图片路径无效或没有有效页面。
    """
    path = options.image_path or ""
    if not path or not os.path.isfile(path):
        raise ValueError("请选择有效的水印图片文件")
    pages = [int(i) for i in page_indices if 0 <= int(i) < doc.page_count]
    if not pages:
        raise ValueError("没有可添加水印的页面")

    opacity = max(0.02, min(1.0, float(options.opacity)))
    scale = max(0.05, min(1.0, float(options.scale)))
    rotate = int(options.rotate) % 360
    rotate = rotate - rotate % 90  # insert_image 仅支持 90 的整数倍
    # make_transparent_pixmap 统一输出纯 DeviceRGB（丢弃 ICC），配合 force_device_rgb 双保险
    pixmap = make_transparent_pixmap(path, opacity)
    img_w, img_h = float(pixmap.width), float(pixmap.height)
    if img_w < 1 or img_h < 1:
        raise ValueError("水印图片尺寸无效")
    natural_w = img_w * 72.0 / 96.0  # 按 96dpi 估算的自然尺寸（pt）
    natural_h = img_h * 72.0 / 96.0
    touched = 0

    for page_index in pages:
        page = doc[page_index]
        width, height = float(page.rect.width), float(page.rect.height)
        if width < 4 or height < 4:
            continue
        base_w = min(natural_w, width * scale)
        ratio = base_w / img_w
        box_w, box_h = img_w * ratio, img_h * ratio
        if box_h > height * scale:
            ratio = (height * scale) / img_h
            box_w, box_h = img_w * ratio, img_h * ratio

        if options.tile:
            step_x = box_w * 1.6
            step_y = box_h * 1.6
            nx = max(1, int(width / step_x) + 1)
            ny = max(1, int(height / step_y) + 1)
            for iy in range(ny):
                for ix in range(nx):
                    x0 = 0.05 * width + ix * step_x
                    y0 = 0.05 * height + iy * step_y
                    rect = pymupdf.Rect(x0, y0, x0 + box_w, y0 + box_h)
                    if rect.x0 >= width - 4 or rect.y0 >= height - 4:
                        continue
                    _insert_watermark_image(page, rect, pixmap, rotate)
            touched += 1
            continue

        margin_x = width * 0.06
        margin_y = height * 0.06
        x0, y0 = (width - box_w) / 2.0, (height - box_h) / 2.0
        if options.position == POSITION_TOP_LEFT:
            x0, y0 = margin_x, margin_y
        elif options.position == POSITION_TOP_RIGHT:
            x0, y0 = width - margin_x - box_w, margin_y
        elif options.position == POSITION_BOTTOM_LEFT:
            x0, y0 = margin_x, height - margin_y - box_h
        elif options.position == POSITION_BOTTOM_RIGHT:
            x0, y0 = width - margin_x - box_w, height - margin_y - box_h
        _insert_watermark_image(page, pymupdf.Rect(x0, y0, x0 + box_w, y0 + box_h), pixmap, rotate)
        touched += 1

    return touched
