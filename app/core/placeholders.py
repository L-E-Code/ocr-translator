"""
What stands in for a translation that is not there. Translations that merely begin with a bracket ("[Quest] Find the
sword", "[12] Author") are real ones, so the exact markers are compared.
"""
LOADING = "[Translating with AI...]"  # the request is on its way
FAILED = "[Translating...]"  # no service answered
UNAVAILABLE = "[Translation unavailable]"

_MARKERS = (LOADING, FAILED, UNAVAILABLE)


def is_placeholder(text):
    """True if the text is (or, for several lines joined together, starts with) one of the markers."""
    return (text or "").strip().startswith(_MARKERS)
