from __future__ import annotations

import hashlib
import os
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_pdf_panel import PdfPanel, _app, _write_zoom_pdf
from PySide6.QtCore import QEvent, QEventLoop, QObject, QPointF, QRect, Qt, QTimer, Slot
from PySide6.QtGui import QImage, QMouseEvent, QPainter, QPalette, QPdfWriter, QTextDocument
from PySide6.QtPdf import QPdfDocument, QPdfDocumentRenderOptions, QPdfSearchModel
from PySide6.QtTest import QTest
from shiboken6 import delete, isValid


class AdjacentPagePreviewTests(TestCase):
    def setUp(self):
        self.app = _app()
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "preview.pdf"
        _write_zoom_pdf(self.path, mixed=True)
        self.panel = PdfPanel()
        self.addCleanup(lambda: isValid(self.panel) and delete(self.panel))
        self.panel.resize(768, 698)
        self.panel.show()
        self.panel.load_pdf(self.path)
        self.app.processEvents()
        self.panel.set_interactive_preview(True)
        self.preview = self.panel._interactive_preview
        self.view = self.panel._view
        # Drive dispatch explicitly. Test correctness is independent of reader dwell.
        self.preview.timer.stop()
        self.timer_patch = patch.object(self.preview.timer, "start")
        self.timer_patch.start()
        self.addCleanup(self.timer_patch.stop)

    def _request(self):
        with patch.object(self.preview.queue, "submit"):
            self.preview._prefetch()
        self.assertIsNotNone(self.preview.flight)
        return self.preview.flight

    def _deliver(self, page):
        c = self.preview
        size = c._pixels(page)
        image = c.document.render(page, size)
        c.stock.pageRendered.emit(page, size, image, QPdfDocumentRenderOptions(), 100 + page)
        return image

    def _wait_signal(self, signal, predicate, action):
        # The signal completes the test. The watchdog only diagnoses a lost completion.
        loop = QEventLoop()
        watchdog = QTimer()
        watchdog.setSingleShot(True)
        watchdog.timeout.connect(loop.quit)

        class Observer(QObject):
            @Slot()
            def check(self):
                if predicate():
                    loop.quit()

        observer = Observer()
        connection = signal.connect(observer.check, Qt.ConnectionType.QueuedConnection)
        try:
            watchdog.start(5000)
            action()
            if not predicate():
                loop.exec()
            self.assertTrue(predicate(), "Expected Qt completion was never delivered")
        finally:
            signal.disconnect(connection)
            watchdog.stop()

    def _frame(self):
        return self.view.viewport().grab().toImage().convertToFormat(QImage.Format.Format_RGB32)

    def _reference(self):
        doc = QPdfDocument()
        self.assertEqual(doc.load(str(self.path)), QPdfDocument.Error.None_)
        vp = self.view.viewport()
        dpr = vp.devicePixelRatioF()
        frame = QImage(vp.size() * dpr, QImage.Format.Format_RGB32)
        frame.setDevicePixelRatio(dpr)
        frame.fill(self.view.palette().color(QPalette.ColorRole.Dark))
        with QPainter(frame) as painter, patch.object(self.preview, "cached_geometry", return_value=None):
            for page in range(doc.pageCount()):
                rect = QRect(*(int(x) for x in self.panel._page_geometry(page)[:4]))
                rect.translate(-self.view.horizontalScrollBar().value(), -self.view.verticalScrollBar().value())
                if rect.intersects(vp.rect()):
                    painter.fillRect(rect, Qt.GlobalColor.white)
                    painter.drawImage(rect, doc.render(page, rect.size() * dpr))
        return frame

    def test_direction_one_flight_stock_hits_and_byte_reservation(self):
        c = self.preview
        self._deliver(0)
        job = self._request()
        page, size = job.page, job.size
        self.assertEqual(page, 1)
        self.assertEqual(size, self.panel._page_size_and_scale(1)[0] * self.view.devicePixelRatioF())
        with patch.object(c.queue, "submit") as start:
            c._prefetch()
            start.assert_not_called()
        self.panel.jump_to_page(3)
        self.panel.jump_to_page(2)
        self.assertEqual(c.direction, -1)
        c._prepared_ready(job, c.document.render(page, size))
        self.assertIn(page, c.prepared)
        c._prefetch()
        self.assertIsNone(c.flight, "Reverse prediction duplicated a warm stock page")
        self.assertTrue(c.planned)
        self._deliver(page)
        self.assertNotIn(page, c.prepared)
        c._invalidate()
        self.panel.jump_to_page(1)
        self.panel.jump_to_page(2)
        target = c._pixels(2)
        cost = 4 * target.width() * target.height()
        c.BYTE_LIMIT = cost - 1
        c._prefetch()
        self.assertIsNone(c.flight)
        c.planned = False
        c.BYTE_LIMIT = cost
        self.assertEqual(self._request().page, 2)
        self._deliver(1)
        self.assertLessEqual(sum(i.sizeInBytes() for i in c.images.values()) + 4 * c.flight.size.width() * c.flight.size.height(), cost)

    def test_real_worker_and_mixed_seam_match_independent_rasters(self):
        c = self.preview
        self._deliver(0)
        c._prefetch()
        job = c.flight
        self.assertIsNotNone(job, f"Prediction was not issued at page {c.page}, visible {c._visible()}")
        self.assertEqual(job.page, 1)
        # A previous view can still be draining. Run the real worker, then deliver
        # only its GUI completion; unrelated window resize events cannot race the
        # test fixture. At most one older job can precede this one.
        for _ in range(2):
            if c.flight is not job:
                break
            self.assertTrue(c.queue.pool.waitForDone(30_000),
                            f"Worker did not drain: active={c.queue.active}, pending={c.queue.pending}")
            self.app.sendPostedEvents(c.queue, QEvent.Type.MetaCall)
        self.assertIn(1, c.prepared,
                      f"Missing page {job.page} at {job.size}, epoch {job.epoch}/{c.epoch}, "
                      f"cancelled={job.cancelled.is_set()}, source matches={job.source.matches()}, "
                      f"flight={c.flight}, stock sizes={c.stock_sizes}")
        self.assertEqual(c.images[1].format(), QImage.Format.Format_RGB32)
        seam = int(self.panel._page_geometry(1)[1]) - 130
        self.view.verticalScrollBar().setValue(seam)
        self.assertEqual(set(c._visible()), {0, 1})
        self.assertEqual(self._frame(), self._reference())
        # A native page evicted from our small budget can still be in Qt's cache.
        c.images.pop(0)
        self.assertEqual(self._frame(), self._reference())

    def test_old_zoom_dpr_and_late_native_completions(self):
        c = self.preview
        job = self._request()
        page, size = job.page, job.size
        old = c.document.render(page, size)
        self.panel.zoom_by(1.25)
        self.assertGreater(c.epoch, job.epoch)
        c._prepared_ready(job, old)
        self.assertFalse(c.prepared)
        c.stock.pageRendered.emit(page, size, old, QPdfDocumentRenderOptions(), 12)
        self.assertIn(page, c.stale)
        self.panel.jump_to_page(page + 1)
        self.view.setPageMode(self.view.PageMode.SinglePage)
        with patch.object(c.stock, "requestPage", return_value=13) as repair:
            self._frame()
            repair.assert_any_call(page, c._pixels(page))
        self._deliver(page)
        self.assertNotIn(page, c.stale)
        self.view.setPageMode(self.view.PageMode.MultiPage)
        self.panel.jump_to_page(page + 1)
        epoch = c.epoch
        with patch.object(self.view, "devicePixelRatioF", return_value=2.5):
            self.app.sendEvent(self.view.viewport(), QEvent(QEvent.Type.DevicePixelRatioChange))
            self.assertGreater(c.epoch, epoch)
            self.assertTrue(c.verify_dpr)
            with patch.object(c.stock, "requestPage", return_value=14) as repair:
                self._frame()
                repair.assert_any_call(page, c._size(page) * 2.5)

    def test_opt_out_with_a_stale_native_page_holds_the_handoff_until_repaired(self):
        c = self.preview
        old_size = c._pixels(0)
        old = c.document.render(0, old_size)
        self.panel.zoom_by(1.5)
        c.stock.pageRendered.emit(0, old_size, old, QPdfDocumentRenderOptions(), 17)
        self.panel.set_interactive_preview(False)
        self.assertFalse(c.enabled)
        self.assertIsNone(c.flight)
        self.assertFalse(c.images)
        with patch.object(c.stock, "requestPage", return_value=18) as repair:
            self._frame()
            repair.assert_any_call(0, c._pixels(0))
        self._deliver(0)
        self.assertFalse(c.stale)
        self.assertFalse(c.images)
        self.assertEqual(self._frame(), self._reference())
        self.panel.set_interactive_preview(True)
        self.assertIs(self.panel._interactive_preview, c)
        self.assertFalse(c.native_only)

    def test_hidden_or_distant_view_does_not_keep_scheduling_background_work(self):
        c = self.preview
        self._deliver(0)
        with patch.object(c, "_visible", return_value=None) as geometry, patch.object(c.queue, "submit") as start:
            c._prefetch()
            for _ in range(5):
                c._arm()
                c._prefetch()
            geometry.assert_called_once()
            start.assert_not_called()
            self.assertFalse(c.timer.isActive())
        self.panel.hide()
        self.assertIsNone(c.flight)
        c._prefetch()
        self.assertIsNone(c.flight)

    def test_search_highlights_hidden_query_model_replacement_and_modes(self):
        c = self.preview
        p = self.panel
        p.show_pdf_search()
        self._wait_signal(p._search_model.countChanged, lambda: p._search_model.count() == 3,
                          lambda: p.pdf_search_edit.setText("Synthetic"))
        p._activate_pdf_search_result(0)
        p.hide_pdf_search()
        self.assertTrue(c.native_only)
        self._deliver(0)
        highlight = self._frame()
        c.timer.start.reset_mock()
        c._arm()
        c.timer.start.assert_not_called()
        p.set_interactive_preview(False)
        self.assertEqual(self._frame(), highlight)
        p.set_interactive_preview(True)
        c = p._interactive_preview
        p.pdf_search_edit.clear()
        self.assertFalse(c.native_only)
        self.assertNotEqual(self._frame(), highlight)
        replacement = QPdfSearchModel(p)
        replacement.setDocument(p._document)
        self.view.setSearchModel(replacement)
        p._search_model.setSearchString("Synthetic")
        self.assertFalse(c.native_only)
        replacement.setSearchString("page")
        self.assertTrue(c.native_only)
        self.view.setSearchModel(None)
        self.assertFalse(c.native_only)
        self.view.setPageMode(self.view.PageMode.SinglePage)
        self.assertTrue(c.native_only)
        self.view.setPageMode(self.view.PageMode.MultiPage)
        self.assertFalse(c.native_only)

    def test_native_internal_link_and_panel_double_click(self):
        from PySide6.QtPdf import QPdfLinkModel
        pdf = self.path.with_name("links.pdf")
        text = QTextDocument()
        text.setHtml('<a href="#dest">Go to destination</a>'
                     '<p style="page-break-before:always"><a name="dest">Destination</a></p>')
        writer = QPdfWriter(str(pdf))
        writer.setResolution(72)
        text.print_(writer)
        del writer
        self.panel.load_pdf(pdf)
        self.app.processEvents()
        view = self.panel._view
        links = QPdfLinkModel(self.panel)
        links.setDocument(self.panel._document)
        links.setPage(0)
        link = links.data(links.index(0, 0), QPdfLinkModel.Role.Link.value)
        self.assertEqual(link.page(), 1)
        x, y, _, _, scale = self.panel._page_geometry(0)
        point = (QPointF(x, y) + link.rectangles()[0].center() * scale).toPoint()
        self.app.sendEvent(view.viewport(), QMouseEvent(
            QEvent.Type.MouseMove, QPointF(point), QPointF(view.viewport().mapToGlobal(point)),
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
        self.assertEqual(view.cursor().shape(), Qt.CursorShape.PointingHandCursor)
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(self.panel.current_page(), 2)
        positions = []
        self.panel.sourceRequested.connect(lambda *p: positions.append(p))
        point = view.viewport().rect().center()
        expected = self.panel.pdf_position_for_viewport_point(point)
        QTest.mouseDClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(positions, [expected])

    def test_new_dpr_prepared_page_paints_while_only_missing_seam_is_requested(self):
        c = self.preview
        self.app.sendEvent(self.view.viewport(), QEvent(QEvent.Type.DevicePixelRatioChange))
        job = self._request()
        self.assertEqual(job.page, 1)
        c._prepared_ready(job, c.document.render(job.page, job.size))
        self.panel.jump_to_page(2)
        with patch.object(c.stock, "requestPage") as repair:
            self.assertEqual(self._frame(), self._reference())
            repair.assert_not_called()
        self.view.verticalScrollBar().setValue(int(self.panel._page_geometry(1)[1]) - 100)
        c.images.pop(0, None)
        c.stock_sizes.pop(0, None)
        visible = c._visible()
        self.assertEqual(set(visible), {0, 1})
        with patch.object(c.stock, "requestPage") as repair:
            actual = self._frame()
            self.assertEqual({call.args[0] for call in repair.call_args_list}, {0})
        region = visible[1].intersected(self.view.viewport().rect())
        dpr = self.view.viewport().devicePixelRatioF()
        physical = QRect(region.topLeft() * dpr, region.size() * dpr)
        self.assertEqual(actual.copy(physical), self._reference().copy(physical))

    def test_snapshot_is_pinned_and_checks_digest_and_same_path_replacement(self):
        from app.gui.pdf_prefetch_worker import PdfSnapshot
        path, signature, _ = self.panel._preview_source
        original = path.read_bytes()
        snapshot = PdfSnapshot((path, signature, hashlib.sha256(original).hexdigest()))
        self.assertIsNone(PdfSnapshot((path, signature, "0" * 64)).device(Event()))
        device = snapshot.device(Event())
        self.assertIsNotNone(device)
        self.addCleanup(device.close)
        replacement = path.with_suffix(".new")
        replacement.write_bytes(original[::-1])
        os.utime(replacement, ns=(signature[3], signature[3]))
        replacement.replace(path)
        self.assertFalse(snapshot.matches())
        self.assertIsNone(snapshot.device(Event()))
        self.assertEqual(bytes(device.readAll()), original)

    def test_opt_out_reload_and_destruction_do_not_join_an_active_render(self):
        from app.gui import pdf_prefetch_worker
        c, panel = self.preview, self.panel
        queue = c.queue
        entered, release, drained = Event(), Event(), Event()
        observations = []
        original_render = pdf_prefetch_worker._render_document
        original_bytes = self.path.read_bytes()

        def gated_render(document, job):
            image = original_render(document, job)
            if not entered.is_set():
                observations.append(document is not c.document)
                entered.set()
                if release.wait(5):
                    # The main view and its document have already been destroyed.
                    observations.append("Synthetic" in document.getAllText(0).text())
                drained.set()
            return image

        with patch.object(pdf_prefetch_worker, "_render_document", side_effect=gated_render):
            try:
                c._prefetch()
                old = c.flight
                self.assertTrue(entered.wait(5), "The worker never opened and rendered its snapshot")
                self.assertIs(queue.active, old)
                panel.set_interactive_preview(False)
                self.assertTrue(old.cancelled.is_set())
                self.assertFalse(drained.is_set(), "GUI opt-out waited for the worker")
                panel.set_interactive_preview(True)
                interim = panel._interactive_preview
                interim._prefetch()
                superseded = interim.flight
                self.assertIs(queue.pending, superseded)
                second = self.path.with_suffix(".new")
                _write_zoom_pdf(second, mixed=True, color=Qt.GlobalColor.blue)
                second.replace(self.path)
                panel.load_pdf(self.path)
                self.assertTrue(superseded.cancelled.is_set())
                newest = panel._interactive_preview
                newest._prefetch()
                self.assertIs(queue.active, old)
                self.assertIs(queue.pending, newest.flight)
                self.assertFalse(newest.prepared)
                self.assertFalse(old.source.matches())
                old.source.file.seek(0)
                self.assertEqual(old.source.file.read(), original_bytes)
                panel.clear_pdf()
                self.assertIsNone(queue.pending)
                panel.close()
                delete(panel)
                pulses = []

                def heartbeat():
                    pulses.append(not drained.is_set())
                    release.set()

                self._wait_signal(queue.delivered, lambda: queue.active is None,
                                  lambda: QTimer.singleShot(0, heartbeat))
                self.assertEqual(pulses, [True])
                self.assertEqual(observations, [True, True])
                self.assertTrue(drained.is_set())
            finally:
                release.set()
