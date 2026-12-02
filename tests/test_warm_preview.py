from __future__ import annotations

import gzip
import hashlib
from dataclasses import replace
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from app.core.compiler import BuildPurpose, CompileManager, CompileOutcome, PreviewPreparation
from app.core.latex_tools import LaTeXEngine, detect_toolchain
from app.core.runtime_paths import which_tool
from app.core.warm_preview import PreviewArtifacts, WarmPreview

TOOLS = detect_toolchain()
REAL_XE = bool(TOOLS.xelatex and TOOLS.latexmk and which_tool("xdvipdfmx"))
MARKER = "ICSTeX warm preview used "


class PendingPreviewTests(TestCase):
    def test_discard_does_not_invalidate_inflight_or_final(self):
        with TemporaryDirectory() as directory:
            manager = CompileManager(Path(directory) / "paper.tex", debounce_ms=60000)
            self.addCleanup(manager.retire)
            manager.schedule_compile(purpose="preview")
            generation = manager._cancel_generation
            timer = manager._timer_generation
            self.assertTrue(manager.discard_pending_preview())
            self.assertFalse(manager.discard_pending_preview())
            self.assertFalse(manager.is_scheduled)
            self.assertEqual(manager._cancel_generation, generation)
            self.assertGreater(manager._timer_generation, timer)
            manager._fire_scheduled_compile(timer, BuildPurpose.PREVIEW)
            self.assertTrue(manager.wait_until_idle(0))
            manager.schedule_compile(purpose="final")
            final = manager._scheduled_request
            self.assertFalse(manager.discard_pending_preview())
            self.assertIs(manager._scheduled_request, final)
            manager.cancel_pending()

            entered, release = threading.Event(), threading.Event()

            def started(*_args):
                entered.set()
                release.wait(5)

            manager.on_started = started
            manager.compile_async("final")
            try:
                self.assertTrue(entered.wait(2))
                generation = manager._cancel_generation
                key = manager.active_job_key
                self.assertFalse(manager.discard_pending_preview())
                manager.compile_async("preview")
                self.assertTrue(manager.discard_pending_preview())
                self.assertFalse(manager.is_scheduled)
                self.assertIs(manager.active_job_key, key)
                self.assertFalse(manager.wait_until_idle(0))
                manager.schedule_compile(purpose="final")
                manager.schedule_compile(purpose="preview")
                final = manager._pending_request
                self.assertFalse(manager.discard_pending_preview())
                self.assertIs(manager._pending_request, final)
                self.assertEqual(final.key.purpose, BuildPurpose.FINAL)
                self.assertEqual(manager._cancel_generation, generation)
            finally:
                release.set()
            self.assertTrue(manager.wait_until_idle(5))


@skipUnless(REAL_XE, "XeLaTeX, xdvipdfmx and latexmk required")
class WarmPreviewTests(TestCase):
    def setUp(self):
        project = TemporaryDirectory()
        self.addCleanup(project.cleanup)
        self.project = Path(project.name).resolve()
        self.root = self.project / "Paper one.tex"
        self.root.write_text(r"\documentclass{article}\begin{document}Test\end{document}")
        self.manager = CompileManager(self.root, engine=LaTeXEngine.XELATEX, toolchain=TOOLS)
        self.addCleanup(self.manager.retire)

    def pair(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            slot = self.manager._warm
            if slot is not None:
                with slot._children_lock:
                    pair = tuple(slot._children)
                if len(pair) == 2 and all(p.poll() is None for p in pair):
                    return pair
            time.sleep(.01)
        self.fail("standby did not launch both real processes")

    def compile(self, purpose="preview"):
        result = self.manager.compile_now(purpose, timeout_seconds=60)
        self.assertIsNotNone(result)
        self.assertTrue(result.ok, result.combined_output[-4000:])
        return result

    def assert_used(self, result, pair):
        marker = f"{MARKER}xelatex(pid={pair[0].pid}), xdvipdfmx(pid={pair[1].pid})"
        self.assertIn(marker, result.stdout)
        self.assertTrue(all(p.poll() is not None for p in pair))

    def test_mode_off_reaps_idle_workers_and_cache_cleanup_is_final(self):
        self.manager.set_interactive_preview(True)
        pair = self.pair()
        for _ in range(15):
            self.manager.prewarm_preview()
        self.assertEqual(self.pair(), pair)
        self.assertFalse(self.manager.is_busy)
        self.assertTrue(self.manager.stop_current())
        self.assertTrue(all(p.returncode is not None for p in pair))
        self.manager.prewarm_preview()
        second = self.pair()
        self.manager.set_interactive_preview(False)
        self.manager.stop_current()
        self.assertTrue(self.manager.wait_until_idle(0))
        self.assertTrue(all(p.returncode is not None for p in second))
        output = self.manager.preview_output_dir
        self.assertEqual(list(self.manager._interactive_output.iterdir()), [])
        self.assertEqual(list(output.iterdir()), [self.manager._interactive_output])
        shutil.rmtree(output)
        self.manager.prewarm_preview()
        self.assertFalse(output.exists())

    def test_stop_during_second_launch_does_not_claim_premature_cleanup(self):
        real_popen = subprocess.Popen
        entered, release = threading.Event(), threading.Event()
        processes = []

        def delayed(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            if len(processes) == 2:
                entered.set()
                release.wait(5)
            return process

        with patch("app.core.warm_preview.subprocess.Popen", side_effect=delayed):
            self.manager.set_interactive_preview(True)
            try:
                self.assertTrue(entered.wait(5))
                # Repeated prewarm during an in-progress Popen must return.
                self.manager.prewarm_preview()
                self.assertFalse(self.manager.retire(timeout=0))
                self.assertFalse(self.manager.wait_until_idle(0))
            finally:
                release.set()
            self.assertTrue(self.manager.wait_until_idle(5))
        self.assertEqual(len(processes), 2)
        self.assertTrue(all(p.returncode is not None for p in processes))
        self.assertFalse(self.manager._interactive_output.exists())

    def test_final_callback_can_enable_first_standby(self):
        self.manager.on_finished = lambda _result: self.manager.set_interactive_preview(True)
        final = self.compile("final")
        self.assertIn("-g", final.command)
        self.assertNotIn(MARKER, final.stdout)
        self.assertEqual(len(self.pair()), 2)

    def test_different_configured_engine_uses_latexmk_normal_path(self):
        self.manager.toolchain = replace(TOOLS, xelatex=TOOLS.latexmk)
        self.manager.set_interactive_preview(True)
        result = self.compile()
        self.assertNotIn(MARKER, result.stdout)
        self.assertNotIn("internal icstex_preview_rule", result.stdout)

    def test_restricted_and_other_engine_do_not_create_standby(self):
        self.manager.restricted_io = True
        self.manager.set_interactive_preview(True)
        self.manager.prewarm_preview()
        self.assertFalse(self.manager._warm_workers)
        self.manager.restricted_io = False
        self.manager.engine = LaTeXEngine.AUTO
        self.manager.prewarm_preview()
        self.assertFalse(self.manager._warm_workers)

    def test_post_engine_publication_error_is_not_retried(self):
        self.manager.set_interactive_preview(True)
        before = self.compile()
        pdf_bytes = before.pdf_file.read_bytes()
        pair = self.pair()
        self.root.write_text(self.root.read_text().replace("Test", "Changed"))
        accepted = self.pair_digest(before.pdf_file)
        real_replace = os.replace
        requests = []

        def reject_publication(source, target):
            if Path(target) == before.output_dir / before.pdf_file.name:
                requests.append(source)
                real_replace(source, target)
                raise OSError("injected PDF publication error")
            return real_replace(source, target)

        with patch("app.core.warm_preview.os.replace", side_effect=reject_publication):
            failed = self.manager.compile_now("preview")
        self.assertFalse(failed.ok)
        self.assertIn("injected PDF publication error", failed.stderr)
        self.assertEqual(len(requests), 1)
        self.assertEqual(failed.pdf_file.read_bytes(), pdf_bytes)
        self.assertEqual(failed.pdf_file, before.pdf_file)
        self.assertEqual(self.pair_digest(failed.pdf_file), accepted)
        self.assertFalse(self.manager._warm_workers)
        self.assertTrue(all(p.returncode is not None for p in pair))

    @skipUnless(which_tool("pdftotext") and which_tool("bibtex"), "pdftotext and BibTeX required")
    def test_real_multifile_convergence_sync_and_bibliography_only_edit(self):
        chapter = self.project / "sections" / "chapter.tex"
        chapter.parent.mkdir()
        bib = self.project / "sources.bib"
        self.root.write_text(
            "\\documentclass{article}\n\\usepackage{local}\n\\begin{document}\n"
            "\\typeout{CHECK-JOB=\\jobname}\nSee \\ref{result} \\cite{a}.\n"
            "\\include{sections/chapter}\n\\bibliographystyle{plain}\n"
            "\\bibliography{sources}\n\\end{document}\n"
        )
        package = self.project / "local.sty"
        package.write_text(r"\newcommand{\marker}{FirstText}")
        chapter.write_text(r"\section{First}\label{result}\marker")
        bib.write_text("@book{a,author={A Writer},title={InitialTitle},year={2000},publisher={P}}")
        self.manager.set_interactive_preview(True)

        def text(result):
            return subprocess.check_output([which_tool("pdftotext"), str(result.pdf_file), "-"],
                                           text=True, timeout=10)

        first = self.compile()
        self.assertIn("InitialTitle", text(first))
        # Stock latexmk 4.86a with -file-line-error requires this aux directory.
        (self.manager.output_dir / "sections").mkdir(parents=True)
        final = self.compile("final")
        final_bytes = final.pdf_file.read_bytes()
        pair = self.pair()
        package.write_text(r"\newcommand{\marker}{UpdatedText}")
        chap_aux = first.output_dir / "sections" / "chapter.aux"
        chap_aux.write_text(chap_aux.read_text().replace("{{1}", "{{79}"))
        chapter.write_text(r"\section{First}\section{Second}\label{result}\marker")
        self.manager.set_input_revision(7, 3)
        second = self.compile()
        self.assert_used(second, pair)
        self.assertIn("See 2", text(second))
        self.assertIn("UpdatedText", text(second))
        self.assertEqual(second.job_key.source_revision, 7)
        self.assertIn(chapter, second.recorder_inputs)
        self.assertIn(package, second.recorder_inputs)
        log = second.log_file.read_text()
        self.assertEqual(re.search(r"CHECK-JOB=.*", log)[0],
                         re.search(r"CHECK-JOB=.*", final.log_file.read_text())[0])
        sync = gzip.decompress((second.output_dir / "Paper one.synctex.gz").read_bytes()).decode()
        self.assertIn(f"Input:1:{self.root}", sync)
        self.assertIn("sections/chapter.tex", sync)
        self.assertNotIn(".warm-", sync)
        self.assertNotIn(".warm-", (second.output_dir / "Paper one.fls").read_text())
        pair = self.pair()
        bib.write_text(bib.read_text().replace("InitialTitle", "RevisedTitle"))
        third = self.compile()
        self.assert_used(third, pair)
        self.assertIn("RevisedTitle", text(third))
        self.assertNotIn("InitialTitle", text(third))
        self.assertEqual(final.pdf_file.read_bytes(), final_bytes)
        self.assertNotIn("-g", third.command)
        no_change = self.compile()
        self.assertNotIn(MARKER, no_change.stdout)

    @skipUnless(which_tool("pdfimages"), "pdfimages required for embedded pixel verification")
    def test_first_proxy_then_warm_image_edit_and_restore_original(self):
        from PySide6.QtGui import QColor, QImage

        overlay = self.project / "assets"
        overlay.mkdir()
        original = self.project / "plot.png"
        proxy = overlay / original.name

        def write_png(path, color):
            image = QImage(8, 8, QImage.Format.Format_RGB32)
            image.fill(QColor(color))
            self.assertTrue(image.save(str(path)))

        def assert_color(result, color):
            subprocess.run([which_tool("pdfimages"), "-png", str(result.pdf_file),
                            str(self.project / "extracted")], check=True, capture_output=True, timeout=10)
            image = QImage(str(self.project / "extracted-000.png"))
            self.assertFalse(image.isNull())
            self.assertEqual(image.pixelColor(0, 0), QColor(color))

        write_png(original, "red")
        write_png(proxy, "blue")
        self.root.write_text(r"\documentclass{article}\usepackage{graphicx}\begin{document}"
                             r"\includegraphics[width=20pt]{plot.png}\end{document}")
        preparation = PreviewPreparation(overlay_dir=overlay, fidelity="proxy")
        self.manager.preview_preparer = lambda *_: preparation
        self.manager.set_interactive_preview(True)
        self.pair()
        first = self.compile()
        self.assertNotIn(MARKER, first.stdout)
        self.assertEqual(first.preview_fidelity, "proxy")
        assert_color(first, "blue")
        pair = self.pair()
        write_png(proxy, "green")
        second = self.compile()
        self.assert_used(second, pair)
        assert_color(second, "green")
        preparation = PreviewPreparation()
        self.manager.set_interactive_preview(False)
        assert_color(self.compile(), "red")
        self.manager.set_interactive_preview(True)
        restored = self.compile()
        self.assertIn("-g", restored.command)
        assert_color(restored, "red")
        assert_color(self.compile("final"), "red")

    def test_failure_keeps_previous_pdf_and_has_no_standby_or_duplicate_job(self):
        self.manager.set_interactive_preview(True)
        initial = self.compile()
        previous = initial.pdf_file.read_bytes()
        pair = self.pair()
        self.root.write_text(r"\documentclass{article}\begin{document}"
                             r"\typeout{EXECUTED-THIS-ROOT}\InvalidCommand\end{document}")
        failed = self.manager.compile_now("preview")
        self.assertEqual(failed.outcome, CompileOutcome.LATEX_ERROR)
        self.assertEqual(failed.stdout.splitlines().count("EXECUTED-THIS-ROOT"), 1)
        self.assertIn(f"{MARKER}xelatex(pid={pair[0].pid})", failed.stdout)
        self.assertNotIn("xdvipdfmx(pid=", failed.stdout)
        self.assertEqual(previous, failed.pdf_file.read_bytes())
        self.assertTrue(self.manager.wait_until_idle(0))
        self.assertFalse(self.manager._warm_workers)
        self.assertFalse(list(failed.output_dir.glob(".warm-*")))

    def test_opt_out_during_claimed_preview_finishes_but_stop_and_timeout_reap(self):
        # A real XeTeX pass announces its entry via an aux file, then waits for
        # an independent file. This gives the test control over the opt-out race.
        self.root.write_text(
            r"\documentclass{article}\begin{document}\newwrite\started"
            r"\immediate\openout\started=started.tmp\immediate\closeout\started"
            r"\loop\unless\ifcsname warmreleased\endcsname"
            r"\IfFileExists{release.tmp}{\let\warmreleased\relax}{}\repeat"
            r" Done\end{document}"
        )
        for action in ("off", "stop", "timeout"):
            with self.subTest(action=action):
                self.manager.set_interactive_preview(True)
                pair = self.pair()
                started = self.manager._interactive_output / "started.tmp"
                started.unlink(missing_ok=True)
                (self.project / "release.tmp").unlink(missing_ok=True)
                self.root.write_text(self.root.read_text() + "\n%" + action)
                results = []
                thread = threading.Thread(target=lambda: results.append(
                    self.manager.compile_now("preview", timeout_seconds=2 if action == "timeout" else 10)))
                thread.start()
                try:
                    limit = time.monotonic() + 5
                    while not started.exists() and time.monotonic() < limit:
                        time.sleep(.01)
                    self.assertTrue(started.exists())
                    if action == "off":
                        self.manager.set_interactive_preview(False)
                        (self.project / "release.tmp").touch()
                    elif action == "stop":
                        self.assertTrue(self.manager.stop_current(3))
                finally:
                    thread.join(5)
                    if thread.is_alive():
                        self.manager.stop_current(3)
                        thread.join(3)
                expected = {"off": CompileOutcome.SUCCESS, "stop": CompileOutcome.STOPPED,
                            "timeout": CompileOutcome.TIMEOUT}
                self.assertEqual(results[0].outcome, expected[action], results[0].stderr)
                if action == "off":
                    self.assert_used(results[0], pair)
                self.assertTrue(self.manager.wait_until_idle(3))
                self.assertTrue(all(p.returncode is not None for p in pair))
                self.assertFalse(self.manager._warm_workers)

    @staticmethod
    def pair_digest(pdf):
        return tuple(hashlib.sha256(path.read_bytes()).hexdigest()
                     for path in (pdf, pdf.with_suffix(".synctex.gz")))

    def test_late_stop_after_driver_output_preserves_legacy_and_accepted_reader(self):
        legacy = self.compile()
        legacy_digest = self.pair_digest(legacy.pdf_file)
        self.manager.set_interactive_preview(True)
        self.root.write_text(self.root.read_text().replace("Test", "Accepted"))
        accepted = self.compile()
        digest = self.pair_digest(accepted.pdf_file)
        self.assertNotEqual(legacy.pdf_file, accepted.pdf_file)
        self.assertEqual(self.pair_digest(legacy.pdf_file), legacy_digest)
        self.root.write_text(self.root.read_text().replace("Accepted", "\n\\newpage\nNew second page"))
        self.pair()
        wrote, resume = threading.Event(), threading.Event()
        real_replace = os.replace
        scratch = accepted.output_dir / accepted.pdf_file.name

        def pause_after_output(source, target):
            real_replace(source, target)
            if target == scratch:
                wrote.set()
                resume.wait(10)

        result = []
        with patch("app.core.warm_preview.os.replace", side_effect=pause_after_output):
            build = threading.Thread(target=lambda: result.append(self.manager.compile_now("preview")))
            build.start()
            try:
                self.assertTrue(wrote.wait(8))
                self.assertNotEqual(self.pair_digest(scratch), digest)
                self.assertEqual(self.pair_digest(accepted.pdf_file), digest)
                self.assertFalse(self.manager.stop_current(.05))
                build.join(1)
                self.assertFalse(build.is_alive())
                self.assertEqual(result[0].outcome, CompileOutcome.STOPPED)
                self.assertEqual(result[0].pdf_file, accepted.pdf_file)
                self.assertEqual(self.pair_digest(result[0].pdf_file), digest)
            finally:
                resume.set()
                build.join(5)
                self.assertTrue(self.manager.wait_until_idle(5))
        self.assertEqual(self.pair_digest(accepted.pdf_file), digest)
        self.assertEqual(self.pair_digest(legacy.pdf_file), legacy_digest)
        if TOOLS.synctex:
            sync = subprocess.check_output([TOOLS.synctex, "view", "-i", f"1:0:{self.root}",
                                            "-o", str(accepted.pdf_file)], text=True, timeout=5)
            self.assertIn("Page:1", sync)

    def test_stalled_launch_times_out_and_final_can_overtake_deferred_preview(self):
        entered, release = threading.Event(), threading.Event()
        first_started, final_done, next_preview = threading.Event(), threading.Event(), threading.Event()
        started, finished = [], []
        def on_started(*_args):
            started.append(self.manager.active_purpose)
            first_started.set()
        self.manager.on_started = on_started
        def observe(result):
            finished.append(result)
            if result.purpose is BuildPurpose.FINAL:
                final_done.set()
            if result.purpose is BuildPurpose.PREVIEW and result.ok:
                next_preview.set()
        self.manager.on_finished = observe
        real_popen = subprocess.Popen
        def stalled(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            if Path(args[0][0]).name == "xdvipdfmx" and not entered.is_set():
                entered.set()
                release.wait(12)
            return proc

        with patch("app.core.warm_preview.subprocess.Popen", side_effect=stalled):
            self.manager.set_interactive_preview(True)
            self.assertTrue(entered.wait(5))
            build = threading.Thread(target=lambda: self.manager.compile_now("preview", timeout_seconds=.4))
            start = time.monotonic()
            build.start()
            try:
                self.assertTrue(first_started.wait(1))
                self.manager.compile_async("final")
                build.join(1.5)
                self.assertFalse(build.is_alive(), "timeout waited for blocked Popen")
                self.assertLess(time.monotonic() - start, 1.5)
                self.assertEqual(finished[0].outcome, CompileOutcome.TIMEOUT)
                self.assertFalse(self.manager.wait_until_idle(0))
                self.assertTrue(self.manager._warm_workers)
                self.assertTrue(final_done.wait(6), "separate FINAL was held behind draining PREVIEW")
                self.assertTrue(finished[-1].ok)
                self.assertFalse(self.manager.wait_until_idle(0))
                self.assertEqual(started, [BuildPurpose.PREVIEW, BuildPurpose.FINAL])
                # A FINAL explicitly configured to target the draining directory
                # must wait just like a colliding PREVIEW.
                self.manager.compile_async("preview")
                self.assertTrue(self.manager.is_scheduled)
                normal_output = self.manager.output_dir
                self.manager.output_dir = self.manager._interactive_output
                self.manager.compile_async("final")
                self.assertFalse(self.manager.discard_pending_preview())
                self.assertTrue(self.manager.is_scheduled)
                self.manager.cancel_pending()
                self.manager.output_dir = normal_output
                self.manager.compile_async("preview")
                self.assertTrue(self.manager.is_scheduled)
                self.assertFalse(next_preview.is_set())
            finally:
                release.set()
                build.join(5)
            self.assertTrue(next_preview.wait(8))
            self.assertEqual(started, [BuildPurpose.PREVIEW, BuildPurpose.FINAL, BuildPurpose.PREVIEW])

    def test_timeout_in_cleanup_after_success_cannot_publish(self):
        self.manager.set_interactive_preview(True)
        first = self.compile()
        original = self.pair_digest(first.pdf_file)
        self.manager.set_interactive_preview(False)
        self.assertTrue(self.manager.wait_until_idle(5))
        reached, release = threading.Event(), threading.Event()
        reap = WarmPreview._reap
        def stalled_cleanup(worker, output):
            reap(worker, output)
            reached.set()
            release.wait(10)

        self.root.write_text(self.root.read_text().replace("Test", "Unpublished"))
        results = []
        with patch.object(WarmPreview, "_reap", stalled_cleanup):
            self.manager.set_interactive_preview(True)
            self.pair()
            thread = threading.Thread(target=lambda: results.append(
                self.manager.compile_now("preview", timeout_seconds=1.5)))
            thread.start()
            try:
                self.assertTrue(reached.wait(4))
                thread.join(2.2)
                self.assertFalse(thread.is_alive(), "timeout waited for late cleanup")
                self.assertEqual(results[0].outcome, CompileOutcome.TIMEOUT)
                self.assertFalse(self.manager.wait_until_idle(0))
                self.assertEqual(self.pair_digest(first.pdf_file), original)
            finally:
                release.set()
                thread.join(5)
                self.assertTrue(self.manager.wait_until_idle(5))
        self.assertEqual(self.pair_digest(first.pdf_file), original)
        self.assertEqual(list(self.manager.preview_output_dir.glob("result-*")), [first.pdf_file.parent])

    def test_reader_retention_across_gui_lag_retire_and_another_manager(self):
        self.manager.set_interactive_preview(True)
        displayed = self.compile()
        first_pin = self.manager.retain_preview_pdf(displayed.pdf_file)
        second_pin = self.manager.retain_preview_pdf(displayed.pdf_file)
        self.assertIsNotNone(first_pin)
        self.assertIsNotNone(second_pin)
        digest = self.pair_digest(displayed.pdf_file)
        other = CompileManager(self.root, engine="xelatex", toolchain=TOOLS)
        self.addCleanup(other.retire)
        other.set_interactive_preview(True)
        foreign = other.compile_now("preview")
        self.assertTrue(foreign.ok)
        foreign_digest = self.pair_digest(foreign.pdf_file)
        self.assertNotEqual(foreign.output_dir, displayed.output_dir)
        self.assertIsNone(other.retain_preview_pdf(displayed.pdf_file))
        prior = None
        for marker in ("Second", "Third", "Fourth"):
            self.root.write_text(r"\documentclass{article}\begin{document}"+marker+r"\end{document}")
            latest = self.compile()
            self.assertEqual(self.pair_digest(displayed.pdf_file), digest)
            if prior:
                self.assertFalse(prior.pdf_file.parent.exists())
                self.assertIsNone(self.manager.retain_preview_pdf(prior.pdf_file))
            prior = latest
        self.assertEqual(self.compile().pdf_file, latest.pdf_file)  # no-op reuses pair
        self.assertEqual(len(list(self.manager.preview_output_dir.glob("result-*"))), 3)
        first_pin()
        first_pin()
        self.assertTrue(self.manager.retire(3))
        self.assertFalse(latest.pdf_file.parent.exists())
        self.assertFalse(displayed.output_dir.exists())
        self.assertEqual(self.pair_digest(displayed.pdf_file), digest)
        self.assertIsNone(self.manager.retain_preview_pdf(displayed.pdf_file))
        second_pin()
        self.assertFalse(displayed.pdf_file.parent.exists())
        self.assertEqual(self.pair_digest(foreign.pdf_file), foreign_digest)

    def test_cancel_at_acceptance_never_restores_over_external_reader_edits(self):
        self.manager.set_interactive_preview(True)
        previous = self.compile()
        self.root.write_text(self.root.read_text().replace("Test", "Changed"))
        prepared, release = threading.Event(), threading.Event()
        capture = PreviewArtifacts.capture
        def paused(*args):
            candidate = capture(*args)
            prepared.set()
            release.wait(10)
            return candidate
        results = []
        with patch.object(PreviewArtifacts, "capture", side_effect=paused):
            thread = threading.Thread(target=lambda: results.append(self.manager.compile_now("preview")))
            thread.start()
            try:
                self.assertTrue(prepared.wait(6))
                with previous.pdf_file.open("ab") as stream:
                    stream.write(b"\n% outside writer\n")
                external = self.pair_digest(previous.pdf_file)
                self.assertFalse(self.manager.stop_current(0))
            finally:
                release.set()
                thread.join(5)
        self.assertEqual(results[0].outcome, CompileOutcome.STOPPED)
        self.assertEqual(self.pair_digest(previous.pdf_file), external)
        self.assertEqual(list(self.manager.preview_output_dir.glob("result-*")), [previous.pdf_file.parent])
        self.assertTrue(self.manager.retire(3))
        self.assertEqual(self.pair_digest(previous.pdf_file), external)

    def test_clean_cache_rejects_old_reader_and_allows_a_new_workspace(self):
        self.manager.set_interactive_preview(True)
        old = self.compile()
        release = self.manager.retain_preview_pdf(old.pdf_file)
        self.assertIsNotNone(release)
        self.manager.set_interactive_preview(False)
        self.manager.stop_current(3)
        self.assertTrue(self.manager.wait_until_idle(0))
        release()
        shutil.rmtree(self.manager.preview_output_dir)
        self.assertIsNone(self.manager.retain_preview_pdf(old.pdf_file))
        self.manager.set_interactive_preview(True)
        new = self.compile()
        self.assertNotEqual(new.pdf_file, old.pdf_file)
        self.assertTrue(new.pdf_file.with_suffix(".synctex.gz").exists())
        self.assertEqual(list(self.manager.preview_output_dir.glob("result-*")), [new.pdf_file.parent])
