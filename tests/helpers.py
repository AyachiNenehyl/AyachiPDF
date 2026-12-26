"""QA 测试公共工具（纯 Python，不依赖 Qt，供 core / gui 测试复用）。"""

from __future__ import annotations

import os
import time

import pymupdf


def wait_until(app, condition, timeout: float = 5.0, interval: float = 0.02) -> bool:
    """处理 Qt 事件直到条件满足或超时（GUI 测试用）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(interval)
    app.processEvents()
    return bool(condition())

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
TMP_ROOT = os.path.join(TESTS_DIR, "_tmp")
SHOT_DIR = os.path.join(TESTS_DIR, "_screenshots")
SAMPLES_DIR = os.path.join(PROJECT_ROOT, "samples")

SAMPLE_ZH = os.path.join(SAMPLES_DIR, "sample_zh.pdf")
SAMPLE_B = os.path.join(SAMPLES_DIR, "sample_b.pdf")
SAMPLE_ENC = os.path.join(SAMPLES_DIR, "sample_encrypted.pdf")
BROKEN_PDF = os.path.join(SAMPLES_DIR, "broken.pdf")
STAMP_PNG = os.path.join(SAMPLES_DIR, "stamp.png")


def make_numbered_pdf(path: str, count: int = 6, prefix: str = "PAGE") -> str:
    """生成一份每页带唯一大字标签与不同底色的测试 PDF。

    每页文本形如 ``PAGE1``、``PAGE2``（便于按文本判断页面顺序），
    且每页左上角绘制不同颜色的小色块（便于像素级判断内容变化）。
    """
    doc = pymupdf.open()
    for index in range(count):
        page = doc.new_page(width=595.28, height=841.89)
        page.insert_text(
            (72, 120), f"{prefix}{index + 1}", fontname="helv", fontsize=36,
            color=(0.1, 0.1, 0.1),
        )
        # 不同页面使用不同底色块，确保 render 结果可区分
        shade = 0.25 + 0.1 * (index % 5)
        page.draw_rect(pymupdf.Rect(72, 180, 220, 300), color=None, fill=(shade, 0.4, 0.7 - shade * 0.5))
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


def mean_abs_diff(a: bytes, b: bytes, max_samples: int = 120000) -> float:
    """两个 RGB 字节串的平均绝对差（按像素抽样，三个通道都计入）。

    第 2 轮修正：早期版本按“字节下标等步长”抽样，当步长是 3 的倍数时只会采到
    R 通道，若变化只发生在 G/B 通道（例如默认水印色 #FF5C38 叠在白底上，R 仍为
    255）会得到 0 的假阴性。现在按像素对齐抽样并累加三个通道。
    """
    n = min(len(a), len(b))
    if n == 0:
        return 0.0
    pixels = n // 3
    if pixels <= 0:
        return sum(abs(a[i] - b[i]) for i in range(n)) / n
    step = max(1, pixels // max_samples)
    total = 0
    count = 0
    for p in range(0, pixels, step):
        i = p * 3
        total += abs(a[i] - b[i]) + abs(a[i + 1] - b[i + 1]) + abs(a[i + 2] - b[i + 2])
        count += 3
    return total / max(1, count)


def render_bytes(document, page_index: int = 0, zoom: float = 1.0) -> bytes:
    """渲染某页并返回 RGB 字节串（便于比较像素）。"""
    pix = document.render_page(page_index, zoom)
    return bytes(pix.samples)


def make_transparent_annotation_pdf(path: str, count: int = 3) -> str:
    """生成每页含一条“其它来源”批注的 PDF（用于验证批注来源识别）。"""
    doc = pymupdf.open()
    for index in range(count):
        page = doc.new_page(width=595.28, height=841.89)
        page.insert_text((72, 100), f"FOREIGN {index + 1}", fontname="helv", fontsize=24)
        annot = page.add_text_annot(pymupdf.Point(100, 200), f"第三方批注 {index + 1}", icon="Comment")
        annot.set_info({"title": "OtherApp", "subject": "Note", "content": f"第三方批注 {index + 1}"})
        annot.update()
    doc.save(path, garbage=3, deflate=True)
    doc.close()
    return path


class GuiHooks:
    """记录 GUI 测试中对话框的调用并控制其返回值（避免模态阻塞）。"""

    def __init__(self) -> None:
        self.infos: list[tuple[str, str]] = []
        self.warns: list[tuple[str, str]] = []
        self.errors: list[tuple[str, str]] = []
        self.confirms: list[tuple[str, str]] = []
        self.confirm_result = True
        self.ask_save = "discard"  # save / discard / cancel
        self.ask_save_calls: list[str] = []
        self.text_input = "自动测试文字 中文"
        self.text_accept = True
        self.text_dialog_calls: list[str] = []
        self.edit_text_calls: list[dict] = []
        self.edit_text_options: dict | None = None
        self.password_attempts: list[str] = []
        self.password_dialog_calls: list[dict] = []
        self.export_options: dict = {}
        self.export_default_pages: list[str] = []
        self.split_options: dict = {}
        self.merge_options: dict = {}
        self.compress_options: dict = {}
        self.properties_seen: list = []
        self.shortcuts_shown = 0
        self.about_shown = 0
        self.save_file_results: list[str] = []
        self.open_file_results: list[str] = []
        self.open_files_results: list[list[str]] = []
        self.existing_dir_results: list[str] = []

    # ---- 便捷方法 ----
    def confirm(self, title: str, text: str) -> bool:
        self.confirms.append((title, text))
        return self.confirm_result

    def ask_save_changes(self, name: str) -> str:
        self.ask_save_calls.append(name)
        return self.ask_save

    def reset(self) -> None:
        """清空记录（保留配置）。"""
        self.infos.clear()
        self.warns.clear()
        self.errors.clear()
        self.confirms.clear()
        self.ask_save_calls.clear()
        self.text_dialog_calls.clear()
        self.password_dialog_calls.clear()
        self.properties_seen.clear()
        self.save_file_results.clear()
        self.open_file_results.clear()
        self.open_files_results.clear()
        self.existing_dir_results.clear()
