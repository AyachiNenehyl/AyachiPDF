"""PDF 编辑器启动脚本。

用法::

    .venv/Scripts/python.exe main.py [可选: 要打开的 PDF / DOCX 路径]

打包成 exe 时同样使用本文件作为入口。
"""

from __future__ import annotations

import sys

from pdf_editor.app import main

if __name__ == "__main__":
    sys.exit(main())
