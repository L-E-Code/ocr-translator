"""
Cleaning rules of a profile: regular expressions applied to the text that was read, before it is translated.
They fix recurring problems of the captured text (a letter that the font makes OCR misread, a watermark, a repeated symbol).
"""
import re

from core.logger_config import get_logger

logger = get_logger("TextRules")

MAX_RULES = 50
MAX_LENGTH = 200  # characters of an expression or of its replacement


def check_rule(find, replace):
    """Error message of a rule that cannot be used, or '' if it is fine."""
    try:
        re.compile(find).sub(replace, "")
    except (re.error, IndexError) as e:
        return str(e)
    return ""


def clean_rules(value):
    """The valid entries of a list of {'find', 'replace'} (what config.json may hold), or None if it is not a list."""
    if not isinstance(value, list):
        return None
    rules = []
    for item in value:
        if not isinstance(item, dict):
            continue
        find, replace = item.get("find"), item.get("replace", "")
        if (isinstance(find, str) and find and isinstance(replace, str)
                and len(find) <= MAX_LENGTH and len(replace) <= MAX_LENGTH and not check_rule(find, replace)):
            rules.append({"find": find, "replace": replace})
    return rules[:MAX_RULES]


class TextRules:
    """The compiled rules, applied in order."""
    def __init__(self, rules=None):
        self.rules = [(re.compile(r["find"]), r["replace"]) for r in clean_rules(rules or []) or []]

    def __bool__(self):
        return bool(self.rules)

    def apply(self, text):
        for pattern, replace in self.rules:
            text = pattern.sub(replace, text)
        return text.strip() if self.rules else text
