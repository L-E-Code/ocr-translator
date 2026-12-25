"""
Grouping of the lines of a picture to be redrawn: every label, banner or balloon is its own block, and each block keeps
the boxes of its lines so that the renderer can erase exactly the letters it replaces.
"""
import re

SIZE_RATIO = 1.45  # lines of one block have letters of about the same size
_STROKES = re.compile(r'[一ー\-－—―・.…:：\s]+')
MIN_SCORE = 0.5  # weaker readings are strokes of the drawing taken for text


def _size(item):
    """How thick the line is: the height of a row, the width of a column."""
    return item['w'] if item.get('vertical') else item['h']


def _same_block(a, b):
    if bool(a.get('vertical')) != bool(b.get('vertical')):
        return False
    small, big = sorted((_size(a), _size(b)))
    if big > SIZE_RATIO * small:
        return False
    gap_x = max(a['x1'], b['x1']) - min(a['x2'], b['x2'])  # negative when they overlap
    gap_y = max(a['y1'], b['y1']) - min(a['y2'], b['y2'])
    if a.get('vertical'):  # columns side by side
        return gap_x <= 0.8 * small and -gap_y >= 0.5 * min(a['h'], b['h'])
    return gap_y <= 0.5 * small and -gap_x >= 0.4 * min(a['w'], b['w'])


def redraw_blocks(items, offset_x=0, offset_y=0, sep="", right_to_left=False):
    """
    `items` are lines {x1, y1, x2, y2, w, h, txt, score, vertical}. Returns one (box, text, score, False, layout) per
    block, from the top of the page down; `layout` is {'vertical': bool, 'size': px, 'lines': [(x1, y1, x2, y2)]}.
    """
    # (a row of dashes is a stroke of the drawing)
    items = [it for it in items if it['score'] >= MIN_SCORE and not _STROKES.fullmatch(it['txt'])]
    groups = []
    for item in items:
        near = [g for g in groups if any(_same_block(item, other) for other in g)]
        merged = [item]
        for g in near:
            merged.extend(g)
            groups.remove(g)
        groups.append(merged)

    blocks = []
    for group in groups:
        vertical = bool(group[0].get('vertical'))
        # Columns of CJK text are read from right to left
        group.sort(key=(lambda it: -it['x1']) if vertical else (lambda it: (it['y1'], it['x1'])))
        x1, y1 = min(it['x1'] for it in group) + offset_x, min(it['y1'] for it in group) + offset_y
        x2, y2 = max(it['x2'] for it in group) + offset_x, max(it['y2'] for it in group) + offset_y
        weights = [max(1, len(it['txt'])) for it in group]
        score = sum(it['score'] * n for it, n in zip(group, weights)) / sum(weights)
        layout = {
            'vertical': vertical,
            'size': sorted(_size(it) for it in group)[len(group) // 2],
            'lines': [(it['x1'] + offset_x, it['y1'] + offset_y, it['x2'] + offset_x, it['y2'] + offset_y)
                      for it in group],
        }
        blocks.append(([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], sep.join(it['txt'] for it in group), score, False,
                       layout))
    blocks.sort(key=lambda b: (b[0][0][1], -b[0][0][0] if right_to_left else b[0][0][0]))
    return blocks
