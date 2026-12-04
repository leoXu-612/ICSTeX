from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from app.core.compiler import BuildPurpose, CompileOutcome, CompileResult
from app.core.latex_tools import LaTeXEngine, LaTeXToolchain
from app.core.paths import preview_root_dir_for
from app.core.pdf_state import PdfFreshness
from app.core.preview_state import PreviewFreshness
from app.core.settings import AppSettings
from app.core.synctex import SyncPosition, source_to_pdf
from app.gui.main_window import EditorTab, MainWindow


def _app() -> QApplication:
    instance = QApplication.instance()
    if instance is None:
        instance = QApplication([])
    return instance


def _wait_until(predicate) -> bool:
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class GuiPreviewPipelineTests(TestCase):
    """Offscreen regression coverage for the preview/final build boundary."""

    def setUp(self) -> None:
        _app()
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.directory = Path(self._tmp.name).resolve()
        settings = AppSettings(
            QSettings(
                str(self.directory / "settings.ini"),
                QSettings.Format.IniFormat,
            )
        )
        self.window = MainWindow(settings_store=settings)
        # These fixtures now contain valid PDFs and exercise loaded build identity.
        # Keep the real reader; the old main-wide stub predates these assertions.
        warning = patch.object(QMessageBox, "warning", side_effect=AssertionError(
            "Unexpected modal warning in preview pipeline test"))
        warning.start()
        self.addCleanup(warning.stop)
        self.window._watch_file = lambda _path: None  # type: ignore[method-assign]
        self.window.auto_compile_action.setChecked(False)
        self.addCleanup(self._close_window)

    def _close_window(self) -> None:
        for tab in self.window.tabs.values():
            tab.modified = False
            tab.dirty = False
        self.window.pdf_panel.clear_pdf()
        self.window.close()

    def _add_document(self, text: str = "hello") -> EditorTab:
        source = self.directory / "main.tex"
        source.write_text(text, encoding="utf-8")
        tab = EditorTab(editor=self.window._make_editor(text), path=source)
        self.window._add_tab(tab, source.name)
        tab.manager = self.window.create_compile_manager(source)
        return tab

    def _result(
        self,
        tab: EditorTab,
        purpose: BuildPurpose,
        build_id: int,
        *,
        pdf_bytes: bytes | None = None,
    ) -> CompileResult:
        manager = tab.manager
        assert manager is not None
        output_dir = manager.output_dir_for(purpose)
        pdf_file = manager.pdf_file_for(purpose)
        output_dir.mkdir(parents=True, exist_ok=True)
        if pdf_bytes is None:
            from tests.test_pdf_panel import _write_zoom_pdf
            _write_zoom_pdf(pdf_file)
        else:
            pdf_file.write_bytes(pdf_bytes)
        return CompileResult(
            root_file=manager.root_file,
            output_dir=output_dir,
            pdf_file=pdf_file,
            log_file=manager.log_file_for(purpose),
            command=[],
            returncode=0,
            stdout="",
            stderr="",
            duration_seconds=0.1,
            outcome=CompileOutcome.SUCCESS,
            build_id=build_id,
            purpose=purpose,
            preview_fidelity="proxy" if purpose is BuildPurpose.PREVIEW else None,
        )

    def _start(self, tab: EditorTab, purpose: BuildPurpose, build_id: int) -> None:
        manager = tab.manager
        assert manager is not None
        key = (manager.root_file, build_id)
        self.window.compile_build_owners[key] = manager
        self.window.compile_purposes[key] = purpose
        self.window.on_compile_started(str(manager.root_file), build_id)

    def _finish(self, result: CompileResult) -> None:
        with (
            patch.object(self.window, "run_project_check", return_value=[]),
            patch.object(self.window, "update_word_count"),
            patch.object(self.window, "_create_history_snapshot"),
        ):
            self.window.on_compile_finished(result)

    def _finish_success(
        self,
        tab: EditorTab,
        purpose: BuildPurpose,
        build_id: int,
    ) -> Path:
        result = self._result(tab, purpose, build_id)
        self._start(tab, purpose, build_id)
        self._finish(result)
        return result.pdf_file

    def test_successful_preview_and_final_both_leave_time_for_first_pdf_paint(self):
        tab = self._add_document()
        for build_id, purpose in enumerate((BuildPurpose.PREVIEW, BuildPurpose.FINAL), 1):
            with self.subTest(purpose=purpose):
                result = self._result(tab, purpose, build_id)
                self._start(tab, purpose, build_id)
                cursor = tab.editor.textCursor().position()
                with patch.object(self.window.word_counts, "schedule") as schedule, \
                     patch.object(self.window, "update_word_count") as immediate, \
                     patch.object(self.window, "run_project_check", return_value=[]), \
                     patch.object(self.window, "_create_history_snapshot"):
                    self.window.on_compile_finished(result)
                schedule.assert_called_once_with(delay_ms=1000)
                immediate.assert_not_called()
                store = self.window.preview_state if purpose is BuildPurpose.PREVIEW else self.window.pdf_state
                record = store.record_for(tab.manager.root_file)
                self.assertEqual(record.latest_build_id, build_id)
                self.assertEqual(record.last_successful_pdf, result.pdf_file)
                self.assertEqual(record.last_successful_revision, record.source_revision)
                self.assertEqual(tab.editor.textCursor().position(), cursor)

    def test_delayed_preview_check_cannot_clear_newer_compile_diagnostics(self):
        tab = self._add_document()
        root = tab.manager.root_file
        self._finish_success(tab, BuildPurpose.PREVIEW, 31)
        revision = self.window.pdf_state.record_for(root).source_revision
        with patch.object(self.window, "run_project_check") as check:
            self.window.compile._check_displayed_preview(root, revision, 31)
            check.assert_called_once_with([], switch_to_panel=False)
            self.window.pdf_state.begin_build(root, 32)
            self.window.pdf_state.finish_build(root, 32, CompileOutcome.LATEX_ERROR)
            self.assertEqual(self.window.displayed_pdfs[root].build_id, 31)
            self.window.compile._check_displayed_preview(root, revision, 31)
            self.assertEqual(check.call_count, 1)

    def test_display_pins_preview_and_releases_it_after_switch_or_clear(self):
        tab = self._add_document()
        released = []
        def pin(path):
            return lambda: released.append(path)

        with patch.object(tab.manager, "retain_preview_pdf", side_effect=pin):
            first = self._finish_success(tab, BuildPurpose.PREVIEW, 31)
            self.assertEqual(released, [])
            self._finish_success(tab, BuildPurpose.FINAL, 32)
            self.assertEqual(released, [first])
            self.window._mark_source_edited(tab)
            second = self._finish_success(tab, BuildPurpose.PREVIEW, 33)
            self.assertEqual(released, [first])
            self.window.pdf_panel.clear_pdf()
            self.assertEqual(released, [first, second])

    def test_unsaved_manager_binding_on_child_still_stops_and_cleans_its_root(self):
        tab = self._add_document("\\documentclass{article}\n\\input{chapters/one}\n")
        manager = tab.manager
        self.window.project_files.set_project_root(self.directory)
        child = self.directory / "chapters" / "one.tex"
        child.parent.mkdir()
        child.write_text("% !TeX root = ../main.tex\nChapter\n", encoding="utf-8")
        self.window.open_file(child)
        self.assertIsNone(self.window.current_tab().manager)
        self.assertEqual(self.window._compile_root_for_tab(self.window.current_tab()), manager.root_file)
        with patch.object(manager, "stop_current", return_value=True) as stop:
            self.window.compile.stop_current()
        stop.assert_called_once()
        manager.output_dir.mkdir(exist_ok=True)
        (manager.output_dir / "main.aux").touch()
        self.assertTrue(self.window.compile.clean_build_cache())
        self.assertFalse(manager.output_dir.exists())

    def test_clean_cache_preserves_another_windows_live_root(self):
        tab = self._add_document()
        manager = tab.manager
        peer = MainWindow(settings_store=self.window.app_settings)
        try:
            peer.open_file(tab.path)
            peer.current_tab().manager = peer.create_compile_manager(tab.path)
            manager.output_dir.mkdir(exist_ok=True)
            marker = manager.output_dir / "main.aux"
            marker.write_text("previous", encoding="utf-8")
            with patch.object(QMessageBox, "warning"):
                self.assertFalse(self.window.compile.clean_build_cache())
            self.assertEqual(marker.read_text(), "previous")
        finally:
            peer.close()

    def test_deferred_root_preview_survives_closing_the_original_editor(self):
        from unittest.mock import PropertyMock
        window = self.window
        tab = self._add_document("\\documentclass{article}\n\\input{child}\n")
        root, manager = tab.path, tab.manager
        child = self.directory / "child.tex"
        child.write_text("% !TeX root = main.tex\nChapter\n")
        window.open_file(child)
        sibling = window.current_tab()
        sibling.manager = manager
        window.compile_authorized_roots.add(root)
        window.auto_compile_action.setChecked(True)
        with patch.object(manager, "compile_async") as launch, \
                patch.object(type(window.dependencies), "memberships_current", new_callable=PropertyMock) as ready:
            ready.return_value = False
            window.compile.compile_for_root(root, BuildPurpose.PREVIEW, reason="编辑器空闲", immediate=True)
            self.assertIn(root, window.compile._deferred_dependencies)
            window.close_tab(window.editor_tabs.indexOf(tab.editor))
            self.assertIs(window.current_tab(), sibling)
            launch.assert_not_called()
            ready.return_value = True
            window.compile.resume_dependencies()
            launch.assert_called_once_with(BuildPurpose.PREVIEW)

    def test_failed_final_preserves_immediate_statistics_request_and_stale_pdf(self):
        tab = self._add_document()
        pdf = self._finish_success(tab, BuildPurpose.FINAL, 1)
        failed = replace(self._result(tab, BuildPurpose.FINAL, 2), outcome=CompileOutcome.LATEX_ERROR,
                         returncode=1)
        self._start(tab, BuildPurpose.FINAL, 2)
        with patch.object(self.window.word_counts, "schedule") as schedule, \
             patch.object(self.window, "update_word_count") as immediate, \
             patch.object(self.window, "run_project_check", return_value=[]):
            self.window.on_compile_finished(failed)
        immediate.assert_called_once_with()
        schedule.assert_not_called()
        record = self.window.pdf_state.record_for(tab.manager.root_file)
        self.assertEqual(record.last_successful_pdf, pdf)
        self.assertEqual(record.freshness, PdfFreshness.FAILED_STALE)

    def test_preview_updates_only_preview_state_and_limits_pdf_actions(self) -> None:
        tab = self._add_document()
        manager = tab.manager
        assert manager is not None
        result = self._result(tab, BuildPurpose.PREVIEW, 1)

        self._start(tab, BuildPurpose.PREVIEW, 1)

        self.assertEqual(
            self.window.preview_state.record_for(manager.root_file).freshness,
            PreviewFreshness.COMPILING,
        )
        self.assertEqual(
            self.window.pdf_state.record_for(manager.root_file).freshness,
            PdfFreshness.UNCOMPILED,
        )

        self._finish(result)

        preview = self.window.preview_state.record_for(manager.root_file)
        canonical = self.window.pdf_state.record_for(manager.root_file)
        self.assertEqual(preview.freshness, PreviewFreshness.CURRENT)
        self.assertEqual(preview.last_successful_pdf, result.pdf_file.resolve())
        self.assertEqual(preview.fidelity, "proxy")
        self.assertEqual(canonical.freshness, PdfFreshness.UNCOMPILED)
        self.assertIsNone(canonical.last_successful_pdf)
        self.assertEqual(self.window.pdf_panel.current_pdf, result.pdf_file.resolve())
        self.assertEqual(
            self.window.displayed_pdfs[manager.root_file].purpose,
            BuildPurpose.PREVIEW,
        )
        self.assertTrue(self.window.export_pdf_action.isEnabled())
        self.assertTrue(self.window.pdf_panel.export_pdf_button.isEnabled())
        self.assertFalse(self.window.reveal_pdf_action.isEnabled())
        self.assertFalse(self.window.pdf_panel.reveal_pdf_button.isEnabled())
        self.assertTrue(self.window.sync_pdf_action.isEnabled())
        banner = self.window.pdf_panel.freshness_label.text()
        self.assertIn("快速预览", banner)
        self.assertIn("代理图", banner)
        self.assertIn("正式编译", banner)
        self.assertIn("原图", banner)

    def test_same_revision_final_success_replaces_preview_with_canonical_pdf(self) -> None:
        tab = self._add_document()
        manager = tab.manager
        assert manager is not None
        preview_pdf = self._finish_success(tab, BuildPurpose.PREVIEW, 1)

        final_pdf = self._finish_success(tab, BuildPurpose.FINAL, 2)

        preview = self.window.preview_state.record_for(manager.root_file)
        canonical = self.window.pdf_state.record_for(manager.root_file)
        self.assertEqual(preview.last_successful_revision, canonical.last_successful_revision)
        self.assertNotEqual(preview_pdf, final_pdf)
        self.assertEqual(canonical.freshness, PdfFreshness.CURRENT)
        self.assertEqual(self.window.pdf_panel.current_pdf, final_pdf.resolve())
        self.assertEqual(
            self.window.displayed_pdfs[manager.root_file].purpose,
            BuildPurpose.FINAL,
        )
        self.assertEqual(self.window.pdf_panel.freshness_label.text(), "正式 PDF · PDF 已是最新")
        self.assertTrue(self.window.reveal_pdf_action.isEnabled())
        self.assertTrue(self.window.sync_pdf_action.isEnabled())

        self.window.pdf_state.mark_edited(manager.root_file)
        self.window._update_pdf_action_state()
        self.assertFalse(self.window.sync_pdf_action.isEnabled())

    def test_reverse_sync_uses_current_preview_instead_of_stale_final(self) -> None:
        tab = self._add_document()
        self._finish_success(tab, BuildPurpose.FINAL, 1)
        self.window._mark_source_edited(tab)
        preview_pdf = self._finish_success(tab, BuildPurpose.PREVIEW, 2)
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        root = tab.manager.root_file
        with (
            patch("app.gui.main_window.pdf_to_source", return_value=SyncPosition(root, 1)) as query,
            patch.object(self.window, "open_file") as open_file,
        ):
            self.window.sync_pdf_to_source(1, 10.0, 20.0)
        query.assert_called_once_with(
            preview_pdf, 1, 10.0, 20.0, self.window.toolchain, source_directory=root.parent,
        )
        open_file.assert_called_once_with(root, 1)
        self.assertTrue(self.window.sync_pdf_action.isEnabled())

    def test_reverse_sync_retains_current_final_navigation(self) -> None:
        tab = self._add_document()
        self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        final_pdf = self._finish_success(tab, BuildPurpose.FINAL, 2)
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        root = tab.manager.root_file
        with (
            patch("app.gui.main_window.pdf_to_source", return_value=SyncPosition(root, 1)) as query,
            patch.object(self.window, "open_file") as open_file,
        ):
            self.window.sync_pdf_to_source(1, 10.0, 20.0)
        self.assertEqual(query.call_args.args[0], final_pdf)
        open_file.assert_called_once_with(root, 1)

    def test_both_sync_directions_keep_displayed_project_after_switching_projects(self):
        first, second = self.directory / "first", self.directory / "second"
        first.mkdir()
        second.mkdir()
        source, other = first / "main.tex", second / "main.tex"
        source.write_text("First project\nTarget line\n", encoding="utf-8")
        other.write_text("Second project\n", encoding="utf-8")
        self.window.project_files.set_project_root(first)
        self.window.open_file(source)
        tab = self.window.current_tab()
        tab.manager = self.window.create_compile_manager(source)
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        for build, purpose in enumerate((BuildPurpose.PREVIEW, BuildPurpose.FINAL), 1):
            with self.subTest(purpose=purpose):
                pdf = self._finish_success(tab, purpose, build)
                self.window.open_recent_file(other)
                self.assertEqual(self.window.selected_project_scope, second)
                self.window.editor_tabs.setCurrentWidget(tab.editor)
                self.assertEqual(self.window.pdf_panel.current_pdf, pdf)
                self.assertIsNotNone(self.window._current_synctex_pdf())
                with (patch("app.gui.main_window.source_to_pdf",
                            return_value=SyncPosition(source, 1, page=1, x=20, y=30)) as query,
                      patch.object(self.window.pdf_panel, "jump_to_pdf_position") as jump,
                      patch.object(tab.manager, "compile_async") as compile_async):
                    self.window.sync_current_source_to_pdf()
                    self.assertTrue(_wait_until(lambda: jump.called), self.window.statusBar().currentMessage())
                    query.assert_called_once_with(source, 1, pdf, self.window.toolchain)
                    compile_async.assert_not_called()
                with (patch("app.gui.main_window.pdf_to_source", return_value=SyncPosition(source, 2)),
                      patch.object(self.window, "open_file") as open_file):
                    self.window.sync_pdf_to_source(1, 20, 30)
                    open_file.assert_called_once_with(source, 2)
                self.assertEqual(source.read_text(encoding="utf-8"), "First project\nTarget line\n")

    def test_reverse_sync_rejects_other_project_even_when_sidebar_selects_it(self):
        first, second = self.directory / "first", self.directory / "second"
        first.mkdir()
        second.mkdir()
        source, other = first / "main.tex", second / "main.tex"
        source.write_text("First project\n", encoding="utf-8")
        other.write_text("Second project\n", encoding="utf-8")
        self.window.project_files.set_project_root(first)
        self.window.open_file(source)
        tab = self.window.current_tab()
        tab.manager = self.window.create_compile_manager(source)
        self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        self.window.open_recent_file(other)
        self.window.editor_tabs.setCurrentWidget(tab.editor)
        with (patch("app.gui.main_window.pdf_to_source", return_value=SyncPosition(other, 1)),
              patch.object(self.window, "open_file") as open_file):
            self.window.sync_pdf_to_source(1, 20, 30)
            open_file.assert_not_called()
        self.assertIn("安全", self.window.statusBar().currentMessage())

    def test_forward_sync_uses_displayed_preview_without_compiling_or_moving_source(self):
        tab = self._add_document("first\nsecond\n")
        self._finish_success(tab, BuildPurpose.FINAL, 1)
        self.window._mark_source_edited(tab)
        pdf = self._finish_success(tab, BuildPurpose.PREVIEW, 2)
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        cursor = tab.editor.textCursor()
        cursor.setPosition(7)
        tab.editor.setTextCursor(cursor)
        original = tab.path.read_bytes()
        target = SyncPosition(tab.path, 2, page=1, x=30, y=40)
        with (patch("app.gui.main_window.source_to_pdf", return_value=target) as query,
              patch.object(self.window.pdf_panel, "jump_to_pdf_position") as jump,
              patch.object(self.window, "compile_current") as compile_current,
              patch.object(tab.manager, "compile_async") as compile_async):
            self.window.sync_pdf_action.trigger()
            self.assertTrue(_wait_until(lambda: jump.called))
            query.assert_called_once_with(tab.path, 2, pdf, self.window.toolchain)
            jump.assert_called_once_with(1, 30, 40)
            compile_current.assert_not_called()
            compile_async.assert_not_called()
        self.assertEqual(tab.editor.textCursor().position(), 7)
        self.assertEqual(tab.path.read_bytes(), original)
        self.assertEqual(self.window.pdf_state.record_for(tab.manager.root_file).freshness, PdfFreshness.DIRTY)

    def test_forward_sync_rejects_stale_busy_wrong_build_viewer_and_missing_pdf(self):
        tab = self._add_document()
        pdf = self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        root = tab.manager.root_file
        record = self.window.preview_state.record_for(root)
        cases = [(record, "freshness", state) for state in (
            PreviewFreshness.DIRTY, PreviewFreshness.COMPILING, PreviewFreshness.FAILED_STALE,
        )] + [
            (record, "source_revision", record.source_revision + 1),
            (record, "latest_build_id", 2),
            (record, "last_successful_pdf", root.parent / "other.pdf"),
            (self.window.pdf_panel, "current_pdf", root.parent / "other.pdf"),
            (self.window.pdf_panel, "current_logical_key", root.parent / "other.tex"),
            (self.window.pdf_panel, "_has_pages", False),
        ]
        for owner, name, value in cases:
            with (self.subTest(name=name, value=value), patch.object(owner, name, value),
                  patch("app.gui.main_window.source_to_pdf") as query):
                self.window._update_pdf_action_state()
                self.assertFalse(self.window.sync_pdf_action.isEnabled())
                self.window.sync_current_source_to_pdf()
                query.assert_not_called()
        shown = self.window.displayed_pdfs[root]
        for value in (replace(shown, build_id=None), replace(shown, revision=10),
                      replace(shown, root_file=root.parent / "other.tex")):
            with (patch.dict(self.window.displayed_pdfs, {root: value}),
                  patch("app.gui.main_window.source_to_pdf") as query):
                self.window.sync_current_source_to_pdf()
                query.assert_not_called()
        pdf.unlink()
        with patch("app.gui.main_window.source_to_pdf") as query:
            self.window.sync_current_source_to_pdf()
            query.assert_not_called()

    def test_forward_sync_rechecks_query_and_deferred_jump_identity(self):
        tab = self._add_document("first\nsecond\n")
        self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        root = tab.manager.root_file
        target = SyncPosition(root, 1, page=1, x=20, y=30)
        def start_worker(*_):
            self.window.compile_purposes[(root, 2)] = BuildPurpose.PREVIEW
            return target
        with (patch("app.gui.main_window.source_to_pdf", side_effect=start_worker),
              patch.object(self.window.pdf_panel, "jump_to_pdf_position") as jump):
            self.window.sync_current_source_to_pdf()
            QApplication.processEvents()
            jump.assert_not_called()
        self.window.compile_purposes.clear()
        with (patch("app.gui.main_window.source_to_pdf", return_value=target),
              patch.object(self.window.pdf_panel, "jump_to_pdf_position") as jump):
            self.window.sync_current_source_to_pdf()
            # Same revision, but a different build arrived before the layout callback.
            self._finish_success(tab, BuildPurpose.PREVIEW, 3)
            QApplication.processEvents()
            jump.assert_not_called()
            self.window.sync_current_source_to_pdf()
            cursor = tab.editor.textCursor()
            cursor.setPosition(7)
            tab.editor.setTextCursor(cursor)
            QApplication.processEvents()
            jump.assert_not_called()

    def test_forward_sync_retains_final_and_ignores_other_purpose_worker(self):
        tab = self._add_document()
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        root = tab.manager.root_file
        for build, purpose, other in ((1, BuildPurpose.PREVIEW, BuildPurpose.FINAL),
                                       (2, BuildPurpose.FINAL, BuildPurpose.PREVIEW)):
            pdf = self._finish_success(tab, purpose, build)
            with (patch.dict(self.window.compile_purposes, {(root, build + 20): other}),
                  patch("app.gui.main_window.source_to_pdf", return_value=SyncPosition(root, 1, page=1)) as query,
                  patch.object(self.window.pdf_panel, "jump_to_page") as jump):
                self.window.sync_current_source_to_pdf()
                self.assertTrue(_wait_until(lambda: jump.called))
                self.assertEqual(query.call_args.args[2], pdf)
                jump.assert_called_once_with(1)

    def test_forward_sync_missing_tool_data_or_invalid_coordinates_keep_position(self):
        from PySide6.QtWidgets import QMessageBox
        tab = self._add_document()
        self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        self.window.toolchain = replace(self.window.toolchain, synctex=None)
        with (patch.object(QMessageBox, "warning") as warning,
              patch("app.gui.main_window.source_to_pdf") as query):
            self.window.sync_current_source_to_pdf()
            warning.assert_called_once()
            query.assert_not_called()
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        for position in (None, SyncPosition(tab.path, 1), SyncPosition(tab.path, 1, page=0),
                         SyncPosition(tab.path, 1, page=999),
                         SyncPosition(tab.path, 1, page=1, x=float("nan"), y=0)):
            with (self.subTest(position=position), patch("app.gui.main_window.source_to_pdf", return_value=position),
                  patch.object(self.window.pdf_panel, "jump_to_pdf_position") as jump,
                  patch.object(self.window.pdf_panel, "jump_to_page") as page):
                self.window.sync_current_source_to_pdf()
                QApplication.processEvents()
                jump.assert_not_called()
                page.assert_not_called()

    def test_reverse_sync_rejects_stale_busy_and_mismatched_preview(self) -> None:
        tab = self._add_document()
        self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        root = tab.manager.root_file
        record = self.window.preview_state.record_for(root)
        cases = [
            (record, "freshness", freshness)
            for freshness in (
                PreviewFreshness.DIRTY, PreviewFreshness.COMPILING,
                PreviewFreshness.FAILED_STALE, PreviewFreshness.UNCOMPILED,
            )
        ] + [
            (record, "source_revision", record.source_revision + 1),
            (record, "latest_build_id", 2),
            (record, "last_successful_pdf", root.parent / "different.pdf"),
            (self.window.pdf_panel, "current_pdf", root.parent / "different.pdf"),
            (self.window.pdf_panel, "current_logical_key", root.parent / "different.tex"),
        ]
        for target, attribute, value in cases:
            with (
                self.subTest(attribute=attribute, value=value),
                patch.object(target, attribute, value),
                patch("app.gui.main_window.pdf_to_source") as query,
            ):
                self.window.sync_pdf_to_source(1, 10.0, 20.0)
                query.assert_not_called()
        displayed = self.window.displayed_pdfs[root]
        for changed in (
            replace(displayed, revision=displayed.revision + 1),
            replace(displayed, build_id=None),
            replace(displayed, root_file=root.parent / "different.tex"),
        ):
            with (
                self.subTest(displayed=changed),
                patch.dict(self.window.displayed_pdfs, {root: changed}),
                patch("app.gui.main_window.pdf_to_source") as query,
            ):
                self.window.sync_pdf_to_source(1, 10.0, 20.0)
                query.assert_not_called()

    def test_same_revision_rebuild_reloads_pdf_for_matching_synctex(self) -> None:
        tab = self._add_document()
        for purpose, first, second in ((BuildPurpose.PREVIEW, 1, 2), (BuildPurpose.FINAL, 3, 4)):
            with self.subTest(purpose=purpose):
                self._finish_success(tab, purpose, first)
                with patch.object(self.window.pdf_panel, "load_pdf") as reload_pdf:
                    pdf = self._finish_success(tab, purpose, second)
                reload_pdf.assert_called_once_with(pdf, logical_key=tab.manager.root_file)
                self.assertEqual(self.window.displayed_pdfs[tab.manager.root_file].build_id, second)

    def test_same_pdf_bytes_keep_view_but_update_displayed_build_identity(self):
        from app.core.pdf_identity import capture_pdf_identity
        from tests.test_pdf_panel import _write_zoom_pdf
        tab = self._add_document()
        actual = self.directory / "fixture.pdf"
        _write_zoom_pdf(actual)
        raw = actual.read_bytes()
        first = self._result(tab, BuildPurpose.PREVIEW, 1, pdf_bytes=raw)
        first = replace(first, pdf_identity=capture_pdf_identity(first.pdf_file, self.directory))
        self._start(tab, BuildPurpose.PREVIEW, 1)
        self._finish(first)
        self.assertIsNotNone(self.window.pdf_panel._loaded_identity)
        second = self._result(tab, BuildPurpose.PREVIEW, 2, pdf_bytes=raw)
        second = replace(second, pdf_identity=capture_pdf_identity(second.pdf_file, self.directory))
        with patch.object(self.window.pdf_panel._document, "load", wraps=self.window.pdf_panel._document.load) as load:
            self._start(tab, BuildPurpose.PREVIEW, 2)
            self._finish(second)
            load.assert_not_called()
        self.assertTrue(self.window.pdf_panel.last_load_reused)
        self.assertEqual(self.window.displayed_pdfs[tab.manager.root_file].build_id, 2)
        self.assertEqual(self.window.pdf_panel.current_pdf, second.pdf_file)

    def test_preview_reverse_sync_refuses_missing_tool_data_or_unsafe_target(self) -> None:
        tab = self._add_document()
        pdf = self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        self.window.toolchain = replace(self.window.toolchain, synctex=None)
        with patch("app.gui.main_window.pdf_to_source") as query:
            self.window.sync_pdf_to_source(1, 10, 20)
        query.assert_not_called()
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        for position in (None, SyncPosition(self.directory.parent / "outside.tex", 1)):
            with (
                self.subTest(position=position),
                patch("app.gui.main_window.pdf_to_source", return_value=position),
                patch.object(self.window, "open_file") as open_file,
            ):
                self.window.sync_pdf_to_source(1, 10, 20)
                open_file.assert_not_called()
        pdf.unlink()
        with patch("app.gui.main_window.pdf_to_source") as query:
            self.window.sync_pdf_to_source(1, 10, 20)
        query.assert_not_called()

    def test_preview_reverse_sync_opens_original_child_and_preserves_root(self) -> None:
        child = self.directory / "chapters" / "body.tex"
        child.parent.mkdir()
        child.write_text("% !TEX root = ../main.tex\nFirst line.\nTarget line.\n", encoding="utf-8")
        tab = self._add_document("\\documentclass{article}\n\\input{chapters/body}\n")
        pdf = self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        root = tab.manager.root_file
        with patch("app.gui.main_window.pdf_to_source", return_value=SyncPosition(child.resolve(), 3)):
            self.window.sync_pdf_to_source(1, 10, 20)
        current = self.window.current_tab()
        self.assertEqual(current.path, child.resolve())
        self.assertEqual(current.editor.textCursor().blockNumber() + 1, 3)
        self.assertEqual(self.window._compile_root_for_tab(current), root)
        self.assertEqual(self.window.pdf_panel.current_pdf, pdf)
        self.assertEqual(current.editor._sync_selection.cursor.blockNumber() + 1, 3)
        self.assertFalse(current.editor.textCursor().hasSelection())

    def test_reverse_sync_only_flashes_successfully_opened_target(self):
        tab = self._add_document("first\ntarget\n")
        self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        child = self.directory / "child.tex"
        child.write_text("target", encoding="utf-8")
        with (patch("app.gui.main_window.pdf_to_source", return_value=SyncPosition(child, 1)),
              patch.object(self.window, "open_file"),
              patch.object(tab.editor, "flash_sync_target") as flash):
            self.window.sync_pdf_to_source(1, 10, 20)
            flash.assert_not_called()
        self.assertIsNone(tab.editor._sync_selection)
        self.window.source_preview_area.setMaximumWidth(640)
        self.window.show()
        QApplication.processEvents()
        self.window.source_preview_area.select_pdf(True)
        QApplication.processEvents()
        self.assertFalse(tab.editor.isVisible())
        with patch("app.gui.main_window.pdf_to_source", return_value=SyncPosition(tab.path, 2)):
            self.window.sync_pdf_to_source(1, 10, 20)
        self.assertTrue(tab.editor.isVisible())
        self.assertEqual(tab.editor._sync_selection.cursor.blockNumber() + 1, 2)
        self.assertEqual(tab.path.read_text(encoding="utf-8"), "first\ntarget\n")

    def test_foreign_active_tab_cannot_reverse_sync_from_cached_preview(self) -> None:
        tab = self._add_document()
        preview = self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        other = self.directory / "other.tex"
        other.write_text("Other document", encoding="utf-8")
        self.window.open_file(other)
        self.window.pdf_panel.current_pdf = preview
        self.window.pdf_panel.current_logical_key = tab.manager.root_file
        with (patch("app.gui.main_window.pdf_to_source") as query,
              patch("app.gui.main_window.source_to_pdf") as forward):
            self.window.sync_pdf_to_source(1, 10, 20)
            self.window.sync_current_source_to_pdf()
        query.assert_not_called()
        forward.assert_not_called()

    def test_reverse_sync_guards_worker_start_before_queued_gui_signal(self) -> None:
        tab = self._add_document()
        self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        root = tab.manager.root_file
        self.window.toolchain = replace(self.window.toolchain, synctex="synctex")
        key = (root, 2)
        # FINAL writes a separate output; it does not invalidate a current preview.
        for purpose, allowed in ((BuildPurpose.FINAL, True), (BuildPurpose.PREVIEW, False)):
            with (
                self.subTest(purpose=purpose),
                patch.dict(self.window.compile_purposes, {key: purpose}),
                patch("app.gui.main_window.pdf_to_source", return_value=None) as query,
            ):
                self.window.sync_pdf_to_source(1, 10, 20)
                self.assertEqual(query.called, allowed)

        def start_during_query(*args, **kwargs):
            self.window.compile_purposes[key] = BuildPurpose.PREVIEW
            return SyncPosition(root, 1)

        with (
            patch("app.gui.main_window.pdf_to_source", side_effect=start_during_query),
            patch.object(self.window, "open_file") as open_file,
        ):
            self.window.sync_pdf_to_source(1, 10, 20)
        open_file.assert_not_called()
        self.window.compile_purposes.pop(key)

    def test_real_preview_double_click_maps_original_child(self) -> None:
        if not self.window.toolchain.pdflatex or not self.window.toolchain.synctex:
            self.skipTest("Real preview SyncTeX requires local pdfLaTeX and synctex")
        panel = self.window.pdf_panel
        if panel._view is None:
            self.skipTest("QtPdf is unavailable")
        child = self.directory / "chapters" / "body.tex"
        child.parent.mkdir()
        child_text = (
            "% !TEX root = ../main.tex\n"
            "\\noindent Original child target for preview reverse SyncTeX.\\par\n"
        )
        child.write_text(child_text, encoding="utf-8")
        picture = QImage(2400, 1600, QImage.Format.Format_RGB32)
        picture.fill(Qt.GlobalColor.blue)
        self.assertTrue(picture.save(str(self.directory / "figure.png")))
        source_text = (
            "\\documentclass{article}\n\\usepackage{graphicx}\n\\begin{document}\n"
            "Root page with a proxy image.\\par\n"
            "\\includegraphics[width=4cm]{figure.png}\n"
            "\\newpage\n\\input{chapters/body}\n\\end{document}\n"
        )
        self.window.current_engine = LaTeXEngine.PDFLATEX
        tab = self._add_document(source_text)
        self.window.show()
        manager = tab.manager
        assert manager is not None
        with (
            patch.object(self.window, "run_project_check", return_value=[]),
            patch.object(self.window, "update_word_count"),
            patch.object(self.window, "_create_history_snapshot"),
        ):
            result = manager.compile_now(BuildPurpose.PREVIEW, timeout_seconds=30)
            self.assertIsNotNone(result)
            assert result is not None
            self.assertTrue(result.ok, result.stdout + result.stderr)
            self.assertEqual(result.preview_fidelity, "proxy")
            self.assertTrue(_wait_until(lambda: panel._document.pageCount() == 2))
            QTest.qWait(150)
            self.assertEqual(panel.current_pdf, result.pdf_file)
            self.assertTrue(result.pdf_file.with_suffix(".synctex.gz").is_file())
            self.assertFalse(manager.pdf_file.exists())
            target = source_to_pdf(child.resolve(), 2, result.pdf_file, self.window.toolchain)
            self.assertIsNotNone(target)
            assert target is not None
            self.assertEqual(target.page, 2)
            assert target.x is not None and target.y is not None
            for zoom in (0.9, 1.25):
                with self.subTest(zoom=zoom):
                    self.window.open_file(child.resolve(), 2)
                    current = self.window.current_tab()
                    self.assertIsNone(current.manager, "opening a child must not authorize a build")
                    cursor_position = current.editor.textCursor().position()
                    panel._view.setZoomMode(panel._view.ZoomMode.Custom)
                    panel._view.setZoomFactor(zoom)
                    panel.jump_to_page(1)
                    with (patch.object(panel, "jump_to_pdf_position", wraps=panel.jump_to_pdf_position) as forward_jump,
                          patch.object(manager, "compile_async") as extra_compile):
                        self.window.sync_pdf_action.trigger()
                        self.assertTrue(_wait_until(lambda: forward_jump.called),
                            f"{self.window.statusBar().currentMessage()}; enabled={self.window.sync_pdf_action.isEnabled()}; "
                            f"manager={current.manager}; binding={self.window._current_synctex_pdf()}")
                        self.assertEqual(forward_jump.call_args.args[0], 2)
                        self.assertEqual(panel.current_page(), 2)
                        extra_compile.assert_not_called()
                    self.assertEqual(current.editor.textCursor().position(), cursor_position)
                    self.assertIsNone(current.manager)
                    self.window.open_file(manager.root_file, 1)
                    panel._view.setZoomMode(panel._view.ZoomMode.Custom)
                    panel._view.setZoomFactor(zoom)
                    panel.jump_to_pdf_position(2, target.x, target.y)
                    QApplication.processEvents()
                    geometry = panel._page_geometry(1)
                    assert geometry is not None
                    left, top, _width, _height, scale = geometry
                    point = QPoint(
                        round(left + (target.x + 2) * scale - panel._view.horizontalScrollBar().value()),
                        round(top + (target.y - 2) * scale - panel._view.verticalScrollBar().value()),
                    )
                    self.assertTrue(panel._view.viewport().rect().contains(point))
                    QTest.mouseDClick(panel._view.viewport(), Qt.MouseButton.LeftButton, pos=point)
                    current = self.window.current_tab()
                    self.assertEqual(current.path, child.resolve())
                    self.assertEqual(current.editor.textCursor().blockNumber() + 1, 2)
                    self.assertEqual(current.editor._sync_selection.cursor.blockNumber() + 1, 2)
                    self.assertEqual(self.window._compile_root_for_tab(current), manager.root_file)
                    self.assertEqual(panel.current_pdf, result.pdf_file)
                    self.assertEqual(len(self.window.tabs), 2)
            # Constrain the writing pane as dock panels do; the main window has
            # its own larger supported minimum size.
            self.window.source_preview_area.setMaximumWidth(640)
            QApplication.processEvents()
            self.window.source_preview_area.select_pdf(False)
            QApplication.processEvents()
            self.assertTrue(self.window.source_preview_area._compact)
            self.assertTrue(self.window.pdf_panel_wrapper.isHidden())
            self.assertFalse(panel.isVisible())
            with patch.object(panel, "jump_to_pdf_position", wraps=panel.jump_to_pdf_position) as compact_jump:
                self.window.sync_pdf_action.trigger()
                self.assertTrue(_wait_until(lambda: compact_jump.called))
            self.assertTrue(panel.isVisible())
            self.assertEqual(panel.current_page(), 2)
            self.assertFalse(manager.pdf_file.exists(), "navigation must not request a FINAL build")
        self.assertEqual(child.read_text(encoding="utf-8"), child_text)
        self.assertEqual(tab.path.read_text(encoding="utf-8"), source_text)

    def test_preview_only_export_waits_for_destination_before_updating(self) -> None:
        tab = self._add_document()
        manager = tab.manager
        assert manager is not None
        self._finish_success(tab, BuildPurpose.PREVIEW, 1)
        target = self.directory / "submission.pdf"

        with patch.object(manager, "compile_async") as compile_async, patch.object(
            self.window.pdf_export, "choose_destination", return_value=False,
        ) as choose:
            self.assertFalse(self.window.export_pdf())

        choose.assert_called_once_with(manager.root_file)
        compile_async.assert_not_called()
        self.assertFalse(target.exists())
        self.assertIsNone(self.window.pdf_export.pending_for(manager.root_file))

    def test_idle_build_uses_preview_but_explicit_compile_defaults_to_final(self) -> None:
        tab = self._add_document()
        manager = tab.manager
        assert manager is not None
        self.assertTrue(self.window.preferences.fast_preview)
        self.window.toolchain = LaTeXToolchain(
            latexmk="/fake/latexmk",
            pdflatex="/fake/pdflatex",
        )
        self.window.compile_authorized_roots.add(manager.root_file)
        self.window.auto_compile_action.setChecked(True)

        with (
            patch.object(manager, "compile_async") as compile_async,
        ):
            self.window.documents.compile_after_idle(tab)
            self.assertTrue(_wait_until(lambda: compile_async.called))
            compile_async.assert_called_once_with(BuildPurpose.PREVIEW)

            self.window.auto_compile_action.setChecked(False)
            compile_async.reset_mock()
            with patch.object(manager, "cancel_pending") as cancel_pending:
                self.window.compile_current(immediate=True)
                self.assertTrue(_wait_until(lambda: compile_async.called))
                cancel_pending.assert_called_once_with()
                compile_async.assert_called_once_with(BuildPurpose.FINAL)

            compile_async.reset_mock()
            with patch.object(manager, "cancel_pending") as cancel_pending:
                self.window.compile.compile_current(immediate=True)
                self.assertTrue(_wait_until(lambda: compile_async.called))
                cancel_pending.assert_called_once_with()
                compile_async.assert_called_once_with(BuildPurpose.FINAL)

    def test_external_image_change_dirties_both_states_and_queues_preview(self) -> None:
        tab = self._add_document()
        manager = tab.manager
        assert manager is not None
        root = manager.root_file
        image = (self.directory / "figures" / "plot.png").resolve()
        image.parent.mkdir()
        image.write_bytes(b"image")
        canonical_pdf = manager.pdf_file_for(BuildPurpose.FINAL)
        preview_pdf = manager.pdf_file_for(BuildPurpose.PREVIEW)
        canonical_pdf.parent.mkdir(parents=True, exist_ok=True)
        preview_pdf.parent.mkdir(parents=True, exist_ok=True)
        canonical_pdf.write_bytes(b"%PDF-1.4 canonical")
        preview_pdf.write_bytes(b"%PDF-1.4 preview")
        self.window.pdf_state.begin_build(root, 1)
        self.window.pdf_state.finish_build(
            root,
            1,
            CompileOutcome.SUCCESS,
            pdf_file=canonical_pdf,
        )
        self.window.preview_state.begin_build(root, 1)
        self.window.preview_state.finish_build(
            root,
            1,
            success=True,
            pdf_file=preview_pdf,
            fidelity="proxy",
        )
        self.window.compile.register_preview_assets(root, (image,))
        self.assertTrue(_wait_until(lambda: not self.window.dependencies.is_busy))
        self.window.auto_compile_action.setChecked(True)
        self.window.compile_authorized_roots.add(root)

        with patch.object(manager, "schedule_compile") as schedule_compile:
            image.write_bytes(b"changed-image")
            self.window.reload_external_change(str(image))
            self.assertTrue(_wait_until(lambda: not self.window.dependencies.is_busy))

        canonical = self.window.pdf_state.record_for(root)
        preview = self.window.preview_state.record_for(root)
        self.assertEqual(canonical.freshness, PdfFreshness.DIRTY)
        self.assertEqual(preview.freshness, PreviewFreshness.DIRTY)
        self.assertEqual(canonical.source_revision, 1)
        self.assertEqual(preview.source_revision, 1)
        schedule_compile.assert_called_once_with("输入依赖修改", BuildPurpose.PREVIEW)

        image.unlink()
        self.window.compile.register_preview_assets(root, ())
        self.assertIn(image, self.window.preview_asset_roots)
        image.write_bytes(b"restored-image")
        with patch.object(manager, "schedule_compile") as recreated_compile:
            self.window.reload_external_change(str(image))
            self.assertTrue(_wait_until(lambda: not self.window.dependencies.is_busy))
        recreated_compile.assert_called_once_with("输入依赖修改", BuildPurpose.PREVIEW)

    def test_clean_cache_removes_both_artifact_trees_and_clears_states(self) -> None:
        tab = self._add_document()
        manager = tab.manager
        assert manager is not None
        root = manager.root_file
        canonical_pdf = manager.pdf_file_for(BuildPurpose.FINAL)
        preview_pdf = manager.pdf_file_for(BuildPurpose.PREVIEW)
        canonical_pdf.parent.mkdir(parents=True, exist_ok=True)
        preview_pdf.parent.mkdir(parents=True, exist_ok=True)
        canonical_pdf.write_bytes(b"%PDF-1.4 canonical")
        preview_pdf.write_bytes(b"%PDF-1.4 preview")
        assets = preview_root_dir_for(root) / "assets"
        assets.mkdir(parents=True, exist_ok=True)
        (assets / "plot.png").write_bytes(b"proxy")
        self.window.pdf_state.begin_build(root, 1)
        self.window.pdf_state.finish_build(
            root,
            1,
            CompileOutcome.SUCCESS,
            pdf_file=canonical_pdf,
        )
        self.window.preview_state.begin_build(root, 1)
        self.window.preview_state.finish_build(
            root,
            1,
            success=True,
            pdf_file=preview_pdf,
            fidelity="proxy",
        )
        self.window._sync_pdf_panel_to_active_root()

        self.assertTrue(self.window.clean_build_cache())

        self.assertFalse(manager.output_dir.exists())
        self.assertFalse(preview_root_dir_for(root).exists())
        canonical = self.window.pdf_state.record_for(root)
        preview = self.window.preview_state.record_for(root)
        self.assertEqual(canonical.freshness, PdfFreshness.UNCOMPILED)
        self.assertEqual(preview.freshness, PreviewFreshness.UNCOMPILED)
        self.assertFalse(canonical.has_valid_pdf)
        self.assertFalse(preview.has_valid_pdf)
        self.assertNotIn(root, self.window.displayed_pdfs)
        self.assertIsNone(self.window.pdf_panel.current_pdf)
        self.assertFalse(self.window.export_pdf_action.isEnabled())
