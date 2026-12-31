"""
Translation cards: layout and painting shared by the overlay (on screen) and the file export (on an image).

`build_scene(s)` turns the translated items of one reading into positioned cards; `paint_card` / `paint_scene` draw
one on any QPainter. The overlay keeps its own animation state and calls these functions with the animated values.
"""
import re
from dataclasses import dataclass
from typing import Optional

import numpy as np
from PyQt6.QtCore import Qt, QRectF, QPointF
from PyQt6.QtGui import QColor, QFont, QFontMetricsF, QImage, QLinearGradient, QPainter, QPen

PLACEHOLDER = "[Translating with AI...]"
JP_RE = re.compile(r'[぀-ゟ゠-ヿ一-龯]')

FONT_FAMILIES = ["Segoe UI Variable Text", "Segoe UI", "Arial"]

# Palette (dark glass with cyan/violet accent; speaker in amber)
BG_TOP = QColor(20, 27, 45, 240)
BG_BOTTOM = QColor(12, 17, 31, 240)
EDGE = QColor(255, 255, 255, 38)
ACCENT_A = QColor(56, 189, 248)
ACCENT_B = QColor(139, 125, 250)
SPEAKER = QColor(251, 191, 36)
TEXT = QColor(244, 247, 252)

CARD_RADIUS = 12.0
SHADOW_MARGIN = 28

TEXT_FLAGS = int(Qt.AlignmentFlag.AlignLeft) | int(Qt.AlignmentFlag.AlignVCenter) | int(Qt.TextFlag.TextWordWrap)


@dataclass
class Chip:
    rect: QRectF
    text: str
    loading: bool
    font: QFont


@dataclass
class Scene:
    """Computed layout of one card (target positions, before any animation)."""
    card: QRectF
    text_rect: QRectF
    text: str
    font: QFont
    flags: int
    loading: bool
    skeleton_lines: int
    chip: Optional[Chip]


# ----------------------------------------------------------------------
# Layout
# ----------------------------------------------------------------------
def make_font(pt, weight=QFont.Weight.DemiBold, pixels=False):
    """
    Font of `pt` points. With `pixels` the size is fixed in pixels (96 dpi equivalent), which keeps the same look on an
    exported image whatever the screen scaling of the machine is (a point size follows the DPI of the paint device).
    """
    font = QFont()
    font.setFamilies(FONT_FAMILIES)
    if pixels:
        font.setPixelSize(max(1, round(float(pt) * 96 / 72)))
    else:
        font.setPointSizeF(float(pt))
    font.setWeight(weight)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    return font


def fit_text(text, width, budget_h, max_pt, min_pt, flags, pixels=False):
    """Largest font (between max_pt and min_pt) whose wrapped text fits in budget_h."""
    height = 0.0
    font = make_font(min_pt, pixels=pixels)
    for pt in range(max_pt, min_pt - 1, -1):
        font = make_font(pt, pixels=pixels)
        height = QFontMetricsF(font).boundingRect(QRectF(0, 0, width, 10000), flags, text).height()
        if height <= budget_h:
            break
    return font, height


def union_box(items):
    xs, ys = [], []
    for it in items:
        for pt in (it.get('box') or []):
            xs.append(pt[0])
            ys.append(pt[1])
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


def build_scene(items, width, height, pad_x, pixels=False):
    """
    Card for one block of dialogue (plus its speaker tab) over an area of width x height. None if nothing to show.
    """
    speakers = [it for it in items if it.get('is_name')]
    dialogue = [it for it in items if not it.get('is_name')]
    # Speaker only, no dialogue: treats the item as dialogue
    if not dialogue and speakers:
        dialogue, speakers = speakers, []

    translated = [it.get('translation', '').strip() for it in dialogue if it.get('translation')]
    if not translated:
        return None
    text = " ".join(translated)
    loading = PLACEHOLDER in text

    box = union_box(dialogue)
    if box is None:
        box = (width * 0.15, height * 0.72, width * 0.85, height * 0.85)
    ox1, oy1, ox2, oy2 = box
    orig_w = max(20.0, ox2 - ox1)
    orig_h = max(20.0, oy2 - oy1)

    pad_y = pad_x * 0.6  # 20 -> 12, the original proportion
    inset_left = 8.0  # space for the accent bar

    card_w = max(min(max(orig_w + 2 * pad_x, 380.0), width - 48), min(orig_w, width))
    text_w = card_w - 2 * pad_x - inset_left
    budget = max(orig_h * 1.35, 56.0)
    font, text_h = fit_text(text, text_w, budget, 20, 12, TEXT_FLAGS, pixels)
    # Covers the original box and centers the card on it
    card_h = max(text_h + 2 * pad_y, orig_h + 10)
    card_x = _keep_inside(ox1 - pad_x, card_w, ox1, ox2, width)
    card_y = _keep_inside((oy1 + oy2) / 2 - card_h / 2, card_h, oy1, oy2, height)
    line_h = QFontMetricsF(font).lineSpacing()
    lines = max(1, min(3, round(orig_h / max(line_h, 1.0))))
    card = QRectF(card_x, card_y, card_w, card_h)
    text_rect = QRectF(card_x + pad_x + inset_left, card_y + pad_y, text_w, card_h - 2 * pad_y)

    chip = build_chip(speakers, card, width, height, pixels)
    return Scene(card, text_rect, text, font, TEXT_FLAGS, loading, lines, chip)


def _keep_inside(start, size, low, high, limit, margin=16.0):
    """Moves a card of `size` away from the edges of the screen, without uncovering the text that goes from low to high."""
    start = min(max(start, margin), limit - size - margin)
    return max(min(start, low), high - size)


def build_chip(speakers, card, width, height, pixels=False):
    if not speakers:
        return None
    sp = speakers[0]
    orig = sp.get('original', '').strip()
    trans = sp.get('translation', '').strip() or orig
    if not trans:
        return None
    loading = trans == PLACEHOLDER
    label = "···" if loading else trans

    # A name already shown in Latin letters does not need to be covered
    if not loading:
        if not JP_RE.search(orig) or orig.lower() == trans.lower():
            return None

    font = make_font(10.5, QFont.Weight.Bold, pixels)
    text_w = QFontMetricsF(font).horizontalAdvance(label)
    chip_h = 28.0
    chip_w = text_w + 30.0

    box = union_box([sp])
    if box is not None:
        x1, y1, x2, y2 = box
        chip_w = max(chip_w, x2 - x1 + 20.0)
        chip_h = max(chip_h, y2 - y1 + 8.0)
        x = x1 - 10.0
        y = (y1 + y2) / 2 - chip_h / 2
    else:
        # Tab over the card's top-left corner
        x = card.left() + 14.0
        y = card.top() - chip_h + 6.0

    x = min(max(x, 10.0), width - chip_w - 10.0)
    y = min(max(y, 10.0), height - chip_h - 10.0)
    return Chip(QRectF(x, y, chip_w, chip_h), label, loading, font)


# Cards over several blocks of text (menus, labels, buttons)
BLOCK_PAD_Y = 3.0
BLOCK_INSET = 7.0  # room for the accent bar
BLOCK_MAX_PT, BLOCK_MIN_PT = 20, 7
NARROW = 110.0  # a card that cannot be wider than this gives up most of its side margins
READABLE_PT = 11  # the card takes free room around it before its letters get smaller than this


def _spread(boxes, i, width, pad_x):
    """(left, right) the card of block i may reach: the free space of its row, up to the cards of its neighbours."""
    x1, y1, x2, y2 = boxes[i]
    left, right = min(8.0, x1), max(width - 8.0, x2)
    alone = True
    for j, (a1, b1, a2, b2) in enumerate(boxes):
        if j == i or min(y2, b2) - max(y1, b1) <= 0.3 * min(y2 - y1, b2 - b1):
            continue
        # Each side of the space between two texts belongs to one of them: the left one may use nearly all of it
        if (a1 + a2) > (x1 + x2):
            right, alone = min(right, max(x2, a1 - pad_x - 4.0)), False
        else:
            # (two boxes of the detector may overlap by a few pixels: the card starts where the other text ends)
            left, alone = max(left, max(a2, x1 - pad_x) if a2 < (x1 + x2) / 2 else x1), False
    centered = alone and abs((x1 + x2) / 2 - width / 2) <= 0.03 * width
    if centered:
        half = min((x1 + x2) / 2 - left, right - (x1 + x2) / 2)
        return (x1 + x2) / 2 - half, (x1 + x2) / 2 + half, True
    return max(left, x1 - pad_x), right, False


def _fit_block(text, width, budget_h, max_pt, min_pt, pixels):
    """`fit_text`, where no word may be wider than the card either (it would be cut)."""
    words = text.split()
    for pt in range(max_pt, min_pt - 1, -1):
        font = make_font(pt, pixels=pixels)
        metrics = QFontMetricsF(font)
        text_h = metrics.boundingRect(QRectF(0, 0, width, 10000), TEXT_FLAGS, text).height()
        if text_h <= budget_h and max(metrics.horizontalAdvance(w) for w in words) <= width:
            break
    return font, text_h


def _build_block(boxes, i, item, width, height, pad_x, placed, pixels):
    """
    The card of one of several blocks. It always lies over its own text: the translation is fitted to the room there is,
    first on one line towards the free side, then in more lines, then in smaller letters. `placed` are the cards above.
    """
    text = (item.get('translation') or '').strip()
    if not text:
        return None
    loading = PLACEHOLDER in text
    x1, y1, x2, y2 = boxes[i]
    pad_x = min(pad_x, 10.0)
    left, right, centered = _spread(boxes, i, width, pad_x)
    if right - left < NARROW:
        pad_x = min(pad_x, 4.0)
    chrome = 2 * pad_x + BLOCK_INSET
    base_w = min(x2 + pad_x, right) - left if not centered else x2 - x1 + 2 * pad_x
    base_w = max(1.0, min(base_w, right - left))

    def across(card_w):
        return ((x1 + x2) / 2 - card_w / 2) if centered else left

    # 1. One line as large as the original's, the card as wide as it needs
    card_w = font = None
    if not loading:
        for pt in range(BLOCK_MAX_PT, READABLE_PT - 1, -1):
            candidate = make_font(pt, pixels=pixels)
            metrics = QFontMetricsF(candidate)
            if pt > READABLE_PT and metrics.lineSpacing() > max(y2 - y1, 14.0) * 1.05:
                continue
            needed = metrics.horizontalAdvance(text) + 4 + chrome
            wraps_well = y2 - y1 >= 2 * metrics.lineSpacing()  # a paragraph stays a paragraph
            if needed <= (base_w if wraps_well else right - left):
                card_w, font, text_h = max(base_w, needed), candidate, metrics.lineSpacing()
                break

    # 2. Several lines: over the block and, if that is not enough, over the free space below it
    if font is None:
        card_w = base_w
        for card_w in (base_w, right - left):
            x = across(card_w)
            floor = min([b[1] - BLOCK_PAD_Y - 1 for j, b in enumerate(boxes)
                         if j != i and b[1] >= (y1 + y2) / 2 and b[0] - pad_x < x + card_w and b[2] + pad_x > x] + [height - 4.0])
            room = max(y2, floor) - y1
            text_w = max(card_w - chrome, 10.0)
            own = max(y2 - y1 + 2 * BLOCK_PAD_Y, 12.0)
            font, text_h = _fit_block(text, text_w, own, BLOCK_MAX_PT, READABLE_PT, pixels)
            if text_h > own or font_points(font) < READABLE_PT + 1:
                font, text_h = _fit_block(text, text_w, room, READABLE_PT + 1, BLOCK_MIN_PT, pixels)
            if loading or (text_h <= room and font_points(font) >= READABLE_PT - 1):
                break

    x = across(card_w)
    top, bottom = y1 - BLOCK_PAD_Y, y2 + BLOCK_PAD_Y
    if text_h + 2 > bottom - top and not loading:
        bottom = top + text_h + 2
    # Rows closer than the margins of their cards share the space between them
    for j, b in enumerate(boxes):
        if j == i or b[0] - pad_x >= x + card_w or b[2] + pad_x <= x:
            continue
        if b[1] >= (y1 + y2) / 2:
            bottom = min(bottom, max(b[1] - BLOCK_PAD_Y, (y2 + b[1]) / 2))
        elif b[3] <= (y1 + y2) / 2:
            top = max(top, min(b[3] + BLOCK_PAD_Y, (b[3] + y1) / 2))
    for above in placed:
        if above.left() < x + card_w and above.right() > x and above.top() < top < above.bottom() <= y1 + 0.5 * (y2 - y1):
            top = above.bottom()
    if bottom > height:
        top, bottom = max(0.0, min(top, height - (bottom - top))), float(height)
    card = QRectF(x, max(0.0, top), card_w, max(12.0, bottom - max(0.0, top)))
    text_rect = QRectF(card.left() + max(pad_x + BLOCK_INSET, 13.0), card.top(), max(card_w - chrome, 10.0) + 2, card.height())
    lines = max(1, min(3, round((y2 - y1) / 34)))
    return Scene(card, text_rect, text, font, TEXT_FLAGS, loading, lines, None)


def font_points(font):
    return font.pointSizeF() if font.pointSizeF() > 0 else font.pixelSize() * 72 / 96


def build_scenes(items, width, height, pad_x, pixels=False):
    """One scene per block of text (menus, buttons); a single scene for a plain dialogue."""
    speakers = [it for it in items if it.get('is_name')]
    dialogue = [it for it in items if not it.get('is_name')]
    if len(dialogue) < 2:
        scene = build_scene(items, width, height, pad_x, pixels=pixels)
        return [scene] if scene is not None else []
    dialogue = sorted((it for it in dialogue if it.get('box')), key=lambda it: union_box([it])[1])
    boxes = [union_box([it]) for it in dialogue]
    # The speaker's name is text too: the cards leave it alone
    boxes += [union_box([it]) for it in speakers if it.get('box')]
    scenes = []
    for i, item in enumerate(dialogue):
        scene = _build_block(boxes, i, item, width, height, pad_x, [s.card for s in scenes], pixels)
        if scene is not None:
            scenes.append(scene)
    if speakers and scenes:
        scenes[0].chip = build_chip(speakers, scenes[0].card, width, height, pixels)
    return scenes


def build_document_scenes(items, width, height, pad_x, pixels=False):
    """
    One card per block of a document page. Each card covers its original block and the font is fitted to that block's
    box (the largest size, up to 20 pt, whose wrapped translation fits); if even the smallest does not fit, the card
    grows downward just enough. There is no speaker tab: a document has no speakers.
    """
    margin = 4.0
    inset = 8.0  # room for the accent bar
    px = min(pad_x, 12.0)
    py = px * 0.5
    flags = int(Qt.AlignmentFlag.AlignLeft) | int(Qt.AlignmentFlag.AlignVCenter) | int(Qt.TextFlag.TextWordWrap)
    scenes = []
    for item in items:
        text = (item.get('translation') or '').strip()
        box = union_box([item])
        if item.get('is_name') or not text or box is None:
            continue
        x1, y1, x2, y2 = box
        card_w = min(max(x2 - x1 + 2 * px * 0.5, 80.0), width - 2 * margin)
        text_w = card_w - px - inset - px * 0.5
        font, text_h = fit_text(text, text_w, max(y2 - y1 - 2 * py, 10.0), 20, 8, flags, pixels)
        card_h = max(y2 - y1 + 2 * py, text_h + 2 * py)
        card_x = min(max(x1 - px * 0.5, margin), width - card_w - margin)
        card_y = min(max(y1 - py, margin), max(margin, height - card_h - margin))
        card = QRectF(card_x, card_y, card_w, card_h)
        text_rect = QRectF(card_x + px + inset, card_y + py, text_w, card_h - 2 * py)
        scenes.append(Scene(card, text_rect, text, font, flags, False, 1, None))
    return scenes


# ----------------------------------------------------------------------
# Painting
# ----------------------------------------------------------------------
def paint_card(painter, scene, card, alpha, text_alpha, bg_opacity, text_color, phase=0.0):
    """
    Draws a scene with its card at `card` (the overlay slides it, so it may differ from scene.card). `alpha` is the
    fade of the whole card, `text_alpha` the fade-in of the text; `bg_opacity` (the opacity setting) only affects the
    backgrounds, never the text. `phase` animates the loading skeleton.
    """
    painter.setOpacity(alpha * bg_opacity)
    draw_panel(painter, card, with_accent=True)
    painter.setOpacity(alpha)

    if scene.loading:
        draw_skeleton(painter, card, scene, phase)
    else:
        # The text is positioned relative to the current card so it does not "shake" during the slide
        shift = card.center() - scene.card.center()
        text_rect = scene.text_rect.translated(shift)
        painter.setFont(scene.font)
        painter.setOpacity(alpha * text_alpha)
        painter.setPen(QColor(0, 0, 0, 150))
        painter.drawText(text_rect.translated(0, 1.2), scene.flags, scene.text)
        painter.setPen(text_color)
        painter.drawText(text_rect, scene.flags, scene.text)

    if scene.chip:
        painter.setOpacity(alpha)
        draw_chip(painter, scene.chip, bg_opacity)


def paint_scene(painter, scene, bg_opacity, text_color, alpha=1.0, phase=0.0):
    """A scene where it was laid out, with no animation."""
    paint_card(painter, scene, scene.card, alpha, 1.0, bg_opacity, text_color, phase)


def draw_panel(painter, rect, with_accent):
    painter.setPen(Qt.PenStyle.NoPen)

    # Soft layered shadow
    opacity = painter.opacity()
    for grow, alpha in ((16, 7), (11, 11), (7, 16), (3, 24)):
        painter.setOpacity(opacity * alpha / 255.0 * 4.0)
        painter.setBrush(QColor(0, 0, 0))
        painter.drawRoundedRect(rect.adjusted(-grow, -grow + 4, grow, grow + 4),
                                CARD_RADIUS + grow, CARD_RADIUS + grow)
    painter.setOpacity(opacity)

    # Dark glass body
    grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    grad.setColorAt(0.0, BG_TOP)
    grad.setColorAt(1.0, BG_BOTTOM)
    painter.setBrush(grad)
    painter.setPen(QPen(EDGE, 1.0))
    painter.drawRoundedRect(rect, CARD_RADIUS, CARD_RADIUS)

    if with_accent:
        painter.setPen(Qt.PenStyle.NoPen)
        inset = min(11.0, rect.height() * 0.25)  # (a card over a menu label is not much taller than its text)
        bar = QRectF(rect.left() + min(9.0, 0.8 * inset + 1), rect.top() + inset, 3.5, max(4.0, rect.height() - 2 * inset))
        accent = QLinearGradient(bar.topLeft(), bar.bottomLeft())
        accent.setColorAt(0.0, ACCENT_A)
        accent.setColorAt(1.0, ACCENT_B)
        painter.setBrush(accent)
        painter.drawRoundedRect(bar, 1.75, 1.75)


def draw_skeleton(painter, card, scene, phase):
    """Pulsing gray lines while the translation has not arrived."""
    shift = card.center() - scene.card.center()
    area = scene.text_rect.translated(shift)
    lines = scene.skeleton_lines
    bar_h = 9.0
    gap = 11.0
    total = lines * bar_h + (lines - 1) * gap
    top = area.center().y() - total / 2
    widths = [1.0, 0.72, 0.5]

    painter.setPen(Qt.PenStyle.NoPen)
    span = area.width()
    center_x = area.left() + (phase * 1.6 - 0.3) * span
    for i in range(lines):
        w = area.width() * widths[i % len(widths)]
        bar = QRectF(area.left(), top + i * (bar_h + gap), w, bar_h)
        grad = QLinearGradient(center_x - span * 0.25, 0, center_x + span * 0.25, 0)
        grad.setColorAt(0.0, QColor(148, 163, 184, 55))
        grad.setColorAt(0.5, QColor(186, 230, 253, 150))
        grad.setColorAt(1.0, QColor(148, 163, 184, 55))
        painter.setBrush(grad)
        painter.drawRoundedRect(bar, bar_h / 2, bar_h / 2)


def draw_chip(painter, chip, bg_opacity=1.0):
    """Name tab; bg_opacity only scales its background, the name stays fully opaque."""
    rect = chip.rect
    opacity = painter.opacity()

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setOpacity(opacity * bg_opacity * 0.35)
    painter.setBrush(QColor(0, 0, 0))
    painter.drawRoundedRect(rect.adjusted(-3, -1, 3, 5), 10, 10)
    painter.setOpacity(opacity * bg_opacity)

    grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    grad.setColorAt(0.0, QColor(38, 30, 14, 245))
    grad.setColorAt(1.0, QColor(24, 19, 9, 245))
    painter.setBrush(grad)
    painter.setPen(QPen(QColor(SPEAKER.red(), SPEAKER.green(), SPEAKER.blue(), 170), 1.2))
    painter.drawRoundedRect(rect, rect.height() / 2.2, rect.height() / 2.2)

    painter.setOpacity(opacity)
    painter.setFont(chip.font)
    painter.setPen(SPEAKER)
    painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), chip.text)


# ----------------------------------------------------------------------
# Export to an image
# ----------------------------------------------------------------------
STYLE_CARD = "card"    # the overlay look, drawn over the original text
STYLE_STRIP = "strip"  # the page untouched, with a band of translated text underneath
STYLE_REDRAW = "redraw"  # the letters erased and the translation lettered in their place


def _to_qimage(image_rgb):
    """RGB numpy array -> QImage of its own (the pixels are copied), at 96 dpi like the pixel-sized fonts."""
    h, w = image_rgb.shape[:2]
    data = np.ascontiguousarray(image_rgb[:, :, :3])
    qimage = QImage(data.data, w, h, 3 * w, QImage.Format.Format_RGB888).copy()
    qimage.setDotsPerMeterX(3780)
    qimage.setDotsPerMeterY(3780)
    return qimage


def _to_array(qimage):
    qimage = qimage.convertToFormat(QImage.Format.Format_RGB888)
    h, w = qimage.height(), qimage.width()
    ptr = qimage.constBits()
    ptr.setsize(qimage.bytesPerLine() * h)
    rows = np.frombuffer(ptr, dtype=np.uint8).reshape(h, qimage.bytesPerLine())
    return rows[:, :w * 3].reshape(h, w, 3).copy()


def _paint_cards(qimage, items, bg_opacity, text_color, pad_x, document=False):
    painter = QPainter(qimage)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    build = build_document_scenes if document else build_scenes
    for scene in build(items, qimage.width(), qimage.height(), pad_x, pixels=True):
        if document:
            # The glass of the overlay lets a little of what is under it through, which on a white page leaves the
            # original text readable: a solid base hides it (the opacity setting still lets it show on purpose)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(BG_TOP.red(), BG_TOP.green(), BG_TOP.blue()))
            painter.setOpacity(bg_opacity)
            painter.drawRoundedRect(scene.card, CARD_RADIUS, CARD_RADIUS)
            painter.setOpacity(1.0)
        paint_scene(painter, scene, bg_opacity, text_color)
    painter.end()
    return qimage


def _paint_strip(qimage, items, text_color, pad_x, document=False):
    """
    The page with a band underneath: the speaker (if any) in amber, then the translated text. For a document the band
    holds every block, one paragraph per line, and grows as tall as the text needs.
    """
    width = qimage.width()
    speakers = [it for it in items if it.get('is_name') and it.get('translation')]
    dialogue = [it for it in items if not it.get('is_name') and it.get('translation')]
    text = ("\n" if document else " ").join(it['translation'].strip() for it in dialogue)
    if not text:
        return qimage

    margin = max(12.0, pad_x)
    flags = int(Qt.AlignmentFlag.AlignLeft) | int(Qt.AlignmentFlag.AlignTop) | int(Qt.TextFlag.TextWordWrap)
    text_w = width - 2 * margin - 8.0
    font, text_h = fit_text(text, text_w, max(220.0, qimage.height()) if document else 220.0, 16 if document else 20, 12, flags, pixels=True)
    name = speakers[0]['translation'].strip() if speakers else ""
    name_font = make_font(10.5, QFont.Weight.Bold, pixels=True)
    name_h = QFontMetricsF(name_font).lineSpacing() + 4.0 if name else 0.0
    strip_h = int(text_h + name_h + 2 * margin * 0.6 + 1)

    canvas = QImage(width, qimage.height() + strip_h, QImage.Format.Format_RGB888)
    canvas.setDotsPerMeterX(3780)
    canvas.setDotsPerMeterY(3780)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    painter.drawImage(0, 0, qimage)
    band = QRectF(0, qimage.height(), width, strip_h)
    grad = QLinearGradient(band.topLeft(), band.bottomLeft())
    grad.setColorAt(0.0, BG_TOP.lighter(100))
    grad.setColorAt(1.0, BG_BOTTOM)
    painter.fillRect(band, QColor(BG_TOP.red(), BG_TOP.green(), BG_TOP.blue()))
    painter.fillRect(band, grad)
    pad_y = margin * 0.6
    accent = QLinearGradient(QPointF(0, band.top()), QPointF(0, band.bottom()))
    accent.setColorAt(0.0, ACCENT_A)
    accent.setColorAt(1.0, ACCENT_B)
    painter.fillRect(QRectF(margin * 0.5, band.top() + pad_y, 3.5, strip_h - 2 * pad_y), accent)

    y = band.top() + pad_y
    x = margin + 8.0
    if name:
        painter.setFont(name_font)
        painter.setPen(SPEAKER)
        painter.drawText(QRectF(x, y, text_w, name_h), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), name)
        y += name_h
    painter.setFont(font)
    painter.setPen(text_color)
    painter.drawText(QRectF(x, y, text_w, text_h), flags, text)
    painter.end()
    return canvas


def render_page(image_rgb, items, style=STYLE_CARD, bg_opacity=1.0, text_color=None, pad_x=20.0, document=False,
                rewrite=True):
    """
    The page as an RGB array with the translation drawn on it, with the look of the overlay. `items` are the results of
    `OCRTranslator.process_image` (boxes in page coordinates). STYLE_STRIP returns a taller image (the band is added
    underneath). Without any translated text the page comes back unchanged. `document` is for pages with many blocks of
    text: the blocks on a plain background are rewritten in place (the original erased, the translation written in its
    colour; `rewrite=False` turns that off) and the others get one card each, with the font fitted to the block.
    """
    color = text_color if isinstance(text_color, QColor) and text_color.isValid() else QColor(text_color or TEXT)
    if not color.isValid():
        color = QColor(TEXT)
    qimage = _to_qimage(image_rgb)
    if style == STYLE_STRIP:
        qimage = _paint_strip(qimage, items, color, float(pad_x), document)
    elif style == STYLE_REDRAW:
        from ui import redraw_render
        leftover = redraw_render.draw(qimage, image_rgb, items)  # what could not be lettered keeps a card
        qimage = _paint_cards(qimage, leftover, bg_opacity, color, float(pad_x), document=True)
    else:
        if document and rewrite:
            from ui import page_rewrite
            items = page_rewrite.rewrite_blocks(qimage, image_rgb, items)  # what could not be rewritten keeps a card
        qimage = _paint_cards(qimage, items, bg_opacity, color, float(pad_x), document)
    return _to_array(qimage)
