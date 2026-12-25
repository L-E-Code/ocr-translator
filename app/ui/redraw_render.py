"""
Redrawing the translation over a picture of any kind: only the pixels of the original letters are erased (the drawing
around them stays), and the translation is lettered in the same place, in the colour of the original, filling the bubble
or the free background around it. Blocks come from `core/redraw_layout.py`.
"""
import re
import cv2
import numpy as np
from PyQt6.QtCore import Qt, QRectF
from PyQt6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter

from core.placeholders import is_placeholder
from ui.card_render import union_box

INK_DISTANCE = 40  # a pixel this far from the background belongs to a letter or to the drawing
FLAT_SHARE = 0.85  # share of background colour around the letters for the background to be painted flat
BUSY_STD = 40  # spread of the colours around letters above which they are not erased
MIN_PX = 9  # the smallest lettering still worth writing
BUBBLE_AREA = 12  # a closed area of background up to this many times the text is a speech bubble
FONTS = ["Segoe UI", "Arial"]


def _all_capitals(text):
    """True if the text is written in capitals. Scripts without them (Japanese, Chinese, Korean) never are."""
    letters = [c for c in text or "" if c.isalpha()]
    return len(letters) >= 2 and sum(c.isupper() for c in letters) >= 0.8 * len(letters)  # (the OCR may miss one)


def _dominant_colour(pixels):
    """The most common colour of an (n, 3) array: the background of a block of text."""
    keys = (pixels >> 4).astype(np.int32)
    keys = (keys[:, 0] << 8) | (keys[:, 1] << 4) | keys[:, 2]
    values, counts = np.unique(keys, return_counts=True)
    return np.median(pixels[keys == values[counts.argmax()]], axis=0).round().astype(np.int16)


def _distance(pixels, colour):
    return np.abs(pixels.astype(np.int16) - colour).max(axis=-1)


def _layout_of(item, width, height):
    """(union rect, line rects, vertical, letter size) of a result; one that brought no layout is a single line."""
    layout = item.get('layout')
    if layout:
        rects, vertical, size = layout['lines'], layout['vertical'], layout['size']
    else:
        box = union_box([item])
        if box is None:
            return None
        rects, vertical, size = [box], False, box[3] - box[1]
    lines = []
    for x1, y1, x2, y2 in rects:
        x1, y1 = max(0, int(x1)), max(0, int(y1))
        x2, y2 = min(width, int(round(x2))), min(height, int(round(y2)))
        if x2 - x1 >= 3 and y2 - y1 >= 3:
            lines.append((x1, y1, x2, y2))
    if not lines:
        return None
    rect = (min(r[0] for r in lines), min(r[1] for r in lines), max(r[2] for r in lines), max(r[3] for r in lines))
    return rect, lines, vertical, max(1, size)


def _erase(page, original, rect, lines, size):
    """
    Removes the letters inside `lines` from `page`. A stroke that goes on outside the lines (the outline of a bubble,
    the drawing) is left alone. Returns (background colour, ink colour, True if the background is flat).
    """
    h, w = original.shape[:2]
    pad = max(4, int(0.12 * size))
    x1, y1 = max(0, rect[0] - 3 * pad), max(0, rect[1] - 3 * pad)
    x2, y2 = min(w, rect[2] + 3 * pad), min(h, rect[3] + 3 * pad)
    region = original[y1:y2, x1:x2]
    allowed = np.zeros(region.shape[:2], dtype=bool)
    for lx1, ly1, lx2, ly2 in lines:
        allowed[max(0, ly1 - pad - y1):ly2 + pad - y1, max(0, lx1 - pad - x1):lx2 + pad - x1] = True
    paper = _dominant_colour(np.concatenate([original[ly1:ly2, lx1:lx2].reshape(-1, 3) for lx1, ly1, lx2, ly2 in lines]))
    distance = _distance(region, paper)
    count, labels = cv2.connectedComponents((distance > INK_DISTANCE).astype(np.uint8), connectivity=8)
    total = np.bincount(labels.ravel(), minlength=count)
    inside = np.bincount(labels[allowed], minlength=count)
    keep = inside >= 0.8 * np.maximum(total, 1)
    keep[0] = False
    letters = keep[labels]
    if not letters.any():
        return paper, None, True
    strong = letters & (distance >= np.percentile(distance[letters], 60))
    ink = np.median(region[strong], axis=0).astype(int)
    # The soft edge of the letters (antialiasing, JPEG halos) goes with them
    mask = cv2.dilate(letters.astype(np.uint8), np.ones((3, 3), np.uint8), iterations=3).astype(bool)
    flat = bool((distance[allowed & ~mask] <= INK_DISTANCE).mean() >= FLAT_SHARE) if (allowed & ~mask).any() else True
    target = page[y1:y2, x1:x2]
    if flat:
        target[mask] = paper
    else:
        target[:] = cv2.inpaint(np.ascontiguousarray(target), mask.astype(np.uint8), 3, cv2.INPAINT_TELEA)
    return paper, tuple(int(v) for v in ink), flat


def _around(labels, i, stats, near=4):
    """The pixels of a ring a little away from one piece (past the outline letters often have), and where it is."""
    left, top, width, height, _ = stats[i]
    reach = near + 4
    x1, y1 = max(0, left - reach), max(0, top - reach)
    x2, y2 = min(labels.shape[1], left + width + reach), min(labels.shape[0], top + height + reach)
    piece = (labels[y1:y2, x1:x2] == i).astype(np.uint8)
    kernel = np.ones((3, 3), np.uint8)
    ring = (cv2.dilate(piece, kernel, iterations=near + 3).astype(bool)
            & ~cv2.dilate(piece, kernel, iterations=near).astype(bool))
    return ring, (slice(y1, y2), slice(x1, x2))


def _find_letters(original, rect, colour, tolerance=70):
    """
    Where the letters of a block are, given a rough box and the colour they are said to have (None: whatever stands out
    from the background of the box): the pieces of that colour, small enough to be strokes and lying on one same
    background, that are in or near the box. Returns a dict (mask, window, found, size, ink, paper, wide) or None.
    """
    h, w = original.shape[:2]
    x1, y1, x2, y2 = rect
    longest = max(x2 - x1, y2 - y1)
    reach = int(0.6 * longest)
    ax1, ay1, ax2, ay2 = max(0, x1 - reach), max(0, y1 - reach), min(w, x2 + reach), min(h, y2 + reach)
    region = original[ay1:ay2, ax1:ax2]
    if colour is None:
        ink_mask = _distance(region, _dominant_colour(original[y1:y2, x1:x2].reshape(-1, 3))) > INK_DISTANCE
    else:
        ink_mask = _distance(region, np.array(colour, np.int16)) <= tolerance
    count, labels, stats, centres = cv2.connectedComponentsWithStats(ink_mask.astype(np.uint8), connectivity=8)
    strokes = []
    for i in range(1, count):
        left, top, width, height, area = stats[i]
        # A piece that runs out of the area looked at is the drawing (hair, a background), not a letter
        runs_out = ((left == 0 and ax1 > 0) or (top == 0 and ay1 > 0) or (left + width == ax2 - ax1 and ax2 < w)
                    or (top + height == ay2 - ay1 and ay2 < h))
        if area >= 25 and not runs_out and max(width, height) <= 1.1 * longest:
            strokes.append(i)

    def inside(i, margin):
        return (x1 - margin <= centres[i][0] + ax1 <= x2 + margin
                and y1 - margin <= centres[i][1] + ay1 <= y2 + margin)

    seeds = [i for i in strokes if inside(i, 0)]
    if not seeds:
        return None
    # The background of the letters is what surrounds the largest of them
    main = max(seeds, key=lambda i: stats[i][4])
    ring, where = _around(labels, main, stats)
    if not ring.any():
        return None
    paper = _dominant_colour(region[where][ring])
    outlines = {}  # piece -> how far out the background begins (past a wide outline around the letter)

    def on_paper(i):
        for near in (4, 12):
            ring, where = _around(labels, i, stats, near)
            if ring.any() and (_distance(region[where][ring], paper) <= INK_DISTANCE).mean() >= 0.6:
                outlines[i] = near
                return True
        return False

    chosen = [i for i in seeds if i == main or on_paper(i)]
    letter = float(max(max(stats[i][2], stats[i][3]) for i in chosen))
    gap = 0.6 * max(letter, 20)
    # The box may cut a word short: pieces right next to the letters found, not far from the box, are part of it
    waiting = [i for i in strokes if i not in chosen and inside(i, 0.4 * longest) and on_paper(i)]
    grown = True
    while grown:
        grown = False
        for i in list(waiting):
            a = stats[i]
            if any(max(a[0], stats[j][0]) - min(a[0] + a[2], stats[j][0] + stats[j][2]) <= gap
                   and max(a[1], stats[j][1]) - min(a[1] + a[3], stats[j][1] + stats[j][3]) <= gap for j in chosen):
                chosen.append(i)
                waiting.remove(i)
                grown = True
    letters = np.isin(labels, chosen)
    ys, xs = np.nonzero(letters)
    found = (int(xs.min()) + ax1, int(ys.min()) + ay1, int(xs.max()) + 1 + ax1, int(ys.max()) + 1 + ay1)
    # What was found has to be where the box says: otherwise it is some other part of the drawing
    shared = max(0, min(x2, found[2]) - max(x1, found[0])) * max(0, min(y2, found[3]) - max(y1, found[1]))
    # (the box is usually a little wider than the letters, so what counts is how much of the smaller one is shared)
    agreement = shared / max(1, min((x2 - x1) * (y2 - y1), (found[2] - found[0]) * (found[3] - found[1])))
    if agreement < 0.5 or (found[2] - found[0]) * (found[3] - found[1]) > 2.5 * (x2 - x1) * (y2 - y1):
        return None
    mask = cv2.dilate(letters.astype(np.uint8), np.ones((3, 3), np.uint8), iterations=max(4, int(0.07 * letter)))
    wide = np.isin(labels, [i for i in chosen if outlines.get(i) == 12])
    if wide.any():  # its outline goes too
        mask |= cv2.dilate(wide.astype(np.uint8), np.ones((3, 3), np.uint8), iterations=12)
    return {'mask': mask, 'window': (ay1, ay2, ax1, ax2), 'found': found, 'agreement': agreement,
            'size': min(found[2] - found[0], found[3] - found[1], 2 * letter),
            'ink': tuple(int(v) for v in np.median(region[letters], axis=0)), 'paper': paper}


def _erase_rough(page, original, rect, colour):
    """
    Erases the letters of a block that a vision model located roughly. The colour it names is not always right, so the
    other usual ones are tried as well, and the reading that agrees best with the box wins. Returns (rectangle of the
    letters, letter size, ink colour, background colour), or None if no letters were found (nothing is touched).
    """
    best = None
    for candidate in dict.fromkeys([colour, None, (0, 0, 0), (255, 255, 255)]):
        for tolerance in (70, 120):
            found = _find_letters(original, rect, candidate, tolerance)
            if found and (best is None or found['agreement'] > best['agreement']):
                best = found
            if found and found['agreement'] >= 0.8:
                break
        if best and best['agreement'] >= 0.8:
            break
    if best is None:
        return None
    ay1, ay2, ax1, ax2 = best['window']
    # Over a busy background (hatching, a face) the erased letters would leave a smudge worse than the letters
    around = (cv2.dilate(best['mask'], np.ones((3, 3), np.uint8), iterations=6).astype(bool)
              & ~best['mask'].astype(bool))
    if around.any() and original[ay1:ay2, ax1:ax2][around].std(axis=0).max() > BUSY_STD:
        return None
    target = page[ay1:ay2, ax1:ax2]
    target[:] = cv2.inpaint(np.ascontiguousarray(target), best['mask'], 4, cv2.INPAINT_TELEA)
    return best['found'], best['size'], best['ink'], best['paper']


def _in_bubble(free, rect):
    """True if the background around the block is a closed area not much larger than the text."""
    h, w = free.shape
    x1, y1, x2, y2 = rect
    count, labels, stats, _ = cv2.connectedComponentsWithStats(free.astype(np.uint8), connectivity=4)
    inside = np.bincount(labels[y1:y2, x1:x2].ravel(), minlength=count)
    inside[0] = 0
    if not inside.any():
        return False
    label = int(inside.argmax())
    left, top, width, height, area = stats[label]
    closed = left > 0 and top > 0 and left + width < w and top + height < h
    return bool(closed and area <= BUBBLE_AREA * (x2 - x1) * (y2 - y1))


def _grow(free, x1, y1, x2, y2, max_w, grow_left=True):
    """Widens the rectangle while the new strips are free background."""
    h, w = free.shape
    step = 3
    while x2 - x1 < max_w:
        grown = False
        if grow_left and x1 - step >= 0 and free[y1:y2, x1 - step:x1].mean() >= 0.98:
            x1 -= step
            grown = True
        if x2 + step <= w and free[y1:y2, x2:x2 + step].mean() >= 0.98:
            x2 += step
            grown = True
        if not grown:
            break
    return x1, y1, x2, y2


def _font(px, bold):
    font = QFont()
    font.setFamilies(FONTS)
    font.setPixelSize(int(px))
    font.setWeight(QFont.Weight.Bold if bold else QFont.Weight.DemiBold)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    return font


def _fit(text, bold, width, height, max_px, flags):
    """The largest font up to max_px whose wrapped text, with no word cut, fits width x height, or None."""
    words = re.split(r"[\s\u200b]+", text)
    for px in range(int(max_px), MIN_PX - 1, -1):
        font = _font(px, bold)
        metrics = QFontMetricsF(font)
        if max(metrics.horizontalAdvance(word) for word in words) > width:
            continue
        if metrics.boundingRect(QRectF(0, 0, width, 100000), flags, text).height() <= height:
            return font
    return None


def _place(free, rect, vertical, size, bubble, text):
    """(font, target rectangle, alignment flags) for the translation of one block, or None if it fits nowhere."""
    x1, y1, x2, y2 = rect
    width, height = x2 - x1, y2 - y1
    centred = bubble or vertical
    align = Qt.AlignmentFlag.AlignHCenter if centred else Qt.AlignmentFlag.AlignLeft
    flags = int(align | Qt.AlignmentFlag.AlignVCenter) | int(Qt.TextFlag.TextWordWrap)
    max_px = max(MIN_PX, size * (1.0 if not vertical else (1.0 if bubble else 0.8)))
    best = None
    # A shorter rectangle can be widened further inside a round bubble; a taller one holds more lines
    for factor in (1.3, 1.0, 0.8, 0.6):
        half = max(height * factor / 2, size / 2)
        top, bottom = max(0, int((y1 + y2) / 2 - half)), min(free.shape[0], int((y1 + y2) / 2 + half))
        if factor > 1.0 and free[top:bottom, x1:x2].mean() < 0.98:
            continue
        limit = width * (3.5 if vertical else 1.6)
        gx1, gy1, gx2, gy2 = _grow(free, x1, top, x2, bottom, limit, grow_left=centred)
        margin = max(1, int(0.04 * (gx2 - gx1)))
        area = QRectF(gx1 + (margin if centred else 0), gy1, gx2 - gx1 - (2 * margin if centred else margin), gy2 - gy1)
        font = _fit(text, False, area.width(), area.height(), max_px, flags)
        if font and (best is None or font.pixelSize() > best[0].pixelSize()):
            best = (font, area, flags)
    return best


def _place_sfx(rect, size, text, page_w, page_h):
    """
    (font, area, flags) of a sound effect, which takes the room its drawing had. A tall one is marked with a negative
    height: its text runs from top to bottom.
    """
    x1, y1, x2, y2 = rect
    width, height = x2 - x1, y2 - y1
    turned = height > 1.6 * width
    long, short = (height, width) if turned else (width * 1.2, height)
    flags = int(Qt.AlignmentFlag.AlignCenter) | int(Qt.TextFlag.TextWordWrap)
    font = _fit(text, True, long, short * 1.2, max(MIN_PX, size * 0.8), flags)
    if font is None:
        return None
    if turned:
        left = min(max(0, x1), page_w - width)
        return font, QRectF(left, y2, width, -height), flags
    # Never past the edge of the page
    area_w, area_h = min(width * 1.2, page_w), min(height * 1.2, page_h)
    left = min(max(0, (x1 + x2 - area_w) / 2), page_w - area_w)
    top = min(max(0, (y1 + y2 - area_h) / 2), page_h - area_h)
    return font, QRectF(left, top, area_w, area_h), flags


def draw(qimage, image, items):
    """
    Erases and letters on `qimage` (a copy of the page, of which `image` is the array) every translated item. Returns
    the items that could not be drawn (no room at a readable size, failed translation): they still need a card.
    """
    original = np.ascontiguousarray(image[:, :, :3])
    height, width = original.shape[:2]
    page = original.copy()
    blocks, leftover = [], []
    for item in items:
        text = " ".join((item.get('translation') or '').split())
        layout = _layout_of(item, width, height)
        if not text:
            continue
        if layout is None or is_placeholder(text):
            leftover.append(item)
            continue
        blocks.append((item, text, layout))

    erased = []
    obstacles = [layout[0] for _, _, layout in blocks]  # where each block is (its letters, once found, if not before)
    for index, (item, text, (rect, lines, vertical, size)) in enumerate(blocks):
        if (item.get('layout') or {}).get('sfx'):
            found = _erase_rough(page, original, rect, item['layout'].get('colour'))
            if found is None:
                continue  # letters that cannot be found stay as drawn: nothing is written over them
            rect, size, ink, paper = found
            obstacles[index] = rect
            if item['layout'].get('kind') == 'sfx':
                erased.append((index, item, text, rect, False, size, paper, ink, False))
            else:  # speech the OCR missed: lettered like the rest once its letters are located
                x1, y1, x2, y2 = rect
                erased.append((index, item, text, rect, (y2 - y1) > 1.5 * (x2 - x1), size, paper, ink, True))
            continue
        paper, ink, flat = _erase(page, original, rect, lines, size)
        erased.append((index, item, text, rect, vertical, size, paper, ink, flat))

    drawings = []
    for index, item, text, rect, vertical, size, paper, ink, flat in erased:
        sfx = (item.get('layout') or {}).get('kind') == 'sfx'
        free = _distance(page, paper) <= INK_DISTANCE
        bubble = _in_bubble(free, rect)
        if not flat:  # over a picture there is no free background to look for: keep to the block itself
            free = np.zeros_like(free)
        for other_index, other in enumerate(obstacles):
            if other_index != index:
                free[other[1]:other[3], other[0]:other[2]] = False
        lettering = text.upper() if _all_capitals(item.get("original")) else text
        lettering = re.sub(r"(\w)(\.{2,}|…)", "\\1\u200b\\2", lettering)  # "SENSEI...?" may break before its dots
        if sfx:
            placed = _place_sfx(rect, size, lettering, width, height)
        else:
            placed = _place(free, rect, vertical, size, bubble, lettering)
        if placed is None:
            x1, y1, x2, y2 = rect
            x1, y1, x2, y2 = max(0, x1 - 12), max(0, y1 - 12), min(width, x2 + 12), min(height, y2 + 12)
            page[y1:y2, x1:x2] = original[y1:y2, x1:x2]  # the original stays under its card
            if not sfx and not (item.get('layout') or {}).get('sfx'):  # text found by the vision model gets no card
                leftover.append(item)
            continue
        luma = 0.299 * paper[0] + 0.587 * paper[1] + 0.114 * paper[2]
        colour = ink or ((0, 0, 0) if luma > 140 else (255, 255, 255))
        drawings.append((placed, lettering, colour, tuple(int(v) for v in paper), flat and not sfx))

    painter = QPainter(qimage)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    painter.drawImage(0, 0, QImage(page.data, width, height, 3 * width, QImage.Format.Format_RGB888))
    for (font, area, flags), text, colour, paper, flat in drawings:
        painter.save()
        if area.height() < 0:  # a tall sound effect: written along its height, turned about its centre
            area = area.normalized()
            painter.translate(area.center())
            painter.rotate(90)
            area = QRectF(-area.height() / 2, -area.width() / 2, area.height(), area.width())
        painter.setFont(font)
        if not flat:  # a halo of the background colour keeps the letters readable over a picture
            painter.setPen(QColor(*paper))
            for dx, dy in ((-2, 0), (2, 0), (0, -2), (0, 2), (-1, -1), (1, 1), (-1, 1), (1, -1)):
                painter.drawText(area.translated(dx, dy), flags, text)
        painter.setPen(QColor(*colour))
        painter.drawText(area, flags, text)
        painter.restore()
    painter.end()
    return leftover
