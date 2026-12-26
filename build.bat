@echo off
chcp 936 >nul
rem ====================================================================
rem  打包 PDF 编辑器为 Windows 可执行程序（PyInstaller onedir + windowed）
rem  产物：dist\AyachiPDF编辑器\AyachiPDF编辑器.exe（整个文件夹可拷贝到任意机器运行）
rem ====================================================================
cd /d "%~dp0"

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

echo [1/4] 生成示例文件与应用图标...
"%PY%" scripts\make_samples.py
if errorlevel 1 goto :fail
"%PY%" scripts\make_icon.py
if errorlevel 1 goto :fail

echo [2/4] 清理历史产物...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo [3/4] 运行 PyInstaller 打包（约需 1-3 分钟）...
"%PY%" -m PyInstaller --noconfirm --clean --windowed --onedir ^
    --name "AyachiPDF编辑器" ^
    --icon "assets\app.ico" ^
    --add-data "assets;assets" ^
    --exclude-module PySide6.QtWebEngineCore ^
    --exclude-module PySide6.QtWebEngineWidgets ^
    --exclude-module PySide6.QtWebEngineQuick ^
    --exclude-module PySide6.QtQuick ^
    --exclude-module PySide6.QtQuickWidgets ^
    --exclude-module PySide6.QtQml ^
    --exclude-module PySide6.QtQuick3D ^
    --exclude-module PySide6.Qt3DCore ^
    --exclude-module PySide6.Qt3DRender ^
    --exclude-module PySide6.Qt3DInput ^
    --exclude-module PySide6.Qt3DLogic ^
    --exclude-module PySide6.Qt3DAnimation ^
    --exclude-module PySide6.Qt3DExtras ^
    --exclude-module PySide6.QtCharts ^
    --exclude-module PySide6.QtDataVisualization ^
    --exclude-module PySide6.QtMultimedia ^
    --exclude-module PySide6.QtMultimediaWidgets ^
    --exclude-module PySide6.QtSql ^
    --exclude-module PySide6.QtTest ^
    --exclude-module PySide6.QtDesigner ^
    --exclude-module PySide6.QtHelp ^
    --exclude-module PySide6.QtUiTools ^
    --exclude-module PySide6.QtXml ^
    --exclude-module PySide6.QtXmlPatterns ^
    --exclude-module PySide6.QtOpenGL ^
    --exclude-module PySide6.QtOpenGLWidgets ^
    --exclude-module PySide6.QtPrintSupport ^
    --exclude-module PySide6.QtDBus ^
    --exclude-module PySide6.QtSensors ^
    --exclude-module PySide6.QtSerialPort ^
    --exclude-module PySide6.QtBluetooth ^
    --exclude-module PySide6.QtPositioning ^
    --exclude-module PySide6.QtWebSockets ^
    --exclude-module PySide6.QtWebChannel ^
    --exclude-module PySide6.QtNfc ^
    --exclude-module PySide6.QtSpatialAudio ^
    --exclude-module PySide6.QtTextToSpeech ^
    --exclude-module PySide6.QtPdf ^
    --exclude-module PySide6.QtPdfWidgets ^
    --exclude-module PySide6.QtSvg ^
    --exclude-module PySide6.QtSvgWidgets ^
    --exclude-module PySide6.QtStateMachine ^
    --exclude-module PySide6.QtHttpServer ^
    --exclude-module PySide6.QtGraphs ^
    --exclude-module PySide6.QtRemoteObjects ^
    --exclude-module PySide6.QtScxml ^
    --exclude-module tkinter ^
    --exclude-module unittest ^
    --exclude-module pydoc ^
    --exclude-module pytest ^
    main.py
if errorlevel 1 goto :fail

echo [4/4] 检查产物...
if not exist "dist\AyachiPDF编辑器\AyachiPDF编辑器.exe" goto :fail
echo.
echo 打包完成：%CD%\dist\AyachiPDF编辑器\AyachiPDF编辑器.exe
for %%F in ("dist\AyachiPDF编辑器\AyachiPDF编辑器.exe") do echo 可执行文件大小：%%~zF 字节
echo 提示：整个 dist\AyachiPDF编辑器 目录即为绿色版程序，双击 AyachiPDF编辑器.exe 即可运行。
exit /b 0

:fail
echo.
echo 打包失败，请查看上面的错误信息。
exit /b 1
