"""GUI 冒烟自检：用真实 windows 平台启动主窗口，自动完成一轮操作并截图。

用法::

    .venv/Scripts/python.exe scripts/selftest_gui.py

脚本会：
1. 启动真实主窗口（1360x860）并截图欢迎页；
2. 打开 samples/sample_zh.pdf；
3. 依次用文字 / 高亮 / 画笔 / 形状 / 图片 / 便签 工具在页面上模拟鼠标操作；
4. 应用文字水印、查找并高亮；
5. 撤销 / 重做，另存为临时文件并重新打开校验；
6. 把界面截图保存到 pdf_editor/docs/screenshots/；
7. 自动关闭窗口并打印检查结果（有失败则以非 0 退出）。

说明：脚本会把对话框替换成“记录器”，避免自动化过程中被模态弹窗阻塞。
"""

from __future__ import annotations

import os
import sys
import tempfile
import traceback

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from PySide6.QtCore import QPoint, Qt, QTimer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QDialog  # noqa: E402

from pdf_editor.app import create_application  # noqa: E402
from pdf_editor.core import annotations  # noqa: E402
from pdf_editor.core.document import PdfError  # noqa: E402
from pdf_editor.ui import dialogs  # noqa: E402
from pdf_editor.ui.main_window import MainWindow  # noqa: E402

SAMPLES = os.path.join(PROJECT_ROOT, "samples")
SAMPLE_ZH = os.path.join(SAMPLES, "sample_zh.pdf")
STAMP_PNG = os.path.join(SAMPLES, "stamp.png")
SHOT_DIR = os.path.join(PROJECT_ROOT, "pdf_editor", "docs", "screenshots")

_checks: list[tuple[bool, str]] = []
_dialog_log: list[str] = []
_hook_errors: list[str] = []


def check(condition: bool, message: str) -> None:
    """记录一条检查结果。"""
    _checks.append((bool(condition), message))
    print(("  [ OK ] " if condition else "  [FAIL] ") + message)


def install_dialog_stubs() -> None:
    """把模态对话框替换成记录器，避免自动化被阻塞。"""
    dialogs.info = lambda parent, title, text: _dialog_log.append(f"[信息] {title}: {text}")  # type: ignore[assignment]
    dialogs.warn = lambda parent, title, text: _dialog_log.append(f"[警告] {title}: {text}")  # type: ignore[assignment]
    dialogs.error = lambda parent, title, text: _dialog_log.append(f"[错误] {title}: {text}")  # type: ignore[assignment]
    dialogs.confirm = lambda parent, title, text: True  # type: ignore[assignment]
    dialogs.ask_save_changes = lambda parent, name: "discard"  # type: ignore[assignment]

    class _AutoTextDialog(dialogs.TextInputDialog):
        """自动确认的文字输入对话框（固定返回预设文本）。"""

        preset = "自动测试文字：中文内容 Hello"

        def exec(self) -> int:
            return int(QDialog.Accepted)

        def text(self) -> str:
            return self.preset

    dialogs.TextInputDialog = _AutoTextDialog  # type: ignore[assignment]

    class _AutoPasswordDialog(dialogs.PasswordDialog):
        """自动输入密码的对话框：第一次故意输错，第二次输入正确密码。"""

        attempts = ["wrong-password", "123456"]

        def exec(self) -> int:
            return int(QDialog.Accepted)

        def password(self) -> str:
            if self.attempts:
                return str(self.attempts.pop(0))
            return "123456"

    dialogs.PasswordDialog = _AutoPasswordDialog  # type: ignore[assignment]


def canvas_point(window: MainWindow, page_index: int, x_pt: float, y_pt: float) -> QPoint:
    """把页面坐标（pt）换算为画布控件坐标（像素）。"""
    rects = window._page_view.canvas().page_rects()
    rect = rects[page_index]
    zoom = window._page_view.zoom()
    return QPoint(int(round(rect.x() + x_pt * zoom)), int(round(rect.y() + y_pt * zoom)))


def drag(canvas, start: QPoint, end: QPoint, steps: int = 6) -> None:
    """在画布上模拟一次拖拽。"""
    QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, start)
    for i in range(1, steps + 1):
        point = QPoint(start.x() + (end.x() - start.x()) * i // steps,
                       start.y() + (end.y() - start.y()) * i // steps)
        QTest.mouseMove(canvas, point)
    QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, end)


def click(canvas, point: QPoint) -> None:
    """在画布上模拟一次点击。"""
    QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, point)
    QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, point)


def grab(window: MainWindow, name: str) -> None:
    """保存窗口截图到 docs/screenshots。"""
    os.makedirs(SHOT_DIR, exist_ok=True)
    path = os.path.join(SHOT_DIR, name)
    pixmap = window.grab()
    pixmap.save(path)
    check(os.path.exists(path) and os.path.getsize(path) > 5000, f"截图已保存：{name}（{pixmap.width()}x{pixmap.height()}）")


def main() -> int:
    """执行 GUI 冒烟流程。"""
    os.makedirs(SHOT_DIR, exist_ok=True)
    app = create_application(sys.argv[:1])
    sys.excepthook = lambda exc_type, exc, tb: _hook_errors.append("".join(traceback.format_exception(exc_type, exc, tb)))
    install_dialog_stubs()

    window = MainWindow()
    window.show()
    window.resize(1360, 860)
    app.processEvents()

    workdir = tempfile.mkdtemp(prefix="pdf_editor_gui_")
    output_pdf = os.path.join(workdir, "保存结果.pdf")
    state: dict[str, object] = {}

    def step_welcome() -> None:
        """步骤 1：欢迎页截图与基本控件存在性检查。"""
        grab(window, "01_welcome.png")
        check(window._center.currentWidget() is window._welcome, "空状态显示欢迎页")
        check(window._thumbnails.isVisible() and window._tools.isVisible(), "缩略图面板与工具面板可见")
        check(window.windowTitle() == "AyachiPDF编辑器", f"标题栏：{window.windowTitle()}")
        check(window.act_new.isEnabled(), "无文档时“新建空白文档”可用（无需先打开 PDF）")

    def step_open() -> None:
        """步骤 2：打开示例 PDF。"""
        opened = window.open_path(SAMPLE_ZH)
        app.processEvents()
        check(opened, "打开示例 PDF 成功")
        check(window.document.page_count == 6, f"页数 = {window.document.page_count}")
        check(window._center.currentWidget() is window._page_view, "切换到页面视图")
        check(window._page_view.current_page() == 0, "初始位于第 1 页")
        state["zoom"] = window._zoom

    def step_encrypted() -> None:
        """步骤 2b：打开加密 PDF（先输错密码再输对），再回到示例文档。"""
        sample_enc = os.path.join(SAMPLES, "sample_encrypted.pdf")
        if not os.path.isfile(sample_enc):
            check(False, "缺少加密示例文件 samples/sample_encrypted.pdf")
            return
        opened = window.open_path(sample_enc)
        app.processEvents()
        check(opened, "打开加密 PDF：先输错密码 → 提示 → 再输对密码成功")
        check(window.document.page_count == 3, f"加密文档页数 = {window.document.page_count}")
        check(window.document.is_encrypted, "加密文档仍被标记为加密（保存时保留加密状态）")
        reopened = window.open_path(SAMPLE_ZH)
        app.processEvents()
        check(reopened and window.document.page_count == 6, "回到示例文档继续后续步骤")

    def step_thumbnails() -> None:
        """步骤 3：等缩略图渲染后截图。"""
        grab(window, "02_open_document.png")
        count = window._thumbnails._list.count()
        check(count == 6, f"缩略图条目数 = {count}")
        first_item = window._thumbnails._list.item(0)
        check(first_item is not None and not first_item.icon().isNull(), "首页缩略图已渲染")

    def step_text_tool() -> None:
        """步骤 4：文字工具模拟拖拽添加中文文字。"""
        window._set_tool("text")
        app.processEvents()
        canvas = window._page_view.canvas()
        start = canvas_point(window, 0, 60, 470)
        end = canvas_point(window, 0, 420, 560)
        state["text_point"] = (start, end)
        drag(canvas, start, end)
        app.processEvents()
        text = window.document.page_text(0)
        check("自动测试文字" in text, "文字工具：中文文字已写入页面")
        check(window.document.can_undo, "文字操作进入撤销栈")

    def step_highlight_tool() -> None:
        """步骤 5：高亮工具拖动选择文字。"""
        window._set_tool("highlight")
        app.processEvents()
        canvas = window._page_view.canvas()
        drag(canvas, canvas_point(window, 0, 30, 96), canvas_point(window, 0, 420, 128))
        app.processEvents()
        kinds = [a.kind for a in annotations.list_annotations(window.document.doc)]
        check("高亮" in kinds, f"高亮工具：批注类型 {kinds}")

    def step_ink_tool() -> None:
        """步骤 6：画笔工具手绘。"""
        window._set_tool("ink")
        app.processEvents()
        canvas = window._page_view.canvas()
        drag(canvas, canvas_point(window, 0, 90, 610), canvas_point(window, 0, 330, 660), steps=8)
        app.processEvents()
        kinds = [a.kind for a in annotations.list_annotations(window.document.doc)]
        check("手绘" in kinds, "画笔工具：墨迹批注已生成")

    def step_shape_tool() -> None:
        """步骤 7：形状工具绘制矩形与箭头。"""
        window._set_tool("shape")
        window._tools._shape_kind.setCurrentIndex(0)  # 矩形
        app.processEvents()
        canvas = window._page_view.canvas()
        drag(canvas, canvas_point(window, 0, 350, 600), canvas_point(window, 0, 500, 690))
        app.processEvents()
        window._tools._shape_kind.setCurrentIndex(3)  # 箭头
        app.processEvents()
        drag(canvas, canvas_point(window, 0, 350, 700), canvas_point(window, 0, 520, 740))
        app.processEvents()
        kinds = [a.kind for a in annotations.list_annotations(window.document.doc)]
        check("矩形" in kinds and "直线/箭头" in kinds, "形状工具：矩形与箭头已生成")

    def step_note_tool() -> None:
        """步骤 8：便签工具。"""
        window._tools._note_text.setPlainText("自动测试便签：请复核此处数据")
        window._set_tool("note")
        app.processEvents()
        click(window._page_view.canvas(), canvas_point(window, 0, 480, 470))
        app.processEvents()
        kinds = [a.kind for a in annotations.list_annotations(window.document.doc)]
        check("便签" in kinds, "便签工具：便签批注已生成")

    def step_image_tool() -> None:
        """步骤 9：图片/签名工具。"""
        window._tools.set_image_path(STAMP_PNG)
        window._set_tool("image")
        app.processEvents()
        drag(window._page_view.canvas(), canvas_point(window, 0, 380, 640), canvas_point(window, 0, 520, 700))
        app.processEvents()
        images = window.document.page(0).get_images(full=True)
        check(len(images) >= 1, f"图片工具：页面包含 {len(images)} 个图片对象")
        check(window._annotations.count() >= 5, f"批注面板列出 {window._annotations.count()} 条批注")

    def step_watermark() -> None:
        """步骤 10：文字水印（当前页）。"""
        window._set_tool("watermark")
        app.processEvents()
        window._on_watermark_requested({
            "kind": "text",
            "text": "内部资料 禁止外传",
            "font_label": "微软雅黑 粗体",
            "font_size": 44.0,
            "color": "#FF5C38",
            "opacity": 0.16,
            "angle": -35.0,
            "tile": True,
            "position": "tile",
            "scope": "current",
            "range": "",
        })
        app.processEvents()
        text = window.document.page_text(0)
        check("内部资料" in text, "水印：文字水印已应用到页面（可提取）")

    def step_search() -> None:
        """步骤 11：查找并跳转。"""
        window._set_tool("search")
        window._tools._search_edit.setText("示例")
        app.processEvents()
        window._on_search_requested("示例")
        app.processEvents()
        check(len(window._search_hits) > 5, f"查找“示例”命中 {len(window._search_hits)} 处")
        check(window._search_index == 0, "查找后定位到第 1 个命中")
        window._on_search_next()
        check(window._search_index == 1, "下一个命中索引推进")

    def step_screenshot_edited() -> None:
        """步骤 12：编辑结果截图。"""
        window.goto_page(0)
        app.processEvents()
        grab(window, "03_edited_page.png")

    def step_undo_redo() -> None:
        """步骤 13：撤销 / 重做。"""
        before = window.document.page_text(0)
        window.undo()
        app.processEvents()
        after_undo = window.document.page_text(0)
        check(("内部资料" in before) and ("内部资料" not in after_undo), "撤销：文字水印被回退")
        window.redo()
        app.processEvents()
        check("内部资料" in window.document.page_text(0), "重做：文字水印恢复")

    def step_save_reopen() -> None:
        """步骤 14：另存并重新打开校验。"""
        written = window.document.save(output_pdf)
        window._after_save(written)
        app.processEvents()
        check(os.path.exists(written) and os.path.getsize(written) > 5000, f"另存成功：{os.path.basename(written)}（{os.path.getsize(written) // 1024} KB）")
        check(window.windowTitle().startswith(os.path.basename(written)), f"标题栏已更新：{window.windowTitle()}")
        check(not window.document.is_dirty, "保存后无未保存修改标记")

        reopened = window.open_path(output_pdf)
        app.processEvents()
        check(reopened and window.document.page_count == 6, "重新打开保存结果：页数一致")
        check("自动测试文字" in window.document.page_text(0), "重新打开后中文文字仍可提取")
        kinds = {a.kind for a in annotations.list_annotations(window.document.doc)}
        check({"高亮", "手绘", "便签", "矩形"}.issubset(kinds), f"重新打开后批注保留：{sorted(kinds)}")

    def step_views() -> None:
        """步骤 15：视图操作（缩放/适应宽度/缩略图开关）。"""
        window.fit_page()
        app.processEvents()
        zoom_page = window._zoom
        window.fit_width()
        app.processEvents()
        zoom_width = window._zoom
        window.actual_size()
        app.processEvents()
        check(abs(window._zoom - 1.0) < 1e-6, f"实际大小 100%（适应页面={zoom_page:.2f}，适应宽度={zoom_width:.2f}）")
        window.act_toggle_thumbs.setChecked(False)
        window.toggle_thumbnails()
        app.processEvents()
        check(not window._thumbnails.isVisible(), "隐藏缩略图面板")
        window.act_toggle_thumbs.setChecked(True)
        window.toggle_thumbnails()
        app.processEvents()
        check(window._thumbnails.isVisible(), "重新显示缩略图面板")

    def step_page_ops() -> None:
        """步骤 16：页面操作（旋转、复制、上下移、删除）与撤销。"""
        count0 = window.document.page_count
        window.goto_page(1)
        window._thumbnails.select_pages([1])
        app.processEvents()
        window.rotate_pages(90)
        app.processEvents()
        check(window.document.page(1).rotation == 90, "旋转第 2 页 90°")
        window.duplicate_pages()
        app.processEvents()
        check(window.document.page_count == count0 + 1, f"复制页后页数 = {window.document.page_count}")
        window.move_pages(-1)
        app.processEvents()
        window.delete_pages()
        app.processEvents()
        window.undo()
        window.undo()
        window.undo()
        window.undo()
        app.processEvents()
        check(window.document.page_count == count0 and window.document.page(1).rotation == 0,
              f"连续撤销后恢复原状（页数 {window.document.page_count}）")

    def step_reorder() -> None:
        """步骤 16b：缩略图拖拽重排（直接触发重排信号，验证页面顺序真的改变）。"""
        count = window.document.page_count
        first_text = window.document.page_text(0)
        second_text = window.document.page_text(1)
        order = list(range(count))
        order[0], order[1] = order[1], order[0]
        window._thumbnails.pagesReordered.emit(order)
        app.processEvents()
        check(window.document.page_text(0) == second_text and window.document.page_text(1) == first_text,
              "缩略图重排：第 1、2 页顺序互换成功")
        window.undo()
        app.processEvents()
        check(window.document.page_text(0) == first_text, "撤销重排：页面顺序恢复")

    def step_regressions() -> None:
        """步骤 17：关键回归（状态栏反馈 / 多选保持 / 上移跟随 / uid 删除）。"""
        window.goto_page(0)
        window._set_tool("select")
        app.processEvents()
        # 状态栏不被“就绪”覆盖
        window.rotate_pages(90)
        app.processEvents()
        check("旋转" in window._status_label.text(), f"状态栏保留操作反馈：{window._status_label.text()}")
        window.undo()
        app.processEvents()
        # 多选在批量操作后保持
        panel = window._thumbnails
        panel.select_pages([1, 3])
        app.processEvents()
        window.rotate_pages(90)
        app.processEvents()
        check(panel.selected_pages() == [1, 3], f"旋转后缩略图多选保持：{panel.selected_pages()}")
        window.undo()
        app.processEvents()
        # 上移 / 下移后选中项跟随被移动的页面
        panel.select_pages([2])
        app.processEvents()
        window.move_pages(-1)
        app.processEvents()
        check(panel.selected_pages() == [1], f"上移后选中项跟随到新位置：{panel.selected_pages()}")
        window.move_pages(1)
        app.processEvents()
        check(panel.selected_pages() == [2], f"下移后选中项跟随回原位：{panel.selected_pages()}")
        window.undo()
        window.undo()
        app.processEvents()
        check(window.document.page_count == 6, f"页面移动撤销后页数仍为 {window.document.page_count}")
        # 批注面板删除携带 uid：删除一条后再次删除不误删其它批注
        before = window._annotations.count()
        panel_ann = window._annotations
        panel_ann._list.setCurrentRow(0)
        panel_ann._delete_current()
        app.processEvents()
        after_first = window._annotations.count()
        panel_ann._list.setCurrentRow(0)
        panel_ann._delete_current()
        app.processEvents()
        check(before >= 2 and after_first == before - 1 and window._annotations.count() == before - 2,
              f"批注面板连续删除：{before} → {after_first} → {window._annotations.count()}")
        window.undo()
        window.undo()
        app.processEvents()
        check(window._annotations.count() == before, f"撤销恢复批注数：{window._annotations.count()}")

    def step_regressions_d8_d9() -> None:
        """步骤 18：D8/D9 回归（无位移移动不改变状态 / 保存失败统一提示）。"""
        from pdf_editor.ui import main_window as main_window_module

        window.goto_page(0)
        window._set_tool("select")
        app.processEvents()

        # D8 前置：旋转后撤销 → 干净状态且保留重做栈
        window.rotate_pages(90)
        app.processEvents()
        window.undo()
        app.processEvents()
        title_clean = window.windowTitle()
        check(window.document.is_dirty is False and window.document.can_redo is True and "*" not in title_clean,
              f"D8 GUI 前置：撤销回初始状态后干净且可重做（标题：{title_clean}）")
        undo_before = window.document.undo_depth

        # D8：第 1 页继续上移被边界挡住 → 仅中文提示，不改任何状态
        window._thumbnails.select_pages([0])
        app.processEvents()
        window.move_pages(-1)
        app.processEvents()
        status_blocked = window._status_label.text()
        check("已是第一页" in status_blocked, f"D8 GUI 被边界挡住给出中文提示：{status_blocked}")
        check("已上移" not in status_blocked, "D8 GUI 被边界挡住时不误报“已上移页面”")
        check(window.document.is_dirty is False and window.document.undo_depth == undo_before
              and window.document.can_redo is True,
              "D8 GUI 被挡住后：不标脏、撤销栈不变、重做栈保留")
        check(window.windowTitle() == title_clean and "*" not in window.windowTitle(),
              f"D8 GUI 被挡住后标题栏无未保存标记：{window.windowTitle()}")
        check(window._thumbnails.selected_pages() == [0],
              f"D8 GUI 被挡住后选中页不变：{window._thumbnails.selected_pages()}")

        # D8：最后一页继续下移同样被挡住
        last_index = window.document.page_count - 1
        window._thumbnails.select_pages([last_index])
        app.processEvents()
        window.move_pages(1)
        app.processEvents()
        check("已是最后一页" in window._status_label.text() and window.document.is_dirty is False,
              f"D8 GUI 最后一页下移提示：{window._status_label.text()}")

        # D8：真正移动则行为保持（标脏 / 入撤销栈 / 选中跟随 / 状态栏“已上移页面”）
        window._thumbnails.select_pages([1])
        app.processEvents()
        window.move_pages(-1)
        app.processEvents()
        check(window.document.is_dirty is True and window.document.undo_depth == 1,
              "D8 GUI 真正移动后标脏且入撤销栈")
        check(window._thumbnails.selected_pages() == [0] and "已上移" in window._status_label.text(),
              f"D8 GUI 真正移动：选中跟随 {window._thumbnails.selected_pages()}，提示：{window._status_label.text()}")
        check("*" in window.windowTitle(), f"D8 GUI 真正移动后标题栏带星号：{window.windowTitle()}")
        window.undo()
        app.processEvents()
        check(window.document.is_dirty is False and window.document.can_redo is True
              and "*" not in window.windowTitle(),
              f"D8 GUI 撤销回保存点后再次干净（标题：{window.windowTitle()}）")

        # D9：保存到不可创建的目录 → 中文错误提示，不改状态、不崩溃
        window.rotate_pages(90)
        app.processEvents()
        path_before = window.document.path
        pages_before = window.document.page_count
        title_dirty = window.windowTitle()
        check(window.document.is_dirty is True and "*" in title_dirty, "D9 GUI 前置：编辑后带未保存标记")
        if not os.path.exists("Z:\\"):
            bad_target = "Z:\\qa_gui_no_such_drive_9f3a\\out.pdf"
        else:
            blocker = os.path.join(workdir, "gui_blocker.txt")
            with open(blocker, "w", encoding="utf-8") as fh:
                fh.write("blocker")
            bad_target = os.path.join(blocker, "out.pdf")
        saved_stub = main_window_module.QFileDialog

        class _BadSaveDialog:
            """把“另存为”对话框固定返回一个无法创建的路径。"""

            @staticmethod
            def getSaveFileName(*_args, **_kwargs):
                return bad_target, "PDF 文件 (*.pdf)"

            @staticmethod
            def getOpenFileName(*_args, **_kwargs):
                return "", ""

        dialog_before = len(_dialog_log)
        hook_before = len(_hook_errors)
        result = False
        try:
            main_window_module.QFileDialog = _BadSaveDialog  # type: ignore[assignment]
            result = window.save_as()
            app.processEvents()
        finally:
            main_window_module.QFileDialog = saved_stub  # type: ignore[assignment]
        errors = _dialog_log[dialog_before:]
        check(result is False, "D9 GUI 另存到不可创建目录返回失败")
        check(bool(errors) and "保存失败" in errors[-1] and "目标路径" in errors[-1],
              f"D9 GUI 弹出中文保存失败提示：{errors[-1] if errors else '（无）'}")
        check(len(_hook_errors) == hook_before, "D9 GUI 保存失败未产生未处理异常（界面不崩溃）")
        check(window.document.path == path_before and window.document.page_count == pages_before,
              "D9 GUI 保存失败后文档路径与页数不变")
        check(window.document.is_dirty is True and window.windowTitle() == title_dirty,
              f"D9 GUI 保存失败后脏标记与标题不变：{window.windowTitle()}")
        check(window.document.render_page(0, 0.4, 0.4).width > 0, "D9 GUI 保存失败后文档仍可正常渲染")
        window.undo()
        app.processEvents()
        check(window.document.is_dirty is False, "D9 GUI 收尾：撤销后回到干净状态")

    def step_regressions_d10() -> None:
        """步骤 19：D10 回归（栈满 20 步 + 一次失败编辑后保存点标记不错位）。"""
        window._set_tool("select")
        window.goto_page(0)
        window._thumbnails.select_pages([0])
        app.processEvents()
        check(window.document.is_dirty is False and window.document.undo_depth == 0,
              "D10 GUI 前置：进入步骤时文档干净、撤销栈为空")

        # 连续 20 次旋转把撤销栈填满
        for _ in range(20):
            window.rotate_pages(90)
        app.processEvents()
        check(window.document.undo_depth == 20 and window.document.is_dirty is True
              and "*" in window.windowTitle(),
              f"D10 GUI 20 次编辑后栈满且带未保存标记（depth={window.document.undo_depth}，标题：{window.windowTitle()}）")

        # 一次失败编辑（核心层“全选页面 → 删除”被拒绝并回滚）
        failed = False
        try:
            window.document.delete_pages(list(range(window.document.page_count)))
        except PdfError:
            failed = True
        window._after_document_changed()
        app.processEvents()
        check(failed and window.document.undo_depth == 19,
              f"D10 GUI 失败编辑已回滚：depth=20 → {window.document.undo_depth}")
        check(window.document.is_dirty is True and "*" in window.windowTitle(),
              f"D10 GUI 失败后仍带未保存标记：{window.windowTitle()}")

        # 连续撤销到底：内容仍与磁盘/保存点不同 → 必须仍显示 *
        undo_count = 0
        while window.document.can_undo:
            window.undo()
            undo_count += 1
        app.processEvents()
        check(undo_count == 19 and window.document.undo_depth == 0,
              f"D10 GUI 撤销 {undo_count} 步到底（depth={window.document.undo_depth}）")
        check(window.document.page(0).rotation == 90,
              f"D10 GUI 撤销到底内容=第 1 次旋转后的状态（旋转 {window.document.page(0).rotation}°）")
        check(window.document.is_dirty is True and "*" in window.windowTitle(),
              f"D10 GUI 撤销到底仍必须带未保存标记（不再误报干净）：{window.windowTitle()}")

        # 收尾：重新打开保存结果，恢复干净状态供最终截图
        reopened = window.open_path(output_pdf)
        app.processEvents()
        check(reopened and window.document.is_dirty is False and "*" not in window.windowTitle(),
              f"D10 GUI 重新打开保存结果恢复干净：{window.windowTitle()}")

    def step_final_screenshot() -> None:
        """步骤 20：最终界面截图并退出。"""
        window.goto_page(0)
        window._set_tool("select")
        app.processEvents()
        grab(window, "04_final_state.png")
        window.document._dirty = False
        window.close()
        app.quit()

    steps = [
        ("欢迎页", step_welcome),
        ("打开文档", step_open),
        ("加密文档", step_encrypted),
        ("缩略图", step_thumbnails),
        ("文字工具", step_text_tool),
        ("高亮工具", step_highlight_tool),
        ("画笔工具", step_ink_tool),
        ("形状工具", step_shape_tool),
        ("便签工具", step_note_tool),
        ("图片工具", step_image_tool),
        ("水印", step_watermark),
        ("查找", step_search),
        ("编辑截图", step_screenshot_edited),
        ("撤销重做", step_undo_redo),
        ("保存重开", step_save_reopen),
        ("视图操作", step_views),
        ("页面操作", step_page_ops),
        ("缩略图重排", step_reorder),
        ("关键回归", step_regressions),
        ("D8/D9回归", step_regressions_d8_d9),
        ("D10回归", step_regressions_d10),
        ("最终截图", step_final_screenshot),
    ]
    cursor = {"index": 0, "errors": []}

    def run_next() -> None:
        if cursor["index"] >= len(steps):
            return
        name, func = steps[cursor["index"]]
        cursor["index"] += 1
        try:
            func()
        except Exception as exc:  # noqa: BLE001 - 记录后继续，最后统一报告
            cursor["errors"].append(f"{name}: {exc}")
            traceback.print_exc()
            _checks.append((False, f"{name} 步骤抛出异常：{exc}"))
        QTimer.singleShot(320, run_next)

    QTimer.singleShot(600, run_next)
    app.exec()

    print("\n对话框记录：")
    if not _dialog_log:
        print("  （无）")
    for line in _dialog_log[:12]:
        print("  " + line.replace("\n", " | "))
    if _hook_errors:
        print("\n捕获到未处理异常：")
        for item in _hook_errors:
            print(item)
        _checks.append((False, "存在未处理的 Qt 槽异常"))

    failures = [message for ok, message in _checks if not ok]
    print("\n" + "=" * 64)
    print(f"GUI 冒烟检查 {len(_checks)} 项，通过 {len(_checks) - len(failures)} 项，失败 {len(failures)} 项")
    for message in failures:
        print("  [FAIL] " + message)
    print("IS_PASS: " + ("NO" if failures else "YES"))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
