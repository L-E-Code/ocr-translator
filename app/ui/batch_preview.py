"""Before / after preview of one file of a batch translation."""
from bisect import bisect_left, bisect_right
from contextlib import closing
from copy import deepcopy
from functools import partial
import os

from PIL import Image
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QMessageBox,
                             QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSlider, QTextEdit, QVBoxLayout)
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap

from core import inputs, outputs as output_files
from core.logger_config import get_logger
from core.placeholders import is_placeholder
from ui.i18n import tr

logger = get_logger("Batch")
OCR_REVIEW_THRESHOLD = 0.75


def review_flags(block):
    flags = []
    confidence = block.get("confidence")
    if (not block.get("original_corrected") and block.get("source", "ocr") == "ocr"
            and confidence is not None and 0 < confidence < OCR_REVIEW_THRESHOLD):
        flags.append(tr("Review OCR"))
    if is_placeholder(block.get("translation")):
        flags.append(tr("Translation incomplete"))
    return flags


class BlockTranslationWorker(QThread):
    def __init__(self, translator, text, is_name, parent):
        super().__init__(parent)
        self.translator = translator
        self.text = text
        self.is_name = is_name
        self.translation = None

    def run(self):
        try:
            self.translation, _ = self.translator.translate_with_info(self.text, is_name=self.is_name)
        except Exception:
            logger.warning("Could not retranslate preview block", exc_info=True)


class CorrectedExportWorker(QThread):
    def __init__(self, exported, destination, replacements, parent):
        super().__init__(parent)
        self.exported = exported
        self.destination = destination
        self.replacements = replacements
        self.error = None

    def run(self):
        try:
            output_files.export_corrected_copy(self.exported, self.destination, self.replacements)
        except Exception as error:
            self.error = str(error)
            logger.warning("Could not export corrected copy", exc_info=True)


class BlockReviewDialog(QDialog):
    def __init__(self, block, translator, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Review block"))
        self.resize(620, 280)
        self.translator = translator
        self.is_name = block.get("is_name", False)
        self.worker = None
        root = QVBoxLayout(self)
        panes = QHBoxLayout()
        self.original = QPlainTextEdit(block.get("original") or "")
        self.translation = QPlainTextEdit(block.get("translation") or "")
        for title, field in ((tr("Original"), self.original), (tr("Translated"), self.translation)):
            pane = QVBoxLayout()
            label = QLabel(title)
            label.setBuddy(field)
            pane.addWidget(label)
            pane.addWidget(field)
            panes.addLayout(pane, 1)
        root.addLayout(panes)
        self.status = QLabel(", ".join(review_flags(block)))
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        actions = QHBoxLayout()
        self.retry = QPushButton(tr("Retranslate this block"))
        self.apply = QPushButton(tr("Apply corrections"))
        self.cancel = QPushButton(tr("Cancel"))
        self.retry.clicked.connect(self.retranslate)
        self.apply.clicked.connect(self.accept)
        self.cancel.clicked.connect(self.reject)
        for button in (self.retry, self.apply, self.cancel):
            button.setAutoDefault(False)
            actions.addWidget(button)
        root.addLayout(actions)
        self.original.textChanged.connect(self.update_buttons)
        self.translation.textChanged.connect(self.update_buttons)
        self.update_buttons()

    def update_buttons(self):
        idle = self.worker is None
        has_original = bool(self.original.toPlainText().strip())
        self.retry.setEnabled(idle and has_original and self.translator is not None)
        self.apply.setEnabled(idle and has_original and bool(self.translation.toPlainText().strip()))
        self.cancel.setEnabled(idle)
        self.original.setReadOnly(not idle)
        self.translation.setReadOnly(not idle)

    def retranslate(self):
        if not self.retry.isEnabled():
            return
        self.worker = BlockTranslationWorker(self.translator, self.original.toPlainText().strip(), self.is_name, self)
        self.worker.finished.connect(self.translation_finished)
        self.status.setText(tr("Retranslating block…"))
        self.update_buttons()
        self.worker.start()

    def translation_finished(self):
        worker, self.worker = self.worker, None
        text = worker.translation
        worker.deleteLater()
        if text and text.strip() and not is_placeholder(text):
            self.translation.setPlainText(text.strip())
            self.status.clear()
        else:
            self.status.setText(tr("Could not retranslate this block. The current text was kept."))
        self.update_buttons()

    def done(self, result):
        if self.worker is None:
            super().done(result)


def read_page(path, pdf_dpi, index):
    """Read an original or exported page by its zero-based index."""
    try:
        selection = str(index + 1) if inputs.is_pdf(path) else None
        with closing(inputs.iter_pages(path, pdf_dpi, selection, use_text_layer=False)) as pages:
            return next((page.image for page in pages if page.index == index), None)
    except Exception as e:
        logger.warning(f"Preview: could not read {os.path.basename(path)}: {e}")
        return None


class PagePreview(QScrollArea):
    """Fit-to-view images with zoom and a normalized scroll position."""
    position_changed = pyqtSignal(float, float)

    def __init__(self):
        super().__init__()
        self._pixmap = None
        self._zoom = 1.0
        self._position = (0.5, 0.5)
        self._updating = False
        self._drag = None
        self._image = QLabel()
        self._image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setWidget(self._image)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(240, 160)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        for scrollbar in self._scrollbars():
            scrollbar.valueChanged.connect(self._scrolled)

    def _scrollbars(self):
        return self.horizontalScrollBar(), self.verticalScrollBar()

    def set_image(self, image_rgb):
        if image_rgb is None:
            self._pixmap = None
        else:
            height, width = image_rgb.shape[:2]
            image = QImage(image_rgb.data, width, height, 3 * width, QImage.Format.Format_RGB888).copy()
            self._pixmap = QPixmap.fromImage(image)
        self._rescale()

    def set_zoom(self, percent):
        self._zoom = percent / 100
        self._rescale()

    def set_position(self, horizontal, vertical):
        self._position = (horizontal, vertical)
        self._updating = True
        try:
            for scrollbar, fraction in zip(self._scrollbars(), self._position):
                scrollbar.setValue(round(fraction * scrollbar.maximum()))
        finally:
            self._updating = False

    def _scrolled(self):
        if self._updating:
            return
        self._position = tuple(scrollbar.value() / scrollbar.maximum() if scrollbar.maximum() else fraction
                               for scrollbar, fraction in zip(self._scrollbars(), self._position))
        self.position_changed.emit(*self._position)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rescale()

    def _rescale(self):
        self._updating = True
        try:
            if self._pixmap is None:
                self._image.setText(tr("The file could not be read."))
                self._image.adjustSize()
            else:
                size = self._pixmap.size().scaled(self.maximumViewportSize(), Qt.AspectRatioMode.KeepAspectRatio)
                scaled = self._pixmap.scaled(size * self._zoom, Qt.AspectRatioMode.KeepAspectRatio,
                                             Qt.TransformationMode.SmoothTransformation)
                self._image.setPixmap(scaled)
                self._image.resize(scaled.size())
        finally:
            self._updating = False
        self.set_position(*self._position)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and any(bar.maximum() for bar in self._scrollbars()):
            self._drag = event.position().toPoint()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag is None:
            super().mouseMoveEvent(event)
            return
        position = event.position().toPoint()
        delta = position - self._drag
        self._drag = position
        horizontal, vertical = self._scrollbars()
        horizontal.setValue(horizontal.value() - delta.x())
        vertical.setValue(vertical.value() - delta.y())
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._drag is not None and event.button() == Qt.MouseButton.LeftButton:
            self._drag = None
            self.viewport().unsetCursor()
            event.accept()
        else:
            super().mouseReleaseEvent(event)


class PreviewDialog(QDialog):
    """
    Pages of a file next to their translations. Without a translated picture (only the text was exported) the
    right side shows the translated lines instead.
    """
    def __init__(self, source, outputs, rows, pdf_dpi=inputs.DEFAULT_PDF_DPI, pages=None, parent=None,
                 editable=None, renderer=None, output_pages=(), incomplete_pages=(), translator=None):
        super().__init__(parent)
        self.setObjectName("root")
        self.setWindowTitle(tr("Preview — {name}", name=os.path.basename(source)))
        self.resize(1100, 560)
        self.export_worker = None

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)
        panes = QHBoxLayout()
        panes.setSpacing(14)

        # No page to show: the original paragraphs instead
        text_document = inputs.is_text_document(source) or inputs.is_audio(source)
        if outputs and not output_pages and not text_document:  # not said which: the first page is the first exported
            output_pages = [min((r["page"] - 1 for r in rows), default=0)]
        output_positions = {index: position for position, index in enumerate(output_pages)}

        left = QVBoxLayout()
        left.addWidget(self._title(tr("Original")))
        self.original = QTextEdit() if text_document else PagePreview()
        if text_document:
            self.original.setReadOnly(True)
        left.addWidget(self.original, 1)
        panes.addLayout(left, 1)

        right = QVBoxLayout()
        right.addWidget(self._title(tr("Translated")))
        self.translated = PagePreview()
        self.text = QTextEdit()
        self.text.setReadOnly(True)
        right.addWidget(self.translated, 1)
        right.addWidget(self.text, 1)
        panes.addLayout(right, 1)
        root.addLayout(panes, 1)
        page_status = QLabel()
        page_status.setWordWrap(True)
        root.addWidget(page_status)

        row = QHBoxLayout()
        page_picker = QComboBox()
        incomplete = QCheckBox(tr("Incomplete pages only"))
        incomplete.setEnabled(bool(incomplete_pages))
        indexes = {r["page"] - 1 for r in rows} | set(output_pages) | set(incomplete_pages) | set(editable or {})
        if not text_document:
            try:
                count = inputs.count_pages(source)
                indexes.update(inputs.select_pages(pages if inputs.is_pdf(source) else None, count))
            except Exception as error:
                logger.warning(f"Preview: could not count pages: {error}")
        row.addWidget(page_picker)
        row.addWidget(incomplete)
        if not text_document:
            self._add_zoom(row)

        def update_page_status():
            index = page_picker.currentData()
            blocks = (editable or {}).get(index)
            if blocks is None:
                blocks = [entry for entry in rows if index is not None and entry["page"] == index + 1]
            flags = dict.fromkeys(flag for block in blocks for flag in review_flags(block))
            page_status.setText(" · ".join(flags))
            page_status.setVisible(bool(flags))

        def display_page():
            index = page_picker.currentData()
            page_rows = [entry for entry in rows if entry["page"] == index + 1] if index is not None else []
            if text_document:
                self.original.setPlainText(self._rows_text(page_rows, "original"))
            else:
                self.original.set_image(read_page(source, pdf_dpi, index) if index is not None else None)
            image = None
            position = output_positions.get(index)
            if outputs and position is not None:
                if inputs.is_pdf(outputs[0]) or inputs.is_archive(outputs[0]):
                    image = read_page(outputs[0], pdf_dpi, position)
                elif position < len(outputs):
                    image = read_page(outputs[position], pdf_dpi, 0)
            self.translated.setVisible(image is not None)
            self.text.setVisible(image is None)
            if image is not None:
                self.translated.set_image(image)
            else:
                self.text.setPlainText(self._rows_text(page_rows) or tr("Nothing was translated in this file."))
            update_page_status()

        def fill_pages():
            selected = page_picker.currentData()
            page_picker.blockSignals(True)
            page_picker.clear()
            for index in sorted(incomplete_pages if incomplete.isChecked() else indexes or {0}):
                page_picker.addItem(tr("Page {n}", n=index + 1), index)
            page_picker.setCurrentIndex(max(0, page_picker.findData(selected)))
            page_picker.blockSignals(False)
            page_picker.currentIndexChanged.emit(page_picker.currentIndex())

        page_picker.currentIndexChanged.connect(display_page)
        incomplete.toggled.connect(fill_pages)
        if editable and renderer:
            editor_row = QHBoxLayout()
            self._add_editor(editor_row, source, outputs, editable, renderer, page_picker, translator,
                             update_page_status, output_positions, incomplete)
            editor_row.addStretch(1)
            root.addLayout(editor_row)
        fill_pages()
        row.addStretch(1)
        close = QPushButton(tr("Close"))
        close.clicked.connect(self.accept)
        row.addWidget(close)
        root.addLayout(row)

    def _add_zoom(self, row):
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(100, 300)
        slider.setSingleStep(10)
        slider.setPageStep(50)
        slider.setValue(100)
        slider.setFixedWidth(108)
        slider.setAccessibleName(tr("Preview zoom"))
        slider.setToolTip(tr("Preview zoom"))
        percent_label = QLabel("100%")
        percent_label.setMinimumWidth(percent_label.fontMetrics().horizontalAdvance("300%"))

        def zoom(percent):
            self.original.set_zoom(percent)
            self.translated.set_zoom(percent)
            percent_label.setText(f"{percent}%")

        self.original.position_changed.connect(self.translated.set_position)
        self.translated.position_changed.connect(self.original.set_position)
        slider.valueChanged.connect(zoom)
        row.addWidget(slider)
        row.addWidget(percent_label)

    def _add_editor(self, row, source, outputs, editable, renderer, pages, translator, update_page_status,
                    output_positions, incomplete):
        render, dpi = renderer
        blocks = QComboBox()
        blocks.setMaximumWidth(240)
        edit = QPushButton(tr("Review block"))
        save = QPushButton(tr("Save corrected PNG"))
        save_copy = QPushButton(tr("Save corrected copy…"))
        previous = self._arrow("◀", tr("Previous flagged block"))
        following = self._arrow("▶", tr("Next flagged block"))
        exported = outputs[0] if outputs else ""
        extension = os.path.splitext(exported)[1].lower()
        current = {"image": None, "result": None}
        flagged = []

        def position():
            return (pages.currentData() if pages.currentData() is not None else -1, blocks.currentIndex())

        def update_navigation():
            previous.setEnabled(bisect_left(flagged, position()) > 0)
            following.setEnabled(bisect_right(flagged, position()) < len(flagged))

        def refresh_flagged():
            flagged[:] = [(index, number) for index in sorted(editable)
                          for number, item in enumerate(editable[index]) if review_flags(item)]
            update_navigation()

        def jump(direction):
            target = bisect_left(flagged, position()) - 1 if direction < 0 else bisect_right(flagged, position())
            if not 0 <= target < len(flagged):
                return
            page, block = flagged[target]
            if pages.findData(page) < 0:
                incomplete.setChecked(False)
            pages.setCurrentIndex(pages.findData(page))
            blocks.setCurrentIndex(block)

        def corrected_pages():
            return {index: items for index, items in editable.items()
                    if index in output_positions and any(item.get("preview_edited") for item in items)}

        def update_copy():
            save_copy.setEnabled(bool(corrected_pages()))

        def render_correction(index, items):
            image = read_page(source, dpi, index)
            if image is None:
                raise ValueError(tr("The file could not be read."))
            return render(image, items)

        def export_copy():
            partial_stem, _ = os.path.splitext(exported)
            default = output_files.unique_path(f"{partial_stem}.edited{extension}")
            file_type = f"{extension[1:].upper()} (*{extension})"
            path, _ = QFileDialog.getSaveFileName(self, tr("Save corrected copy…"), default, file_type)
            if not path:
                return
            if not path.lower().endswith(extension):
                path += extension
            replacements = {output_positions[index]: partial(render_correction, index, deepcopy(items))
                            for index, items in corrected_pages().items()}
            self.export_worker = CorrectedExportWorker(exported, path, replacements, self)
            self.export_worker.finished.connect(self._export_finished)
            self.setEnabled(False)
            self.export_worker.start()

        def display():
            current["result"] = None
            save.setEnabled(False)
            index = pages.currentData()
            if current["image"] is None:
                return
            # Without corrections the exported page is already on the screen: drawing it again would only take time
            if index in output_positions and not any(item.get("preview_edited") for item in editable[index]):
                return
            try:
                current["result"] = render(current["image"], editable[index])
                self.translated.set_image(current["result"])
                self.translated.show()
                self.text.hide()
                save.setEnabled(True)
            except Exception as error:
                QMessageBox.warning(self, tr("Edit translation"), str(error))

        def select_page():
            index = pages.currentData()
            blocks.clear()
            for number, result in enumerate(editable.get(index, ())):
                label = " ".join(result.get("original", "").split())
                flags = review_flags(result)
                suffix = f" [{', '.join(flags)}]" if flags else ""
                blocks.addItem(f"{number + 1} · {label[:48]}{suffix}", number)
                if flags:
                    blocks.setItemData(number, ", ".join(flags), Qt.ItemDataRole.ToolTipRole)
            current["image"] = read_page(source, dpi, index) if blocks.count() else None
            edit.setEnabled(current["image"] is not None)
            display()
            update_navigation()

        def edit_translation():
            number = blocks.currentData()
            result = editable[pages.currentData()][number]
            dialog = BlockReviewDialog(result, translator, self)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                original = dialog.original.toPlainText().strip()
                translation = dialog.translation.toPlainText().strip()
                if original != result["original"] or translation != result.get("translation"):
                    result["preview_edited"] = True
                if original != result["original"]:
                    result["original"] = original
                    result["original_corrected"] = True
                result["translation"] = translation
                select_page()
                blocks.setCurrentIndex(number)
                update_page_status()
                update_copy()
                refresh_flagged()
            dialog.deleteLater()

        def save_picture():
            stem = os.path.splitext(os.path.basename(source))[0]
            folder = os.path.dirname(outputs[0]) if outputs else os.path.dirname(source)
            default = output_files.unique_path(os.path.join(folder, f"{stem}.p{pages.currentData() + 1}.edited.png"))
            path, _ = QFileDialog.getSaveFileName(self, tr("Save corrected PNG"), default, "PNG (*.png)")
            if path:
                try:
                    Image.fromarray(current["result"]).save(path, format="PNG")
                except (OSError, ValueError) as error:
                    QMessageBox.warning(self, tr("Save corrected PNG"), str(error))

        pages.currentIndexChanged.connect(select_page)
        blocks.currentIndexChanged.connect(update_navigation)
        previous.clicked.connect(lambda: jump(-1))
        following.clicked.connect(lambda: jump(1))
        edit.clicked.connect(edit_translation)
        save.clicked.connect(save_picture)
        for widget in (previous, following, blocks, edit, save):
            row.addWidget(widget)
        refresh_flagged()
        if extension in {".pdf", ".cbz"}:
            row.addWidget(save_copy)
            save_copy.clicked.connect(export_copy)
            update_copy()

    def _export_finished(self):
        worker, self.export_worker = self.export_worker, None
        self.setEnabled(True)
        if worker.error:
            QMessageBox.warning(self, tr("Save corrected copy…"), worker.error)
        else:
            QMessageBox.information(self, tr("Save corrected copy…"), tr("Saved to {path}", path=worker.destination))
        worker.deleteLater()

    def done(self, result):
        if self.export_worker is None:
            super().done(result)

    @staticmethod
    def _arrow(symbol, label):
        button = QPushButton(symbol)  # text, not an icon of the system: those are black, also on the dark theme
        button.setFixedWidth(44)
        button.setAutoDefault(False)
        button.setToolTip(label)
        button.setAccessibleName(label)
        return button

    @staticmethod
    def _title(text):
        label = QLabel(text)
        label.setObjectName("muted")
        return label

    @staticmethod
    def _rows_text(rows, column="translation"):
        lines = []
        for r in rows:
            head = f"{r['speaker']}: " if r.get("speaker") else ""
            flags = review_flags(r)
            status = f"[{', '.join(flags)}] " if flags else ""
            lines.append(f"{status}{head}{r[column]}")
        return "\n\n".join(lines)
