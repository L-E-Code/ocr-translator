"""
Word documents (.docx): the translated file is the original with the text of each paragraph rewritten. Styles, tables,
pictures, headers and everything else are kept. The standard library is enough: a .docx is a zip of XML files, and
minidom writes the XML back with the same namespace prefixes, which Word is strict about.

A paragraph with mixed formatting (one word in bold) takes the formatting most of it has: after translation there is no
telling which words the bold one became.
"""
import re
import zipfile
from xml.dom import minidom

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_PARTS = re.compile(r"word/(document|header\d*|footer\d*|footnotes|endnotes)\.xml$")
_MEDIA = re.compile(r"word/media/[^/]+\.(png|jpe?g|bmp|tiff?)$", re.IGNORECASE)
_BREAKS = ("tab", "br", "cr", "ptab")
MAX_PART_BYTES = 100 * 1024 * 1024


def _is(node, name):
    return node.nodeType == node.ELEMENT_NODE and node.namespaceURI == W and node.localName == name


def _segments(paragraph):
    """The pieces of text of a paragraph, separated by tabs and line breaks: [[(w:t node, its w:r)]]."""
    segments, current = [], []

    def visit(node, run):
        for child in node.childNodes:
            if child.nodeType != child.ELEMENT_NODE:
                continue
            if _is(child, "p") or _is(child, "pPr") or _is(child, "rPr"):  # a text box has paragraphs of its own
                continue
            if _is(child, "t"):
                current.append((child, run))
            elif child.namespaceURI == W and child.localName in _BREAKS:
                if current:
                    segments.append(list(current))
                    current.clear()
            else:
                visit(child, child if _is(child, "r") else run)

    visit(paragraph, None)
    if current:
        segments.append(current)
    return segments


def _text(node):
    return "".join(c.data for c in node.childNodes if c.nodeType in (c.TEXT_NODE, c.CDATA_SECTION_NODE))


def _set_text(node, text):
    while node.firstChild:
        node.removeChild(node.firstChild)
    node.appendChild(node.ownerDocument.createTextNode(text))
    if text != text.strip():
        node.setAttribute("xml:space", "preserve")


def _format_key(run):
    if run is None:
        return ""
    for child in run.childNodes:
        if _is(child, "rPr"):
            return "".join(c.toxml() for c in child.childNodes
                           if c.nodeType == c.ELEMENT_NODE and c.localName not in ("lang", "noProof", "rFonts"))
    return ""


class Segment:
    def __init__(self, nodes, part):
        self.nodes = nodes
        self.part = part
        self.raw = "".join(_text(t) for t, _ in nodes)
        self.text = self.raw.strip()

    def write(self, translation):
        """Puts the translation in the run with the formatting that covers most of the segment."""
        translation = " ".join(translation.splitlines())
        lead = self.raw[:len(self.raw) - len(self.raw.lstrip())]
        trail = self.raw[len(self.raw.rstrip()):]
        weight, first = {}, {}
        for node, run in self.nodes:
            key = _format_key(run)
            weight[key] = weight.get(key, 0) + len(_text(node))
            if _text(node).strip():
                first.setdefault(key, (node, run))
        main = max(first, key=lambda k: weight[k])
        target, run = first[main]
        for node, _ in self.nodes:
            _set_text(node, "")
        _set_text(target, lead + translation + trail)
        for fonts in (run.getElementsByTagNameNS(W, "rFonts") if run is not None else []):
            if fonts.hasAttributeNS(W, "hint"):  # "write this as East Asian text" no longer applies
                fonts.removeAttributeNS(W, "hint")


class DocxFile:
    def __init__(self, path):
        self.path = path
        try:
            with zipfile.ZipFile(path) as zf:
                names = [n for n in zf.namelist() if _PARTS.match(n)]
                names.sort(key=lambda n: (n != "word/document.xml", n))
                if "word/document.xml" not in names:
                    raise ValueError("not a Word document")
                self.parts = {}
                for name in names:
                    if zf.getinfo(name).file_size > MAX_PART_BYTES:
                        raise ValueError(f"{name} is too large")
                    self.parts[name] = minidom.parseString(zf.read(name))
                self.pictures = sorted(n for n in zf.namelist() if _MEDIA.match(n))
        except Exception as e:
            raise ValueError(f"Could not open the Word document {path}: {e}") from e
        self.segments = []
        for name, dom in self.parts.items():
            for paragraph in dom.getElementsByTagNameNS(W, "p"):
                self.segments += [s for s in (Segment(n, name) for n in _segments(paragraph)) if s.text]
        self.changed = set()
        self.new_pictures = {}  # name inside the zip -> bytes

    def write(self, segment, translation):
        segment.write(translation)
        self.changed.add(segment.part)

    def read(self, name):
        with zipfile.ZipFile(self.path) as zf:
            return zf.read(name)

    def save(self, path):
        with zipfile.ZipFile(self.path) as source, zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as out:
            for info in source.infolist():
                if info.filename in self.changed:
                    data = self.parts[info.filename].toxml(encoding="UTF-8", standalone=True)
                elif info.filename in self.new_pictures:
                    data = self.new_pictures[info.filename]
                else:
                    data = source.read(info)
                out.writestr(info.filename, data)
