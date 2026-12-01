from __future__ import annotations

from pathlib import Path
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
        with patch.object(self.preview, "_start_worker"):
            self.preview._prefetch()
        self.assertIsNotNone(self.preview.flight)
        epoch, page, size, _ = self.preview.flight
        return epoch, page, size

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
        epoch, page, size = self._request()
        self.assertEqual(page, 1)
        self.assertEqual(size, self.panel._page_size_and_scale(1)[0] * self.view.devicePixelRatioF())
        with patch.object(c, "_start_worker") as start:
            c._prefetch()
            start.assert_not_called()
        self.panel.jump_to_page(3)
        self.panel.jump_to_page(2)
        self.assertEqual(c.direction, -1)
        c._prepared_ready(epoch, page, c.document.render(page, size))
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
        _, target_page, _ = self._request()
        self.assertEqual(target_page, 2)
        self._deliver(1)
        self.assertLessEqual(sum(i.sizeInBytes() for i in c.images.values()) + c.flight[-1], cost)

    def test_real_worker_and_mixed_seam_match_independent_rasters(self):
        c = self.preview
        self._deliver(0)
        c._start_worker()
        self._wait_signal(c.worker.ready, lambda: 1 in c.prepared, c._prefetch)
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
        epoch, page, size = self._request()
        old = c.document.render(page, size)
        self.panel.zoom_by(1.25)
        self.assertGreater(c.epoch, epoch)
        c._prepared_ready(epoch, page, old)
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

    def test_clear_and_parent_destruction_with_outstanding_render(self):
        c = self.preview
        c._prefetch()
        self.assertIsNotNone(c.flight)
        worker = c.worker
        self.panel.clear_pdf()
        self.assertFalse(isValid(worker))
        self.assertIsNone(c.flight)
        self.assertFalse(c.images)
        self.panel.load_pdf(self.path)
        c = self.panel._interactive_preview
        c._prefetch()
        self.assertIsNotNone(c.flight)
        events = []
        c.thread.finished.connect(lambda: events.append("worker"), Qt.ConnectionType.DirectConnection)
        c.document.destroyed.connect(lambda: events.append("document"))
        self.panel.close()
        delete(self.panel)
        self.assertEqual(events, ["worker", "document"])
