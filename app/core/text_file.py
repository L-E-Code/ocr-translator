"""
Plain text and Markdown files: the translated file keeps the lines, the blank lines and, in Markdown, the markers
(headings, lists, quotes, tables) and the code blocks. A paragraph that was wrapped by hand into lines of about the
same width is translated as one and written as one line.
"""
import re

_FENCE = re.compile(r"^\s*(```|~~~)")
_MARKER = re.compile(r"^(\s*(?:#{1,6}\s+|>\s*|[-*+]\s+(?:\[[ xX]\]\s+)?|\d{1,3}[.)]\s+)*\s*)(.*?)(\s*)$", re.DOTALL)
_PLAIN_INDENT = re.compile(r"^(\s*)(.*?)(\s*)$", re.DOTALL)
_TABLE_RULE = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$")
_HAS_LETTERS = re.compile(r"[^\W\d_]")


# The old encoding of each language. The bytes of one are often valid in another (Korean opens as Chinese, for
# example), so the source language decides which one is tried first
_LEGACY = {"ja": "cp932", "zh-cn": "gb18030", "zh-tw": "big5", "ko": "cp949", "en": "cp1252", "pt": "cp1252", "es": "cp1252"}


def read_text(path, source_lang=None):
    """(text, encoding to write with). UTF-8 and UTF-16 by their marks, then the old encodings, the source language's first."""
    with open(path, "rb") as f:
        data = f.read()
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16"), "utf-16"
    own = [_LEGACY[source_lang]] if source_lang in _LEGACY else []
    for encoding in ["utf-8", *own, "cp932", "gb18030", "cp949"]:
        try:
            return data.decode(encoding), "utf-8"
        except UnicodeDecodeError:
            continue
    return data.decode("cp1252", errors="replace"), "utf-8"


def _hard_wrapped(lines):
    """Lines broken by hand in the middle of sentences: all but the last of similar, book-like width."""
    if len(lines) < 2:
        return False
    body = [line.rstrip() for line in lines[:-1]]
    ends = sum(1 for line in body if line.endswith((".", "!", "?", ":")))
    return all(50 <= len(line) <= 100 for line in body) and ends < len(body) / 2 + 0.5


class TextFile:
    """
    `rows` is the output file line by line, each a list of [prefix, text or None, suffix] pieces (a table row has one
    piece per cell); `segments` are the pieces with text to translate.
    """
    def __init__(self, path, source_lang=None):
        text, self.encoding = read_text(path, source_lang)
        self.newline = "\r\n" if "\r\n" in text else "\n"
        self.markdown = path.lower().endswith(".md")
        self.rows = []
        self._parse(text.replace("\r\n", "\n").split("\n"))
        self.segments = [piece for row in self.rows for piece in row if piece[1] is not None]

    def _add(self, line):
        match = (_MARKER if self.markdown else _PLAIN_INDENT).match(line)
        prefix, body, suffix = match.groups()
        if body and _HAS_LETTERS.search(body):
            self.rows.append([[prefix, body, suffix]])
        else:
            self.rows.append([[line, None, ""]])

    def _add_table_row(self, line):
        row = []
        for i, cell in enumerate(line.strip().strip("|").split("|")):
            body = cell.strip()
            prefix = "| " if i == 0 else " | "
            if _HAS_LETTERS.search(body):
                row.append([prefix, body, ""])
            else:
                row.append([prefix + body, None, ""])
        row.append([" |", None, ""])
        self.rows.append(row)

    def _add_paragraph(self, lines):
        """Consecutive lines of running text: one paragraph if they were wrapped by hand, else line by line."""
        marked = self.markdown and any(_MARKER.match(line).group(1).strip() for line in lines[1:])
        if _hard_wrapped(lines) and not marked:
            self._add(" ".join([lines[0].rstrip()] + [line.strip() for line in lines[1:]]))
        else:
            for line in lines:
                self._add(line)
        lines.clear()

    def _parse(self, lines):
        block, fenced = [], False
        for line in lines:
            fence = self.markdown and bool(_FENCE.match(line))
            table = self.markdown and line.strip().startswith("|")
            if not (fenced or fence or table or not line.strip()):
                block.append(line)
                continue
            if block:
                self._add_paragraph(block)
            if table and not fenced and not _TABLE_RULE.match(line):
                self._add_table_row(line)
            else:
                self.rows.append([[line, None, ""]])
            fenced = fenced != fence
        if block:
            self._add_paragraph(block)

    def write(self, segment, translation):
        segment[1] = " ".join(translation.splitlines())

    def content(self):
        return "\n".join("".join(prefix + (body or "") + suffix for prefix, body, suffix in row) for row in self.rows)

    def save(self, path):
        with open(path, "w", encoding=self.encoding, newline="") as f:
            f.write(self.content().replace("\n", self.newline))
