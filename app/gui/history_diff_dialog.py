"""Read-only presentation of a captured history/editor comparison."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QTextCursor, QTextFormat
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QTextEdit,
    QVBoxLayout,
)

from app.core.history import HistoryDiffLine, _DIFF_HUNK, format_diff_hunk_title
from app.gui.theme import COLOR_ERROR, COLOR_SUCCESS, COLOR_TEXT_MUTED

_HUNK_BG = QColor("#f0f1ee")
_HUNK_FG = QColor(COLOR_TEXT_MUTED)
_REMOVED_BG = QColor("#fdecec")
_REMOVED_FG = QColor(COLOR_ERROR)
_ADDED_BG = QColor("#eaf7ef")
_ADDED_FG = QColor(COLOR_SUCCESS)


def _parse_unified_diff_text(difference: str) -> tuple[HistoryDiffLine, ...]:
    """Parse raw unified diff text into structured lines when caller passed str."""
    raw_lines = difference.splitlines()
    if len(raw_lines) >= 2 and raw_lines[0].startswith("--- ") and raw_lines[1].startswith("+++ "):
        raw_lines = raw_lines[2:]
    entries: list[HistoryDiffLine] = []
    old_line = new_line = 0
    saw_hunk = False
    for line in raw_lines:
        if match := _DIFF_HUNK.fullmatch(line):
            saw_hunk = True
            old_start, old_count, new_start, new_count = match.groups(default="1")
            old_line, new_line = int(old_start), int(new_start)
            title = format_diff_hunk_title(old_line, int(old_count), new_line, int(new_count))
            entries.append(HistoryDiffLine("hunk", None, None, title))
        elif saw_hunk and line.startswith(" "):
            entries.append(HistoryDiffLine("context", old_line, new_line, line[1:]))
            old_line += 1
            new_line += 1
        elif saw_hunk and line.startswith("-"):
            entries.append(HistoryDiffLine("removed", old_line, None, line[1:]))
            old_line += 1
        elif saw_hunk and line.startswith("+"):
            entries.append(HistoryDiffLine("added", None, new_line, line[1:]))
            new_line += 1
    return tuple(entries) if saw_hunk else ()


def _format_entries(entries: tuple[HistoryDiffLine, ...]) -> tuple[str, list[str]]:
    lines: list[str] = []
    kinds: list[str] = []
    for entry in entries:
        if entry.kind == "hunk":
            lines.append(f"─── {entry.text} ───")
        elif entry.kind == "removed":
            old_num = "" if entry.old_line is None else str(entry.old_line)
            lines.append(f"{old_num:>4}      -{entry.text}")
        elif entry.kind == "added":
            new_num = "" if entry.new_line is None else str(entry.new_line)
            lines.append(f"     {new_num:>4} +{entry.text}")
        else:
            old_num = "" if entry.old_line is None else str(entry.old_line)
            new_num = "" if entry.new_line is None else str(entry.new_line)
            lines.append(f"{old_num:>4} {new_num:>4}  {entry.text}")
        kinds.append(entry.kind)
    return "\n".join(lines), kinds


class HistoryDiffDialog(QDialog):
    def __init__(self, source_name, timestamp, difference, parent=None, *, structured=None):
        super().__init__(parent)
        self.setWindowTitle("历史差异预览")
        self.resize(840, 560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        entries: tuple[HistoryDiffLine, ...] = (
            tuple(structured) if structured is not None
            else (_parse_unified_diff_text(difference) if difference else ())
        )
        removed_count = sum(1 for item in entries if item.kind == "removed")
        added_count = sum(1 for item in entries if item.kind == "added")

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        title = QLabel(f"{source_name} · 历史时间：{timestamp}")
        title.setObjectName("settingsGroupTitle")
        title.setTextFormat(Qt.TextFormat.PlainText)
        header_row.addWidget(title)
        header_row.addStretch()
        self.summary_label = QLabel(
            f"共 {removed_count} 行删减 · {added_count} 行新增" if entries else "无差异"
        )
        self.summary_label.setObjectName("panelHint")
        header_row.addWidget(self.summary_label)
        layout.addLayout(header_row)

        hint = QLabel(
            "− 历史文本 → ＋ 当前编辑器（含未保存修改）。仅比较打开预览时的内容，不随之后的修改更新。\n"
            "只读预览；不会恢复、保存或编译文稿。"
        )
        hint.setObjectName("panelHint")
        hint.setTextFormat(Qt.TextFormat.PlainText)
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.diff_view = QPlainTextEdit()
        self.diff_view.setAccessibleName("历史与当前文本的只读差异")
        self.diff_view.setReadOnly(True)
        self.diff_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.diff_view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))

        if entries:
            rendered, kinds = _format_entries(entries)
            self.diff_view.setPlainText(rendered)
            self._apply_line_highlights(kinds)
        elif difference:
            self.diff_view.setPlainText(difference)
            fallback_kinds = [
                "added" if line.startswith("+") and not line.startswith("+++")
                else "removed" if line.startswith("-") and not line.startswith("---")
                else "hunk" if line.startswith("@@")
                else "context"
                for line in difference.splitlines()
            ]
            self._apply_line_highlights(fallback_kinds)
        else:
            self.diff_view.setPlainText("所选历史与当前文本相同。")

        layout.addWidget(self.diff_view, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _apply_line_highlights(self, kinds: list[str]) -> None:
        selections: list[QTextEdit.ExtraSelection] = []
        document = self.diff_view.document()
        for index, kind in enumerate(kinds):
            if kind == "context":
                continue
            block = document.findBlockByNumber(index)
            if not block.isValid():
                continue
            selection = QTextEdit.ExtraSelection()
            cursor = QTextCursor(block)
            cursor.clearSelection()
            selection.cursor = cursor
            selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
            if kind == "hunk":
                selection.format.setBackground(_HUNK_BG)
                selection.format.setForeground(_HUNK_FG)
                selection.format.setFontWeight(QFont.Weight.DemiBold)
            elif kind == "removed":
                selection.format.setBackground(_REMOVED_BG)
                selection.format.setForeground(_REMOVED_FG)
            elif kind == "added":
                selection.format.setBackground(_ADDED_BG)
                selection.format.setForeground(_ADDED_FG)
            selections.append(selection)
        self.diff_view.setExtraSelections(selections)
