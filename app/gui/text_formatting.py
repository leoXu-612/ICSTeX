"""One set of text actions shared by the source toolbar, menu and shortcuts."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QObject, QRectF, QSignalBlocker, QSize, Qt
from PySide6.QtGui import QAction, QColor, QIcon, QKeySequence, QPainter, QPen, QPixmap, QTextCursor
from PySide6.QtWidgets import (QColorDialog, QComboBox, QFrame, QLabel, QLineEdit,
                              QMenu, QPushButton, QSizePolicy, QToolBar, QToolButton, QWidget)
from shiboken6 import isValid

from app.core.document_structure import SourceEdit
from app.core.format_block import read_format_block
from app.core.text_formatting import (
    BRACKET_SHORTCUTS, FONT_FAMILIES, TEXT_SIZES, format_package_edit, format_text, plain_source_offsets,
    local_format_edit, format_scope_range,
)
from app.core.text_positions import python_index_from_utf16, utf16_length
from app.gui.main_window_support import set_dynamic_property
from app.gui.theme import COLOR_BORDER, COLOR_TEXT, ui_font
from app.gui.responsive.helpers import ButtonFlowLayout


def _color_swatch_icon(color_hex: str) -> QIcon:
    pixmap = QPixmap(14, 14)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    rect = QRectF(1.5, 1.5, 11.0, 11.0)
    fill = QColor(color_hex) if color_hex and QColor(color_hex).isValid() else QColor(COLOR_TEXT)
    painter.setPen(QPen(QColor(COLOR_BORDER), 1.0))
    painter.setBrush(fill)
    painter.drawRoundedRect(rect, 3.0, 3.0)
    painter.end()
    return QIcon(pixmap)


class TextFormattingController(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.actions = {}
        self.scope_bar = QWidget()
        row = ButtonFlowLayout(self.scope_bar)
        row.setContentsMargins(0, 2, 0, 2)
        row.setSpacing(6)
        self._format_divider = QFrame(self.scope_bar)
        self._format_divider.setObjectName("ribbonDivider")
        self._format_divider.setFrameShape(QFrame.Shape.NoFrame)
        self._format_divider.setFixedHeight(28)
        scope_label = QLabel("局部范围")
        scope_label.setObjectName("toolbarGroupLabel")
        self.scope = QComboBox()
        for label, value in (("选中文字", "selection"), ("当前段落", "paragraph"), ("当前块", "block")):
            self.scope.addItem(label, value)
        self.scope.setAccessibleName("格式作用范围")
        self.font_choice, self.size_choice = QComboBox(), QComboBox()
        for label, value in FONT_FAMILIES:
            self.font_choice.addItem(label, value)
        for label, value in TEXT_SIZES:
            self.size_choice.addItem(label, value)
        self.size_choice.setCurrentIndex(self.size_choice.findData("normalsize"))
        self.font_choice.setAccessibleName("局部字体")
        self.size_choice.setAccessibleName("局部字号")
        self.color_value = QLineEdit(self.scope_bar)
        self.color_value.setPlaceholderText("继承颜色 / #RRGGBB")
        self.color_value.setAccessibleName("局部颜色")
        self.color_value.setMaximumWidth(170)
        self.pick_block_color = QPushButton("颜色")
        self.pick_block_color.setObjectName("formatScopeAction")
        self.pick_block_color.setAccessibleName("选择局部颜色")
        self.pick_block_color.setIcon(_color_swatch_icon(""))
        self.pick_block_color.setIconSize(QSize(14, 14))
        self.pick_block_color.setToolTip("选择局部格式文字颜色（选择后点击“应用格式”生效）")
        self.pick_block_color.clicked.connect(self.choose_block_color)
        self.apply_block_button = QPushButton("应用格式")
        self.apply_block_button.setObjectName("applyFormatButton")
        self.apply_block_button.setToolTip("将左侧字体、字号和颜色一次性应用到所选范围；可一次撤销。")
        self.apply_block_button.clicked.connect(self.apply_block)
        self.remove_block_button = QPushButton("移除格式", self.scope_bar)
        self.remove_block_button.clicked.connect(lambda: self.apply_block(remove=True))
        self.range_button = QPushButton("调整范围")
        self.range_button.setObjectName("formatScopeAction")
        self.range_button.clicked.connect(self.select_scope)
        self.range_button.setToolTip("在源码中显示范围；可重新选取，再点击应用格式。不会修改内容。")
        self.color_value.hide()  # Value retained for the single color picker, not a second input.
        row.addWidget(self._format_divider)
        row.addWidget(scope_label)
        for control in (self.scope, self.font_choice, self.size_choice, self.pick_block_color,
                        self.apply_block_button, self.range_button):
            row.addWidget(control)
        self.remove_block_button.hide()
        self.font_choice.currentIndexChanged.connect(lambda _idx: self._set_apply_pending(True))
        self.size_choice.currentIndexChanged.connect(lambda _idx: self._set_apply_pending(True))
        self.color_value.textChanged.connect(self._sync_color_swatch)
        self.bar = QToolBar("文字格式", window)
        self.bar.setObjectName("textFormatBar")
        self.bar.layout().setContentsMargins(0, 0, 0, 0)
        self.bar.setFont(ui_font(12))
        self.bar.setMovable(False)
        self.bar.setIconSize(QSize(16, 16))
        self.bar.setMinimumWidth(0)
        self.bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.bar.setToolTip("作用于文稿/PDF，不改变编辑器显示字号。选中文字后应用；未选中时插入可填写位置。")
        self.menu = window.edit_menu.addMenu("文字格式")
        self.buttons = {}
        for key, title in (("undo", "撤销"), ("redo", "重做")):
            self.bar.addAction(self._action(key, title, "", lambda key=key: self.undo(redo=key == "redo")))
        self.bar.addSeparator()
        for kind, label, shortcut, caption in (
            ("bold", "粗体", "Ctrl+B", "B"), ("italic", "斜体", "Ctrl+I", "I"),
            ("underline", "下划线", "Ctrl+U", "U"), ("strike", "删除线", "", "删除线"),
        ):
            action = self._action(kind, label, shortcut, lambda kind=kind: self.apply(kind))
            if kind != "strike":
                self.bar.addAction(action)
                action.setIconText(caption)
                button = self.bar.widgetForAction(action)
                font = button.font()
                font.setBold(kind == "bold")
                font.setItalic(kind == "italic")
                font.setUnderline(kind == "underline")
                button.setFont(font)
        self.bar.addSeparator()
        for kind, label, choices, shortcut in (
            ("font", "字体", FONT_FAMILIES, "Ctrl+Shift+F"),
            ("size", "字号", TEXT_SIZES, "Ctrl+Shift+P"),
            ("bracket", "括号", (("小括号 ( )", "round"), ("中括号 [ ]", "square"), ("大括号 { }", "brace")), ""),
        ):
            button = QToolButton(self.bar)
            button.setText(label)
            button.setAccessibleName("文稿" + label)
            button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            menu = QMenu(label, button)
            for text, value in choices:
                action = self._action(kind + ":" + value, text, BRACKET_SHORTCUTS.get(value, ""),
                                      lambda kind=kind, value=value: self.apply(kind, value))
                self.menu.removeAction(action)
                menu.addAction(action)
            button.setMenu(menu)
            self.menu.addMenu(menu)
            # Family/size are explicit local-block parameters above; preserve
            # selection-format menu/shortcuts, not a second visible control row.
            if kind == "bracket":
                self.bar.addWidget(button)
            else:
                button.hide()
            self.buttons[kind] = button
            if shortcut:
                action = self._action(kind + ":choose", label + "…", shortcut,
                    lambda kind=kind: self.choose_block_parameter(kind))
                self.menu.removeAction(action)  # Shortcut shares the visible menu opener.
                button.setToolTip(action.toolTip())
        color = self._action("color", "局部颜色…", "Ctrl+Shift+C", self.choose_block_color)
        color.setIconText("颜色")
        self.menu.addAction(self._action("remove_scope", "移除局部格式（保留内容）", "",
                                        lambda: self.apply_block(remove=True)))
        self.range_hint = QLabel("先选定文字或内容块；只改变这一范围。", self.scope_bar)
        self.range_hint.hide()
        # Reuse the existing wrapping layout: large text/narrow windows wrap
        # whole control groups instead of hiding them inside a horizontal strip.
        row.addWidget(self.bar)
        bar_item = row.takeAt(row.count() - 1)
        items = [row.takeAt(0) for _ in range(row.count())]
        row.addItem(bar_item)
        for item in items:
            row.addItem(item)
        self.scope.currentIndexChanged.connect(self.update_range_hint)
        from app.gui.writing_ribbon import WritingRibbon
        self.ribbon = WritingRibbon(window, self)
        self.register_editor(window.structure.local_editor.text)
        self.refresh()

    def undo(self, *, redo=False):
        target = self._target()
        if target is None:
            return
        if target[2] is not None:
            self.window.structure.undo_source(redo=redo)
        else:
            (target[1].redo if redo else target[1].undo)()

    def _action(self, key, label, shortcut, callback):
        action = QAction(label, self)
        action.setMenuRole(QAction.MenuRole.NoRole)
        action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        hint = (label if key in {"undo", "redo"} else
                label + ("：可包裹选区或直接填写" if key.startswith("bracket") else "：只作用于当前范围"))
        if shortcut:
            hint += " · " + action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        action.setToolTip(hint)
        action.triggered.connect(lambda _checked=False: callback())
        self.actions[key] = action
        self.menu.addAction(action)
        return action

    def register_editor(self, editor):
        # Scope shortcuts to writing editors, never search fields or dialogs.
        for action in self.actions.values():
            editor.addAction(action)
        editor.selectionChanged.connect(self.update_range_hint)

    def _target(self):
        if not isValid(self.window) or self.window.readiness._closed:
            return None
        tab = self.window.current_tab()
        if (tab is None or self.window.block_mode_action.isChecked() or tab.editor.isReadOnly()
                or tab.external_conflict or id(tab) in self.window.documents.checkpoint_tabs):
            return None
        local = self.window.structure.local_editor
        if self.window.structure.active:
            if local.key is None or local.is_table or local.key != self.window.structure._key():
                return None
            return tab, local.text, local
        return tab, tab.editor, None

    def refresh(self):
        tab = self.window.current_tab()
        legacy = self.window.block_mode_action.isChecked() and self.window.block_session is not None
        self.ribbon.setVisible(tab is not None or legacy)
        # Legacy Block commands also live in the shared corner toolbar. Keep
        # them reachable while disabling only source-specific task pages.
        self.ribbon.tabs.tabBar().setEnabled(not legacy)
        for index in range(self.ribbon.tabs.count()):
            self.ribbon.tabs.widget(index).setEnabled(not legacy)
        enabled = self._target() is not None
        self.bar.setEnabled(enabled)
        self.scope_bar.setEnabled(enabled)
        for action in self.actions.values():
            action.setEnabled(enabled)
        self.update_range_hint()

    def update_range_hint(self, *_):
        target = self._target()
        if target is None:
            self.range_hint.setText("先打开正文块或源码，选择要设置格式的内容。")
            return
        cursor = target[1].textCursor()
        count = len(cursor.selectedText())
        first = target[1].document().findBlock(cursor.selectionStart()).blockNumber() + 1
        last = target[1].document().findBlock(cursor.selectionEnd()).blockNumber() + 1
        location = "块内" if target[2] else "源码"
        self.range_hint.setText((f"{location}第 {first}–{last} 行 · {count} 个字符" if count else "未选择文字") +
                               " · 作用范围：" + self.scope.currentText() + " · 不改变全篇设置")
        self.scope_bar.setToolTip(self.range_hint.text())
        self.scope.setToolTip(self.range_hint.text())
        self.apply_block_button.setEnabled(bool(count) or self.scope.currentData() != "selection")
        for kind in ("bold", "italic", "underline", "strike"):
            self.actions[kind].setEnabled(bool(count) or self.scope.currentData() != "selection")

    def select_scope(self):
        """Reveal local source bounds on an explicit action; never parse while typing."""
        target = self._target()
        if target is None:
            return
        tab, editor, local = target
        if local is not None:
            # The local editor already represents its bounded block. Selecting
            # here does not leave the working view or lose its current draft.
            editor.selectAll()
            self.scope.setCurrentIndex(self.scope.findData("selection"))
            editor.setFocus()
            return
        cursor = editor.textCursor()
        source = editor.toPlainText()
        a = python_index_from_utf16(source, cursor.selectionStart())
        b = python_index_from_utf16(source, cursor.selectionEnd())
        try:
            a, b = format_scope_range(source, a, b, self.scope.currentData())
        except (ValueError, TypeError) as exc:
            self.window.statusBar().showMessage(str(exc), 5000)
            return
        cursor.setPosition(utf16_length(source[:a]))
        cursor.setPosition(utf16_length(source[:b]), QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)
        self.scope.setCurrentIndex(self.scope.findData("selection"))
        editor.setFocus()
        self.window.statusBar().showMessage("范围已高亮；可重新选取，点击应用格式后才修改文稿。", 5000)

    def choose_block_parameter(self, kind):
        self.ribbon.tabs.setCurrentIndex(0)
        combo = self.font_choice if kind == "font" else self.size_choice
        combo.setFocus()
        combo.showPopup()

    def _set_apply_pending(self, pending: bool) -> None:
        set_dynamic_property(self.apply_block_button, "pending", "true" if pending else "false")

    def _sync_color_swatch(self, text: str) -> None:
        cleaned = text.strip()
        self.pick_block_color.setIcon(_color_swatch_icon(cleaned))
        if cleaned:
            self.pick_block_color.setText("颜色")
            self.pick_block_color.setToolTip(f"已选局部颜色：{cleaned.upper()}（点击“应用格式”生效）")
        else:
            self.pick_block_color.setText("颜色")
            self.pick_block_color.setToolTip("选择局部格式文字颜色（选择后点击“应用格式”生效）")

    def choose_block_color(self):
        target = self._target()
        if target is None:
            return
        editor = target[1]
        revision = editor.source_revision
        color = QColorDialog.getColor(QColor(self.color_value.text() or "#1f2937"), self.window,
                                      "局部格式颜色（点击应用后生效）")
        if (color.isValid() and isValid(self.color_value) and isValid(editor)
                and self._target() == target and editor.source_revision == revision):
            self.color_value.setText(color.name())
            self._set_apply_pending(True)

    def load_block(self, block):
        tab = self.window.current_tab()
        model = read_format_block(tab.editor.toPlainText(), block.start, block.end) if tab else None
        if model is None:
            return
        with QSignalBlocker(self.font_choice), QSignalBlocker(self.size_choice):
            self.font_choice.setCurrentIndex(self.font_choice.findData(model.font))
            self.size_choice.setCurrentIndex(self.size_choice.findData(model.size))
        self.color_value.setText("#" + model.color if model.color else "")
        self.scope.setCurrentIndex(self.scope.findData("block"))
        self._set_apply_pending(False)
        self.ribbon.tabs.setCurrentIndex(0)
        self.update_range_hint()

    def apply_block(self, _checked=False, *, remove=False):
        """One guarded source transaction. No file writes, preferences or compilation."""
        target = self._target()
        if target is None:
            return
        tab, editor, local = target
        if editor.has_preedit():
            self.window.statusBar().showMessage("请先确认输入法候选，再应用格式。", 4000)
            return
        try:
            source = tab.editor.toPlainText()
            fragment = editor.toPlainText()
            cursor = editor.textCursor()
            a = python_index_from_utf16(fragment, cursor.selectionStart())
            b = python_index_from_utf16(fragment, cursor.selectionEnd())
            if a is None or b is None:
                raise ValueError("请选择完整字符。")
            lo, hi = (local.ranges[0] if local else (0, len(source)))
            if local and local.plain[0]:
                decoded, positions = plain_source_offsets(source[lo:hi])
                if decoded != fragment:
                    raise ValueError("内容已变化，请重新打开此块。")
                a, b = positions[a], positions[b]
            a, b = a + lo, b + lo
            plan = local_format_edit(source, a, b, self.scope.currentData(), self.font_choice.currentData(),
                                     self.size_choice.currentData(), self.color_value.text().strip().lstrip("#"), remove=remove)
            edit = plan.edit
            package = format_package_edit(source, plan.packages)
            if package is not None and package.start > edit.start:
                raise ValueError("请只对正文内容应用局部格式。")
            edits = [edit] + ([package] if package else [])
            self.window.structure.apply_local_edits(edits, source=source, key=self.window.structure._key())
            position = edit.start + plan.selection_start + (len(package.text) if package else 0)
            value = tab.editor.toPlainText()
            selected = QTextCursor(tab.editor.document())
            selected.setPosition(utf16_length(value[:position]))
            selected.setPosition(utf16_length(value[:position + plan.selection_end - plan.selection_start]), QTextCursor.MoveMode.KeepAnchor)
            tab.editor.setTextCursor(selected)
            if local:
                self.window.structure.leave_local_editor()
            self._set_apply_pending(False)
            self.window.statusBar().showMessage("已移除局部格式，内容保留。" if remove else
                "局部格式已应用；结构视图中可再次编辑。选取块内部分文字再应用可缩小范围。", 6000)
        except ValueError as exc:
            self.window.statusBar().showMessage(str(exc), 6000)

    def choose_color(self):
        target = self._target()
        if target is None:
            return
        tab, editor, local = target
        validate = self.window.insertions._source_target_validator(tab)
        revision = editor.source_revision
        cursor = editor.textCursor()
        selection = cursor.position(), cursor.anchor()
        color = QColorDialog.getColor(QColor("#1f2937"), self.window, "文字颜色（影响 PDF）")
        if not color.isValid():
            return
        if (validate() or not isValid(editor) or self._target() != target
                or editor.source_revision != revision
                or (editor.textCursor().position(), editor.textCursor().anchor()) != selection):
            if isValid(self.window):
                self.window.statusBar().showMessage("编辑目标已变化，未应用旧颜色选择。", 5000)
            return
        self.apply("color", color.name()[1:])

    def apply(self, kind, value=""):
        target = self._target()
        if target is None:
            if isValid(self.window):
                self.window.statusBar().showMessage("请在可编辑的正文/源码中选择文字；结构视图请先点击“编辑内容”。", 5000)
            return
        tab, editor, local = target
        if editor.has_preedit():
            self.window.statusBar().showMessage("请先确认输入法候选，再应用格式。", 4000)
            return
        try:
            source = tab.editor.toPlainText()
            fragment = editor.toPlainText()
            cursor = editor.textCursor()
            start = python_index_from_utf16(fragment, cursor.selectionStart())
            end = python_index_from_utf16(fragment, cursor.selectionEnd())
            if start is None or end is None:
                raise ValueError("选区不在完整字符边界；原文未修改。")
            if kind != "bracket" and local is None:
                start, end = format_scope_range(fragment, start, end, self.scope.currentData())
            offset = 0
            if local is not None:
                offset, limit = local.ranges[0]
                if local.plain[0]:
                    raw = source[offset:limit]
                    decoded, positions = plain_source_offsets(raw)
                    if decoded != fragment:
                        raise ValueError("块内容已变化，请重新打开编辑。")
                    fragment, start, end = raw, positions[start], positions[end]
            plan = format_text(fragment, start, end, kind, value)
            body_edit = SourceEdit(offset + plan.edit.start, offset + plan.edit.end, plan.edit.text)
            package = format_package_edit(source, plan.packages)
            if package is not None and package.start > body_edit.start:
                raise ValueError("请对正文中的文字应用格式，不修改导言区。")
            edits = [body_edit] + ([package] if package is not None else [])
            key = self.window.structure._key()
            if local is not None:
                local.writing = True
            try:
                self.window.structure.apply_local_edits(edits, source=source, key=key)
                package_delta = len(package.text) if package is not None else 0
                inserted_at = body_edit.start + package_delta
                if local is not None:
                    lo, hi = local.ranges[0]
                    delta = len(body_edit.text) - (body_edit.end - body_edit.start)
                    local.ranges = [(lo + package_delta, hi + package_delta + delta)]
                    local.source, local.key = tab.editor.toPlainText(), self.window.structure._key()
                    argument = local.ranges[0] if local.block.argument is not None else None
                    local.block = replace(local.block, start=local.block.start + package_delta,
                                          end=local.block.end + package_delta + delta, argument=argument)
                    lo, hi = local.ranges[0]
                    with QSignalBlocker(editor):
                        editor.setPlainText(local.source[lo:hi])
                    local.plain = [False]
                    editor.auto_pairs_enabled = editor.auto_environment_enabled = True
                    editor.auto_item_enabled = editor.snippets_enabled = True
                    local.help.setText("格式已写入文稿。此块保留 LaTeX 写法，可继续用格式按钮；最终效果请看右侧 PDF。")
                    local.refresh_preview()
                    inserted_at -= lo
                cursor = QTextCursor(editor.document())
                current = editor.toPlainText()
                start = inserted_at + plan.selection_start
                end = inserted_at + plan.selection_end
                cursor.setPosition(utf16_length(current[:start]))
                cursor.setPosition(utf16_length(current[:end]), QTextCursor.MoveMode.KeepAnchor)
                editor.setTextCursor(cursor)
                editor.setFocus()
            finally:
                if local is not None:
                    local.writing = False
            self.window.statusBar().showMessage("已应用文稿格式；可一次撤销。未选中文字时，直接在括号内填写。", 4000)
            self.refresh()
        except ValueError as exc:
            self.window.statusBar().showMessage(str(exc), 6000)
