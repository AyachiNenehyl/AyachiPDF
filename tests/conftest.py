"""pytest 公共夹具：临时目录、真实 windows 平台 QApplication、GUI 对话框桩。"""

from __future__ import annotations

import os
import sys
import time
import uuid

import pytest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(TESTS_DIR)
for _p in (PROJECT_ROOT, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from helpers import TMP_ROOT, SHOT_DIR  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _ensure_output_dirs():
    """确保 tests/_tmp 与 tests/_screenshots 存在。"""
    os.makedirs(TMP_ROOT, exist_ok=True)
    os.makedirs(SHOT_DIR, exist_ok=True)
    yield


@pytest.fixture
def workdir(request):
    """为每个测试在 tests/_tmp 下创建独立临时目录。"""
    safe = "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in request.node.name)[:48]
    path = os.path.join(TMP_ROOT, f"{safe}_{uuid.uuid4().hex[:6]}")
    os.makedirs(path, exist_ok=True)
    return path


# ----------------------------------------------------------------------
# GUI 夹具（仅在 GUI 测试请求时才会 import Qt）
# ----------------------------------------------------------------------
@pytest.fixture(scope="session")
def qapp():
    """真实 windows 平台上创建（或复用）QApplication，并把 QSettings 重定向到 tests/_tmp。

    这样测试不会读写用户注册表里的最近文件等设置。
    """
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        settings_dir = os.path.join(TMP_ROOT, "qsettings")
        os.makedirs(settings_dir, exist_ok=True)
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, settings_dir)
        from pdf_editor.app import create_application

        app = create_application(["pytest-qa"])
    yield app


@pytest.fixture
def hooks(qapp, monkeypatch):
    """把模态对话框替换为记录器 / 自动应答器，避免自动化测试被阻塞。"""
    from PySide6.QtWidgets import QDialog

    from pdf_editor.ui import dialogs
    from helpers import GuiHooks

    h = GuiHooks()
    h.real_dialogs = {
        "ExportImagesDialog": dialogs.ExportImagesDialog,
        "PropertiesDialog": dialogs.PropertiesDialog,
        "SplitDialog": dialogs.SplitDialog,
        "MergeDialog": dialogs.MergeDialog,
        "CompressDialog": dialogs.CompressDialog,
        "PasswordDialog": dialogs.PasswordDialog,
        "TextInputDialog": dialogs.TextInputDialog,
        "EditTextDialog": dialogs.EditTextDialog,
        "AboutDialog": dialogs.AboutDialog,
    }

    monkeypatch.setattr(dialogs, "info", lambda parent, title, text: h.infos.append((title, text)))
    monkeypatch.setattr(dialogs, "warn", lambda parent, title, text: h.warns.append((title, text)))
    monkeypatch.setattr(dialogs, "error", lambda parent, title, text: h.errors.append((title, text)))
    monkeypatch.setattr(dialogs, "confirm", lambda parent, title, text: h.confirm(title, text))
    monkeypatch.setattr(dialogs, "ask_save_changes", lambda parent, name: h.ask_save_changes(name))

    class _FakeTextInputDialog:
        def __init__(self, parent=None, title="", tip="", initial="", placeholder=""):
            self.title = title
            self._initial = initial

        def exec(self):
            h.text_dialog_calls.append(self.title)
            return int(QDialog.Accepted) if h.text_accept else int(QDialog.Rejected)

        def text(self):
            return h.text_input

    monkeypatch.setattr(dialogs, "TextInputDialog", _FakeTextInputDialog)

    class _FakeEditTextDialog:
        def __init__(self, parent=None, page_no=0, old_text="", font_label="", fontsize=0, color=""):
            h.edit_text_calls.append({
                "page_no": page_no, "old_text": old_text, "font_label": font_label,
                "fontsize": fontsize, "color": color,
            })
            self._old = old_text

        def exec(self):
            if h.edit_text_options is None:
                return int(QDialog.Rejected)
            return int(QDialog.Accepted)

        def options(self):
            opts = dict(h.edit_text_options or {})
            opts.setdefault("text", h.text_input)
            opts.setdefault("font_label", None)
            opts.setdefault("fontsize", None)
            opts.setdefault("color", None)
            opts.setdefault("fit_width", True)
            return opts

    monkeypatch.setattr(dialogs, "EditTextDialog", _FakeEditTextDialog)

    class _FakePasswordDialog:
        def __init__(self, parent=None, file_name="", wrong=False):
            h.password_dialog_calls.append({"file": file_name, "wrong": bool(wrong)})

        def exec(self):
            return int(QDialog.Accepted) if h.password_attempts else int(QDialog.Rejected)

        def password(self):
            return h.password_attempts.pop(0) if h.password_attempts else ""

    monkeypatch.setattr(dialogs, "PasswordDialog", _FakePasswordDialog)

    class _FakeExportImagesDialog:
        def __init__(self, parent=None, page_count=0, default_pages=""):
            h.export_default_pages.append(default_pages)
            self.page_count = page_count

        def set_output_dir(self, folder):
            self.folder = folder

        def exec(self):
            return int(QDialog.Accepted) if h.export_options else int(QDialog.Rejected)

        def options(self):
            return dict(h.export_options)

    monkeypatch.setattr(dialogs, "ExportImagesDialog", _FakeExportImagesDialog)

    class _FakeSplitDialog:
        def __init__(self, parent=None, page_count=0):
            self.page_count = page_count

        def set_output_dir(self, folder):
            self.folder = folder

        def exec(self):
            return int(QDialog.Accepted) if h.split_options else int(QDialog.Rejected)

        def options(self):
            return dict(h.split_options)

    monkeypatch.setattr(dialogs, "SplitDialog", _FakeSplitDialog)

    class _FakeMergeDialog:
        def __init__(self, parent=None, page_count=0, current_page=0):
            self.page_count = page_count
            self.current_page = current_page

        def exec(self):
            return int(QDialog.Accepted) if h.merge_options else int(QDialog.Rejected)

        def options(self):
            return dict(h.merge_options)

    monkeypatch.setattr(dialogs, "MergeDialog", _FakeMergeDialog)

    class _FakeCompressDialog:
        def __init__(self, parent=None, default_path="", source_size=0):
            self.default_path = default_path
            self.source_size = source_size

        def exec(self):
            return int(QDialog.Accepted) if h.compress_options else int(QDialog.Rejected)

        def options(self):
            return dict(h.compress_options)

    monkeypatch.setattr(dialogs, "CompressDialog", _FakeCompressDialog)

    class _FakePropertiesDialog:
        def __init__(self, parent=None, doc_info=None):
            h.properties_seen.append(doc_info)

        def exec(self):
            return 0

    monkeypatch.setattr(dialogs, "PropertiesDialog", _FakePropertiesDialog)

    class _FakeShortcutsDialog:
        def __init__(self, parent=None):
            pass

        def exec(self):
            h.shortcuts_shown += 1
            return 0

    monkeypatch.setattr(dialogs, "ShortcutsDialog", _FakeShortcutsDialog)

    class _FakeAboutDialog:
        def __init__(self, parent=None, app_name="", version=""):
            pass

        def exec(self):
            h.about_shown += 1
            return 0

    monkeypatch.setattr(dialogs, "AboutDialog", _FakeAboutDialog)

    # 文件对话框桩：直接替换模块级 QFileDialog 引用（C++ 类的静态方法不便 monkeypatch）
    import pdf_editor.ui.main_window as mw_module

    class _FakeFileDialog:
        @staticmethod
        def getOpenFileName(*_args, **_kwargs):
            if h.open_file_results:
                path = h.open_file_results.pop(0)
                return (path, "PDF 文件 (*.pdf)")
            return ("", "")

        @staticmethod
        def getSaveFileName(*_args, **_kwargs):
            if h.save_file_results:
                return (h.save_file_results.pop(0), "PDF 文件 (*.pdf)")
            return ("", "")

        @staticmethod
        def getOpenFileNames(*_args, **_kwargs):
            if h.open_files_results:
                return (h.open_files_results.pop(0), "PDF 文件 (*.pdf)")
            if h.open_file_results:
                return ([h.open_file_results.pop(0)], "PDF 文件 (*.pdf)")
            return ([], "")

        @staticmethod
        def getExistingDirectory(*_args, **_kwargs):
            if h.existing_dir_results:
                return h.existing_dir_results.pop(0)
            return ""

    monkeypatch.setattr(mw_module, "QFileDialog", _FakeFileDialog)
    monkeypatch.setattr(dialogs, "QFileDialog", _FakeFileDialog)
    import pdf_editor.ui.tool_panel as tp_module

    monkeypatch.setattr(tp_module, "QFileDialog", _FakeFileDialog)

    return h


@pytest.fixture
def window(qapp, hooks):
    """创建并显示主窗口；结束时强制清理（不走保存提示）。"""
    from pdf_editor.ui.main_window import MainWindow

    win = MainWindow()
    win.show()
    qapp.processEvents()
    yield win
    try:
        win.document.close()
    except Exception:
        pass
    win.hide()
    win.deleteLater()
    qapp.processEvents()


def wait_until(app, condition, timeout: float = 5.0, interval: float = 0.02) -> bool:
    """处理 Qt 事件直到条件满足或超时。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(interval)
    app.processEvents()
    return bool(condition())
