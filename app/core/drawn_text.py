"""
Reads the text the OCR could not read in a picture (hand-drawn or stylised lettering, sound effects, small print) with
a vision model on Groq. The detector of the OCR already knows where every line of text is; the pieces of the page it found but the
OCR left unread are cut out, numbered, and the model says what is written in each. Where the text is
comes from the detector, not from the model, whose coordinates are rough. The picture of the page is sent to Groq, so
this only runs when the user turns it on.
"""
import base64
import json
import re
import time

import cv2

from core.languages import language
from core.logger_config import get_logger

logger = get_logger("DrawnText")

VISION_MODEL = "qwen/qwen3.8-27b"
MAX_SIDE = 1600  # px of the picture that is sent
MAX_BOXES = 24  # the free tier allows 1000 output tokens a minute: a reply for more boxes would not fit
# The free tier refuses a request that asks for more than it allows
MAX_TOKENS = 560
MAX_WAIT = 65  # seconds worth waiting for the limit to reset before the page goes without these texts
REQUEST_TIMEOUT = 60  # seconds: a picture takes longer than the few seconds a line of dialogue is given
MIN_AREA = 200  # px of a box worth asking about

_CJK = re.compile(r'[぀-ヿ㐀-鿿가-힯]')
_NOTE = re.compile(r'\s*\([^()]{12,}\)\s*$')
_LINE = re.compile(r'^\s*([\d,\s+]+)\|\s*(sfx|speech)\s*\|(.+?)\|(.+)$', re.I)


def prompt_for(source, target):
    source_name, target_name = language(source).prompt, language(target).prompt
    return (
        f"These are numbered pieces cut out of a picture (it may be a poster, a sign, a screenshot, a comic page...). Each may hold text in {source_name} that an OCR could not read. Say what is "
        "written in each. Answer ONLY with lines in the form  ids|kind|text|translation , one line per piece of text. "
        "ids: the numbers of the pieces that together make that text, separated by commas (one word or balloon "
        "can be split into several pieces). kind: sfx for hand-drawn sound effects and mimetic words, speech for any other text (speech, signs, titles, labels). text: the "
        f"original, as written. translation: natural {target_name}, short enough to be lettered in the same place; for a sound effect "
        "what it means in this scene (what the character feels or does), never a romanization. A piece that holds no "
        "text (a part of the drawing) is left out. Only the lettering itself: no notes, no explanations, no parentheses. No other words."
    )


def unread_boxes(boxes, results):
    """The detector's boxes that no result covers, the biggest first, as [(number, (x1, y1, x2, y2))]."""
    covered = []
    for result in results:
        lines = (result.get('layout') or {}).get('lines')
        covered.extend(lines or [(*result['box'][0], *result['box'][2])])
    unread = []
    for box in boxes:
        x1, y1, x2, y2 = box['rect']
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        if (x2 - x1) * (y2 - y1) < MIN_AREA or any(a - 4 <= cx <= c + 4 and b - 4 <= cy <= d + 4
                                                    for a, b, c, d in covered):
            continue
        unread.append(box['rect'])
    unread.sort(key=lambda r: (r[2] - r[0]) * (r[3] - r[1]), reverse=True)
    unread = unread[:MAX_BOXES]
    unread.sort(key=lambda r: (r[1] // 150, -r[0]))  # roughly reading order
    return list(enumerate(unread, start=1))


def contact_sheet(image, numbered):
    """
    The pieces of the page to be read, each cut out with a little around it, enlarged and numbered, laid out on one
    sheet (a data URL). A model that is shown the whole page with marks mixes the numbers up; a piece on its own cannot
    be mistaken for another.
    """
    height, width = image.shape[:2]
    bgr = cv2.cvtColor(image[:, :, :3], cv2.COLOR_RGB2BGR)
    tiles = []
    for number, (x1, y1, x2, y2) in numbered:
        margin = max(6, int(0.15 * max(x2 - x1, y2 - y1)))
        crop = bgr[max(0, y1 - margin):min(height, y2 + margin), max(0, x1 - margin):min(width, x2 + margin)]
        factor = min(3.0, max(1.0, 110 / max(1, max(crop.shape[:2]))))
        factor = min(factor, 260 / max(1, max(crop.shape[:2])))
        crop = cv2.resize(crop, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC)
        tile = cv2.copyMakeBorder(crop, 30, 6, 6, 6, cv2.BORDER_CONSTANT, value=(255, 255, 255))
        cv2.putText(tile, str(number), (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 2, cv2.LINE_AA)
        cv2.rectangle(tile, (0, 0), (tile.shape[1] - 1, tile.shape[0] - 1), (0, 0, 255), 1)
        tiles.append(tile)
    # rows, left to right, up to the width of the sheet
    sheet_w, rows, row, used = 1400, [], [], 0
    for tile in tiles:
        if row and used + tile.shape[1] + 8 > sheet_w:
            rows.append(row)
            row, used = [], 0
        row.append(tile)
        used += tile.shape[1] + 8
    rows.append(row)
    lines = []
    for row in rows:
        tallest = max(t.shape[0] for t in row)
        parts = [cv2.copyMakeBorder(t, 0, tallest - t.shape[0], 0, 8, cv2.BORDER_CONSTANT, value=(255, 255, 255))
                 for t in row]
        line = cv2.hconcat(parts)
        lines.append(cv2.copyMakeBorder(line, 0, 8, 0, max(0, sheet_w - line.shape[1]), cv2.BORDER_CONSTANT,
                                        value=(255, 255, 255)))
    sheet = cv2.vconcat(lines)
    return "data:image/jpeg;base64," + base64.b64encode(cv2.imencode(".jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, 92])[1]).decode()


def parse_reply(reply):
    """[([box numbers], kind, original, translation)] of every well-formed line of the reply."""
    found = []
    for line in (reply or "").splitlines():
        match = _LINE.match(line)
        if not match:
            continue
        numbers = [int(n) for n in re.findall(r"\d+", match.group(1))]
        text, translation = " ".join(match.group(3).split()), " ".join(match.group(4).split())
        translation = _NOTE.sub("", translation)  # an explanation in brackets after the lettering
        if numbers and text and translation:
            found.append((numbers, match.group(2).lower(), text, translation))
    return found


def _same_text(block, text, rect):
    """True when `block` says the same as `text` right next to `rect` (a repeat, not a second text)."""
    x1, y1, x2, y2 = rect
    a, b, c, d = block['layout']['lines'][0]
    for r in block['layout']['lines'][1:]:
        a, b, c, d = min(a, r[0]), min(b, r[1]), max(c, r[2]), max(d, r[3])
    near = max(x2 - x1, y2 - y1, c - a, d - b)
    gap_x, gap_y = max(a - x2, x1 - c, 0), max(b - y2, y1 - d, 0)
    return block['original'] == text and max(gap_x, gap_y) <= near


def new_blocks(found, numbered, source):
    """The blocks the model read, in the shape of the results of `OCRTranslator.process_image`."""
    boxes = dict(numbered)
    blocks = []
    for numbers, kind, text, translation in found:
        rects = [boxes[n] for n in numbers if n in boxes]
        if not rects or translation == text:
            continue
        if source in ("ja", "zh-cn", "zh-tw", "ko") and not _CJK.search(text):
            continue  # prices, Latin logos
        x1, y1 = min(r[0] for r in rects), min(r[1] for r in rects)
        x2, y2 = max(r[2] for r in rects), max(r[3] for r in rects)
        if (x2 - x1) * (y2 - y1) > 3 * sum((r[2] - r[0]) * (r[3] - r[1]) for r in rects):
            continue  # pieces scattered over the page cannot be one text
        vertical = (y2 - y1) > 1.5 * (x2 - x1)
        if any(_same_text(b, text, (x1, y1, x2, y2)) for b in blocks):
            continue  # the model split one text in two columns and read both
        blocks.append({
            'original': text, 'translation': translation, 'box': [[x1, y1], [x2, y1], [x2, y2], [x1, y2]],
            'confidence': 0.5, 'is_name': False,
            'layout': {'vertical': vertical, 'sfx': True, 'kind': kind if kind == 'sfx' else 'text', 'colour': None,
                       'size': min(x2 - x1, y2 - y1), 'lines': list(rects)},
        })
    return blocks


def _ask(clients, prompt, url, sleep, max_tokens=MAX_TOKENS):
    """The reply of the model, trying every key; when all are at their limit, waits once for the shortest reset."""
    for attempt in range(2):
        waits = []
        for client in clients:
            try:
                reply = client.chat.completions.create(
                    model=VISION_MODEL, temperature=0.1, max_completion_tokens=max_tokens, reasoning_effort="none",
                    timeout=REQUEST_TIMEOUT,
                    messages=[{"role": "user", "content": [{"type": "text", "text": prompt},
                                                           {"type": "image_url", "image_url": {"url": url}}]}])
                return reply.choices[0].message.content
            except Exception as e:
                if getattr(e, "status_code", None) != 429:
                    logger.warning(f"The vision model did not answer ({type(e).__name__}).")
                    continue
                after = re.search(r"try again in (?:(\d+)m)?([\d.]+)s", str(e))
                waits.append(int(after.group(1) or 0) * 60 + float(after.group(2)) if after else 60.0)
        if attempt or not waits or min(waits) > MAX_WAIT:
            break
        logger.info(f"Vision model at its limit: waiting {min(waits):.0f}s.")
        sleep(min(waits) + 1)
    logger.warning("This page goes without the text only the vision model reads.")
    return ""


def locate_prompt(source, target):
    source_name, target_name = language(source).prompt, language(target).prompt
    return (
        f"This is a picture (it may be a poster, a screenshot, a comic page...). Find the hand-drawn sound effects and large stylized lettering in {source_name} drawn as "
        "part of the art (not the text of speech bubbles, captions or interface). Answer ONLY with a JSON array, one "
        'object per sound effect: {"box": [x1, y1, x2, y2], "text": "the original", "translation": "what it means in '
        f'this scene in natural {target_name}, short enough to be lettered in the same place, never a romanization", "color": '
        '"#rrggbb"}. "color" is the colour of the letters themselves. The box coordinates are integers from 0 to 1000 '
        "relative to the image, tight around the letters. An empty array if there are none."
    )


def parse_located(reply, side):
    """[(box in pixels, original, translation, colour)] of every well-formed object of the reply."""
    found = []
    for match in re.finditer(r"\{[^{}]*\}", reply or "", re.S):
        try:
            item = json.loads(match.group(0), strict=False)
            x1, y1, x2, y2 = (float(v) * side / 1000 for v in item["box"])
            text = " ".join(str(item["text"]).split())
            translation = _NOTE.sub("", " ".join(str(item["translation"]).split()))
        except (ValueError, KeyError, TypeError):
            continue
        colour = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(item.get("color", "")).strip())
        colour = tuple(bytes.fromhex(colour.group(1))) if colour else None
        if text and translation and x2 > x1 and y2 > y1:
            found.append(((x1, y1, x2, y2), text, translation, colour))
    return found


def _overlap(rect, others):
    x1, y1, x2, y2 = rect
    for a, b, c, d in others:
        shared = max(0, min(x2, c) - max(x1, a)) * max(0, min(y2, d) - max(y1, b))
        if shared > 0.3 * max(1, min((x2 - x1) * (y2 - y1), (c - a) * (d - b))):
            return True
    return False


def located_blocks(found, taken, source, width, height):
    """
    Sound effects the model located by coordinates, which are only rough: the renderer finds their letters inside the
    box. What lies over text that is already known (read by the OCR, or by the pieces above) is left out.
    """
    blocks = []
    for (x1, y1, x2, y2), text, translation, colour in found:
        rect = (int(max(0, x1)), int(max(0, y1)), int(min(width, x2)), int(min(height, y2)))
        if rect[2] - rect[0] < 8 or rect[3] - rect[1] < 8 or translation == text:
            continue
        if source in ("ja", "zh-cn", "zh-tw", "ko") and not _CJK.search(text):
            continue
        if _overlap(rect, taken):
            continue
        taken = taken + [rect]
        blocks.append({
            'original': text, 'translation': translation,
            'box': [[rect[0], rect[1]], [rect[2], rect[1]], [rect[2], rect[3]], [rect[0], rect[3]]],
            'confidence': 0.5, 'is_name': False,
            'layout': {'vertical': False, 'sfx': True, 'kind': 'sfx', 'colour': colour,
                       'size': min(rect[2] - rect[0], rect[3] - rect[1]), 'lines': [rect]},
        })
    return blocks


def square_picture(image):
    """The page padded to a square (the model measures its boxes as on one) as (data URL, side in px of the page)."""
    height, width = image.shape[:2]
    side = max(width, height)
    square = cv2.copyMakeBorder(cv2.cvtColor(image[:, :, :3], cv2.COLOR_RGB2BGR), 0, side - height, 0, side - width,
                                cv2.BORDER_CONSTANT, value=(255, 255, 255))
    if side > MAX_SIDE:
        square = cv2.resize(square, (MAX_SIDE, MAX_SIDE), interpolation=cv2.INTER_AREA)
    return "data:image/jpeg;base64," + base64.b64encode(
        cv2.imencode(".jpg", square, [cv2.IMWRITE_JPEG_QUALITY, 90])[1]).decode(), side


def add_unread_text(image, results, boxes, clients, source, target, sleep=time.sleep):
    """`results` plus the text of the page (an RGB array) that the OCR did not read and the vision model did."""
    if not clients:
        return results
    height, width = image.shape[:2]
    numbered = unread_boxes(boxes, results)
    added = []
    if numbered:  # what the detector found and the OCR could not read
        reply = _ask(clients, prompt_for(source, target), contact_sheet(image, numbered), sleep)
        added = new_blocks(parse_reply(reply), numbered, source)
    # Hand-drawn sound effects are often not found by the detector at all: the model is asked where they are
    taken = [(*r['box'][0], *r['box'][2]) for r in results + added] + [b['rect'] for b in boxes]
    url, side = square_picture(image)
    reply = _ask(clients, locate_prompt(source, target), url, sleep, 380)
    added += located_blocks(parse_located(reply, side), taken, source, width, height)
    return results + added
