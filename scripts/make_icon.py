"""生成应用图标 ``assets/app.ico``（用 QPainter 绘制，不依赖外部图片素材）。

用法::

    .venv/Scripts/python.exe scripts/make_icon.py
"""

from __future__ import annotations

import os
import sys

# 图标绘制不需要真实窗口，用 offscreen 平台即可
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import (  # noqa: E402
    QColor,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ICON_PATH = os.path.join(PROJECT_ROOT, "assets", "app.ico")


def build_pixmap(size: int = 256) -> QPixmap:
    """绘制一张 图标：橙红圆角方块 + 白色文档 + 三条文字线。"""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)

    scale = size / 256.0
    painter.scale(scale, scale)

    gradient = QLinearGradient(0, 0, 256, 256)
    gradient.setColorAt(0.0, QColor("#FF7A5A"))
    gradient.setColorAt(1.0, QColor("#E8451F"))
    background = QPainterPath()
    background.addRoundedRect(QRectF(8, 8, 240, 240), 54, 54)
    painter.fillPath(background, gradient)

    document = QPainterPath()
    document.moveTo(76, 54)
    document.lineTo(150, 54)
    document.lineTo(186, 90)
    document.lineTo(186, 202)
    document.lineTo(76, 202)
    document.closeSubpath()
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor("#FFFFFF"))
    painter.drawPath(document)

    fold = QPainterPath()
    fold.moveTo(150, 54)
    fold.lineTo(150, 90)
    fold.lineTo(186, 90)
    fold.closeSubpath()
    painter.setBrush(QColor("#FFD5C7"))
    painter.drawPath(fold)

    pen = QPen(QColor("#FF5C38"))
    pen.setWidthF(12.0)
    pen.setCapStyle(Qt.RoundCap)
    painter.setPen(pen)
    for y in (114, 142, 170):
        painter.drawLine(QPointF(98, y), QPointF(164, y))

    painter.end()
    return pixmap


def main() -> int:
    """生成 assets/app.ico。"""
    app = QGuiApplication(sys.argv[:1])
    os.makedirs(os.path.dirname(ICON_PATH), exist_ok=True)
    pixmap = build_pixmap(256)
    saved = pixmap.save(ICON_PATH, "ICO")
    if not saved:
        print("ICO 写入失败，改用 PNG 作为窗口图标")
        fallback = os.path.join(os.path.dirname(ICON_PATH), "app.png")
        saved = pixmap.save(fallback, "PNG")
        print("已生成:", fallback, bool(saved))
        return 0 if saved else 1
    print("已生成应用图标:", ICON_PATH, os.path.getsize(ICON_PATH), "字节")
    _ = app
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
