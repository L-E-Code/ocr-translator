"""
Writing the translated text of a PDF as real text (selectable, searchable, copyable). Qt draws one PDF page of text
for each page of the document, with the fonts embedded once; core/pdf_rewrite.py lays them over the original pages.

The translation is usually longer or shorter than the original, so the paragraphs of a column are flowed one after
the other into the room the page has, and the letters only shrink when that is not enough.
"""
from dataclasses import dataclass, replace

import numpy as np
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QMarginsF, QPointF, QRectF, QSizeF, Qt
from PyQt6.QtGui import QColor, QFont, QImage, QPageSize, QPainter, QPdfWriter, QTextLayout, QTextOption

from core.pdf_layout import Block
from core.placeholders import is_placeholder
from ui import page_rewrite
from ui.card_render import FONT_FAMILIES

UNITS = 10  # drawing units per point: font sizes in steps of a tenth of a point
MARGIN = 12.0
MIN_SIZE = 4.0  # points
SHRINK_STEPS = [s / 100 for s in range(100, 34, -5)]
SERIF = ["Times New Roman", "Cambria", "Yu Mincho", "SimSun", "Batang"]
MONO = ["Consolas", "Courier New", "MS Gothic", "NSimSun"]
SANS = ["Arial", *[f for f in FONT_FAMILIES], "Yu Gothic UI", "Microsoft YaHei", "Malgun Gothic"]

_ALIGN = {"left": Qt.AlignmentFlag.AlignLeft, "center": Qt.AlignmentFlag.AlignHCenter,
          "right": Qt.AlignmentFlag.AlignRight, "justify": Qt.AlignmentFlag.AlignJustify}


@dataclass
class Placed:
    block: Block
    x: float  # points, top-left of the text
    y: float
    width: float
    size: float
    height: float = 0.0


def _overlaps(a0, a1, b0, b1):
    return min(a1, b1) - max(a0, b0)


def _contains(outer, inner):
    cx, cy = (inner[0] + inner[2]) / 2, (inner[1] + inner[3]) / 2
    return outer[0] <= cx <= outer[2] and outer[1] <= cy <= outer[3]


class PdfOverlay:
    def __init__(self):
        self._data = QByteArray()
        self._buffer = QBuffer(self._data)
        self._buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        self._writer = None
        self._painter = None
        self.pages = 0
        self.layouts = []  # what was placed on each page (used by the tests)

    # ------------------------------------------------------------------
    # Text
    # ------------------------------------------------------------------
    def _font(self, block, size):
        font = QFont()
        font.setFamilies(MONO if block.mono else SERIF if block.serif else SANS)
        font.setPixelSize(max(1, int(round(size * UNITS))))
        font.setBold(block.bold)
        font.setItalic(block.italic)
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        font.setStyleStrategy(QFont.StyleStrategy.PreferOutline)
        for tag in ("liga", "clig", "dlig"):  # a ligature can come out wrong when the text is copied
            font.setFeature(QFont.Tag(tag), 0)
        return font

    def _text_layout(self, block, width, size):
        """(QTextLayout with its lines positioned, height in points)."""
        layout = QTextLayout(block.text, self._font(block, size), self._writer)
        option = QTextOption(_ALIGN.get(block.align, Qt.AlignmentFlag.AlignLeft))
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        y, count = 0.0, 0
        pitch = block.leading * size * UNITS
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            indent = block.indent * UNITS if count == 0 else 0.0
            line.setLineWidth(max(size * UNITS, width * UNITS - indent))
            line.setPosition(QPointF(indent, y))
            y += max(pitch, line.height())
            count += 1
        layout.endLayout()
        height = (y - pitch + layout.lineAt(count - 1).height()) / UNITS if count else 0.0
        return layout, height, count

    @staticmethod
    def _splits_a_word(text, layout):
        """True when a line ends in the middle of a word (the room is narrower than the word at this size)."""
        for i in range(layout.lineCount() - 1):
            line = layout.lineAt(i)
            end = line.textStart() + line.textLength()
            if 0 < end < len(text):
                before, after = text[end - 1], text[end]
                if before.isalnum() and after.isalnum() and ord(before) < 0x2E80 and ord(after) < 0x2E80:
                    return True
        return False

    # ------------------------------------------------------------------
    # Placement
    # ------------------------------------------------------------------
    @staticmethod
    def _flows(blocks, page_width, obstacles):
        """
        Paragraphs of running text that sit one under the other in a column move together (a short line of dialogue
        next to a long paragraph included); headings, table cells and other short pieces on their own stay put.
        """
        def prose(b):
            return b.lines >= 2 or b.rect[2] - b.rect[0] >= 0.5 * page_width

        flows = []
        for block in sorted((b for b in blocks if not b.vertical), key=lambda b: (b.rect[1], b.rect[0])):
            x0, y0, x1, y1 = block.rect
            for flow in flows if block.fill is None else []:
                last = flow[-1]
                lx0, _, lx1, ly1 = last.rect
                if (last.fill is None and (prose(block) or any(prose(b) for b in flow)) and abs(x0 - lx0) <= 2.5 * block.size and _overlaps(x0, x1, lx0, lx1) > 0.6 * min(x1 - x0, lx1 - lx0)
                        and -block.size <= y0 - ly1 <= 2.5 * block.size and abs(block.size - last.size) <= 0.15 * block.size
                        and not any(o[1] >= ly1 - 1 and o[3] <= y0 + 1 and _overlaps(x0, x1, o[0], o[2]) > 0 for o in obstacles)):
                    flow.append(block)
                    break
            else:
                flows.append([block])
        return flows

    @staticmethod
    def _span(block, page, obstacles, left_margin):
        """Horizontal room of a block: its own width, or for a single line the free space beside it."""
        x0, y0, x1, y1 = block.rect
        if block.lines > 1 or block.fill is not None:
            return x0, max(x1 - x0, 2 * block.size) * 1.01 + 0.5
        left, right = left_margin, page[0] - left_margin
        for o in obstacles:
            if o == block.rect or _contains(o, block.rect) or _overlaps(y0, y1, o[1], o[3]) <= 0.3 * (y1 - y0):
                continue
            if o[2] <= x0 + 1:
                left = max(left, o[2] + 2)
            elif o[0] >= x1 - 1:
                right = min(right, o[0] - 2)
        left, right = min(left, x0), max(right, x1)
        if block.align == "center":
            half = max((x1 - x0) / 2, min((x0 + x1) / 2 - left, right - (x0 + x1) / 2))
            return (x0 + x1) / 2 - half, 2 * half
        if block.align == "right":
            return left, x1 - left
        return x0, right - x0 + 0.5

    def _place(self, blocks, page, obstacles):
        width, height = page
        if not blocks:
            return []
        left_margin = max(MARGIN, min(min(b.rect[0] for b in blocks), 0.1 * width))
        bottom_margin = max(MARGIN, min(min(b.rect[1] for b in blocks), 0.07 * height))
        placed = []
        vertical = [b for b in blocks if b.vertical]
        flows = [(f, None) for f in self._flows(blocks, width, obstacles)]
        if vertical:  # columns become horizontal paragraphs, one after the other, in the area the columns took
            area = (min(b.rect[0] for b in vertical), min(b.rect[1] for b in vertical),
                    max(b.rect[2] for b in vertical), max(b.rect[3] for b in vertical))
            flows.append((vertical, area))
        for members, area in flows:
            spans = []
            for block in members:
                spans.append((area[0], max(area[2] - area[0], 8 * block.size)) if area else self._span(block, page, obstacles, left_margin))
            if not area:  # an indented single line wraps back to the margin of its column, like the others
                column = min(b.rect[0] for b in members)
                for i, (block, (x, w)) in enumerate(zip(members, spans)):
                    shift = block.rect[0] - column
                    if block.lines == 1 and block.align == "left" and 0.8 * block.size < shift <= 3 * block.size:
                        members[i] = replace(block, indent=shift)
                        spans[i] = (column, w + shift)
            top = area[1] if area else members[0].rect[1]
            end = area[3] if area else max(b.rect[3] for b in members)
            x0 = min(s[0] for s in spans)
            x1 = max(s[0] + (b.rect[2] - b.rect[0] if area is None else s[1]) for s, b in zip(spans, members))
            limit = height - bottom_margin
            own = [b.rect for b in members]  # (copies made above keep the rectangle of the original)
            for o in obstacles:
                if o not in own and o[1] >= end - 2 and _overlaps(x0, x1, o[0], o[2]) > 1:
                    limit = min(limit, o[1] - 1)
            limit = max(limit, end)
            result = None
            for step in SHRINK_STEPS:
                result, bottom, broken = [], top, False
                for i, (block, (x, w)) in enumerate(zip(members, spans)):
                    size = max(MIN_SIZE, block.size * step)
                    layout, text_h, _ = self._text_layout(block, w, size)
                    broken = broken or self._splits_a_word(block.text, layout)
                    if area:
                        y = bottom + (0.5 * size if i else 0.0)
                    elif i:
                        gap = max(0.0, min(block.rect[1] - members[i - 1].rect[3], 1.5 * block.size)) * step
                        y = max(block.rect[1], bottom + gap)
                    else:
                        y = block.rect[1]
                    result.append(Placed(block, x, y, w, size, text_h))
                    bottom = y + text_h
                # A word is only cut in two when even small letters cannot hold it
                if bottom <= limit + 0.25 * members[-1].size and not (broken and step > 0.6):
                    break
            placed.extend(result)
        return placed

    def _even_out(self, placed):
        """
        One size for the body of the page: paragraphs that had the same size do not come out each at its own. A couple
        that are much longer than the rest do not shrink all of them.
        """
        for p in placed:
            peers = [q.size / q.block.size for q in placed
                     if q.block.fill is None and abs(q.block.size - p.block.size) <= 0.08 * p.block.size]
            if p.block.fill is None and len(peers) > 2:
                common = max(float(np.percentile(peers, 20)), 0.85 * float(np.median(peers)))
                size = min(p.size, p.block.size * common)
                if size < p.size - 0.05:
                    p.size = size
                    p.height = self._text_layout(p.block, p.width, size)[1]
        return placed

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------
    def add_page(self, width, height, blocks, obstacles=(), background=None):
        """
        A page of `width` x `height` points with the blocks written on it. `obstacles` are rectangles the text must not
        grow into (the other text and the pictures of the original page); `background` is an RGB image of the whole
        page, for a page that was read from a picture. Returns the number of the page in the overlay.
        """
        page_size = QPageSize(QSizeF(width, height), QPageSize.Unit.Point, "", QPageSize.SizeMatchPolicy.ExactMatch)
        if self._writer is None:
            self._writer = QPdfWriter(self._buffer)
            self._writer.setResolution(72 * UNITS)
            self._writer.setPageSize(page_size)
            self._writer.setPageMargins(QMarginsF(0, 0, 0, 0))
            self._painter = QPainter(self._writer)
        else:
            self._writer.setPageSize(page_size)
            self._writer.setPageMargins(QMarginsF(0, 0, 0, 0))
            if not self._writer.newPage():
                raise RuntimeError("Could not start the PDF overlay page")
        if not self._painter.isActive():
            raise RuntimeError("Could not draw the PDF overlay page")
        index = self.pages
        self.pages += 1
        painter = self._painter
        if background is not None:
            h, w = background.shape[:2]
            data = np.ascontiguousarray(background)
            image = QImage(data.data, w, h, 3 * w, QImage.Format.Format_RGB888).copy()
            painter.drawImage(QRectF(0, 0, width * UNITS, height * UNITS), image)
        blocks = list(blocks)
        everything = [tuple(o) for o in obstacles] + [b.rect for b in blocks]
        everything = list(dict.fromkeys(o for o in everything if (o[2] - o[0]) * (o[3] - o[1]) < 0.7 * width * height))
        placed = self._even_out(self._place(blocks, (width, height), everything))
        for p in placed:
            if p.block.fill is not None:
                x0, y0, x1, y1 = p.block.rect
                x0, x1 = min(x0, p.x), max(x1, p.x + p.width)
                painter.fillRect(QRectF((x0 - 1) * UNITS, (y0 - 1) * UNITS, (x1 - x0 + 2) * UNITS,
                                        (max(y1 - y0, p.height) + 2) * UNITS), QColor(*p.block.fill))
        for p in placed:
            layout, _, _ = self._text_layout(p.block, p.width, p.size)
            painter.setPen(QColor(*p.block.color))
            layout.draw(painter, QPointF(p.x * UNITS, p.y * UNITS))
        self.layouts.append(placed)
        return index

    @staticmethod
    def picture_blocks(image, results, scale):
        return picture_blocks(image, results, scale)

    def finish(self):
        """The bytes of the overlay PDF, or None if it has no page."""
        if self._painter is not None:
            self._painter.end()
            self._painter = None
        self._buffer.close()
        return bytes(self._data) if self.pages else None


def picture_blocks(image, results, scale):
    """
    For a page that is only a picture (a scan): erases the original of each translated block from the picture and
    returns (background, blocks), so the translation is written as real text where the original was. `scale` is the
    number of pixels per point of `image`. Blocks without a translation keep their original pixels.
    """
    h, w = image.shape[:2]
    background = image[:, :, :3].copy()
    blocks = []
    for item in results:
        text = (item.get("translation") or "").strip()
        if not text or is_placeholder(text) or item.get("is_name"):
            continue
        rect = page_rewrite.block_rect(item, w, h)
        if rect is None:
            continue
        paper, plain = page_rewrite.paper_of(image, rect)
        if paper is None:
            paper = (255, 255, 255)
        elif plain:
            rect = page_rewrite.grow_to_ink(image, rect, paper)
        colour, lines = page_rewrite.ink_of(image, rect, paper)
        x1, y1, x2, y2 = rect
        size = page_rewrite.original_size(lines, y2 - y1)
        vertical = (y2 - y1) > page_rewrite.VERTICAL_RATIO * (x2 - x1)
        if vertical:
            size = max(page_rewrite.MIN_PX, (x2 - x1) * 0.6)
        pad = max(2, int(0.15 * size))
        background[max(0, y1 - pad):min(h, y2 + pad), max(0, x1 - pad):min(w, x2 + pad)] = paper
        single = len(lines) <= 1
        centred = single and abs((x1 + x2) / 2 - w / 2) < 0.04 * w
        blocks.append(Block(rect=(x1 / scale, y1 / scale, x2 / scale, y2 / scale), text=text, size=size / scale,
                            color=colour, align="center" if centred else "left", lines=max(1, len(lines)),
                            vertical=False, fill=None if plain else paper))
    return background, blocks
