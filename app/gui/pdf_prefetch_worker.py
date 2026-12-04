"""Local, immutable PDF input and a single speculative render queue for the application."""
from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass, field
from tempfile import TemporaryFile
from threading import Event

from PySide6.QtCore import QEventLoop, QFile, QFileDevice, QIODevice, QObject, QSize, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QImage, QPainter
from PySide6.QtPdf import QPdfDocument, QPdfPageRenderer
from PySide6.QtWidgets import QApplication
from shiboken6 import delete

from app.core.file_observation import file_signature


class PdfSnapshot:
    """Copy the observed file once, on the render thread. Jobs use the private copy."""

    def __init__(self, source):
        self.identity = source
        self.path, self.signature, self.digest = source
        self.file = None

    def __del__(self):
        # Active jobs hold the snapshot even after their originating panel is gone.
        if self.file is not None:
            self.file.close()

    def matches(self):
        return file_signature(self.path) == self.signature

    def _matches_fd(self, stream):
        s = os.fstat(stream.fileno())
        return stat.S_ISREG(s.st_mode) and self.signature == (
            s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)

    def device(self, cancelled):
        if not self.matches() or cancelled.is_set():
            return None
        if self.file is None:
            # Pin the opened file through the copy. A rename cannot substitute
            # another inode; an in-place writer invalidates the end observation.
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as stream:
                if not self._matches_fd(stream):
                    return None
                copy = TemporaryFile()
                try:
                    digest = hashlib.sha256() if self.digest else None
                    while not cancelled.is_set():
                        chunk = stream.read(256 * 1024)
                        if not chunk:
                            break
                        copy.write(chunk)
                        if digest:
                            digest.update(chunk)
                    if (cancelled.is_set() or not self._matches_fd(stream) or not self.matches()
                            or copy.tell() != self.signature[2] or (digest and digest.hexdigest() != self.digest)):
                        return None
                    copy.flush()
                    self.file = copy
                finally:
                    if self.file is not copy:
                        copy.close()
        device = QFile()
        if device.open(self.file.fileno(), QIODevice.OpenModeFlag.ReadOnly,
                       QFileDevice.FileHandleFlag.DontCloseHandle) and device.seek(0):
            return device
        return None


@dataclass(eq=False)
class RenderJob:
    owner: object
    source: PdfSnapshot
    epoch: int
    page: int
    size: QSize
    cancelled: Event = field(default_factory=Event)


def render_page(job):
    device = job.source.device(job.cancelled)
    if device is None:
        return QImage()
    document = QPdfDocument()
    try:
        document.load(device)
        if (job.cancelled.is_set() or document.status() != QPdfDocument.Status.Ready
                or not 0 <= job.page < document.pageCount()):
            return QImage()
        return _render_document(document, job)
    finally:
        delete(document)
        device.close()


def _render_document(document, job):
    renderer = QPdfPageRenderer()
    try:
        loop = QEventLoop()
        result = []

        def rendered(_page, _size, image, _options, _request):
            result.append(QImage(image))
            loop.quit()

        # The queued Qt renderer runs PDFium in C++ on this pool thread.
        renderer.setDocument(document)
        renderer.pageRendered.connect(rendered, Qt.ConnectionType.DirectConnection)
        if not renderer.requestPage(job.page, job.size):
            return QImage()
        loop.exec()
        if job.cancelled.is_set() or not result:
            return QImage()
        image = result.pop()
        # The native event has returned. We own its sole raster and can flatten in place.
        if image.format() in (QImage.Format.Format_ARGB32, QImage.Format.Format_ARGB32_Premultiplied):
            with QPainter(image) as painter:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationOver)
                painter.fillRect(image.rect(), Qt.GlobalColor.white)
            image.reinterpretAsFormat(QImage.Format.Format_RGB32)
        return image
    finally:
        delete(renderer)


class RenderQueue(QObject):
    finished = Signal(object, QImage)
    delivered = Signal(object, QImage)

    @classmethod
    def instance(cls):
        app = QApplication.instance()
        queue = getattr(app, "_pdf_prefetch_queue", None)
        if queue is None:
            queue = cls(app)
            app._pdf_prefetch_queue = queue
        return queue

    def __init__(self, app):
        super().__init__(app)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.active = self.pending = None
        self.stopping = False
        self.finished.connect(self._completed, Qt.ConnectionType.QueuedConnection)
        app.aboutToQuit.connect(self._shutdown)
        app.destroyed.connect(self._shutdown)

    def submit(self, job):
        if self.stopping:
            self.delivered.emit(job, QImage())
        elif self.active is None:
            self._start(job)
        else:
            previous, self.pending = self.pending, job
            if previous is not None:
                previous.cancelled.set()
                self.delivered.emit(previous, QImage())

    def _start(self, job):
        self.active = job

        def run():
            image = QImage()
            try:
                if not job.cancelled.is_set():
                    image = render_page(job)
            except OSError:
                pass  # Disappearing input or unavailable local scratch leaves demand rendering to Qt.
            finally:
                self.finished.emit(job, image if not job.cancelled.is_set() else QImage())

        self.pool.start(run)

    def cancel(self, owner):
        if self.active is not None and self.active.owner is owner:
            self.active.cancelled.set()
        if self.pending is not None and self.pending.owner is owner:
            self.pending.cancelled.set()
            self.pending = None

    @Slot(object, QImage)
    def _completed(self, job, image):
        self.active = None
        next_job, self.pending = self.pending, None
        if next_job is not None and not self.stopping:
            self._start(next_job)
        self.delivered.emit(job, image)

    @Slot()
    def _shutdown(self):
        self.stopping = True
        self.pending = None
        if self.active is not None:
            self.active.cancelled.set()
        # Only application exit joins. Panel opt-out, deletion and reload never wait.
        self.pool.waitForDone()
