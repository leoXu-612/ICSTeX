"""One speculative raster for the next page in the reader's direction of travel."""
from __future__ import annotations

from bisect import bisect_right
from collections import OrderedDict

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QImage, QPainter, QPalette, QRegion
from PySide6.QtPdf import QPdfDocument, QPdfPageRenderer
from PySide6.QtPdfWidgets import QPdfView
from shiboken6 import delete


class _PageWorker(QObject):
    ready = Signal(int, int, QImage)

    def __init__(self, document):
        super().__init__()
        self.document = document
        self.renderer = None

    @Slot(int, int, QSize)
    def request(self, epoch, page, size):
        # Construct Qt's queued, SingleThreaded renderer *on this thread*.
        # PDFium runs in C++ without a Python call holding the GUI's GIL.
        if self.renderer is None:
            self.renderer = QPdfPageRenderer(self)
            self.renderer.setDocument(self.document)
            self.renderer.pageRendered.connect(self._rendered)
        self.epoch = epoch
        if not self.renderer.requestPage(page, size):
            self.ready.emit(epoch, page, QImage())

    def _rendered(self, page, _size, image, _options, _request):
        self.page = page
        self.image = QImage(image)
        # After the native result event returns we own its sole raster. Flatten
        # in place, without a second full-page composition surface or GUI work.
        QTimer.singleShot(0, self, self._finish)

    @Slot()
    def _finish(self):
        image = self.image
        self.image = None
        if image.format() in (QImage.Format.Format_ARGB32, QImage.Format.Format_ARGB32_Premultiplied):
            with QPainter(image) as painter:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationOver)
                painter.fillRect(image.rect(), Qt.GlobalColor.white)
            image.reinterpretAsFormat(QImage.Format.Format_RGB32)
        self.ready.emit(self.epoch, self.page, image)


class AdjacentPagePreview(QObject):
    # Account for all rasters we retain (even shared Qt demand results), plus
    # the speculative output reserved before dispatch. Qt owns its own cache.
    BYTE_LIMIT = 32 * 1024 * 1024
    DELAY_MS = 20
    request = Signal(int, int, QSize)

    def __init__(self, view, page_size_and_scale):
        super().__init__(view)  # The panel destroys its view stack before the PDF.
        self.view = view
        self.document = view.document()
        self.page_size_and_scale = page_size_and_scale
        self.stock = view.findChild(QPdfPageRenderer, options=Qt.FindChildOption.FindDirectChildrenOnly)
        self.worker = None
        self.thread = None
        self.enabled = True
        self.flight = None
        self.epoch = 0
        self.images = OrderedDict()
        self.prepared = set()
        self.stock_sizes = OrderedDict()
        self.verify_dpr = False
        self.stale = set()
        self.sizes = {}
        self.tops = [view.documentMargins().top()]
        self.page = view.pageNavigator().currentPage()
        self.warm_page = self.page if self.document.status() == QPdfDocument.Status.Ready else None
        self.direction = 1
        self.planned = False
        self.native_only = True
        self.model_connections = []
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._prefetch)
        if self.stock is None:
            return  # A Qt build without an observable demand renderer stays native.
        self.stock.pageRendered.connect(self._stock_ready)
        view.destroyed.connect(self._retire_worker)
        self.document.statusChanged.connect(self._document_changed)
        view.documentChanged.connect(self._document_changed)
        view.pageNavigator().currentPageChanged.connect(self._moved)
        for signal in (view.zoomModeChanged, view.zoomFactorChanged, view.pageSpacingChanged,
                       view.documentMarginsChanged, view.pageModeChanged):
            signal.connect(self._invalidate)
        view.pageModeChanged.connect(self._handoff)
        view.currentSearchResultIndexChanged.connect(self._handoff)
        view.searchModelChanged.connect(self._watch_search)
        self._watch_search(view.searchModel())
        view.viewport().installEventFilter(self)
        view.viewport().update()  # Also arms a viewer enabled with an already warm Qt cache.

    def close(self):
        self.view.viewport().removeEventFilter(self)
        self.view.viewport().update()
        self._retire_worker()
        delete(self)  # Disconnect all signals, including queued completions, on live opt-out.

    def set_enabled(self, enabled):
        # After a late render or DPR switch, the stock cache still needs size
        # checks on handoff. Keep only that guard while prediction is disabled.
        self.enabled = enabled
        self.epoch += 1
        self.timer.stop()
        self.planned = False
        self.images.clear()
        self.prepared.clear()
        self._retire_worker()
        self.warm_page = self.page
        self._handoff()

    @Slot()
    def _retire_worker(self):
        if self.thread is not None:
            self.thread.quit()
            self.thread.wait()  # End any PDF read before the panel reuses or frees the document.
            delete(self.thread)
            self.thread = None
            self.worker = None
        self.flight = None

    def _document_changed(self, *_):
        self._invalidate()
        self._retire_worker()
        self.stock_sizes.clear()
        self.stale.clear()
        self.verify_dpr = False
        self.direction = 1

    def _invalidate(self, *_):
        self.epoch += 1
        self.timer.stop()
        self.planned = False
        self.images.clear()
        self.prepared.clear()
        self.stock_sizes.clear()
        self.warm_page = None
        self.sizes.clear()
        self.tops = [self.view.documentMargins().top()]
        # An old-size request still occupies the single flight until it returns.

    def _watch_search(self, model):
        for connection in self.model_connections:
            QObject.disconnect(connection)
        self.model_connections = []
        if model is not None:
            self.model_connections = [signal.connect(self._handoff) for signal in
                                      (model.searchStringChanged, model.countChanged)]
        self._handoff()

    def _handoff(self, *_):
        model = self.view.searchModel()
        native = (not self.enabled or self.view.pageMode() != QPdfView.PageMode.MultiPage
                  or self.view.currentSearchResultIndex() >= 0
                  or bool(model is not None and (model.searchString() or model.count())))
        if self.native_only != native:
            self.native_only = native
            self.epoch += 1
            self.timer.stop()
            self.planned = False
        # A cleared query with no selection need not trigger a native update.
        self.view.viewport().update()

    def _moved(self, page):
        if page != self.page:
            self.direction = 1 if page > self.page else -1
            self.page = page
            self.timer.stop()
            self.planned = False

    def _size(self, page):
        if page not in self.sizes:
            self.sizes[page] = self.page_size_and_scale(page)
        return self.sizes[page][0]

    def cached_geometry(self, page):
        """Extend the cached prefix on explicit navigation; repeat jumps need no PDF reads."""
        if (not self.enabled or self.view.pageMode() != QPdfView.PageMode.MultiPage
                or self.view.document() is not self.document or not 0 <= page < self.document.pageCount()):
            return None
        for previous in range(len(self.tops) - 1, page):
            self.tops.append(self.tops[-1] + self._size(previous).height() + self.view.pageSpacing())
        self._size(page)
        size, scale = self.sizes[page]
        width = self.view.viewport().width() + self.view.horizontalScrollBar().maximum()
        return ((width - size.width()) // 2, self.tops[page], size.width(), size.height(), scale)

    def _pixels(self, page):
        return self._size(page) * self.view.devicePixelRatioF()

    def _visible(self, budget=8):
        """Cache only the needed prefix. A distant scrollbar jump paints natively while it grows."""
        view = self.view
        vp = view.viewport()
        y = view.verticalScrollBar().value()
        x = view.horizontalScrollBar().value()
        end = y + vp.height()
        width = vp.width() + view.horizontalScrollBar().maximum()
        count = self.document.pageCount()
        if view.pageMode() == QPdfView.PageMode.SinglePage:
            first = self.page
            top = view.documentMargins().top()
            pages = [(first, top)] if 0 <= first < count else []
        else:
            first_unknown = len(self.tops) - 1
            spacing = view.pageSpacing()
            for page in range(first_unknown, min(first_unknown + budget, count)):
                if self.tops[-1] >= end:
                    break
                self.tops.append(self.tops[-1] + self._size(page).height() + spacing)
            if len(self.tops) <= count and self.tops[-1] < end:
                return None
            first = max(0, bisect_right(self.tops, y) - 1)
            stop = min(bisect_right(self.tops, end - 1), len(self.tops) - 1)
            pages = ((page, self.tops[page]) for page in range(first, stop))
        visible = {}
        for page, top in pages:
            size = self._size(page)
            rect = QRect(QPoint((width - size.width()) // 2 - x, top - y), size)
            if rect.intersects(vp.rect()):
                visible[page] = rect
        return visible

    def _make_room(self, extra):
        if extra > self.BYTE_LIMIT:
            return False
        total = sum(image.sizeInBytes() for image in self.images.values())
        while self.images and total + extra > self.BYTE_LIMIT:
            page, image = self.images.popitem(last=False)
            self.prepared.discard(page)
            total -= image.sizeInBytes()
        return True

    def _arm(self):
        ready = self.page == self.warm_page or self.page in self.images or self.page in self.stock_sizes
        if ready and not (self.planned or self.flight or self.native_only or self.timer.isActive()):
            self.timer.start(self.DELAY_MS)

    def _prefetch(self):
        if (self.planned or self.flight or self.native_only or not self.view.viewport().isVisible()
                or self.view.document() is not self.document
                or self.document.status() != QPdfDocument.Status.Ready):
            return
        target = self.page + self.direction
        self.planned = True
        if not 0 <= target < self.document.pageCount():
            return
        visible = self._visible(budget=32)
        if visible is None:
            # A scrollbar jump can skip thousands of page heights. Leave this
            # pose to Qt instead of running speculative layout timers to catch up.
            return
        size = self._pixels(target)
        if (target in visible or target in self.images or self.stock_sizes.get(target) == size
                or size.isEmpty()):
            return
        reserved = 4 * size.width() * size.height()
        if not self._make_room(reserved):
            return
        if len(self.prepared) >= 2:
            oldest = next(page for page in self.images if page in self.prepared)
            self.images.pop(oldest)
            self.prepared.remove(oldest)
        if self.worker is None:
            self._start_worker()
        self.flight = (self.epoch, target, size, reserved)
        self.request.emit(self.epoch, target, size)

    def _start_worker(self):
        self.thread = QThread(self)
        self.worker = _PageWorker(self.document)
        self.worker.moveToThread(self.thread)
        self.thread.finished.connect(self.worker.deleteLater)
        self.request.connect(self.worker.request)
        self.worker.ready.connect(self._prepared_ready)
        self.thread.start()

    @Slot(int, int, QImage)
    def _prepared_ready(self, epoch, page, image):
        if self.flight is None or (epoch, page) != self.flight[:2]:
            return
        _, _, expected, reserved = self.flight
        self.flight = None
        if (epoch == self.epoch and not image.isNull()
                and image.size() == expected and image.sizeInBytes() <= reserved
                and page in (self.page, self.page + self.direction)
                and self.stock_sizes.get(page) != expected):
            self.images[page] = image
            self.prepared.add(page)
            if page == self.page or page in (self._visible() or {}):
                self.view.viewport().update()
        if self.view.viewport().isVisible():
            self._arm()
        else:
            self._retire_worker()

    def _stock_ready(self, page, size, image, _options, _request):
        if (self.view.document() is not self.document or self.document.status() != QPdfDocument.Status.Ready
                or not 0 <= page < self.document.pageCount()):
            return
        self.stock_sizes[page] = size
        self.stock_sizes.move_to_end(page)
        if not self.verify_dpr and len(self.stock_sizes) > 16:
            self.stock_sizes.popitem(last=False)
        if size != self._pixels(page):
            # Qt caches by page alone. Don't delegate a paint of this raster until repaired.
            self.stale.add(page)
            return
        self.stale.discard(page)
        self.images.pop(page, None)
        self.prepared.discard(page)
        reserved = self.flight[-1] if self.flight else 0
        if (self.enabled and not image.isNull() and image.size() == size
                and self._make_room(image.sizeInBytes() + reserved)):
            self.images[page] = image  # Implicit share; no GUI-thread conversion.

    def eventFilter(self, viewport, event):
        kind = event.type()
        if kind == QEvent.Type.DevicePixelRatioChange:
            self._invalidate()
            self.verify_dpr = True  # Qt can retain its old cache at the same logical zoom.
        elif kind == QEvent.Type.Resize:
            self._invalidate()
        elif kind == QEvent.Type.Hide:
            self._invalidate()
            if self.flight is None:
                self._retire_worker()
        elif kind == QEvent.Type.Show:
            self.warm_page = self.page
        elif (kind == QEvent.Type.Paint and self.view.document() is self.document
              and self.document.status() == QPdfDocument.Status.Ready):
            self._arm()
            if self.stale or self.verify_dpr or (self.prepared and not self.native_only):
                return self._paint(viewport, event)
        return False

    def _paint(self, viewport, event):
        visible = self._visible()
        if visible is None:
            if self.stale or self.verify_dpr:
                # Resolve far-jump geometry in bounded batches before exposing
                # a possibly old-scale stock raster. No speculative render here.
                with QPainter(viewport) as painter:
                    painter.fillRect(event.rect(), self.view.palette().brush(QPalette.ColorRole.Dark))
                viewport.update()
                return True
            return False
        repair = [page for page in visible if page in self.stale or (
            self.verify_dpr and self.stock_sizes.get(page) != self._pixels(page))]
        if repair:
            for page in repair:
                self.stock.requestPage(page, self._pixels(page))
            with QPainter(viewport) as painter:
                painter.fillRect(event.rect(), self.view.palette().brush(QPalette.ColorRole.Dark))
            return True
        if self.native_only or self.prepared.isdisjoint(visible):
            return False
        complete = self.images.keys() >= visible.keys()
        if not complete:
            # A pressure-evicted demand image can still be in Qt's cache.
            # Let Qt paint the other pages, then supply our ready part of the seam.
            QPdfView.paintEvent(self.view, event)
        with QPainter(viewport) as painter:
            if complete:
                gaps = QRegion(event.region())
                for rect in visible.values():
                    gaps -= QRegion(rect)
                for gap in gaps:
                    painter.fillRect(gap, self.view.palette().brush(QPalette.ColorRole.Dark))
            for page, rect in visible.items():
                if not complete and page not in self.prepared:
                    continue
                image = self.images[page]
                if image.hasAlphaChannel():
                    painter.fillRect(rect, Qt.GlobalColor.white)
                painter.drawImage(rect, image)
                self.images.move_to_end(page)
        return True
