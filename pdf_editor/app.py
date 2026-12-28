"""应用入口：高 DPI、中文字体、主题与主窗口启动。"""

from __future__ import annotations

import os
import sys
import time
import traceback

from PySide6.QtCore import QLibraryInfo, Qt, QTimer, QTranslator
from PySide6.QtGui import QFont, QFontDatabase, QIcon
from PySide6.QtWidgets import QApplication

from pdf_editor import APP_NAME, APP_ORG, APP_VERSION
from pdf_editor.ui import theme
from pdf_editor.ui.main_window import MainWindow


def resource_path(*parts: str) -> str:
    """解析随程序分发的资源路径（兼容 PyInstaller 打包后的临时目录）。"""
    bundle_dir = getattr(sys, "_MEIPASS", None)
    if bundle_dir:
        candidate = os.path.join(bundle_dir, *parts)
        if os.path.exists(candidate):
            return candidate
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(project_root, *parts)


def install_excepthook() -> str:
    """安装未处理异常钩子：把异常堆栈写入日志文件，便于排查问题。

    Returns:
        日志文件路径。
    """
    log_dir = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "PDFEditor")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        log_dir = os.path.expanduser("~")
    log_path = os.path.join(log_dir, "error.log")

    def hook(exc_type, exc_value, exc_tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        try:
            sys.stderr.write(text)
        except Exception:  # noqa: BLE001 - 打包成 windowed 后可能没有 stderr
            pass
        try:
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}]\n{text}")
        except OSError:
            pass

    sys.excepthook = hook
    return log_path


def install_chinese_translator(app: QApplication) -> bool:
    """加载 Qt 自带的简体中文翻译（让标准按钮/对话框显示中文）。

    Returns:
        是否成功加载翻译文件。
    """
    translator = QTranslator(app)
    directories = [QLibraryInfo.path(QLibraryInfo.TranslationsPath), ":/translations"]
    for directory in directories:
        if not directory:
            continue
        for name in ("qtbase_zh_CN", "qt_zh_CN"):
            if translator.load(name, directory):
                app.installTranslator(translator)
                return True
    return False


def pick_ui_font() -> QFont:
    """从系统已安装字体中挑选一个可用的中文界面字体。"""
    try:
        families = set(QFontDatabase.families())
    except Exception:  # noqa: BLE001 - 极端环境（如 offscreen）下可能取不到字体列表
        families = set()
    for family in theme.FALLBACK_FONT_FAMILIES:
        if family in families:
            font = QFont(family, theme.UI_FONT_SIZE)
            font.setStyleHint(QFont.SansSerif)
            return font
    font = QFont()
    font.setPointSize(theme.UI_FONT_SIZE)
    return font


def create_application(argv: list[str]) -> QApplication:
    """创建 QApplication 并完成主题、翻译与字体设置。"""
    if hasattr(QApplication, "setHighDpiScaleFactorRoundingPolicy"):
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setOrganizationName(APP_ORG)
    app.setApplicationVersion(APP_VERSION)
    install_chinese_translator(app)
    theme.apply_theme(app)
    app.setFont(pick_ui_font())
    icon_file = resource_path("assets", "app.ico")
    if os.path.isfile(icon_file):
        app.setWindowIcon(QIcon(icon_file))
    return app


def write_startup_marker(status: str) -> None:
    """在设置了环境变量 ``PDF_EDITOR_STATUS_FILE`` 时写入启动标记。

    构建脚本用它确认打包后的 exe 真的启动起来了（没有静默崩溃）。
    """
    marker = os.environ.get("PDF_EDITOR_STATUS_FILE", "").strip()
    if not marker:
        return
    try:
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write(f"{status}\t{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    """程序主入口。

    Args:
        argv: 命令行参数；默认取 ``sys.argv``，可传入 PDF 路径直接打开。

    Returns:
        进程退出码。
    """
    arguments = list(sys.argv if argv is None else argv)
    install_excepthook()
    app = create_application(arguments)

    window = MainWindow()
    window.show()
    write_startup_marker("window-shown")

    files = [item for item in arguments[1:] if not item.startswith("-") and os.path.isfile(item)]
    if files:
        def _open_cli_files() -> None:
            # 支持 PDF 直接打开；DOCX 由 open_input_file 路由为“先转换再打开”；
            # 多个文件依次在各自标签页打开（从第 2 个起新开标签，不覆盖第一个）
            for index, item in enumerate(files):
                if index == 0:
                    window.open_input_file(item)
                else:
                    window.open_input_file(item, new_tab=True)

        QTimer.singleShot(0, _open_cli_files)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
