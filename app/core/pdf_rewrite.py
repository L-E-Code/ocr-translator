"""
Editing the pages of a PDF with pypdf: removing the text objects that were translated (nothing else in the page is
touched: pictures, drawings, tables and links stay as they are), replacing the pixels of a picture, and laying the
pages of translated text on top. No Qt here.
"""
import io
import math
import zlib

import numpy as np
from PIL import Image
from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.generic import (ArrayObject, ContentStream, DecodedStreamObject, DictionaryObject, FloatObject, NameObject,
                           NumberObject, StreamObject)

from core.logger_config import get_logger

logger = get_logger("PdfRewrite")

SHOW = (b"Tj", b"TJ", b"'", b'"')
MOVES = (b"Tm", b"Td", b"TD", b"T*", b"BT", b"ET")
MIN_PICTURE_SIDE = 48  # smaller pictures are icons and ornaments: there is nothing to read in them
JPEG_QUALITY = 90


class StripError(Exception):
    """The content of the page does not match what was analysed, so nothing can be removed safely."""


def prepare(path):
    """
    The bytes of the PDF ready to be analysed and edited: without encryption (a PDF that opens without a password but
    restricts editing) and with the page rotation written into the content, so every page is upright in its own space.
    """
    with open(path, "rb") as f:
        data = f.read()
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        import pypdfium2 as pdfium
        import pypdfium2.raw as pdfium_c
        doc = pdfium.PdfDocument(data)
        try:
            out = io.BytesIO()
            doc.save(out, flags=pdfium_c.FPDF_REMOVE_SECURITY)
        finally:
            doc.close()
        data = out.getvalue()
        reader = PdfReader(io.BytesIO(data))
    if any(page.rotation % 360 for page in reader.pages):
        writer = PdfWriter(clone_from=reader)
        for page in writer.pages:
            if page.rotation % 360:
                page.transfer_rotation_to_content()
        out = io.BytesIO()
        writer.write(out)
        data = out.getvalue()
    return data


def new_writer(data, chosen):
    """A writer with the chosen pages (0-based) of the document; with all of them, bookmarks and the rest come along."""
    reader = PdfReader(io.BytesIO(data))
    if list(chosen) == list(range(len(reader.pages))):
        return PdfWriter(clone_from=reader)
    writer = PdfWriter()
    writer.append(reader, pages=list(chosen), import_outline=False)
    return writer


# ----------------------------------------------------------------------
# Removing text
# ----------------------------------------------------------------------
def _shows_something(operands, operator):
    value = operands[-1] if operands else None
    if operator == b"TJ":
        return any(isinstance(v, (str, bytes)) and len(v) for v in (value or []))
    return value is not None and len(value) > 0


def _displacement(current, following):
    """The number a TJ needs to move the pen as far as the removed text did, so what comes after stays put."""
    a, b = current.axis
    length = math.hypot(a, b)
    if not length or not current.size:
        return None
    dx, dy = following.origin[0] - current.origin[0], following.origin[1] - current.origin[1]
    return -((dx * a + dy * b) / length / length) / current.size * 1000.0


def _resources(owner):
    resources = owner.get("/Resources")
    return resources.get_object() if resources is not None else DictionaryObject()


def _xobjects(resources):
    xobjects = resources.get("/XObject")
    return xobjects.get_object() if xobjects is not None else {}


class _Stripper:
    def __init__(self, writer, layout, remove):
        self.writer = writer
        self.layout = layout
        self.remove = remove  # {(form path, number)}

    def run(self, content, resources, path):
        """The operations of a content stream without the removed text. Raises StripError if the counts differ."""
        operations = content.operations
        expected_texts, expected_forms = self.layout.counts.get(path, (0, 0))
        shows = [i for i, (operands, op) in enumerate(operations) if op in SHOW and _shows_something(operands, op)]
        if len(shows) != expected_texts:
            raise StripError(f"{len(shows)} text operators, {expected_texts} text objects")
        number_of = {position: n for n, position in enumerate(shows)}
        xobjects = _xobjects(resources)
        out, forms, moved = [], 0, True
        for position, (operands, operator) in enumerate(operations):
            n = number_of.get(position)
            if n is not None and (path, n) in self.remove:
                if operator == b"'":
                    out.append(([], b"T*"))
                elif operator == b'"':
                    out += [([operands[0]], b"Tw"), ([operands[1]], b"Tc"), ([], b"T*")]
                shift = self._shift_needed(operations, position, path, n, number_of)
                if shift is not None:
                    out.append(([ArrayObject([FloatObject(round(shift, 3))])], b"TJ"))
                continue
            if operator == b"Do" and operands and operands[0] in xobjects:
                target = xobjects[operands[0]].get_object()
                if target.get("/Subtype") == "/Form":
                    child = path + (forms,)
                    forms += 1
                    if any(key[0][:len(child)] == child for key in self.remove):
                        operands = [self._stripped_form(target, resources, child)]
            if operator == b"BDC" and len(operands) == 2 and isinstance(operands[1], DictionaryObject) and "/ActualText" in operands[1]:
                # the replacement text of a tagged PDF would still be what gets copied
                clean = DictionaryObject({k: v for k, v in operands[1].items() if k != "/ActualText"})
                operands = [operands[0], clean]
            out.append((operands, operator))
        if forms != expected_forms:
            raise StripError(f"{forms} forms, {expected_forms} form objects")
        return out

    def _shift_needed(self, operations, position, path, n, number_of):
        for later in range(position + 1, len(operations)):
            operator = operations[later][1]
            if operator in MOVES or operator in (b"'", b'"'):
                return None
            if later in number_of:
                current, following = self.layout.ops.get((path, n)), self.layout.ops.get((path, number_of[later]))
                return _displacement(current, following) if current and following else None
        return None

    def _stripped_form(self, form, resources, path):
        """A copy of the form without the removed text, under a new name: the original may be used elsewhere."""
        content = ContentStream(form, self.writer)
        form_resources = _resources(form) if "/Resources" in form else resources
        copy = DecodedStreamObject()
        for key, value in form.items():
            if key not in ("/Filter", "/DecodeParms", "/Length"):
                copy[NameObject(key)] = value
        content.operations = self.run(content, form_resources, path)
        copy.set_data(content.get_data())
        xobjects = _xobjects(resources)
        number = 0
        while NameObject(f"/OcrTr{number}") in xobjects:
            number += 1
        name = NameObject(f"/OcrTr{number}")
        xobjects[name] = self.writer._add_object(copy)
        return name


def remove_text(writer, page, layout, remove):
    """Removes the text objects in `remove` from the page. Raises StripError (and leaves the page alone) if it cannot."""
    if not remove:
        return
    content = page.get_contents()
    if content is None:
        raise StripError("the page has no content")
    stream = ContentStream(content, writer)
    stream.operations = _Stripper(writer, layout, remove).run(stream, _resources(page), ())
    page.replace_contents(stream)


def blank(page):
    """Empties a page that is going to be written again from scratch (a scanned page). Links stay."""
    page[NameObject("/Resources")] = DictionaryObject()
    if "/Contents" in page:
        del page[NameObject("/Contents")]


# ----------------------------------------------------------------------
# Pictures
# ----------------------------------------------------------------------
def pictures(page):
    """[(object number, XObject, PIL image)] of the pictures of a page that are worth reading."""
    found = []
    try:
        items = list(page.images.keys())
    except Exception as e:
        logger.warning(f"Could not list the pictures of a page: {e}")
        return found
    for key in items:
        try:
            item = page.images[key]
            reference = item.indirect_reference
            if reference is None:  # a picture written inside the content stream
                continue
            obj = reference.get_object()
            if obj.get("/ImageMask") or min(int(obj["/Width"]), int(obj["/Height"])) < MIN_PICTURE_SIDE:
                continue
            found.append((reference.idnum, obj, item.image))
        except Exception as e:
            logger.warning(f"A picture could not be read: {e}")
    return found


def flatten(image):
    """(RGB array over white, alpha array or None) of a PIL image."""
    if image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info):
        rgba = np.array(image.convert("RGBA")).astype(np.float32)
        alpha = rgba[:, :, 3:] / 255.0
        return (rgba[:, :, :3] * alpha + 255.0 * (1 - alpha)).round().astype(np.uint8), rgba[:, :, 3].astype(np.uint8)
    return np.array(image.convert("RGB")), None


def merged_alpha(alpha, before, after):
    """The transparency of a picture that was drawn on: whatever changed becomes opaque."""
    changed = np.any(before != after, axis=2)
    return np.where(changed, 255, alpha).astype(np.uint8)


def replace_picture(writer, obj, before, after, alpha):
    """Puts the pixels of `after` into the image XObject, in place, so every page that uses it shows them."""
    out = io.BytesIO()
    Image.fromarray(after).save(out, "JPEG", quality=JPEG_QUALITY)
    for key in ("/DecodeParms", "/Decode", "/Mask", "/SMaskInData", "/SMask"):
        if key in obj and not (key == "/SMask" and alpha is None):
            del obj[NameObject(key)]
    obj[NameObject("/Filter")] = NameObject("/DCTDecode")
    obj[NameObject("/ColorSpace")] = NameObject("/DeviceRGB")
    obj[NameObject("/BitsPerComponent")] = NumberObject(8)
    obj[NameObject("/Width")] = NumberObject(after.shape[1])
    obj[NameObject("/Height")] = NumberObject(after.shape[0])
    obj._data = out.getvalue()
    if hasattr(obj, "decoded_self"):
        obj.decoded_self = None
    if alpha is not None:
        mask = StreamObject()
        mask._data = zlib.compress(merged_alpha(alpha, before, after).tobytes())
        for key, value in (("/Type", NameObject("/XObject")), ("/Subtype", NameObject("/Image")),
                           ("/Width", NumberObject(after.shape[1])), ("/Height", NumberObject(after.shape[0])),
                           ("/ColorSpace", NameObject("/DeviceGray")), ("/BitsPerComponent", NumberObject(8)),
                           ("/Filter", NameObject("/FlateDecode"))):
            mask[NameObject(key)] = value
        obj[NameObject("/SMask")] = writer._add_object(mask)


# ----------------------------------------------------------------------
# Result
# ----------------------------------------------------------------------
def save(writer, path, overlay, placements):
    """
    Writes the PDF. `overlay` is the bytes of a PDF with the translated text (or None) and `placements` maps a page of
    the writer to (page of the overlay, left, bottom).
    """
    if overlay and placements:
        reader = PdfReader(io.BytesIO(overlay))
        for index, (overlay_index, left, bottom) in sorted(placements.items()):
            writer.pages[index].merge_transformed_page(reader.pages[overlay_index],
                                                       Transformation().translate(left, bottom), over=True)
    for page in writer.pages:
        page.compress_content_streams()
    writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
    with open(path, "wb") as f:
        writer.write(f)
