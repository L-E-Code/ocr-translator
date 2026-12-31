"""
Translating documents into new documents with real text: PDF (the translation replaces the text objects, pictures and
drawings stay), Word, plain text and Markdown. With `translate_pictures` the text inside the pictures of a PDF or Word
document is translated too, drawn over them.

Each kind is a job with the same shape for `core/batch.py`: `count` units of work, `units()` giving one at a time, and
`close(complete)` writing the result, so a cancelled or broken run still leaves what was done ('….partial.*').
No Qt here: whatever draws is handed in (`overlay_factory`, `picture_render`).
"""
import io
import math
import os
from dataclasses import dataclass, replace

import numpy as np
from PIL import Image

from core import inputs, outputs
from core.logger_config import get_logger
from core.placeholders import is_placeholder
from core.reading_modes import MODE_DOCUMENT

logger = get_logger("Documents")

SEGMENTS_PER_UNIT = 24  # paragraphs of a Word or text file translated in one go (progress and cancel between them)
SCANNED_BELOW = 0.2  # a PDF with real text on fewer of its pages than this is a scan, and its pictures are its text


@dataclass
class Options:
    engine: object
    region_key: object = None
    region: tuple = None
    out_dir: str = None  # None: only the report, no translated file
    target_lang: str = ""
    overlay_factory: object = None  # () -> the object that writes the translated text of a PDF (ui/pdf_overlay.py)
    picture_render: object = None  # (image, results) -> image with the translation drawn on it
    translate_pictures: bool = False
    picture_mode: str = MODE_DOCUMENT  # how the text inside pictures is grouped: what `picture_render` expects
    pdf_dpi: int = inputs.DEFAULT_PDF_DPI
    pages: str = None
    also_png: bool = False
    always_ocr: bool = False
    audio: object = None  # core/audio_job.AudioOptions, for the audio files
    is_cancelled: object = lambda: False  # asked in the middle of the units that take long


class Stopped(Exception):
    """A unit that was cancelled before it ended."""


@dataclass
class Unit:
    index: int  # 0-based: page of a PDF, block of paragraphs otherwise
    label: str
    run: object  # () -> (results, source)
    write: object = None  # (results) -> None, for outputs made page by page
    counts: bool = True  # False for a step that translates nothing: with only those done, the file failed
    reuse: object = None  # (path, output position) -> None, for already exported PDF pages


def handles(path, options_have_overlay):
    """Word, text and audio files are always documents; a PDF is one when a translated file with real text is wanted."""
    return inputs.is_audio(path) or inputs.is_text_document(path) or (inputs.is_pdf(path) and options_have_overlay)


def open_job(path, options):
    if inputs.is_audio(path):
        from core.audio_job import AudioJob
        return AudioJob(path, options)
    if inputs.is_pdf(path):
        return PdfJob(path, options)
    return TextJob(path, options)


def unit_count(path):
    """Units of work of a Word or text file (for the progress bar)."""
    job = TextJob(path, Options(engine=None))
    return job.count


def _result(original, translation):
    return {"original": original, "translation": translation, "confidence": 1.0, "is_name": False}


def _good(translation):
    return bool(translation) and not is_placeholder(translation)


def translate_picture(options, image):
    """
    Reads the text of a picture and draws the translation over it. Returns (new picture or None if nothing was
    translated, results).
    """
    results = options.engine.process_image(image, region_key=f"{options.region_key}:pictures", scene_lock=False,
                                           mode=options.picture_mode) or []
    good = [r for r in results if _good(r.get("translation"))]
    if not good or options.picture_render is None:
        return None, results
    drawn = options.picture_render(image, good)
    return (drawn if drawn.shape == image.shape else None), results


class _Job:
    def __init__(self, path, options):
        self.path = path
        self.options = options
        self.written = []
        self.stem = os.path.splitext(os.path.basename(path))[0]
        self.name = os.path.basename(path)

    def _output(self, ext, complete):
        os.makedirs(self.options.out_dir, exist_ok=True)
        suffix = "" if complete else ".partial"
        target = self.options.target_lang or "translated"
        return outputs.unique_path(os.path.join(self.options.out_dir, f"{self.stem}.{target}{suffix}.{ext}"))

    def _translate(self, texts):
        return self.options.engine.translate_paragraphs(texts, region_key=self.options.region_key) if texts else []


class TextJob(_Job):
    """Word, plain text and Markdown: groups of paragraphs, then (Word only, on request) the pictures."""
    def __init__(self, path, options):
        super().__init__(path, options)
        self.ext = os.path.splitext(path)[1].lower().lstrip(".")
        if self.ext == "docx":
            from core.docx_file import DocxFile
            self.doc = DocxFile(path)
        else:
            from core.text_file import TextFile
            self.doc = TextFile(path, getattr(options.engine, "source_lang", None))
        self.groups = math.ceil(len(self.doc.segments) / SEGMENTS_PER_UNIT)
        self.picture_names = list(getattr(self.doc, "pictures", [])) if options.translate_pictures else []
        self.count = max(1, self.groups + len(self.picture_names))
        self.done = 0

    def units(self):
        for index in range(self.count):
            yield Unit(index, self.name, lambda index=index: self._run(index))

    def _run(self, index):
        if index < self.groups:
            segments = self.doc.segments[index * SEGMENTS_PER_UNIT:(index + 1) * SEGMENTS_PER_UNIT]
            texts = [s.text if self.ext == "docx" else s[1] for s in segments]
            results = []
            for segment, text, translation in zip(segments, texts, self._translate(texts)):
                if translation is None:  # nothing to translate (a number, text in another language)
                    continue
                results.append(_result(text, translation))
                if _good(translation):
                    self.doc.write(segment, translation)
            self.done += 1
            return results, self.ext
        results = []
        if index - self.groups < len(self.picture_names):
            results = self._picture(self.picture_names[index - self.groups])
        self.done += 1
        return results, "picture"

    def _picture(self, name):
        try:
            source = Image.open(io.BytesIO(self.doc.read(name)))
            source.load()
        except Exception as e:
            logger.warning(f"{self.name}: the picture {name} could not be read: {e}")
            return []
        if min(source.size) < 48 or getattr(source, "n_frames", 1) > 1:
            return []
        from core.pdf_rewrite import flatten, merged_alpha
        image, alpha = flatten(source)
        drawn, results = translate_picture(self.options, image)
        if drawn is not None:
            result = Image.fromarray(drawn)
            if alpha is not None:
                result.putalpha(Image.fromarray(merged_alpha(alpha, image, drawn)))
            out = io.BytesIO()
            result.save(out, source.format or "PNG", **({"quality": 92} if source.format == "JPEG" else {}))
            self.doc.new_pictures[name] = out.getvalue()
        return results

    def close(self, complete=True):
        if self.options.out_dir and self.done:
            path = self._output(self.ext, complete and self.done >= self.count)
            self.doc.save(path)
            self.written.append(path)


class PdfJob(_Job):
    def __init__(self, path, options):
        super().__init__(path, options)
        import pypdfium2 as pdfium
        from core import pdf_rewrite
        self.data = pdf_rewrite.prepare(path)
        self.doc = pdfium.PdfDocument(self.data)
        self.chosen = inputs.select_pages(options.pages, len(self.doc))
        self.count = len(self.chosen)
        self.writer = pdf_rewrite.new_writer(self.data, self.chosen)
        self.overlay = options.overlay_factory()
        self.placements = {}  # page of the writer -> (page of the overlay, left, bottom)
        self.done = 0
        self.seen_pictures = set()
        self.previous_outputs = {}
        self.scanned = options.always_ocr or self._is_scan()

    def _is_scan(self):
        with_text = 0
        for number in self.chosen:
            page = self.doc[number]
            textpage = page.get_textpage()
            with_text += textpage.count_chars() >= inputs.MIN_TEXT_LAYER_CHARS
            textpage.close()
            page.close()
        return with_text < SCANNED_BELOW * len(self.chosen)

    def units(self):
        for position, number in enumerate(self.chosen):
            yield Unit(number, self.name, lambda position=position: self._run(position),
                       reuse=lambda artifact, position=position: self._reuse(position, artifact))

    def _reuse(self, position, artifact):
        from pypdf import PdfReader
        from pypdf.generic import NameObject
        path, exported_position = artifact
        if path not in self.previous_outputs:
            self.previous_outputs[path] = PdfReader(path)
        page = self.writer.pages[position]  # the page itself stays: bookmarks and links point to it
        made = self.previous_outputs[path].pages[exported_position]
        for key in ("/Contents", "/Resources"):
            if key in made:
                page[NameObject(key)] = made.raw_get(key).clone(self.writer)
            elif key in page:
                del page[key]
        self.done = position + 1

    def _run(self, position):
        from core import pdf_layout
        page = self.doc[self.chosen[position]]
        try:
            layout = pdf_layout.analyze(page)
            if self.options.always_ocr or (layout.is_picture and (self.scanned or layout.hidden_chars)):
                results, source = self._scanned_page(position, page, layout), "ocr"
            else:
                results, source = self._text_page(position, page, layout), "pdf-text"
                if self.options.translate_pictures:
                    results += self._pictures(position)
        finally:
            page.close()
            self.done = position + 1
        return results, source

    def _render(self, page, layout):
        scale = min(self.options.pdf_dpi / 72.0, inputs.PDF_MAX_SIDE / max(layout.width, layout.height, 1.0))
        return np.array(page.render(scale=scale).to_pil().convert("RGB")), scale

    def _write_over_picture(self, position, layout, image, scale, results):
        """Replaces a page by its picture without the original words, with the translation written as text."""
        from core import pdf_rewrite
        background, blocks = self.overlay.picture_blocks(image, results, scale)
        if not blocks:
            return
        index = self.overlay.add_page(layout.width, layout.height, blocks, [], background)
        pdf_rewrite.blank(self.writer.pages[position])
        self.placements[position] = (index, layout.left, layout.bottom)

    def _scanned_page(self, position, page, layout):
        from core.batch import crop
        image, scale = self._render(page, layout)
        cut, offset_x, offset_y = crop(image, self.options.region)
        results = self.options.engine.process_image(cut, offset_x=offset_x, offset_y=offset_y,
                                                    region_key=self.options.region_key, scene_lock=False,
                                                    mode=MODE_DOCUMENT) or []
        self._write_over_picture(position, layout, image, scale, results)
        return results

    def _in_region(self, block, layout):
        if not self.options.region:
            return True
        fx, fy, fw, fh = self.options.region
        cx, cy = (block.rect[0] + block.rect[2]) / 2 / layout.width, (block.rect[1] + block.rect[3]) / 2 / layout.height
        return fx <= cx <= fx + fw and fy <= cy <= fy + fh

    def _text_page(self, position, page, layout):
        from core import pdf_rewrite
        wanted = [b for b in layout.paragraphs if self._in_region(b, layout)]
        translations = self._translate([b.text for b in wanted])
        results = [_result(b.text, t) for b, t in zip(wanted, translations) if t is not None]
        new_text = {id(b): t for b, t in zip(wanted, translations) if _good(t)}
        if not new_text:
            return results
        blocks = [replace(b, text=new_text[id(b)]) for b in wanted if id(b) in new_text]
        remove = set().union(*(b.ops for b in blocks))
        # One text object can draw two pieces (two cells of a table): if one goes, the other is written again as it was
        kept = [b for b in layout.paragraphs if id(b) not in new_text]
        while True:
            shared = [b for b in kept if b.ops & remove]
            if not shared:
                break
            for b in shared:
                kept.remove(b)
                blocks.append(replace(b))
                remove |= b.ops
        obstacles = [b.rect for b in layout.paragraphs] + list(layout.images)
        index = self.overlay.add_page(layout.width, layout.height, blocks, obstacles)
        try:
            pdf_rewrite.remove_text(self.writer, self.writer.pages[position], layout, remove)
        except Exception as e:  # an unusual content stream: the page becomes a picture with real text on it
            logger.warning(f"{self.name} page {self.chosen[position] + 1}: could not remove the original text ({e}).")
            image, scale = self._render(page, layout)
            items = [{"translation": b.text, "is_name": False,
                      "box": [[b.rect[0] * scale, b.rect[1] * scale], [b.rect[2] * scale, b.rect[3] * scale]]} for b in blocks]
            self._write_over_picture(position, layout, image, scale, items)
            return results
        self.placements[position] = (index, layout.left, layout.bottom)
        return results

    def _pictures(self, position):
        from core import pdf_rewrite
        results = []
        for number, obj, picture in pdf_rewrite.pictures(self.writer.pages[position]):
            if number in self.seen_pictures:
                continue
            self.seen_pictures.add(number)
            try:
                image, alpha = pdf_rewrite.flatten(picture)
                drawn, found = translate_picture(self.options, image)
                results += found
                if drawn is not None:
                    pdf_rewrite.replace_picture(self.writer, obj, image, drawn, alpha)
            except Exception as e:
                logger.warning(f"{self.name} page {self.chosen[position] + 1}: a picture was kept as it was: {e}")
        return results

    def close(self, complete=True):
        from core import pdf_rewrite
        try:
            overlay = self.overlay.finish()
            if not (self.options.out_dir and self.done):
                return
            for position in range(self.count - 1, self.done - 1, -1):  # a stopped run keeps the pages it reached
                del self.writer.pages[position]
            path = self._output("pdf", complete and self.done >= self.count)
            pdf_rewrite.save(self.writer, path, overlay, self.placements)
            self.written.append(path)
            if self.options.also_png:
                self._pngs(path)
        finally:
            self.doc.close()

    def _pngs(self, path):
        writer = outputs.PngWriter(self.path, self.options.out_dir, self.options.target_lang)
        for page in inputs.iter_pages(path, self.options.pdf_dpi, use_text_layer=False):
            writer.add(page._replace(index=self.chosen[page.index], count=len(self.doc)), page.image)
        self.written.extend(writer.written)
