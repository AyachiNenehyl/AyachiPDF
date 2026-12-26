"""验证打包后的 exe 能否真正启动（不闪退），并截图留证。

用法::

    .venv/Scripts/python.exe scripts/verify_exe.py

流程：
1. 用子进程启动 ``dist/AyachiPDF编辑器/AyachiPDF编辑器.exe``，并传入示例 PDF；
2. 通过环境变量 ``PDF_EDITOR_STATUS_FILE`` 让程序写一个“窗口已显示”标记；
3. 等待若干秒后确认进程仍存活、标记文件存在；
4. 用 Win32 API 枚举该进程的可见顶层窗口，确认主窗口标题包含 ``AyachiPDF编辑器``；
5. 抓取该窗口截图保存为 pdf_editor/docs/screenshots/exe_launch.png（失败时退回整屏抓取）；
6. 结束进程，并检查是否产生了崩溃日志。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AYACHI_APP = "AyachiPDF编辑器"
EXE_PATH = os.path.join(PROJECT_ROOT, "dist", "AyachiPDF编辑器", "AyachiPDF编辑器.exe")
SAMPLE = os.path.join(PROJECT_ROOT, "samples", "sample_zh.pdf")
SHOT = os.path.join(PROJECT_ROOT, "pdf_editor", "docs", "screenshots", "exe_launch.png")
STATUS_FILE = os.path.join(PROJECT_ROOT, "build", "exe_startup_marker.txt")
ERROR_LOG = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "PDFEditor", "error.log")


def find_main_window(pid: int) -> tuple[int, str]:
    """枚举指定进程的可见顶层窗口，返回主窗口句柄与标题（找不到返回 (0, "")）。"""
    user32 = ctypes.windll.user32
    windows: list[tuple[int, str]] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def callback(hwnd, _lparam):
        proc_id = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value == pid and user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            if buffer.value:
                windows.append((int(hwnd), buffer.value))
        return True

    user32.EnumWindows(callback, 0)
    for hwnd, title in windows:
        if AYACHI_APP in title:
            return hwnd, title
    return windows[0] if windows else (0, "")


def main() -> int:
    """执行启动验证，返回退出码（0 表示通过）。"""
    if not os.path.isfile(EXE_PATH):
        print(f"[FAIL] 未找到可执行文件：{EXE_PATH}")
        print("请先运行 build.bat 打包。")
        return 1

    os.makedirs(os.path.dirname(STATUS_FILE), exist_ok=True)
    if os.path.exists(STATUS_FILE):
        os.remove(STATUS_FILE)
    log_offset = os.path.getsize(ERROR_LOG) if os.path.exists(ERROR_LOG) else 0

    env = dict(os.environ)
    env["PDF_EDITOR_STATUS_FILE"] = STATUS_FILE
    arguments = [EXE_PATH]
    if os.path.isfile(SAMPLE):
        arguments.append(SAMPLE)

    print(f"启动：{EXE_PATH}")
    process = subprocess.Popen(arguments, env=env, cwd=os.path.dirname(EXE_PATH))
    time.sleep(9)

    alive = process.poll() is None
    print(f"  [{' OK ' if alive else 'FAIL'}] 启动 9 秒后进程仍存活（pid={process.pid}）")

    marker_ok = os.path.exists(STATUS_FILE)
    if marker_ok:
        with open(STATUS_FILE, "r", encoding="utf-8") as handle:
            print(f"  [ OK ] 启动标记：{handle.read().strip()}")
    else:
        print("  [FAIL] 未找到启动标记文件，程序可能未进入主窗口")

    # 主窗口检查 + 抓屏留证
    hwnd, title = find_main_window(process.pid) if alive else (0, "")
    window_ok = alive and bool(hwnd) and AYACHI_APP in title
    print(f"  [{' OK ' if window_ok else 'FAIL'}] 主窗口可见：{title or '未找到可见窗口'}")

    captured = False
    try:
        os.environ.setdefault("QT_QPA_PLATFORM", "windows")
        from PySide6.QtGui import QGuiApplication

        app = QGuiApplication(sys.argv[:1])
        screen = app.primaryScreen()
        if screen is not None:
            os.makedirs(os.path.dirname(SHOT), exist_ok=True)
            pixmap = screen.grabWindow(hwnd) if hwnd else None
            if pixmap is None or pixmap.isNull() or pixmap.width() < 200:
                # 抓不到单独窗口时把窗口提到前台再抓整屏
                if hwnd:
                    user32 = ctypes.windll.user32
                    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                    user32.SetForegroundWindow(hwnd)
                    time.sleep(0.6)
                pixmap = screen.grabWindow(0)
            captured = bool(pixmap.save(SHOT))
            print(f"  [{' OK ' if captured else 'FAIL'}] 屏幕截图：{SHOT}（{pixmap.width()}x{pixmap.height()}）")
        _ = app
    except Exception as exc:  # noqa: BLE001 - 截图失败不影响启动结论
        print(f"  [警告] 抓屏失败：{exc}")

    # 结束进程
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
        print("  [ OK ] 已结束进程")

    # 检查崩溃日志增量
    new_log = ""
    if os.path.exists(ERROR_LOG) and os.path.getsize(ERROR_LOG) > log_offset:
        with open(ERROR_LOG, "r", encoding="utf-8", errors="replace") as handle:
            handle.seek(log_offset)
            new_log = handle.read().strip()
    if new_log:
        print("  [FAIL] 启动期间产生崩溃日志：")
        print(new_log[:2000])
    else:
        print("  [ OK ] 启动期间没有产生崩溃日志")

    passed = alive and marker_ok and window_ok and not new_log
    print("\nIS_PASS: " + ("YES" if passed else "NO"))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
