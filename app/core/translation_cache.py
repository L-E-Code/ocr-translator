import os
import re
import sqlite3
import threading
import time
import unicodedata
from core.logger_config import get_logger
from core.paths import root_path

logger = get_logger("TranslationCache")

DEFAULT_DB_PATH = root_path("cache", "translations.db")


MIN_SIMILAR_LENGTH = 6  # shorter lines are ambiguous without their exact spelling


def line_key(text):
    """
    What two readings of the same line have in common: no spaces nor punctuation (except ? and !, which change the
    meaning), one width of characters. A different word or number always gives another key.
    Returns '' for a line that is too short.
    """
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(?<=\d)[.,:/](?=\d)", "\x00", text)  # 1.5 is not 15
    text = re.sub(r"[^\w?!%+\-\x00]|_", "", text)
    return text if len(text) >= MIN_SIMILAR_LENGTH else ""


class PersistentTranslationCache:
    """
    SQLite translation cache, shared between runs.
    Key: (source language, target language, kind, original text).
    Keeps at most `max_entries` rows, discarding the least recently used.
    """
    def __init__(self, path=DEFAULT_DB_PATH, max_entries=20000):
        self.max_entries = max_entries
        # Trimming sorts the table, so it runs every ~1% of the limit instead of on every write
        self._prune_every = max(1, max_entries // 100)
        self._puts = 0
        self._lock = threading.Lock()
        self._conn = None
        try:
            folder = os.path.dirname(path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            self._conn = sqlite3.connect(path, check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            # With WAL, NORMAL only syncs to disk at checkpoints: a commit per read/write no longer waits for the disk
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS translations ("
                "src TEXT, tgt TEXT, kind TEXT, original TEXT, translated TEXT, last_used REAL, "
                "PRIMARY KEY (src, tgt, kind, original))"
            )
            self._conn.execute("CREATE INDEX IF NOT EXISTS translations_last_used ON translations(last_used)")
            # Corrections made by the user: they come before any translation and are never discarded
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS corrections (src TEXT, tgt TEXT, original TEXT, translated TEXT, "
                "changed REAL, PRIMARY KEY (src, tgt, original))"
            )
            # A separate table, so a program version that does not know it can still use the file
            is_new = not self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='line_keys'").fetchone()
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS line_keys (src TEXT, tgt TEXT, kind TEXT, line_key TEXT, original TEXT, "
                "PRIMARY KEY (src, tgt, kind, line_key))"
            )
            if is_new:
                rows = self._conn.execute("SELECT src, tgt, kind, original FROM translations ORDER BY last_used").fetchall()
                self._conn.executemany("INSERT OR REPLACE INTO line_keys VALUES (?, ?, ?, ?, ?)",
                                       [(s, t, k, key, o) for s, t, k, o in rows if (key := line_key(o))])
            self._conn.commit()
        except Exception as e:
            logger.warning(f"Disk cache unavailable ({e}). Using memory only.")
            self._conn = None

    def get(self, src, tgt, kind, original):
        if not self._conn:
            return None
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT translated FROM translations WHERE src=? AND tgt=? AND kind=? AND original=?",
                    (src, tgt, kind, original),
                ).fetchone()
                if row:
                    self._conn.execute(
                        "UPDATE translations SET last_used=? WHERE src=? AND tgt=? AND kind=? AND original=?",
                        (time.time(), src, tgt, kind, original),
                    )
                    self._conn.commit()
                    return row[0]
        except Exception as e:
            logger.warning(f"Failed to read cache: {e}")
        return None

    def get_similar(self, src, tgt, kind, original):
        """Translation of a line that is the same except for punctuation, spacing or the width of its characters, or None."""
        key = line_key(original)
        if not self._conn or not key:
            return None
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT original FROM line_keys WHERE src=? AND tgt=? AND kind=? AND line_key=?",
                    (src, tgt, kind, key),
                ).fetchone()
        except Exception as e:
            logger.warning(f"Failed to read cache: {e}")
            return None
        return self.get(src, tgt, kind, row[0]) if row else None

    # ------------------------------------------------------------------
    # Corrections made by the user
    # ------------------------------------------------------------------
    def correction(self, src, tgt, original):
        """The user's own translation of this text, or None."""
        if not self._conn:
            return None
        try:
            with self._lock:
                row = self._conn.execute("SELECT translated FROM corrections WHERE src=? AND tgt=? AND original=?",
                                         (src, tgt, original.strip())).fetchone()
            return row[0] if row else None
        except Exception as e:
            logger.warning(f"Failed to read the corrections: {e}")
            return None

    def correct(self, src, tgt, original, translated):
        """Saves the user's translation of a text; an empty one removes the correction. Returns True if it was saved."""
        original, translated = original.strip(), translated.strip()
        if not self._conn or not original:
            return False
        try:
            with self._lock:
                if translated:
                    self._conn.execute("INSERT OR REPLACE INTO corrections VALUES (?, ?, ?, ?, ?)",
                                       (src, tgt, original, translated, time.time()))
                else:
                    self._conn.execute("DELETE FROM corrections WHERE src=? AND tgt=? AND original=?", (src, tgt, original))
                self._conn.commit()
            return True
        except Exception as e:
            logger.warning(f"Failed to save the correction: {e}")
            return False

    def saved_lines(self, src, tgt, search="", limit=300):
        """[(original, translation, is_correction)]: the corrections and then the most recent translations."""
        if not self._conn:
            return []
        like = "%" + re.sub(r"([\\%_])", r"\\\1", search.strip()) + "%"
        where = "src=? AND tgt=? AND (original LIKE ? ESCAPE '\\' OR translated LIKE ? ESCAPE '\\')"
        try:
            with self._lock:
                fixed = self._conn.execute(
                    f"SELECT original, translated FROM corrections WHERE {where} ORDER BY changed DESC LIMIT ?",
                    (src, tgt, like, like, limit)).fetchall()
                # The same line can be saved several times (another glossary or context): shows the latest
                rows = self._conn.execute(
                    f"SELECT original, translated, MAX(last_used) FROM translations WHERE {where} "
                    "GROUP BY original ORDER BY MAX(last_used) DESC LIMIT ?", (src, tgt, like, like, limit)).fetchall()
        except Exception as e:
            logger.warning(f"Failed to list the translations: {e}")
            return []
        known = {original for original, _ in fixed}
        lines = [(o, t, True) for o, t in fixed] + [(o, t, False) for o, t, _ in rows if o not in known]
        return lines[:limit]

    def close(self):
        if self._conn:
            with self._lock:
                self._conn.close()
                self._conn = None

    def put(self, src, tgt, kind, original, translated):
        if not self._conn:
            return
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT OR REPLACE INTO translations VALUES (?, ?, ?, ?, ?, ?)",
                    (src, tgt, kind, original, translated, time.time()),
                )
                key = line_key(original)
                if key:
                    self._conn.execute("INSERT OR REPLACE INTO line_keys VALUES (?, ?, ?, ?, ?)", (src, tgt, kind, key, original))
                self._puts += 1
                if self._puts % self._prune_every == 0:
                    self._conn.execute(
                        "DELETE FROM translations WHERE rowid IN (SELECT rowid FROM translations "
                        "ORDER BY last_used DESC LIMIT -1 OFFSET ?)",
                        (self.max_entries,),
                    )
                    self._conn.execute(
                        "DELETE FROM line_keys WHERE NOT EXISTS (SELECT 1 FROM translations t WHERE t.src=line_keys.src "
                        "AND t.tgt=line_keys.tgt AND t.kind=line_keys.kind AND t.original=line_keys.original)")
                self._conn.commit()
        except Exception as e:
            logger.warning(f"Failed to write cache: {e}")

    def clear(self):
        """Discards every saved translation; the user's corrections stay."""
        if not self._conn:
            return
        try:
            with self._lock:
                self._conn.execute("DELETE FROM translations")
                self._conn.execute("DELETE FROM line_keys")
                self._conn.commit()
        except Exception as e:
            logger.warning(f"Failed to clear cache: {e}")
