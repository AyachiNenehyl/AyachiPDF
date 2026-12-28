"""便签小窗：点击页面上的便签图标后，在右侧显示便签内容与回复。"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from pdf_editor.core.annotations import AnnotationInfo
from pdf_editor.ui import theme


class NotePopup(QFrame):
    """右侧悬浮便签小窗：显示便签正文、回复列表与回复输入框。"""

    replySubmitted = Signal(int, int, str)   # (页序号, 便签 xref, 回复内容)
    deleteRequested = Signal(int, int, str)  # (页序号, 便签 xref, uid)
    closed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("notePopup")
        self.setFrameShape(QFrame.StyledPanel)
        self.setFixedWidth(320)
        self.setMinimumHeight(220)
        self.setMaximumHeight(460)
        self.setStyleSheet(
            "#notePopup { background: #FFFFFF; border: 1px solid #D0D7DE; border-radius: 8px; }"
            "#notePopup QLabel { color: #1F2328; }"
        )
        self._info: AnnotationInfo | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)

        header = QHBoxLayout()
        self._title = QLabel("便签")
        self._title.setStyleSheet("font-weight: 600; font-size: 13px;")
        header.addWidget(self._title)
        header.addStretch(1)
        self._close_btn = QPushButton("×")
        self._close_btn.setFixedSize(24, 24)
        self._close_btn.setFlat(True)
        self._close_btn.setToolTip("关闭便签小窗")
        self._close_btn.clicked.connect(self.close_popup)
        header.addWidget(self._close_btn)
        layout.addLayout(header)

        self._note_label = QLabel("")
        self._note_label.setWordWrap(True)
        self._note_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._note_label.setStyleSheet(
            "background: #FFF8DC; border: 1px solid #F0D890; border-radius: 6px; padding: 8px;"
        )
        layout.addWidget(self._note_label)

        self._replies_title = QLabel("回复（0）")
        self._replies_title.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-weight: 600;")
        layout.addWidget(self._replies_title)

        self._replies_list = QListWidget()
        self._replies_list.setMinimumHeight(60)
        self._replies_list.setMaximumHeight(150)
        self._replies_list.setToolTip("便签的回复记录")
        layout.addWidget(self._replies_list)

        self._input = QLineEdit()
        self._input.setPlaceholderText("输入回复内容，回车发送…")
        self._input.returnPressed.connect(self._submit)
        layout.addWidget(self._input)

        buttons = QHBoxLayout()
        self._send_btn = QPushButton("发送回复")
        self._send_btn.setToolTip("把输入框中的内容作为回复保存到便签（Ctrl+Z 可撤销）")
        self._send_btn.clicked.connect(self._submit)
        buttons.addWidget(self._send_btn)
        buttons.addStretch(1)
        self._delete_btn = QPushButton("删除便签")
        self._delete_btn.setToolTip("删除这条便签及其全部回复（Ctrl+Z 可撤销）")
        self._delete_btn.clicked.connect(self._delete_note)
        buttons.addWidget(self._delete_btn)
        layout.addLayout(buttons)
        self.hide()

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def show_note(self, info: AnnotationInfo, replies: list[AnnotationInfo]) -> None:
        """显示指定便签及其回复列表。"""
        self._info = info
        self._title.setText(f"便签 · 第 {info.page_index + 1} 页")
        self._note_label.setText(info.content or info.summary or "（空便签）")
        self._replies_list.clear()
        for reply in replies:
            self._replies_list.addItem("· " + (reply.content or reply.summary or "（空回复）"))
        self._replies_title.setText(f"回复（{len(replies)}）")
        editable = bool(info.ours)
        self._input.setEnabled(editable)
        self._send_btn.setEnabled(editable)
        self._delete_btn.setEnabled(editable)
        self._input.clear()
        self._input.setPlaceholderText(
            "输入回复内容，回车发送…" if editable else "其它来源的便签不支持回复"
        )
        self.adjustSize()

    def current_info(self) -> AnnotationInfo | None:
        """当前展示的便签信息；未展示时返回 None。"""
        return self._info

    def set_reply_text(self, text: str) -> None:
        """填写回复输入框（供界面与测试使用）。"""
        self._input.setText(text)

    def close_popup(self) -> None:
        """关闭小窗。"""
        self._info = None
        self.hide()
        self.closed.emit()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self.close_popup()
            event.accept()
            return
        super().keyPressEvent(event)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _submit(self) -> None:
        if self._info is None:
            return
        text = self._input.text().strip()
        if not text:
            return
        self.replySubmitted.emit(self._info.page_index, int(self._info.xref), text)
        self._input.clear()

    def _delete_note(self) -> None:
        if self._info is None:
            return
        self.deleteRequested.emit(
            self._info.page_index, int(self._info.xref), str(self._info.uid or "")
        )
