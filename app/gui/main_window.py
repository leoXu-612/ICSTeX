from __future__ import annotations

from dataclasses import replace
import math
from pathlib import Path
import subprocess
import sys
from PySide6.QtCore import QModelIndex, QTimer, QUrl, Qt
from PySide6.QtGui import QCloseEvent, QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QInputDialog,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QWidget,
)

from app import __app_name__
from app.core.compiler import BuildPurpose, CompileManager, CompileOutcome, CompileResult
from app.core.logging_config import configure_logging
from app.core.diagnostics import Diagnostic
from app.core.environment_doctor import FeedbackMetadata, build_environment_report, build_feedback_bundle
from app.core.file_watcher import ExternalFileWatcher
from app.core.latex_insertions import (
    export_template,
    import_custom_template,
    save_custom_template,
    template_for_key,
)
from app.core.latex_tools import LaTeXEngine, LaTeXToolchain, detect_toolchain
from app.core.log_parser import LaTeXError
from app.core.paths import (
    find_root_tex,
    normalize_path,
    resolve_root_tex,
)
from app.core.pdf_state import (
    FRESHNESS_LABELS,
    FRESHNESS_SEVERITY,
    PdfBuildRecord,
    PdfFreshness,
    PdfStateStore,
)
from app.core.preview_state import (
    FRESHNESS_LABELS as PREVIEW_FRESHNESS_LABELS,
    FRESHNESS_SEVERITY as PREVIEW_FRESHNESS_SEVERITY,
    PreviewFreshness,
    PreviewStateStore,
)
from app.core.synctex import SyncPosition, pdf_to_source, safe_source_position, source_to_pdf
from app.core.settings import AppPreferences, AppSettings
from app.core.text_encoding import DecodedLatexText, LatexTextDecodeError, decode_latex_bytes
from app.gui.assets import app_cover_path
from app.gui.environment_doctor_dialog import EnvironmentDoctorDialog, FeedbackContext
from app.gui import bib_helpers
from app.gui import macos_accessibility
from app.gui import editor_view_state as view_state
from app.gui.compile_controller import CompileController
from app.gui.document_lifecycle import DocumentLifecycle
from app.gui.editor_tab_manager import EditorTabManager
from app.gui.insertion_actions import InsertionActions
from app.gui.preferences_controller import PreferencesController
from app.gui.pdf_export_controller import PdfExportController
from app.gui.project_file_controller import ProjectFileController
from app.gui.project_panel_controller import ProjectPanelController
from app.gui.dependency_controller import DependencyController
from app.gui.submission_check_controller import SubmissionCheckController
from app.gui.citation_health_controller import CitationHealthController
from app.gui.material_usage_controller import MaterialUsageController
from app.gui.latex_editor import LaTeXEditor
from app.gui.log_bridge import QtLogBridge
from app.gui.main_window_layout import build_ui
from app.gui.main_window_signals import connect_signals
from app.gui.main_window_support import (
    CompileSignals,
    DisplayedPdf,
    EditorTab,
    EditorViewState,
    SAMPLE_DOCUMENT,
    set_dynamic_property,
)
from app.gui.project_panels import ProjectWizardDialog
from app.gui.theme import apply_theme
from app.gui.user_guide import UserGuideDialog
from app.gui.word_count_controller import WordCountController
from app.gui.workspace_controller import WorkspaceController


_SOURCE_ENCODING_CHOICES = (
    ("简体中文（GB18030）", "gb18030"),
    ("Windows 西文（CP1252）", "cp1252"),
    ("Latin-1（ISO-8859-1）", "iso-8859-1"),
    ("繁体中文（Big5）", "big5"),
    ("日文（Shift_JIS）", "shift_jis"),
    ("Mac Roman", "mac_roman"),
)


def _register_app_window(window: "MainWindow") -> None:
    app = QApplication.instance()
    if app is None:
        return
    windows = getattr(app, "_icstex_windows", None)
    if not isinstance(windows, list):
        windows = []
        app._icstex_windows = windows  # type: ignore[attr-defined]
    if window not in windows:
        windows.append(window)


def _unregister_app_window(window: "MainWindow") -> None:
    app = QApplication.instance()
    windows = getattr(app, "_icstex_windows", None) if app is not None else None
    if isinstance(windows, list) and window in windows:
        windows.remove(window)


class MainWindow(QMainWindow):
    def __init__(self, settings_store: AppSettings | None = None) -> None:
        super().__init__()
        # Accepted close already retires this window's controllers; release its
        # Qt children too. Ignored close events keep the live window and drafts.
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        macos_accessibility.install_selected_children_guard()
        self.setWindowTitle(__app_name__)
        cover_path = app_cover_path()
        if cover_path.exists():
            self.setWindowIcon(QIcon(str(cover_path)))
        self.resize(1440, 900)
        self.setMinimumSize(1080, 720)
        self.app_settings = settings_store or AppSettings()
        self.preferences = self.app_settings.load_preferences()
        self.toolchain: LaTeXToolchain = detect_toolchain()
        self.current_engine = self.preferences.default_engine
        self.signals = CompileSignals()
        self.tabs: dict[int, EditorTab] = {}
        self.pdf_state = PdfStateStore()
        self.preview_state = PreviewStateStore()
        self.displayed_pdfs: dict[Path, DisplayedPdf] = {}
        self.preview_asset_roots: dict[Path, set[Path]] = {}
        self.preview_root_assets: dict[Path, set[Path]] = {}
        self.compile_managers: dict[Path, CompileManager] = {}
        self.compile_authorized_roots: set[Path] = set()
        self.selected_project_scope: Path | None = None
        self.compile_build_owners: dict[tuple[Path, int], CompileManager] = {}
        self.compile_active_builds: dict[
            Path, tuple[CompileManager, int, BuildPurpose]
        ] = {}
        self.compile_purposes: dict[tuple[Path, int], BuildPurpose] = {}
        self.compile_start_times: dict[Path, float] = {}
        self.compile_start_purposes: dict[Path, BuildPurpose] = {}
        self.file_watcher = ExternalFileWatcher(lambda path: self.signals.external_changed.emit(str(path)))
        self.local_save_contents: dict[Path, str] = {}
        self.save_debounce_ms = self.preferences.save_debounce_ms
        self.compile_debounce_ms = self.preferences.compile_debounce_ms
        self.compile_started_at: float | None = None
        self.documents = DocumentLifecycle(self)
        self.tab_manager = EditorTabManager(self)
        self.compile = CompileController(self)
        self.pdf_export = PdfExportController(self)
        self.insertions = InsertionActions(self)
        self.project_panels = ProjectPanelController(self)
        self.preferences_controller = PreferencesController(self)
        self.project_files = ProjectFileController(self)
        self.word_counts = WordCountController(self)
        self.dependencies = DependencyController(self)

        self._build_ui()
        from app.gui.structure_view import StructureController
        self.structure = StructureController(self)
        self.readiness = SubmissionCheckController(self)
        self.citations = CitationHealthController(self)
        self.materials = MaterialUsageController(self)
        self.workspace = WorkspaceController(self)
        self.project_files.install_drop_targets()
        app = QApplication.instance()
        if app is not None and hasattr(app, "ui_scale_manager"):
            app.ui_scale_manager.register_window(self)
        saved_window_state = self.app_settings.settings.value("window/block_console_state")
        if saved_window_state:
            self.restoreState(saved_window_state)
        else:
            # First-use writing layout; saved dock visibility remains the user's choice.
            self.toolbox_dock.show()
        # Restore legacy toolbar records while the command bar is still docked.
        # Restoring after it becomes a ribbon corner leaves QMainWindow owning
        # its geometry too, so a later layout pass covers the task tabs/page.
        from app.gui.text_formatting import TextFormattingController
        self.formatting = TextFormattingController(self)
        from app.gui.responsive.block_panels import BlockPanelController
        self.block_panels = BlockPanelController(self)
        from app.gui.responsive.source_panels import SourcePanelController
        self.source_panels = SourcePanelController(self)
        self._connect_signals()
        self._update_pdf_action_state()
        self.update_document_view_state()
        self.update_welcome_page()
        self._show_toolchain_status()
        self._apply_saved_ui_scale()

    def _apply_saved_ui_scale(self) -> None:
        from app.gui.theme.ui_scale_manager import UiScaleManager

        app = QApplication.instance()
        if app is None:
            return
        if not hasattr(app, "ui_scale_manager"):
            app.ui_scale_manager = UiScaleManager(app)
        app.ui_scale_manager.register_window(self)
        app.ui_scale_manager.apply_scale(self.preferences.ui_scale)
        self._sync_ui_scale_actions()

    def set_ui_scale(self, scale: float) -> None:
        from app.gui.theme.ui_scale_manager import UiScaleManager

        app = QApplication.instance()
        if app is None:
            return
        if not hasattr(app, "ui_scale_manager"):
            app.ui_scale_manager = UiScaleManager(app)
        app.ui_scale_manager.apply_scale(scale)
        self.preferences = replace(self.preferences, ui_scale=app.ui_scale_manager.scale)
        self.app_settings.save_preferences(self.preferences)
        self._sync_ui_scale_actions()

    def _sync_ui_scale_actions(self) -> None:
        actions = getattr(self, "ui_scale_actions", {})
        for scale, action in actions.items():
            action.setChecked(abs(scale - self.preferences.ui_scale) < 0.001)

    def _build_ui(self) -> None:
        build_ui(self)

    def _connect_signals(self) -> None:
        connect_signals(self)

    def set_toolbox_visible(self, visible: bool) -> None:
        self.preferences_controller.set_toolbox_visible(visible)

    def sync_toolbox_action(self, visible: bool) -> None:
        self.preferences_controller.sync_toolbox_action(visible)

    def sync_auto_compile_action(self, enabled: bool) -> None:
        self.preferences_controller.sync_auto_compile_action(enabled)

    def sync_auto_compile_toggle(self, enabled: bool) -> None:
        self.preferences_controller.sync_auto_compile_toggle(enabled)

    def new_document(self) -> None:
        editor = self._make_editor(SAMPLE_DOCUMENT)
        self._add_tab(EditorTab(editor=editor), "未命名.tex")

    def new_project(self) -> None:
        dialog = ProjectWizardDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        project = dialog.created_project
        if project is None:
            return
        target = self.spawn_window() if dialog.open_new_window.isChecked() else self
        if getattr(target, "block_session", None) and target.block_mode_action.isChecked():
            from app.gui.block_mode import _set_block_mode
            _set_block_mode(target, False)
        target.compile.set_engine(dialog.selected_engine(), compile_after=False)
        target.project_files.set_project_root(project.root_dir, remember=True)
        target.open_file(project.tex_file)
        target.sidebar_tabs.setCurrentIndex(0)
        target.statusBar().showMessage(f"已创建项目：{project.root_dir.name}；尚未编译。", 5000)

    def new_document_from_template(self, key: str) -> None:
        template = template_for_key(key)
        editor = self._make_editor(template.text)
        self._add_tab(EditorTab(editor=editor), template.filename)
        self.statusBar().showMessage(f"已创建模板：{template.title}", 4000)

    def save_current_as_template(self) -> None:
        tab = self.current_tab()
        if tab is None:
            QMessageBox.information(self, "保存模板", "请先打开或新建一个文档。")
            return
        default_title = tab.path.stem if tab.path else "My Template"
        title, ok = QInputDialog.getText(self, "保存当前为模板", "模板名称：", text=default_title)
        if not ok:
            return
        try:
            template = save_custom_template(title, tab.editor.toPlainText())
        except OSError as exc:
            QMessageBox.warning(self, "保存模板失败", str(exc))
            return
        self.templates_panel.refresh_templates()
        self.statusBar().showMessage(f"已保存个人模板：{template.title}", 5000)

    def import_template_dialog(self) -> None:
        file_name, _ = QFileDialog.getOpenFileName(self, "导入 .tex 模板", str(Path.home()), "LaTeX 模板 (*.tex)")
        if not file_name:
            return
        try:
            template = import_custom_template(Path(file_name).expanduser())
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "导入模板失败", str(exc))
            return
        self.templates_panel.refresh_templates()
        self.statusBar().showMessage(f"已导入个人模板：{template.title}", 5000)

    def export_template_dialog(self, key: str) -> None:
        try:
            template = template_for_key(key)
        except ValueError as exc:
            QMessageBox.warning(self, "导出模板失败", str(exc))
            return
        file_name, _ = QFileDialog.getSaveFileName(
            self,
            "导出模板",
            str(Path.home() / template.filename),
            "LaTeX 模板 (*.tex)",
        )
        if not file_name:
            return
        try:
            target = export_template(key, Path(file_name).expanduser())
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "导出模板失败", str(exc))
            return
        self.statusBar().showMessage(f"已导出模板：{target}", 5000)

    def add_reference(self) -> None:
        self.insertions.add_reference()

    def import_reference(self) -> None:
        self.insertions.import_reference()

    def insert_citation(self, key: str) -> None:
        self.insertions.insert_citation(key)

    def insert_reference(self, label: str, command: str) -> None:
        self.insertions.insert_reference(label, command)

    def jump_to_outline(self, line: int) -> None:
        self.project_panels.jump_to_outline(line)

    def run_project_search(self, query: str, case_sensitive: bool, whole_word: bool) -> None:
        self.project_panels.run_project_search(query, case_sensitive, whole_word)

    def jump_to_project_search_result(self, path: str, line: int, column: int) -> None:
        self.project_panels.jump_to_project_search_result(path, line, column)

    def insert_existing_image(self, relative_path: str) -> None:
        self.insertions.insert_existing_image(relative_path)

    def insert_dropped_images(self, image_paths: list[str]) -> None:
        self.insertions.insert_dropped_images(image_paths)

    def restore_history_snapshot(self, snapshot_path: str) -> None:
        self.insertions.restore_history_snapshot(snapshot_path)

    def insert_figure(self) -> None:
        self.insertions.insert_figure()

    def insert_side_by_side_figures(self) -> None:
        self.insertions.insert_side_by_side_figures()

    def insert_table(self) -> None:
        self.insertions.insert_table()

    def insert_hyperlink(self) -> None:
        self.insertions.insert_hyperlink()

    def insert_equation(self) -> None:
        self.insertions.insert_equation()

    def open_formula_composer(self) -> None:
        self.insertions.open_formula_composer()

    def show_import_perf_dialog(self) -> None:
        from app.gui.import_perf_dialog import ImportPerfDialog

        ImportPerfDialog(self).exec()

    def show_block_project_dialog(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        from app.core.blocks.project_io import load_block_project
        from app.gui.blocks.project_dialog import BlockProjectDialog

        directory = QFileDialog.getExistingDirectory(self, "选择 Block 项目目录")
        if not directory:
            return
        project = load_block_project(directory)
        BlockProjectDialog(
            project["registry"],
            layout=project["layout"],
            document_theme=project["document_theme"],
            project_dir=project["project_dir"],
        ).exec()

    def insert_list(self) -> None:
        self.insertions.insert_list()

    def insert_section(self) -> None:
        self.insertions.insert_section()

    def insert_cases(self) -> None:
        self.insertions.insert_cases()

    def insert_quote(self) -> None:
        self.insertions.insert_quote()

    def open_file_dialog(self) -> None:
        file_name, _ = QFileDialog.getOpenFileName(self, "打开 LaTeX 文件", str(Path.home()), "LaTeX 文件 (*.tex);;所有文件 (*)")
        if file_name:
            self.selected_project_scope = None
            self.open_file(Path(file_name))

    def open_folder_dialog(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "打开项目文件夹", str(Path.home()))
        if not folder:
            return
        root = self.project_files.set_project_root(Path(folder), remember=True)
        candidate = find_root_tex(root)
        if candidate:
            self.open_file(candidate)
        else:
            self.statusBar().showMessage(f"已打开文件夹：{root.name}。未自动找到 root .tex。", 5000)

    def open_tree_item(self, index: QModelIndex) -> None:
        self.project_files.open_tree_item(index)

    def show_file_tree_context_menu(self, position) -> None:  # type: ignore[no-untyped-def]
        self.project_files.show_context_menu(position)

    def open_dropped_tex_files(self, paths: list[str]) -> None:
        self.project_files.open_dropped_tex_files(paths)

    def open_file(self, path: Path, line: int | None = None) -> None:
        path = path.expanduser().resolve()
        for tab_id, tab in self.tabs.items():
            if tab.path == path:
                self.editor_tabs.setCurrentIndex(self._index_for_tab_id(tab_id))
                # Reopening the active tab emits no currentChanged signal.
                self.project_files.activate_tab_scope(tab)
                if line:
                    self._jump_to_line(tab.editor, line)
                return

        try:
            data = path.read_bytes()
        except OSError as exc:
            QMessageBox.warning(self, "打开失败", str(exc))
            return
        decoded = self._decode_source_for_open(path, data)
        if decoded is None:
            return

        editor = self._make_editor(decoded.text)
        tab = EditorTab(editor=editor, path=path, encoding=decoded.encoding)
        self._add_tab(tab, path.name)
        self._watch_file(path)
        self.project_files.ensure_project_root_for_file(path)
        self.dependencies.refresh_memberships()
        self.dependencies.remember_disk(path, data)
        self._remember_recent_file(path)
        if line:
            self._jump_to_line(editor, line)
        self.statusBar().showMessage("文件已打开。首次编译需由你显式触发。", 5000)

    def _decode_source_for_open(self, path: Path, data: bytes) -> DecodedLatexText | None:
        try:
            return decode_latex_bytes(data)
        except LatexTextDecodeError as exc:
            labels = [label for label, _encoding in _SOURCE_ENCODING_CHOICES]
            selected, accepted = QInputDialog.getItem(
                self,
                "选择文件编码",
                (
                    f"“{path.name}”无法按 {exc.encoding} 解码。\n"
                    "ICSTeX 不会用替换字符强行打开，以免保存后损坏原文件。\n"
                    "请选择原文件的编码："
                ),
                labels,
                0,
                False,
            )
            if not accepted:
                self.statusBar().showMessage(f"已取消打开：{path.name}", 4000)
                return None
            chosen_encoding = dict(_SOURCE_ENCODING_CHOICES)[selected]
            try:
                return decode_latex_bytes(data, encoding=chosen_encoding)
            except LatexTextDecodeError as selected_error:
                QMessageBox.warning(
                    self,
                    "打开失败",
                    f"“{path.name}”也无法按 {selected_error.encoding} 解码。原文件未被修改。",
                )
                return None

    def save_current(self) -> bool:
        tab = self.current_tab()
        if not tab:
            return False
        if tab.path is None:
            return self.save_current_as()
        resolving_conflict = tab.external_conflict
        if resolving_conflict:
            choice = QMessageBox.question(
                self, "确认覆盖外部修改",
                "磁盘文件与当前编辑存在冲突。是否用当前编辑覆盖磁盘文件？\n选择“否”后可用“另存为”保留两份。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if choice != QMessageBox.StandardButton.Yes:
                return False
            tab.external_conflict = False
        saved = self.flush_pending_save(tab)
        if not saved and resolving_conflict:
            tab.external_conflict = True
        return saved

    def save_current_as(self) -> bool:
        tab = self.current_tab()
        if not tab:
            return False
        file_name, _ = QFileDialog.getSaveFileName(self, "保存 LaTeX 文件", str(Path.home() / "main.tex"), "LaTeX 文件 (*.tex)")
        if not file_name:
            return False
        path = Path(file_name).expanduser().resolve()
        if path.suffix.lower() != ".tex":
            path = path.with_suffix(".tex")
        self._cancel_save_timer(tab)
        tab.pending_compile_after_save = False
        return self._save_tab(tab, path)

    def _compile_root_for_tab(self, tab: EditorTab | None) -> Path | None:
        if tab is None:
            return None
        if tab.manager is not None:
            return tab.manager.root_file
        if tab.path is None:
            return None
        cached = self.dependencies.root_for_tab(tab)
        if cached is not None:
            return cached
        root_info = resolve_root_tex(tab.path, selected_scope=self.selected_project_scope)
        root = normalize_path(root_info.root or tab.path)
        self.dependencies.cache_tab_root(tab, root)
        return root

    def _active_pdf_record(self) -> PdfBuildRecord | None:
        root = self._compile_root_for_tab(self.current_tab())
        return self.pdf_state.record_for(root) if root is not None else None

    def _active_preview_record(self):
        root = self._compile_root_for_tab(self.current_tab())
        return self.preview_state.record_for(root) if root is not None else None

    def _mark_source_edited(self, tab: EditorTab) -> None:
        root = self._compile_root_for_tab(tab)
        roots = {root} if root is not None else set()
        if tab.path is not None:
            # Open/save/move establish this buffer's path identity. Resolving
            # it again can block typing or follow a replacement symlink away
            # from the dependency owners of the buffer being edited.
            roots.update(self.dependencies.roots_for(tab.path))
        for affected in roots:
            self.pdf_state.mark_edited(affected)
            self.preview_state.mark_edited(affected)
            self.compile.sync_input_revision(affected)
        self.dependencies._uncertain_roots.update(roots)

    def _dependencies_for_root(self, root: Path) -> frozenset[Path]:
        return self.dependencies.paths_for(root)

    def _invalidate_include_cache(self) -> None:
        self.dependencies.schedule_membership_refresh()

    def _select_displayed_pdf(self, root: Path) -> DisplayedPdf | None:
        canonical = self.pdf_state.record_for(root)
        preview = self.preview_state.record_for(root)
        canonical_revision = canonical.last_successful_revision
        preview_revision = preview.last_successful_revision

        if (
            canonical.has_valid_pdf
            and canonical.freshness is PdfFreshness.CURRENT
            and canonical_revision is not None
        ):
            assert canonical.last_successful_pdf is not None
            return DisplayedPdf(
                root, BuildPurpose.FINAL, canonical_revision,
                canonical.last_successful_pdf, canonical.latest_build_id,
            )
        if (
            preview.has_valid_pdf
            and preview.freshness is PreviewFreshness.CURRENT
            and preview_revision is not None
        ):
            assert preview.last_successful_pdf is not None
            return DisplayedPdf(
                root, BuildPurpose.PREVIEW, preview_revision,
                preview.last_successful_pdf, preview.latest_build_id,
            )

        candidates: list[DisplayedPdf] = []
        if canonical.has_valid_pdf and canonical_revision is not None:
            assert canonical.last_successful_pdf is not None
            candidates.append(
                DisplayedPdf(
                    root, BuildPurpose.FINAL, canonical_revision,
                    canonical.last_successful_pdf, canonical.latest_build_id,
                )
            )
        if preview.has_valid_pdf and preview_revision is not None:
            assert preview.last_successful_pdf is not None
            candidates.append(
                DisplayedPdf(
                    root, BuildPurpose.PREVIEW, preview_revision,
                    preview.last_successful_pdf, preview.latest_build_id,
                )
            )
        if not candidates:
            return None
        return max(
            candidates,
            key=lambda item: (item.revision, item.purpose is BuildPurpose.FINAL),
        )

    def _sync_pdf_panel_to_active_root(self) -> None:
        if getattr(self, "block_session", None) is not None and self.block_mode_action.isChecked():
            from app.gui.block_mode import sync_block_pdf
            sync_block_pdf(self)
            return
        root = self._compile_root_for_tab(self.current_tab())
        displayed = self._select_displayed_pdf(root) if root is not None else None
        if displayed is not None:
            previous = self.displayed_pdfs.get(displayed.root_file)
            needs_reload = (
                self.pdf_panel.current_pdf != displayed.path
                or self.pdf_panel.current_logical_key != displayed.root_file
                or previous != displayed
            )
            if needs_reload:
                release = None
                manager = self.compile_managers.get(displayed.root_file)
                if manager is not None and displayed.purpose is BuildPurpose.PREVIEW:
                    release = manager.retain_preview_pdf(displayed.path)
                    if release is None:
                        # A newer worker publication won the race with this Qt callback.
                        self._update_pdf_action_state()
                        return
                identity = self.compile.display_identity_for(displayed)
                options = {"content_identity": identity} if identity is not None else {}
                try:
                    self.pdf_panel.load_pdf(displayed.path, logical_key=displayed.root_file, **options)
                    if release is not None:
                        self.pdf_panel.keep_preview_file(displayed.path, release)
                        release = None
                finally:
                    if release is not None:
                        release()
            self.displayed_pdfs[displayed.root_file] = displayed
        else:
            if root is not None:
                self.displayed_pdfs.pop(root, None)
            self.pdf_panel.clear_pdf()
        self._update_pdf_action_state()

    def _compiled_pdf_path(self) -> Path | None:
        record = self._active_pdf_record()
        if record is not None and record.has_valid_pdf:
            return record.last_successful_pdf
        self.statusBar().showMessage("还没有可用的 PDF，请先编译成功一次。", 5000)
        return None

    def _update_pdf_action_state(self) -> None:
        if getattr(self, "block_session", None) is not None and self.block_mode_action.isChecked():
            self.stop_pdf_update_action.setEnabled(False)
            self.pdf_panel.export_status.hide()
            from app.gui.block_mode import sync_block_pdf
            sync_block_pdf(self)
            return
        if hasattr(self.pdf_panel, "empty_compile_button"):
            self.pdf_panel.empty_compile_button.setEnabled(self.compile_action.isEnabled())
        root = self._compile_root_for_tab(self.current_tab())
        remembered = self.app_settings.pdf_export_target(root) if root else None
        self.stop_pdf_update_action.setEnabled(remembered is not None)
        self.stop_pdf_update_action.setToolTip(str(remembered[1].target) if remembered else "尚未导出 PDF")
        record = self.pdf_state.record_for(root) if root is not None else None
        preview = self.preview_state.record_for(root) if root is not None else None
        canonical_file_available = record is not None and record.has_valid_pdf
        export_ready = canonical_file_available
        displayed = self.displayed_pdfs.get(root) if root is not None else None
        preview_file_available = False
        if preview is not None:
            if record is not None and preview.last_successful_pdf == record.last_successful_pdf:
                preview_file_available = canonical_file_available
            elif not export_ready or (displayed is not None and displayed.purpose is BuildPurpose.PREVIEW):
                preview_file_available = preview.has_valid_pdf
            export_ready = export_ready or preview_file_available
        # These observations live for this call only; export_pdf rechecks on use.
        canonical_ready = record is not None and record.can_export(file_available=canonical_file_available)
        self.export_pdf_action.setEnabled(export_ready)
        self.pdf_panel.export_pdf_button.setEnabled(export_ready)
        self.pdf_export.refresh_status(root, record, remembered, can_choose=export_ready)
        self.reveal_pdf_action.setEnabled(canonical_ready)
        self.pdf_panel.reveal_pdf_button.setEnabled(canonical_ready)
        self.sync_pdf_action.setEnabled(
            root is not None and self._current_synctex_pdf(
                root=root, file_available=(preview_file_available
                    if displayed is not None and displayed.purpose is BuildPurpose.PREVIEW
                    else canonical_file_available),
            ) is not None
        )

        if displayed is not None and displayed.purpose is BuildPurpose.PREVIEW and preview is not None:
            if preview.freshness is PreviewFreshness.CURRENT:
                fidelity = {
                    "proxy": "代理图",
                    "mixed": "部分代理图",
                    "original_fallback": "原图回退",
                    "original": "无需代理",
                }.get(preview.fidelity, "原图回退")
                self.pdf_panel.set_freshness(
                    f"快速预览 · 当前版本（{fidelity}）· 正式编译使用原图",
                    "success",
                )
            else:
                label = PREVIEW_FRESHNESS_LABELS[preview.freshness]
                if self.pdf_panel._has_pages and preview.freshness in (PreviewFreshness.DIRTY, PreviewFreshness.COMPILING):
                    label += " · 当前显示旧预览"
                self.pdf_panel.set_freshness(
                    label,
                    PREVIEW_FRESHNESS_SEVERITY[preview.freshness],
                )
            return
        if displayed is not None and displayed.purpose is BuildPurpose.FINAL:
            freshness = record.freshness if record is not None else PdfFreshness.UNCOMPILED
            label = "正式 PDF · " + FRESHNESS_LABELS[freshness]
            if self.pdf_panel._has_pages and freshness in (PdfFreshness.DIRTY, PdfFreshness.COMPILING):
                label += " · 当前显示旧版本"
            self.pdf_panel.set_freshness(label, FRESHNESS_SEVERITY[freshness])
            return
        if preview is not None and preview.freshness in (
            PreviewFreshness.COMPILING,
            PreviewFreshness.FAILED_STALE,
            PreviewFreshness.FAILED_NO_PDF,
        ):
            self.pdf_panel.set_freshness(
                PREVIEW_FRESHNESS_LABELS[preview.freshness],
                PREVIEW_FRESHNESS_SEVERITY[preview.freshness],
            )
            return
        freshness = record.freshness if record is not None else PdfFreshness.UNCOMPILED
        self.pdf_panel.set_freshness(FRESHNESS_LABELS[freshness], FRESHNESS_SEVERITY[freshness])

    def export_pdf(self) -> bool:
        session = self.readiness._active_block()
        if session is None:
            root = self._compile_root_for_tab(self.current_tab())
            record, preview = self._active_pdf_record(), self._active_preview_record()
            if root is None or not ((record is not None and record.has_valid_pdf)
                                   or (preview is not None and preview.has_valid_pdf)):
                self.statusBar().showMessage("还没有可用的 PDF；可从‘准备提交’单独保存和正式编译。", 5000)
                return False
            return self.pdf_export.choose_destination(root)
        return self.prepare_submission()

    def prepare_submission(self) -> bool:
        from app.gui.submission_delivery_dialog import show_submission_delivery
        return show_submission_delivery(self) is not None

    def notify_pdf_export_status(self, message: str, duration_ms: int) -> None:
        self.statusBar().showMessage(message, duration_ms)

    def notify_pdf_export_error(self, message: str) -> None:
        self.append_log(message)
        QMessageBox.warning(self, "导出失败", message)

    def reveal_pdf(self) -> None:
        pdf = self._compiled_pdf_path()
        if pdf is None:
            return
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", "-R", str(pdf)])
            elif sys.platform.startswith("win"):
                subprocess.Popen(["explorer", f"/select,{pdf}"])
            elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(pdf.parent))):
                raise OSError("系统没有可用的文件管理器")
        except OSError as exc:
            self.append_log(f"无法打开文件管理器：{exc}")
            self.statusBar().showMessage(f"无法打开文件管理器：{exc}", 6000)

    def compile_current(
        self,
        *,
        immediate: bool = False,
        show_missing_warning: bool = False,
        purpose: BuildPurpose | None = None,
        user_initiated: bool = True,
    ) -> None:
        self.compile.compile_current(
            immediate=immediate,
            show_missing_warning=show_missing_warning,
            purpose=purpose,
            user_initiated=user_initiated,
        )

    def stop_compile_current(self) -> None:
        self.compile.stop_current()

    def clean_build_cache(self) -> bool:
        return self.compile.clean_build_cache()

    def full_rebuild_current(self) -> None:
        self.compile.full_rebuild()

    def update_word_count(self, *, force: bool = False) -> None:
        self.word_counts.request(force=force)

    def run_project_check(
        self,
        log_errors: list[LaTeXError] | None = None,
        *,
        switch_to_panel: bool = True,
    ) -> list[Diagnostic]:
        return self.project_panels.run_project_check(log_errors, switch_to_panel=switch_to_panel)

    def show_environment_doctor(self) -> None:
        report = build_environment_report(self.toolchain)
        dialog = EnvironmentDoctorDialog(report, self, feedback_context_provider=self._build_feedback_context)
        dialog.exec()

    def show_user_guide(self) -> None:
        dialog = UserGuideDialog(self)
        result = dialog.exec()
        root = dialog.example_root
        dialog.deleteLater()
        if result == QDialog.DialogCode.Accepted:
            from app.gui.tutorial_controller import open_example
            open_example(self, root=root)

    def copy_feedback_bundle(self) -> None:
        report = build_environment_report(self.toolchain)
        # The one-click action is privacy-first: raw TeX logs can echo source
        # lines and local paths, so only the inspectable Environment Doctor
        # flow includes them.
        context = self._build_feedback_context(include_recent_log=False)
        bundle = build_feedback_bundle(
            report,
            recent_log=context.recent_log,
            diagnostics=context.diagnostics,
            project_file=context.project_file,
            metadata=context.metadata,
        )
        QApplication.clipboard().setText(bundle)
        self.statusBar().showMessage("反馈包已复制；不包含论文正文和原始编译日志。", 5000)

    def _build_feedback_context(self, *, include_recent_log: bool = True) -> FeedbackContext:
        tab = self.current_tab()
        project_file = tab.path if tab is not None else None
        recent_log = (
            self.log_view.toPlainText()
            if include_recent_log and hasattr(self, "log_view")
            else None
        )
        diagnostics = list(self.diagnostic_panel.diagnostics) if hasattr(self, "diagnostic_panel") else []
        root_info = (
            resolve_root_tex(project_file, selected_scope=self.selected_project_scope)
            if project_file is not None
            else None
        )
        metadata = FeedbackMetadata(
            selected_engine=self.current_engine.display_name,
            root_file=root_info.root if root_info is not None else None,
            root_source=root_info.source_label if root_info is not None else "unknown",
            latest_compile_seconds=self._latest_compile_seconds_for_feedback(),
            word_count_mode=getattr(self.word_count_view, "last_mode_label", None),
        )
        return FeedbackContext(
            recent_log=recent_log,
            diagnostics=diagnostics,
            project_file=project_file,
            metadata=metadata,
        )

    def _latest_compile_seconds_for_feedback(self) -> float | None:
        if not hasattr(self, "compile_time_label"):
            return None
        text = self.compile_time_label.text().strip()
        if not text.startswith("上次编译 ") or not text.endswith("s"):
            return None
        try:
            return float(text.removeprefix("上次编译 ").removesuffix("s"))
        except ValueError:
            return None

    def fix_diagnostic(self, index: int) -> None:
        self.project_panels.fix_diagnostic(index)

    def jump_to_diagnostic(self, index: int) -> None:
        self.project_panels.jump_to_diagnostic(index)

    def update_document_view_state(self) -> None:
        if not hasattr(self, "source_stack"):
            return
        has_documents = self.editor_tabs.count() > 0
        source_active = not (getattr(self, "block_session", None) and self.block_mode_action.isChecked())
        self.source_stack.setCurrentWidget(self.editor_tabs if has_documents else self.welcome_page)
        if hasattr(self, "source_panels"):
            self.source_panels.set_welcome(not has_documents and source_active
                                           and self.selected_project_scope is None)
            self.source_panels.set_active(has_documents and source_active)
        self.source_preview_area.set_document_available(has_documents)
        self.bottom_panel.setVisible(has_documents and not self.bottom_tabs.isHidden())
        # The accepted dual-view layout has one persistent console control,
        # in the main toolbar. Keep the compatibility action/widget alive.
        self.bottom_collapse_button.hide()
        if hasattr(self, "workspace"):
            self.workspace.toolbar.hide()
            self.workspace.bar.setVisible(has_documents or not source_active)
        status_visible = has_documents or not source_active
        self.status_engine_label.setVisible(status_visible)
        self.compile_time_label.setVisible(status_visible)
        self.status_auto_label.setVisible(source_active)
        for action in (
            self.save_action,
            self.save_as_action,
            self.compile_action,
            self.clean_build_action,
            self.full_rebuild_action,
            self.health_check_action,
            self.word_count_action,
            self.console_action,
            self.find_action,
            self.replace_action,
        ):
            action.setEnabled(has_documents and source_active)
        self._update_pdf_action_state()
        if not has_documents:
            self.find_replace_bar.close_bar()
            self.update_welcome_page()
        if hasattr(self, "workspace"):
            self.workspace.schedule()

        if hasattr(self, "structure"):
            self.structure.sync_view()
        if hasattr(self, "formatting"):
            self.formatting.refresh()

    def update_welcome_page(self) -> None:
        self.preferences_controller.update_welcome_page()

    def show_find_bar(self) -> None:
        self.structure.set_active(False)
        self.source_preview_area.select_pdf(False)
        tab = self.current_tab()
        self.find_replace_bar.set_editor(tab.editor if tab else None)
        self.find_replace_bar.show_find()

    def show_replace_bar(self) -> None:
        self.structure.set_active(False)
        self.source_preview_area.select_pdf(False)
        tab = self.current_tab()
        self.find_replace_bar.set_editor(tab.editor if tab else None)
        self.find_replace_bar.show_replace()

    def show_settings_dialog(self) -> None:
        self.preferences_controller.show_settings_dialog()

    def apply_preferences(self, preferences: AppPreferences, *, save: bool = False) -> None:
        self.preferences_controller.apply_preferences(preferences, save=save)

    def _preferences_from_ui(self) -> AppPreferences:
        return self.preferences_controller.preferences_from_ui()

    def _persist_preferences_from_ui(self, *_args: object) -> None:
        self.preferences_controller.persist_preferences_from_ui()

    def update_recent_menu(self) -> None:
        self.preferences_controller.update_recent_menu()

    def open_recent_file(self, path: Path) -> None:
        self.preferences_controller.open_recent_file(path)

    def open_recent_project(self, path: Path) -> None:
        self.preferences_controller.open_recent_project(path)

    def _remember_recent_file(self, path: Path) -> None:
        self.preferences_controller.remember_recent_file(path)

    def _remember_recent_project(self, path: Path) -> None:
        self.preferences_controller.remember_recent_project(path)

    def on_current_tab_changed(self, _index: int) -> None:
        tab = self.current_tab()
        self.project_files.activate_tab_scope(tab)
        self.find_replace_bar.set_editor(tab.editor if tab else None)
        self._sync_pdf_panel_to_active_root()
        self._sync_compile_indicators_to_active_root()
        if tab is not None:
            # Let opening/switching finish before the Python count worker competes for the GIL.
            self.word_counts.schedule()
        else:
            self.update_word_count()
        self.project_panels.context_changed()

    def _sync_compile_indicators_to_active_root(self) -> None:
        """Progress bar, timer, and stop button reflect only the active root."""
        if self.block_session is not None and self.block_mode_action.isChecked():
            from app.gui.block_mode import sync_block_pdf
            sync_block_pdf(self)
            return
        self.status_auto_label.show()
        root = self._compile_root_for_tab(self.current_tab())
        started_at = self.compile_start_times.get(root) if root is not None else None
        if started_at is not None:
            self.compile_started_at = started_at
            self.compile_progress.show()
            self.stop_compile_action.setEnabled(True)
            if not self.compile_timer.isActive():
                self.compile_timer.start()
            set_dynamic_property(self.compile_time_label, "state", "active")
            self.compile.update_timer()
            return
        self.compile_started_at = None
        self.compile_timer.stop()
        self.compile_progress.hide()
        if root in self.compile._deferred_dependencies:
            self.stop_compile_action.setEnabled(True)
            self.compile_time_label.setText("等待依赖更新")
            set_dynamic_property(self.compile_time_label, "state", "active")
            return
        self.stop_compile_action.setEnabled(False)
        displayed = self.displayed_pdfs.get(root) if root is not None else None
        record = self.pdf_state.record_for(root) if root is not None else None
        preview = self.preview_state.record_for(root) if root is not None else None
        if (
            displayed is not None
            and displayed.purpose is BuildPurpose.PREVIEW
            and preview is not None
            and preview.last_duration_seconds is not None
        ):
            self.compile_time_label.setText(f"上次预览 {preview.last_duration_seconds:.2f}s")
            ok = preview.freshness is PreviewFreshness.CURRENT
            set_dynamic_property(self.compile_time_label, "state", "success" if ok else "error")
        elif record is not None and record.last_duration_seconds is not None:
            self.compile_time_label.setText(f"上次编译 {record.last_duration_seconds:.2f}s")
            ok = record.last_outcome is CompileOutcome.SUCCESS
            set_dynamic_property(self.compile_time_label, "state", "success" if ok else "error")
        else:
            self.compile_time_label.setText("空闲")
            set_dynamic_property(self.compile_time_label, "state", "")

    def refresh_project_panels(self) -> None:
        self.project_panels.refresh()

    def sync_current_source_to_pdf(self) -> None:
        tab = self.current_tab()
        # A newly opened child intentionally has no manager until compilation;
        # navigation only needs its already-built root, not a new compile grant.
        if not tab or not tab.path:
            return
        displayed = self._current_synctex_pdf()
        if displayed is None:
            self.statusBar().showMessage("PDF 尚未更新到当前内容，请先更新快速预览或执行正式编译。", 5000)
            return
        if not self.toolchain.synctex:
            QMessageBox.warning(self, "SyncTeX 不可用", "未找到 synctex。请安装完整 LaTeX 发行版后重启 ICSTeX。")
            return
        cursor = tab.editor.textCursor()
        line = cursor.blockNumber() + 1
        path, revision, cursor_position = tab.path, tab.editor.document().revision(), cursor.position()
        source = safe_source_position(SyncPosition(path, line), self.selected_project_scope or displayed.root_file.parent)
        if source is None:
            self.statusBar().showMessage("当前文件不在可安全定位的 LaTeX 项目源码范围内。", 5000)
            return

        def request_is_current():
            return (not self.readiness._closed and self.current_tab() is tab and tab.path == path
                    and tab.editor.document().revision() == revision
                    and tab.editor.textCursor().position() == cursor_position
                    and self._current_synctex_pdf() == displayed)

        position = source_to_pdf(source.file, line, displayed.path, self.toolchain)
        if not request_is_current():
            self.statusBar().showMessage("源码或 PDF 在定位期间已变化，请再次点击“定位 PDF”。", 5000)
            return
        if (position is None or position.page is None or position.page < 1
                or position.page > self.pdf_panel._document.pageCount()
                or (position.x is not None and not math.isfinite(position.x))
                or (position.y is not None and not math.isfinite(position.y))):
            self.statusBar().showMessage("暂时没有可用的 SyncTeX 源码到 PDF 数据。", 5000)
            return

        def jump():
            # Showing a compact PDF changes its viewport; wait one layout turn,
            # then recheck identity so this queued jump cannot target a newer build.
            if not request_is_current():
                return
            if position.x is not None and position.y is not None:
                self.pdf_panel.jump_to_pdf_position(position.page, position.x, position.y)
            else:
                self.pdf_panel.jump_to_page(position.page)
            self.statusBar().showMessage(f"已同步源码第 {line} 行到 PDF 第 {position.page} 页。", 4000)
        self.source_preview_area.select_pdf(True)
        QTimer.singleShot(0, self, jump)

    def _current_synctex_pdf(self, *, root: Path | None = None,
                             file_available: bool | None = None) -> DisplayedPdf | None:
        """GUI-thread guard shared by both directions; no compilation or writes.

        Only an action-state refresh may reuse its own synchronous file observation.
        Actual navigation and its completion always recheck the displayed file.
        """
        if root is None:
            root = self._compile_root_for_tab(self.current_tab())
        displayed = self.displayed_pdfs.get(root) if root is not None else None
        is_preview = displayed is not None and displayed.purpose is BuildPurpose.PREVIEW
        store = self.preview_state if is_preview else self.pdf_state
        record = store.record_for(root) if root is not None else None
        current = PreviewFreshness.CURRENT if is_preview else PdfFreshness.CURRENT
        if (
            root is None
            or displayed is None
            or displayed.root_file != root
            or record is None
            or record.freshness is not current
            or record.last_successful_revision != record.source_revision
            or displayed.revision != record.source_revision
            or displayed.build_id is None
            or displayed.build_id != record.latest_build_id
            or displayed.path != record.last_successful_pdf
            or self.pdf_panel.current_pdf != displayed.path
            or self.pdf_panel.current_logical_key != root
            or not self.pdf_panel._has_pages
            or not (record.has_valid_pdf if file_available is None else file_available)
            # Worker output can change before Qt delivers its started signal.
            or any(
                job_root == root and purpose is displayed.purpose
                for (job_root, _build_id), purpose in tuple(self.compile_purposes.items())
            )
        ):
            return None
        return displayed

    def sync_pdf_to_source(self, page: int, x: float, y: float) -> None:
        displayed = self._current_synctex_pdf()
        if displayed is None:
            self.statusBar().showMessage("SyncTeX 需要当前版本的 PDF；请先更新快速预览或执行正式编译。", 5000)
            return
        if not self.toolchain.synctex:
            self.statusBar().showMessage("未找到 synctex，暂时无法进行 PDF 到源码同步。", 5000)
            return
        root = displayed.root_file
        position = pdf_to_source(
            displayed.path, page, x, y, self.toolchain, source_directory=root.parent,
        )
        if self._current_synctex_pdf() != displayed:
            self.statusBar().showMessage("PDF 在定位期间已更新，请等待预览完成后再次双击。", 5000)
            return
        if position is None:
            self.statusBar().showMessage("该位置没有可用的 SyncTeX PDF 到源码数据。", 5000)
            return
        position = safe_source_position(position, self.selected_project_scope or root.parent)
        if position is None:
            self.statusBar().showMessage("SyncTeX 返回的源码不在可安全打开的项目文件范围内。", 5000)
            return
        self.open_file(position.file, position.line)
        tab = self.current_tab()
        # Opening can fail or be cancelled; never flash an unrelated editor.
        if (tab is not None and tab.path == position.file
                and tab.editor.textCursor().blockNumber() + 1 == position.line):
            self.source_preview_area.select_pdf(False)
            tab.editor.flash_sync_target()
            self.statusBar().showMessage(f"已定位并高亮 {position.file.name} 第 {position.line} 行。", 4000)

    def jump_to_error(self, row: int, _column: int) -> None:
        self.project_panels.jump_to_error(row)

    def reload_external_change(self, file_name: str) -> None:
        self.documents.reload_external_change(file_name)

    def spawn_window(self, *, settings_store: AppSettings | None = None) -> "MainWindow":
        window = MainWindow(settings_store=settings_store or self.app_settings)
        _register_app_window(self)
        _register_app_window(window)
        window.show()
        return window

    def on_compile_started(self, root_file: str, build_id: int) -> None:
        self.compile.on_started(root_file, build_id)

    def on_compile_finished(self, result: CompileResult) -> None:
        self.compile.on_finished(result)

    def append_log(self, message: str) -> None:
        self.log_view.append(message)

    def _install_log_bridge(self) -> None:
        bridge = QtLogBridge(self)
        for module in ("app.core.compiler", "app.core.synctex", "app.core.file_watcher"):
            bridge.install_on(module)
        bridge.messageEmitted.connect(self._on_bridged_log)
        self._log_bridge = bridge

    def _on_bridged_log(self, _name: str, levelno: int, message: str) -> None:
        if levelno >= 30:
            self.log_view.append(f"[!] {message}")
        else:
            self.log_view.append(message)

    def update_compile_timer(self) -> None:
        self.compile.update_timer()

    def close_tab(self, index: int) -> None:
        self.tab_manager.close_at(index)

    def closeEvent(self, event: QCloseEvent) -> None:
        from app.gui.project_checkpoint_dialog import checkpoint_close_guard
        if not checkpoint_close_guard(self):
            event.ignore()
            return
        self.tab_manager.handle_close_event(event)
        if event.isAccepted():
            self.structure.shutdown()
            self.pdf_export.shutdown()
            self.readiness.shutdown()
            self.citations.shutdown()
            self.materials.shutdown()
            self.block_panels.save_preferences()
            self.source_panels.save_preferences()
            self.app_settings.settings.setValue("window/block_console_state", self.source_panels.window_state())
            _unregister_app_window(self)
            manager = getattr(QApplication.instance(), "ui_scale_manager", None)
            if manager is not None:
                manager.unregister_window(self)

    def current_tab(self) -> EditorTab | None:
        return self.tab_manager.current()

    def _ensure_editable_tab(self) -> EditorTab | None:
        return self.tab_manager.ensure_editable()

    def _require_saved_tab_for_assets(self) -> EditorTab | None:
        return self.tab_manager.require_saved_for_assets()

    def _bib_file_for_tab(self, tab: EditorTab, *, create: bool = False) -> Path | None:
        return bib_helpers.bib_file_for_tab(tab, create=create)

    def _bib_text_for_tab(self, tab: EditorTab) -> str:
        return bib_helpers.bib_text_for_tab(tab)

    def _ensure_bibliography_block(self, tab: EditorTab) -> None:
        bib_helpers.ensure_bibliography_block(tab)

    def _make_editor(self, text: str) -> LaTeXEditor:
        return self.documents.make_editor(text)

    def _apply_editor_font(self, editor: LaTeXEditor) -> None:
        self.documents.apply_editor_font(editor)

    def _insert_generated_snippet(
        self,
        tab: EditorTab,
        snippet: str,
        packages: tuple[str, ...],
        message: str,
        *,
        cursor_offset: int | None = None,
        block: bool = True,
    ) -> None:
        self.insertions.insert_snippet(
            tab, snippet, packages, message, cursor_offset=cursor_offset, block=block
        )

    def _add_tab(self, tab: EditorTab, title: str) -> None:
        # Include compatibility callers that construct EditorTab directly.
        if tab.path is not None:
            tab.path = normalize_path(tab.path)
            self.project_files.remember_tab_scope(tab)
        self.tab_manager.add(tab, title)

    def _save_tab(self, tab: EditorTab, path: Path) -> bool:
        return self.documents.save_tab(tab, path)

    def _create_history_snapshot(self, path: Path, text: str, label: str) -> None:
        self.documents.create_history_snapshot(path, text, label)

    def _on_editor_changed(self) -> None:
        sender = self.sender()
        tab = self.tabs.get(id(sender)) if sender is not None else None
        if tab is None:
            tab = self.current_tab()
        if not tab:
            return
        tab.modified = True
        tab.dirty = True
        self._mark_source_edited(tab)
        self.word_counts.schedule()
        self.readiness.invalidate()
        self.citations.invalidate()
        self.materials.invalidate()
        if tab is self.current_tab():
            self._update_pdf_action_state()
        self._set_tab_title(tab)
        if tab.path:
            self.schedule_save(tab, compile_after_save=self.auto_compile_action.isChecked())
        else:
            self.statusBar().showMessage("未保存文档有待保存修改。", 2000)
        self.project_panels.source_changed(tab)
        self.dependencies.schedule_membership_refresh()

    def schedule_save(self, tab: EditorTab, *, compile_after_save: bool = False) -> None:
        self.documents.schedule_save(tab, compile_after_save=compile_after_save)

    def flush_pending_save(self, tab: EditorTab, *, compile_after_save: bool | None = None) -> bool:
        return self.documents.flush_pending_save(tab, compile_after_save=compile_after_save)

    def _compile_after_idle_save(self, tab: EditorTab) -> None:
        self.documents.compile_after_idle(tab)

    def _cancel_save_timer(self, tab: EditorTab) -> None:
        self.documents.cancel_save_timer(tab)

    def _set_tab_title(self, tab: EditorTab) -> None:
        self.tab_manager.set_title(tab)

    def _show_errors(self, result: CompileResult) -> None:
        self.compile.show_errors(result)

    def _show_toolchain_status(self) -> None:
        self.compile.show_toolchain_status()

    def _watch_file(self, path: Path) -> None:
        self.tab_manager.watch_path(path)

    def _tab_for_path(self, path: Path) -> EditorTab | None:
        return self.tab_manager.for_path(path)

    def _index_for_tab_id(self, tab_id: int) -> int:
        return self.tab_manager.index_for_tab_id(tab_id)

    def _jump_to_line(self, editor: LaTeXEditor, line: int) -> None:
        self.structure.set_active(False)
        self.source_preview_area.select_pdf(False)
        view_state.jump_to_line(editor, line)

    def _jump_to_position(self, editor: LaTeXEditor, line: int, column: int) -> None:
        self.structure.set_active(False)
        self.source_preview_area.select_pdf(False)
        view_state.jump_to_position(editor, line, column)

    def _capture_editor_view_state(self, editor: LaTeXEditor) -> EditorViewState:
        return view_state.capture(editor)

    def _restore_editor_view_state(self, editor: LaTeXEditor, state: EditorViewState) -> None:
        view_state.restore(editor, state)

    def apply_editor_options(self, editor: LaTeXEditor) -> None:
        self.preferences_controller.apply_editor_options(editor)

    def apply_editor_options_to_all(self, *_args: object) -> None:
        self.preferences_controller.apply_editor_options_to_all()

    def on_engine_selector_changed(self, index: int) -> None:
        self.compile.on_engine_selector_changed(index)

    def set_engine(self, engine: LaTeXEngine, *, from_selector: bool = False) -> None:
        self.compile.set_engine(engine, from_selector=from_selector)

    def rebuild_compile_managers(self) -> None:
        self.compile.rebuild_managers()

    def create_compile_manager(self, path: Path) -> CompileManager:
        return self.compile.create_manager(path)


def run(argv: list[str] | None = None) -> int:
    configure_logging()
    QApplication.setDesktopSettingsAware(False)
    app = QApplication(argv or sys.argv)
    app.setApplicationName(__app_name__)
    cover_path = app_cover_path()
    if cover_path.exists():
        app.setWindowIcon(QIcon(str(cover_path)))
    apply_theme(app)

    def _shutdown_ocr_workers() -> None:
        manager = getattr(app, "ocr_manager", None)
        if manager is not None and hasattr(manager, "shutdown_worker"):
            manager.shutdown_worker()
        text_manager = getattr(app, "text_ocr_manager", None)
        if text_manager is not None and hasattr(text_manager, "shutdown"):
            text_manager.shutdown()

    app.aboutToQuit.connect(_shutdown_ocr_workers)
    app._icstex_windows = []  # type: ignore[attr-defined]
    window = MainWindow()
    _register_app_window(window)
    window.show()
    from app.gui.app_update_controller import application_updates
    application_updates().start()
    return app.exec()
