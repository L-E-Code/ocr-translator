import abc
import copy
import os
import difflib
import re
import time
import threading
import hashlib
import unicodedata
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from difflib import SequenceMatcher
from PIL import Image
import cv2
import numpy as np
from dotenv import load_dotenv
from deep_translator import MyMemoryTranslator, GoogleTranslator
from core.translation_cache import PersistentTranslationCache
from core.glossary import Glossary
from core.circuit_breaker import CircuitBreaker
from core import ai_server, secrets_store
from core.text_rules import TextRules
from core.translation_check import find_problems
from core.paths import root_path
from core.languages import language, language_code, rapidocr_language, has_script, joins_with_space
from core.reading_modes import MODE_DIALOGUE, MODE_DOCUMENT, MODE_REDRAW
from core.redraw_layout import redraw_blocks
from core.name_memory import NameMemory
from core.placeholders import FAILED, LOADING, is_placeholder
from core.ssl_fallback import rapidocr_certificate_fallback

load_dotenv(root_path(".env"))

from core.logger_config import get_logger
logger = get_logger("OCR")

# Hide internal warnings


def compute_text_similarity(text1, text2):
    """
    Computes the similarity (0.0 to 1.0) between two screen readings,
    ignoring spaces and punctuation, to tell whether it is still
    the same line of dialogue.
    """
    if not text1 or not text2:
        return 0.0
    t1 = re.sub(r'[\s\W_]+', '', text1)
    t2 = re.sub(r'[\s\W_]+', '', text2)
    if not t1 or not t2:
        return 0.0
    if t1 == t2:
        return 1.0
    return SequenceMatcher(None, t1, t2).ratio()

def is_same_reading(new, old):
    """
    True if `new` is the text `old` read again, give or take a character the OCR wavers on. A longer text is a new one (it
    is still being typed: the last letters must not be lost), and so is one with other numbers.
    """
    a, b = (re.sub(r'[\s\W_]+', '', text or '') for text in (new, old))
    if not a or not b:
        return (new or '').strip() == (old or '').strip()
    if a == b:
        return True
    if len(a) > len(b) or re.findall(r'\d+', a) != re.findall(r'\d+', b):
        return False
    return SequenceMatcher(None, a, b).ratio() >= 0.85

def box_rect(box):
    """(x1, y1, x2, y2) of a box given as points."""
    xs, ys = [pt[0] for pt in box], [pt[1] for pt in box]
    return min(xs), min(ys), max(xs), max(ys)

def contains_japanese(text):
    """
    Checks whether the text contains Japanese characters (Hiragana, Katakana or Kanji).
    """
    return bool(re.search(r'[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FAF]', text))

# A single Han or Hangul character can be a whole word or name (楓, 嗯, 네, or a Japanese menu label such as 炎); a lone
# kana is never one
_WORD_CHAR = r'[㐀-鿿가-힯]'

# Characters drawn as a line or an icon on screen (一 is also the long-vowel mark): never a word on their own
_NOT_A_WORD = '一丨ー'

def is_single_word_char(text, source_lang):
    """True if the text is one character that is a word on its own in the source language (Chinese, Korean)."""
    return (len(text) == 1 and bool(re.fullmatch(_WORD_CHAR, text)) and text not in _NOT_A_WORD
            and has_script(text, source_lang))

def is_meaningful_text(text, source_lang='ja'):
    """
    Filters out empty noise and content-less text.
    """
    cleaned = re.sub(r'[\s\W_]+', '', text)
    if len(cleaned) < 2 and not is_single_word_char(cleaned, source_lang):
        return False
    return has_script(cleaned, source_lang)

# A single character is kept only when read with this confidence (a lone icon is read as a character with less)
SINGLE_CHAR_MIN_SCORE = 0.8

# Regions with a height from this value (px) up are not upscaled
UPSCALE_MAX_HEIGHT = 200

def preprocess_for_ocr(image, keep_colour=False):
    """
    Applies computer vision to text boxes, dialogues and titles on screen:
    - 2.0x upscale (cubic interpolation) only when the region is small (height < UPSCALE_MAX_HEIGHT);
      captures that are already sharp/large keep their native resolution
    - Converts to sharp grayscale without creating destructive blur, unless `keep_colour` (then the RGB image is
      kept: coloured text as bright as its background, such as red on green, vanishes in grayscale)
    """
    if isinstance(image, str):
        if not os.path.exists(image):
            return None, 1.0
        image = cv2.imread(image)
        if image is None:
            return None, 1.0
        image = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)

    h, w = image.shape[:2]
    gray = image if keep_colour else cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)

    # 1. Conditional upscale
    if h >= UPSCALE_MAX_HEIGHT:
        return gray, 1.0

    scale_factor = 2.0
    gray = cv2.resize(gray, (int(w * scale_factor), int(h * scale_factor)), interpolation=cv2.INTER_CUBIC)
    
    return gray, scale_factor

def clean_character_name(text):
    """
    Sanitizes names and titles read by OCR:
    - Normalizes symbols, special characters and spurious spaces
    """
    if not text:
        return ""
    text = text.strip()
    text = re.sub(r'^[@＠][ョ]', 'ショ', text)
    text = re.sub(r'^[ツッ][司ョ]', 'ショ', text)
    text = re.sub(r'^[cC]+(?=[A-Z])', '', text)
    text = re.sub(r'^[・\s\W_]+|[・\s\W_]+$', '', text)
    return text.strip()

def clean_ocr_punctuation(text):
    """
    Sanitizes punctuation and corrupted characters common in stylized on-screen fonts and visual media:
    - Normalizes opening quotes and the fusion of '「' with 'い' (e.g. 『っしゃ / っしゃ -> 「いらっしゃ)
    - Converts '@' or '＠' in dialogues to '！'
    - Fixes classic katakana and kanji confusions
    - Cleans corrupted tails of music notes or visual symbols (e.g. '一守め」', '古一)d」' -> '」')
    """
    if not text:
        return ""
        
    text = text.strip()
        
    # 1. Normalizes opening quotes and common fusions with the first letter
    text = re.sub(r'^[『「]?[さうっ]しゃいませ', '「いらっしゃいませ', text)
    text = re.sub(r'^[『「]?[っ]しゃ', '「いらっしゃ', text)
    text = re.sub(r'^[『「][っ]', '「っ', text)
    text = re.sub(r'^[『]', '「', text)
    
    # 2. Converts @ to ! in dialogues and removes isolated Latin letters
    text = re.sub(r'[@＠]', '！', text)
    text = re.sub(r'\s+[a-zA-Z]\s+', ' ', text)
    
    # 3. Fixes common greetings and farewells (e.g. いま世 / いま笹 -> いませ！)
    # (only where the sentence ends: いま世界は is a real phrase)
    text = re.sub(r'いま[世笹](?=[\s。、！!？?」』]|$)', 'いませ！', text)
    
    # 4. Common grammar patterns (〜になりまして / になります)
    text = re.sub(r'こちら[暖医尼隈厄]*[なゆり]+まし[てで]', 'こちらになりまして', text)

    
    # 5. Fixes katakana with crossed strokes
    text = re.sub(r'オスス[次女・]', 'オススメ', text)
    
    # 6. Frequent vocabulary in interfaces and menus (看板 = sign)
    text = re.sub(r'(^|\s)[包母ほ]ちら', r'\1こちら', text)
    text = re.sub(r'看[楓根]', '看板', text)

    
    # 7. Removes stray closing quotes right after an exclamation mark
    text = re.sub(r'！\s*[』」]+', '！ ', text)
    
    # 8. Removes corrupted tails at the end of lines (caused by ♪, ♥ or icons)
    # The junk has to be there: a line may really end in 空, め (だめ, はじめ) or a closing parenthesis
    text = re.sub(r'(?:[-~][宙空]+|[宙空]{2,})」?$', '」', text)
    if not re.search(r'[(（]', text):
        text = re.sub(r'[旭古一\-~]+[守恋]?[-~]?[0-9oO]?[めdD)）]+」?$', '」', text)
    text = re.sub(r'\[$', 'た。', text)
    text = re.sub(r'(?<![A-Za-zＡ-Ｚａ-ｚ])V$', '」', text)  # (not the V of TV)
    
    # If the line started with 「 but did not close
    if '「' in text and not text.endswith('」'):
        text = text + '」'
        
    return text.strip()

# ==========================================
# 1. HYBRID ARCHITECTURE (STRATEGY PATTERN)
#           RapidOCR
# ==========================================

class BaseOCREngine(abc.ABC):
    @abc.abstractmethod
    def extract_text_boxes(self, image_np, offset_x=0, offset_y=0, mode=MODE_DIALOGUE):
        pass

    def warm_up(self):
        """Runs a throwaway inference so the first real read does not pay for the initialization."""
        pass

HUD_KEYWORDS = {
    'auto', 'skip', 'save', 'load', 'q.save', 'q.load', 'qsave', 'qload',
    'config', 'log', 'back', 'next', 'menu', 'voice', 'system', 'history',
    'rewind', 'fast', 'stop', 'play', 'window', 'full'
}

def is_hud_element(text):
    """
    Identifies whether isolated text is an interface button or another on-screen control.
    """
    cleaned = re.sub(r'[\s\W_]+', '', text).lower()
    return cleaned in HUD_KEYWORDS


def calculate_dominant_font_height(items):
    """
    Computes the weighted median of the text boxes' height.
    Since the dialogue holds the vast majority of the characters on screen,
    the median weighted by character count finds the exact height
    of the main reading font, regardless of resolution (1080p, 4K, etc.).
    """
    if not items:
        return 0.0
    weighted_heights = []
    for it in items:
        h = it['h']
        weight = max(1, len(it['txt']))
        weighted_heights.extend([h] * weight)
    return float(np.median(weighted_heights))

def cluster_dialogue_lines(candidates, h_ref):
    """
    Groups dialogue text boxes that share spatial proximity
    and continuous vertical flow, discarding isolated scenery text.
    """
    if len(candidates) <= 1:
        return candidates
        
    # Sorts top to bottom
    sorted_candidates = sorted(candidates, key=lambda c: c['y1'])
    
    clusters = []
    current_cluster = [sorted_candidates[0]]
    
    for prev, curr in zip(sorted_candidates[:-1], sorted_candidates[1:]):
        # Maximum expected vertical distance between consecutive lines of the same dialogue
        max_vertical_gap = max(2.5 * h_ref, 25.0)
        gap_y = curr['y1'] - prev['y2']
        
        if gap_y <= max_vertical_gap:
            current_cluster.append(curr)
        else:
            clusters.append(current_cluster)
            current_cluster = [curr]
            
    if current_cluster:
        clusters.append(current_cluster)
        
    # Selects the dominant cluster (with the largest total character volume)
    best_cluster = max(clusters, key=lambda cl: sum(len(c['txt']) for c in cl))
    return best_cluster

# ----------------------------------------------------------------------
# Document mode: every block of text of a page, in reading order
# ----------------------------------------------------------------------
# Smallest line height, as a fraction of the dominant one, that is kept (dialogue mode uses 0.55): footnotes and
# captions are smaller than the body text but are part of the page
DOCUMENT_MIN_HEIGHT = 0.3
# A block this wide (fraction of the page width) is a heading or a full-width paragraph: it separates the columns above
# it from the ones below it
SPANNING_WIDTH = 0.6
# A line that ends before this share of its block's width does not run on into the next one
SHORT_LINE_SHARE = 0.7

def _overlap(a1, a2, b1, b2):
    return max(0, min(a2, b2) - max(a1, b1))

def cluster_text_blocks(items, h_ref, page_w):
    """
    Groups the lines of a page into blocks (paragraphs, headings, captions) and returns them in reading order.
    A line joins the block above it when it sits right under its last line (the gap is within the usual distance between
    lines of the page), shares a column with it and has a similar height; two columns side by side never merge.
    Order: top to bottom; inside a band between full-width blocks, column by column (left to right).
    """
    if not items:
        return []
    lines = sorted(items, key=lambda it: (it['y1'], it['x1']))

    def same_column(a_x1, a_x2, b_x1, b_x2):
        return _overlap(a_x1, a_x2, b_x1, b_x2) >= 0.3 * min(a_x2 - a_x1, b_x2 - b_x1)

    # 1. The usual gap between two consecutive lines of one column: paragraphs are told apart by a larger one
    gaps = []
    for i, a in enumerate(lines):
        nearest = None
        for b in lines[i + 1:]:
            gap = b['y1'] - a['y2']
            if gap > 3 * h_ref:
                break
            if gap < -0.3 * a['h'] or not same_column(a['x1'], a['x2'], b['x1'], b['x2']):
                continue
            nearest = gap if nearest is None else min(nearest, gap)
        if nearest is not None:
            gaps.append(max(0, nearest))
    # Capped (double-spaced text is the widest usual gap): with few lines the only gap measured may be the one between two
    # paragraphs, which is no line gap
    typical = min(float(np.median(gaps)), 0.9 * h_ref) if gaps else 0.0
    limit = min(max(1.5 * typical, 0.5 * h_ref), 2.5 * h_ref)

    # 2. Each line joins the block it continues, or starts a new one
    blocks = []
    for line in lines:
        target, best = None, None
        for block in blocks:
            last = block['lines'][-1]
            gap = line['y1'] - last['y2']
            if gap < -0.3 * line['h'] or gap > limit:
                continue
            if not same_column(block['x1'], block['x2'], line['x1'], line['x2']):
                continue
            if not 0.6 <= line['h'] / max(1, last['h']) <= 1.6:
                continue
            if best is None or gap < best:
                target, best = block, gap
        if target is None:
            blocks.append({'lines': [line], 'x1': line['x1'], 'x2': line['x2'], 'y1': line['y1']})
        else:
            target['lines'].append(line)
            target['x1'], target['x2'] = min(target['x1'], line['x1']), max(target['x2'], line['x2'])

    # 2b. A line that stops well short of its block's width ends the paragraph: contents entries, verses, short headings.
    # (The last line of a paragraph is always short, so it is never the one that splits.)
    paragraphs = []
    for block in blocks:
        width = block['x2'] - block['x1']
        group = []
        for k, line in enumerate(block['lines']):
            group.append(line)
            ends_early = line['x2'] - block['x1'] < SHORT_LINE_SHARE * width
            if ends_early and k < len(block['lines']) - 1:
                paragraphs.append(group)
                group = []
        if group:
            paragraphs.append(group)
    blocks = [{'lines': g, 'x1': min(l['x1'] for l in g), 'x2': max(l['x2'] for l in g), 'y1': g[0]['y1']} for g in paragraphs]

    # 3. Reading order: bands separated by full-width blocks; inside a band, column by column
    ordered = []

    def flush(band):
        columns = []  # [x1, x2, [blocks]]
        for block in sorted(band, key=lambda b: b['x1']):
            for column in columns:
                if _overlap(column[0], column[1], block['x1'], block['x2']) >= 0.5 * min(column[1] - column[0], block['x2'] - block['x1']):
                    column[2].append(block)
                    column[0], column[1] = min(column[0], block['x1']), max(column[1], block['x2'])
                    break
            else:
                columns.append([block['x1'], block['x2'], [block]])
        for column in sorted(columns, key=lambda c: c[0]):
            ordered.extend(sorted(column[2], key=lambda b: b['y1']))

    band = []
    for block in sorted(blocks, key=lambda b: b['y1']):
        if block['x2'] - block['x1'] >= SPANNING_WIDTH * page_w:
            flush(band)
            band = []
            ordered.append(block)
        else:
            band.append(block)
    flush(band)
    return [b['lines'] for b in ordered]

def document_blocks(items, h_ref, page_w, scale, offset_x, offset_y, sep=" "):
    """
    The blocks of a page as (box, text, score, is_name) results, in reading order. Item boxes are in the scaled image
    that was read; `scale` brings them back to the page and the offsets to the page's own coordinates.
    """
    results = []
    for lines in cluster_text_blocks(items, h_ref, page_w):
        boxes = [d['box'] for d in lines]
        min_x = min(min(pt[0] for pt in b) for b in boxes)
        min_y = min(min(pt[1] for pt in b) for b in boxes)
        max_x = max(max(pt[0] for pt in b) for b in boxes)
        max_y = max(max(pt[1] for pt in b) for b in boxes)
        box = [
            [int(min_x / scale) + offset_x, int(min_y / scale) + offset_y],
            [int(max_x / scale) + offset_x, int(min_y / scale) + offset_y],
            [int(max_x / scale) + offset_x, int(max_y / scale) + offset_y],
            [int(min_x / scale) + offset_x, int(max_y / scale) + offset_y],
        ]
        weight = sum(max(1, len(d['txt'])) for d in lines)
        score = sum(float(d['score']) * max(1, len(d['txt'])) for d in lines) / weight
        results.append((box, sep.join(d['txt'] for d in lines), score, False))
    return results

def detector_boxes(raw_res, scale, offset_x, offset_y):
    """Every line the detector found, read or not, in page pixels: a vision model can be asked about the unread ones."""
    boxes = []
    for item in raw_res:
        xs, ys = [p[0] for p in item[0]], [p[1] for p in item[0]]
        boxes.append({'rect': (int(min(xs) / scale) + offset_x, int(min(ys) / scale) + offset_y,
                               int(max(xs) / scale) + offset_x, int(max(ys) / scale) + offset_y),
                      'text': item[1], 'score': float(item[2]) if len(item) > 2 else 0.95})
    return boxes


class StructuredOCREngine(BaseOCREngine):
    """
    What to do with the lines a reader found (`_read_raw`): the filters, the speaker name and the grouping in blocks.
    """
    KEEP_COLOUR = False  # the reader gets the image in colour, not in shades of gray (see `preprocess_for_ocr`)

    @abc.abstractmethod
    def _read_raw(self, processed_img):
        """Reads the preprocessed image: a list of (box, text, score), with the box as four [x, y] points."""

    def extract_text_boxes(self, image_np, offset_x=0, offset_y=0, mode=MODE_DIALOGUE):
        if image_np is None or image_np.size == 0:
            return []
            
        img_h, img_w = image_np.shape[:2]
        processed_img, scale = preprocess_for_ocr(image_np, keep_colour=self.KEEP_COLOUR)
        
        full_screen = self._full_screen = mode == MODE_DIALOGUE and is_full_screen(img_w, img_h)
        raw_res = self._read_raw(processed_img)
        self.last_boxes = detector_boxes(raw_res, scale, offset_x, offset_y) if mode == MODE_REDRAW else []
        
        if not raw_res:
            return []
            
        # 1. Initial legibility filter and HUD button discard
        parsed_items = []
        for item in raw_res:
            box, txt, score = item[0], item[1].strip(), item[2] if len(item) > 2 else 0.95
            
            # Cleans leading punctuation noise; Spanish opening marks (¿ ¡) are part of the sentence
            txt = re.sub(r'^(?:(?![¿¡])[・\s\W_])+', '', txt).strip()
            if not is_meaningful_text(txt, source_lang=self.lang):
                continue
            if len(re.sub(r'[\s\W_]+', '', txt)) == 1 and score < SINGLE_CHAR_MIN_SCORE:
                continue
            
            # Discards obvious interface buttons
            if is_hud_element(txt):
                continue
                
            # Discards boxes with a negligible score and very short ones
            if score < 0.1 and len(txt) <= 2:
                continue
                
            x1 = int(min(pt[0] for pt in box) / scale)
            y1 = int(min(pt[1] for pt in box) / scale)
            x2 = int(max(pt[0] for pt in box) / scale)
            y2 = int(max(pt[1] for pt in box) / scale)
            
            w = max(1, x2 - x1)
            h = max(1, y2 - y1)
            
            parsed_items.append({
                'box': box,
                'txt': txt,
                'score': score,
                'x1': x1, 'y1': y1,
                'x2': x2, 'y2': y2,
                'w': w, 'h': h
            })
            
        if not parsed_items:
            return []

        if mode == MODE_REDRAW:
            for it in parsed_items:
                it['vertical'] = is_vertical_box(it['w'], it['h'])
            return redraw_blocks(parsed_items, offset_x, offset_y, sep=" " if joins_with_space(self.lang) else "")
            
        # 2. Weighted Median of the Dominant Font Height (H_ref)
        h_ref = calculate_dominant_font_height(parsed_items)
        
        # Scale filter: discards texts that are less than 55% of the main font height (a page keeps its footnotes)
        document = mode == MODE_DOCUMENT
        if h_ref > 8.0:
            min_height = DOCUMENT_MIN_HEIGHT if document or full_screen else 0.55
            parsed_items = [it for it in parsed_items if it['h'] >= (min_height * h_ref)]

        # Document mode: every block of the page, in reading order, no speaker
        if document:
            return document_blocks(parsed_items, h_ref, img_w, scale, offset_x, offset_y,
                                   sep=" " if joins_with_space(self.lang) else "")
            
        if not parsed_items:
            return []

        # A whole screen has text in several places and no fixed spot for a speaker: every block is kept, each in its place
        if full_screen:
            return self._screen_blocks(parsed_items, offset_x, offset_y)
            
        # 3. Adaptive Separation: Speaker Name/Title vs Main Text
        name_candidates = []
        dialogue_candidates = []
        
        for it in parsed_items:
            # It is a name candidate if:
            # - It is in the top third of the relative ROI (y1 <= 0.35 * img_h)
            # - It is not a long line (w <= 0.38 * img_w)
            # - It contains no dialogue punctuation
            # - It has a reasonable name length
            is_in_top_region = it['y1'] <= (0.35 * img_h)
            is_compact_width = it['w'] <= (0.38 * img_w)
            has_no_sentence_punct = not any(q in it['txt'] for q in ['「', '『', '。', '、', '！', '？', '!', '?', '，', ',', '…'])
            has_name_length = 1 <= len(it['txt']) <= 16
            
            if is_in_top_region and is_compact_width and has_no_sentence_punct and has_name_length:
                name_candidates.append(it)
            else:
                dialogue_candidates.append(it)

        # Without a dialogue line there is no speaker either: a short line alone at the top is the dialogue itself
        if not dialogue_candidates:
            name_candidates, dialogue_candidates = [], name_candidates
                
        results = []
        
        # 4. Speaker name/title (if found)
        if name_candidates:
            for it in name_candidates:
                name_txt, name_score = it['txt'], it['score']
                cleaned_name = clean_character_name(name_txt) if self.lang == 'ja' else name_txt.strip()
                adj_box = [[int(pt[0] / scale) + offset_x, int(pt[1] / scale) + offset_y] for pt in it['box']]
                results.append((adj_box, cleaned_name, name_score, True))

                
        # 5. Spatial grouping of the dialogue lines (removes peripheral scenery text)
        if dialogue_candidates:
            clustered_dialogue = cluster_dialogue_lines(dialogue_candidates, h_ref)
            
            clustered_dialogue = order_dialogue_items(clustered_dialogue, h_ref)
            joined_txt = " ".join([d['txt'] for d in clustered_dialogue])
            
            if self.lang == 'ja':
                joined_txt = clean_ocr_punctuation(joined_txt)
                
            all_boxes = [d['box'] for d in clustered_dialogue]
            min_x = min(min(pt[0] for pt in b) for b in all_boxes)
            min_y = min(min(pt[1] for pt in b) for b in all_boxes)
            max_x = max(max(pt[0] for pt in b) for b in all_boxes)
            max_y = max(max(pt[1] for pt in b) for b in all_boxes)
            
            d_box = [
                [int(min_x / scale) + offset_x, int(min_y / scale) + offset_y],
                [int(max_x / scale) + offset_x, int(min_y / scale) + offset_y],
                [int(max_x / scale) + offset_x, int(max_y / scale) + offset_y],
                [int(min_x / scale) + offset_x, int(max_y / scale) + offset_y]
            ]
            weight = sum(max(1, len(d['txt'])) for d in clustered_dialogue)
            block_score = sum(float(d['score']) * max(1, len(d['txt'])) for d in clustered_dialogue) / weight
            results.append((d_box, joined_txt, block_score, False))
            
        return results

    def _screen_blocks(self, items, offset_x, offset_y):
        for it in items:
            it['vertical'] = is_vertical_box(it['w'], it['h'])
        spaced = joins_with_space(self.lang)
        results = []
        for block, _ in group_dialogue_blocks(items, True, SENTENCE_END + '.…' if spaced else SENTENCE_END):
            block = order_dialogue_items(block, calculate_dominant_font_height(block))
            text = (" " if spaced else "").join(d['txt'] for d in block)
            x1, y1 = min(d['x1'] for d in block) + offset_x, min(d['y1'] for d in block) + offset_y
            x2, y2 = max(d['x2'] for d in block) + offset_x, max(d['y2'] for d in block) + offset_y
            weight = sum(max(1, len(d['txt'])) for d in block)
            score = sum(float(d['score']) * max(1, len(d['txt'])) for d in block) / weight
            results.append(([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], text, score, False))
        return results

# Distance between two letters, in heights of their box, from which they belong to two labels that the detector boxed
# together. Measured on real screens: 1.8 or more between labels, 1.5 at most inside a sentence (a letter the reading missed)
LABEL_GAP = 1.7
SENTENCE_GAP = 2.2  # the same for a long line, which is hardly ever a pair of labels
SENTENCE_CHARS = 10
_PAUSE = '。、，．,.!！?？…・♪♥～〜ー-－―'

def split_labels(chars, width, height):
    """
    Splits a row the detector boxed as one although it holds several labels ("On      Off"), by the empty space between
    letters. `chars` are (letter, x of its centre) from left to right; returns [(text, x1, x2)]. After a comma or a
    note a wide space is normal, so nothing is split there.
    """
    if len(chars) < 3:
        return [("".join(c for c, _ in chars), 0, width)]
    # A dash alone in the middle of a wide space is the background, not a letter
    chars = [c for i, c in enumerate(chars)
             if not (0 < i < len(chars) - 1 and c[0] in '-－ー―・' and chars[i + 1][1] - chars[i - 1][1] > LABEL_GAP * height)]
    limit = (SENTENCE_GAP if len(chars) >= SENTENCE_CHARS else LABEL_GAP) * height
    cuts = [i for i in range(1, len(chars)) if chars[i][1] - chars[i - 1][1] > limit
            and chars[i - 1][0] not in _PAUSE and chars[i][0] not in _PAUSE]
    parts = []
    for start, end in zip([0] + cuts, cuts + [len(chars)]):
        x1 = 0 if start == 0 else max(0, chars[start][1] - 0.6 * height)
        x2 = width if end == len(chars) else min(width, chars[end - 1][1] + 0.6 * height)
        parts.append(("".join(c for c, _ in chars[start:end]), int(x1), int(x2)))
    return parts

def merge_row_fragments(items, max_gap=1.5, sep=""):
    """
    Joins the pieces of one line of text that a detector split at a pause (such as the gap after a Chinese comma).
    `items` is a list of (box, text, score); two pieces are one line when they sit on the same row and the gap
    between them is at most `max_gap` times the line height. The merged box is the rectangle around the pieces.
    A piece of a single character is never joined: next to a speaker name it is an icon that was read as a digit or letter.
    `sep` goes between joined pieces (a space for languages that separate words, such as Korean).
    """
    def rect(box):
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        return min(xs), min(ys), max(xs), max(ys)

    rows = []
    for item in sorted(items, key=lambda it: (rect(it[0])[1] + rect(it[0])[3]) / 2):
        x1, y1, x2, y2 = rect(item[0])
        for row in rows:
            _, ry1, _, ry2 = row['rect']
            same_row = abs((y1 + y2) / 2 - (ry1 + ry2) / 2) <= 0.4 * max(y2 - y1, ry2 - ry1)
            if same_row:
                row['parts'].append(item)
                row['rect'] = (min(row['rect'][0], x1), min(ry1, y1), max(row['rect'][2], x2), max(ry2, y2))
                break
        else:
            rows.append({'parts': [item], 'rect': (x1, y1, x2, y2)})

    merged = []
    for row in rows:
        parts = sorted(row['parts'], key=lambda it: rect(it[0])[0])
        group = [parts[0]]
        for part in parts[1:]:
            gap = rect(part[0])[0] - rect(group[-1][0])[2]
            height = max(rect(part[0])[3] - rect(part[0])[1], 1)
            single = len(part[1].strip()) < 2 or len(group[-1][1].strip()) < 2
            if gap <= max_gap * height and not single:
                group.append(part)
            else:
                merged.append(group)
                group = [part]
        merged.append(group)

    result = []
    for group in merged:
        if len(group) == 1:
            result.append(group[0])
            continue
        x1 = min(rect(p[0])[0] for p in group); y1 = min(rect(p[0])[1] for p in group)
        x2 = max(rect(p[0])[2] for p in group); y2 = max(rect(p[0])[3] for p in group)
        weight = sum(max(1, len(p[1])) for p in group)
        score = sum(p[2] * max(1, len(p[1])) for p in group) / weight
        result.append(([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], sep.join(p[1] for p in group), score))
    return result

def reuse_recognizer_memory(reader):
    """
    Lets the recognizer of a RapidOCR reader keep its working memory between readings. RapidOCR turns that off, and then
    every line of a width not seen before (nearly every new line) took 2 to 5 times longer, with the same result.
    The detector is left as it is: there it would hold hundreds of MB after a large page. The recognizer is only built on
    the first reading, and RapidOCR has no setting per model, so the option is changed just while it is built.
    """
    try:
        build, options = reader._load_rec_model, reader.cfg.EngineConfig.onnxruntime
        options.enable_cpu_mem_arena
    except AttributeError:
        logger.warning("This version of RapidOCR does not allow reusing the memory: reading will be slower.")
        return

    def load():
        if reader.text_rec is not None:
            return build()
        before = options.enable_cpu_mem_arena
        options.enable_cpu_mem_arena = True
        try:
            return build()
        finally:
            options.enable_cpu_mem_arena = before

    reader._load_rec_model = load


class RapidOCREngine(StructuredOCREngine):
    """
    RapidOCR (PaddleOCR models on ONNX Runtime): Chinese (Simplified and Traditional), Korean and the Latin-script
    languages (English, Portuguese, Spanish). It runs on the CPU; the models (about 20 to 30 MB per language, detector
    included) are downloaded on the first use into `models/rapidocr` next to the program.
    """
    # The PaddleOCR models are trained on colour images and read text that grayscale would erase
    KEEP_COLOUR = True
    _full_screen = False  # what is being read is a whole screen, not a dialogue box

    def __init__(self, lang='zh-cn', latest=False):
        """`latest` reads with the multilingual PP-OCRv6 model instead of the model of the language."""
        logger.info("Loading RapidOCR...")
        from rapidocr import RapidOCR, LangRec, OCRVersion, ModelType
        # PP-OCRv5 has no Japanese mobile model
        version = OCRVersion.PPOCRV4 if rapidocr_language(lang) == "JAPAN" else OCRVersion.PPOCRV5
        try:
            self.reader = rapidocr_certificate_fallback(RapidOCR, params={
                "Rec.lang_type": getattr(LangRec, rapidocr_language(lang)),
                "Rec.ocr_version": OCRVersion.PPOCRV6 if latest else version,
                "Rec.model_type": ModelType.SMALL if latest else ModelType.MOBILE,
                # The default (enlarge until the short side has 736 px) blew small captures up several times: faint text
                # was missed and long lines came out in overlapping pieces. Now images are only shrunk, if huge
                "Det.limit_type": "max",
                "Det.limit_side_len": 1920,
                # Read together, the lines are stretched to the width of the longest one: slower, and with more errors
                "Rec.rec_batch_num": 1,
                "Global.use_cls": False,  # skip orientation classification: text on screen is upright
                "Global.model_root_dir": root_path("models", "rapidocr"),
                "Global.log_level": "warning",
            })
        except Exception as error:
            raise self._explain_download_error(error, lang)
        reuse_recognizer_memory(self.reader)
        self.lang = lang
        logger.info("RapidOCR engine loaded successfully!")

    @staticmethod
    def _explain_download_error(error, lang):
        """RapidOCR downloads its models on first use; a failed download becomes a message the user can act on."""
        chain, seen = error, set()
        while chain is not None and id(chain) not in seen:
            seen.add(id(chain))
            if type(chain).__name__ == 'DownloadFileException' or type(chain).__module__.startswith('requests'):
                return RuntimeError(
                    f"Could not download the {language(lang).prompt} reading models. Check the internet "
                    "connection and try again. If the message mentions a certificate, the Windows certificates of "
                    f"this computer may be outdated or blocked by a proxy. ({error})")
            chain = chain.__cause__ or chain.__context__
        return error

    def warm_up(self):
        # The recognizer is only built when the detector finds text, so the warm-up image has to contain some
        canvas = np.full((96, 320, 3), 255, dtype=np.uint8)
        cv2.putText(canvas, "OCR 123", (10, 66), cv2.FONT_HERSHEY_SIMPLEX, 1.8, (0, 0, 0), 4)
        try:
            rapidocr_certificate_fallback(self.reader, canvas)
        except Exception as error:
            raise self._explain_download_error(error, self.lang)

    def _read_raw(self, processed_img):
        if processed_img.ndim == 2:
            processed_img = cv2.cvtColor(processed_img, cv2.COLOR_GRAY2BGR)
        else:
            processed_img = cv2.cvtColor(processed_img, cv2.COLOR_RGB2BGR)  # the capture is RGB, RapidOCR wants BGR
        result = self.reader(processed_img)
        if result is None or result.txts is None:
            return []
        return merge_row_fragments([(np.asarray(box).tolist(), text, float(score))
                                    for box, text, score in zip(result.boxes, result.txts, result.scores)],
                                   # (on a whole screen, pieces further apart are the options of a menu)
                                   max_gap=0.8 if self._full_screen else 1.5,
                                   sep=" " if joins_with_space(self.lang) else "")

# Boxes much taller than wide are vertical text columns (tate-gaki)
VERTICAL_RATIO = 1.8

def is_vertical_box(w, h):
    return h > VERTICAL_RATIO * w

def order_dialogue_items(items, h_ref):
    """
    Natural reading order: horizontal text top to bottom and left to right;
    vertical text in columns, right to left and top to bottom within each column.
    """
    vertical = [d for d in items if d.get('vertical')]
    if vertical and len(vertical) * 2 > len(items):
        col_w = max(12.0, 0.6 * float(np.median([d['w'] for d in vertical])))
        return sorted(items, key=lambda d: (-round(((d['x1'] + d['x2']) / 2) / col_w), d['y1']))
    # Pieces whose centres are at about the same height are one row (a fixed grid could split a row in two)
    tolerance = max(6.0, 0.5 * h_ref) if h_ref > 0 else 10.0
    rows = []
    for d in sorted(items, key=lambda d: d['y1'] + d['y2']):
        centre = (d['y1'] + d['y2']) / 2
        if rows and centre - rows[-1][0] <= tolerance:
            rows[-1][1].append(d)
        else:
            rows.append((centre, [d]))
    return [d for _, row in rows for d in sorted(row, key=lambda d: d['x1'])]

SENTENCE_END = '。！？!?」』'
# Dots, ellipses and commas that stylized fonts make the OCR append to short labels
TRAILING_NOISE = '．.・…、，, 　'
# A group of short lines without sentence punctuation is a menu, not a dialogue
MENU_MAX_CHARS = 12
# A dialogue box holds a few lines at most: this many lines close together without sentence punctuation are a menu
MENU_MIN_LINES = 4
# Regions at least this large (px) are a whole screen: speaker names only exist in dialogue boxes
FULL_SCREEN_MIN_SIZE = (900, 600)

def is_full_screen(width, height):
    """True for a capture as large as a whole screen: menus and labels everywhere, not one dialogue box."""
    return width >= FULL_SCREEN_MIN_SIZE[0] and height >= FULL_SCREEN_MIN_SIZE[1]

def _continues(a, b):
    """
    True if two horizontal lines of a whole screen belong to one block: letters of about the same size and either one
    right under the other, sharing an edge or the centre, or side by side with no more than a character between them.
    """
    small, big = sorted((a['h'], b['h']))
    if big > 1.45 * small:
        return False
    gap_x = max(a['x1'], b['x1']) - min(a['x2'], b['x2'])  # negative when they overlap
    gap_y = max(a['y1'], b['y1']) - min(a['y2'], b['y2'])
    if -gap_y >= 0.6 * small:  # one row
        return gap_x <= 0.7 * small
    aligned = min(abs(a['x1'] - b['x1']), abs(a['x2'] - b['x2']), abs((a['x1'] + a['x2']) - (b['x1'] + b['x2'])) / 2)
    return gap_y <= 0.8 * small and -gap_x >= 0.5 * min(a['w'], b['w']) and aligned <= 1.5 * small

def split_options(lines, sentence_end):
    """
    Separates the options under a message ("Skip the puzzle?" / "Skip" / "Do not skip"): the short lines after the last
    one that ends a sentence. Returns (message lines, option lines).
    """
    last = max(i for i, d in enumerate(lines) if d['txt'].rstrip()[-1:] in sentence_end)
    width = max(d['w'] for d in lines)
    tail = lines[last + 1:]
    if tail and all(len(d['txt']) <= MENU_MAX_CHARS and d['w'] < 0.7 * width for d in tail):
        return lines[:last + 1], tail
    return lines, []

def group_dialogue_blocks(items, full_screen=False, sentence_end=SENTENCE_END):
    """
    Splits the text boxes into separate blocks of text: lines close to each other (same dialogue box, same
    paragraph) stay together; distant ones (buttons, labels, other boxes) become their own block.
    A cluster of short lines with no sentence punctuation (menu options) is split into one block per line; on a whole
    screen (`full_screen`) the length does not matter, since a menu there has long entries and a dialogue ends in punctuation.
    Returns a list of (items, is_menu_line).
    """
    if not items:
        return []
    font = float(np.median([min(d['w'], d['h']) for d in items]))
    max_gap = 1.2 * font

    parent = list(range(len(items)))
    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, a in enumerate(items):
        for j in range(i + 1, len(items)):
            b = items[j]
            gap_x = max(0, a['x1'] - b['x2'], b['x1'] - a['x2'])
            gap_y = max(0, a['y1'] - b['y2'], b['y1'] - a['y2'])
            if full_screen and not a.get('vertical') and not b.get('vertical'):
                together = _continues(a, b)
            else:
                together = gap_x <= max_gap and gap_y <= max_gap
            if together:
                parent[find(i)] = find(j)

    clusters = {}
    for i, it in enumerate(items):
        clusters.setdefault(find(i), []).append(it)

    blocks = []
    for cluster in clusters.values():
        key_value = (full_screen and len(cluster) >= 2 and not any(d.get('vertical') for d in cluster)
                     and any(re.search(r'[:：]', d['txt'][:-1]) for d in cluster))
        is_menu = key_value or (len(cluster) >= 2
                   and not any(d.get('vertical') for d in cluster)
                   and all((full_screen or len(cluster) >= MENU_MIN_LINES or len(d['txt']) <= MENU_MAX_CHARS)
                           and d['txt'].rstrip(''.join(c for c in TRAILING_NOISE if c not in sentence_end))[-1:] not in sentence_end
                           for d in cluster))
        if is_menu:
            blocks.extend(([d], True) for d in cluster)
        elif full_screen and not any(d.get('vertical') for d in cluster) and any(d['txt'].rstrip()[-1:] in sentence_end for d in cluster):
            message, options = split_options(order_dialogue_items(cluster, font), sentence_end)
            blocks.append((message, False))
            blocks.extend(([d], True) for d in options)
        else:
            blocks.append((cluster, False))
    return sorted(blocks, key=lambda b: (min(d['y1'] for d in b[0]), min(d['x1'] for d in b[0])))

def _is_furigana_of(small, big):
    """True if the box `small` holds the furigana (reading kana) of the text in the box `big`."""
    if small is big or small.get('is_in_name_pos') or big.get('is_in_name_pos'):
        return False
    # A box that read as nothing (punctuation over a logo or a blurred background) is not text with furigana:
    # it must not swallow the real labels next to it
    if not re.sub(r'[\s\W_]+', '', big.get('quick_txt', 'x')) or big.get('score', 1.0) < 0.1:
        return False
    # Detector boxes have a margin, so half-size kana can measure well over half of the text. A box of kana only (or
    # that could hardly be read) gets a looser size limit than one holding a real word
    furigana_like = bool(re.fullmatch(r'[぀-ヿ\s]+', small.get('quick_txt', ''))) or small.get('score', 1.0) < 0.7
    if big.get('vertical'):
        # The detector tends to break the furigana column into short (non-vertical) pieces
        if small['w'] >= (0.75 if furigana_like else 0.6) * big['w'] or small['h'] > big['h']:
            return False
        near_right = small['x1'] >= big['x2'] - 0.4 * big['w'] and small['x1'] - big['x2'] < big['w']
        overlap = min(small['y2'], big['y2']) - max(small['y1'], big['y1'])
        return near_right and overlap >= 0.5 * small['h']
    if small.get('vertical') or small['h'] >= (0.7 if furigana_like else 0.6) * big['h'] or small['w'] > big['w']:
        return False
    above = small['y2'] <= big['y1'] + 0.4 * big['h'] and big['y1'] - small['y2'] < big['h']
    inside = small['x1'] >= big['x1'] - 0.5 * big['h'] and small['x2'] <= big['x2'] + 0.5 * big['h']
    return above and inside

def drop_furigana(items):
    """
    Discards small furigana boxes (reading kana) attached to a larger text box:
    in horizontal lines they sit above it; in vertical columns, to its right. They confuse the
    OCR of the main text and would only show up as extra subtitles in the translation.
    """
    return [s for s in items if not any(_is_furigana_of(s, b) for b in items)]

def drop_enclosing_boxes(items):
    """
    Discards a detected box that wraps two or more other boxes (CRAFT sometimes draws one polygon across several
    labels of a menu): its reading is a mix of them and it would hide the real boxes inside.
    The furigana pieces of a vertical column overlap it and do not count.
    """
    def area(d):
        return max(1, d['w'] * d['h'])

    def inside(small, big):
        w = min(small['x2'], big['x2']) - max(small['x1'], big['x1'])
        h = min(small['y2'], big['y2']) - max(small['y1'], big['y1'])
        return w > 0 and h > 0 and w * h >= 0.6 * area(small)

    def encloses_several(big):
        return sum(1 for s in items if s is not big and area(s) < area(big) and inside(s, big)
                   and not (big.get('vertical') and _is_furigana_of(s, big))) >= 2

    return [b for b in items if not encloses_several(b)]

def is_vertical_text(pil_img):
    """True if the image of a text box holds vertical text: a tall box, or a squarer block of several tall columns."""
    w, h = pil_img.size
    if is_vertical_box(w, h):
        return True
    if h > 0.9 * w and w >= 40:
        columns = split_vertical_columns(pil_img)
        return len(columns) >= 2 and all(c.height > 2.0 * c.width for c in columns)
    return False

def align_rows(boxes):
    """
    Gives the pieces of one row of text ([x1, x2, y1, y2], changed in place) the same top and bottom. The detector boxes
    each piece on its own, a few pixels higher or lower, which could put the right half of a line before the left one.
    """
    rows = []
    for box in sorted((b for b in boxes if not is_vertical_box(b[1] - b[0], b[3] - b[2])), key=lambda b: b[2] + b[3]):
        centre = (box[2] + box[3]) / 2
        if rows and abs(centre - (rows[-1][0][2] + rows[-1][0][3]) / 2) < 0.5 * (box[3] - box[2]):
            rows[-1].append(box)
        else:
            rows.append([box])
    for row in rows:
        top, bottom = min(b[2] for b in row), max(b[3] for b in row)
        for box in row:
            box[2], box[3] = top, bottom

def _ink_mask(gray):
    """Pixels that stand apart from the background (works for light or dark text)."""
    dev = np.abs(gray.astype(np.int16) - int(np.median(gray))).astype(np.uint8)
    _, ink = cv2.threshold(dev, 0, 1, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return ink

def _runs(mask):
    """(start, end) of each stretch of True values."""
    edges = np.flatnonzero(np.diff(np.concatenate(([0], np.asarray(mask, np.int8), [0]))))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist()))

def _character_spans(inked, width):
    """
    (character size, [top, end] of each character) of a column, from which of its rows have ink. The size is the column
    width or, in fonts whose characters are taller than wide, the height of its tall pieces. Pieces that fit in one
    character are joined, closest first (the dot of う goes with its body, not with the character above); a stretch of
    touching characters is cut into equal parts.
    """
    runs = _runs(inked)
    heights = [end - top for top, end in runs if end - top <= 1.3 * width]
    size = max(8, int(round(max(1.05 * width, np.percentile(heights, 90) if heights else 0))))
    spans = []
    for top, end in runs:
        parts = round((end - top) / size) if end - top > 1.3 * size else 1
        edges = np.linspace(top, end, parts + 1).astype(int).tolist()
        spans.extend([a, b] for a, b in zip(edges[:-1], edges[1:]))
    while True:
        fitting = [(spans[i + 1][0] - spans[i][1], i) for i in range(len(spans) - 1)
                   if spans[i + 1][1] - spans[i][0] <= 1.15 * size]
        if not fitting:
            return size, spans
        i = min(fitting)[1]
        spans[i:i + 2] = [[spans[i][0], spans[i + 1][1]]]

def column_to_line(column):
    """
    Rebuilds one column of vertical Japanese as a horizontal line: cuts it into characters and puts them side by side,
    moving punctuation and small kana to where horizontal text has them and laying the long-vowel mark down.
    """
    rgb = np.array(column.convert('RGB'))
    ink = _ink_mask(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY))
    rows, cols = np.flatnonzero(ink.any(axis=1)), np.flatnonzero(ink.any(axis=0))
    if not len(rows) or not len(cols):
        return column.convert('RGB')
    left, right = cols[0], cols[-1] + 1
    size, spans = _character_spans(ink[:, left:right].any(axis=1), right - left)
    background = np.median(rgb.reshape(-1, 3), axis=0).astype(np.uint8)

    side = max([size] + [end - top for top, end in spans])
    cells = []
    for top, end in spans:
        part = ink[top:end, left:right]
        ys, xs = np.flatnonzero(part.any(axis=1)), np.flatnonzero(part.any(axis=0))
        if not len(ys):
            continue
        glyph = rgb[top + ys[0]:top + ys[-1] + 1, left + xs[0]:left + xs[-1] + 1]
        gh, gw = glyph.shape[:2]
        cell = np.full((side, side, 3), background, np.uint8)
        strokes = _runs(ink[top + ys[0]:top + ys[-1] + 1, left:right].any(axis=1))
        exclamation = len(strokes) == 2 and strokes[0][1] - strokes[0][0] > 2 * (strokes[1][1] - strokes[1][0])
        if gh > 2.2 * gw and gh > 0.45 * size and not exclamation:  # ー, …, — are drawn upright in a column
            glyph = np.rot90(glyph)
            gh, gw = gw, gh
        gh, gw = min(gh, side), min(gw, side)
        x, y = (side - gw) // 2, (side - gh) // 2
        if max(gh, gw) < 0.75 * size and (xs[0] + xs[-1]) / 2 > 0.54 * (right - left):
            y = side - gh - side // 10  # small kana sit low in a line; 、 and 。 also go to the left
            if max(gh, gw) < 0.45 * size:
                x = side // 10
        cell[y:y + gh, x:x + gw] = glyph[:gh, :gw]
        cells.append(cell)
    if not cells:
        return column.convert('RGB')
    line = np.concatenate(cells, axis=1)
    pad = max(4, size // 6)
    line = cv2.copyMakeBorder(line, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=[int(v) for v in background])
    return Image.fromarray(line)

_KANA = r'[ぁ-ゖァ-ヺ]'
_LONG_VOWEL_LOOKALIKES = r'一\-－—―'
# 一 read where ー was written. It is a real 一 before a kanji or a counter (あと一つ), so: after katakana, unless a kanji
# or a number follows; after hiragana, only before other kana (but つ) or at the end of a phrase
_LONG_VOWEL = re.compile(
    rf'(?<=[ァ-ヺ])[{_LONG_VOWEL_LOOKALIKES}](?![一-鿿0-9０-９A-Za-z])'
    rf'|(?<=[ぁ-ゖ])[{_LONG_VOWEL_LOOKALIKES}](?=(?!つ){_KANA}|[♪！？!?。、」』）)\s]|$)')

def fix_long_vowel(text):
    return _LONG_VOWEL.sub('ー', text)

def vertical_column_ranges(pil_img):
    """
    (left, right) of each column of a vertical text box, right to left, found from the ink gaps between them. Narrow
    columns next to a main one are treated as furigana and left out. The whole width if there is nothing to split.
    """
    gray = np.array(pil_img.convert("L"), dtype=np.uint8)
    h, w = gray.shape
    if w < 12:
        return [(0, w)]

    # Ink = pixels that stand apart from the background (works for light or dark text)
    dev = np.abs(gray.astype(np.int16) - int(np.median(gray))).astype(np.uint8)
    _, ink = cv2.threshold(dev, 0, 1, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    profile = ink.sum(axis=0) / float(h)
    has_ink = profile > 0.02

    segments = []
    start = None
    for x in range(w):
        if has_ink[x] and start is None:
            start = x
        elif not has_ink[x] and start is not None:
            segments.append([start, x])
            start = None
    if start is not None:
        segments.append([start, w])
    if len(segments) < 2:
        return [(0, w)]

    # Joins pieces separated by tiny gaps (spaces inside the same character). A narrow piece that sticks out to the
    # right of a full-width column is its furigana, however close: it stays apart and is discarded below
    widest = max(b - a for a, b in segments)
    merged = [list(segments[0])]
    for a, b in segments[1:]:
        start, end = merged[-1]
        furigana = end - start >= 0.8 * widest and b - a < 0.55 * widest and b - start > 1.2 * widest
        if a - end < 0.15 * widest and not furigana:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    if len(merged) < 2:
        return [(0, w)]

    # Discards narrow columns (furigana or noise)
    widest = max(b - a for a, b in merged)
    kept = [i for i, (a, b) in enumerate(merged) if (b - a) >= 0.55 * widest]
    if len(kept) == 1 and merged[kept[0]][1] - merged[kept[0]][0] >= w * 0.9:
        return [(0, w)]

    ranges = []
    for i in reversed(kept):  # right to left
        a, b = merged[i]
        # The margin around a column never reaches into its neighbour, discarded or not
        left = max(0, a - 4, merged[i - 1][1] if i else 0)
        right = min(w, b + 4, merged[i + 1][0] if i + 1 < len(merged) else w)
        ranges.append((left, right))
    return ranges

def split_vertical_columns(pil_img):
    """The images of the columns of a vertical text box, right to left (see `vertical_column_ranges`)."""
    return [pil_img.crop((left, 0, right, pil_img.height)) for left, right in vertical_column_ranges(pil_img)]

def _is_jp_char(c):
    return unicodedata.name(c, '').startswith(('HIRAGANA', 'KATAKANA', 'CJK'))

def _script_counts(text):
    """(Latin letters, Japanese characters) of a text, ignoring full-width forms."""
    norm = unicodedata.normalize('NFKC', text)
    latin = sum(1 for c in norm if c.isascii() and c.isalpha())
    jp = sum(1 for c in norm if _is_jp_char(c))
    return latin, jp

def pick_name_text(quick_txt, read_txt, padded_txt=None):
    """
    Chooses the speaker name reading between the quick and the final one according to the script.
    A Japanese recognizer can put a stray kana in the middle of Latin names,
    so the decision is by proportion. For Latin names, the quick one wins, with no Japanese leftovers.
    """
    easy = (padded_txt or quick_txt or '').strip()
    e_lat, e_jp = _script_counts(easy)
    m_lat, m_jp = _script_counts(read_txt)

    if e_jp == 0 and e_lat >= 3:
        return clean_character_name(easy)  # the quick reading has only Latin letters
    if m_jp >= 2 and m_jp > m_lat:
        return clean_character_name(read_txt)  # Japanese name
    if e_lat >= 2 and e_lat > e_jp:
        return clean_character_name(''.join(c for c in easy if not _is_jp_char(c)))  # Latin name
    if m_jp >= 1:
        return clean_character_name(read_txt)
    norm_m = unicodedata.normalize('NFKC', read_txt).strip()
    return clean_character_name(easy if len(easy) >= 2 else norm_m)

def strip_latin_runs(text):
    """
    Removes English leftovers inside a Japanese dialogue box (e.g. the end of an English
    subtitle that stayed glued to the same box and was read as Latin letters).
    Only acts on long runs of Latin letters; short acronyms such as HP or OK remain.
    """
    latin = 'A-Za-zＡ-Ｚａ-ｚ'
    cleaned = re.sub(f"[{latin}][{latin}．，！？’'-]{{5,}}", '', text)
    return cleaned.strip() if contains_japanese(cleaned) else text

def drop_garbage_boxes(items):
    """
    Discards a wide, unreadable box (score ~0) that is much taller than the rest: CRAFT outlines a patch of background
    or a stack of labels and the reading is a mix of the text inside it.
    """
    if len(items) < 4:
        return items
    typical = float(np.median([d['h'] for d in items]))
    return [d for d in items
            if not (d['score'] < 0.1 and d['h'] > 2.5 * typical and not is_vertical_box(d['w'], d['h']))]

# Label text ending in a half-width キー that the recognizer reads as "t-", "t－" or "は－"
_KEY_SUFFIX = re.compile(r'(?:(?<=[A-Za-zＡ-Ｚａ-ｚ])[tｔＴ＃#]|(?<=[）)])[はほt$])[-－ー]$')

def clean_menu_label(quick_txt, read_txt):
    """
    Fixes the two recurring misreadings of a menu label: the ending キー, and the key cap (ESC, TAB, F) drawn after a
    label, which is read as a few stray characters after a separator.
    """
    text = _KEY_SUFFIX.sub('キー', read_txt)
    text = re.sub(r'(?<=[ァ-ヶ])-(?=[ァ-ヶ])', 'ー', text)
    if re.search(r'[:：]\s*[^\sぁ-ヿ]{1,6}$', quick_txt):
        # The quick reading saw the colon and then only the key cap (not kana: "難易度：らくらく" is a label with its value)
        cut = re.sub(r'[：・、][^：・、]{1,5}$', '', text)
        tail = text[len(cut):]
        if cut and not re.fullmatch(r'[：・、][一-龯]', tail):  # a single kanji after the colon is a value (属性：土)
            text = cut
    return re.sub(r'[：、]\s*[「｜\[［]\S{0,2}$', '：', text)

def is_english_subtitle(quick_txt, read_txt, full_screen=False):
    """
    Identifies whether the box is a subtitle or English text that must be ignored in the JP translation.
    """
    jp_pattern = r'[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FAF]'

    # 1. The final reading has predominantly Latin letters (e.g. ｔｈｅｎｅｘｔ... in full width).
    # A Japanese recognizer reading English leaves garbage with one or another
    # Japanese letter left over, so what matters is the proportion, not the total absence of Japanese characters.
    norm_read = unicodedata.normalize('NFKC', read_txt).strip()
    latin_chars_read = sum(1 for c in norm_read if c.isascii() and c.isalpha())
    jp_chars_read = len(re.findall(jp_pattern, norm_read))
    # On a whole screen, labels that mix Latin letters with kana (ADD1(L2)キー, Skipキー) are menu text, not a subtitle:
    # an English line keeps at most one stray kana
    if latin_chars_read >= 4 and latin_chars_read > jp_chars_read and not (full_screen and jp_chars_read >= 2):
        return True

    # 2. The quick reading saw only Latin letters in the box
    latin_chars_easy = sum(1 for c in quick_txt if c.isascii() and c.isalpha())
    jp_chars_easy = len(re.findall(jp_pattern, quick_txt))
    if latin_chars_easy >= 6 and jp_chars_easy == 0:
        return True
    if latin_chars_easy >= 4 and jp_chars_easy <= 1 and not contains_japanese(read_txt):
        return True

    return False

# A digit between two kana is a kana the PaddleOCR recognizer confused with a digit (フ read as 7, ト as 卜...)
_KANA_DIGIT = re.compile(r'[぀-ヿ][0-9０-９]|[0-9０-９][぀-ヿ]')
# Confidence from which the second opinion on a menu label is trusted over the Japanese reading
SECOND_OPINION_MIN_SCORE = 0.9

_SMALL_KANA = str.maketrans('ぁぃぅぇぉっゃゅょァィゥェォッャュョ', 'あいうえおつやゆよアイウエオツヤユヨ')

def _large_kana(text):
    return text.translate(_SMALL_KANA)

def choose_menu_reading(read_txt, rapid_txt, rapid_score):
    """
    Chooses, for a label of a whole-screen menu, between the Japanese reader's text (`read_txt`) and the second opinion
    of PaddleOCR's Chinese model (`rapid_txt`). The Chinese model reads stylized UI fonts well but mistakes some kana for
    digits or symbols, so its reading is used when it is confident and has no such digit, and the first one otherwise.
    """
    rapid = (rapid_txt or '').strip()
    if not rapid or not read_txt.strip():
        return read_txt or rapid
    if _KANA_DIGIT.search(rapid) or rapid_score < SECOND_OPINION_MIN_SCORE:
        return read_txt
    # PaddleOCR's model is Chinese-first: it writes some kanji in their simplified form (变, 项), which Japanese does not use
    try:
        rapid.encode('cp932')
    except UnicodeEncodeError:
        return read_txt
    # It also drops small kana (ウィ read as ウイ): when that is the only difference, the Japanese reading is the right one
    if _large_kana(unicodedata.normalize('NFKC', read_txt)) == _large_kana(unicodedata.normalize('NFKC', rapid)):
        return read_txt
    return rapid

def _in_japanese_charset(char):
    try:
        char.encode('cp932')
        return True
    except UnicodeEncodeError:
        return False

def merge_readings(newer, japanese):
    """
    Joins two readings of one line. PP-OCRv6 (`newer`) is more accurate but Chinese first: it can lose a dakuten
    (閉しる for 閉じる) or write a kanji in its Chinese form (变 for 変). Where the Japanese model differs only in that,
    its character is kept.
    """
    def bare(text):
        return [unicodedata.normalize('NFD', c)[0] for c in text]

    out = list(newer)
    matcher = SequenceMatcher(None, bare(newer), bare(japanese), autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            out[i1:i2] = japanese[j1:j2]
        elif tag == 'replace' and i2 - i1 == j2 - j1:
            for i, j in zip(range(i1, i2), range(j1, j2)):
                if not _in_japanese_charset(newer[i]) and _in_japanese_charset(japanese[j]):
                    out[i] = japanese[j]
    return "".join(out)

def japanese_detector_scale(width, height):
    """How much a capture is resized before the detector looks for Japanese text."""
    short, long = sorted((width, height))
    if 300 <= short < 736:
        return 1.5  # small vertical columns are missed at the original size
    if 1536 < long <= 2048:
        return 1536 / long  # the menus of a 1080p screen read better a little smaller
    return 1.0

class JapaneseEngine(BaseOCREngine):
    """
    The Japanese pipeline: English subtitle filter, speaker name, furigana, vertical text, menus and grouping. The
    subclasses find the text (`_detect`, `_quick_read`) and read it (`_read_strips`).
    """
    column_margin = 4  # px added to the sides of the box of a vertical column before it is read

    def _detect(self, image_np):
        """The grayscale frame and a list of (box, quick reading, score), the box as four [x, y] points."""
        raise NotImplementedError

    def _quick_read(self, gray, region):
        """The quick reading of one region [x1, x2, y1, y2] of the grayscale frame, in the shape of `_detect`'s list."""
        raise NotImplementedError

    def _second_opinion(self, crops):
        """
        Reads the crops with RapidOCR's recognizer (no detection): a list of (text, score), or None if RapidOCR is not
        available (its models are downloaded on first use; without them the first reading stands). Its Chinese model
        reads stylized menu labels better than the Japanese readers do in many cases.
        """
        if getattr(self, '_rapid_failed', False):
            return None
        try:
            if getattr(self, '_rapid', None) is None:
                self._rapid = RapidOCREngine('zh-cn')
            outs = []
            for crop in crops:
                result = rapidocr_certificate_fallback(
                    self._rapid.reader, cv2.cvtColor(np.array(crop.convert('RGB')), cv2.COLOR_RGB2BGR),
                    use_det=False, use_cls=False, use_rec=True, return_word_box=False)
                texts = list(result.txts) if result.txts else []
                scores = list(result.scores) if result.scores else []
                outs.append((''.join(texts), min(scores) if scores else 0.0))
            return outs
        except Exception as e:
            self._rapid_failed = True
            logger.warning(f"RapidOCR second opinion not available ({e}); menus are read without it.")
            return None

    def _read_name_padded(self, gray, x1, y1, x2, y2, tight_txt):
        """
        Re-reads the name with a side margin: the detector's tight box sometimes cuts off the first
        or the last letter. Returns None if there is no better reading.
        """
        try:
            img_h, img_w = gray.shape[:2]
            pad_x = max(8, int(0.5 * (y2 - y1)))
            pad_y = 3
            region = [max(0, x1 - pad_x), min(img_w, x2 + pad_x), max(0, y1 - pad_y), min(img_h, y2 + pad_y)]
            result = self._quick_read(gray, region)
            if result:
                text = result[0][1].strip()
                if len(text) >= len(tight_txt.strip()):
                    return text
        except Exception as e:
            logger.debug(f"Name re-read with margin failed: {e}")
        return None

    def extract_text_boxes(self, image_np, offset_x=0, offset_y=0, mode=MODE_DIALOGUE):
        if image_np is None or image_np.size == 0:
            return []
            
        img_h, img_w = image_np.shape[:2]
        pil_img = Image.fromarray(image_np)
        
        gray, raw_res = self._detect(image_np)
        # Every line the detector found, read or not: a redrawn picture may ask a vision model about the unread ones
        self.last_boxes = detector_boxes(raw_res, 1.0, offset_x, offset_y) if mode == MODE_REDRAW else []
        
        if not raw_res:
            return []
            
        # Phase 1: filters the detected boxes and prepares the crops
        pending = []
        # (a picture to redraw may be large but is not read as a menu screen)
        full_screen = mode != MODE_REDRAW and is_full_screen(img_w, img_h)
        
        for item in raw_res:
            box, quick_txt, score = item[0], item[1].strip(), item[2] if len(item) > 2 else 0.95
            
            # HUD button filter
            if is_hud_element(quick_txt):
                continue
                
            x1 = max(0, int(min(pt[0] for pt in box)))
            y1 = max(0, int(min(pt[1] for pt in box)))
            x2 = min(img_w, int(max(pt[0] for pt in box)))
            y2 = min(img_h, int(max(pt[1] for pt in box)))
            
            w = max(1, x2 - x1)
            h = max(1, y2 - y1)
            
            # Discards microscopic noise
            if w < 8 or h < 8:
                continue


            # 1. Name/Title or Speaker identification (label anchored to the top-left corner)
            vertical = is_vertical_text(pil_img.crop((x1, y1, x2, y2)))
            # A page of a document has no speaker: nothing is taken for a name
            is_in_name_pos = (mode == MODE_DIALOGUE) and (not full_screen) and (not vertical) and (x1 <= 0.15 * img_w) and (y1 <= 0.30 * img_h) and (h >= 22) and ((w / max(1, h)) <= 5.0)

            
            # 2. Ultra-fast pre-filter for English subtitles BEFORE the final reading:
            if not is_in_name_pos:
                ascii_letters = sum(1 for c in quick_txt if c.isascii() and c.isalpha())
                jp_chars = len(re.findall(r'[぀-ゟ゠-ヿ一-龯]', quick_txt))
                # (a label that mixes Latin letters with kana on a whole screen gets its final reading first)
                kana_label = full_screen and ((jp_chars >= 1 and bool(re.search(r'[぀-ヿ]', quick_txt)))
                                              or bool(re.search(r'[A-Za-z]{3,}[tT]?[-ー]$', quick_txt)))
                if score >= 0.20 and not kana_label and ((ascii_letters >= 4 and jp_chars <= 1) or (ascii_letters >= 2 and jp_chars == 0)):
                    # Secondary subtitle discarded instantly, saving heavy inference!
                    continue
            
            # Slight margin to read without cutting off the edges
            margin = self.column_margin if vertical else 4
            pad_x1 = max(0, x1 - margin)
            pad_y1 = max(0, y1 - 4)
            pad_x2 = min(img_w, x2 + margin)
            pad_y2 = min(img_h, y2 + 4)
            
            pending.append({
                'crop': pil_img.crop((pad_x1, pad_y1, pad_x2, pad_y2)),
                'box': box, 'quick_txt': quick_txt, 'score': score,
                'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2, 'w': w, 'h': h,
                'is_in_name_pos': is_in_name_pos, 'vertical': vertical
            })

        # Furigana attached to the main text does not need (and must not) be read
        pending = drop_furigana(drop_enclosing_boxes(drop_garbage_boxes(pending)))

        if not pending:
            return []

        # Phase 2: reads all the crops in a batch
        t0 = time.perf_counter()
        read_texts = self._read_strips([p['crop'] for p in pending], [p['vertical'] for p in pending])
        if full_screen:
            # A whole-screen menu has stylized labels that the reader may misread: a second opinion helps
            horizontal = [i for i, p in enumerate(pending) if not p['vertical'] and not p['is_in_name_pos']]
            opinions = self._second_opinion([pending[i]['crop'] for i in horizontal]) if horizontal else None
            if opinions:
                read_texts = list(read_texts)
                for i, (rapid_txt, rapid_score) in zip(horizontal, opinions):
                    read_texts[i] = choose_menu_reading(read_texts[i], fix_long_vowel(rapid_txt), rapid_score)
        self.last_timings['ocr'] = time.perf_counter() - t0

        # Phase 3: classification into name / dialogue
        name_candidates = []
        dialogue_items = []

        for p, read_txt in zip(pending, read_texts):
            box, quick_txt, score = p['box'], p['quick_txt'], p['score']
            x1, y1, x2, y2, w, h = p['x1'], p['y1'], p['x2'], p['y2'], p['w'], p['h']
            is_in_name_pos = p['is_in_name_pos']

            if is_in_name_pos:
                # Names can be Western or Japanese
                padded_txt = self._read_name_padded(gray, x1, y1, x2, y2, quick_txt)
                final_name = pick_name_text(quick_txt, read_txt, padded_txt)

                if final_name:
                    name_box = [
                        [x1 + offset_x, y1 + offset_y],
                        [x2 + offset_x, y1 + offset_y],
                        [x2 + offset_x, y2 + offset_y],
                        [x1 + offset_x, y2 + offset_y]
                    ]
                    name_candidates.append((name_box, final_name, score, True))
                continue
                
            if full_screen:
                read_txt = clean_menu_label(quick_txt, read_txt)

            # Secondary filter in case it got past the pre-filter
            if is_english_subtitle(quick_txt, read_txt, full_screen):
                continue
                
            read_txt = strip_latin_runs(read_txt)
            # Version numbers, counters and other text that is not Japanese is not worth translating
            if not contains_japanese(read_txt):
                continue
            # The drawing of a key ([E], [Q]) reads as some kanji: a lone character has to be one in both readings
            if full_screen and len(re.sub(r'[\s\W_]+', '', read_txt)) == 1 and (
                    score < SINGLE_CHAR_MIN_SCORE or not contains_japanese(quick_txt)):
                continue
            if read_txt and read_txt not in ['...', '…', '‥']:
                dialogue_items.append({
                    'box': box,
                    'txt': read_txt,
                    'score': score,
                    'x1': x1, 'y1': y1,
                    'x2': x2, 'y2': y2,
                    'w': w, 'h': h,
                    'vertical': p['vertical']
                })
                
        if mode == MODE_REDRAW:
            return redraw_blocks(dialogue_items, offset_x, offset_y, right_to_left=True)

        results = []
        if name_candidates:
            # Selects the most confident / leftmost name
            best_name = min(name_candidates, key=lambda n: n[0][0][0])
            results.append(best_name)
            
        # Each separate block of text (dialogue box, button, label) is its own result
        for block, is_menu in group_dialogue_blocks(dialogue_items, full_screen):
            # A lone character is a menu label (炎, 氷) on a whole screen; in a dialogue box it is a stray mark
            if not full_screen and len(block) == 1 and len(re.sub(r'[\s\W_]+', '', block[0]['txt'])) < 2:
                continue
            h_ref = calculate_dominant_font_height(block)
            block = order_dialogue_items(block, h_ref)

            full_txt = " ".join([d['txt'] for d in block])
            if is_menu:
                full_txt = full_txt.rstrip(TRAILING_NOISE) or full_txt
            else:
                full_txt = clean_ocr_punctuation(full_txt)

            all_boxes = [d['box'] for d in block]
            min_x = min(min(pt[0] for pt in b) for b in all_boxes)
            min_y = min(min(pt[1] for pt in b) for b in all_boxes)
            max_x = max(max(pt[0] for pt in b) for b in all_boxes)
            max_y = max(max(pt[1] for pt in b) for b in all_boxes)

            d_box = [
                [int(min_x) + offset_x, int(min_y) + offset_y],
                [int(max_x) + offset_x, int(min_y) + offset_y],
                [int(max_x) + offset_x, int(max_y) + offset_y],
                [int(min_x) + offset_x, int(max_y) + offset_y]
            ]
            results.append((d_box, full_txt, 0.98, False))

        return results

class RapidJapaneseEngine(JapaneseEngine):
    """
    Default engine for Japanese: RapidOCR (PP-OCR on ONNX Runtime) inside the Japanese pipeline. It runs
    on the CPU. The Japanese PP-OCRv4 model makes the first pass, which the filters work on; the final
    reading is PP-OCRv6's, corrected by it (`merge_readings`). The recognizers only read horizontal lines, so a vertical
    column is first rebuilt as one (`column_to_line`).
    """
    column_margin = 0  # `_detect` already gives the columns their margin; more would bring the furigana back in

    def __init__(self):
        self.rapid = RapidOCREngine('ja')
        self.latest = RapidOCREngine('ja', latest=True)
        self.last_timings = {}

    def warm_up(self):
        self.rapid.warm_up()
        self.latest.warm_up()

    def _recognize_line(self, rgb, engine=None):
        """(text, score) of an image of one horizontal line, by the Japanese model unless another engine is given."""
        result = rapidocr_certificate_fallback(
            (engine or self.rapid).reader, cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR),
            use_det=False, use_cls=False, use_rec=True, return_word_box=False)
        if result is None or not result.txts:
            return '', 0.0
        return fix_long_vowel("".join(result.txts)), float(min(result.scores))

    def _read_labels(self, rgb):
        """([(text, x1, x2)], score) of a row: usually one label, several if the detector joined them (`split_labels`)."""
        result = rapidocr_certificate_fallback(
            self.rapid.reader, cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR),
            use_det=False, use_cls=False, use_rec=True, return_word_box=True)
        width = rgb.shape[1]
        if result is None or not result.txts:
            return [('', 0, width)], 0.0
        text, score = "".join(result.txts), float(min(result.scores))
        try:
            info = result.word_results[0]
            chars = [(c, (col + 0.5) * width / info.line_txt_len)
                     for word, cols in zip(info.words, info.word_cols) for c, col in zip(word, cols)]
        except (AttributeError, IndexError, TypeError, ZeroDivisionError):
            chars = []  # (another version of RapidOCR)
        complete = len(chars) == len(text.replace(' ', ''))
        parts = split_labels(chars, width, rgb.shape[0]) if complete else []
        if len(parts) < 2:
            parts = [(text, 0, width)]
        return [(fix_long_vowel(t), a, b) for t, a, b in parts], score

    def _recognize_best(self, rgb):
        """`_recognize_line` with both models."""
        text, score = self._recognize_line(rgb)
        newer, newer_score = self._recognize_line(rgb, self.latest)
        if not newer:
            return text, score
        return merge_readings(newer, text), newer_score

    def _read_text(self, crop, recognize=None):
        """(text, score) of one box of text, horizontal or vertical."""
        recognize = recognize or self._recognize_line
        if not is_vertical_text(crop):
            return recognize(np.array(crop.convert('RGB')))
        read = [recognize(np.array(column_to_line(column))) for column in split_vertical_columns(crop)]
        return "".join(text for text, _ in read), min((score for _, score in read), default=0.0)

    def _detect(self, image_np):
        t0 = time.perf_counter()
        img_h, img_w = image_np.shape[:2]
        scale = japanese_detector_scale(img_w, img_h)
        frame = image_np
        if scale != 1.0:
            frame = cv2.resize(image_np, None, fx=scale, fy=scale,
                               interpolation=cv2.INTER_CUBIC if scale > 1 else cv2.INTER_LINEAR)
        result = rapidocr_certificate_fallback(
            self.rapid.reader, cv2.cvtColor(frame, cv2.COLOR_RGB2BGR), use_det=True, use_cls=False, use_rec=False)
        boxes = []
        for box in ([] if result is None or result.boxes is None else result.boxes):
            points = np.asarray(box) / scale
            x1, y1 = np.maximum(points.min(axis=0), 0).astype(int)
            x2, y2 = points.max(axis=0).astype(int)
            if x2 > x1 and y2 > y1:
                boxes.append([int(x1), int(x2), int(y1), int(y2)])
        full_screen = is_full_screen(img_w, img_h)
        if not full_screen:
            align_rows(boxes)
        t1 = time.perf_counter()
        gray = cv2.cvtColor(image_np, cv2.COLOR_RGB2GRAY)
        pil_img = Image.fromarray(image_np)
        raw_res = []
        for x1, x2, y1, y2 in boxes:
            crop = pil_img.crop((x1, y1, x2, y2))
            if is_vertical_text(crop):
                # The detector's box of a column is often much wider than its text, reaching into the next column,
                # which would then pass for its furigana: the box is narrowed to the columns found in it
                ranges = vertical_column_ranges(crop)
                x1, x2 = x1 + min(left for left, _ in ranges), x1 + max(right for _, right in ranges)
            elif full_screen and x2 - x1 > 2.5 * (y2 - y1):
                parts, score = self._read_labels(np.array(crop.convert('RGB')))
                raw_res.extend(([[x1 + a, y1], [x1 + b, y1], [x1 + b, y2], [x1 + a, y2]], text, score) for text, a, b in parts)
                continue
            text, score = self._read_text(pil_img.crop((x1, y1, x2, y2)))
            raw_res.append(([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], text, score))
        self.last_timings['detect'] = t1 - t0
        self.last_timings['recognize'] = time.perf_counter() - t1
        return gray, raw_res

    def _quick_read(self, gray, region):
        x1, x2, y1, y2 = region
        text, score = self._recognize_line(cv2.cvtColor(gray[y1:y2, x1:x2], cv2.COLOR_GRAY2RGB))
        return [([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], text, score)]

    def _read_strips(self, pil_imgs, vertical=None):
        return [self._read_text(img, self._recognize_best)[0] for img in pil_imgs]

# ==========================================
# 2. TRANSLATION ENGINE AND MANAGER (FACTORY)
# ==========================================

ENGINE_SERVER = "AI server"  # what translation infos call the user's own AI server
AI_ENGINES = ("Groq", ENGINE_SERVER)


class GroqSlot:
    """
    One saved Groq key: its client and its own circuit breaker. The user's own AI server is also a slot, the only one,
    with its own `models` (None = the Groq models of the engine).
    """
    def __init__(self, client, breaker, models=None):
        self.client = client
        self.breaker = breaker
        self.models = models


class TranslationEngine:
    """
    Translation engine:
    1. Primary: Groq AI (Qwen-2.5 27B) - contextual OCR self-correction and natural language for on-screen text
    2. Secondary: classic fallback to MyMemory / Google Translate if offline or without a key
    """
    DEFAULT_GROQ_MODELS = ["qwen/qwen3.8-27b", "openai/gpt-oss-20b"]
    # A request that hangs must fail quickly so the line goes to the backup translators (the circuit breaker handles repeats)
    GROQ_TIMEOUT = 5.0
    # deep_translator sends its requests without a timeout: a backup that hangs is abandoned after this long
    FALLBACK_TIMEOUT = 6.0

    def __init__(self, source='ja', target='pt', groq_models=None):
        # List of Groq models in order of preference (e.g. ["llama-3.1-8b-instant"] for low latency)
        if isinstance(groq_models, str):
            groq_models = [groq_models]
        self.groq_models = list(groq_models) if groq_models else list(self.DEFAULT_GROQ_MODELS)
        self.source = language_code(source)
        self.target = language_code(target)
        self.glossary = Glossary(self.source, self.target)
        
        # 1. Tries to initialize the Groq clients, one per saved key (the first is used until it reaches its limit)
        self._slots = []
        self.check_translations = True  # ask again when the answer lost a number, a variable, a glossary term...
        self._server = None  # (address, model, timeout) of the user's own AI server, used instead of Groq
        self._idle_breaker = CircuitBreaker("Groq")  # what `groq_breaker` is while there is no key
        self.refresh_groq_client()

                
        # 2. Instantiates traditional fallback providers
        src_tag = language(self.source).mymemory
        tgt_tag = language(self.target).mymemory
        
        try:
            self.mymemory = MyMemoryTranslator(source=src_tag, target=tgt_tag)
        except Exception:
            self.mymemory = None
            
        try:
            self.google = GoogleTranslator(source=language(self.source).google, target=language(self.target).google)
        except Exception:
            self.google = None
        self._fallback_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fallback")
        
    # `groq_client` / `groq_breaker` are the first key's: with a single key they are the whole story, and they keep
    # the names the rest of the program (and the tests) use
    @property
    def groq_client(self):
        return self._slots[0].client if self._slots else None

    @groq_client.setter
    def groq_client(self, client):
        if client is None:
            self._slots = []
        elif self._slots:
            self._slots[0].client = client
        else:
            self._slots = [GroqSlot(client, self._idle_breaker)]

    @property
    def groq_breaker(self):
        return self._slots[0].breaker if self._slots else self._idle_breaker

    @groq_breaker.setter
    def groq_breaker(self, breaker):
        self._idle_breaker = breaker
        if self._slots:
            self._slots[0].breaker = breaker

    @property
    def ai_name(self):
        """Name of the AI in the translation infos."""
        return ENGINE_SERVER if self._server else "Groq"

    @property
    def groq_clients(self):
        """The clients of the saved Groq keys; none while the AI is the user's own server."""
        return [] if self._server else [slot.client for slot in self._slots]

    def configure_ai(self, provider="groq", url="", model="", timeout=30):
        """Chooses who translates: Groq, or the server at `url` ('server'). An incomplete server means no AI."""
        server = (url, model, timeout) if provider == "server" else None
        if server != self._server:
            self._server = server
            self.refresh_groq_client()

    def _server_slots(self):
        url, model, timeout = self._server
        if not url or not model:
            logger.warning("The AI server has no address or model: using the traditional translators.")
            return []
        client = ai_server.AIServerClient(url, secrets_store.ai_server_key(ai_server.origin(url)), timeout)
        logger.info(f"AI Translation Engine enabled (AI server, model {model})!")
        return [GroqSlot(client, CircuitBreaker(ENGINE_SERVER), models=[model])]

    def refresh_groq_client(self):
        """
        (Re)creates the AI clients: one for each saved Groq key, or the one of the user's server. Without them, only the
        classic translators are used.
        """
        if self._server:
            self._slots = slots = self._server_slots()
            if slots:
                self._idle_breaker = slots[0].breaker
            return
        keys = secrets_store.groq_keys()
        slots = []
        if keys:
            try:
                from groq import Groq
                for number, key in enumerate(keys, start=1):
                    name = "Groq" if len(keys) == 1 else f"Groq key {number}"
                    # a new key deserves a fresh start: every slot has its own circuit
                    slots.append(GroqSlot(Groq(api_key=key, timeout=self.GROQ_TIMEOUT, max_retries=0), CircuitBreaker(name)))
                logger.info(f"AI Translation Engine enabled (Groq, {len(keys)} key(s))!")
            except Exception as e:
                slots = []
                logger.warning(f"Warning while initializing Groq ({type(e).__name__}). Using traditional mode.")
        self._slots = slots  # replaced in one step: translations running in other threads keep the list they started with
        if slots:
            self._idle_breaker = slots[0].breaker

    def warm_up(self):
        """Opens the connection to the AI (DNS + TLS) without spending tokens, so the first translation comes out faster."""
        if self.groq_client:
            try:
                self.groq_client.models.list()
            except Exception as e:
                logger.debug(f"AI pre-connection failed: {e}")

    def translate(self, text, is_name=False):
        return self.translate_with_info(text, is_name)[0]

    @staticmethod
    def _is_rate_limit(error):
        return getattr(error, "status_code", None) == 429 or "rate limit" in str(error).lower()

    @staticmethod
    def _is_auth_error(error):
        """The service refuses the key itself (invalid, revoked or without access)."""
        return getattr(error, "status_code", None) in (401, 403) or "invalid api key" in str(error).lower()

    @staticmethod
    def _retry_after(error):
        """Seconds the service asked to wait (Retry-After header), or None."""
        try:
            return float(error.response.headers.get("retry-after"))
        except Exception:
            return None

    @staticmethod
    def _context_prompt(context):
        """Prompt section with the previous lines and the current speaker (empty if there is no context)."""
        if not context:
            return ""
        lines = []
        for speaker, original, translated in context.get('history', []):
            who = f"{speaker}: " if speaker else ""
            lines.append(f"- {who}{original[:120]} → {translated[:120]}")
        text = ""
        if lines:
            text += (
                "\nConversation context (previous lines, already translated):\n" + "\n".join(lines) +
                "\nThe line to translate continues this conversation. If the original omits the subject, work out who or "
                "what is being talked about from the previous lines and agree gender and number in the translation (he/she, etc.). "
                "Translate only the current line; never repeat the previous ones."
            )
        if context.get('speaker'):
            text += f"\nWho is speaking now: {context['speaker']}"
        return text

    def _fallback(self, translator, text):
        """Calls a backup translator with a time limit; None if it fails, hangs or returns an error page."""
        if isinstance(getattr(translator, '_url_params', None), dict):
            # deep_translator keeps the text of the request in the object: shared by the parallel requests of one
            # screen, a label would get the translation of another
            translator = copy.copy(translator)
            translator._url_params = dict(translator._url_params)
        try:
            res = self._fallback_pool.submit(translator.translate, text).result(timeout=self.FALLBACK_TIMEOUT)
        except FutureTimeout:
            logger.debug(f"{type(translator).__name__} took more than {self.FALLBACK_TIMEOUT:.0f} s; skipped.")
            return None
        except Exception:
            return None
        if res and not any(err in res.lower() for err in ["error 500", "server error", "please try again"]):
            return res.strip()
        return None

    def _ask_groq(self, client, system_prompt, text, max_tokens=150, strip_quotes=True, models=None):
        """
        Asks one key's client, trying the models in order. Returns (translation or None, errors, rate_limited,
        key_refused, retry_after).
        """
        errors, limited, refused, retry_after = 0, False, False, None
        for model_candidate in models or self.groq_models:
            try:
                res = client.chat.completions.create(
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": text}
                    ],
                    model=model_candidate,
                    max_tokens=max_tokens,
                    temperature=0.1,
                    # gpt-oss reasons before answering: without this, the reasoning eats the token budget and cuts the line
                    **({"reasoning_effort": "low"} if model_candidate.startswith("openai/gpt-oss") else {}),
                    **({"timeout": self.LINES_TIMEOUT} if self.spoken_lines else {}),
                )
                translated = res.choices[0].message.content.strip()
                # Removes quotes if the AI added them
                if strip_quotes and ((translated.startswith('"') and translated.endswith('"')) or (translated.startswith('\u300c') and translated.endswith('\u300d'))):
                    translated = translated[1:-1].strip()
                if translated:
                    return translated, errors, False, False, None
            except Exception as e:
                errors += 1
                limited = limited or self._is_rate_limit(e)
                refused = refused or self._is_auth_error(e)
                retry_after = retry_after or self._retry_after(e)
                logger.debug(f"{self.ai_name} ({model_candidate}) failed: {e}")
        return None, errors, limited, refused, retry_after

    def _groq_complete(self, system_prompt, text, max_tokens=150, strip_quotes=True):
        """
        Sends one request to the first key whose circuit is closed. A key that reached its limit (or is refused) rests
        and the next one answers the same request; timeouts and server errors count against the key and stop here, so
        the caller goes to the backup translators. Returns (answer or None, key number, number of keys, limited): `limited`
        is only true when no key answered because of limits.
        """
        slots = list(self._slots)
        attempted, limited = False, False
        for number, slot in enumerate(slots, start=1):
            if not slot.breaker.allow():
                continue
            attempted = True
            answer, errors, slot_limited, slot_refused, retry_after = self._ask_groq(
                slot.client, system_prompt, text, max_tokens, strip_quotes, slot.models)
            if answer:
                slot.breaker.record_success()
                return answer, number, len(slots), False
            # No model answered: errors count against this key's circuit; an empty reply still means the service is up
            if errors:
                slot.breaker.record_failure(rate_limited=slot_limited, retry_after=retry_after, immediate=slot_refused)
                limited = slot_limited
                if slot_limited or slot_refused:
                    continue  # another key may still have room
            else:
                slot.breaker.record_success()
            break  # timeouts, server errors or an empty reply: the backup translators answer, as before
        if slots and not attempted:
            limited = any(slot.breaker.rate_limited for slot in slots)  # keeps the warning while the circuits are open
        return None, 0, len(slots), limited

    # A page goes to the AI in pieces of at most this many paragraphs / characters, one request each
    PAGE_MAX_BLOCKS = 12
    PAGE_MAX_CHARS = 3200
    _NUMBER_RE = re.compile(r"(?m)^[ \t]*\[(\d+)\][ \t]*")

    # Between a spoken line and its translation, when the paragraphs are lines of speech (see `_lines_rules`)
    LINE_MARK = "|||"
    LINES_TIMEOUT = 30.0  # seconds; nobody is waiting for these on the screen
    LINES_MAX_BLOCKS = 30  # lines are short, and the free plan of Groq allows few requests a day
    spoken_lines = False  # True while the lines of an audio file are translated (OCRTranslator.translate_paragraphs)
    wait_for_limit = None  # (seconds) -> False to give up: when set, a limit is waited for before using the backup translators

    def _lines_rules(self, source_name, target_name):
        """
        Lines of speech are often pieces of a sentence. Asked for a continuous text, the AI moves words from one line to
        the next and the subtitles stop matching the voice. Copying each line before translating it keeps them together.
        """
        return (
            f"You are a professional subtitle translator ({source_name} to {target_name}). The user message is what is said in "
            f"a recording, split into numbered lines [1], [2], ... in order. It was written down by speech recognition: a word "
            f"that makes no sense is probably another one that sounds the same, so translate what was most likely said.\n"
            f"Rules:\n"
            f"1. Answer one line for each line, in this format: [number] the original line copied exactly {self.LINE_MARK} "
            f"its translation into {target_name}\n"
            f"2. Each translation says only what its own line says, even when the line is a piece of a sentence that goes on in "
            f"the next one: a piece stays a piece. Never move words to another line, and never merge, split, skip or reorder lines.\n"
            f"3. Read all the lines first: names, pronouns, tense and tone must agree from one to the next. Write natural, "
            f"concise spoken {target_name}."
            + (" In Japanese, people call the person they are talking to by name or title instead of 'you': unless it is clearly "
               "about somebody else, 先生って忘れっぽいよね is 'You're forgetful, Sensei', not 'The teacher is forgetful'. "
               "Titles such as Sensei and Senpai are kept." if self.source == "ja" else "") + "\n"
            f"4. Return EXCLUSIVELY those lines, with no comments and no quotes."
        )

    def _line_translation(self, original, answer):
        """The translation out of 'original ||| translation', or None if the line that was copied is another one."""
        copied, mark, translation = answer.partition(self.LINE_MARK)
        if not mark or not translation.strip():
            return None
        same = difflib.SequenceMatcher(None, "".join(original.split()), "".join(copied.split())).ratio() >= 0.6
        return translation.strip() if same else None

    def _page_prompt(self, history, terms):
        source_name = language(self.source).prompt
        target_name = language(self.target).prompt
        prompt = self._lines_rules(source_name, target_name) if self.spoken_lines else (
            f"You are a general translator and a high-precision localization specialist ({source_name} to {target_name}). "
            f"The user message is ONE PAGE of a document, split into numbered paragraphs [1], [2], ... in reading order "
            f"(headings, paragraphs, contents entries, captions, footnotes). The text was read by OCR or extracted from a PDF "
            f"and may contain small character errors, which you correct silently.\n"
            f"Rules:\n"
            f"1. Translate every paragraph into {target_name} as part of ONE continuous text: keep names, terms, pronouns, tense "
            f"and tone consistent from one paragraph to the next, and let a sentence that goes on in the next paragraph read "
            f"naturally.\n"
            f"2. Answer with exactly the same number of paragraphs, each starting with its number in brackets, like [1] ... "
            f"Never merge, split, skip or reorder them. A paragraph that cannot be translated (a number, a symbol) is copied as it is.\n"
            f"3. Return EXCLUSIVELY the numbered translations, with no comments and no quotes."
        )
        if history:
            prompt += "\nPrevious text of the document (already translated), only so the page continues it naturally; do not translate or repeat it:\n"
            prompt += "\n".join(f"- {original[:160]} → {translated[:160]}" for _, original, translated in history)
        if terms:
            prompt += ("\nMandatory glossary (use exactly these translations for these terms):\n"
                       + "\n".join(f"- {k} → {v}" for k, v in terms.items()))
        return prompt

    def _page_chunks(self, texts):
        """Indexes of the paragraphs, grouped so that no request is too long."""
        chunks, current, size = [], [], 0
        most = self.LINES_MAX_BLOCKS if self.spoken_lines else self.PAGE_MAX_BLOCKS
        for i, text in enumerate(texts):
            if current and (len(current) >= most or size + len(text) > self.PAGE_MAX_CHARS):
                chunks.append(current)
                current, size = [], 0
            current.append(i)
            size += len(text)
        if current:
            chunks.append(current)
        return chunks

    def _parse_numbered(self, reply, count):
        """{number: text} of a numbered reply, or None unless every number from 1 to `count` came back with some text."""
        parts = self._NUMBER_RE.split(reply)
        found = {}
        for number, body in zip(parts[1::2], parts[2::2]):
            body = body.strip()
            if body and int(number) not in found:
                found[int(number)] = body
        return found if all(n in found for n in range(1, count + 1)) else None

    def translate_blocks_with_info(self, texts, history=None, terms=None):
        """
        Translates the paragraphs of one page with numbered requests, so that the whole reads as a continuous text (the
        same names, the pronouns that agree) and the page costs a few requests instead of one per paragraph.
        Returns a list aligned with `texts`: (translation, info) or None for a paragraph the AI did not return, which the
        caller translates on its own. `history` is [(speaker, original, translation)] of the text before the page.
        """
        results = [None] * len(texts)
        if not self._slots or not texts:
            return results
        glossary = dict(terms or {})
        state = {"history": history}

        def run(indices, last=False):
            """Asks for these paragraphs. False when the AI could not be reached (limits, a failure): stop asking."""
            chunk_texts = [texts[i] for i in indices]
            if terms is None:
                for t in chunk_texts:
                    glossary.update(self.glossary.matches(t))
            t0 = time.time()
            numbered = "\n".join(f"[{n}] {t}" for n, t in enumerate(chunk_texts, start=1))
            budget = min(4096, int(sum(len(t) for t in chunk_texts) * (3.2 if self.spoken_lines else 1.6)) + 60 * len(indices) + 200)
            reply, number, keys, limited = self._groq_complete(self._page_prompt(state["history"], glossary), numbered,
                                                               budget, strip_quotes=False)
            if not reply and limited and self.wait_for_limit:
                pause = min((slot.breaker.remaining() for slot in self._slots), default=0.0) + 0.5
                logger.info(f"Limit reached: waiting {pause:.0f} s to go on with the AI.")
                if self.wait_for_limit(pause):
                    return run(indices, last)
            if not reply:
                logger.warning(f"The AI did not answer the request for {len(indices)} paragraphs"
                               f"{' (limit reached)' if limited else ''}: they are translated one by one.")
                return False
            found = self._parse_numbered(reply, len(chunk_texts))
            if found is None:
                # The numbering was not kept (two paragraphs merged, one skipped): a merged reply would put a wrong
                # translation on a paragraph. Asking for each half separately usually gets it right; a piece that
                # still fails is left to the caller, which translates it paragraph by paragraph
                parts = self._NUMBER_RE.split(reply)
                logger.warning(f"The AI did not keep the numbering of {len(indices)} paragraphs "
                               f"(it returned {len(parts[1::2])} numbered ones)"
                               f"{'; asking for each half separately' if len(indices) > 2 else ''}.")
                if len(indices) > 2:
                    middle = len(indices) // 2
                    return all(run(part, last) is not False for part in (indices[:middle], indices[middle:]))
                return True
            if self.spoken_lines:
                found = {n: self._line_translation(texts[i], found[n]) for n, i in enumerate(indices, start=1)}
            ms = (time.time() - t0) * 1000 / max(1, len(indices))
            for n, i in enumerate(indices, start=1):
                if found[n] is None:
                    continue  # out of step: the caller asks for this line on its own
                own_terms = {k: v for k, v in glossary.items() if k in texts[i]}
                if not last and self._problems(texts[i], found[n], own_terms):
                    continue  # it lost something: the caller asks for this paragraph on its own
                results[i] = (found[n], {'engine': self.ai_name, 'ms': ms, 'limited': False, 'key': number, 'keys': keys})
            # the next piece of the page continues from this one
            state["history"] = (list(state["history"] or []) + [("", texts[i], found[n]) for n, i in enumerate(indices, start=1) if found[n]])[-3:]
            return True

        for chunk in self._page_chunks(texts):
            if run(chunk) is False:
                break  # limits or a failure: the rest of the page is left to the caller
        else:
            missing = [i for i, result in enumerate(results) if result is None]
            if self.spoken_lines and len(missing) > 1:  # once more together: one by one they would be a request each
                run(missing[:self.LINES_MAX_BLOCKS], last=True)
        return results

    def _problems(self, original, translation, terms):
        """What the translation lost, for the AI to correct ([] with the check turned off)."""
        if not self.check_translations:
            return []
        return [detail for _, detail in find_problems(original, translation, self.source, self.target, terms)]

    def _ask_checked(self, system_prompt, text, budget, terms):
        """
        A translation from the AI, checked: one that lost something is asked for once more, saying what was wrong, and
        the better of the two is kept. Returns (translation or None, key, keys, limited, remaining problems).
        """
        first = self._groq_complete(system_prompt, text, budget)
        problems = self._problems(text, first[0], terms) if first[0] else []
        if not problems:
            return (*first, [])
        logger.info(f"Translation asked again: {'; '.join(problems)}")
        retry_prompt = (system_prompt + f"\nA previous attempt answered:\n{first[0]}\nIt has these mistakes, which your "
                        "answer must correct:\n" + "\n".join(f"- {p}" for p in problems))
        second = self._groq_complete(retry_prompt, text, budget)
        if second[0]:
            left = self._problems(text, second[0], terms)
            if len(left) < len(problems):
                return (*second, left)
        return (*first, problems)

    def translate_with_info(self, text, is_name=False, context=None, terms=None):
        """
        Translates and reports who answered: (text, {'engine': 'Groq'|'AI server'|'MyMemory'|'Google'|'failed',
        'ms': latency, 'limited': True if the AI refused because of a request rate limit}). A translation that still looks
        wrong after asking twice also has 'problems', the list of what it lost: it is shown but not saved.
        `context` ({'history': [(speaker, original, translation)], 'speaker': name}) only applies to the AI and to dialogue lines.
        `terms` are the glossary matches, when the caller already has them.
        """
        t0 = time.time()
        limited = False

        def info(engine, **extra):
            return {'engine': engine, 'ms': (time.time() - t0) * 1000, 'limited': limited, **extra}

        text = text.strip()
        if not text:
            return "", info('cache')

        # Fixed glossary terms that appear in this text
        if terms is None:
            terms = self.glossary.matches(text, name=is_name)
            
        # Attempt 1: Translation with Contextual AI (Groq): the first key whose circuit is closed; a key that reached its
        # limit (or is refused) rests and the next one answers the same line
        if self._slots:
            source_name = language(self.source).prompt
            target_name = language(self.target).prompt
            
            if is_name:
                system_prompt = (
                    f"You are a general translator and a high-precision localization specialist ({source_name} to {target_name}). "
                    f"You can translate any kind of content shown on screen (software interfaces, documents, visual media and video games).\n"
                    f"The provided text is the name of a person, interlocutor, author or character captured via real-time screen OCR, and may contain small character distortions caused by stylized fonts or visual compression.\n"
                    f"Rules:\n"
                    f"1. If it is a proper name of a person or character (real or fictional), deduce the established spelling and keep it without translating it literally (e.g. Cloud, Arthur, Tanaka, etc.).\n"
                    f"2. If it is a job title, profession, title or role description (e.g. 'Guard', 'Blacksmith', 'Director', 'Elder'), translate it naturally into {target_name}.\n"
                    f"3. Return EXCLUSIVELY the final name, with no quotes and no additional explanations."
                )
            else:
                system_prompt = (
                    f"You are a general translator and a high-precision localization specialist ({source_name} to {target_name}). "
                    f"You can translate any content shown on screen in real time, including interfaces, systems, documents, subtitles, videos and video games.\n"
                    f"The provided text was captured by real-time screen OCR. Because of stylized fonts, visual effects or background elements, the OCR may contain small visual character swaps or imperfect punctuation.\n"
                    f"Guidelines:\n"
                    f"1. Identify the intended text or line in the overall context of the screen, interface or narrative (including game dialogue when applicable), silently correcting any character swaps or noise caused by the OCR.\n"
                    f"2. Produce a fluent, precise and natural translation into {target_name}, faithfully preserving the tone, meaning and style of the original text.\n"
                    f"3. Return EXCLUSIVELY the direct final translation, with no quotes, no explanatory notes and no additional comments."
                )

                
            if not is_name:
                system_prompt += self._context_prompt(context)

            if terms:
                system_prompt += (
                    "\nMandatory glossary (use exactly these translations for these terms):\n"
                    + "\n".join(f"- {k} → {v}" for k, v in terms.items())
                )

            # A line of dialogue is short; a whole paragraph of a document needs room, or it comes back cut
            budget = min(4096, max(150, int(len(text) * 1.6) + 100))
            translated, number, keys, limited, problems = self._ask_checked(system_prompt, text, budget, terms)
            if translated:
                return translated, info(self.ai_name, key=number, keys=keys, **({'problems': problems} if problems else {}))

        # Classic translators do not accept instructions: applies the glossary by swapping the terms in the text
        fallback_text = text
        for k, v in terms.items():
            fallback_text = fallback_text.replace(k, v)

        # Attempt 2: Fallback to MyMemory; attempt 3: to Google
        for engine, translator in (('MyMemory', self.mymemory), ('Google', self.google)):
            res = self._fallback(translator, fallback_text) if translator else None
            if res:
                problems = self._problems(text, res, terms)
                return res, info(engine, **({'problems': problems} if problems else {}))

        return FAILED, info('failed')

class OCRTranslator:
    """
    System facade / manager:
    Creates the ideal engine and handles the cache and the translation.
    - source_lang == 'ja': Uses RapidJapaneseEngine
    - the other languages: Uses RapidOCREngine
    """
    def __init__(self, source_lang='ja', target_lang='en', groq_models=None, context_lines=3, settings=None):
        if not rapidocr_language(source_lang):
            raise ValueError(f"No OCR model for the source language {source_lang!r}")
        logger.info("Initializing Translator...")

        self.source_lang = source_lang
        self.target_lang = target_lang
        self.engine = RapidJapaneseEngine() if source_lang == 'ja' else RapidOCREngine(lang=source_lang)

        self.translator = TranslationEngine(source=source_lang, target=target_lang, groq_models=groq_models)
        
        self.translation_cache = {}
        self.name_memory = NameMemory()
        self.disk_cache = PersistentTranslationCache()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="translate")
        # Background translation jobs; separate from the request pool, so a job never waits for a slot it holds
        self._jobs = ThreadPoolExecutor(max_workers=2, thread_name_prefix="translate-job")
        # Guards the region state and the context shared with those jobs
        self._lock = threading.Lock()
        # Scene stability state per capture region (None = single region)
        self._region_state = {}
        self._in_flight = {}  # cache key -> Future of the request being answered
        # Previous lines already translated, per region, sent to the AI as context (0 disables)
        self.context_lines = max(0, int(context_lines))
        self._context = {}
        self.last_translation_info = None
        self.text_rules = TextRules()  # cleaning rules of the profile, applied to the text read
        self.reuse_similar_lines = True
        if settings:
            self.apply_settings(settings)  # before the warm-up, which connects to the AI that was chosen

        self.warm_up()
        
        logger.info(f"Translator ready to use! (Target: {target_lang.upper()})")


    def apply_settings(self, config):
        """Applies the preferences (config.json) that can change without loading the engine again."""
        self.text_rules = TextRules(config.get("text_rules"))
        self.reuse_similar_lines = bool(config.get("reuse_similar_lines", True))
        self.translator.check_translations = bool(config.get("check_translations", True))
        self.translator.configure_ai(config.get("ai_provider", "groq"), config.get("ai_server_url", ""),
                                     config.get("ai_server_model", ""), config.get("ai_server_timeout", 30))

    def correct_translation(self, original, translated):
        """
        Saves the user's own translation of a text, used from now on whenever it appears, and puts it in what the regions
        show. An empty translation removes the correction. Returns True if it was saved.
        """
        original, translated = original.strip(), translated.strip()
        if not self.disk_cache.correct(self.source_lang, self.target_lang, original, translated):
            return False
        if translated:
            with self._lock:
                for st in self._region_state.values():
                    for block in st['blocks']:
                        if block['entry'] is not None and block['entry']['original'] == original:
                            block['entry']['translation'] = translated
                    st['results'] = [{**r, 'translation': translated} if r['original'] == original else r
                                     for r in st['results']]
        return True

    def set_glossary_file(self, filename=None):
        """Uses a dedicated glossary (file at the project root) or goes back to the default glossary.json."""
        from core.glossary import GLOSSARY_FILE
        path = GLOSSARY_FILE
        if filename:
            path = os.path.join(os.path.dirname(GLOSSARY_FILE), os.path.basename(filename))
        self.translator.glossary = Glossary(self.translator.source, self.translator.target, path)

    def warm_up(self):
        """Warms up OCR and the API connection in parallel; failures here never prevent use."""
        t0 = time.time()
        net = self._pool.submit(self.translator.warm_up)
        try:
            self.engine.warm_up()
        except Exception as e:
            logger.warning(f"OCR warm-up failed ({e}); the first read will be slower.")
        net.result()
        logger.info(f"Warm-up finished in {time.time() - t0:.1f}s")

    # Short lines ("はい", "そう") depend on context: their cache takes the previous lines into account
    SHORT_LINE_CHARS = 8

    def _build_context(self, region_key, current_text, speaker, drop_continuation=True):
        """
        Previous lines of the region to give the AI context. By default without the continuation of the current line
        (the typewriter effect); a document has no such effect and keeps every previous paragraph.
        """
        if self.context_lines <= 0:
            return None
        history = [h for h in self._context.get(region_key, ())
                   if not drop_continuation or compute_text_similarity(h[1], current_text) < 0.7][-self.context_lines:]
        if not history and not speaker:
            return None
        return {'history': history, 'speaker': speaker}

    def _remember_line(self, region_key, speaker, original, translated):
        """Stores the translated line; the continuation of the same line (typewriter effect) replaces the previous one."""
        if self.context_lines <= 0 or not original or not translated or is_placeholder(translated):
            return
        lines = self._context.setdefault(region_key, deque(maxlen=self.context_lines + 2))
        entry = (speaker, original, translated)
        if lines and compute_text_similarity(lines[-1][1], original) >= 0.7:
            lines[-1] = entry
        else:
            lines.append(entry)

    @staticmethod
    def _context_tag(context):
        if not context or not context['history']:
            return ""
        raw = "|".join(h[1] for h in context['history'])
        return "@" + hashlib.blake2b(raw.encode("utf-8"), digest_size=4).hexdigest()

    def _summarize_translation(self, outcomes):
        """Summarizes the cycle's translations: the engine that answered, the highest latency and whether it fell back to the backup."""
        if not outcomes:
            return {'engine': 'cache', 'ms': 0.0, 'fallback': False, 'limited': False}
        infos = [info for _, info in outcomes]
        engines = {i['engine'] for i in infos}
        # When mixed, shows the worst case (which signals a problem with the AI)
        engine = next((e for e in ('failed', 'Google', 'MyMemory', *AI_ENGINES) if e in engines), 'cache')
        return {
            'engine': engine,
            'ms': max(i['ms'] for i in infos),
            'fallback': self.translator.groq_client is not None and engine not in AI_ENGINES,
            'ai': getattr(self.translator, 'ai_name', 'Groq'),
            'limited': any(i['limited'] for i in infos),
            'key': max((i.get('key', 1) for i in infos), default=1),
            'keys': max((i.get('keys', 1) for i in infos), default=1),
        }

    @staticmethod
    def _match_blocks(boxes, previous):
        """For each block read now, the one of the previous reading that it is (see `is_same_reading`), or None."""
        def distance(a, b):
            return abs(a[0] + a[2] - b[0] - b[2]) + abs(a[1] + a[3] - b[1] - b[3])

        def touch(a, b):
            return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])

        free = [(old, box_rect(old['box'])) for old in previous]
        known = []
        for item in boxes:
            rect, is_name = box_rect(item[0]), len(item) > 3 and bool(item[3])
            same = [pair for pair in free if pair[0]['is_name'] == is_name and (
                pair[0]['text'] == item[1] or (touch(rect, pair[1]) and is_same_reading(item[1], pair[0]['text'])))]
            best = min(same, key=lambda pair: distance(rect, pair[1]), default=None)
            if best is not None:
                free.remove(best)
            known.append(best[0] if best is not None else None)
        return known

    @staticmethod
    def _move_blocks(st, boxes, known):
        """The same texts as before, perhaps somewhere else (a scrolled list, a window that moved): updates their boxes."""
        moved = False
        for item, old in zip(boxes, known):
            if max(abs(a - b) for a, b in zip(box_rect(item[0]), box_rect(old['box']))) <= 4:
                continue  # the detector wavers a few pixels: the cards must not shake
            old['box'], moved = item[0], True
            if old['entry'] is not None:
                old['entry']['box'] = item[0]
        entries = [b['entry'] for b in st['blocks'] if b['entry'] is not None]
        if moved and len(entries) == len(st['results']):
            st['results'] = [{**result, 'box': e['box']} for result, e in zip(st['results'], entries)]

    def screen_text(self, region_key=None):
        """The text last read in a region."""
        return self._region_state.get(region_key, {}).get('raw', "")

    def _new_generation(self, st, results=None, translating=False):
        """Marks a new reading of the region: translations still running for an older reading are dropped when they arrive."""
        with self._lock:
            st['gen'] += 1
            st['translating'] = translating
            if results is not None:
                st['results'] = results
            return st['gen']

    def read_speaker(self, image):
        """The name in a region that only shows who is speaking, or '' when it is empty."""
        # The dialogue reading keeps names in Latin letters, which the Japanese reader drops elsewhere as a subtitle
        boxes = self.engine.extract_text_boxes(image)
        names = [item for item in boxes if len(item) > 3 and item[3]]
        if not names:
            names = boxes or self.engine.extract_text_boxes(image, mode=MODE_DOCUMENT)
        if not names:
            return ''
        name = clean_character_name(max(names, key=lambda item: item[2])[1].strip()[:60])
        if not name:
            return ''
        self.name_memory.seed(self.translator.glossary.latin_terms())
        return self.name_memory.canonical(name)

    def process_image(self, image_data, offset_x=0, offset_y=0, on_intermediate=None, force_reload=False,
                      should_abort_translation=None, region_key=None, on_translated=None, scene_lock=True,
                      mode=MODE_DIALOGUE, prefetched_boxes=None, speaker_hint=''):
        """
        Reads the image and translates what is new. `speaker_hint` is the name read in another region (`read_speaker`). `scene_lock=False` (file batches) disables the reuse of the previous
        results for a similar text: two screenshots with almost the same line must each get their own boxes. Returns the results, [] when there is no text, or None when there is
        nothing final yet: the translation was deferred (text still being typed) or, given `on_translated`, it runs in the
        background and arrives as on_translated(results, info), so the caller can go on reading the screen meanwhile.
        """
        st = self._region_state.setdefault(region_key, {'raw': "", 'results': [], 'gen': 0, 'translating': False, 'blocks': []})
        self.last_translation_info = None

        if isinstance(image_data, str):
            if not os.path.exists(image_data):
                return []
            image_data = cv2.imread(image_data)
            if image_data is None:
                return []
            image_data = cv2.cvtColor(image_data, cv2.COLOR_BGR2RGB)

        if force_reload:
            st['raw'] = ""
            self._new_generation(st, [])
            self.translation_cache.clear()

        start_time = time.time()

        # `mode` is only passed when it is not the default, so an engine that does not know modes keeps working
        if prefetched_boxes is not None:  # text that is already known (the text layer of a PDF): no OCR
            boxes = prefetched_boxes
        elif mode == MODE_DIALOGUE:
            boxes = self.engine.extract_text_boxes(image_data, offset_x=offset_x, offset_y=offset_y)
        else:
            boxes = self.engine.extract_text_boxes(image_data, offset_x=offset_x, offset_y=offset_y, mode=mode)
        t_engine = time.time() - start_time

        if not boxes:
            st['raw'], st['blocks'] = "", []
            self._new_generation(st, [])
            return []

        # Scene Stability Lock (anti-jitter), block by block: one that reads as it did keeps its text and translation.
        # (Comparing the whole screen at once ignored a line that changed while the rest stayed the same.)
        known = [None] * len(boxes)
        same_speaker = st.get('speaker_hint', '') == speaker_hint
        if scene_lock and not force_reload:
            known = self._match_blocks(boxes, st['blocks'])
            boxes = [(item[0], old['text'], *item[2:]) if old else item for item, old in zip(boxes, known)]
            if same_speaker and st['raw'] and st['results'] and all(known) and len(boxes) == len(st['blocks']):
                with self._lock:
                    self._move_blocks(st, boxes, known)
                    # Same text whose translation is still on its way: it arrives through on_translated
                    return None if st['translating'] else st['results']

        st['raw'] = " | ".join([item[1] for item in boxes])
        st['speaker_hint'] = speaker_hint
        st['blocks'] = blocks = [{'text': item[1], 'box': item[0], 'is_name': len(item) > 3 and bool(item[3]), 'entry': None}
                                 for item in boxes]
        self._new_generation(st)

        # 1. Filters valid items
        valid_items = []
        for item, block, old in zip(boxes, blocks, known):
            box, txt, score = item[0], item[1], item[2]
            is_name = item[3] if len(item) > 3 else False

            cleaned_txt = self.text_rules.apply(txt.strip())
            if is_name:
                if len(cleaned_txt) < 2 and not is_single_word_char(cleaned_txt, self.source_lang):
                    continue
                # Fixes reading variations of the same name
                self.name_memory.seed(self.translator.glossary.latin_terms())
                cleaned_txt = self.name_memory.canonical(cleaned_txt)
            else:
                if not is_meaningful_text(cleaned_txt, source_lang=self.source_lang):
                    continue
            layout = item[4] if len(item) > 4 else None
            valid_items.append((box, cleaned_txt, score, is_name, layout, block, old['entry'] if old else None))

        if not valid_items:
            self._new_generation(st, [])  # the previous line is gone: the scene lock must not bring it back
            return []

        t_translate_start = time.time()

        dialogue_text = " ".join(txt for _, txt, _, is_name, *_ in valid_items if not is_name)
        speaker = speaker_hint or next((txt for _, txt, _, is_name, *_ in valid_items if is_name), "")
        # A document has no speakers, but the end of the previous page is context for the next one
        with self._lock:
            context = self._build_context(region_key, dialogue_text, speaker, drop_continuation=(mode == MODE_DIALOGUE))
        if speaker_hint and context is None:
            context = {'history': [], 'speaker': speaker_hint}
        context_tag = self._context_tag(context)
        # The same line said by someone else can need another translation (he / she). Only with a region for the name, so
        # the translations already saved keep their keys
        speaker_tag = ""
        if speaker_hint:
            speaker_tag = "~" + hashlib.blake2b(speaker_hint.encode("utf-8"), digest_size=4).hexdigest()

        # 2. Resolves what is already cached (memory and disk); force_reload ignores both to retranslate
        lang_pair = (self.source_lang, self.target_lang)
        entries = []
        for box, cleaned_txt, score, is_name, layout, block, old_entry in valid_items:
            # The set of glossary terms goes into the key: editing the glossary invalidates the cache
            terms = self.translator.glossary.matches(cleaned_txt, name=is_name)
            fingerprint = Glossary.fingerprint(terms)
            kind = ('N' if is_name else 'D') + (f"+{fingerprint}" if fingerprint else "")
            if not is_name and len(cleaned_txt) < self.SHORT_LINE_CHARS:
                kind += context_tag
            if not is_name:
                kind += speaker_tag
            cache_key = f"{kind}:{cleaned_txt}"
            # What the user corrected comes before everything, even when a new translation is asked for
            correction = self.disk_cache.correction(*lang_pair, cleaned_txt)
            translation = correction
            if same_speaker and old_entry is not None and old_entry['original'] == cleaned_txt and old_entry['terms'] == terms:
                # Still on the screen: the lines around it changed, not its translation (nor the request on its way)
                kind, cache_key = old_entry['kind'], old_entry['cache_key']
                if translation is None and old_entry['translation'] and not is_placeholder(old_entry['translation']):
                    translation = old_entry['translation']
            if translation is None:
                translation = self.translation_cache.get(cache_key)
            if translation is None and not force_reload:
                translation = self.disk_cache.get(*lang_pair, kind, cleaned_txt)
                if translation is None and self.reuse_similar_lines:
                    translation = self.disk_cache.get_similar(*lang_pair, kind, cleaned_txt)
                if translation is not None:
                    self.translation_cache[cache_key] = translation
            entries.append({
                'original': cleaned_txt,
                'translation': translation,
                'box': box,
                'confidence': score,
                'is_name': is_name,
                'cache_key': cache_key,
                'kind': kind,
                'terms': terms,
            })
            if layout:
                entries[-1]['layout'] = layout
            block['entry'] = entries[-1]

        pending = [e for e in entries if e['translation'] is None]

        # 3. Immediate visual feedback: texts not yet translated show up as '[Translating with AI...]'
        preliminary = [
            {k: e[k] for k in ('original', 'box', 'confidence', 'is_name')}
            | {'translation': e['translation'] if e['translation'] is not None else LOADING}
            for e in entries
        ]
        if on_intermediate and pending:
            try:
                on_intermediate(preliminary)
            except Exception:
                pass

        # If the screen changed during OCR (text still being typed), does not spend a translation on
        # incomplete text: returns None and lets the next cycle read the final version
        if pending and should_abort_translation and should_abort_translation():
            st['raw'] = ""
            logger.info("Text still being typed: translation deferred.")
            return None

        engine_detail = " ".join(
            f"{k}={v * 1000:.0f}ms" if isinstance(v, float) else f"{k}={v}"
            for k, v in getattr(self.engine, 'last_timings', {}).items()
        )
        timing = (start_time, t_engine, t_translate_start, engine_detail)

        # 4. Translates in the background: the caller goes back to reading the screen while the API answers.
        # Until then the region keeps the preliminary results, so the same text is not sent again
        if pending and on_translated is not None:
            gen = self._new_generation(st, preliminary, translating=True)
            self._jobs.submit(self._translate_in_background, st, gen, region_key, speaker, context, entries, pending,
                              timing, on_translated)
            return None

        outcomes = self._translate_entries(pending, context, document=(mode != MODE_DIALOGUE))
        self.last_translation_info = self._store_translations(pending, outcomes)
        final_results = self._final_results(entries)
        with self._lock:
            st['results'] = final_results
            if mode != MODE_DIALOGUE:
                self._remember_document(region_key, entries)
            else:
                self._remember_entries(region_key, speaker, entries)
        self._log_cycle(timing, len(final_results))
        return final_results

    def process_text_blocks(self, blocks, page_width, region_key=None):
        """
        Translates text that is already known, with no OCR: `blocks` is [(box, text)], one entry per line of text with
        its box in page pixels (the text layer of a PDF page). The lines are grouped into paragraphs like a read page.
        """
        items = []
        for box, text in blocks:
            text = (text or "").strip()
            if not text:
                continue
            xs, ys = [p[0] for p in box], [p[1] for p in box]
            x1, y1, x2, y2 = int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))
            items.append({'box': box, 'txt': text, 'score': 1.0, 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2,
                          'w': max(1, x2 - x1), 'h': max(1, y2 - y1)})
        if not items:
            return []
        boxes = document_blocks(items, calculate_dominant_font_height(items), page_width, 1.0, 0, 0,
                                sep=" " if joins_with_space(self.source_lang) else "")
        return self.process_image(None, region_key=region_key, scene_lock=False, mode=MODE_DOCUMENT, prefetched_boxes=boxes)

    def translate_paragraphs(self, texts, region_key=None, spoken=False, wait=None):
        """
        Translates whole paragraphs of a document, with no OCR and no regrouping. Returns a list aligned with `texts`:
        the translation, or None for one with nothing to translate (a number, text that is not in the source language).
        `spoken`: they are the lines of a recording, whose translations must not run into each other.
        `wait(seconds)`: waits for the limit of the AI to reset, or returns False to use the backup translators at once.
        """
        out = [None] * len(texts)
        boxes = [([[i, 0], [i + 1, 0], [i + 1, 1], [i, 1]], text, 1.0, False) for i, text in enumerate(texts)
                 if any(c.isalpha() for c in text)]
        if not boxes:
            return out
        self.translator.spoken_lines, self.translator.wait_for_limit = spoken, wait
        try:
            results = self.process_image(None, region_key=region_key, scene_lock=False, mode=MODE_DOCUMENT,
                                         prefetched_boxes=boxes) or []
        finally:
            self.translator.spoken_lines, self.translator.wait_for_limit = False, None
        for result in results:
            out[result['box'][0][0]] = result['translation']
        return out

    def _translate_entries(self, pending, context, document=False):
        """
        Translates the missing entries. A page of a document goes to the AI as one numbered request (so it reads as one
        text); whatever that does not give back, and everything else, goes in simultaneous requests: the name and the line.
        """
        def translate(e):
            # A line still being translated for the previous reading of the screen is waited for, not asked again
            with self._lock:
                running = self._in_flight.get(e['cache_key'])
                if running is None:
                    mine = self._in_flight[e['cache_key']] = Future()
            if running is not None:
                return running.result()
            try:
                outcome = self.translator.translate_with_info(e['original'], e['is_name'],
                                                              None if e['is_name'] else context, e['terms'])
                mine.set_result(outcome)
                return outcome
            except BaseException as error:
                mine.set_exception(error)
                raise
            finally:
                with self._lock:
                    self._in_flight.pop(e['cache_key'], None)
        outcomes = [None] * len(pending)
        if document and len(pending) > 1 and getattr(self.translator, 'groq_client', None) is not None:
            terms = {}
            for e in pending:
                terms.update(e['terms'])
            outcomes = list(self.translator.translate_blocks_with_info(
                [e['original'] for e in pending], context['history'] if context else None, terms))
        todo = [i for i, outcome in enumerate(outcomes) if outcome is None]
        if len(todo) > 1:
            futures = {i: self._pool.submit(translate, pending[i]) for i in todo}
            for i, future in futures.items():
                outcomes[i] = future.result()
        else:
            for i in todo:
                outcomes[i] = translate(pending[i])
        return outcomes

    def _store_translations(self, pending, outcomes):
        """
        Fills the entries with their translations, caches the good ones and returns the cycle's summary. One that failed
        the check is only kept for this session, so it is not asked for at every reading and gets another chance later.
        """
        lang_pair = (self.source_lang, self.target_lang)
        for e, (translation, info) in zip(pending, outcomes):
            e['translation'] = translation
            if translation and not is_placeholder(translation):
                self.translation_cache[e['cache_key']] = translation
                if not info.get('problems'):
                    self.disk_cache.put(*lang_pair, e['kind'], e['original'], translation)
        return self._summarize_translation(outcomes)

    @staticmethod
    def _final_results(entries):
        return [{k: e[k] for k in ('original', 'translation', 'box', 'confidence', 'is_name', 'layout') if k in e}
                for e in entries]

    def _remember_document(self, region_key, entries):
        """The last paragraphs of a page, translated: the context the next page starts from."""
        if self.context_lines <= 0:
            return
        lines = self._context.setdefault(region_key, deque(maxlen=self.context_lines + 2))
        for e in [e for e in entries if not e['is_name']][-self.context_lines:]:
            if e['original'] and e['translation'] and not is_placeholder(e['translation']):
                lines.append(("", e['original'], e['translation']))

    def reset_batch_context(self, region_key):
        """Before a batch is retried: its pages are gone through again from the first one."""
        with self._lock:
            self._context.pop(region_key, None)

    def remember_batch_page(self, region_key, results, mode):
        """The context a page already translated leaves to the next one, without translating it again."""
        if not results:
            return
        entries = [{'is_name': False, **r} for r in results]
        with self._lock:
            if mode != MODE_DIALOGUE:
                self._remember_document(region_key, entries)
            else:
                speaker = next((e['original'] for e in entries if e['is_name']), '')
                self._remember_entries(region_key, speaker, entries)

    def _remember_entries(self, region_key, speaker, entries):
        self._remember_line(
            region_key, speaker,
            " ".join(e['original'] for e in entries if not e['is_name']),
            " ".join(e['translation'] for e in entries if not e['is_name'] and e['translation']),
        )

    def _translate_in_background(self, st, gen, region_key, speaker, context, entries, pending, timing, on_translated):
        try:
            outcomes = self._translate_entries(pending, context)
            info = self._store_translations(pending, outcomes)
            final_results = self._final_results(entries)
            with self._lock:
                if st['gen'] != gen:
                    logger.info("The text changed before the translation arrived: result discarded (kept in the cache).")
                    return
                st['results'] = final_results
                st['translating'] = False
                self._remember_entries(region_key, speaker, entries)
                # Delivered under the lock: a newer reading of the region cannot reach the screen before this one
                on_translated(final_results, info)
            self._log_cycle(timing, len(final_results))
        except Exception as e:
            logger.error(f"Background translation failed: {e}", exc_info=True)
            with self._lock:
                if st['gen'] == gen:
                    st['translating'] = False
                    st['raw'] = ""  # the next reading of this text tries again

    @staticmethod
    def _log_cycle(timing, count):
        start_time, t_engine, t_translate_start, engine_detail = timing
        logger.info(
            f"Cycle finished in {time.time() - start_time:.2f}s ({count} items) | "
            f"engine={t_engine * 1000:.0f}ms {engine_detail} | translation={(time.time() - t_translate_start) * 1000:.0f}ms"
        )
