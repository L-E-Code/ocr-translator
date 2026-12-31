"""
Checks a translation from the AI against its original: what a translation must keep (numbers, variables, brackets, the
glossary terms) and what it must not (text left in the source script). The checks are deliberately narrow: a false alarm
costs one more request, so what has a legitimate exception (a small number written out, for example) is not reported.
"""
import re
import unicodedata

from core.languages import language_code

NUMBER = "number"
VARIABLE = "variable"
BRACKET = "bracket"
GLOSSARY = "glossary"
UNTRANSLATED = "untranslated"

# {name}, %s, %1$d, \N[1], $name$ and formatting tags. Other text between < > is a label of the screen, to be translated
_VARIABLE = re.compile(
    r"\{[A-Za-z_][\w.]*\}|\{\d+\}|%(?:\d+\$)?[sd](?![A-Za-z])|\\[A-Za-z]+\[\d+\]|\$[A-Za-z_]\w*\$"
    r"|</?(?:b|i|u|br|color|size|font)\b[^<>]*>", re.IGNORECASE)
_CLOCK = re.compile(r"\d+:\d+(?::\d+)?")  # 14:30 may become 2:30 PM
_NUMBER = re.compile(r"\d+(?:[.,\s]\d+)*")
# After these the digits change: 1200万 is 12 million, and 15時 may be 3 PM
_SCALE = re.compile(r"\s*(?:[百千万萬億亿兆백천만억조]|mil\b|milh|bilh|thousand|million|billion|millones|k\b)", re.IGNORECASE)
_HOUR = re.compile(r"\s*[時时點点시]")
SMALL_NUMBER = 12  # up to here a number is often written out ("3人" -> "three people", 12月 -> "December")
_PAIRS = ("()", "[]", "{}")

_KANA = r"\u3041-\u3096\u30a1-\u30fa"
_HAN = r"\u3400-\u4dbf\u4e00-\u9fff"
_HANGUL = r"\uac00-\ud7af"
# Script of each source language that cannot appear in a translation to one of the other languages
_LEFTOVER = {"ja": _KANA + _HAN, "zh-cn": _HAN, "zh-tw": _HAN, "ko": _HANGUL}
_CJK_TARGETS = {"ja", "zh-cn", "zh-tw"}


def _plain(text):
    return unicodedata.normalize("NFKC", text or "")


def _numbers(text):
    """[(digits, followed by a unit such as 万)] of the numbers of a text ('1,500' -> '1500'), without the hours."""
    text = _CLOCK.sub(" ", _VARIABLE.sub(" ", text))
    return [(re.sub(r"\D", "", m[0]), bool(_SCALE.match(text, m.end()))) for m in _NUMBER.finditer(text)
            if not _HOUR.match(text, m.end())]


def _missing_number(original, translation):
    found = _numbers(translation)
    missing = []
    for digits, scaled in _numbers(original):
        if int(digits) <= SMALL_NUMBER:
            continue
        # 15万 becomes 150,000 or 0.15 million: only the digits that are not zero have to match
        core = digits.strip("0")
        if not any(d == digits or ((scaled or s) and d.strip("0") == core) for d, s in found):
            missing.append(digits)
    return missing


def _missing_variables(original, translation):
    left = _VARIABLE.findall(translation)
    missing = []
    for variable in _VARIABLE.findall(original):
        if variable in left:
            left.remove(variable)
        else:
            missing.append(variable)
    return missing


def _unbalanced(text):
    return [pair for pair in _PAIRS if text.count(pair[0]) != text.count(pair[1])]


def _has_term(wanted, translation):
    """The term is there, give or take the ending of its words (a plural, another gender)."""
    if wanted in translation:
        return True
    stems = [w[:-2] if len(w) > 4 else w for w in re.findall(r"\w+", wanted)]
    return bool(stems) and all(re.search(r"\b" + re.escape(stem), translation) for stem in stems)


def _missing_terms(terms, translation):
    low = translation.casefold()
    missing = []
    for term, wanted in (terms or {}).items():
        if any(term != other and term in other for other in terms):
            continue  # part of a longer term, whose own translation applies
        if not _has_term(_plain(wanted).casefold(), low):
            missing.append((term, wanted))
    return missing


def _leftover(translation, terms, source, target):
    script = _LEFTOVER.get(source)
    if script is None or source == target:
        return ""
    if source in _CJK_TARGETS and target in _CJK_TARGETS:
        if source != "ja":
            return ""  # Han characters are right in both
        script = _KANA
    for wanted in (terms or {}).values():
        translation = translation.replace(_plain(wanted), " ")
    found = re.findall(f"[{script}]+", translation)
    return " ".join(found)


def find_problems(original, translation, source, target, terms=None):
    """
    [(kind, detail)] of what the translation lost or left behind; [] when nothing looks wrong. `detail` is written for
    the AI, which receives it when it is asked again.
    """
    original, translation = _plain(original), _plain(translation)
    source, target = language_code(source), language_code(target)
    problems = [(NUMBER, f"the number {n} is missing") for n in _missing_number(original, translation)]
    problems += [(VARIABLE, f"{v} must be copied exactly as it is") for v in _missing_variables(original, translation)]
    if not _unbalanced(original):
        problems += [(BRACKET, f"the brackets {pair[0]} {pair[1]} do not match") for pair in _unbalanced(translation)]
    problems += [(GLOSSARY, f"“{term}” must be translated as “{wanted}”") for term, wanted in _missing_terms(terms, translation)]
    left = _leftover(translation, terms, source, target)
    if left:
        problems.append((UNTRANSLATED, f"this was left untranslated: {left[:60]}"))
    return problems
