"""Read-only presentation of a captured history/editor comparison."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontDatabase, QSyntaxHighlighter, QTextCharFormat
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QPlainTextEdit, QVBoxLayout

from app.gui.theme import COLOR_ERROR, COLOR_SUCCESS


class _DiffHighlighter(QSyntaxHighlighter):
    def highlightBlock(self, text):
        if text.startswith(('+', '-')) and not text.startswith(('+++', '---')):
            style = QTextCharFormat()
            style.setForeground(QColor(COLOR_SUCCESS if text[0] == '+' else COLOR_ERROR))
            self.setFormat(0, len(text), style)


class HistoryDiffDialog(QDialog):
    def __init__(self, source_name, timestamp, difference, parent=None):
        super().__init__(parent)
        self.setWindowTitle("历史差异预览")
        self.resize(820, 560)
        layout = QVBoxLayout(self)
        hint = QLabel(f"{source_name} · 历史时间：{timestamp}\n"
                      "− 历史文本 → ＋ 当前编辑器（含未保存修改）。仅比较打开预览时的内容，不随之后的修改更新。\n"
                      "只读预览；不会恢复、保存或编译文稿。")
        hint.setTextFormat(Qt.TextFormat.PlainText)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.diff_view = QPlainTextEdit()
        self.diff_view.setAccessibleName("历史与当前文本的只读差异")
        self.diff_view.setReadOnly(True)
        self.diff_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.diff_view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.diff_view.setPlainText(difference or "所选历史与当前文本相同。")
        self._highlighter = _DiffHighlighter(self.diff_view.document())
        layout.addWidget(self.diff_view)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
