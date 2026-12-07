"""
What is on a PDF page: its paragraphs of real text (where they are and what they look like), its pictures, and which
text objects draw each paragraph, so they can be removed before the translation is written in their place. No Qt here.

Rectangles are (x0, y0, x1, y1) in points with the origin at the top-left corner of the visible page.
"""
import ctypes
import math
import re
from dataclasses import dataclass, field

import pypdfium2.raw as pdfium_c

from core.inputs import MIN_TEXT_LAYER_CHARS

FORM_DEPTH = 6  # forms inside forms deeper than this are left as they are

_BULLET = re.compile(r"^\s*([•◦▪●○■□◆◇►▶‣·∙]|[-–—*]\s|\(?\d{1,3}[.)]\s|\(?[a-zA-Z][.)]\s|[①-⑳])")
_LEADERS = re.compile(r"(\.\s?){5,}|…{2,}|·{4,}")
_SENTENCE_END = tuple(".!?:;。！？：；」』”\"")


@dataclass
class Block:
    """A paragraph to be written on a page. The first group of fields says where, the rest what it looks like."""
    rect: tuple
    text: str
    size: float
    color: tuple = (0, 0, 0)
    bold: bool = False
    italic: bool = False
    serif: bool = False
    mono: bool = False
    align: str = "left"  # 'left', 'center', 'right' or 'justify'
    indent: float = 0.0  # extra space before the first line
    lines: int = 1
    leading: float = 1.2  # distance between baselines, in times the font size
    vertical: bool = False  # the original was written top to bottom
    fill: tuple = None  # background painted under the text (text read from a picture)
    ops: set = field(default_factory=set)  # {(form path, text object number)} that draw the original


@dataclass
class TextOp:
    origin: tuple  # (e, f) of the object's matrix
    axis: tuple  # (a, b) of the object's matrix
    size: float


@dataclass
class PageLayout:
    width: float
    height: float
    left: float  # visible box of the page in PDF user space
    bottom: float
    paragraphs: list
    images: list  # rectangles of the pictures
    chars: int  # visible characters of real text
    hidden_chars: int  # invisible text, such as the OCR layer of a scanned page
    ops: dict  # (form path, number) -> TextOp
    counts: dict  # form path -> (text objects, forms) directly inside it

    @property
    def is_picture(self):
        """True when the page has no real text of its own: a scan, an illustration, a cover."""
        if self.chars < MIN_TEXT_LAYER_CHARS:
            return bool(self.images) or not self.chars  # a page with only a short title is still a page of text
        area = self.width * self.height
        full = any((x1 - x0) * (y1 - y0) > 0.7 * area for x0, y0, x1, y1 in self.images)
        return full and self.hidden_chars > self.chars


# ----------------------------------------------------------------------
# Page objects
# ----------------------------------------------------------------------
def _matrix(obj):
    m = pdfium_c.FS_MATRIX()
    if not pdfium_c.FPDFPageObj_GetMatrix(obj, m):
        return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    return (m.a, m.b, m.c, m.d, m.e, m.f)


def _concat(inner, outer):
    a, b, c, d, e, f = inner
    A, B, C, D, E, F = outer
    return (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D, e * A + f * C + E, e * B + f * D + F)


def _bounds(obj, matrix):
    left, bottom, right, top = (ctypes.c_float() for _ in range(4))
    if not pdfium_c.FPDFPageObj_GetBounds(obj, left, bottom, right, top):
        return None
    a, b, c, d, e, f = matrix
    points = [(x * a + y * c + e, x * b + y * d + f)
              for x in (left.value, right.value) for y in (bottom.value, top.value)]
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _address(pointer):
    return ctypes.addressof(pointer.contents) if pointer else 0


def _walk_objects(page):
    """
    (ops, counts, ids {object address: key}, image bounds in user space, {keys of invisible text},
    horizontal rules [(x0, y, x1)] of the drawings, such as the borders of a table).
    """
    ops, counts, ids, images, hidden, rules = {}, {}, {}, [], set(), []

    def visit(parent, path, matrix):
        in_form = bool(path)
        total = (pdfium_c.FPDFFormObj_CountObjects if in_form else pdfium_c.FPDFPage_CountObjects)(parent)
        get = pdfium_c.FPDFFormObj_GetObject if in_form else pdfium_c.FPDFPage_GetObject
        texts = forms = 0
        for i in range(max(0, total)):
            obj = get(parent, i)
            kind = pdfium_c.FPDFPageObj_GetType(obj)
            if kind == pdfium_c.FPDF_PAGEOBJ_TEXT:
                key = (path, texts)
                texts += 1
                m = _matrix(obj)
                size = ctypes.c_float()
                pdfium_c.FPDFTextObj_GetFontSize(obj, size)
                ops[key] = TextOp((m[4], m[5]), (m[0], m[1]), size.value)
                ids[_address(obj)] = key
                if pdfium_c.FPDFTextObj_GetTextRenderMode(obj) == pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE:
                    hidden.add(key)
            elif kind == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                box = _bounds(obj, matrix)
                if box:
                    images.append(box)
            elif kind == pdfium_c.FPDF_PAGEOBJ_PATH:
                box = _bounds(obj, matrix)
                if box and box[2] - box[0] > 10:
                    rules.append((box[0], box[3], box[2]))
                    if box[3] - box[1] > 2:
                        rules.append((box[0], box[1], box[2]))
            elif kind == pdfium_c.FPDF_PAGEOBJ_FORM:
                if len(path) < FORM_DEPTH:
                    visit(obj, path + (forms,), _concat(_matrix(obj), matrix))
                forms += 1
        counts[path] = (texts, forms)

    visit(page.raw, (), (1.0, 0.0, 0.0, 1.0, 0.0, 0.0))
    return ops, counts, ids, images, hidden, rules


# ----------------------------------------------------------------------
# Characters -> lines
# ----------------------------------------------------------------------
@dataclass
class _Line:
    x0: float
    y0: float
    x1: float
    y1: float  # PDF user space: y grows upward, y1 is the top
    base: float
    size: float
    parts: list
    vertical: bool = False
    chars: int = 0
    bold: int = 0
    italic: int = 0
    serif: int = 0
    mono: int = 0
    colors: dict = field(default_factory=dict)
    ops: set = field(default_factory=set)

    @property
    def text(self):
        return "".join(self.parts).strip()

    def color(self):
        return max(self.colors.items(), key=lambda kv: kv[1])[0] if self.colors else (0, 0, 0)


def _is_wide(char):
    return bool(char) and ord(char) >= 0x2E80


def _char_style(textpage, index):
    flags = ctypes.c_int()
    buffer = ctypes.create_string_buffer(256)
    pdfium_c.FPDFText_GetFontInfo(textpage, index, buffer, 256, flags)
    name = buffer.value.decode("utf-8", "replace").lower()
    weight = pdfium_c.FPDFText_GetFontWeight(textpage, index)
    bold = weight >= 600 or any(w in name for w in ("bold", "black", "heavy"))
    italic = bool(flags.value & 64) or "italic" in name or "oblique" in name
    mono = bool(flags.value & 1) or any(w in name for w in ("courier", "mono", "consol"))
    serif = (bool(flags.value & 2) or any(w in name for w in ("times", "serif", "roman", "mincho", "song", "ming", "simsun", "batang"))
             ) and "sans" not in name
    return bold, italic, serif, mono


def _read_lines(page, textpage, ids, visible_box):
    """The lines of the page in the order the file draws them, and the number of characters read."""
    left, bottom, right, top = visible_box
    lines, current, space, styles = [], None, False, {}
    count = pdfium_c.FPDFText_CountChars(textpage)
    matrix, loose = pdfium_c.FS_MATRIX(), pdfium_c.FS_RECTF()
    ox, oy = ctypes.c_double(), ctypes.c_double()
    r, g, b, a = (ctypes.c_uint() for _ in range(4))
    pending_surrogate = None
    for index in range(count):
        code = pdfium_c.FPDFText_GetUnicode(textpage, index)
        if 0xD800 <= code <= 0xDBFF:
            pending_surrogate = code
            continue
        if 0xDC00 <= code <= 0xDFFF and pending_surrogate:
            code = 0x10000 + ((pending_surrogate - 0xD800) << 10) + (code - 0xDC00)
        pending_surrogate = None
        if code in (10, 13):
            space = True
            continue
        if code == 2:  # pdfium's mark for a hyphen at the end of a line
            code = 0x2D
        char = chr(code) if code else ""
        if not char or char.isspace():
            space = True
            continue
        if code < 32 or code == 0xFFFE:
            continue
        angle = pdfium_c.FPDFText_GetCharAngle(textpage, index)
        if 0.03 < angle < 2 * math.pi - 0.03:  # rotated text (a watermark, a spine) is left as it is
            continue
        if not pdfium_c.FPDFText_GetLooseCharBox(textpage, index, loose):
            continue
        if not pdfium_c.FPDFText_GetCharOrigin(textpage, index, ox, oy):
            continue
        x0, x1, y0, y1 = loose.left, loose.right, min(loose.bottom, loose.top), max(loose.bottom, loose.top)
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        if not (left <= cx <= right and bottom <= cy <= top):
            continue
        size = pdfium_c.FPDFText_GetFontSize(textpage, index)
        if pdfium_c.FPDFText_GetMatrix(textpage, index, matrix):
            size *= math.hypot(matrix.c, matrix.d) or 1.0
        if size <= 0.5:
            size = max(1.0, y1 - y0)
        obj = pdfium_c.FPDFText_GetTextObject(textpage, index)
        address = _address(obj)
        key = ids.get(address)
        if key is None:
            continue  # nothing that could be removed (a form too deep): the original stays
        if address not in styles:
            color = (0, 0, 0)
            if pdfium_c.FPDFText_GetFillColor(textpage, index, r, g, b, a):
                color = (r.value, g.value, b.value)
            styles[address] = _char_style(textpage, index) + (color,)
        bold, italic, serif, mono, color = styles[address]

        joins = vertical = False
        if current is not None:
            reach = max(size, current.size)
            same_row = not current.vertical and abs(oy.value - current.base) <= 0.45 * reach
            gap = x0 - current.x1
            if same_row and -0.6 * reach <= gap <= 1.8 * reach:
                joins = True
                if (space or gap > 0.18 * reach) and not (_is_wide(current.parts[-1][-1]) and _is_wide(char)):
                    current.parts.append(" ")
            elif ((current.vertical or current.chars == 1) and _is_wide(char) and _is_wide(current.parts[-1][-1])
                    and abs(cx - (current.x0 + current.x1) / 2) <= 0.35 * reach
                    and 0.6 * reach <= current.base - oy.value <= 1.9 * reach):
                joins = vertical = True
        if joins:
            current.parts.append(char)
            current.x0, current.x1 = min(current.x0, x0), max(current.x1, x1)
            current.y0, current.y1 = min(current.y0, y0), max(current.y1, y1)
            if vertical:
                current.vertical, current.base = True, oy.value
        else:
            current = _Line(x0, y0, x1, y1, oy.value, size, [char])
            lines.append(current)
        space = False
        current.chars += 1
        current.size = max(current.size, size)
        current.bold += bold
        current.italic += italic
        current.serif += serif
        current.mono += mono
        current.colors[color] = current.colors.get(color, 0) + 1
        current.ops.add(key)
    return lines, sum(line.chars for line in lines)


def _merge_fragments(lines):
    """Joins the pieces of one row that the file draws apart (a word in bold written after the rest of the line)."""
    flat = sorted((ln for ln in lines if not ln.vertical), key=lambda ln: (-ln.base, ln.x0))
    rows = []
    for line in flat:
        for row in reversed(rows[-6:]):
            reach = max(line.size, row.size)
            first, second = (row, line) if row.x0 <= line.x0 else (line, row)
            gap = second.x0 - first.x1
            if abs(row.base - line.base) <= 0.3 * reach and -0.4 * reach <= gap <= 1.2 * reach:
                glue = " " if gap > 0.15 * reach and not (_is_wide(first.text[-1:]) and _is_wide(second.text[:1])) else ""
                row.parts = [first.text, glue, second.text]
                row.x0, row.x1 = min(row.x0, line.x0), max(row.x1, line.x1)
                row.y0, row.y1 = min(row.y0, line.y0), max(row.y1, line.y1)
                row.size = reach
                for name in ("chars", "bold", "italic", "serif", "mono"):
                    setattr(row, name, getattr(row, name) + getattr(line, name))
                for color, n in line.colors.items():
                    row.colors[color] = row.colors.get(color, 0) + n
                row.ops |= line.ops
                break
        else:
            rows.append(line)
    return [ln for ln in rows if ln.text] + [ln for ln in lines if ln.vertical and ln.text]


# ----------------------------------------------------------------------
# Lines -> paragraphs
# ----------------------------------------------------------------------
def _close_color(a, b):
    return max(abs(x - y) for x, y in zip(a, b)) <= 60


def _continues(group, line, page_width, rules):
    last, size = group[-1], group[-1].size
    pitch = last.base - line.base
    if not 0.5 * size < pitch <= 2.2 * size or abs(line.size - size) > 0.15 * size:
        return False
    # Rows of a table: a rule between them, or (without borders) short lines set far apart
    if any(line.base + 0.5 * size < y < last.base and x0 <= min(last.x0, line.x0) + 2 and x1 >= max(last.x1, line.x1) - 2
           for x0, y, x1 in rules):
        return False
    if pitch > 1.75 * size and max(last.x1 - last.x0, line.x1 - line.x0) < 0.4 * page_width:
        return False
    if (line.bold * 2 > line.chars) != (last.bold * 2 > last.chars) or not _close_color(line.color(), last.color()):
        return False
    x0, x1 = min(g.x0 for g in group), max(g.x1 for g in group)
    if min(x1, line.x1) - max(x0, line.x0) <= 0.3 * min(x1 - x0, line.x1 - line.x0):
        return False
    if len(group) >= 2 and abs((group[-2].base - last.base) - pitch) > 0.3 * size:
        return False
    if _BULLET.match(line.text) or _LEADERS.search(line.text) or _LEADERS.search(last.text):
        return False
    centred = abs((line.x0 + line.x1) - (last.x0 + last.x1)) / 2 <= 0.5 * size and abs(line.x0 - last.x0) > size
    if centred:
        return True
    if line.x0 - min(g.x0 for g in group[1:] or group) > 0.9 * size:
        return False  # indented: a new paragraph begins
    right = max(x1, line.x1)
    short = right - last.x1
    if short > 4 * size or (short > 1.2 * size and last.text.endswith(_SENTENCE_END)):
        return False
    return True


def _join(group):
    text = ""
    for line in group:
        piece = line.text
        if not text:
            text = piece
        elif _is_wide(text[-1]) and _is_wide(piece[:1]):
            text += piece
        elif len(text) > 1 and text[-1] == "-" and text[-2].isalpha() and piece[:1].islower():
            text = text[:-1] + piece
        else:
            text += " " + piece
    return text


def _spread(values):
    return max(values) - min(values) if values else 0.0


def _alignment(group, size, page_width, text_left, text_right):
    first = group[0]
    if len(group) == 1:
        centre = (first.x0 + first.x1) / 2
        if abs(centre - (text_left + text_right) / 2) < 0.02 * page_width and first.x0 > text_left + 2 * size:
            return "center"
        if text_right - first.x1 < 0.8 * size and first.x0 > text_left + 0.55 * (text_right - text_left):
            return "right"
        return "left"
    lefts = [g.x0 for g in group[1:]] if len(group) > 2 else [g.x0 for g in group]
    centres = [(g.x0 + g.x1) / 2 for g in group]
    if _spread(lefts) > size:
        if _spread(centres) < 0.5 * size:
            return "center"
        if _spread([g.x1 for g in group]) < 0.4 * size:
            return "right"
    if len(group) >= 3 and _spread([g.x1 for g in group[:-1]]) < 0.4 * size:
        return "justify"
    return "left"


def _paragraph(group, to_rect, page_width, text_left, text_right):
    size = max(g.size for g in group)
    chars = sum(g.chars for g in group)
    colors = {}
    for g in group:
        for color, n in g.colors.items():
            colors[color] = colors.get(color, 0) + n
    x0, x1 = min(g.x0 for g in group), max(g.x1 for g in group)
    y0, y1 = min(g.y0 for g in group), max(g.y1 for g in group)
    vertical = group[0].vertical
    indent, leading, align = 0.0, 1.2, "left"
    if not vertical:
        align = _alignment(group, size, page_width, text_left, text_right)
        if len(group) > 1:
            pitches = sorted(a.base - b.base for a, b in zip(group, group[1:]))
            leading = min(1.7, max(1.05, pitches[len(pitches) // 2] / size))
            shift = group[0].x0 - min(g.x0 for g in group[1:])
            if align in ("left", "justify") and shift > 0.8 * size:
                indent = shift
    text = "".join(g.text for g in group) if vertical else _join(group)
    return Block(rect=to_rect((x0, y0, x1, y1)), text=text, size=size, color=max(colors.items(), key=lambda kv: kv[1])[0],
                 bold=sum(g.bold for g in group) * 2 > chars, italic=sum(g.italic for g in group) * 2 > chars,
                 serif=sum(g.serif for g in group) * 2 > chars, mono=sum(g.mono for g in group) * 2 > chars,
                 align=align, indent=indent, lines=len(group), leading=leading, vertical=vertical,
                 ops=set().union(*(g.ops for g in group)))


def _harmonize(blocks):
    """
    Paragraphs of the same size are the body of the page: the single lines take the line spacing of the paragraphs with
    several. Chinese, Japanese and Korean fonts say little about the font the translation should use, so there the body
    gets one kind of font.
    """
    for block in blocks:
        peers = [b for b in blocks if abs(b.size - block.size) <= 0.08 * block.size]
        wide = [b for b in peers if any(_is_wide(c) for c in b.text)]
        if block in wide:
            block.serif = sum(len(b.text) for b in wide if b.serif) * 2 > sum(len(b.text) for b in wide)
        if block.lines == 1:
            pitches = sorted(b.leading for b in peers if b.lines > 1)
            if pitches:
                block.leading = pitches[len(pitches) // 2]
    return blocks


def _paragraphs(lines, to_rect, page_width, rules):
    if not lines:
        return []
    text_left, text_right = min(ln.x0 for ln in lines), max(ln.x1 for ln in lines)
    groups = []
    for line in sorted((ln for ln in lines if not ln.vertical), key=lambda ln: (-ln.base, ln.x0)):
        for group in reversed(groups):
            if _continues(group, line, page_width, rules):
                group.append(line)
                break
        else:
            groups.append([line])
    groups.sort(key=lambda g: (-g[0].base, g[0].x0))
    columns = []  # vertical writing: columns read from right to left
    for line in sorted((ln for ln in lines if ln.vertical), key=lambda ln: -ln.x0):
        previous = columns[-1][-1] if columns else None
        if (previous is not None and 0 < previous.x0 - line.x0 <= 2.2 * line.size and abs(previous.size - line.size) <= 0.15 * line.size
                and abs(previous.y1 - line.y1) <= 1.5 * line.size and not previous.text.endswith(("。", "」", "』"))):
            columns[-1].append(line)
        else:
            columns.append([line])
    return _harmonize([_paragraph(g, to_rect, page_width, text_left, text_right) for g in groups + columns])


def analyze(page):
    """The layout of a pypdfium2 page (which must not be rotated)."""
    box = page.get_cropbox()
    media = page.get_mediabox()
    left, bottom = max(box[0], media[0]), max(box[1], media[1])
    right, top = min(box[2], media[2]), min(box[3], media[3])

    def to_rect(user):
        x0, y0, x1, y1 = user
        return (x0 - left, top - y1, x1 - left, top - y0)

    ops, counts, ids, images, hidden, rules = _walk_objects(page)
    textpage = page.get_textpage()
    try:
        lines, _ = _read_lines(page, textpage.raw, ids, (left, bottom, right, top))
    finally:
        textpage.close()
    visible = [ln for ln in lines if not ln.ops <= hidden]
    chars = sum(ln.chars for ln in visible)
    return PageLayout(width=right - left, height=top - bottom, left=left, bottom=bottom,
                      paragraphs=_paragraphs(_merge_fragments(visible), to_rect, right - left, rules),
                      images=[to_rect(b) for b in images], chars=chars,
                      hidden_chars=sum(ln.chars for ln in lines) - chars, ops=ops, counts=counts)
