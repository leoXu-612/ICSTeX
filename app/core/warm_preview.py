"""One root's single-use, stdin-gated XeLaTeX and xdvipdfmx processes."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile, mkdtemp
import threading
from typing import Callable

from app.core.latex_tools import LaTeXToolchain
from app.core.file_observation import FileSignature, file_signature
from app.core.process_env import latex_subprocess_env
from app.core.project_dependencies import safe_project_input, static_dependencies


# latexmk's documented "internal subroutine %O %S" commands retain its rule
# database, before/after dependency observations, retries and auxiliary tools.
# Keep the request pipe private. Regular child processes inherit diagnostics
# and a null stdin. No project path or source text is evaluated as Perl.
_RULES = r"""
use IO::Handle;
use File::Spec;
use Cwd ();
open(my $requests, '>&', \*STDOUT) or die $!;
open(my $replies, '<&', \*STDIN) or die $!;
open(STDOUT, '>&', \*STDERR) or die $!;
open(STDIN, '<', File::Spec->devnull()) or die $!;
$requests->autoflush(1);
print {$requests} "ICSTeX rules ready\n";
my $dispatch = sub {
    my ($program, @args) = @_;
    my @env = map { $ENV{$_} // '' } qw(TEXINPUTS BIBINPUTS TEXMFOUTPUT);
    my $packet = join("\0", $program, Cwd::getcwd(), @env, @args);
    print {$requests} unpack('H*', $packet), "\n" or die $!;
    my $reply = <$replies>;
    die "ICSTeX preview cancelled" unless defined $reply;
    return system {$program} $program, @args if $reply eq "stock\n";
    die "Invalid ICSTeX reply" unless $reply =~ /\A(\d+)\s*\z/;
    return 256 * $1;
};
*icstex_preview_rule = $dispatch;
$xelatex = 'internal icstex_preview_rule xelatex %O %S';
$xdvipdfmx = 'internal icstex_preview_rule xdvipdfmx -E -z 1 -o %D %O %S';
"""

_ENGINE_FLAGS = (
    "-no-pdf", "-no-shell-escape", "-synctex=1", "-interaction=nonstopmode",
    "-file-line-error", "-recorder",
)
_ENV_KEYS = ("TEXINPUTS", "BIBINPUTS", "TEXMFOUTPUT")
_LOG = logging.getLogger(__name__)


def prepare_include_directories(root: Path, output: Path) -> None:
    # With -file-line-error some latexmk versions miss XeTeX's diagnostic
    # about a missing chapter.aux directory. Mirror only literal project
    # includes, inside this root's preview build, before its first write.
    for ref in static_dependencies(root, root.parent).references:
        if ref.command != "include" or ref.unresolved or not any(p.is_file() for p in ref.candidates):
            continue
        parent = Path(ref.value).parent
        if parent == Path(".") or parent.is_absolute() or ".." in parent.parts:
            continue
        target = safe_project_input(root.parent, output / parent, allow_internal=True)
        if target is not None:
            target.mkdir(parents=True, exist_ok=True)


class WarmCancelled(Exception):
    pass


class WarmTimeout(Exception):
    pass


@dataclass(frozen=True)
class WarmExecution:
    command: list[str]
    stdout: str
    returncode: int


@dataclass(frozen=True)
class PreviewArtifacts:
    """Reader files live outside latexmk's mutable output directory."""

    pdf: Path
    source_signatures: tuple[FileSignature, ...]
    reader_signatures: tuple[FileSignature, ...]

    @staticmethod
    def _files(pdf: Path) -> tuple[Path, ...]:
        return pdf, pdf.with_suffix(".synctex.gz"), pdf.with_suffix(".synctex")

    def intact(self) -> bool:
        paths = self._files(self.pdf)
        return (not self.pdf.parent.is_symlink() and not any(path.is_symlink() for path in paths)
                and tuple(file_signature(path) for path in paths) == self.reader_signatures)

    def discard(self) -> None:
        # Only remove this publication's identified files. An external
        # replacement or a new file in the directory belongs to its writer.
        paths = self._files(self.pdf)
        try:
            if not self.intact():
                return
            for path, signature in zip(paths, self.reader_signatures):
                if signature is not None:
                    path.unlink(missing_ok=True)
            self.pdf.parent.rmdir()
        except OSError:
            pass  # Already cleared, externally changed, or still open by the OS.

    @classmethod
    def capture(cls, source: Path, previous: PreviewArtifacts | None) -> PreviewArtifacts:
        sources = cls._files(source)
        signatures = tuple(file_signature(path) for path in sources)
        if not signatures[0] or any(path.is_symlink() for path in sources):
            raise OSError("Invalid interactive preview output")
        if previous and signatures == previous.source_signatures and previous.intact():
            return previous
        directory = Path(mkdtemp(prefix="result-", dir=source.parent.parent))
        try:
            pdf = directory / source.name
            readers = cls._files(pdf)
            for path, dest, signature in zip(sources, readers, signatures):
                if signature is not None:
                    shutil.copyfile(path, dest)
            if tuple(file_signature(path) for path in sources) != signatures:
                raise OSError("Interactive preview output changed during publication")
            return cls(pdf, signatures, tuple(file_signature(path) for path in readers))
        except BaseException:
            shutil.rmtree(directory)
            raise


class WarmPreview:
    """One background owner launches, uses and reaps every child of this pair."""

    def __init__(
        self, root: Path, output: Path, prepare_output: Callable[[], None],
        toolchain: LaTeXToolchain, overlay: Path | None,
        signal_tree: Callable, finished: Callable[[WarmPreview], None],
    ) -> None:
        self.root = root
        self.output = output
        self._prepare_output = prepare_output
        self.toolchain = toolchain
        self.overlay = overlay
        self._signal_tree = signal_tree
        self._finished = finished
        self._wake = threading.Event()
        self._cancelled = threading.Event()
        self.done = threading.Event()
        self._finished_or_cancelled = threading.Event()
        self._children_lock = threading.Lock()
        self._children: list[subprocess.Popen] = []
        self._request: tuple[list[str], dict[str, str]] | None = None
        self._result: WarmExecution | None = None
        self._planner_started = False
        self._error: Exception | None = None

    def start(self) -> None:
        threading.Thread(target=self._work, name="ICSTeX preview standby", daemon=True).start()

    def cancel(self) -> None:
        # May run on the GUI thread, even while Popen or a pipe write is stuck.
        if not self._cancelled.is_set():
            self._cancelled.set()
            self._wake.set()
            self._finished_or_cancelled.set()
            threading.Thread(target=self._kill_children, daemon=True).start()

    @property
    def draining_job(self) -> bool:
        return self._request is not None and self._cancelled.is_set() and not self.done.is_set()

    def run(
        self, command: list[str], environment: dict[str, str], timeout: float | None,
    ) -> WarmExecution | None:
        self._request = (command, environment)
        self._wake.set()
        if not self._finished_or_cancelled.wait(timeout):
            self.cancel()
            raise WarmTimeout
        if self._cancelled.is_set():
            raise WarmCancelled
        if self._error is not None:
            raise self._error
        return self._result

    def _kill_children(self) -> None:
        with self._children_lock:
            for process in reversed(self._children):
                if process.returncode is None:
                    self._signal_tree(process, force=True, budget=0.5)

    def _spawn(self, args: list[str], env: dict[str, str], stdout, stderr):
        if self._cancelled.is_set():
            raise WarmCancelled
        group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                 else {"start_new_session": True})
        process = subprocess.Popen(
            args, cwd=self.root.parent, env=env, stdin=subprocess.PIPE,
            stdout=stdout, stderr=stderr, **group,
        )
        with self._children_lock:
            self._children.append(process)
        # Cancellation may have inspected the child list inside Popen.
        if self._cancelled.is_set():
            raise WarmCancelled
        return process

    def _reap(self, output: Path) -> None:
        self._kill_children()
        for process in self._children:
            process.wait()
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except BrokenPipeError:
                        pass
        if self._children:
            # Web2C creates this PID-specific recorder at its initial prompt.
            # After accepting the root it renames it to the real job's .fls.
            spool = output / f"xelatex{self._children[0].pid}.fls"
            if spool.name != f"{self.root.stem}.fls":
                spool.unlink(missing_ok=True)
        with self._children_lock:
            self._children.clear()

    def _work(self) -> None:
        try:
            self._prepare_and_run()
        except WarmCancelled:
            pass
        except Exception as exc:  # propagate execution failures through compile_now
            if self._planner_started or not isinstance(exc, OSError):
                self._error = exc
            _LOG.info("ICSTeX preview standby unavailable: %s", exc)
        finally:
            self._finished(self)
            self.done.set()
            self._finished_or_cancelled.set()

    def _prepare_and_run(self) -> None:
        output = self.output
        # A quoted filename at XeTeX's native ** prompt is data only for
        # literal names. Delegate unusual TeX syntax to the normal argv path.
        name = self.root.as_posix()
        if (any(ord(c) < 32 or c in '"\\%#^~{}$' for c in name)
                or safe_project_input(self.root.parent, output, allow_internal=True) is None
                or not self.root.is_file()):
            return
        environment = latex_subprocess_env(texinputs_prefix=self.overlay)
        search_path = os.pathsep.join(str(self.root.parent / entry) for entry in environment["PATH"].split(os.pathsep))
        engine_exe = shutil.which("xelatex", path=search_path)
        configured = shutil.which(self.toolchain.xelatex, path=search_path)
        driver_exe = shutil.which("xdvipdfmx", path=search_path)
        if not (driver_exe and engine_exe and configured and os.path.samefile(engine_exe, configured)):
            return
        self._prepare_output()
        relative = output.relative_to(self.root.parent).as_posix()
        worker_env = environment.copy()
        # latexmk puts its normalized aux dir first for both engine and driver.
        # Compare these values to the executing rule before using either worker.
        for key in ("TEXINPUTS", "BIBINPUTS"):
            search = worker_env.get(key, "")
            if relative not in search.split(os.pathsep):
                worker_env[key] = relative + os.pathsep + search
        worker_env["TEXMFOUTPUT"] = relative
        flags = [*_ENGINE_FLAGS, f"-output-directory={relative}"]
        with ExitStack() as stack:
            stage = Path(stack.enter_context(TemporaryDirectory(prefix=".warm-", dir=output)))
            log = stack.enter_context(TemporaryFile())
            stack.callback(self._reap, output)
            engine = self._spawn([engine_exe, *flags], worker_env, log, log)
            staged_pdf = stage / (self.root.stem + ".pdf")
            # xdvipdfmx can spool non-seekable XDV input to a temporary file.
            # Its scratch files share the staged PDF's lifetime on forced exit.
            driver_env = dict(worker_env, TMPDIR=str(stage), TEMP=str(stage), TMP=str(stage))
            driver = self._spawn([driver_exe, "-E", "-z", "1", "-o", str(staged_pdf)],
                                 driver_env, log, log)
            while not self._wake.wait(0.5):
                if engine.poll() is not None or driver.poll() is not None:
                    return
            if self._cancelled.is_set():
                return
            command, current_env = self._request
            if current_env != environment:
                return
            command = [command[0], *command[1:-1], "-e", _RULES, command[-1]]
            planner = self._spawn(command, environment, subprocess.PIPE, log)
            self._planner_started = True
            used = []
            rules_ready = False
            for line in planner.stdout:
                if not rules_ready:
                    rules_ready = line.rstrip() == b"ICSTeX rules ready"
                    continue
                fields = bytes.fromhex(line.decode("ascii")).split(b"\0")
                program, cwd, *args = map(os.fsdecode, fields)
                rule_env, args = args[:3], args[3:]
                status = None
                if Path(cwd) == self.root.parent and rule_env == [worker_env[k] for k in _ENV_KEYS]:
                    if (program == "xelatex" and engine.poll() is None
                            and args == [*flags, name]):
                        # %& directives select a format before the normal argv
                        # run; an engine already at ** cannot replay that step.
                        with self.root.open("rb") as source:
                            magic_format = source.read(2) == b"%&"
                        if not magic_format:
                            engine.stdin.write(b'"' + os.fsencode(name) + b'"\n')
                            engine.stdin.close()
                            status = engine.wait()
                            used.append(f"xelatex(pid={engine.pid})")
                    elif program == "xdvipdfmx" and driver.poll() is None:
                        pdf = output / staged_pdf.name
                        xdv = output / (self.root.stem + ".xdv")
                        expected = ["-E", "-z", "1", "-o", pdf.relative_to(self.root.parent).as_posix(),
                                    xdv.relative_to(self.root.parent).as_posix()]
                        if args == expected and not xdv.is_symlink() and xdv.is_file():
                            with xdv.open("rb") as source:
                                shutil.copyfileobj(source, driver.stdin)
                            driver.stdin.close()
                            status = driver.wait()
                            used.append(f"xdvipdfmx(pid={driver.pid})")
                            if status == 0 and not self._cancelled.is_set():
                                if staged_pdf.stat().st_size == 0:
                                    raise OSError("xdvipdfmx produced an empty PDF")
                                os.replace(staged_pdf, pdf)
                if self._cancelled.is_set():
                    raise WarmCancelled
                reply = b"stock\n" if status is None else f"{status if status >= 0 else 1}\n".encode()
                planner.stdin.write(reply)
                planner.stdin.flush()
            returncode = planner.wait()
            if not self._cancelled.is_set():
                log.seek(0)
                stdout = log.read().decode("utf-8", errors="replace")
                if used:
                    marker = "ICSTeX warm preview used " + ", ".join(used)
                    _LOG.info(marker)
                    stdout += "\n" + marker + "\n"
                self._result = WarmExecution(command, stdout, returncode if rules_ready else returncode or 1)
