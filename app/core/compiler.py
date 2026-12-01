from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from enum import Enum
from itertools import count
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Callable
from uuid import uuid4

from app.core.latex_tools import LaTeXEngine, LaTeXToolchain, detect_toolchain
from app.core.log_parser import LaTeXError, parse_latex_errors, parse_log_file, parse_reference_warnings
from app.core.build_evidence import BuildInputEvidence, capture_compile_inputs, finish_compile_inputs
from app.core.build_tool_versions import BuildToolVersions, capture_tool_versions
from app.core.file_observation import file_signature
from app.core.pdf_identity import PdfContentIdentity, capture_pdf_identity
from app.core.paths import (
    build_dir_for,
    built_log_for,
    built_pdf_for,
    normalize_path,
    preview_build_dir_for,
)
from app.core.process_env import latex_subprocess_env
from app.core.macos_compiler_sandbox import macos_sandbox_launch
from app.core.project_dependencies import read_project_bytes, read_recorder_dependencies, safe_project_input
from app.core.warm_preview import PreviewArtifacts, WarmCancelled, WarmPreview, WarmTimeout, prepare_include_directories


logger = logging.getLogger(__name__)

# Shared across managers so two tabs compiling the same root still get
# strictly ordered build ids; the GUI uses them to drop late stale results.
_BUILD_IDS = count(1)
PREVIEW_TIMEOUT_SECONDS = 120.0
FINAL_TIMEOUT_SECONDS = 300.0


class CompileOutcome(Enum):
    SUCCESS = "success"
    STOPPED = "stopped"
    TIMEOUT = "timeout"
    TOOLCHAIN_MISSING = "toolchain_missing"
    ROOT_FILE_MISSING = "root_file_missing"
    PROCESS_START_FAILED = "process_start_failed"
    LATEX_ERROR = "latex_error"
    OUTPUT_MISSING = "output_missing"
    INTERNAL_ERROR = "internal_error"


class BuildPurpose(str, Enum):
    PREVIEW = "preview"
    FINAL = "final"


@dataclass(frozen=True)
class CompileJobKey:
    root_file: Path
    output_dir: Path
    purpose: BuildPurpose
    engine: LaTeXEngine
    toolchain: LaTeXToolchain
    restricted_io: bool
    source_revision: int
    dependency_generation: int


@dataclass(frozen=True)
class _CompileRequest:
    key: CompileJobKey
    deadline: float
    cancel_generation: int
    sequence: int


@dataclass(frozen=True)
class PreviewPreparation:
    overlay_dir: Path | None = None
    fidelity: str = "original_fallback"
    manifest_digest: str | None = None
    asset_paths: tuple[Path, ...] = ()
    message: str = ""


@dataclass(frozen=True)
class CompileResult:
    root_file: Path
    output_dir: Path
    pdf_file: Path
    log_file: Path
    command: list[str]
    returncode: int
    stdout: str
    stderr: str
    duration_seconds: float
    outcome: CompileOutcome
    errors: list[LaTeXError] = field(default_factory=list)
    build_id: int = 0
    purpose: BuildPurpose = BuildPurpose.FINAL
    preview_fidelity: str | None = None
    preview_manifest_digest: str | None = None
    preview_asset_paths: tuple[Path, ...] = ()
    job_key: CompileJobKey | None = None
    recorder_inputs: tuple[Path, ...] | None = None
    input_evidence: BuildInputEvidence | None = None
    warnings: tuple[LaTeXError, ...] = ()
    log_complete: bool = False
    tool_versions: BuildToolVersions | None = None
    pdf_identity: PdfContentIdentity | None = None

    @property
    def ok(self) -> bool:
        return self.outcome is CompileOutcome.SUCCESS and _pdf_is_valid(self.pdf_file)

    @property
    def combined_output(self) -> str:
        return "\n".join(part for part in (self.stdout, self.stderr) if part)


def _pdf_is_valid(pdf_file: Path) -> bool:
    try:
        return pdf_file.exists() and pdf_file.stat().st_size > 0
    except OSError:
        return False


StartedCallback = Callable[[Path, int], None]
FinishedCallback = Callable[[CompileResult], None]
PreviewPreparer = Callable[[Path, Path], PreviewPreparation]


class CompileManager:
    def __init__(
        self,
        root_file: str | Path,
        *,
        toolchain: LaTeXToolchain | None = None,
        output_dir: str | Path | None = None,
        engine: LaTeXEngine | str = LaTeXEngine.AUTO,
        debounce_ms: int = 700,
        on_started: StartedCallback | None = None,
        on_finished: FinishedCallback | None = None,
        preview_preparer: PreviewPreparer | None = None,
        metrics_hook: Callable[[str, str], None] | None = None,
        restricted_io: bool = False,
        project_scope: str | Path | None = None,
    ) -> None:
        self.root_file = normalize_path(root_file)
        self.output_dir = normalize_path(output_dir) if output_dir else build_dir_for(self.root_file)
        self.toolchain = toolchain or detect_toolchain()
        self.engine = LaTeXEngine(engine)
        self.debounce_ms = debounce_ms
        self.on_started = on_started
        self.on_finished = on_finished
        self.preview_preparer = preview_preparer
        self.metrics_hook = metrics_hook
        self.restricted_io = restricted_io
        self.project_scope = normalize_path(project_scope) if project_scope else self.root_file.parent
        self._timer: threading.Timer | None = None
        self._timer_generation = 0
        self._lock = threading.Lock()
        self._running = False
        self._launch_count = 0
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._retired = False
        self._scheduled_purpose: BuildPurpose | None = None
        self._pending_purpose: BuildPurpose | None = None
        self._active_purpose: BuildPurpose | None = None
        self._process: subprocess.Popen[str] | None = None
        self._stop_requested = False
        self._cancel_generation = 0
        self._request_sequence = 0
        self._source_revision = 0
        self._dependency_generation = 0
        self._scheduled_request: _CompileRequest | None = None
        self._pending_request: _CompileRequest | None = None
        self._active_job_key: CompileJobKey | None = None
        self._interactive_preview = False
        self._preview_overlay: Path | None = None
        self._last_preview_search: tuple[Path | None, str | None] | None = None
        self._warm: WarmPreview | None = None
        self._warm_workers: set[WarmPreview] = set()
        self._interactive_root = self.root_file
        self._interactive_output = self.preview_output_dir / ("work-" + uuid4().hex)
        self._workspace_lock = threading.Lock()
        self._workspace_id: tuple[int, int] | None = None
        self._retire_cleanup_started = False
        self._retire_cleanup_done = threading.Event()
        self._preview_artifacts: PreviewArtifacts | None = None
        self._reader_artifacts: dict[Path, PreviewArtifacts] = {}
        self._reader_counts: dict[Path, int] = {}
        self._last_successful_preview: Path | None = None

    def set_interactive_preview(self, enabled: bool) -> None:
        with self._lock:
            self._interactive_preview = enabled
            if enabled:
                self._prewarm_locked()
            else:
                self._discard_warm_locked()

    def prewarm_preview(self) -> None:
        """Schedule standby preparation without inspecting files on the caller."""
        with self._lock:
            self._prewarm_locked()

    def _prewarm_locked(self) -> None:
        if (not self._interactive_preview or self._retired or self._running or self._stop_requested
                or any(worker.draining_job for worker in self._warm_workers)):
            return
        eligible = (self.root_file == self._interactive_root and self.engine is LaTeXEngine.XELATEX and not self.restricted_io
                    and self.toolchain.xelatex and self.toolchain.latexmk)
        if self._warm is not None:
            if (eligible and self._warm.root == self.root_file and self._warm.toolchain == self.toolchain
                    and self._warm.overlay == self._preview_overlay):
                return
            self._discard_warm_locked()
        if eligible:
            worker = WarmPreview(self.root_file, self._interactive_output, self._prepare_workspace,
                                 self.toolchain, self._preview_overlay,
                                 self._signal_process_tree, self._warm_finished)
            self._warm_workers.add(worker)
            self._warm = worker
            worker.start()

    def _discard_warm_locked(self) -> None:
        if self._warm is not None:
            self._warm.cancel()
            self._warm = None

    def _warm_finished(self, worker: WarmPreview) -> None:
        with self._lock:
            self._warm_workers.discard(worker)
            if self._warm is worker:
                self._warm = None
            if not self._warm_workers and not self._running and not self._launch_count:
                self._stop_requested = False
            if self._pending_request is not None and not self._stop_requested:
                self._drain_locked()
            self._retire_workspace_locked()

    def _prepare_workspace(self) -> None:
        path = self._interactive_output
        with self._workspace_lock:
            if safe_project_input(self._interactive_root.parent, path, allow_internal=True) != path:
                raise PermissionError("Invalid interactive preview workspace")
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                path.mkdir(mode=0o700)
            except FileExistsError:
                existing = path.stat()
                if self._workspace_id != (existing.st_dev, existing.st_ino):
                    raise PermissionError("Interactive preview workspace was replaced")
            else:
                created = path.stat()
                self._workspace_id = (created.st_dev, created.st_ino)

    def _retire_workspace_locked(self) -> None:
        if (not self._retired or self._retire_cleanup_started or self._warm_workers
                or self._running or self._launch_count):
            return
        self._retire_cleanup_started = True
        if self._workspace_id is None:
            self._retire_cleanup_done.set()
            return

        def remove_workspace() -> None:
            path = self._interactive_output
            try:
                current = path.lstat()
                if (self._workspace_id == (current.st_dev, current.st_ino)
                        and safe_project_input(self._interactive_root.parent, path, allow_internal=True) == path):
                    shutil.rmtree(path)
            except FileNotFoundError:
                pass  # Clean Cache may already have removed this workspace.
            except OSError:
                logger.warning("Could not remove retired interactive preview workspace", exc_info=True)
            finally:
                self._retire_cleanup_done.set()

        threading.Thread(target=remove_workspace, daemon=True).start()

    def retain_preview_pdf(self, path: str | Path) -> Callable[[], None] | None:
        """Pin a reader pair before opening it; release after switching or clearing."""
        path = Path(path)
        with self._lock:
            if path not in self._reader_artifacts:
                if (path.parent.name.startswith("result-") and path.parent.parent.name == "build"
                        and path.parent.parent.parent.parent.name == "preview"
                        and path.parent.parent.parent.parent.parent.name == ".icstex"):
                    return None  # Superseded, or published by a different manager.
                return lambda: None  # Ordinary PDF, outside our retention policy.
            if (self._retired or self._preview_artifacts is not self._reader_artifacts[path]
                    or not self._reader_artifacts[path].intact()):
                return None
            self._reader_counts[path] = self._reader_counts.get(path, 0) + 1
        released = False

        def release() -> None:
            nonlocal released
            with self._lock:
                if released:
                    return
                released = True
                self._reader_counts[path] -= 1
                obsolete = self._unreferenced_locked(path)
            if obsolete is not None:
                obsolete.discard()

        return release

    def _unreferenced_locked(self, path: Path) -> PreviewArtifacts | None:
        if self._reader_counts.get(path) or (self._preview_artifacts and self._preview_artifacts.pdf == path):
            return None
        self._reader_counts.pop(path, None)
        return self._reader_artifacts.pop(path, None)

    def _replace_latest_locked(self, artifacts: PreviewArtifacts | None) -> PreviewArtifacts | None:
        previous, self._preview_artifacts = self._preview_artifacts, artifacts
        if artifacts is not None:
            self._reader_artifacts[artifacts.pdf] = artifacts
        return self._unreferenced_locked(previous.pdf) if previous is not None else None

    @property
    def pdf_file(self) -> Path:
        return built_pdf_for(self.root_file, self.output_dir)

    @property
    def log_file(self) -> Path:
        return built_log_for(self.root_file, self.output_dir)

    @property
    def preview_output_dir(self) -> Path:
        return preview_build_dir_for(self.root_file)

    def output_dir_for(self, purpose: BuildPurpose | str) -> Path:
        selected = BuildPurpose(purpose)
        return self.preview_output_dir if selected is BuildPurpose.PREVIEW else self.output_dir

    def pdf_file_for(self, purpose: BuildPurpose | str) -> Path:
        if BuildPurpose(purpose) is BuildPurpose.PREVIEW and self._last_successful_preview is not None:
            return self._last_successful_preview
        return built_pdf_for(self.root_file, self.output_dir_for(purpose))

    def log_file_for(self, purpose: BuildPurpose | str) -> Path:
        return built_log_for(self.root_file, self.output_dir_for(purpose))

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def is_busy(self) -> bool:
        """Whether a worker has launched or a compile is currently running."""
        return not self._idle_event.is_set()

    @property
    def is_scheduled(self) -> bool:
        with self._lock:
            return self._scheduled_request is not None or self._pending_request is not None

    @property
    def is_retired(self) -> bool:
        with self._lock:
            return self._retired

    @property
    def active_purpose(self) -> BuildPurpose:
        with self._lock:
            return self._active_purpose or BuildPurpose.FINAL

    @property
    def active_job_key(self) -> CompileJobKey | None:
        with self._lock:
            return self._active_job_key

    def set_input_revision(self, source_revision: int, dependency_generation: int = 0) -> None:
        with self._lock:
            self._source_revision = source_revision
            self._dependency_generation = dependency_generation

    def _request_locked(self, purpose: BuildPurpose, deadline: float) -> _CompileRequest:
        self._request_sequence += 1
        output = self.output_dir_for(purpose)
        if (purpose is BuildPurpose.PREVIEW and self._interactive_preview and self.root_file == self._interactive_root and not self.restricted_io
                and self.engine is LaTeXEngine.XELATEX and self.toolchain.xelatex and self.toolchain.latexmk):
            output = self._interactive_output
        return _CompileRequest(
            CompileJobKey(
                self.root_file, output, purpose, self.engine,
                self.toolchain, self.restricted_io, self._source_revision,
                self._dependency_generation,
            ),
            deadline, self._cancel_generation, self._request_sequence,
        )

    def _merge_request_locked(self, request: _CompileRequest) -> _CompileRequest:
        purpose = request.key.purpose
        for previous in (self._scheduled_purpose, self._pending_purpose):
            purpose = self._merge_purpose(previous, purpose)
        for previous in (self._scheduled_request, self._pending_request):
            if previous is not None and previous.sequence > request.sequence:
                request = previous
        if purpose is request.key.purpose:
            return request
        return replace(request, key=replace(
            request.key, purpose=purpose, output_dir=self.output_dir_for(purpose),
        ))

    def _clear_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = None
        self._timer_generation += 1
        self._scheduled_request = None
        self._scheduled_purpose = None

    def _queue_locked(self, request: _CompileRequest) -> None:
        self._pending_request = request
        self._pending_purpose = request.key.purpose

    def _output_draining_locked(self, request: _CompileRequest) -> bool:
        return any(worker.draining_job and worker.output == request.key.output_dir
                   for worker in self._warm_workers)

    def _clear_pending_locked(self) -> None:
        self._pending_request = None
        self._pending_purpose = None

    def _arm_locked(self, request: _CompileRequest) -> None:
        self._clear_pending_locked()
        self._clear_timer_locked()
        self._scheduled_request = request
        self._scheduled_purpose = request.key.purpose
        generation = self._timer_generation
        self._timer = threading.Timer(
            max(0.0, request.deadline - time.monotonic()),
            lambda: self._fire_scheduled_compile(generation, request.key.purpose),
        )
        self._timer.daemon = True
        self._timer.start()

    def _launch_locked(self, request: _CompileRequest) -> None:
        self._clear_pending_locked()
        self._launch_count += 1
        self._idle_event.clear()
        threading.Thread(target=self._run_async, args=(request,), daemon=True).start()

    def _drain_locked(self) -> None:
        if self._running or self._launch_count:
            return
        request = self._pending_request
        if request is not None and self._output_draining_locked(request):
            self._idle_event.set()
            return
        self._clear_pending_locked()
        if request is not None and not self._retired and not self._stop_requested:
            self._arm_locked(request)
        self._stop_requested = False
        self._idle_event.set()
        self._retire_workspace_locked()

    def schedule_compile(
        self,
        reason: str = "change",
        purpose: BuildPurpose | str = BuildPurpose.FINAL,
    ) -> None:
        selected = BuildPurpose(purpose)
        with self._lock:
            if self._retired:
                return
            request = self._merge_request_locked(self._request_locked(
                selected, time.monotonic() + self.debounce_ms / 1000,
            ))
            selected = request.key.purpose
            if self._running or self._launch_count or self._output_draining_locked(request):
                self._clear_timer_locked()
                self._queue_locked(self._merge_request_locked(request))
            else:
                self._arm_locked(request)
        self._log(f"已安排{self._purpose_label(selected)}：{reason}")

    def compile_async(self, purpose: BuildPurpose | str = BuildPurpose.FINAL) -> None:
        selected = BuildPurpose(purpose)
        with self._lock:
            if self._retired:
                return
            request = self._merge_request_locked(self._request_locked(selected, time.monotonic()))
            self._clear_timer_locked()
            if self._running or self._launch_count or self._output_draining_locked(request):
                self._queue_locked(request)
            else:
                self._launch_locked(request)

    def _fire_scheduled_compile(self, generation: int, purpose: BuildPurpose) -> None:
        with self._lock:
            if self._retired or generation != self._timer_generation:
                return
            request = self._scheduled_request
            self._clear_timer_locked()
            if request is None or request.cancel_generation != self._cancel_generation:
                return
            if self._running or self._launch_count or self._output_draining_locked(request):
                self._queue_locked(self._merge_request_locked(request))
            else:
                self._launch_locked(request)

    def _run_async(self, request: _CompileRequest) -> None:
        purpose = request.key.purpose
        if self.metrics_hook is not None:
            self.metrics_hook("start", purpose.value)
        try:
            timeout = PREVIEW_TIMEOUT_SECONDS if purpose is BuildPurpose.PREVIEW else FINAL_TIMEOUT_SECONDS
            self.compile_now(purpose, timeout_seconds=timeout, _request=request)
        finally:
            if self.metrics_hook is not None:
                self.metrics_hook("finish", purpose.value)
            with self._lock:
                self._launch_count = max(0, self._launch_count - 1)
                self._drain_locked()

    def compile_now(
        self,
        purpose: BuildPurpose | str = BuildPurpose.FINAL,
        *,
        timeout_seconds: float | None = FINAL_TIMEOUT_SECONDS,
        _request: _CompileRequest | None = None,
    ) -> CompileResult | None:
        selected = BuildPurpose(purpose)
        with self._lock:
            request = _request or self._merge_request_locked(
                self._request_locked(selected, time.monotonic())
            )
            if (
                self._retired or self._stop_requested
                or request.cancel_generation != self._cancel_generation
            ):
                return None
            selected = request.key.purpose
            if self._running or self._output_draining_locked(request):
                self._queue_locked(self._merge_request_locked(request))
                self._log(f"编译正在进行；已排队一次{self._purpose_label(self._pending_purpose)}。")
                return None
            if _request is None:
                self._clear_timer_locked()
                self._clear_pending_locked()
            self._running = True
            self._active_purpose = selected
            self._active_job_key = request.key
            self._stop_requested = False
            self._idle_event.clear()

        build_id = next(_BUILD_IDS)
        interactive = selected is BuildPurpose.PREVIEW and request.key.output_dir == self._interactive_output
        deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        successful = False
        try:
            if self.on_started:
                self.on_started(self.root_file, build_id)
            before = None
            if selected is BuildPurpose.FINAL:
                previous = read_recorder_dependencies(
                    request.key.output_dir / f"{self.root_file.stem}.fls",
                    root=self.root_file, scope=self.project_scope,
                )
                before = capture_compile_inputs(self.root_file, self.project_scope,
                                                tuple(previous.paths) if previous else ())
            result = self._run_compile(build_id, selected, timeout_seconds=timeout_seconds)
            # Read the recorder before another job can overwrite the same FLS.
            recorder = None
            if result.ok:
                inputs = read_recorder_dependencies(
                    result.output_dir / f"{self.root_file.stem}.fls",
                    root=self.root_file, scope=self.project_scope,
                )
                if inputs is not None:
                    recorder = tuple(sorted(inputs.paths))
            pdf_signature = file_signature(result.pdf_file) if result.ok else None
            evidence = (finish_compile_inputs(before, self.root_file, self.project_scope,
                                              recorder or (), result.pdf_file if result.ok else None)
                        if before is not None else None)
            identity = None
            if result.ok and not interactive:
                identity = (capture_pdf_identity(result.pdf_file, self.project_scope,
                    observation=evidence.pdf, observed_from=pdf_signature) if evidence and evidence.pdf else
                    capture_pdf_identity(result.pdf_file, self.project_scope))
            versions = (capture_tool_versions(result.stdout, request.key.engine,
                                              via_latexmk=bool(request.key.toolchain.latexmk))
                        if selected is BuildPurpose.FINAL else None)
            result = replace(result, job_key=request.key, recorder_inputs=recorder,
                             input_evidence=evidence, tool_versions=versions, pdf_identity=identity)
            if interactive:
                result = self._finish_interactive(result, deadline)
            elif selected is BuildPurpose.PREVIEW and result.ok:
                with self._lock:
                    self._last_successful_preview = result.pdf_file
                    obsolete = self._replace_latest_locked(None)
                if obsolete is not None:
                    obsolete.discard()
            successful = result.outcome is CompileOutcome.SUCCESS
            callback = self.on_finished
            if callback is not None:
                if not interactive:
                    callback(result)
                else:
                    # A notification error after publication cannot roll back
                    # the accepted reader or turn this build into a failure.
                    try:
                        callback(result)
                    except Exception:
                        logger.exception("Interactive preview completion callback failed")
            return result
        except Exception as exc:  # noqa: BLE001 - must never crash the Qt loop
            logger.exception("编译过程发生内部错误")
            result = self._simple_result(
                build_id,
                CompileOutcome.INTERNAL_ERROR,
                returncode=1,
                stderr=f"ICSTeX 处理编译结果时发生错误：{exc}",
                purpose=selected,
            )
            result = replace(result, job_key=request.key)
            if self.on_finished:
                self.on_finished(result)
            return result
        finally:
            with self._lock:
                self._running = False
                self._active_purpose = None
                self._active_job_key = None
                self._drain_locked()
                if not successful:
                    self._discard_warm_locked()
                    if interactive:
                        self._last_preview_search = None
                elif request.cancel_generation == self._cancel_generation:
                    self._prewarm_locked()

    def _finish_interactive(self, result: CompileResult, deadline: float | None) -> CompileResult:
        previous = self.pdf_file_for(BuildPurpose.PREVIEW)
        if not result.ok:
            return replace(result, pdf_file=previous)
        with self._lock:
            latest = self._preview_artifacts
        artifacts = PreviewArtifacts.capture(result.pdf_file, latest)
        with ExitStack() as cleanup:
            if artifacts is not latest:
                cleanup.callback(artifacts.discard)
            identity = capture_pdf_identity(artifacts.pdf, self.project_scope)
            # Publishing the reader path is the commit point. No TeX process
            # or other manager writes it. Stop wins until this lock is taken.
            with self._lock:
                if self._stop_requested or self._retired:
                    return replace(result, outcome=CompileOutcome.STOPPED, returncode=-15,
                                   pdf_file=previous, stderr="快速预览已停止。")
                if deadline is not None and time.monotonic() >= deadline:
                    return replace(result, outcome=CompileOutcome.TIMEOUT, returncode=-15,
                                   pdf_file=previous, stderr="快速预览超时。")
                published = replace(result, pdf_file=artifacts.pdf, pdf_identity=identity)
                obsolete = self._replace_latest_locked(artifacts)
                self._last_successful_preview = artifacts.pdf
                cleanup.pop_all()
        if obsolete is not None:
            obsolete.discard()
        return published

    def discard_pending_preview(self) -> bool:
        """Drop obsolete automatic work while preserving an active job or queued FINAL."""
        with self._lock:
            removed = False
            if self._scheduled_purpose is BuildPurpose.PREVIEW:
                self._clear_timer_locked()
                removed = True
            if self._pending_purpose is BuildPurpose.PREVIEW:
                self._clear_pending_locked()
                removed = True
            return removed

    def cancel_pending(self) -> None:
        with self._lock:
            self._cancel_pending_locked()

    def _cancel_pending_locked(self) -> None:
        self._clear_timer_locked()
        self._cancel_generation += 1
        self._pending_request = None
        self._pending_purpose = None

    def stop_current(self, timeout: float = 1.5) -> bool:
        """Request cancellation and wait at most ``timeout`` for worker exit."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._lock:
            self._cancel_pending_locked()
            busy = self._running or self._launch_count > 0
            has_warm = bool(self._warm_workers)
            for worker in self._warm_workers:
                worker.cancel()
            self._warm = None
            if not (busy or has_warm):
                return False
            self._stop_requested = True
            process = self._process
        if process is not None:
            remaining = max(0.0, deadline - time.monotonic())
            self._signal_process_tree(process, force=False, budget=remaining)
            # Reserve time for hard termination AND worker/pipe cleanup. Waiting
            # out the entire deadline before kill() can never confirm completion.
            grace = min(remaining / 2, max(0.0, deadline - time.monotonic()))
            if self.wait_until_idle(grace):
                return True
            self._signal_process_tree(process, force=True,
                                      budget=max(0.0, deadline - time.monotonic()))
        return self.wait_until_idle(max(0.0, deadline - time.monotonic()))

    @staticmethod
    def _signal_process_tree(process: subprocess.Popen[str], *, force: bool, budget: float) -> None:
        """Signal only our isolated compile tree; the idle event proves completion."""
        pid = getattr(process, "pid", None)
        if isinstance(pid, int) and os.name != "nt":
            try:
                # Popen creates a session whose PGID is pid. Do not use getpgid:
                # the leader may have exited while a child still holds a pipe.
                os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
                return
            except ProcessLookupError:
                return  # No remaining members of our group.
            except OSError:
                pass
        elif isinstance(pid, int) and os.name == "nt" and budget > 0:
            try:
                # Kill the tree before its parent disappears. terminate() alone
                # loses the ancestry needed by taskkill and can orphan engines.
                result = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=budget, check=False, creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if result.returncode == 0:
                    return
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            (process.kill if force else process.terminate)()
        except OSError:
            pass  # Exit races are expected; never turn this into an idle claim.

    def wait_until_idle(self, timeout: float = 1.5) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        if not self._idle_event.wait(max(0.0, timeout)):
            return False
        with self._lock:
            draining = self._warm_workers - {self._warm}
            retired = self._retired
        if not all(worker.done.wait(max(0.0, deadline - time.monotonic())) for worker in draining):
            return False
        return not retired or self._retire_cleanup_done.wait(max(0.0, deadline - time.monotonic()))

    def retire(self, timeout: float = 1.5) -> bool:
        """Permanently reject new work and suppress callbacks from this manager."""
        with self._lock:
            self._retired = True
            self.on_started = None
            self.on_finished = None
            obsolete = self._replace_latest_locked(None)
            self._retire_workspace_locked()
        if obsolete is not None:
            obsolete.discard()
        deadline = time.monotonic() + max(0.0, timeout)
        stopped = self.stop_current(timeout)
        return stopped or self.wait_until_idle(max(0.0, deadline - time.monotonic()))

    def _run_compile(
        self,
        build_id: int,
        purpose: BuildPurpose,
        *,
        timeout_seconds: float | None = None,
    ) -> CompileResult:
        start = time.perf_counter()
        key = self.active_job_key
        toolchain = key.toolchain if key is not None else self.toolchain
        engine = key.engine if key is not None else self.engine
        restricted_io = key.restricted_io if key is not None else self.restricted_io
        project_scope = self.project_scope
        output_dir = key.output_dir if key is not None else self.output_dir_for(purpose)
        if purpose is BuildPurpose.PREVIEW and output_dir == self._interactive_output:
            self._prepare_workspace()
        else:
            output_dir.mkdir(parents=True, exist_ok=True)
        pdf_file = built_pdf_for(self.root_file, output_dir)
        log_file = built_log_for(self.root_file, output_dir)

        if not self.root_file.exists():
            return self._simple_result(
                build_id,
                CompileOutcome.ROOT_FILE_MISSING,
                returncode=2,
                stderr=f"根 LaTeX 文件不存在：{self.root_file}",
                purpose=purpose,
            )

        if not toolchain.supports_engine(engine):
            return self._simple_result(
                build_id,
                CompileOutcome.TOOLCHAIN_MISSING,
                returncode=127,
                stderr=self._missing_engine_message(toolchain, engine),
                purpose=purpose,
            )

        preparation = PreviewPreparation()
        if purpose is BuildPurpose.PREVIEW and self.preview_preparer is not None:
            try:
                # Asset preparation is scoped to the logical preview build.
                preparation = self.preview_preparer(self.root_file, self.preview_output_dir)
                if preparation.message:
                    self._log(preparation.message)
            except Exception as exc:  # noqa: BLE001 - preview safely uses originals
                self._log(f"快速预览代理准备失败，已回退原图：{exc}")

        with self._lock:
            stop_requested = self._stop_requested or self._retired
        if stop_requested:
            return self._simple_result(
                build_id,
                CompileOutcome.STOPPED,
                returncode=-15,
                stderr="编译已在准备阶段停止。",
                duration_seconds=time.perf_counter() - start,
                purpose=purpose,
            )

        command_root = self.root_file
        command_output = output_dir
        if restricted_io:
            command_root = Path(os.path.relpath(self.root_file, self.root_file.parent))
            command_output = Path(os.path.relpath(output_dir, self.root_file.parent))
        command = toolchain.compile_command(command_root, command_output, engine)
        preview_search = (preparation.overlay_dir, preparation.manifest_digest)
        if (purpose is BuildPurpose.PREVIEW and engine is LaTeXEngine.XELATEX
                and toolchain.latexmk and not restricted_io):
            # Lossless fast compression: preview latency matters more than a
            # slightly smaller temporary PDF. FINAL retains the driver defaults.
            command[1:1] = ["-e", '$xdvipdfmx = "xdvipdfmx -E -z 1 -o %D %O %S";']
            # A different TEXINPUTS/manifest can shadow a recorded input
            # without changing that file. latexmk cannot infer this from FLS.
            with self._lock:
                interactive = output_dir == self._interactive_output
                search_changed = self._last_preview_search != preview_search
            if interactive:
                prepare_include_directories(self.root_file, output_dir)
                if search_changed and (output_dir / f"{self.root_file.stem}.fdb_latexmk").is_file():
                    command.insert(1, "-g")
        if purpose is BuildPurpose.FINAL and toolchain.latexmk:
            # A cache hit cannot bind the current input hashes to its old PDF.
            # Re-run all rules without cleaning; PREVIEW remains incremental.
            command.insert(1, "-g")
        self._log("运行命令：" + " ".join(command))
        timed_out = False
        sandbox_context = ExitStack()
        try:
            environment = self._compile_environment(preparation.overlay_dir, restricted_io=restricted_io)
            if restricted_io and sys.platform == "darwin":
                launch = sandbox_context.enter_context(macos_sandbox_launch(
                    command, toolchain=toolchain, engine=engine,
                    project_scope=project_scope, root_file=self.root_file,
                    output_dir=output_dir, overlay_dir=preparation.overlay_dir,
                ))
                command, environment = launch.command, launch.environment
            popen_kwargs: dict[str, object] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "cwd": self.root_file.parent,
                "env": environment,
            }
            if restricted_io and sys.platform == "darwin":
                popen_kwargs.update(stdin=subprocess.DEVNULL, close_fds=True)
            warm = None
            eligible = (purpose is BuildPurpose.PREVIEW and not restricted_io
                        and engine is LaTeXEngine.XELATEX and command[0] == toolchain.latexmk
                        and "-norc" in command and "-xelatex" in command and command[-1] == str(self.root_file)
                        and output_dir == self._interactive_output
                        and (key is None or key.root_file == self.root_file))
            with self._lock:
                stop_requested = self._stop_requested or self._retired
                if purpose is BuildPurpose.PREVIEW:
                    self._preview_overlay = preparation.overlay_dir
                    if self._warm is not None:
                        if (eligible and self._warm.root == self.root_file
                                and self._warm.toolchain == toolchain and self._warm.overlay == preparation.overlay_dir):
                            # Opt-out only disposes standby. Stop/retire still own
                            # the claimed pair through _warm_workers until reaped.
                            warm, self._warm = self._warm, None
                        else:
                            self._discard_warm_locked()
            if stop_requested:
                return self._simple_result(
                    build_id, CompileOutcome.STOPPED, returncode=-15,
                    stderr="编译已在准备阶段停止。", purpose=purpose,
                    duration_seconds=time.perf_counter() - start,
                )
            deadline = None if timeout_seconds is None else start + timeout_seconds
            execution = None
            if warm is not None:
                remaining = None if deadline is None else max(0.0, deadline - time.perf_counter())
                execution = warm.run(command, environment, remaining)
            if execution is not None:
                command, returncode = execution.command, execution.returncode
                stdout, stderr = execution.stdout, ""
            else:
                remaining = None if deadline is None else max(0.0, deadline - time.perf_counter())
                if remaining == 0:
                    return self._simple_result(
                        build_id, CompileOutcome.TIMEOUT, returncode=-15,
                        stderr="编译准备超时，未启动编译器。", purpose=purpose,
                        duration_seconds=time.perf_counter() - start,
                    )
                with self._lock:
                    if self._stop_requested or self._retired:
                        raise WarmCancelled
                if os.name == "nt":
                    popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
                else:
                    popen_kwargs["start_new_session"] = True
                process = subprocess.Popen(command, **popen_kwargs)
                with self._lock:
                    self._process = process
                    stop_requested = self._stop_requested or self._retired
                if stop_requested:
                    self._signal_process_tree(process, force=True, budget=1.0)
                if remaining is None:
                    stdout, stderr = process.communicate()
                else:
                    try:
                        stdout, stderr = process.communicate(timeout=remaining)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        self._terminate_process(process)
                        stdout, stderr = process.communicate()
                returncode = process.returncode
        except WarmCancelled:
            return self._simple_result(
                build_id, CompileOutcome.STOPPED, returncode=-15, stderr="编译已在准备或执行阶段停止。",
                purpose=purpose, duration_seconds=time.perf_counter() - start,
            )
        except WarmTimeout:
            return self._simple_result(
                build_id, CompileOutcome.TIMEOUT, returncode=-15, stderr="编译超时，已请求终止进程。",
                purpose=purpose, duration_seconds=time.perf_counter() - start,
            )
        except OSError as exc:
            duration = time.perf_counter() - start
            return self._simple_result(
                build_id,
                CompileOutcome.PROCESS_START_FAILED,
                command=command,
                returncode=126,
                stderr=str(exc),
                duration_seconds=duration,
                purpose=purpose,
            )
        finally:
            sandbox_context.close()
            with self._lock:
                self._process = None
        with self._lock:
            stop_requested = self._stop_requested or self._retired

        if stop_requested:
            stderr = "\n".join(part for part in (stderr, "编译已停止。") if part)

        duration = time.perf_counter() - start
        combined = "\n".join(part for part in (stdout, stderr) if part)
        errors = parse_log_file(log_file, self.root_file.parent) or parse_latex_errors(combined, self.root_file.parent)
        try:
            log_text = read_project_bytes(log_file, self.project_scope, allow_internal=True).decode("utf-8", errors="replace")
            log_complete = True
        except (OSError, ValueError):
            log_text, log_complete = combined, False

        if timed_out:
            stderr = "\n".join(part for part in (stderr, "编译超时，已终止进程。") if part)
            outcome = CompileOutcome.TIMEOUT
        elif stop_requested:
            outcome = CompileOutcome.STOPPED
        elif returncode != 0 or errors:
            outcome = CompileOutcome.LATEX_ERROR
        elif not _pdf_is_valid(pdf_file):
            outcome = CompileOutcome.OUTPUT_MISSING
        else:
            outcome = CompileOutcome.SUCCESS

        if purpose is BuildPurpose.PREVIEW and output_dir == self._interactive_output:
            with self._lock:
                self._last_preview_search = preview_search if outcome is CompileOutcome.SUCCESS else None

        return CompileResult(
            root_file=self.root_file,
            output_dir=output_dir,
            pdf_file=pdf_file,
            log_file=log_file,
            command=command,
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            duration_seconds=duration,
            outcome=outcome,
            errors=errors,
            build_id=build_id,
            purpose=purpose,
            warnings=parse_reference_warnings(log_text),
            log_complete=log_complete,
            preview_fidelity=preparation.fidelity if purpose is BuildPurpose.PREVIEW else None,
            preview_manifest_digest=(
                preparation.manifest_digest if purpose is BuildPurpose.PREVIEW else None
            ),
            preview_asset_paths=(
                preparation.asset_paths if purpose is BuildPurpose.PREVIEW else ()
            ),
        )

    def _compile_environment(
        self, overlay_dir: Path | None, *, restricted_io: bool | None = None,
    ) -> dict[str, str]:
        environment = latex_subprocess_env(texinputs_prefix=overlay_dir)
        if self.restricted_io if restricted_io is None else restricted_io:
            # TeX's paranoid mode rejects absolute and parent-path document IO.
            # TeX-resolved inputs can remain available, but Lua io.open on an
            # absolute distribution path can also be denied. This complements
            # -no-shell-escape, not project-root validation at the caller.
            environment["openin_any"] = "p"
            environment["openout_any"] = "p"
        return environment

    @staticmethod
    def _terminate_process(process: subprocess.Popen[str]) -> None:
        """Timeout cleanup shares cancellation's isolated-tree signaling rules."""
        CompileManager._signal_process_tree(process, force=False, budget=0.5)
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        # A reaped leader does not prove that child-held output pipes closed.
        CompileManager._signal_process_tree(process, force=True, budget=0.5)

    def _simple_result(
        self,
        build_id: int,
        outcome: CompileOutcome,
        *,
        returncode: int,
        stderr: str,
        command: list[str] | None = None,
        duration_seconds: float = 0,
        purpose: BuildPurpose = BuildPurpose.FINAL,
    ) -> CompileResult:
        key = self.active_job_key
        output_dir = key.output_dir if key and key.purpose is purpose else self.output_dir_for(purpose)
        return CompileResult(
            root_file=self.root_file,
            output_dir=output_dir,
            pdf_file=self.pdf_file_for(purpose),
            log_file=built_log_for(self.root_file, output_dir),
            command=command or [],
            returncode=returncode,
            stdout="",
            stderr=stderr,
            duration_seconds=duration_seconds,
            outcome=outcome,
            errors=[],
            build_id=build_id,
            purpose=purpose,
        )

    @staticmethod
    def _merge_purpose(
        current: BuildPurpose | None,
        incoming: BuildPurpose,
    ) -> BuildPurpose:
        if current is BuildPurpose.FINAL or incoming is BuildPurpose.FINAL:
            return BuildPurpose.FINAL
        return BuildPurpose.PREVIEW

    @staticmethod
    def _purpose_label(purpose: BuildPurpose) -> str:
        return "最终编译" if purpose is BuildPurpose.FINAL else "快速预览"

    def _log(self, message: str) -> None:
        logger.info(message)

    def _missing_engine_message(self, toolchain: LaTeXToolchain, engine: LaTeXEngine) -> str:
        if not toolchain.is_compile_ready:
            return toolchain.missing_compile_message
        return (
            f"{engine.display_name} 不在 PATH 中。"
            "请通过 MacTeX、TeX Live 或 MiKTeX 安装它，或选择其他编译器。"
        )
