from unittest import TestCase
from unittest.mock import patch

from PySide6.QtCore import Qt, QEvent, QPoint
from PySide6.QtGui import QColor, QKeySequence, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLineEdit
from shiboken6 import isValid

from app.core.text_positions import utf16_length
from app.gui.main_window import MainWindow
from tests.test_gui_editor import app, isolated_settings, wait_until


SOURCE = "\\documentclass{article}\n\\begin{document}\nAlpha 中文😀 50\\% text.\n\\end{document}\n"


class TextFormattingGuiTests(TestCase):
    def test_local_scope_can_expand_without_nesting_old_parameters(self):
        self.select("Alpha")
        self.tools.apply_block()
        value = self.editor.toPlainText()
        start, end = value.index(r"{\normalfont"), value.index(" 50\\%")
        cursor = self.editor.textCursor()
        cursor.setPosition(utf16_length(value[:start]))
        cursor.setPosition(utf16_length(value[:end]), QTextCursor.MoveMode.KeepAnchor)
        self.editor.setTextCursor(cursor)
        self.tools.size_choice.setCurrentIndex(self.tools.size_choice.findData("large"))
        self.tools.apply_block()
        self.assertIn(r"{\normalfont\rmfamily\large Alpha 中文😀}", self.editor.toPlainText())
        self.assertEqual(self.editor.toPlainText().count(r"\normalfont"), 1)

    def test_paragraph_scope_and_package_addition_are_one_undo(self):
        self.select("Alpha")
        self.tools.scope.setCurrentIndex(self.tools.scope.findData("paragraph"))
        self.tools.color_value.setText("#AABBCC")
        with patch.object(self.window, "compile_current") as compile_call:
            self.tools.apply_block()
            compile_call.assert_not_called()
        value = self.editor.toPlainText()
        self.assertIn(r"\usepackage{xcolor}", value)
        self.assertIn(r"\color[HTML]{AABBCC}", value)
        self.assertIn("Alpha 中文😀 50\\% text.", value)
        self.editor.undo()
        self.assertEqual(self.editor.toPlainText(), SOURCE)

    def test_bad_partial_range_and_conflicted_documents_are_not_modified(self):
        self.editor.setPlainText(SOURCE.replace("Alpha", r"\textbf{Alpha}"))
        self.select(r"\textbf{Alpha")
        before = self.editor.toPlainText()
        self.tools.apply_block()
        self.assertEqual(self.editor.toPlainText(), before)
        self.select("Alpha")
        self.tab.external_conflict = True
        self.tools.apply_block()
        self.assertEqual(self.editor.toPlainText(), before)

    def test_local_block_params_change_only_selected_content_and_can_shrink(self):
        self.select("Alpha 中文😀")
        self.tools.font_choice.setCurrentIndex(self.tools.font_choice.findData("sans"))
        self.tools.size_choice.setCurrentIndex(self.tools.size_choice.findData("large"))
        before_font = self.editor.font()
        self.tools.apply_block()
        self.assertIn(r"{\normalfont\sffamily\large Alpha 中文😀}", self.editor.toPlainText())
        self.assertTrue(self.editor.toPlainText().endswith(" 50\\% text.\n\\end{document}\n"))
        self.assertEqual(self.editor.font(), before_font)
        self.select("中文😀")
        self.tools.apply_block()
        self.assertIn(r"Alpha {\normalfont\sffamily\large 中文😀}", self.editor.toPlainText())
        self.tools.apply_block(remove=True)
        self.assertEqual(self.editor.toPlainText(), SOURCE)
        self.editor.undo()
        self.assertIn(r"{\normalfont\sffamily\large 中文😀}", self.editor.toPlainText())

    def test_local_format_in_structure_is_editable_and_parameter_changes_do_not_nest(self):
        self.select("Alpha 中文😀")
        self.tools.apply_block()
        controller = self.window.structure
        controller.set_active(True)
        wait_until(lambda: controller.snapshot is not None and controller._snapshot_key == controller._key())
        block = next(b for b in controller.snapshot.walk() if b.kind == "format")
        controller.tree.setCurrentItem(controller._items[block.start])
        controller.edit_selected()
        self.assertEqual(controller.local_editor.text.toPlainText(), "Alpha 中文😀")
        self.assertEqual(self.tools.scope.currentData(), "block")
        controller.local_editor.text.setPlainText("\nAlpha 中文😀 and more")
        self.assertEqual(controller.local_editor.block.argument, controller.local_editor.ranges[0])
        self.tools.size_choice.setCurrentIndex(self.tools.size_choice.findData("huge"))
        self.tools.apply_block()
        self.assertEqual(self.editor.toPlainText().count(r"\normalfont"), 1)
        self.assertIn("Alpha 中文😀 and more}", self.editor.toPlainText())
        self.assertIn(r"\huge ", self.editor.toPlainText())

    def test_ribbon_reuses_insert_template_controls_and_sidebar_is_information_only(self):
        self.assertTrue(self.tools.ribbon.isAncestorOf(self.window.insert_panel))
        self.assertTrue(self.tools.ribbon.template_popup.isAncestorOf(self.window.templates_panel))
        self.assertEqual([self.tools.ribbon.tabs.tabText(i) for i in range(5)],
                         ["写作", "插入", "引用", "检查", "视图"])
        labels = [self.window.sidebar_tabs.tabText(i) for i in range(self.window.sidebar_tabs.count())]
        self.assertNotIn("插入", labels)
        self.assertNotIn("模板", labels)
        self.assertIn("日志", labels)
        self.assertIs(self.window.sidebar_log.document(), self.window.log_view.document())

    def test_scope_preview_is_readonly_and_bold_respects_paragraph_scope(self):
        self.select("Alpha")
        self.tools.scope.setCurrentIndex(self.tools.scope.findData("paragraph"))
        self.tools.select_scope()
        self.assertEqual(self.editor.toPlainText(), SOURCE)
        self.assertIn("50\\% text.", self.editor.textCursor().selectedText())
        self.assertNotIn("document", self.editor.textCursor().selectedText())
        self.tools.actions["bold"].trigger()
        self.assertIn("\\textbf{\nAlpha 中文😀 50\\% text.\n}", self.editor.toPlainText())
        self.editor.undo()
        self.assertEqual(self.editor.toPlainText(), SOURCE)

    def test_empty_selection_has_no_implicit_global_format(self):
        self.tools.refresh()
        self.assertFalse(self.tools.apply_block_button.isEnabled())
        self.assertFalse(self.tools.actions["bold"].isEnabled())
        self.tools.apply("bold")
        self.assertEqual(self.editor.toPlainText(), SOURCE)
        self.assertTrue(self.tools.actions["bracket:brace"].isEnabled())

    def test_color_draft_waits_for_apply_and_cancel_preserves_source(self):
        self.select("Alpha")
        with patch("app.gui.text_formatting.QColorDialog.getColor", return_value=QColor("#123456")):
            self.tools.actions["color"].trigger()
        self.assertEqual(self.editor.toPlainText(), SOURCE)
        self.assertEqual(self.tools.color_value.text(), "#123456")
        self.tools.apply_block_button.click()
        self.assertIn(r"\color[HTML]{123456}", self.editor.toPlainText())
        self.editor.undo()
        self.assertEqual(self.editor.toPlainText(), SOURCE)

    def test_main_commands_remain_visible_and_status_survives_notices(self):
        self.window.resize(1440, 960)
        self.window.show()
        self.app.processEvents()
        toolbar = self.window.main_toolbar
        self.assertTrue(toolbar.isVisible())
        self.assertTrue(toolbar.widgetForAction(self.window.compile_action).isVisible())
        self.assertTrue(toolbar.widgetForAction(self.window.export_pdf_action).isVisible())
        self.window.statusBar().showMessage("测试提示", 1000)
        self.app.processEvents()
        self.assertTrue(self.window.workspace.bar.isVisible())

    def test_scale_without_window_resize_keeps_format_controls_fully_visible(self):
        self.window.resize(1440, 960)
        self.window.show()
        self.app.processEvents()
        previous = self.app.ui_scale_manager.scale
        self.addCleanup(self.app.ui_scale_manager.apply_scale, previous)
        size = self.window.size()
        before = self.editor.toPlainText()
        self.window.set_ui_scale(1.5)
        for _ in range(6):
            self.app.processEvents()
        self.assertEqual(self.window.size(), size)
        for control in (self.tools.scope, self.tools.size_choice, self.tools.apply_block_button,
                        self.tools.range_button):
            self.assertTrue(control.visibleRegion().contains(control.rect()), control.accessibleName())
        tabs = self.tools.ribbon.tabs
        corner = self.window.main_toolbar
        page = tabs.currentWidget()
        corner_rect = corner.rect().translated(corner.mapTo(tabs, QPoint()))
        page_rect = page.rect().translated(page.mapTo(tabs, QPoint()))
        self.assertFalse(corner_rect.intersects(page_rect))
        self.assertEqual(self.editor.toPlainText(), before)
        self.assertFalse(self.window.compile_authorized_roots)

    def test_programmatic_console_page_changes_and_compile_errors_do_not_open_it(self):
        from app.gui.main_window_layout import show_console
        self.window.show()
        self.window.source_panels.set_console(False)
        page = self.window.bottom_tabs.currentWidget()
        tooltip = self.window.console_action.toolTip()
        show_console(self.window, self.window.error_table, error_notice=True)
        self.assertTrue(self.window.bottom_tabs.isHidden())
        self.assertEqual(self.window.console_action.toolTip(), tooltip)
        self.assertIs(self.window.bottom_tabs.currentWidget(), page)
        self.window.bottom_tabs.setCurrentWidget(self.window.diagnostic_panel)
        self.assertTrue(self.window.bottom_tabs.isHidden())
        show_console(self.window, self.window.diagnostic_panel)
        self.assertFalse(self.window.bottom_tabs.isHidden())

    def setUp(self):
        self.app = app()
        self.window = MainWindow(settings_store=isolated_settings())
        self.window.auto_compile_action.setChecked(False)
        self.window.new_document()
        self.tab = self.window.current_tab()
        self.editor = self.tab.editor
        self.editor.setPlainText(SOURCE)
        self.tools = self.window.formatting
        self.addCleanup(self.dispose)

    def dispose(self):
        if not isValid(self.window):
            return
        for tab in self.window.tabs.values():
            self.window.documents.cancel_save_timer(tab)
            tab.modified = tab.dirty = False
        self.window.close()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def select(self, text, editor=None):
        editor = editor or self.editor
        value = editor.toPlainText()
        start = value.index(text)
        cursor = editor.textCursor()
        cursor.setPosition(utf16_length(value[:start]))
        cursor.setPosition(utf16_length(value[:start + len(text)]), QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)

    def test_unicode_color_and_package_are_one_undo_without_compile(self):
        self.select("中文😀")
        with patch.object(self.window, "compile_current") as compile_call:
            self.tools.apply("color", "12ab34")
            self.assertIn(r"\textcolor[HTML]{12AB34}{中文😀}", self.editor.toPlainText())
            self.assertIn(r"\usepackage{xcolor}", self.editor.toPlainText())
            self.assertEqual(self.editor.textCursor().selectedText(), "中文😀")
            compile_call.assert_not_called()
        self.editor.undo()
        self.assertEqual(self.editor.toPlainText(), SOURCE)
        self.editor.redo()
        self.assertIn(r"\textcolor[HTML]{12AB34}{中文😀}", self.editor.toPlainText())

    def test_common_commands_have_one_shared_shortcut(self):
        for name, key in (("new_project_action", "Ctrl+N"), ("open_file_action", "Ctrl+O"),
                          ("save_as_action", "Ctrl+Shift+S"), ("compile_action", "Ctrl+Return"),
                          ("formula_composer_action", "Ctrl+M"), ("sync_pdf_action", "Ctrl+Alt+J")):
            with self.subTest(action=name):
                self.assertEqual(getattr(self.window, name).shortcut(), QKeySequence(key))

    def test_formula_bracket_shortcut_stays_in_draft_and_cancel_preserves_document(self):
        from app.gui.formula_dialog import FormulaDialog
        start = SOURCE.index("Alpha")
        dialog = FormulaDialog(self.window, SOURCE, start, start, seed_text=r"\(x+1\)")
        try:
            dialog.show()
            dialog.visual_edit.select_all()
            dialog.visual_edit.setFocus()
            self.app.processEvents()
            QTest.keyClick(dialog.visual_edit, Qt.Key.Key_9,
                           Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
            self.assertEqual(dialog.visual_edit.latex(), r"\left(x+1\right)")
            self.assertIn(r"\left(x+1\right)", dialog.source_edit.toPlainText())
            self.assertEqual(self.editor.toPlainText(), SOURCE)
            dialog.reject()
            self.assertEqual(self.editor.toPlainText(), SOURCE)
        finally:
            dialog.deleteLater()

    def test_font_size_underline_and_empty_brackets_write_latex(self):
        for kind, value, expected in (("font", "sans", r"\textsf{Alpha}"),
                                     ("size", "Large", r"{\Large Alpha}"),
                                     ("underline", "", r"\uline{Alpha}")):
            self.editor.setPlainText(SOURCE)
            self.select("Alpha")
            self.tools.apply(kind, value)
            self.assertIn(expected, self.editor.toPlainText())
            if kind == "underline":
                self.assertIn(r"\usepackage[normalem]{ulem}", self.editor.toPlainText())
            self.editor.undo()
            self.assertEqual(self.editor.toPlainText(), SOURCE)
        self.select("Alpha")
        cursor = self.editor.textCursor()
        cursor.clearSelection()
        self.editor.setTextCursor(cursor)
        self.tools.actions["bracket:brace"].trigger()
        self.editor.insertPlainText("value")
        self.assertIn(r"\{value\}", self.editor.toPlainText())

    def test_shortcuts_do_not_modify_search_or_other_inputs(self):
        self.window.show()
        self.select("Alpha")
        self.editor.setFocus()
        self.app.processEvents()
        QTest.keyClick(self.editor, Qt.Key.Key_B, Qt.KeyboardModifier.ControlModifier)
        self.assertIn(r"\textbf{Alpha}", self.editor.toPlainText())
        before = self.editor.toPlainText()
        search = QLineEdit(self.window)
        search.show()
        search.setFocus()
        self.app.processEvents()
        QTest.keyClick(search, Qt.Key.Key_B, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(self.editor.toPlainText(), before)

    def test_color_cancel_or_changed_target_is_nonmutating(self):
        self.select("Alpha")
        with patch("app.gui.text_formatting.QColorDialog.getColor", return_value=QColor()):
            self.tools.choose_color()
        self.assertEqual(self.editor.toPlainText(), SOURCE)
        def changed(*_args):
            self.editor.insertPlainText("New user content")
            return QColor("red")
        with patch("app.gui.text_formatting.QColorDialog.getColor", side_effect=changed):
            self.tools.choose_color()
        self.assertNotIn(r"\textcolor", self.editor.toPlainText())
        self.assertIn("New user content", self.editor.toPlainText())

    def test_color_dialog_return_after_window_destruction_is_ignored(self):
        self.select("Alpha")
        def close(*_args):
            self.tab.modified = self.tab.dirty = False
            self.window.close()
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            return QColor("red")
        with patch("app.gui.text_formatting.QColorDialog.getColor", side_effect=close):
            self.tools.choose_color()
        self.assertFalse(isValid(self.window))

    def test_readonly_conflict_and_composition_keep_source(self):
        self.select("Alpha")
        for attribute in ("external_conflict",):
            with patch.object(self.tab, attribute, True):
                self.tools.apply("bold")
                self.assertEqual(self.editor.toPlainText(), SOURCE)
        self.editor.setReadOnly(True)
        self.tools.apply("italic")
        self.assertEqual(self.editor.toPlainText(), SOURCE)
        self.editor.setReadOnly(False)
        with patch.object(self.editor, "has_preedit", return_value=True):
            self.tools.apply("bold")
        self.assertEqual(self.editor.toPlainText(), SOURCE)

    def test_plain_local_block_maps_escaped_text_and_keeps_one_source_undo(self):
        view = self.window.structure
        view.set_active(True)
        self.assertTrue(wait_until(lambda: view._key() == view._snapshot_key))
        block = next(b for b in view.snapshot.walk() if b.kind == "text")
        view.tree.setCurrentItem(view._items[block.start])
        view.edit_selected()
        local = view.local_editor
        self.assertTrue(local.plain[0])
        self.select("中文😀", local.text)
        self.tools.apply("bold")
        self.assertIn(r"\textbf{中文😀} 50\% text.", self.editor.toPlainText())
        self.assertEqual(local.text.textCursor().selectedText(), "中文😀")
        self.assertEqual(local.key, view._key())
        self.tools.apply("color", "FF0000")
        self.assertIn(r"\textcolor[HTML]{FF0000}{中文😀}", self.editor.toPlainText())
        view.undo_source()
        self.assertIn(r"\textbf{中文😀} 50\% text.", self.editor.toPlainText())
        self.assertNotIn(r"\usepackage{xcolor}", self.editor.toPlainText())
        self.editor.undo()
        self.assertEqual(self.editor.toPlainText(), SOURCE)
