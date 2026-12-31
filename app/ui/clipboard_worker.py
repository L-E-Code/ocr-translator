"""
Translates the text another program copies to the clipboard (a text hooker such as Textractor), with no screen reading.
It has the interface of WorkerThread, so the launcher drives both in the same way.
"""
import re
import threading
import time

from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import QApplication

from core.languages import joins_with_space
from core.logger_config import get_logger
from core.placeholders import is_placeholder
from ui.worker import FAILURE_ALERT, FAILURE_PAUSE, RETRY_FAILED

logger = get_logger("ClipboardWorker")

MAX_CHARS = 4000  # a longer text is not a line of dialogue: something else was copied
# Formats with which password managers ask other programs not to read what they copy
PRIVATE_FORMATS = ("ExcludeClipboardContentFromMonitorProcessing", "Clipboard Viewer Ignore")


def is_private(mime):
    return any(name in fmt for fmt in mime.formats() for name in PRIVATE_FORMATS)


def paragraphs(text, separator):
    """The paragraphs of a copied text (separated by an empty line), each on one line."""
    parts = [separator.join(line.strip() for line in part.splitlines() if line.strip())
             for part in re.split(r"\n[ \t\u3000]*\n", text.replace("\r\n", "\n"))]
    return [p for p in parts if p]


class ClipboardWorker(QThread):
    update_signal = pyqtSignal(list)
    info_signal = pyqtSignal(dict)
    region_cleared = pyqtSignal(object)
    health_signal = pyqtSignal(str, bool, str)
    capture_status = pyqtSignal(bool, str)

    def __init__(self, ocr_engine):
        super().__init__()
        self.ocr_engine = ocr_engine
        self.running = True
        self.paused = False
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._pending = None  # (text, translate again)
        self._last = ""
        self._retry_at = None
        self._failures = 0
        self._clipboard = QApplication.clipboard()
        self._clipboard.dataChanged.connect(self._on_copied)  # runs in the interface thread, which owns the clipboard

    def _on_copied(self):
        if not self.running or self.paused or self._clipboard.ownsClipboard():
            return  # (what this program copies, such as a translation, is not for translating)
        mime = self._clipboard.mimeData()
        if mime is None or is_private(mime) or not mime.hasText():
            return
        text = mime.text().strip()
        if text and len(text) <= MAX_CHARS:
            self._ask(text)

    def _ask(self, text, again=False):
        with self._lock:
            self._pending = (text, again)
        self._wake.set()

    def set_paused(self, is_paused):
        self.paused = is_paused

    def request_reload(self):
        """Translates the last text again."""
        if self._last:
            self._ask(self._last, again=True)

    def request_refresh(self):
        """Shows the last text again (one of its translations was corrected)."""
        if self._last:
            self._ask(self._last)

    def _deliver(self, results, info=None):
        if not self.running:
            return
        failed = any(is_placeholder(r.get("translation")) for r in results or [])
        self._retry_at = time.time() + RETRY_FAILED if failed else None
        if results:
            for r in results:
                r["region"] = None
            self.update_signal.emit(results)
        if info:
            self.info_signal.emit(dict(info))

    def _translate(self, text, again):
        separator = " " if joins_with_space(self.ocr_engine.source_lang) else ""
        boxes = [([[0, i], [1, i], [1, i + 1], [0, i + 1]], part, 1.0, False)
                 for i, part in enumerate(paragraphs(text, separator))]

        def on_intermediate(items):
            if self.running and items:
                self.update_signal.emit([{**item, "region": None} for item in items])

        results = self.ocr_engine.process_image(
            None, on_intermediate=on_intermediate, on_translated=self._deliver, force_reload=again, scene_lock=False,
            prefetched_boxes=boxes)
        if results is not None:  # None: it arrives later through on_translated
            self._deliver(results, getattr(self.ocr_engine, "last_translation_info", None))

    def run(self):
        logger.info("ClipboardWorker started.")
        while self.running:
            self._wake.wait(0.5)
            self._wake.clear()
            with self._lock:
                job, self._pending = self._pending, None
            if job is None and self._retry_at is not None and time.time() >= self._retry_at and not self.paused:
                job = (self._last, True)  # no service translated it: tries again
            if job is None or not self.running:
                continue
            self._last, self._retry_at = job[0], None
            try:
                self._translate(*job)
            except Exception as e:
                logger.error(f"Error while translating the copied text: {e}", exc_info=True)
                self._failures += 1
                if self._failures == FAILURE_ALERT:
                    self.health_signal.emit("ocr", False, str(e)[:120])
                time.sleep(FAILURE_PAUSE)
                continue
            if self._failures >= FAILURE_ALERT:
                self.health_signal.emit("ocr", True, "")
            self._failures = 0
        logger.info("ClipboardWorker finished.")

    def stop(self):
        self.running = False
        try:
            self._clipboard.dataChanged.disconnect(self._on_copied)
        except TypeError:
            pass  # already disconnected
        self._wake.set()
