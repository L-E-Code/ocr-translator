"""
Batch translation of files: reads each page with the engine already loaded for the live mode, translates it and
collects the lines for a text report. No Qt in here, so it can be tested with a fake engine; the thread that runs it
is `ui/batch_worker.py`.
"""
import csv
from copy import deepcopy
import os
import time

from core import documents, inputs, outputs
from core.reading_modes import MODE_DIALOGUE, MODE_DOCUMENT
from core.outputs import unique_path
from core.placeholders import is_placeholder
from core.logger_config import get_logger

logger = get_logger("Batch")

DONE, PARTIAL, FAILED, CANCELLED = "done", "partial", "failed", "cancelled"

CSV_COLUMNS = ("file", "page", "speaker", "original", "translation", "confidence", "source", "engine")


def crop(image, region):
    """
    Cuts the region (x, y, width, height as fractions of the page) out of an RGB image. Returns (crop, offset_x,
    offset_y); the offsets bring the boxes read in the crop back to full-page coordinates. None = the whole page.
    """
    if not region:
        return image, 0, 0
    h, w = image.shape[:2]
    fx, fy, fw, fh = region
    x1 = min(max(int(round(fx * w)), 0), w - 1)
    y1 = min(max(int(round(fy * h)), 0), h - 1)
    x2 = min(max(int(round((fx + fw) * w)), x1 + 1), w)
    y2 = min(max(int(round((fy + fh) * h)), y1 + 1), h)
    return image[y1:y2, x1:x2], x1, y1


def output_path(src, out_dir, target_lang, ext):
    """'<stem>.<target>.<ext>' inside out_dir, with a '(2)' suffix instead of overwriting."""
    stem = os.path.splitext(os.path.basename(src))[0]
    return unique_path(os.path.join(out_dir, f"{stem}.{target_lang}.{ext.lstrip('.')}"))


def text_blocks_in_region(blocks, region, width, height):
    """The lines of a text layer whose centre falls inside the region (fractions of the page); all if no region."""
    if not region:
        return blocks
    fx, fy, fw, fh = region
    x1, y1, x2, y2 = fx * width, fy * height, (fx + fw) * width, (fy + fh) * height
    kept = []
    for box, text in blocks:
        cx = sum(p[0] for p in box) / len(box)
        cy = sum(p[1] for p in box) / len(box)
        if x1 <= cx <= x2 and y1 <= cy <= y2:
            kept.append((box, text))
    return kept


def rows_from_results(path, page, results, engine_name, source="ocr"):
    """One report row per dialogue block of a page; the speaker is the name read on the same page, if any."""
    results = results or []
    speaker = next((r["original"] for r in results if r.get("is_name")), "")
    return [
        {
            "file": os.path.basename(path),
            "page": page,
            "speaker": speaker,
            "original": r["original"],
            "translation": r.get("translation") or "",
            "confidence": round(float(r.get("confidence", 0.0)), 3),
            "source": source,
            "engine": engine_name,
        }
        for r in results if not r.get("is_name")
    ]


def is_failed_translation(text):
    """Failed translations come back as a marker, such as '[Translation unavailable]' (see core/placeholders.py)."""
    return is_placeholder(text)


def _file_revision(path):
    if not isinstance(path, (str, bytes, os.PathLike)) or not path:
        return None
    try:
        stat = os.stat(path)
        return path, stat.st_size, stat.st_mtime_ns
    except OSError:
        return path, None, None


def _rules_of(engine):
    """The cleaning rules of the text read: with other rules, a finished page would come out different."""
    return repr(getattr(getattr(engine, "text_rules", None), "rules", None))


def _corrected_since(engine, results):
    """True if the user saved another translation for one of these texts, so the page has to be made again."""
    cache = getattr(engine, "disk_cache", None)
    if cache is None:
        return False
    for r in results or []:
        correction = cache.correction(engine.source_lang, engine.target_lang, r["original"])
        if isinstance(correction, str) and correction != r["translation"] and not r.get("original_corrected"):
            return True
    return False


def _page_units(engine, path, pages, pdf_dpi, use_layer, region, region_key, mode, render, writer, page_extras=None,
                on_editable=None):
    """The pages of an image, comic archive or PDF read as pictures (or from the PDF text layer), one unit each."""
    for page in inputs.iter_pages(path, pdf_dpi, pages, use_layer):
        def run(page=page):
            if page.text_blocks:  # real text of the PDF: no OCR
                height, width = page.image.shape[:2]
                blocks = text_blocks_in_region(page.text_blocks, region, width, height)
                return engine.process_text_blocks(blocks, width, region_key=region_key), "pdf-text"
            image, offset_x, offset_y = crop(page.image, region)
            extra = {} if mode == MODE_DIALOGUE else {"mode": mode}
            results = engine.process_image(image, offset_x=offset_x, offset_y=offset_y,
                                           region_key=region_key, scene_lock=False, **extra)
            if page_extras:  # text the OCR cannot read, looked for on the whole page (the area chosen included)
                try:
                    results = page_extras(page.image, results or [])
                except Exception as e:  # an extra: what the OCR read is kept without it
                    logger.warning(f"{page.label}: the text the OCR cannot read was left out: {e}", exc_info=True)
            return results, "ocr"

        def write(results, page=page):
            writer.add(page, render(page.image, results or []))
            if on_editable and results:
                on_editable(path, page.index, results)

        yield documents.Unit(page.index, page.label, run, write if writer else None)


def run_batch(engine, files, region=None, share_context=True, on_progress=None, on_page=None, on_file=None,
              is_cancelled=None, render=None, out_dir=None, target_lang="", pdf_dpi=inputs.DEFAULT_PDF_DPI,
              pages=None, also_png=False, mode=MODE_DIALOGUE, always_ocr=False, overlay_factory=None,
              translate_pictures=False, picture_mode=None, page_extras=None, audio=None, on_editable=None,
              resume=None, resume_variant=None):
    """
    Translates every page of every file with `engine` (an OCRTranslator) and returns a summary:
    {'rows': [...], 'status': {path: DONE|PARTIAL|FAILED|CANCELLED}, 'errors': {path: message}, 'seconds': float,
     'engines': [...], 'images': [translated files written], 'outputs': {path: [its translated files]},
     'cancelled': bool}.

    With `render(image_rgb, results) -> image_rgb` and `out_dir`, the translated pages are also written in the format
    of each input (PNG, PDF, CBZ); `also_png` adds a PNG per page to a PDF or CBZ. `pdf_dpi` and `pages` ("1-5, 8")
    apply to PDFs. With `mode=MODE_DOCUMENT` every block of text of a page is translated (no speaker), and a PDF page that
    carries real text is read from its text layer instead of OCR, unless `always_ocr`. A file that stops halfway (cancel, error) still leaves what was done, named '….partial.*'.

    Word, text and Markdown files, and PDFs when `overlay_factory` is given with `render` and `out_dir`, are translated
    into new documents with real text (core/documents.py); `translate_pictures` also translates the text inside their
    pictures. Audio files become subtitles and a video in `out_dir` as `audio` (core/audio_job.AudioOptions) says, with or
    without `render`.

    `resume` is the 'checkpoints' of an earlier summary: the finished pages of images, comics and PDFs are taken from it
    when the file and the options are the same (`resume_variant` stands for the ones only the caller knows). The summary
    also has 'output_pages' (the page of the source each exported page came from) and 'incomplete_pages', by file.

    Callbacks: on_editable(path, page_index, results) for the pages exported as pictures, on_progress(file_n, file_count, page_n, page_count, label), on_page(path, page_index, rows),
    on_file(path, status, message). Cancelling is checked between pages.
    """
    started = time.time()
    reset_regions = set()
    summary = {"rows": [], "status": {}, "errors": {}, "engines": [], "images": [], "outputs": {},
               "output_pages": {}, "incomplete_pages": {}, "checkpoints": {}, "cancelled": False}
    engines_used = set()
    cancelled = is_cancelled or (lambda: False)
    notify_progress = on_progress or (lambda *a: None)
    notify_page = on_page or (lambda *a: None)
    notify_file = on_file or (lambda *a: None)
    glossary = getattr(getattr(engine, "translator", None), "glossary", None)
    settings = (getattr(engine, "source_lang", None), target_lang, _file_revision(getattr(glossary, "path", None)),
                getattr(engine, "context_lines", None), _rules_of(engine), pages, pdf_dpi, region, share_context,
                mode, always_ocr, bool(render), bool(overlay_factory), translate_pictures, picture_mode, bool(page_extras), resume_variant)

    def finish_file(path, status, message=""):
        summary["status"][path] = status
        if message:
            summary["errors"][path] = message
        notify_file(path, status, message)

    for file_n, path in enumerate(files, start=1):
        if cancelled():
            summary["cancelled"] = True
            finish_file(path, CANCELLED)
            continue
        # One region per file keeps the context lines of unrelated files apart; one shared region follows a story
        region_key = "batch" if share_context else f"file:{path}"
        if resume and region_key not in reset_regions:
            reset_context = getattr(engine, "reset_batch_context", None)
            if reset_context:
                reset_context(region_key)
            reset_regions.add(region_key)
        pages_done = pages_failed = 0
        partial = False
        error = ""
        file_error = ""
        stopped = False
        writer = job = None
        native_completed = {}
        attempted = set()
        # Word, text and audio files are translated from the start again: their steps depend on each other
        paged = not (inputs.is_text_document(path) or inputs.is_audio(path))
        incomplete_pages = summary["incomplete_pages"].setdefault(path, [])
        try:
            signature = (_file_revision(path), settings)
            previous = (resume or {}).get(path)
            completed = dict(previous[1]) if previous and previous[0] == signature else {}
            summary["checkpoints"][path] = (signature, completed)
            page_pages = pages if inputs.is_pdf(path) else None  # the range is a PDF option
            page_count = inputs.count_pages(path, page_pages)
            if not page_count:
                raise ValueError(f"There are no images in {os.path.basename(path)}")
            is_audio = inputs.is_audio(path)
            if is_audio and audio is None:
                raise ValueError(f"No way to transcribe {os.path.basename(path)} was chosen")
            writing = bool(out_dir and (render or is_audio))
            if documents.handles(path, writing and overlay_factory is not None):
                job = documents.open_job(path, documents.Options(
                    engine=engine, region_key=region_key, region=region, out_dir=out_dir if writing else None,
                    target_lang=target_lang, overlay_factory=overlay_factory, picture_render=render,
                    translate_pictures=translate_pictures, pdf_dpi=pdf_dpi, pages=page_pages, also_png=also_png,
                    always_ocr=always_ocr, picture_mode=picture_mode or MODE_DOCUMENT,
                    audio=audio, is_cancelled=cancelled))
                page_count, units = job.count, job.units()
            else:
                if writing:
                    writer = outputs.writer_for(path, out_dir, target_lang, also_png)
                use_layer = mode == MODE_DOCUMENT and not always_ocr
                units = _page_units(engine, path, page_pages, pdf_dpi, use_layer, region, region_key, picture_mode or mode,
                                    render, writer, page_extras, on_editable)
            for page_n, unit in enumerate(units, start=1):
                if cancelled():
                    summary["cancelled"] = stopped = True
                    break
                notify_progress(file_n, len(files), page_n, page_count, unit.label)
                attempted.add(unit.index)
                saved = completed.get(unit.index) if paged else None
                if saved is not None and _corrected_since(engine, saved[0]):
                    saved = None  # the user corrected one of its lines after it was translated
                try:
                    reused = False
                    if saved is not None:
                        results, source, engine_name, artifact = saved
                        results = deepcopy(results)
                        if unit.reuse is None:
                            reused = True
                        elif artifact is not None and os.path.isfile(artifact[0]):
                            try:
                                unit.reuse(artifact)
                                reused = True
                            except Exception as e:
                                logger.warning(f"Could not reuse page {unit.index + 1} of {path}: {e}")
                    if reused:
                        remember = getattr(engine, "remember_batch_page", None)
                        if remember:
                            remember(region_key, results, MODE_DOCUMENT if job else picture_mode or mode)
                    else:
                        results, source = unit.run()
                        info = getattr(engine, "last_translation_info", None) or {}
                        engine_name = info.get("engine", "cache")
                    engines_used.add(engine_name)
                    rows = rows_from_results(path, unit.index + 1, results, engine_name, source)
                except documents.Stopped:
                    summary["cancelled"] = stopped = True
                    break
                except Exception as e:
                    logger.error(f"{unit.label} page {unit.index + 1}: {e}", exc_info=True)
                    incomplete_pages.append(unit.index)
                    pages_failed += 1
                    error = str(e)
                    continue
                pages_done += 1 if getattr(unit, "counts", True) else 0
                page_partial = any(is_failed_translation(r["translation"]) for r in rows)
                summary["rows"].extend(rows)
                if unit.write:
                    try:
                        unit.write(results)
                    except Exception as e:  # the text is kept in the report even if the image could not be drawn
                        logger.error(f"{unit.label}: could not write the page: {e}", exc_info=True)
                        page_partial = True
                        error = str(e)
                if page_partial:
                    incomplete_pages.append(unit.index)
                    partial = True
                    completed.pop(unit.index, None)
                elif paged:
                    record = (deepcopy(results), source, engine_name, None)
                    if unit.reuse:
                        native_completed[unit.index] = record
                    else:
                        completed[unit.index] = record
                notify_page(path, unit.index, rows)
        except Exception as e:  # the file could not be opened, or stopped being readable halfway
            logger.error(f"{os.path.basename(path)}: {e}", exc_info=True)
            file_error = str(e)
        finally:
            if (stopped or file_error) and paged:
                try:
                    selected = inputs.select_pages(page_pages, inputs.count_pages(path))
                    incomplete_pages.extend(index for index in selected if index not in attempted)
                except Exception as e:
                    logger.warning(f"Could not list unprocessed pages in {path}: {e}")
            output = job or writer
            if output:
                try:
                    output.close(complete=not (stopped or file_error or pages_failed or partial))
                except Exception as e:
                    logger.error(f"{os.path.basename(path)}: could not finish the output: {e}", exc_info=True)
                    partial = True
                    error = error or str(e)
                summary["images"].extend(output.written)
                summary["outputs"][path] = list(output.written)
                if output.written and paged:
                    summary["output_pages"][path] = (
                        job.chosen[:job.done] if isinstance(job, documents.PdfJob) else writer.page_indexes if writer else []
                    )
                    if isinstance(job, documents.PdfJob):
                        for position, index in enumerate(summary["output_pages"][path]):
                            if index in native_completed:
                                completed[index] = (*native_completed[index][:3], (output.written[0], position))

        if file_error and pages_done == 0:
            finish_file(path, FAILED, file_error)
        elif stopped and pages_done == 0 and pages_failed == 0:
            finish_file(path, CANCELLED)
        elif pages_done == 0 and pages_failed:
            finish_file(path, FAILED, error)
        elif pages_failed or partial or stopped or file_error:
            finish_file(path, PARTIAL, error or file_error)
        else:
            summary["checkpoints"].pop(path, None)
            finish_file(path, DONE)

    if audio:
        audio.transcriber.release()
    summary["seconds"] = time.time() - started
    summary["engines"] = sorted(engines_used)
    return summary


def _text_report(rows):
    blocks, last = [], None
    for row in rows:
        header = f"[{row['file']} — {row['page']}]"
        if row["speaker"]:
            header += f" {row['speaker']}"
        if header != last:
            blocks.append(header)
            last = header
        blocks.append(f"{row['original']}\n{row['translation']}\n")
    return "\n".join(blocks)


def write_text_report(rows, out_dir, txt=True, csv_file=True):
    """Writes translations.txt and/or translations.csv (UTF-8 with BOM so Excel opens it). Returns the paths."""
    os.makedirs(out_dir, exist_ok=True)
    written = []
    if txt:
        path = unique_path(os.path.join(out_dir, "translations.txt"))
        with open(path, "w", encoding="utf-8") as f:
            f.write(_text_report(rows))
        written.append(path)
    if csv_file:
        path = unique_path(os.path.join(out_dir, "translations.csv"))
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        written.append(path)
    return written
