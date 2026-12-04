"""Document save/load/watch/snapshot logic, extracted from MainWindow.

The controller holds a reference to the host window so it can reach the parts of
state that still live there (``tabs``, ``editor_tabs``, ``signals``, the
status bar, etc.). This is a deliberate transitional split: pulling the methods
out shrinks ``main_window.py`` without changing how the Qt signal graph is
wired, so existing tests and callers do not need to change.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QMessageBox

from app.core.compiler import BuildPurpose
from app.core.build_events import automatic_build_purpose
from app.core.history import create_snapshot
from app.core.project_dependencies import safe_project_input
from app.core.text_encoding import LatexTextDecodeError, decode_latex_bytes, write_latex_text_atomic
from app.gui import editor_view_state
from app.gui.latex_editor import LaTeXEditor
from app.gui.main_window_support import EditorTab
from app.gui.theme import editor_font

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.gui.main_window import MainWindow


logger = logging.getLogger(__name__)

# Restart on every edit. This also merges normal 130–180 ms inter-key gaps.
INTERACTIVE_PREVIEW_IDLE_MS = 200


class DocumentLifecycle:
    """Owns editor factory, debounced save timer, history snapshots, and external
    change reloading. All public methods either mutate ``EditorTab`` state or
    schedule work on the host window."""

    def __init__(self, window: "MainWindow") -> None:
        self.window = window
        self.checkpoint_tabs: set[int] = set()
        self._close_holds: set[int] = set()
        self._pending_root_save = None

    # --- editor factory -----------------------------------------------------

    def make_editor(self, text: str) -> LaTeXEditor:
        window = self.window
        editor = LaTeXEditor()
        editor.setPlainText(text)
        self.apply_editor_font(editor)
        editor.document().setDocumentMargin(18)
        window.apply_editor_options(editor)
        editor.sourceTextChanged.connect(window._on_editor_changed)
        editor.imageDropped.connect(window.insert_dropped_images)
        editor.texFilesDropped.connect(window.open_dropped_tex_files)
        if hasattr(window, "formatting"):
            window.formatting.register_editor(editor)
        return editor

    def apply_editor_font(self, editor: LaTeXEditor) -> None:
        editor.setFont(editor_font(self.window.preferences.editor_font_size))
        editor.setTabStopDistance(editor.fontMetrics().horizontalAdvance(" ") * 4)

    # --- save coordination --------------------------------------------------

    def writes_paused(self, tab: EditorTab) -> bool:
        return id(tab) in self.checkpoint_tabs or id(tab) in self._close_holds

    def deciding_close(self, tab: EditorTab) -> bool:
        return id(tab) in self._close_holds

    @contextmanager
    def hold_for_close(self, tabs, window_event=None):
        """A nested modal loop may dispatch both autosaves and root-wide flushes."""
        held = [tab for tab in tabs if id(tab) not in self._close_holds]
        pending = []
        for tab in held:
            self._close_holds.add(id(tab))
            if tab.save_timer is not None and tab.save_timer.isActive():
                pending.append((tab, max(1, tab.save_timer.remainingTime())))
                tab.save_timer.stop()
        completed = False
        discarded = []
        try:
            yield discarded
            completed = True
        finally:
            self._close_holds.difference_update(id(tab) for tab in held)
            if not completed or window_event is None or not window_event.isAccepted():
                for tab in discarded:
                    self._honor_discard(tab)
                for tab, remaining in pending:
                    if (id(tab.editor) in self.window.tabs and (tab.modified or tab.dirty)
                            and not tab.external_conflict and not tab.recovery_pending
                            and not self.writes_paused(tab)):
                        tab.save_timer.start(remaining)
                if self.window.preferences.interactive_preview:
                    self.window.compile.sync_interactive_manager()
                self.window.compile.resume_coalesced_previews()

    def _honor_discard(self, tab: EditorTab) -> None:
        """A later Cancel keeps the window open; don't publish an earlier discarded draft."""
        self.cancel_save_timer(tab)
        tab.pending_compile_after_save = False
        if tab.path is None:
            return  # An untitled buffer can stay open without writing anything.
        path = tab.path
        try:
            if safe_project_input(tab.project_scope or path.parent, path) is None:
                raise OSError("文稿路径已改变")
            data = path.read_bytes()
            text = decode_latex_bytes(data, encoding=tab.encoding).text
        except (OSError, LatexTextDecodeError) as exc:
            self._external_conflict(tab, path)
            self.window.statusBar().showMessage(f"无法重新载入已放弃修改的文稿：{exc}", 5000)
            return
        tab.modified = tab.recovery_pending = False
        tab.recovery_base = None
        self._replace_buffer_from_disk(tab, path, data, text)
        self.window._set_tab_title(tab)

    def save_for_close(self, tab: EditorTab) -> bool:
        identity = id(tab)
        self._close_holds.remove(identity)
        try:
            if tab.path is None:
                return self.window.save_current_as()
            return self.window.flush_pending_save(tab, compile_after_save=False)
        finally:
            self._close_holds.add(identity)

    def schedule_save(self, tab: EditorTab, *, compile_after_save: bool = False) -> None:
        if not tab.path or tab.recovery_pending or self.writes_paused(tab):
            return
        window = self.window
        if tab.external_conflict:
            self.cancel_save_timer(tab)
            tab.pending_compile_after_save = False
            window.statusBar().showMessage("存在外部文件冲突；自动保存已暂停，请保存确认或另存为。", 6000)
            return
        tab.pending_compile_after_save = tab.pending_compile_after_save or compile_after_save
        if tab.save_timer is None:
            # The timeout captures tab; closing its editor must release both.
            tab.save_timer = QTimer(tab.editor)
            tab.save_timer.setSingleShot(True)
            tab.save_timer.timeout.connect(lambda tab=tab: window.flush_pending_save(tab))
        interactive = compile_after_save and window.compile.prepare_interactive_edit(tab)
        if interactive:
            tab.save_timer.setTimerType(Qt.TimerType.PreciseTimer)
            tab.save_timer.start(min(INTERACTIVE_PREVIEW_IDLE_MS, window.save_debounce_ms))
        else:
            tab.save_timer.setTimerType(Qt.TimerType.CoarseTimer)
            tab.save_timer.start(window.save_debounce_ms)
        if compile_after_save:
            window.statusBar().showMessage("等待输入暂停后自动编译...", 1500)
        else:
            window.statusBar().showMessage("等待保存...", 1500)

    def flush_pending_save(
        self,
        tab: EditorTab,
        *,
        compile_after_save: bool | None = None,
    ) -> bool:
        if tab.path is None or tab.external_conflict or self.writes_paused(tab):
            return False
        should_compile = tab.pending_compile_after_save if compile_after_save is None else compile_after_save
        tab.pending_compile_after_save = False
        if not tab.dirty and not tab.modified:
            self.cancel_save_timer(tab)
            if should_compile and tab.manager:
                self.compile_after_idle(tab)
            return True
        if not self.save_tab(tab, tab.path):
            return False
        if should_compile and tab.manager:
            self.compile_after_idle(tab)
        return True

    def cancel_save_timer(self, tab: EditorTab) -> None:
        if tab.save_timer is not None and tab.save_timer.isActive():
            tab.save_timer.stop()

    def release_save_echo(self, path: Path) -> None:
        """Release saved text only after the last open buffer leaves its path."""
        if not any(tab.path == path for tab in self.window.tabs.values()):
            self.window.local_save_contents.pop(path, None)

    def compile_after_idle(self, tab: EditorTab) -> None:
        if tab.manager is None or tab.recovery_pending or self.writes_paused(tab):
            return
        purpose = automatic_build_purpose(
            enabled=self.window.auto_compile_action.isChecked(),
            authorized=tab.manager.root_file in self.window.compile_authorized_roots,
            fast_preview=self.window.preferences.fast_preview,
        )
        if purpose is None:
            return
        logger.info("已安排%s：编辑器空闲", "快速预览" if purpose is BuildPurpose.PREVIEW else "最终编译")
        self.window.compile.compile_for_root(tab.manager.root_file, purpose,
                                             reason="编辑器空闲", immediate=True)

    def flush_root_documents(self, root: Path) -> bool:
        """Persist every open document that belongs to ``root`` before export."""
        target = root.expanduser().resolve()
        if not self.window.dependencies.memberships_current:
            self.window.dependencies.refresh_memberships()
            self.window.statusBar().showMessage("项目依赖仍在更新；尚未保存关联文件。", 4000)
            return False
        dependencies = self.window.dependencies.paths_for(target)
        for tab in tuple(self.window.tabs.values()):
            if tab.path is None or (
                self.window._compile_root_for_tab(tab) != target and tab.path.resolve() not in dependencies
            ):
                continue
            if self.writes_paused(tab):
                return False
            if tab.external_conflict:
                return False
            if not (tab.dirty or tab.modified or (tab.save_timer and tab.save_timer.isActive())):
                continue
            if not self.flush_pending_save(tab, compile_after_save=False):
                return False
        return True

    def request_root_save(self, root: Path, *, cancelled=None) -> bool:
        """Keep one explicit GUI save intent while membership is being checked."""
        window = self.window
        tab = window.current_tab()
        self._pending_root_save = (root, window.selected_project_scope, id(tab.editor) if tab else None, cancelled)
        window.dependencies.refresh_memberships(force=window.dependencies.memberships_current)
        window.statusBar().showMessage("正在更新依赖；完成后保存已请求的项目文档。", 4000)
        return True

    def resume_root_save(self):
        window = self.window
        if (window.dependencies._closed.is_set() or self._pending_root_save is None
                or not window.dependencies.memberships_current):
            return
        root, scope, identity, cancelled = self._pending_root_save
        self._pending_root_save = None
        if cancelled is not None and cancelled.is_set():
            return
        tab = window.current_tab()
        if (tab is None or id(tab.editor) != identity or scope != window.selected_project_scope
                or window.block_mode_action.isChecked() or window._compile_root_for_tab(tab) != root):
            return
        if not self.flush_root_documents(root):
            window.statusBar().showMessage("项目尚未全部保存；请先处理冲突或另存为。", 5000)
        window.readiness.invalidate()
        window.workspace.schedule()

    @property
    def root_save_pending(self):
        request = self._pending_root_save
        return bool(request is not None and (request[3] is None or not request[3].is_set()))

    def save_tab(self, tab: EditorTab, path: Path) -> bool:
        if self.writes_paused(tab):
            return False
        window = self.window
        old_path = tab.path
        old_manager = tab.manager
        self.cancel_save_timer(tab)
        if tab.external_conflict and old_path == path:
            window.statusBar().showMessage("外部文件冲突尚未确认；未覆盖磁盘文件。", 5000)
            return False
        try:
            if tab.recovery_pending and old_path == path and tab.recovery_base is not None:
                from app.core.project_checkpoint import _read_file
                scope = window.selected_project_scope or path.parent
                current, _ = _read_file(scope, path.relative_to(scope).as_posix())
                if current != tab.recovery_base:
                    tab.external_conflict = True
                    window.statusBar().showMessage("恢复副本已被外部修改；草稿保留，请另存为或重新审阅。", 6000)
                    return False
            text = tab.editor.toPlainText()
            path.parent.mkdir(parents=True, exist_ok=True)
            # Establish the buffer key once at save; do not follow the leaf.
            tab_path = path.parent.resolve() / path.name
            write_latex_text_atomic(path, text, encoding=tab.encoding)
        except UnicodeEncodeError:
            QMessageBox.warning(
                window,
                "保存失败",
                (
                    f"当前文件编码 {tab.encoding} 无法表示新输入的某些字符。\n"
                    "原文件未被覆盖；请撤销这些字符，或先将文件转换为 UTF-8。"
                ),
            )
            return False
        except (OSError, UnicodeError) as exc:
            QMessageBox.warning(window, "保存失败", str(exc))
            return False
        path = tab_path
        window.local_save_contents[path] = text
        # The atomic write is already known; do not rediscover our own save as
        # an external edit and replace the immediate preview with a new debounce.
        window.dependencies.remember_disk(path, text.encode(tab.encoding))
        tab.path = path
        tab.dirty = False
        tab.modified = False
        tab.external_conflict = False
        tab.recovery_pending = False
        tab.recovery_base = None
        if old_path != path:
            if tab.project_scope is None or not path.is_relative_to(tab.project_scope):
                scope = window.selected_project_scope
                tab.project_scope = scope if scope is not None and path.is_relative_to(scope) else path.parent
            if tab is window.current_tab():
                window.project_files.activate_tab_scope(tab)
        window._invalidate_include_cache()
        if tab.manager is None or old_path != path:
            tab.manager = window.create_compile_manager(path)
        if old_manager is not None and old_manager is not tab.manager:
            shared = any(
                other is not tab and other.manager is old_manager
                for other in window.tabs.values()
            )
            if not shared:
                window.compile.retire_manager(old_manager)
                window.compile.release_preview_assets(old_manager.root_file)
                if hasattr(window, "pdf_export"):
                    window.pdf_export.cancel_root(old_manager.root_file)
        if old_path and old_path != path:
            window.file_watcher.unwatch(old_path)
            self.release_save_echo(old_path)
        if old_path != path and tab is window.current_tab():
            # Save-As changed the compile root: bind the new root's record and
            # never leave the old root's PDF visible/exportable.
            window._sync_pdf_panel_to_active_root()
            window._sync_compile_indicators_to_active_root()
        window._set_tab_title(tab)
        window._watch_file(path)
        window._remember_recent_file(path)
        self.create_history_snapshot(path, text, "保存")
        # Saving can change disk-based root inference even when the immutable
        # editor text/revision is unchanged from the preceding graph request.
        window.dependencies.refresh_memberships(force=True)
        if old_path != path:
            window.project_panels.context_changed()
        window.workspace.schedule()
        if (tab is window.current_tab() and window.statusBar().currentMessage()
                in ("等待保存...", "等待输入暂停后自动编译...")):
            window.statusBar().showMessage("文档已保存；PDF 更新状态请看预览区。", 3000)
        return True

    # --- history snapshot ---------------------------------------------------

    def create_history_snapshot(self, path: Path, text: str, label: str) -> None:
        window = self.window
        try:
            snapshot = create_snapshot(path, text, label)
        except (OSError, ValueError) as exc:
            logger.warning("历史快照保存失败：%s", exc)
            return
        current = window.current_tab()
        if snapshot is not None and current is not None and current.path == path:
            window.project_panels.invalidate({"history"})

    # --- external change reload --------------------------------------------

    def reload_external_change(self, file_name: str) -> None:
        window = self.window
        raw = Path(file_name).expanduser().absolute()
        path = raw if window.dependencies.roots_for(raw) else raw.parent.resolve() / raw.name
        scope = window.selected_project_scope or path.parent
        if safe_project_input(scope, path) is None:
            window.dependencies.handle_external_change(path)
            return
        tab = window._tab_for_path(path)
        if not tab:
            window.dependencies.handle_external_change(path)
            return
        try:
            data = path.read_bytes()
            decoded = decode_latex_bytes(data, encoding=tab.encoding)
            disk_text = decoded.text
        except OSError as exc:
            window.statusBar().showMessage(f"外部修改读取失败：{exc}", 5000)
            self._external_conflict(tab, path)
            window._watch_file(path)
            return
        except LatexTextDecodeError:
            window.statusBar().showMessage(
                f"外部修改的编码与 {tab.encoding} 不一致；已保留当前编辑内容。",
                6000,
            )
            self._external_conflict(tab, path)
            window._watch_file(path)
            return
        # Qt exposes paragraph breaks as LF. Compare that view for save echoes
        # without rewriting the original file's CRLF/CR bytes or moving its cursor.
        editor_disk_text = disk_text.replace("\r\n", "\n").replace("\r", "\n")
        if editor_disk_text == tab.editor.toPlainText():
            tab.external_conflict = False
            window.dependencies.remember_disk(path, data)
            window._watch_file(path)
            return
        if editor_disk_text == window.local_save_contents.get(path):
            # The watcher woke up on our own save; the editor has moved on
            # since (more typing), so this is an echo, not an external edit.
            window.dependencies.remember_disk(path, data)
            window._watch_file(path)
            return
        if tab.modified or tab.editor.has_preedit():
            window.statusBar().showMessage(
                f"检测到外部修改：{path.name}；已保留当前本地编辑。", 6000
            )
            changed = window.dependencies.remember_disk(path, data)
            if changed or not tab.external_conflict:
                self._external_conflict(tab, path)
            window._watch_file(path)
            return
        self._replace_buffer_from_disk(tab, path, data, disk_text)
        root = window._compile_root_for_tab(tab)
        for affected in window.dependencies.roots_for(path) - {root}:
            window.dependencies.schedule_root(affected)
        purpose = automatic_build_purpose(
            enabled=window.auto_compile_action.isChecked(),
            authorized=root in window.compile_authorized_roots,
            fast_preview=window.preferences.fast_preview,
        )
        if purpose is None:
            return
        window.compile.compile_current(purpose=purpose, user_initiated=False,
                                       _tab_id=id(tab.editor), _reason="外部修改")

    def _replace_buffer_from_disk(self, tab, path, data, disk_text):
        window = self.window
        captured_state = editor_view_state.capture(tab.editor)
        try:
            self.cancel_save_timer(tab)
            tab.dirty = False
            tab.pending_compile_after_save = False
            tab.editor.blockSignals(True)
            tab.editor.setPlainText(disk_text)
            editor_view_state.restore(tab.editor, captured_state)
        finally:
            tab.editor.blockSignals(False)
            window._watch_file(path)
        # setPlainText above ran with signals blocked, so mark the root's PDF
        # stale explicitly: the displayed PDF no longer matches the new source.
        window._invalidate_include_cache()
        window._mark_source_edited(tab)
        tab.external_conflict = False
        window.dependencies.remember_disk(path, data)
        window.dependencies.refresh_memberships()
        window.word_counts.schedule()
        window.project_panels.source_changed(tab)
        if tab is window.current_tab():
            window._update_pdf_action_state()

    def _external_conflict(self, tab: EditorTab, path: Path) -> None:
        window = self.window
        self.cancel_save_timer(tab)
        tab.pending_compile_after_save = False
        tab.external_conflict = True
        roots = set(window.dependencies.roots_for(path))
        root = window._compile_root_for_tab(tab)
        if root is not None:
            roots.add(root)
        window.dependencies.invalidate_roots(roots)
        window.word_counts.schedule()
