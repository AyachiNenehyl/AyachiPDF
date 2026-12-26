@echo off
chcp 936 >nul
rem 启动 PDF 编辑器（开发模式，直接用虚拟环境里的 Python 运行源码）
rem 也可以把 PDF 文件拖到本 bat 上，或用命令行：run.bat "D:\某个文件.pdf"
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" main.py %*
) else (
    python main.py %*
)

if errorlevel 1 (
    echo.
    echo 程序异常退出，请查看上面的错误信息。
    pause
)
