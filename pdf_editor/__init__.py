"""AyachiPDF编辑器 应用包（本软件由 AyachiNenehyl 制作）。

本包分为两层：
- ``pdf_editor.core``  纯文档处理逻辑，不依赖任何 GUI 库，可单独单元测试；
- ``pdf_editor.ui``    PySide6 界面实现，只调用 core 暴露的 API。
"""

APP_NAME = "AyachiPDF编辑器"
APP_VERSION = "2.0.2"
APP_ORG = "AyachiNenehyl"
APP_AUTHOR = "AyachiNenehyl"
APP_BRAND_LINE = "本软件由AyachiNenehyl制作"

__all__ = ["APP_NAME", "APP_VERSION", "APP_ORG", "APP_AUTHOR", "APP_BRAND_LINE"]
