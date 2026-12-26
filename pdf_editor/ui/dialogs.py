"""各类对话框：密码、文字输入、文档属性、导出图片、拆分、合并、压缩。"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from pdf_editor import APP_AUTHOR, APP_BRAND_LINE
from pdf_editor.core.annotations import FONT_CHOICES
from pdf_editor.core.document import DocInfo


# ----------------------------------------------------------------------
# 简易消息框封装
# ----------------------------------------------------------------------
def info(parent: QWidget | None, title: str, text: str) -> None:
    """信息提示框。"""
    QMessageBox.information(parent, title, text)


def warn(parent: QWidget | None, title: str, text: str) -> None:
    """警告提示框。"""
    QMessageBox.warning(parent, title, text)


def error(parent: QWidget | None, title: str, text: str) -> None:
    """错误提示框。"""
    QMessageBox.critical(parent, title, text)


def confirm(parent: QWidget | None, title: str, text: str) -> bool:
    """确认框，返回用户是否选择“是”。"""
    result = QMessageBox.question(parent, title, text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
    return result == QMessageBox.Yes


def ask_save_changes(parent: QWidget | None, file_name: str) -> str:
    """询问是否保存修改。

    Returns:
        ``"save"`` / ``"discard"`` / ``"cancel"``。
    """
    box = QMessageBox(parent)
    box.setWindowTitle("保存修改")
    box.setIcon(QMessageBox.Question)
    box.setText(f"“{file_name}”有尚未保存的修改，是否保存？")
    save_btn = box.addButton("保存", QMessageBox.AcceptRole)
    discard_btn = box.addButton("不保存", QMessageBox.DestructiveRole)
    cancel_btn = box.addButton("取消", QMessageBox.RejectRole)
    box.setDefaultButton(save_btn)
    box.exec()
    clicked = box.clickedButton()
    if clicked is save_btn:
        return "save"
    if clicked is discard_btn:
        return "discard"
    return "cancel"


def format_size(num_bytes: int) -> str:
    """把字节数格式化为易读文本。"""
    value = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} GB"


# ----------------------------------------------------------------------
class PasswordDialog(QDialog):
    """输入 PDF 打开密码。"""

    def __init__(self, parent: QWidget | None, file_name: str, wrong: bool = False) -> None:
        super().__init__(parent)
        self.setWindowTitle("需要密码")
        self.setMinimumWidth(380)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        tip = QLabel(f"“{file_name}”已加密，请输入打开密码：")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        self._edit = QLineEdit()
        self._edit.setEchoMode(QLineEdit.Password)
        self._edit.setPlaceholderText("打开密码")
        layout.addWidget(self._edit)

        self._error_label = QLabel("密码错误，请重新输入。" if wrong else "")
        self._error_label.setStyleSheet("color: #D93025;")
        self._error_label.setVisible(wrong)
        layout.addWidget(self._error_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("确定")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._edit.setFocus()

    def password(self) -> str:
        """返回用户输入的密码。"""
        return self._edit.text()


class TextInputDialog(QDialog):
    """多行文字输入（用于文字工具、便签内容）。"""

    def __init__(self, parent: QWidget | None, title: str, tip: str = "",
                 initial: str = "", placeholder: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(420, 300)
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        if tip:
            label = QLabel(tip)
            label.setWordWrap(True)
            label.setObjectName("hintLabel")
            layout.addWidget(label)
        self._edit = QPlainTextEdit()
        self._edit.setPlainText(initial)
        self._edit.setPlaceholderText(placeholder)
        layout.addWidget(self._edit, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("确定")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._edit.setFocus()
        if initial:
            self._edit.selectAll()

    def text(self) -> str:
        """返回输入的文本。"""
        return self._edit.toPlainText()


class EditTextDialog(QDialog):
    """编辑 PDF 原有文字：预填原文，可改内容并选择字体 / 字号 / 颜色。"""

    def __init__(self, parent: QWidget | None, page_no: int, old_text: str,
                 font_label: str = "微软雅黑", fontsize: float = 12.0,
                 color: str = "#000000") -> None:
        super().__init__(parent)
        self.setWindowTitle("编辑文字")
        self.setMinimumSize(540, 470)
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        old_title = QLabel(f"第 {page_no} 页 · 原文（将被替换）：")
        old_title.setObjectName("hintLabel")
        self._old_view = QPlainTextEdit()
        self._old_view.setPlainText(old_text)
        self._old_view.setReadOnly(True)
        self._old_view.setFixedHeight(56)
        self._old_view.setObjectName("editTextOldView")
        layout.addWidget(old_title)
        layout.addWidget(self._old_view)

        new_title = QLabel("新文字（支持多行与中文；清空后点“应用修改”将删除这一行文字）：")
        new_title.setWordWrap(True)
        layout.addWidget(new_title)
        self._edit = QPlainTextEdit()
        self._edit.setPlainText(old_text)
        self._edit.setPlaceholderText("输入修改后的文字")
        layout.addWidget(self._edit, 1)

        options_box = QGroupBox("文字样式")
        form = QFormLayout(options_box)
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)

        self._keep_font = QCheckBox("沿用原字体风格（自动匹配系统字体）")
        self._keep_font.setChecked(True)
        self._keep_font.setToolTip("勾选时按原 PDF 字体名 / 粗体 / 衬线特征选择最接近的系统字体")
        self._font_combo = QComboBox()
        labels = [label for label, _files in FONT_CHOICES]
        for label in labels:
            self._font_combo.addItem(label)
        if font_label in labels:
            self._font_combo.setCurrentText(font_label)
        self._font_combo.setEnabled(False)
        self._keep_font.toggled.connect(lambda checked: self._font_combo.setEnabled(not checked))
        form.addRow(self._keep_font, self._font_combo)

        self._keep_size = QCheckBox("保持原字号")
        self._keep_size.setChecked(True)
        self._size_spin = QSpinBox()
        self._size_spin.setRange(4, 300)
        self._size_spin.setValue(max(4, min(300, int(round(float(fontsize or 12.0))))))
        self._size_spin.setSuffix(" pt")
        self._size_spin.setEnabled(False)
        self._keep_size.toggled.connect(lambda checked: self._size_spin.setEnabled(not checked))
        form.addRow(self._keep_size, self._size_spin)

        self._keep_color = QCheckBox("保持原颜色")
        self._keep_color.setChecked(True)
        from pdf_editor.ui.tool_panel import ColorButton

        self._color_btn = ColorButton(color or "#000000", None, "选择新文字颜色")
        self._color_btn.setEnabled(False)
        self._keep_color.toggled.connect(lambda checked: self._color_btn.setEnabled(not checked))
        form.addRow(self._keep_color, self._color_btn)
        layout.addWidget(options_box)

        self._fit_check = QCheckBox("新文字超出页面宽度时自动缩小字号")
        self._fit_check.setChecked(True)
        layout.addWidget(self._fit_check)

        hint = QLabel(
            "改字按行进行：移除原文字并在原位置写入新文字（会保留页面底色、线条与图片），"
            "不会自动推动其它段落，可用 Ctrl+Z 撤销。"
        )
        hint.setObjectName("hintLabel")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("应用修改")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._edit.setFocus()
        self._edit.selectAll()

    def options(self) -> dict:
        """返回编辑选项：文字、字体（None=自动）、字号（None=原字号）、颜色（None=原色）、是否自动缩放。"""
        return {
            "text": self._edit.toPlainText(),
            "font_label": None if self._keep_font.isChecked() else self._font_combo.currentText(),
            "fontsize": None if self._keep_size.isChecked() else float(self._size_spin.value()),
            "color": None if self._keep_color.isChecked() else self._color_btn.color_hex(),
            "fit_width": bool(self._fit_check.isChecked()),
        }


def _wrap_long_path(text: str, limit: int = 56) -> str:
    """把过长的文件路径按分隔符折行，避免属性对话框被撑得很宽。

    只在 ``\\`` 或 ``/`` 之后换行；单个超长片段再按 ``limit`` 硬折。不丢失任何字符。

    Args:
        text: 原始路径文本。
        limit: 每行大致最大字符数。

    Returns:
        折行后的文本（短路径原样返回）。
    """
    if len(text) <= limit or os.sep not in text and "/" not in text:
        return text
    lines: list[str] = []
    current = ""
    for ch in text:
        current += ch
        if ch in ("\\", "/") and len(current) >= limit:
            lines.append(current)
            current = ""
        elif len(current) >= limit * 2:
            lines.append(current)
            current = ""
    if current:
        lines.append(current)
    return "\n".join(lines)


class PropertiesDialog(QDialog):
    """展示文档属性。"""

    def __init__(self, parent: QWidget | None, doc_info: DocInfo) -> None:
        super().__init__(parent)
        self.setWindowTitle("文档属性")
        self.setMinimumWidth(460)
        self.setMaximumWidth(720)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(8)

        width, height = doc_info.first_page_size
        rows = [
            ("文件名", os.path.basename(doc_info.path) if doc_info.path else "未命名.pdf"),
            ("文件路径", doc_info.path or "（尚未保存到磁盘）"),
            ("页数", f"{doc_info.page_count} 页"),
            ("文件大小", format_size(doc_info.file_size)),
            ("首页尺寸", f"{width:.1f} × {height:.1f} pt（约 {width / 72 * 25.4:.0f} × {height / 72 * 25.4:.0f} mm）"),
            ("是否加密", "是" if doc_info.is_encrypted else "否"),
            ("标题", doc_info.title or "（无）"),
            ("作者", doc_info.author or "（无）"),
            ("主题", doc_info.subject or "（无）"),
            ("关键词", doc_info.keywords or "（无）"),
            ("创建程序", doc_info.creator or "（无）"),
            ("生成器", doc_info.producer or "（无）"),
            ("PDF 版本", doc_info.pdf_version or "（未知）"),
        ]
        for label_text, value_text in rows:
            display_text = value_text
            if label_text == "文件路径" and doc_info.path:
                display_text = _wrap_long_path(value_text)
            value_label = QLabel(display_text)
            value_label.setWordWrap(True)
            value_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            if label_text == "文件路径" and doc_info.path:
                value_label.setToolTip(doc_info.path)
            form.addRow(f"{label_text}：", value_label)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok)
        buttons.button(QDialogButtonBox.Ok).setText("关闭")
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)


class ExportImagesDialog(QDialog):
    """导出页面为图片的参数对话框。"""

    def __init__(self, parent: QWidget | None, page_count: int, default_pages: str) -> None:
        super().__init__(parent)
        self.setWindowTitle("导出页面为图片")
        self.setMinimumWidth(500)
        self._page_count = page_count

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        form = QFormLayout()
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(8)

        self._pages_edit = QLineEdit(default_pages)
        self._pages_edit.setPlaceholderText(f"例如 1-3,5（留空表示全部 {page_count} 页）")
        form.addRow("页码范围：", self._pages_edit)

        self._format_combo = QComboBox()
        self._format_combo.addItems(["PNG（无损，推荐）", "JPG（体积小）"])
        form.addRow("图片格式：", self._format_combo)

        self._dpi_combo = QComboBox()
        self._dpi_combo.addItems(["96（屏幕预览）", "150（推荐）", "300（高清打印）"])
        self._dpi_combo.setCurrentIndex(1)
        form.addRow("分辨率 DPI：", self._dpi_combo)

        dir_row = QHBoxLayout()
        self._dir_edit = QLineEdit()
        self._dir_edit.setPlaceholderText("选择输出目录")
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse_dir)
        dir_row.addWidget(self._dir_edit, 1)
        dir_row.addWidget(browse)
        form.addRow("输出目录：", dir_row)
        layout.addLayout(form)

        note = QLabel("文件命名规则：文档名_p页码.扩展名，例如 报告_p001.png；同名文件会自动追加序号。")
        note.setObjectName("hintLabel")
        note.setWordWrap(True)
        layout.addWidget(note)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("开始导出")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._accept_if_valid)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def set_output_dir(self, folder: str) -> None:
        """设置默认输出目录。"""
        if folder:
            self._dir_edit.setText(folder)

    def _browse_dir(self) -> None:
        """选择输出目录。"""
        folder = QFileDialog.getExistingDirectory(self, "选择输出目录", self._dir_edit.text() or "")
        if folder:
            self._dir_edit.setText(folder)

    def _accept_if_valid(self) -> None:
        """校验输入后关闭对话框。"""
        if not self._dir_edit.text().strip():
            warn(self, "提示", "请选择输出目录")
            return
        self.accept()

    def options(self) -> dict:
        """返回导出参数。"""
        pages_text = self._pages_edit.text().strip()
        fmt = "png" if self._format_combo.currentIndex() == 0 else "jpg"
        dpi_text = self._dpi_combo.currentText()
        dpi = int(dpi_text.split("（")[0])
        return {
            "pages": pages_text,
            "format": fmt,
            "dpi": dpi,
            "out_dir": self._dir_edit.text().strip(),
        }


class SplitDialog(QDialog):
    """拆分 PDF 对话框。"""

    def __init__(self, parent: QWidget | None, page_count: int) -> None:
        super().__init__(parent)
        self.setWindowTitle("拆分 PDF")
        self.setMinimumWidth(500)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        layout.addWidget(QLabel(f"当前文档共 {page_count} 页，请选择拆分方式："))

        range_group = QGroupBox("按页码范围拆分（每个范围生成一个文件）")
        range_layout = QVBoxLayout(range_group)
        self._range_radio = QRadioButton("按范围拆分")
        self._range_radio.setChecked(True)
        range_layout.addWidget(self._range_radio)
        self._range_edit = QLineEdit("1-3,4-6")
        self._range_edit.setPlaceholderText("示例：1-3,5,7-9（逗号分隔多个范围）")
        range_layout.addWidget(self._range_edit)
        layout.addWidget(range_group)

        every_group = QGroupBox("按固定页数拆分")
        every_layout = QHBoxLayout(every_group)
        self._every_radio = QRadioButton("每")
        self._every_spin = QSpinBox()
        self._every_spin.setRange(1, max(1, page_count))
        self._every_spin.setValue(1)
        every_layout.addWidget(self._every_radio)
        every_layout.addWidget(self._every_spin)
        every_layout.addWidget(QLabel("页生成一个文件"))
        every_layout.addStretch(1)
        layout.addWidget(every_group)

        self._range_radio.toggled.connect(self._sync_enabled)
        self._every_radio.toggled.connect(self._sync_enabled)
        # 两个单选框位于不同的 QGroupBox（不同父级），autoExclusive 不会跨父级生效，
        # 必须用 QButtonGroup 显式互斥，否则“每 N 页拆分”永远选不中。
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        self._mode_group.addButton(self._range_radio)
        self._mode_group.addButton(self._every_radio)
        dir_row = QHBoxLayout()
        self._dir_edit = QLineEdit()
        self._dir_edit.setPlaceholderText("选择输出目录")
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse_dir)
        dir_row.addWidget(QLabel("输出目录："))
        dir_row.addWidget(self._dir_edit, 1)
        dir_row.addWidget(browse)
        layout.addLayout(dir_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("开始拆分")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._accept_if_valid)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._sync_enabled()

    def _sync_enabled(self, *_args) -> None:
        """联动启用/禁用输入控件（响应两个单选框的 toggled 信号）。"""
        by_every = self._every_radio.isChecked()
        self._range_edit.setEnabled(not by_every)
        self._every_spin.setEnabled(by_every)

    def set_output_dir(self, folder: str) -> None:
        """设置默认输出目录。"""
        if folder:
            self._dir_edit.setText(folder)

    def _browse_dir(self) -> None:
        """选择输出目录。"""
        folder = QFileDialog.getExistingDirectory(self, "选择输出目录", self._dir_edit.text() or "")
        if folder:
            self._dir_edit.setText(folder)

    def _accept_if_valid(self) -> None:
        """校验输入后关闭。"""
        if not self._dir_edit.text().strip():
            warn(self, "提示", "请选择输出目录")
            return
        if self._range_radio.isChecked() and not self._range_edit.text().strip():
            warn(self, "提示", "请输入页码范围，例如 1-3,5")
            return
        self.accept()

    def options(self) -> dict:
        """返回拆分参数。"""
        return {
            "mode": "every" if self._every_radio.isChecked() else "ranges",
            "ranges": self._range_edit.text().strip(),
            "every": int(self._every_spin.value()),
            "out_dir": self._dir_edit.text().strip(),
        }


class MergeDialog(QDialog):
    """合并 / 插入其它 PDF 对话框。"""

    def __init__(self, parent: QWidget | None, page_count: int, current_page: int) -> None:
        super().__init__(parent)
        self.setWindowTitle("合并 / 插入 PDF")
        self.setMinimumSize(560, 460)
        self._page_count = page_count
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        layout.addWidget(QLabel("选择要合并进来的 PDF 文件（可以添加多个并调整顺序）："))

        self._list = QListWidget()
        self._list.setSelectionMode(QAbstractItemView.SingleSelection)
        layout.addWidget(self._list, 1)

        btn_row = QHBoxLayout()
        add_btn = QPushButton("添加文件…")
        add_btn.clicked.connect(self._add_files)
        remove_btn = QPushButton("移除所选")
        remove_btn.clicked.connect(self._remove_selected)
        up_btn = QPushButton("上移")
        up_btn.clicked.connect(lambda: self._move_selected(-1))
        down_btn = QPushButton("下移")
        down_btn.clicked.connect(lambda: self._move_selected(1))
        for btn in (add_btn, remove_btn, up_btn, down_btn):
            btn_row.addWidget(btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

        pos_group = QGroupBox("插入位置")
        pos_layout = QVBoxLayout(pos_group)
        self._append_radio = QRadioButton(f"追加到当前文档末尾（当前共 {page_count} 页）")
        self._append_radio.setChecked(True)
        self._insert_radio = QRadioButton("插入到第")
        self._insert_spin = QSpinBox()
        self._insert_spin.setRange(1, max(1, page_count))
        self._insert_spin.setValue(current_page + 1)
        insert_row = QHBoxLayout()
        insert_row.addWidget(self._insert_radio)
        insert_row.addWidget(self._insert_spin)
        insert_row.addWidget(QLabel("页之前"))
        insert_row.addStretch(1)
        pos_layout.addWidget(self._append_radio)
        pos_layout.addLayout(insert_row)
        layout.addWidget(pos_group)
        self._append_radio.toggled.connect(lambda on: self._insert_spin.setEnabled(not on))
        self._insert_spin.setEnabled(False)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("开始合并")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._accept_if_valid)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _add_files(self) -> None:
        """添加要合并的 PDF 文件。"""
        files, _filter = QFileDialog.getOpenFileNames(self, "选择 PDF 文件", "", "PDF 文件 (*.pdf)")
        for path in files:
            self._append_path(path)

    def _append_path(self, path: str) -> None:
        """把文件加入列表（附带页数信息）。"""
        page_text = "未知页数"
        try:
            import pymupdf  # 局部导入，避免对话框模块加载时依赖

            with pymupdf.open(path) as doc:
                page_text = f"{doc.page_count} 页" + ("（已加密）" if doc.needs_pass else "")
        except Exception:  # noqa: BLE001 - 页数仅作提示
            page_text = "无法读取"
        item = QListWidgetItem(f"{os.path.basename(path)}　·　{page_text}")
        item.setData(Qt.UserRole, path)
        item.setToolTip(path)
        self._list.addItem(item)

    def _remove_selected(self) -> None:
        """移除所选条目。"""
        row = self._list.currentRow()
        if row >= 0:
            self._list.takeItem(row)

    def _move_selected(self, delta: int) -> None:
        """上移 / 下移所选条目。"""
        row = self._list.currentRow()
        target = row + delta
        if row < 0 or target < 0 or target >= self._list.count():
            return
        item = self._list.takeItem(row)
        self._list.insertItem(target, item)
        self._list.setCurrentRow(target)

    def paths(self) -> list[str]:
        """返回已添加的文件路径（按列表顺序）。"""
        result: list[str] = []
        for row in range(self._list.count()):
            item = self._list.item(row)
            if item is not None:
                data = item.data(Qt.UserRole)
                if data:
                    result.append(str(data))
        return result

    def _accept_if_valid(self) -> None:
        """校验后关闭。"""
        if not self.paths():
            warn(self, "提示", "请先添加至少一个 PDF 文件")
            return
        self.accept()

    def options(self) -> dict:
        """返回合并参数：路径列表与插入位置（None 表示追加到末尾）。"""
        position = None if self._append_radio.isChecked() else int(self._insert_spin.value()) - 1
        return {"paths": self.paths(), "position": position}


class CompressDialog(QDialog):
    """压缩 PDF 对话框。"""

    def __init__(self, parent: QWidget | None, default_path: str, source_size: int) -> None:
        super().__init__(parent)
        self.setWindowTitle("压缩 PDF")
        self.setMinimumWidth(520)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        tip = QLabel(
            f"当前文件大小：{format_size(source_size)}\n"
            "将另存为新文件（不修改原文件）：清理无用对象、压缩图片与字体流、清理内容流。"
        )
        tip.setWordWrap(True)
        tip.setObjectName("hintLabel")
        layout.addWidget(tip)

        row = QHBoxLayout()
        self._path_edit = QLineEdit(default_path)
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse)
        row.addWidget(QLabel("保存到："))
        row.addWidget(self._path_edit, 1)
        row.addWidget(browse)
        layout.addLayout(row)

        self._subset_check = QCheckBox("字体子集化（含中文字体的文档通常能明显瘦身）")
        self._subset_check.setChecked(True)
        layout.addWidget(self._subset_check)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("开始压缩")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._accept_if_valid)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _browse(self) -> None:
        """选择输出文件。"""
        path, _filter = QFileDialog.getSaveFileName(self, "另存为", self._path_edit.text(), "PDF 文件 (*.pdf)")
        if path:
            self._path_edit.setText(path)

    def _accept_if_valid(self) -> None:
        """校验路径后关闭。"""
        if not self._path_edit.text().strip():
            warn(self, "提示", "请选择保存位置")
            return
        self.accept()

    def options(self) -> dict:
        """返回压缩参数。"""
        return {"path": self._path_edit.text().strip(), "subset_fonts": self._subset_check.isChecked()}


class ShortcutsDialog(QDialog):
    """快捷键说明。"""

    def __init__(self, parent: QWidget | None) -> None:
        super().__init__(parent)
        self.setWindowTitle("快捷键")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        text = QLabel(
            "<table cellspacing='6'>"
            "<tr><td><b>Ctrl + O</b></td><td>打开 PDF</td></tr>"
            "<tr><td><b>Ctrl + S</b></td><td>保存</td></tr>"
            "<tr><td><b>Ctrl + Shift + S</b></td><td>另存为</td></tr>"
            "<tr><td><b>Ctrl + Z</b></td><td>撤销</td></tr>"
            "<tr><td><b>Ctrl + Y / Ctrl + Shift + Z</b></td><td>重做</td></tr>"
            "<tr><td><b>Ctrl + F</b></td><td>查找</td></tr>"
            "<tr><td><b>Ctrl + 滚轮 / Ctrl + = / Ctrl + -</b></td><td>缩放</td></tr>"
            "<tr><td><b>Ctrl + 0</b></td><td>适应页面</td></tr>"
            "<tr><td><b>Ctrl + 1</b></td><td>适应宽度</td></tr>"
            "<tr><td><b>Ctrl + 2</b></td><td>实际大小 100%</td></tr>"
            "<tr><td><b>Esc</b></td><td>取消当前工具 / 回到浏览模式 / 退出仅阅读模式</td></tr>"
            "<tr><td><b>PageUp / PageDown</b></td><td>上一页 / 下一页</td></tr>"
            "<tr><td><b>F11</b></td><td>进入 / 退出仅阅读模式（全屏沉浸阅读）</td></tr>"
            "<tr><td><b>仅阅读：空格 / Shift + 空格</b></td><td>向下 / 向上平滑翻一屏</td></tr>"
            "<tr><td><b>仅阅读：← / →</b></td><td>上一页 / 下一页（放大后可横向滚动时改为横向平移）</td></tr>"
            "<tr><td><b>仅阅读：Home / End</b></td><td>跳到首页 / 末页</td></tr>"
            "<tr><td><b>仅阅读：+ / -</b></td><td>以视口中心放大 / 缩小（Ctrl + 0 / 1 / 2：整页 / 适宽 / 100%）</td></tr>"
            "<tr><td><b>仅阅读：拖动 / 滚轮 / 捏合</b></td><td>按住拖动平移 · 滚轮或双指滑动滚动 · 捏合或 Ctrl + 滚轮缩放 · 双击切换适宽整页</td></tr>"
            "<tr><td><b>仅阅读：Ctrl + F</b></td><td>悬浮条查找，回车下一处 / Shift + 回车上一处 / Esc 清空</td></tr>"
            "</table>"
        )
        text.setTextFormat(Qt.RichText)
        layout.addWidget(text)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok)
        buttons.button(QDialogButtonBox.Ok).setText("关闭")
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)


class AboutDialog(QDialog):
    """关于对话框（含软件名称与作者品牌信息）。"""

    def __init__(self, parent: QWidget | None, app_name: str, version: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"关于 {app_name}")
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        title = QLabel(app_name)
        title.setStyleSheet("font-size: 18pt; font-weight: 700;")
        layout.addWidget(title)
        brand = QLabel(APP_BRAND_LINE)
        brand.setObjectName("aboutBrand")
        brand.setStyleSheet("font-size: 11.5pt; font-weight: 700; color: #E04A28;")
        layout.addWidget(brand)
        body = QLabel(
            f"版本 {version}\n\n"
            "免费、完全离线的 Windows 桌面 PDF 编辑器：\n"
            "阅读、仅阅读模式（全屏沉浸 + 护眼 / 夜间配色）、编辑原有文字、页面管理、\n"
            "文字/高亮/手绘/形状/图片/便签批注、水印、导出图片、压缩、查找、撤销重做。\n\n"
            "不联网、无登录、无 VIP 限制。"
        )
        body.setWordWrap(True)
        layout.addWidget(body)
        author = QLabel(f"作者：{APP_AUTHOR}　·　© 2026 {APP_AUTHOR}")
        author.setStyleSheet("color: #6B7280;")
        layout.addWidget(author)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok)
        buttons.button(QDialogButtonBox.Ok).setText("关闭")
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
