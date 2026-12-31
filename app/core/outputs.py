"""
Output files of a batch translation. `writer_for` returns an object with `add(page, image_rgb)` and `close(complete)`,
so a failure or a cancel in the middle of a long file still leaves a valid result with the pages done so far, named
'….partial.pdf' / '….partial.cbz'. No Qt in here: the rendered page arrives as an RGB array.

  image, TIFF, GIF -> one PNG per page      PDF -> a PDF (JPEG pages)      CBZ -> a CBZ (PNG pages)
"""
import io
import os
import tempfile
import zipfile

import cv2

from core import inputs

PDF_JPEG_QUALITY = 90


def unique_path(path):
    """`path` itself, or 'name (2).ext', 'name (3).ext'... so a previous result is never overwritten."""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{stem} ({n}){ext}"):
        n += 1
    return f"{stem} ({n}){ext}"


def _png_bytes(image_rgb):
    ok, data = cv2.imencode(".png", cv2.cvtColor(image_rgb, cv2.COLOR_RGB2BGR))
    if not ok:
        raise ValueError("Could not encode the page as PNG")
    return data


def export_corrected_copy(exported, destination, replacements):
    """Copy a raster PDF or generated CBZ, replacing only the given output positions.

    Each replacement is a callable returning an RGB image. Positions are zero-based in the exported file.
    """
    extension = os.path.splitext(exported)[1].lower()
    if extension not in {".pdf", ".cbz"} or not replacements:
        raise ValueError("A raster PDF or CBZ with at least one corrected page is required")
    if os.path.exists(destination) and os.path.samefile(exported, destination):
        raise ValueError("The corrected copy cannot replace the exported file")
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(destination)), delete=False) as temporary:
        path = temporary.name
    try:
        if extension == ".pdf":
            _copy_corrected_pdf(exported, path, replacements)
        else:
            with zipfile.ZipFile(exported) as source, zipfile.ZipFile(path, "w") as target:
                pages = sorted(source.namelist(), key=inputs.archive_key)
                if not replacements.keys() <= set(range(len(pages))):
                    raise ValueError("A corrected page is missing from the exported CBZ")
                by_name = {pages[index]: render for index, render in replacements.items()}
                for entry in source.infolist():
                    render = by_name.get(entry.filename)
                    target.writestr(entry, _png_bytes(render()).tobytes() if render else source.read(entry))
        os.replace(path, destination)
    finally:
        if os.path.exists(path):
            os.unlink(path)


def _copy_corrected_pdf(exported, destination, replacements):
    import pypdfium2 as pdfium

    with pdfium.PdfDocument(exported) as source, pdfium.PdfDocument.new() as target:
        if not replacements.keys() <= set(range(len(source))):
            raise ValueError("A corrected page is missing from the exported PDF")
        start = 0
        for index, render in sorted(replacements.items()):
            if start < index:
                target.import_pages(source, list(range(start, index)))
            original = source[index]
            try:
                width = original.get_width()
            finally:
                original.close()
            _append_pdf_picture(target, render(), width)
            start = index + 1
        if start < len(source):
            target.import_pages(source, list(range(start, len(source))))
        target.save(destination)


def _append_pdf_picture(pdf, image_rgb, width_pt):
    import pypdfium2 as pdfium

    height, width = image_rgb.shape[:2]
    ok, jpeg = cv2.imencode(".jpg", cv2.cvtColor(image_rgb, cv2.COLOR_RGB2BGR),
                           [cv2.IMWRITE_JPEG_QUALITY, PDF_JPEG_QUALITY])
    if not ok:
        raise ValueError("Could not encode the page as JPEG")
    height_pt = width_pt * height / width
    page = pdf.new_page(width_pt, height_pt)
    try:
        image = pdfium.PdfImage.new(pdf)
        image.load_jpeg(io.BytesIO(jpeg.tobytes()), inline=False)
        image.set_matrix(pdfium.PdfMatrix().scale(width_pt, height_pt))
        page.insert_obj(image)
        page.gen_content()
    finally:
        page.close()


class _Writer:
    def __init__(self, source, out_dir, target_lang):
        self.stem = os.path.splitext(os.path.basename(source))[0]
        self.out_dir = out_dir
        self.target_lang = target_lang or "translated"
        self.written = []
        self.page_indexes = []
        os.makedirs(out_dir, exist_ok=True)

    def _path(self, ext, partial=False):
        suffix = ".partial" if partial else ""
        return unique_path(os.path.join(self.out_dir, f"{self.stem}.{self.target_lang}{suffix}.{ext}"))


class PngWriter(_Writer):
    """One PNG per page: '<stem>.<target>.png', or '<stem>.p03.<target>.png' when the input has several pages."""
    def add(self, page, image_rgb):
        part = f".p{page.index + 1:02d}" if page.count > 1 else ""
        path = unique_path(os.path.join(self.out_dir, f"{self.stem}{part}.{self.target_lang}.png"))
        _png_bytes(image_rgb).tofile(path)  # unicode-safe, unlike cv2.imwrite on Windows
        self.written.append(path)
        self.page_indexes.append(page.index)
        return path

    def close(self, complete=True):
        pass


class PdfWriter(_Writer):
    """
    A PDF made of the translated pages as JPEG images, at the size of the original pages. The text of the result is
    not selectable. Pages are added one at a time; the document is saved when it closes.
    """
    def __init__(self, source, out_dir, target_lang):
        super().__init__(source, out_dir, target_lang)
        self.pdf = None

    def add(self, page, image_rgb):
        import pypdfium2 as pdfium
        width_pt = page.size[0] if page.size else image_rgb.shape[1] * 72.0 / inputs.DEFAULT_PDF_DPI
        if self.pdf is None:
            self.pdf = pdfium.PdfDocument.new()
        _append_pdf_picture(self.pdf, image_rgb, width_pt)
        self.page_indexes.append(page.index)

    def close(self, complete=True):
        if self.pdf is None:
            return
        path = self._path("pdf", partial=not complete)
        try:
            self.pdf.save(path)
            self.written.append(path)
        finally:
            self.pdf.close()
            self.pdf = None


class CbzWriter(_Writer):
    """A comic archive with one PNG per page, named by page number so every reader keeps the order."""
    def __init__(self, source, out_dir, target_lang):
        super().__init__(source, out_dir, target_lang)
        self.path = self._path("cbz")
        self.zip = None

    def add(self, page, image_rgb):
        if self.zip is None:
            self.zip = zipfile.ZipFile(self.path, "w", zipfile.ZIP_STORED)  # PNG is already compressed
        self.zip.writestr(f"{page.index + 1:04d}.png", _png_bytes(image_rgb).tobytes())
        self.page_indexes.append(page.index)

    def close(self, complete=True):
        if self.zip is None:
            return
        self.zip.close()
        self.zip = None
        if not complete:
            partial = self._path("cbz", partial=True)
            os.replace(self.path, partial)
            self.path = partial
        self.written.append(self.path)


class CompositeWriter:
    """Several writers fed with the same pages (the PDF or CBZ plus a PNG of each page)."""
    def __init__(self, writers):
        self.writers = writers

    def add(self, page, image_rgb):
        for writer in self.writers:
            writer.add(page, image_rgb)

    def close(self, complete=True):
        for writer in self.writers:
            writer.close(complete)

    @property
    def written(self):
        return [path for writer in self.writers for path in writer.written]

    @property
    def page_indexes(self):
        return next((writer.page_indexes for writer in self.writers if writer.written), [])


def writer_for(source, out_dir, target_lang, also_png=False):
    """The writer for the format of `source`; `also_png` adds a PNG per page to a PDF or CBZ result."""
    if inputs.is_pdf(source):
        main = PdfWriter(source, out_dir, target_lang)
    elif inputs.is_archive(source):
        main = CbzWriter(source, out_dir, target_lang)
    else:
        return PngWriter(source, out_dir, target_lang)
    return CompositeWriter([main, PngWriter(source, out_dir, target_lang)]) if also_png else main
