"""打包产物（dist/AyachiPDF编辑器/AyachiPDF编辑器.exe）启动验证。

验证内容：
- dist 目录结构完整（exe 体积合理、_internal 存在）；
- 在真实桌面启动 exe，进程存活、窗口可见、标题正确（含命令行参数打开 PDF）；
- 启动标记文件写入、未产生崩溃日志（error.log 无新增）；
- 结束后能正常终止进程。
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import time

import pytest

from helpers import PROJECT_ROOT, SAMPLE_ZH

AYACHI_APP = "AyachiPDF编辑器"
DIST_DIR = os.path.join(PROJECT_ROOT, "dist", "AyachiPDF编辑器")
EXE_PATH = os.path.join(DIST_DIR, "AyachiPDF编辑器.exe")
INTERNAL_DIR = os.path.join(DIST_DIR, "_internal")
ERROR_LOG = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "PDFEditor", "error.log"
)


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _window_titles_for_pid(pid: int) -> list[str]:
    """枚举指定进程的所有可见顶层窗口标题。"""
    user32 = ctypes.windll.user32
    titles: list[str] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def callback(hwnd, _lparam):
        proc_id = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value == pid and user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            if buffer.value:
                titles.append(buffer.value)
        return True

    user32.EnumWindows(callback, 0)
    return titles


def _error_log_snapshot() -> tuple[int, bytes]:
    if not os.path.exists(ERROR_LOG):
        return 0, b""
    try:
        with open(ERROR_LOG, "rb") as handle:
            data = handle.read()
        return len(data), data
    except OSError:
        return -1, b""


@contextlib.contextmanager
def running_exe(args: list[str], marker_path: str):
    """启动 exe 并在退出时确保进程被终止。"""
    env = os.environ.copy()
    env["PDF_EDITOR_STATUS_FILE"] = marker_path
    proc = subprocess.Popen(
        [EXE_PATH, *args],
        cwd=DIST_DIR,
        env=env,
    )
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def wait_for_marker(marker_path: str, proc: subprocess.Popen, timeout: float = 25.0) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"exe 在启动过程中提前退出，退出码 {proc.returncode}")
        if os.path.exists(marker_path):
            with open(marker_path, encoding="utf-8") as handle:
                content = handle.read().strip()
            if content:
                return content
        time.sleep(0.15)
    raise AssertionError("等待 exe 写入启动标记超时（可能启动失败或卡死）")


def wait_for_window_title(proc: subprocess.Popen, keyword: str, timeout: float = 12.0) -> list[str]:
    deadline = time.time() + timeout
    last: list[str] = []
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"exe 在显示窗口前退出，退出码 {proc.returncode}")
        last = _window_titles_for_pid(proc.pid)
        if any(keyword in title for title in last):
            return last
        time.sleep(0.2)
    return last


class TestDistLayout:
    def test_exe_and_internal_directory_exist(self):
        assert os.path.isdir(DIST_DIR), f"缺少打包目录：{DIST_DIR}"
        assert os.path.isfile(EXE_PATH), f"缺少 exe：{EXE_PATH}"
        size = os.path.getsize(EXE_PATH)
        assert size > 1_000_000, f"exe 体积异常偏小：{size} 字节"
        assert os.path.isdir(INTERNAL_DIR), "缺少 onedir 依赖目录 _internal"
        internal_entries = os.listdir(INTERNAL_DIR)
        assert internal_entries, "_internal 目录为空"
        # 应包含 Python 运行时与 Qt 运行时（onedir 结构）
        joined = " ".join(internal_entries).lower()
        assert "python" in joined or any(name.endswith(".dll") for name in internal_entries)
        total = _dir_size(DIST_DIR)
        assert total > 50 * 1024 * 1024, f"打包目录体积异常偏小：{total} 字节（预期约 150MB）"

    def test_app_icon_present(self):
        icon = os.path.join(PROJECT_ROOT, "assets", "app.ico")
        assert os.path.isfile(icon) and os.path.getsize(icon) > 100


class TestExeLaunch:
    def test_launch_with_pdf_argument_shows_window(self, workdir):
        assert os.path.isfile(EXE_PATH), f"exe 不存在：{EXE_PATH}"
        marker = os.path.join(workdir, "exe_status.txt")
        log_size_before, log_data_before = _error_log_snapshot()

        with running_exe([os.path.abspath(SAMPLE_ZH)], marker) as proc:
            marker_text = wait_for_marker(marker, proc)
            assert marker_text.startswith("window-shown"), f"启动标记异常：{marker_text}"

            titles = wait_for_window_title(proc, "sample_zh.pdf", timeout=15.0)
            assert any("sample_zh.pdf" in title for title in titles), (
                f"通过命令行传入 PDF 后窗口标题未包含文件名，实际窗口标题：{titles}"
            )
            assert any(AYACHI_APP in title for title in titles), f"窗口标题异常：{titles}"

            # 稳定运行一小段时间，确认不是“启动后立即崩溃”
            time.sleep(1.5)
            assert proc.poll() is None, f"exe 启动后异常退出，退出码 {proc.returncode}"
            titles_later = _window_titles_for_pid(proc.pid)
            assert any("sample_zh.pdf" in title for title in titles_later), f"窗口消失：{titles_later}"
            # 启动标记仍然存在
            assert os.path.exists(marker)

        assert proc.poll() is not None, "终止后进程应已退出"
        time.sleep(0.3)
        log_size_after, log_data_after = _error_log_snapshot()
        assert log_data_after == log_data_before, (
            f"exe 运行期间写入了错误日志（{log_size_before} -> {log_size_after} 字节）：\n"
            f"{log_data_after[len(log_data_before):].decode('utf-8', 'replace')[-1500:]}"
        )

    def test_launch_without_argument_shows_welcome_window(self, workdir):
        assert os.path.isfile(EXE_PATH), f"exe 不存在：{EXE_PATH}"
        marker = os.path.join(workdir, "exe_status_welcome.txt")
        log_before = _error_log_snapshot()[1]

        with running_exe([], marker) as proc:
            marker_text = wait_for_marker(marker, proc)
            assert marker_text.startswith("window-shown")
            titles = wait_for_window_title(proc, AYACHI_APP, timeout=15.0)
            assert any(AYACHI_APP in title for title in titles), f"欢迎窗口标题异常：{titles}"
            assert proc.poll() is None

        assert proc.poll() is not None
        time.sleep(0.3)
        assert _error_log_snapshot()[1] == log_before, "exe 无参数启动期间写入了错误日志"


class TestExeCommandLineRobustness:
    def test_launch_with_nonexistent_file_argument(self, workdir):
        """传入不存在的路径不应崩溃（app 只接受存在的文件作为打开参数）。"""
        assert os.path.isfile(EXE_PATH), f"exe 不存在：{EXE_PATH}"
        marker = os.path.join(workdir, "exe_status_missing.txt")
        log_before = _error_log_snapshot()[1]
        missing = os.path.join(workdir, "不存在的文件.pdf")
        with running_exe([missing], marker) as proc:
            marker_text = wait_for_marker(marker, proc)
            assert marker_text.startswith("window-shown")
            titles = wait_for_window_title(proc, AYACHI_APP, timeout=15.0)
            assert any(AYACHI_APP in title for title in titles), f"窗口标题异常：{titles}"
            assert proc.poll() is None
        time.sleep(0.3)
        assert _error_log_snapshot()[1] == log_before, "传入不存在路径时写入了错误日志"
