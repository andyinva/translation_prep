#!/usr/bin/env python3
"""Write an evaluation report for one book of translation_prep.db.

The report is one HTML file (output/<Book>_evaluation.html) with nine
sections:

1. Hidden echoes: Hebrew or Greek words used twice or more where the KJV
   varies its English, with the translations that keep one word throughout.
   Also written as output/<Book>_echoes.json.
2. False echoes: one KJV word for two or more different Hebrew or Greek
   words, with the translations that keep them apart.
3. Echoes the KJV keeps: words the KJV renders with one English word
   every time, with the translations that split them.
4. Where the KJV is outvoted: places where fewer than a third of the
   compared translations keep the KJV's meaning, split into sense changes
   and vocabulary updates (one word swapped for one other word).
5. Where the literal translations break away: readings shared by several
   literal translations and few readable ones, changing a word with its own
   Strong's number and not just more old-fashioned, ranked by how often the
   same change comes back in the book.
6. Key word rendering consistency: for each frequent Strong's number, every
   English rendering each translation uses and a consistency score, most
   disputed words first.
7. A profile of each translation: agreement with the KJV, readings per
   level, words left out and added, solo readings, the translations it
   agrees with most, and the changes it makes again and again.
8. Text-base differences: readings where the Greek and Latin translations
   agree against the others, and (closed) readings of the Latin ones alone.
9. Alignment artifacts: readings whose first or last words probably belong
   to the next phrase, so the comparison and not the translation is at
   fault.

The groups of translations and the thresholds are read from
evaluate_groups.json, which can be edited.

Usage:
    python3 evaluate.py --book Ruth
    python3 evaluate.py --book Genesis --chapters 1-11
"""

import argparse
import csv
import html
import json
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from itertools import product
from pathlib import Path

from build_apparatus import (
    ARCHAIC_WORDS,
    ETH_EXCEPTIONS,
    DEFAULT_PREP_DB,
    FUNCTION_WORDS,
    ApparatusPrinter,
    LevelClassifier,
    _capitalized,
    _parse_chapters,
)

HERE = Path(__file__).resolve().parent

# The editable settings file, and the values used when a key is missing.
DEFAULT_GROUPS = HERE / "evaluate_groups.json"
DEFAULT_SETTINGS = {
    "literal": ["YLT", "SLT", "LIT", "ROT", "JPS"],
    "greek": ["BST"],
    "latin": ["DRC", "CPD"],
    "kjv_kept_below": 0.333,
    "literal_min": 3,
    "literal_max_others": 1,
    "greek_latin_min": 2,
    "greek_latin_max_others": 1,
    "key_word_min_count": 3,
    "key_words": 40,
    "strongs_notes": {},
    "strongs_lexicon": "../scripture_motifs_v2/data/lexicon/strongs.csv",
    "kept_echo_min_splitters": 2,
    # Sections 10 to 13 read echoes.db from scripture_motifs_v2 (build_echoes.py).
    # They are left out when the file is not there.
    "echoes_db": "../scripture_motifs_v2/data/echoes.db",
    "root_echo_min_uses": 3,
    "root_echoes": 30,
    "root_echo_max_family_uses": 2000,
    "max_refs": 12,
    "hebrew_key_words": 5,
    "shared_phrases": 120,
    "shared_phrases_per_verse": 2,
    "shared_phrase_min_score": 3.0,
    "shared_phrase_places": 6,
    "sound_play": 40,
    "sound_play_min_score": 0.2,
    "top_findings": 5,
    "top_findings_echoes": 10,
    "top_echo_max_uses": 400,
}

# Punctuation at the end of a KJV word that closes a phrase. A reading that
# reaches across such a mark is suspect (section 6).
BOUNDARY = ".,;:?!"

# Words some translations capitalize for God ("set His eye", "the Sovereign
# One"). A capital on these inside a reading is not a sentence start.
DEITY_CAPITALS = {"he", "him", "his", "himself", "you", "your", "yours", "one",
                  "who", "whom", "thou", "thee", "thy", "thine", "me", "my",
                  "i", "mine", "lord", "god"}

# Strong's numbers left out of the key words: H853 marks the object of a
# verb and has no English word of its own.
SKIP_STRONGS = {"H853"}

# Particles that end a KJV verb phrase ("sat down", "rose up", "keep
# fast"). A Strong's
# number placed on one of these is widened to the word before it.
PARTICLES = {"up", "down", "out", "away", "off", "back", "forth", "over",
             "aside", "again", "together", "fast"}

# Content words that carry a Strong's number but are about the shape of a
# sentence, not its meaning. A literal break that changes only these is
# style (section 3).
STYLE_WORDS = {"why", "how", "when", "where", "then", "now", "surely", "also",
               "even", "very", "again", "therefore", "wherefore", "behold", "lo",
               "yea", "indeed", "only", "all", "every", "not", "none"}

# Numbers are not echoes: "six" and "sixteen" are different numbers, and
# the KJV is right to use different words for them (section 1).
NUMBER_WORDS = {"one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
                "ten", "eleven", "twelve", "twenty", "thirty", "forty", "fifty", "sixty",
                "seventy", "eighty", "ninety", "hundred", "thousand", "first", "second",
                "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth",
                "eleventh", "twelfth", "score", "twain", "both", "once", "twice", "thrice"}

# Stems of numbers whose -teen and -ty forms are spelled differently
# (fifteen, thirtieth, eighteen).
NUMBER_STEMS = {"fif", "thir", "eigh"}


def _is_number(word):
    """True for a number word: seven, seventeen, seventeenth, seventy,
    sevenfold, hundreds."""
    word = word.lower().strip(".,;:!?'")
    if word in NUMBER_WORDS:
        return True
    return any(word.startswith(n) and word[len(n):] in ("teen", "teenth", "ty", "tieth", "fold", "s",
                                                         "eenth", "een", "th")
               for n in NUMBER_WORDS | NUMBER_STEMS if len(n) >= 3)


# Old interjections that count as one word when deciding whether a reading
# only updates the vocabulary ("Go to] Come", Genesis 11:3).
OLD_INTERJECTIONS = {"go to": "goto"}

# Old words that make a reading more old-fashioned than the KJV: the keys of
# the build's ARCHAIC_WORDS (except the divine name forms) and a few more.
OLD_WORDS = ({w for w in ARCHAIC_WORDS if w not in ("jehovah", "yhwh", "jhvh", "hashem")}
             | {"wherefore", "lo", "yea", "verily", "peradventure", "wot", "wist",
                "betwixt", "nigh", "yonder", "whereupon", "howbeit", "thereof",
                "therein", "whereof", "wherein", "hitherto", "aught", "naught"})


def _old_words(text):
    """How many old words a wording has, with -eth verb endings ("goeth")."""
    count = 0
    for w in re.findall(r"[a-z]+", text.lower()):
        if w in OLD_WORDS or (w.endswith("eth") and len(w) > 4 and w not in ETH_EXCEPTIONS):
            count += 1
    return count


# Past forms the build's IRREGULAR_ROOTS does not have, used when renderings
# are compared, so "drink" / "drunk" count as one word.
EXTRA_ROOTS = {"drunk": "drink", "drunken": "drink", "goest": "go", "wentest": "go",
               # lie, lay, lain: the KJV's forms of lying down
               "lay": "lie", "laid": "lie", "lain": "lie", "lieth": "lie", "lying": "lie",
               "liest": "lie", "layest": "lie"}

# How many artifact rows are shown open (section 7); the rest are closed.
ARTIFACT_ROWS = 30

# Readings over more base words than this are long rewordings (the build's
# "wide" entries); a key word inside one has no rendering of its own.
WIDE_SPAN = 6


# =========================================================================
# Small helpers
# =========================================================================

def _letters(word):
    """Lower case letters only: "Beth–lehem–judah," -> "bethlehemjudah"."""
    return re.sub(r"[^a-z]", "", word.lower())


def _stems(text):
    """Stemmed content words of a wording, in order. Falls back to every
    word when the wording has only small words, so "but" still has a key."""
    words = re.findall(r"[a-z']+", text.lower())
    content = [LevelClassifier._stem(w) for w in words if w not in FUNCTION_WORDS]
    return tuple(content) if content else tuple(words)


def _ends_phrase(raw_word):
    """True when a printed KJV word ends with phrase punctuation, ignoring
    closing quote marks ("law;" and "thee.’" both count)."""
    word = raw_word.rstrip("’'\"”)")
    return bool(word) and word[-1] in BOUNDARY


def _esc(text):
    """HTML-escape any value."""
    return html.escape(str(text))


class Lexicon:
    """The Strong's lexicon as a CSV file (columns lemma, word, kjv_def,
    strongs_def, derivation), used to tell when two Strong's numbers are
    forms of one word: one is derived from the other ("feminine passive
    participle of H1350") or both come from the same word.

    The file belongs to scripture_motifs_v2 and is only read. When it is
    missing every check answers "not related" and the report says so.
    """

    def __init__(self, path):
        self.path = Path(path)
        if not self.path.is_absolute():
            self.path = (HERE / self.path).resolve()
        self.words = {}         # Strong's number -> original-language word
        self.glosses = {}       # Strong's number -> first KJV gloss
        self.parent = {}        # union-find parents over derivation links
        self.found = self.path.exists()
        if not self.found:
            return
        with open(self.path, encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                num = (row.get("lemma") or "").strip()
                if not re.fullmatch(r"[HG]\d+", num):
                    continue
                self.words[num] = (row.get("word") or "").strip()
                self.glosses[num] = self._short_gloss(row.get("strongs_def") or "")
                # Only the links in the derivation column are followed, so
                # words merely mentioned elsewhere are not joined.
                for other in re.findall(r"[HG]\d+", row.get("derivation") or ""):
                    self._join(num, other)

    @staticmethod
    def _short_gloss(text):
        """The first plain meaning of a lexicon definition: brackets and
        words such as "properly" or "probably" are dropped, and only the first
        clause is kept ("properly, a side" -> "a side")."""
        text = re.sub(r"\([^)]*\)", "", text)
        text = re.sub(r"\b(properly|probably|perhaps|i\.e\.|by implication|figuratively"
                      r"|causatively|intensively|specifically|generally)\b", "", text)
        for clause in re.split(r"[;,:]", text):
            clause = " ".join(clause.split()).strip(" .")
            if clause:
                return clause if len(clause) <= 30 else clause[:30].rsplit(" ", 1)[0]
        return ""

    def _root(self, num):
        """The representative of num's family (union-find with path halving)."""
        self.parent.setdefault(num, num)
        while self.parent[num] != num:
            self.parent[num] = self.parent[self.parent[num]]
            num = self.parent[num]
        return num

    def _join(self, a, b):
        self.parent[self._root(a)] = self._root(b)

    def family(self, num):
        """A key shared by every number linked to num through derivations."""
        key = re.match(r"[HG]\d+", num or "")
        return self._root(key.group(0)) if key else num

    def describe(self, num):
        """'H4129 מוֹדַע (an acquaintance)' for a report."""
        word = self.words.get(num, "")
        gloss = self.glosses.get(num, "")
        return f"{num} {word}" + (f" ({gloss})" if gloss else "")


def load_settings(path):
    """Read the settings file, fill in missing keys and check the codes."""
    settings = dict(DEFAULT_SETTINGS)
    path = Path(path)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as err:
            sys.exit(f"{path} is not valid JSON: {err}")
        settings.update({k: v for k, v in data.items() if not k.startswith("_")})
    else:
        print(f"{path} not found, using the built-in groups")
    # An older file with one "greek_latin" list: BST is the Greek one.
    if "greek_latin" in settings:
        both = [str(c).upper() for c in settings.pop("greek_latin")]
        settings["greek"] = [c for c in both if c == "BST"]
        settings["latin"] = [c for c in both if c != "BST"]
    for key in ("literal", "greek", "latin"):
        settings[key] = [str(c).upper() for c in settings[key]]
    return settings


# =========================================================================
# Loading one book
# =========================================================================

class EchoData:
    """Read-only access to echoes.db, the root families, Hebrew key words,
    shared phrases and sound play built by scripture_motifs_v2's
    build_echoes.py (layout in its ECHOES_SCHEMA.md). Only the database is
    used, not that project's code. When the file is missing, found is
    False and sections 10 to 13 are left out of the report.

    Every query is for one book in English (KJV) numbering, the numbering
    translation_prep uses.
    """

    def __init__(self, path):
        self.path = Path(path) if path else None
        if self.path and not self.path.is_absolute():
            self.path = HERE / self.path
        self.found = bool(self.path and self.path.exists())
        self.conn = None
        if self.found:
            self.conn = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True)
            self.meta = dict(self.conn.execute("SELECT key, value FROM meta"))
            # A build of other books holds nothing for this one.
            self.books = set(self.meta.get("books", "").split())

    def rows(self, sql, params=()):
        """Rows of a query as dicts."""
        cur = self.conn.execute(sql, params)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur]

    def strongs_uses(self):
        """{Strong's number: uses} over every book in the file (the whole
        Hebrew Bible for a full build). Cached."""
        if not hasattr(self, "_strongs_uses"):
            self._strongs_uses = dict(self.conn.execute(
                "SELECT strongs, COUNT(*) FROM root_uses GROUP BY strongs"))
        return self._strongs_uses

    def family_confidence(self, root_id):
        """The confidences of a root family's members ({'high', 'medium'})."""
        if not hasattr(self, "_confidence"):
            self._confidence = defaultdict(set)
            for rid, conf in self.conn.execute("SELECT root_id, confidence FROM roots"):
                self._confidence[rid].add(conf)
        return self._confidence.get(root_id, set())

    def doubled_verbs(self, book_name):
        """{(English chapter, verse, Strong's number)} where a verb is
        doubled for emphasis: an infinitive absolute with the same verb in
        the same verse ("let fall ... of purpose", Ruth 2:16, shalol
        tashollu). Such a pair is one idiom, not an echo. Needs the morph
        column of root_uses (schema 4); empty for older files."""
        try:
            rows = self.conn.execute(
                "SELECT eng_chapter, eng_verse, strongs, morph FROM root_uses WHERE book_name = ?",
                (book_name,)).fetchall()
        except sqlite3.OperationalError:
            return set()
        seen = defaultdict(list)
        for ch, vs, num, morph in rows:
            seen[(ch, vs, num)].append(morph or "")

        def infinitive_absolute(morph):
            main = morph[1:].split("/")[-1] if morph[:1] in "HA" else morph.split("/")[-1]
            return main.startswith("V") and len(main) >= 3 and main[2] == "a"

        return {key for key, morphs in seen.items()
                if len(morphs) >= 2 and any(infinitive_absolute(m) for m in morphs)}

    def has_book(self, book_name):
        return bool(self.conn.execute(
            "SELECT 1 FROM root_uses WHERE book_name = ? LIMIT 1", (book_name,)).fetchone())

    def source_line(self):
        return (f"From {_esc(str(self.path))}, built {_esc(self.meta.get('built_on', '?'))}"
                f" (schema {_esc(self.meta.get('schema_version', '?'))}).")


class Verse:
    """Everything the report needs about one verse."""

    def __init__(self, vid, chapter, verse, text, compared, token_list):
        self.id = vid
        self.chapter = chapter
        self.verse = verse
        self.ref = f"{chapter}:{verse}"
        self.text = text
        self.raw = text.split()             # printed words of the KJV verse
        self.compared = compared            # translations compared, KJV not counted
        tokens = json.loads(token_list)     # [[compare form, printed word index]]
        self.norms = [t[0] for t in tokens]
        self.raw_index = [t[1] for t in tokens]
        self.present = set()                # codes with text in this verse, KJV included
        self.units = set()                  # unit ids of this verse
        self.readings = defaultdict(list)   # code -> [Reading]
        self.groups = []                    # merged reading groups (see Group)
        self.strongs = []                   # [(Strong's number, token indexes, morphology)]

    def lemma(self, start, end):
        """The KJV words for tokens start..end, as printed."""
        if start >= end:
            return ""
        first = self.raw_index[start]
        last = self.raw_index[end - 1]
        return " ".join(self.raw[first:last + 1]).strip(BOUNDARY + "’'\"”“‘()")

    def word_before(self, start):
        """The printed KJV word just before token start, or ''."""
        if start <= 0:
            return ""
        return self.raw[self.raw_index[start - 1]]

    def word_at(self, index):
        """The printed KJV word of token index."""
        return self.raw[self.raw_index[index]]


class Reading:
    """One stored reading with the codes of the translations that have it."""

    def __init__(self, unit_id, start, end, lemma, norm, display, level, codes):
        self.unit_id = unit_id
        self.start = start
        self.end = end
        self.lemma = lemma
        self.norm = norm
        self.display = display
        self.level = level
        self.codes = codes


class Group:
    """Translations that share one reading at the chosen level.

    Built from the printer's merged parts, then joined across parts of one
    verse when the parts overlap and the wordings have the same stemmed
    content words, so "humbled" over "testified against" and "humbled" over
    "testified against me" are one group.
    """

    def __init__(self, verse, start, end, lemma, wording, codes):
        self.verse = verse
        self.start = start
        self.end = end
        self.lemma = lemma
        self.wording = wording
        self.codes = set(codes)
        self.key = _stems(wording) if wording else ("om.",)

    def shown(self):
        """The reading as printed in the apparatus."""
        return self.wording if self.wording else "om."


class Book:
    """Loads one book (or a chapter range) from translation_prep.db and the
    source bibles.db."""

    def __init__(self, db_path, book, chapters, level):
        self.db_path = Path(db_path)
        if not self.db_path.exists():
            sys.exit(f"Database not found: {self.db_path}. Run build_apparatus.py build first.")
        self.level = level
        self.printer = ApparatusPrinter(self.db_path, level=level, min_support=1, families=True)
        self.conn = self.printer.prep.open_read()
        self.codes, self.families, self.order = self.printer._load_codes(self.conn)
        self.ids = {code: tid for tid, code in self.codes.items()}
        self.names = dict(self.conn.execute("SELECT code, name FROM translations"))
        self.base = (self.conn.execute(
            "SELECT value FROM meta WHERE key = 'base_translation'").fetchone() or ["KJV"])[0]
        self.name, rows = self.printer._verses(self.conn, book, chapters)
        self.chapters = chapters
        # rows are (id, chapter, verse, base_text, base_tokens); the number
        # compared is filled in by _load_compared.
        self.verses = [Verse(vid, ch, vs, text, 0, tokens) for vid, ch, vs, text, tokens in rows]
        self.by_id = {v.id: v for v in self.verses}
        self._load_compared()
        self._load_present()
        self._load_readings()
        self._load_groups()
        self.strongs_found = self.strongs_total = 0
        self._load_strongs()
        # Translations with text somewhere in the range, KJV first.
        seen = set().union(*(v.present for v in self.verses))
        self.translations = [self.base] + sorted(seen - {self.base})

    def sigla(self, codes):
        """Short list of codes, with family codes (WEB+) where possible."""
        return self.printer._sigla(list(codes), self.families, self.order)

    def _verse_ids(self):
        return [v.id for v in self.verses]

    def _load_compared(self):
        """The number of translations compared in each verse."""
        for verse in self.verses:
            row = self.conn.execute("SELECT compared FROM verses WHERE id = ?", (verse.id,)).fetchone()
            verse.compared = (row[0] or 0) if row else 0

    def _source(self):
        """Open bibles.db read only (its path is stored in the meta table)."""
        row = self.conn.execute("SELECT value FROM meta WHERE key = 'source_file'").fetchone()
        if not row or not Path(row[0]).exists():
            sys.exit("The source bibles.db named in translation_prep.db was not found.")
        return sqlite3.connect(f"file:{Path(row[0]).as_posix()}?mode=ro", uri=True)

    def _chunks(self, items, size=900):
        """Split a list for SQL IN (...) lists."""
        for i in range(0, len(items), size):
            yield items[i:i + size]

    def _load_present(self):
        """Which included translations have text in each verse."""
        included = {tid for (tid,) in self.conn.execute(
            "SELECT id FROM translations WHERE included = 1")}
        src = self._source()
        for chunk in self._chunks(self._verse_ids()):
            marks = ",".join("?" * len(chunk))
            for vid, tid in src.execute(
                    f"SELECT verse_id, translation_id FROM verse_texts WHERE verse_id IN ({marks})"
                    " AND trim(coalesce(text, '')) <> ''", chunk):
                if tid in included and tid in self.codes:
                    self.by_id[vid].present.add(self.codes[tid])
        src.close()

    def _load_readings(self):
        """Every stored reading of the range, with its translations."""
        for chunk in self._chunks(self._verse_ids()):
            marks = ",".join("?" * len(chunk))
            for vid, uid in self.conn.execute(
                    f"SELECT verse_id, id FROM units WHERE verse_id IN ({marks})", chunk):
                self.by_id[vid].units.add(uid)
            for row in self.conn.execute(
                    "SELECT u.verse_id, r.unit_id, r.base_start, r.base_end, r.lemma, r.norm,"
                    "       r.display, r.level, group_concat(w.translation_id)"
                    "  FROM readings r JOIN units u ON u.id = r.unit_id"
                    "  JOIN witnesses w ON w.reading_id = r.id"
                    f" WHERE u.verse_id IN ({marks}) GROUP BY r.id", chunk):
                vid, uid, start, end, lemma, norm, display, level, tids = row
                codes = [self.codes[int(t)] for t in tids.split(",")]
                reading = Reading(uid, start, end, lemma, norm, display, level, codes)
                for code in codes:
                    self.by_id[vid].readings[code].append(reading)

    def _load_groups(self):
        """Readings at the chosen level grouped as the printer groups them,
        then joined across overlapping parts (see Group)."""
        for verse in self.verses:
            raw_groups = []
            for _start, _end, parts in self.printer._units_for(self.conn, verse.id, self.codes):
                for p_start, p_end, lemma, shown in parts:
                    for wording, codes in shown:
                        raw_groups.append(Group(verse, p_start, p_end, lemma, wording, codes))
            # Join groups with the same change over overlapping parts. The
            # group with the most translations gives the lemma and wording.
            raw_groups.sort(key=lambda g: -len(g.codes))
            joined = []
            for g in raw_groups:
                for j in joined:
                    if (j.key == g.key and g.start < j.end and j.start < g.end
                            and not (j.codes & g.codes)):
                        j.codes |= g.codes
                        break
                else:
                    joined.append(g)
            verse.groups = sorted(joined, key=lambda g: (g.start, -len(g.codes)))

    def _load_strongs(self):
        """Tie Strong's numbers to KJV tokens.

        verse_strongs gives each Strong's number with the KJV word it stands
        behind (word_text), but its word_position is not an index into the
        printed words. The words are therefore matched in order: each
        word_text is looked for from the last match onward. When the same
        word_text comes twice in a row at neighbouring positions (two Hebrew
        words behind "mealtime" or "advertise"), both numbers go to the same
        word. About 99% of entries are placed this way; the rest are
        counted as misses.
        """
        src = self._source()
        entries = defaultdict(list)
        for chunk in self._chunks(self._verse_ids()):
            marks = ",".join("?" * len(chunk))
            for vid, pos, num, morph, text in src.execute(
                    "SELECT verse_id, word_position, strongs_number, morphology, word_text"
                    f" FROM verse_strongs WHERE verse_id IN ({marks})"
                    " ORDER BY verse_id, word_position", chunk):
                entries[vid].append((pos, num, morph, text or ""))
        src.close()
        for verse in self.verses:
            raw_letters = [_letters(w) for w in verse.raw]
            pointer = 0
            previous = None     # (word text, position, printed word index or None)
            placed = []         # (number, morphology, printed word index)
            for pos, num, morph, text in entries.get(verse.id, []):
                target = _letters(text.split()[-1]) if text.split() else ""
                if not target or num in SKIP_STRONGS:
                    continue
                self.strongs_total += 1
                found = None
                if previous and previous[0] == target and pos == previous[1] + 1:
                    found = previous[2]
                else:
                    for j in range(pointer, len(raw_letters)):
                        if raw_letters[j] == target:
                            found = j
                            pointer = j + 1
                            break
                previous = (target, pos, found)
                if found is not None:
                    placed.append((num, morph, found))
            used = {j for _, _, j in placed}
            for num, morph, j in placed:
                first = self._phrase_start(raw_letters, j, used)
                tokens = tuple(i for i, r in enumerate(verse.raw_index) if first <= r <= j)
                if tokens:
                    verse.strongs.append((num, tokens, morph))
                    self.strongs_found += 1

    @staticmethod
    def _phrase_start(raw_letters, j, used):
        """First printed word of the KJV phrase that ends at word j.

        verse_strongs gives only the last word of a phrase, so a verb with a
        particle ("sat down", "rose up", "lifted up") lands on the particle,
        and "mother in law" lands on "law". The phrase is widened backwards
        over words that carry no Strong's number of their own.
        """
        word = raw_letters[j]
        if (word in ("law", "laws") and j >= 2 and raw_letters[j - 1] == "in"
                and j - 1 not in used and j - 2 not in used):
            return j - 2
        if word in PARTICLES:
            # Step back over up to two small words ("lay her down",
            # "keep him fast") to the verb, which must have no number of
            # its own.
            k = j - 1
            def small(w):
                return ARCHAIC_WORDS.get(w, w) in FUNCTION_WORDS     # thee -> you
            while k >= 0 and small(raw_letters[k]) and j - k <= 2:
                k -= 1
            if (k >= 0 and not small(raw_letters[k])
                    and not any(i in used for i in range(k, j))):
                return k
        return j

    def title(self):
        if self.chapters:
            a, b = self.chapters
            return f"{self.name} {a}" + (f"-{b}" if b != a else "")
        return self.name


# =========================================================================
# The report
# =========================================================================

class Evaluation:
    """Builds the sections of the report from a loaded Book: nine always,
    and four more (10 to 13) when echoes.db is found."""

    def __init__(self, book, settings):
        self.book = book
        self.s = settings
        present = set(book.translations) - {book.base}
        self.literal = [c for c in settings["literal"] if c in present]
        self.greek = [c for c in settings["greek"] if c in present]
        self.latin = [c for c in settings["latin"] if c in present]
        self.greek_latin = self.greek + self.latin
        self.readable = sorted(present - set(self.literal) - set(self.greek_latin))
        self.lexicon = Lexicon(settings.get("strongs_lexicon", ""))
        self.echo_db = EchoData(settings.get("echoes_db"))
        self.top_rows = {}         # section id -> rows for the Top findings page
        # For the JSON export: the Strong's numbers on the Top findings
        # lists, and the root echoes of section 10.
        self.top_echo_nums = {"lost": [], "kept": []}
        self.root_echo_list = []
        self._other_books = {}     # (book name, chapter) -> Book, for section 12

    # ---------------------------------------------------------------- helpers

    def _ref(self, verse):
        return f"{verse.ref}"

    def _table(self, headers, rows, cls=""):
        """An HTML table. Cells are already escaped HTML."""
        head = "".join(f"<th>{h}</th>" for h in headers)
        body = "\n".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
        return f"<table class='{cls}'><thead><tr>{head}</tr></thead><tbody>\n{body}\n</tbody></table>"

    def _top(self, section, key, line):
        """Remember one row for the Top findings page: key sorts the rows
        of a section (lowest first), line is the HTML shown."""
        self.top_rows.setdefault(section, []).append((key, line))

    def _kept(self, verse, start, end):
        """Translations with no reading at the chosen level over any of the
        tokens start..end: they keep the KJV's meaning there."""
        changed = set()
        for g in verse.groups:
            if g.start < end and start < g.end:
                changed |= g.codes
        return verse.present - changed - {self.book.base}

    # ------------------------------------------------------- 2. outvoted

    def outvoted(self):
        """Places where fewer than kjv_kept_below of the compared
        translations keep the KJV's meaning.

        Groups are taken largest first; a group that overlaps a place
        already listed is shown in that row instead of a row of its own, so
        each place is listed once with its main readings.
        """
        rows = []
        repeats = defaultdict(list)     # (stemmed KJV, stemmed reading) -> [refs]
        below = self.s["kjv_kept_below"]
        for verse in self.book.verses:
            if not verse.compared:
                continue
            places = []     # [start, end, groups]
            for g in sorted(verse.groups, key=lambda g: -len(g.codes)):
                for place in places:
                    if g.start < place[1] and place[0] < g.end:
                        place[2].append(g)
                        break
                else:
                    places.append([g.start, g.end, [g]])
            for start, end, groups in places:
                kept = self._kept(verse, start, end)
                if len(kept) / verse.compared >= below:
                    continue
                main = groups[0]
                repeats[(_stems(main.lemma), main.key)].append((verse.ref, main.lemma, main.shown()))
                readings = "<br>".join(
                    f"<b>{_esc(g.shown())}</b> <span class='sig'>{len(g.codes)}:"
                    f" {_esc(self.book.sigla(g.codes))}</span>"
                    for g in groups[:3] if len(g.codes) >= 2 or g is main)
                swap = self._is_word_swap(verse, main)
                rows.append((verse.chapter, verse.verse, start, [
                    _esc(verse.ref), _esc(main.lemma), readings,
                    f"{len(kept)}/{verse.compared}",
                    f"<span class='sig'>{_esc(self.book.sigla(kept)) or '(none)'}</span>"], swap))
                if not swap:
                    self._top("outvoted", (len(kept) / verse.compared, -len(main.codes)),
                              f"{_esc(verse.ref)} {_esc(main.lemma)}] <b>{_esc(main.shown())}</b>"
                              f" <span class='sub'>({len(main.codes)} translations; {len(kept)} of"
                              f" {verse.compared} keep the KJV)</span>")
        rows.sort(key=lambda r: r[:3])
        sense = [r[3] for r in rows if not r[4]]
        vocabulary = [r[3] for r in rows if r[4]]
        intro = (f"<p>Places where fewer than {below:.0%} of the translations compared in the"
                 f" verse keep the KJV's meaning (no reading at level {self.book.level} there)."
                 " The main readings of the others are listed with how many share each"
                 " (readings of one translation only are left out, except the first). They"
                 " are split in two. <b>Sense changes</b> add, drop or restructure words"
                 " (Surely] Nay but; ears] among the ears). <b>Vocabulary updates</b> swap"
                 " one KJV word for another with everything else the same (corn] grain;"
                 " tarry] wait); they are listed closed below.</p>")
        if not rows:
            return intro + "<p class='none'>None in this range.</p>"
        # The same change outvoting the KJV in several verses ("Adam] the
        # man") is summed up first, most frequent first.
        common = sorted((found for found in repeats.values() if len(found) >= 2),
                        key=lambda found: -len(found))[:15]
        summary = ""
        if common:
            summary = ("<p class='sub'>Changes that come back most often:</p><ul>"
                       + "".join(f"<li>{_esc(f[0][1])}] <b>{_esc(f[0][2])}</b> \u00d7{len(f)}"
                                 f" <span class='sub'>({_esc(', '.join(r for r, _, _ in f[:12]))}"
                                 + (", ..." if len(f) > 12 else "") + ")</span></li>"
                                 for f in common) + "</ul>")
        headers = ["Ref", "KJV", "Readings", "Keep KJV", "Who keeps it"]
        out = intro + f"<h4>Sense changes ({len(sense)})</h4>"
        out += self._table(headers, sense) if sense else "<p class='none'>None.</p>"
        if vocabulary:
            out += (f"<details><summary>Vocabulary updates ({len(vocabulary)})</summary>"
                    + summary + self._table(headers, vocabulary) + "</details>")
        return out

    def _is_word_swap(self, verse, group):
        """True when the group's reading only updates the KJV's vocabulary,
        keeping every small word as it was:

        * one content word for another ("corn] grain", "Turn again] Go
          back", since particles go with their verb);
        * the KJV word kept with one content word added to name it in
          modern terms ("floor] threshing floor");
        * an old interjection replaced ("Go to] Come").

        Everything else (words dropped, small words added or changed, as in
        "ears] among the ears", or om.) is a sense change."""
        if not group.wording:
            return False

        def split(words):
            text = " ".join(ARCHAIC_WORDS.get(w, w) for w in words)
            # Old interjections are one word whatever their parts.
            for phrase, joined in OLD_INTERJECTIONS.items():
                text = re.sub(rf"\b{phrase}\b", joined, text)
            words = text.split()
            content = [w for w in words if w not in FUNCTION_WORDS and w not in PARTICLES]
            small = sorted(w for w in words if w in FUNCTION_WORDS)
            return content, small

        kjv_content, kjv_small = split(verse.norms[group.start:group.end])
        new_content, new_small = split(re.findall(r"[a-z']+", group.wording.lower()))
        if kjv_small != new_small or not kjv_content:
            return False
        if len(kjv_content) == 1 and len(new_content) == 1:
            return True
        # "floor] threshing floor": every KJV word kept, one word added.
        kept = [LevelClassifier._stem(w) for w in kjv_content]
        new = [LevelClassifier._stem(w) for w in new_content]
        return len(new) == len(kept) + 1 and not (Counter(kept) - Counter(new))

    # ------------------------------------------------- 3. literal breaks

    def literal_breaks(self):
        """Groups with literal_min or more literal translations and at most
        literal_max_others others, ranked by how often the same change
        (same stemmed KJV words, same stemmed reading) comes back."""
        literal = set(self.literal)
        readable = set(self.readable)
        patterns = defaultdict(list)    # key -> [(verse, group)]
        skipped_small = skipped_old = 0
        for verse in self.book.verses:
            for g in verse.groups:
                lit = g.codes & literal
                # Only readable translations count against a literal break;
                # the Greek/Latin group often reads literally as well.
                others = g.codes & readable
                if len(lit) < self.s["literal_min"] or len(others) > self.s["literal_max_others"]:
                    continue
                if not self._has_key_word(verse, g.start, g.end):
                    skipped_small += 1
                    continue
                if _old_words(g.wording) > _old_words(g.lemma):
                    skipped_old += 1
                    continue
                patterns[(_stems(g.lemma), g.key)].append((verse, g))
        intro = (f"<p>Readings shared by at least {self.s['literal_min']} of the literal group"
                 f" ({_esc(' '.join(self.literal))}) and by no more than"
                 f" {self.s['literal_max_others']} readable translation(s); the Greek/Latin"
                 " group may share it too. Only changes to a word with its own Strong's number"
                 " (a noun, verb or adjective, not a small word or words such as why and"
                 " then) are kept, and readings with more old words than the KJV (Why]"
                 " Wherefore) are left out as style. The same change found in several verses is"
                 " listed once, with the count first. The last but one column lists every other"
                 " translation with the reading.</p>"
                 f"<p class='sub'>Left out: {skipped_small} change(s) to small words only and"
                 f" {skipped_old} more old-fashioned than the KJV.</p>")
        if not patterns:
            return intro + "<p class='none'>None in this range.</p>"
        ranked = sorted(patterns.values(),
                        key=lambda found: (-len(found), found[0][0].chapter, found[0][0].verse))
        rows = []
        for found in ranked:
            verse, g = found[0]
            lit_codes = set().union(*(x.codes & literal for _, x in found))
            other_codes = set().union(*(x.codes - literal for _, x in found))
            rows.append([
                str(len(found)), _esc(g.lemma), f"<b>{_esc(g.shown())}</b>",
                f"<span class='sig'>{_esc(self.book.sigla(lit_codes))}</span>",
                f"<span class='sig'>{_esc(self.book.sigla(other_codes))}</span>",
                _esc(", ".join(v.ref for v, _ in found))])
        return intro + self._table(
            ["Times", "KJV", "Literal reading", "Literal", "Others with it", "Refs"], rows)

    @staticmethod
    def _has_key_word(verse, start, end):
        """True when tokens start..end hold a KJV word with a Strong's number
        that is a content word and not one of STYLE_WORDS."""
        for _num, tokens, _morph in verse.strongs:
            for t in tokens:
                if start <= t < end:
                    w = ARCHAIC_WORDS.get(verse.norms[t], verse.norms[t])
                    if w not in FUNCTION_WORDS and w not in STYLE_WORDS:
                        return True
        return False

    # --------------------------------------------- 4. key word consistency (helpers)

    @staticmethod
    def _content_stems(words):
        """Stemmed content words of compare forms (thee -> you first), so
        forms of one root give the same words."""
        out = []
        for w in words:
            w = ARCHAIC_WORDS.get(w, w)
            w = EXTRA_ROOTS.get(w, w)
            if w.endswith("men") and len(w) > 4:
                w = w[:-3] + "man"      # kinsmen -> kinsman, women -> woman
            # Particles are part of the verb's form, not a new word: "went
            # forth", "wept again" and "left off" are go, weep and leave.
            if w and w not in FUNCTION_WORDS and w not in PARTICLES:
                out.append(LevelClassifier._stem(w))
        return out

    def _rendering(self, verse, code, tokens):
        """How one translation renders the KJV phrase at token indexes tokens.

        Returns (key, label): key compares renderings (sorted stemmed
        content words), label is what is printed. The KJV row uses the
        KJV's printed words. A translation with no reading over the phrase
        at the chosen level keeps the KJV's compare form. Otherwise the
        narrowest reading over the phrase is used, without the content words
        it shares with the other KJV words of its part ("his wing" for "thy
        skirt" gives "wing"), and with any words of the phrase the reading
        does not cover put back around it.
        """
        stem_words = self._content_stems
        first, last = tokens[0], tokens[-1]
        if code == self.book.base:
            printed = [_letters(w) for w in
                       verse.raw[verse.raw_index[first]:verse.raw_index[last] + 1]]
            printed = [w for w in printed if w]
            label = " ".join(printed)
            return tuple(sorted(stem_words(printed))) or ("~" + label,), label
        norms = [verse.norms[t] for t in tokens]
        if not stem_words(norms):
            # The phrase became small words when an idiom was replaced
            # ("kinsman" -> "you"); use the printed word instead.
            norms = [_letters(verse.word_at(t)) for t in tokens]
        label = " ".join(norms)
        same = (tuple(sorted(stem_words(norms))) or ("~" + label,), label)
        covering = [r for r in verse.readings.get(code, [])
                    if r.start <= last and first < r.end and r.level <= self.book.level]
        if not covering:
            return same
        r = min(covering, key=lambda r: (r.end - r.start, r.start))
        if r.end - r.start > WIDE_SPAN:
            return ("(reworded)",), "(long rewording)"
        before = [verse.norms[t] for t in tokens if t < r.start]
        after = [verse.norms[t] for t in tokens if t >= r.end]
        if not r.display and not before and not after:
            return ("om.",), "om."
        others = {LevelClassifier._stem(verse.norms[i]) for i in range(r.start, r.end)
                  if i not in tokens}
        content = [w for w in stem_words(r.norm.split()) if w not in others]
        content += stem_words(before) + stem_words(after)
        label = " ".join(before + ([r.display] if r.display else []) + after)
        return tuple(sorted(content)) or ("~" + label.lower(),), label

    @staticmethod
    def _score(keys):
        """(most common key, its uses, uses counted) for one translation.

        A long rewording, and a reading with no content word of its own for
        the phrase (key starting with "~", usually a cut in the wrong
        place), say nothing about the word chosen, so they are not counted.
        A reading that holds the most common rendering plus words of its
        neighbours ("field which was our brother's ... field") counts as
        that rendering.
        """
        known = Counter({k: n for k, n in keys.items()
                         if k != ("(reworded)",) and not k[0].startswith("~")})
        if not known:
            return None, 0, 0
        top_key = known.most_common(1)[0][0]
        top = sum(n for k, n in known.items() if Evaluation._covers(top_key, k))
        return top_key, top, sum(known.values())

    @staticmethod
    def _covers(top_key, key):
        """True when key holds every word of top_key, a word counting as
        held when one starts with the other (3 letters at least): six and
        sixteen, gold and golden, reap and reapers are one word here, while
        man and woman are not."""
        for w in top_key:
            if not any(x == w or (min(len(x), len(w)) >= 3 and (x.startswith(w) or w.startswith(x)))
                       for x in key):
                return False
        return True

    def _keyword_data(self):
        """Renderings of every Strong's number used twice or more.

        Returns a list of dicts with: num, found [(verse, tokens)], kjv
        (Counter of KJV words), rows {code: (Counter of keys, {key:
        Counter of labels})}, cons {code: (top uses, uses)} and mean (the
        average consistency of the translations other than the KJV). Names,
        God and Lord, and numbers behind small words only are left out.
        Cached, since two sections use it.
        """
        if hasattr(self, "_kw_cache"):
            return self._kw_cache
        occurrences = defaultdict(list)     # Strong's number -> [(verse, tokens)]
        # A verb doubled for emphasis ("let fall ... of purpose") is one
        # Hebrew idiom; its two KJV words are not an echo (from echoes.db).
        doubled = self.echo_db.doubled_verbs(self.book.name) if self.echo_db.found else set()
        for verse in self.book.verses:
            for num, tokens, _morph in verse.strongs:
                if (verse.chapter, verse.verse, num) in doubled:
                    continue
                occurrences[num].append((verse, tokens))

        def is_name(found):
            """Most KJV words for the number are capitalized and not the
            first word of the verse (names, and God / Lord)."""
            caps = sum(1 for v, t in found
                       if _capitalized(v.word_at(t[0])) and v.raw_index[t[0]] > 0)
            return caps * 2 >= len(found)

        data = []
        for num, found in occurrences.items():
            if len(found) < 2 or is_name(found):
                continue
            if all(not self._content_stems([v.norms[i] for i in t]) for v, t in found):
                continue
            rows, cons = {}, {}
            for code in self.book.translations:
                keys = Counter()
                labels = defaultdict(Counter)
                for verse, tokens in found:
                    if code not in verse.present:
                        continue
                    key, label = self._rendering(verse, code, tokens)
                    keys[key] += 1
                    labels[key][label] += 1
                if not keys:
                    continue
                rows[code] = (keys, labels)
                top_key, top, uses = self._score(keys)
                if uses:
                    cons[code] = (top, uses)
            others = [t / u for c, (t, u) in cons.items() if c != self.book.base]
            # The KJV's own words with their counts ("kinsman" 9, "redeem" 8).
            kjv = Counter()
            if self.book.base in rows:
                keys, labels = rows[self.book.base]
                for k, n in keys.items():
                    kjv[labels[k].most_common(1)[0][0]] += n
            data.append({"num": num, "found": found, "rows": rows, "cons": cons, "kjv": kjv,
                         "mean": sum(others) / len(others) if others else 1.0})
        self._kw_cache = data
        return data

    def _refs(self, found):
        return ", ".join(sorted({v.ref for v, _ in found}, key=self._ref_key))

    # --------------------------------------------- 1. hidden echoes

    def echoes(self):
        """Hebrew or Greek words used twice or more where the KJV varies its
        English, with the translations that keep one word throughout."""
        base = self.book.base
        rows = []
        notes = self.s.get("strongs_notes", {})
        self.echo_rows = []     # for the Top findings page
        self.echo_list = []     # for the JSON export (see export_echoes)
        for d in self._keyword_data():
            kjv_keys, kjv_labels = d["rows"].get(base, (Counter(), {}))
            # The KJV varies when it fails the same test a keeper passes:
            # forms of one root, and a word plus its neighbours, count as
            # the same word.
            kjv_main, kjv_top, kjv_uses = self._score(kjv_keys)
            if kjv_main is None or kjv_top == kjv_uses:
                continue        # the KJV already uses one word
            # Numbers (six / sixteen, seven / seventeenth) are not echoes.
            kjv_words = [w for k in kjv_labels.values() for label in k for w in label.split()]
            if kjv_words and all(_is_number(w) or w.lower() in FUNCTION_WORDS for w in kjv_words):
                continue
            off_main = kjv_uses - kjv_top
            keepers = defaultdict(list)     # label -> codes
            nearly = []
            for code, (keys, labels) in d["rows"].items():
                if code == base:
                    continue
                top_key, top, uses = self._score(keys)
                if top_key is None or top_key == ("om.",):
                    continue
                label = labels[top_key].most_common(1)[0][0]
                if uses >= 2 and top == uses:
                    keepers[label].append(code)
                elif uses >= 3 and top == uses - 1:
                    nearly.append(f"{code} ({label})")
            # Which KJV word is used where.
            where = defaultdict(list)
            for verse, tokens in d["found"]:
                where[self._rendering(verse, base, tokens)[1]].append(verse.ref)
            kjv_text = "; ".join(f"<b>{_esc(w)}</b> {_esc(', '.join(refs))}"
                                 for w, refs in sorted(where.items(), key=lambda x: -len(x[1])))
            keep_text = "<br>".join(
                f"<b>{_esc(label)}</b> <span class='sig'>{_esc(self.book.sigla(codes))}</span>"
                for label, codes in sorted(keepers.items(), key=lambda x: -len(x[1]))) or "none"
            n_keep = sum(len(c) for c in keepers.values())
            note = notes.get(d["num"], "")
            num_cell = (_esc(self.lexicon.describe(d["num"]))
                        + (f"<br><span class='warn'>{_esc(note)}</span>" if note else ""))
            order = (-off_main, -len(d["found"]), -n_keep, d["num"])
            rows.append((order, n_keep, [
                num_cell, str(len(d["found"])), str(off_main), kjv_text, keep_text,
                _esc(", ".join(nearly)) or "-"]))
            self.echo_list.append((order, {
                "strongs": d["num"], "uses": len(d["found"]), "kjv_off_main": off_main,
                "kjv": {w: refs for w, refs in where.items()},
                "keep_one_word": {label: sorted(codes) for label, codes in keepers.items()},
                "all_but_once": nearly, "note": note}))
            # For the Top findings page.
            self.echo_rows.append({
                "num": d["num"], "uses": len(d["found"]), "off": off_main, "keep": n_keep,
                "note": note, "kjv": where,
                "chapters": len({v.chapter for v, _ in d["found"]}),
                "keepers": {label: codes for label, codes in keepers.items()}})
        rows.sort(key=lambda r: r[0])
        self.echo_list = [e for _, e in sorted(self.echo_list, key=lambda e: e[0])]
        lost = [r[2] for r in rows if r[1] == 0]
        kept = [r[2] for r in rows if r[1] > 0]
        intro = (
            "<p>Hebrew or Greek words (Strong's numbers) used at least twice in the range where"
            " the KJV uses more than one English word, so a reader of the KJV does not see"
            " that the same word comes back. The fourth column lists the translations that"
            " keep one English word every time (grouped by that word); the last lists those"
            " that keep it every time but one. Forms of one root (go / went / goest, wept /"
            " wept again) count as one word, for the KJV and for the others. Long rewordings"
            " and readings cut in the wrong place are not counted against a translation."
            " Rows are sorted by the third column, the number of uses where the KJV leaves"
            " its main word. A note marks a number that may stand for two Hebrew words"
            " (strongs_notes in evaluate_groups.json). A"
            " new translation can use this list to keep the echoes the original makes.</p>"
            "<p>The first table holds the echoes <b>every</b> translation loses (no one keeps"
            " one word throughout): chayil in Ruth, Boaz's “wealth” (2:1), Ruth the “virtuous”"
            " woman (3:11) and “do worthily” (4:11). These matter most, since no translation"
            " shows the reader the link. The second table holds those at least one translation"
            " keeps.</p>")
        if not rows:
            return intro + "<p class='none'>None in this range.</p>"
        headers = ["Strong's", "Uses", "KJV off its main word", "KJV words and where",
                   "Keep one word", "All but once"]
        out = intro
        out += f"<h4>Lost by every translation ({len(lost)})</h4>"
        out += self._table(headers, lost) if lost else "<p class='none'>None.</p>"
        out += f"<h4>Kept by at least one translation ({len(kept)})</h4>"
        out += self._table(headers, kept) if kept else "<p class='none'>None.</p>"
        return out

    # --------------------------------------------- 2. false echoes

    def _main_key(self, code, occurrences):
        """(main key, label) of one translation over a list of (verse,
        tokens), or (None, '') when it has no text there or only rewordings."""
        keys = Counter()
        labels = defaultdict(Counter)
        for verse, tokens in occurrences:
            if code != self.book.base and code not in verse.present:
                continue
            key, label = self._rendering(verse, code, tokens)
            keys[key] += 1
            labels[key][label] += 1
        top_key, _top, _uses = self._score(keys)
        if top_key is None:
            return None, ""
        return top_key, labels[top_key].most_common(1)[0][0]

    def false_echoes(self):
        """One KJV word standing for two or more different Hebrew or Greek
        words, so a KJV reader takes them for one word.

        The KJV words are grouped by their stemmed form ("kinsman" and
        "kinsmen" together). Names, small words and phrases of more than one
        content word are left out, and so are Strong's numbers the lexicon
        links by derivation (H1350 go'el and H1353 ge'ullah are one word).
        For each case the translations that use different main words for
        the different numbers are listed: they keep the words apart.
        """
        base = self.book.base
        by_word = defaultdict(lambda: defaultdict(list))    # KJV key -> number -> [(verse, tokens)]
        labels = defaultdict(Counter)
        for verse in self.book.verses:
            for num, tokens, _morph in verse.strongs:
                first = verse.word_at(tokens[0])
                if _capitalized(first) and verse.raw_index[tokens[0]] > 0:
                    continue        # a name
                key, label = self._rendering(verse, base, tokens)
                if len(key) != 1 or key[0].startswith("~"):
                    continue        # small words only, or a phrase
                by_word[key][num].append((verse, tokens))
                labels[key][label] += 1
        rows = []
        for key, numbers in by_word.items():
            # Numbers the lexicon joins by derivation are one word.
            families = defaultdict(list)
            for num in numbers:
                families[self.lexicon.family(num)].append(num)
            if len(families) < 2:
                continue
            # One representative group per family: all its occurrences.
            groups = []
            for nums in families.values():
                occ = [o for n in nums for o in numbers[n]]
                groups.append((sorted(nums), occ))
            groups.sort(key=lambda g: -len(g[1]))
            apart = []
            for code in self.book.translations[1:]:
                mains = [self._main_key(code, occ) for _, occ in groups]
                # Leaving a word out does not keep it apart from another.
                if any(k is None or k == ("om.",) for k, _ in mains):
                    continue
                if len({k for k, _ in mains}) == len(mains):
                    apart.append((code, " / ".join(label for _, label in mains)))
            word = labels[key].most_common(1)[0][0]
            cells = "<br>".join(
                f"<b>{_esc(', '.join(self.lexicon.describe(n) for n in nums))}</b>"
                f" <span class='sub'>{_esc(self._refs(occ))}</span>" for nums, occ in groups)
            # Group translations that use the same pair of words.
            same = defaultdict(list)
            for code, words in apart:
                same[words].append(code)
            apart_text = "<br>".join(
                f"{_esc(words)} <span class='sig'>{_esc(self.book.sigla(codes))}</span>"
                for words, codes in sorted(same.items(), key=lambda x: -len(x[1])))
            smallest = min(len(occ) for _, occ in groups)
            rows.append(((-len(apart), -smallest, word), [
                f"<b>{_esc(word)}</b>", cells, apart_text or "(none)"]))
            self._top("false", (-len(apart), -smallest, word),
                      f"KJV <b>{_esc(word)}</b> for " + cells.replace("<br>", "; ")
                      + (f". Kept apart by {_esc(self.book.sigla([c for c, _ in apart]))}"
                         if apart else ". No translation keeps them apart"))
        rows.sort(key=lambda r: r[0])
        intro = (
            "<p>One English word in the KJV for two or more different Hebrew or Greek words"
            " (Strong's numbers), so a KJV reader thinks they are the same word. Names, small"
            " words and numbers that the lexicon links as forms of one word are left out. The"
            " last column lists the translations that keep the words apart with different"
            " English words, grouped by the words they use. Rows with the most such"
            " translations come first.</p>")
        if not self.lexicon.found:
            intro += (f"<p class='warn'>The Strong's lexicon was not found at {_esc(self.lexicon.path)},"
                      " so numbers that are forms of one word are not joined. Set"
                      " strongs_lexicon in evaluate_groups.json.</p>")
        if not rows:
            return intro + "<p class='none'>None in this range.</p>"
        return intro + self._table(["KJV word", "Hebrew / Greek words and where",
                                    "Kept apart by"], [r[1] for r in rows])

    # --------------------------------------------- 3. echoes the KJV keeps

    def kept_echoes(self):
        """Strong's numbers used twice or more that the KJV renders with one
        English word every time.

        Two lists: words other translations split (a translation splits a
        word when it also uses another short rendering that is not the same
        word: "today" for "day", a long rewording or a reading cut in the
        wrong place do not count), and, closed, words almost everyone keeps
        as the KJV does (Ruth 1:21 and 3:17 "empty"), sorted so the echoes
        that reach across chapters come first.
        """
        base = self.book.base
        split_rows, kept_rows = [], []
        for d in self._keyword_data():
            kjv_keys, kjv_labels = d["rows"].get(base, (Counter(), {}))
            kjv_main, kjv_top, kjv_uses = self._score(kjv_keys)
            if kjv_main is None or kjv_top != kjv_uses or kjv_uses < 2:
                continue        # the KJV varies, or has too few uses
            kjv_word = kjv_labels[kjv_main].most_common(1)[0][0]
            splitters = []
            for code, (keys, labels) in d["rows"].items():
                if code == base:
                    continue
                top_key, _top, _uses = self._score(keys)
                if top_key is None:
                    continue
                main_words = set(top_key)
                others = []
                for k, n in keys.most_common():
                    label = labels[k].most_common(1)[0][0]
                    if (k == top_key or k == ("(reworded)",) or k[0].startswith("~")
                            or k == ("om.",) or len(label.split()) > 3
                            or any(m in w or w in m for w in k for m in main_words)):
                        continue
                    others.append(f"{label} \u00d7{n}")
                if others:
                    main_label = labels[top_key].most_common(1)[0][0]
                    splitters.append(f"<b>{_esc(code)}</b> {_esc(main_label)},"
                                     f" also {_esc(', '.join(others))}")
            chapters = len({v.chapter for v, _ in d["found"]})
            name = _esc(self.lexicon.describe(d["num"]) if self.lexicon.found else d["num"])
            if len(splitters) >= self.s["kept_echo_min_splitters"]:
                self._top("kept", (0, -len(splitters), -len(d["found"])),
                          f"{name}: KJV <b>{_esc(kjv_word)}</b> every time"
                          f" ({_esc(self._refs(d['found']))}); {len(splitters)} translations split it")
                split_rows.append(((-len(splitters), -len(d["found"]), d["num"]), [
                    name, str(len(d["found"])), f"<b>{_esc(kjv_word)}</b>",
                    _esc(self._refs(d["found"])), str(len(splitters)), "<br>".join(splitters)]))
            else:
                if chapters > 1:
                    self._top("kept", (1, -chapters, -len(d["found"])),
                              f"{name}: KJV <b>{_esc(kjv_word)}</b> every time"
                              f" ({_esc(self._refs(d['found']))}); kept by (almost) everyone")
                kept_rows.append(((-chapters, -len(d["found"]), d["num"]), [
                    name, str(len(d["found"])), f"<b>{_esc(kjv_word)}</b>",
                    _esc(self._refs(d["found"])),
                    "<br>".join(splitters) or "-"]))
        split_rows.sort(key=lambda r: r[0])
        kept_rows.sort(key=lambda r: r[0])
        intro = (
            "<p>The other way round from hidden echoes: Hebrew or Greek words used at least"
            " twice that the KJV renders with one English word every time, so the KJV keeps"
            " the echo. The first table lists the words that at least"
            f" {self.s['kept_echo_min_splitters']} translations split (use another short word"
            " for some uses), those split by the most first. The closed list below holds the"
            " words that (almost) every translation keeps as the KJV does, with the echoes"
            " that reach across the most chapters first.</p>")
        out = intro + f"<h4>Split by other translations ({len(split_rows)})</h4>"
        out += (self._table(["Strong's", "Uses", "KJV word", "Where", "Split by",
                             "How they split it"], [r[1] for r in split_rows])
                if split_rows else "<p class='none'>None.</p>")
        if kept_rows:
            out += (f"<details><summary>Kept by (almost) everyone ({len(kept_rows)})</summary>"
                    + self._table(["Strong's", "Uses", "KJV word", "Where", "Split by"],
                                  [r[1] for r in kept_rows]) + "</details>")
        return out

    # --------------------------------------------- 4. key word consistency

    def key_words(self):
        """Returns (HTML for the key word tables, {code: (top uses, all uses)}).

        Key words are ranked by how much the translations disagree (lowest
        average consistency first), so the words a translator has to decide
        on come before common words such as "said".
        """
        chosen = [d for d in self._keyword_data()
                  if len(d["found"]) >= self.s["key_word_min_count"]]
        chosen.sort(key=lambda d: (d["mean"], -len(d["found"]), d["num"]))
        chosen = chosen[: self.s["key_words"]]

        totals = defaultdict(lambda: [0, 0])    # code -> [top count, uses]
        blocks = []
        for d in chosen:
            found = d["found"]
            heading = (f"{_esc(d['num'])} <span class='sub'>({len(found)} times; average"
                       f" consistency {d['mean']:.0%}; KJV: "
                       + ", ".join(f"{_esc(w)} ×{n}" for w, n in d["kjv"].most_common())
                       + f"; at {_esc(self._refs(found))})</span>")
            rows = []
            for code in self.book.translations:
                if code not in d["rows"]:
                    continue
                keys, labels = d["rows"][code]
                top, uses = d["cons"].get(code, (0, 0))
                totals[code][0] += top
                totals[code][1] += uses
                shown = ", ".join(f"{_esc(labels[k].most_common(1)[0][0])} ×{n}"
                                  for k, n in keys.most_common())
                rows.append([f"<b>{_esc(code)}</b>", shown,
                             f"{top / uses:.0%}" if uses else "-"])
            blocks.append(f"<h4>{heading}</h4>" + self._table(
                ["Translation", "Renderings", "Consistency"], rows, "kw"))
        intro = (
            "<p>Key words are Strong's numbers that occur at least"
            f" {self.s['key_word_min_count']} times in the range (at most {self.s['key_words']}"
            " are listed). They are ranked by how much the translations disagree: the lowest"
            " average consistency comes first. Names, God and Lord, and numbers behind small"
            " words only are left out. Strong's numbers cover the whole KJV phrase (“sat"
            " down”, “mother in law”). A translation's rendering is its reading"
            f" over the phrase at level {self.book.level}, or the KJV phrase when it has none"
            " there. Renderings that share stemmed content words count as one. Consistency is"
            " the share of uses that take the most common rendering (long rewordings are not"
            " counted), so 100% means one English word throughout. The KJV row shows the KJV's"
            " printed words; the other rows use the compare form (modern spelling, and idioms"
            " such as “do the part of a kinsman” read as “redeem”). A reading"
            " over several KJV words includes the renderings of its neighbours, so treat long"
            " labels as rough.</p>"
            f"<p class='sub'>Strong's numbers placed on KJV words: {self.book.strongs_found:,} of"
            f" {self.book.strongs_total:,}"
            + (f" ({self.book.strongs_found / self.book.strongs_total:.1%})" if self.book.strongs_total else "")
            + ". The rest are on joined or missing words and are skipped.</p>")
        if not chosen:
            return intro + "<p class='none'>No key words in this range.</p>", totals
        summary_rows = sorted(
            ([f"<b>{_esc(c)}</b>", f"{t[0] / t[1]:.0%}", f"{t[1]:,}"] for c, t in totals.items() if t[1]),
            key=lambda r: -float(r[1].rstrip("%")))
        summary = ("<h4>Overall consistency over these key words</h4>"
                   + self._table(["Translation", "Consistency", "Uses"], summary_rows, "narrow"))
        return intro + summary + "\n".join(blocks), totals

    @staticmethod
    def _ref_key(ref):
        """Sort key for "3:12"."""
        a, b = ref.split(":")
        return int(a), int(b)

    # ------------------------------------------------- 5. profiles

    def profiles(self, consistency):
        """One block per translation (the KJV itself is skipped)."""
        book = self.book
        literal, greek_latin, readable = set(self.literal), set(self.greek_latin), set(self.readable)
        # Group memberships per translation, for agreement between pairs.
        member = defaultdict(set)
        for verse in book.verses:
            for gi, g in enumerate(verse.groups):
                for c in g.codes:
                    member[c].add((verse.id, gi))
        blocks = []
        summary = []
        entries = []    # one per translation, merged below
        for code in book.translations[1:]:
            verses = [v for v in book.verses if code in v.present]
            if not verses:
                continue
            units = sum(len(v.units) for v in verses)
            changed_units = set()
            quiet_verses = 0
            per_level = Counter()
            omitted = Counter()
            added = 0
            for v in verses:
                verse_changed = False
                for r in v.readings.get(code, []):
                    per_level[r.level] += 1
                    if r.level <= book.level:
                        changed_units.add(r.unit_id)
                        verse_changed = True
                    if not r.display:
                        omitted[r.level] += 1
                    else:
                        base = v.norms[r.start:r.end]
                        words = r.norm.split()
                        # An addition keeps every KJV word of its part, in
                        # order, and has more besides.
                        it = iter(words)
                        if len(words) > len(base) and all(w in it for w in base):
                            added += 1
                if not verse_changed:
                    quiet_verses += 1
            agree = 1 - len(changed_units) / units if units else 1.0

            # Groups (level book.level) this translation belongs to.
            mine = [(v, g) for v in verses for g in v.groups if code in g.codes]
            # A solo reading is held by this translation alone, or only by
            # its own family (NHE, NHJ and NHM always agree with each other).
            family = next((m for m in book.families.values() if code in m), {code})
            solo = [(v, g) for v, g in mine if g.codes <= family]
            sides = {}
            for name, grp in (("literal", literal), ("Greek/Latin", greek_latin),
                              ("readable", readable)):
                others = grp - {code}
                if others and mine:
                    sides[name] = sum(1 for _, g in mine if g.codes & others) / len(mine)
            # Partners by Jaccard overlap of group memberships, counted only
            # in verses both translations have.
            partners = []
            mine_set = member[code]
            for other in book.translations[1:]:
                if other == code:
                    continue
                both = {v.id for v in verses if other in v.present}
                a = {m for m in mine_set if m[0] in both}
                b = {m for m in member[other] if m[0] in both}
                if a or b:
                    partners.append((len(a & b) / len(a | b), other))
            partners.sort(reverse=True)
            # Changes made again and again (same stemmed KJV words, same
            # stemmed reading), most frequent first.
            habits = Counter()
            habit_text = {}
            for v, g in mine:
                k = (_stems(g.lemma), g.key)
                habits[k] += 1
                habit_text.setdefault(k, (g.lemma, g.shown()))
            repeated = [(n, habit_text[k]) for k, n in habits.most_common(8) if n >= 2]

            group_of = ("literal" if code in literal else "Greek" if code in self.greek
                        else "Latin" if code in self.latin else "readable")
            cons = consistency.get(code)
            cons_text = f"{cons[0] / cons[1]:.0%}" if cons and cons[1] else "n/a"
            cells = [_esc(group_of), str(len(verses)), f"{agree:.0%}",
                     str(per_level[1]), str(per_level[2]), str(per_level[3]),
                     str(sum(omitted.values())), str(added), str(len(solo)), cons_text]
            entries.append({
                "codes": [code], "cells": cells, "family": frozenset(family),
                "facts": [
                    f"Group: {_esc(group_of)}. Verses with text: {len(verses)}.",
                    f"Agreement with the KJV at level {book.level}: {agree:.0%} of the {units:,}"
                    f" places where any translation differs; {quiet_verses} of {len(verses)}"
                    f" verses with no level {book.level} change.",
                    f"Readings: level 1 {per_level[1]}, level 2 {per_level[2]}, level 3"
                    f" {per_level[3]}.",
                    f"Words left out (om.): {sum(omitted.values())} ({omitted[1]} at level 1)."
                    f" Additions (KJV words kept plus more): {added}.",
                    f"Solo readings at level {book.level} (no translation outside its family"
                    f" shares them): {len(solo)}.",
                    "Shares its readings with: " + (", ".join(
                        f"{name} {share:.0%}" for name, share in sides.items()) or "n/a") + ".",
                ],
                "partners": partners, "cons_text": cons_text,
                "repeated": repeated, "solo": solo})

        # Translations of one family with the same numbers in every column
        # (NHE, NHJ and NHM in most books) are shown as one entry.
        merged = []
        for e in entries:
            for m in merged:
                if m["cells"] == e["cells"] and m["family"] == e["family"] and len(e["family"]) > 1:
                    m["codes"].append(e["codes"][0])
                    break
            else:
                merged.append(e)
        for e in merged:
            label = " = ".join(e["codes"])
            anchor = e["codes"][0]
            summary.append([f"<a href='#p-{_esc(anchor)}'><b>{_esc(label)}</b></a>"] + e["cells"])
            same = set(e["codes"])
            partners = [(sc, o) for sc, o in e["partners"] if o not in same]
            facts = list(e["facts"])
            if len(e["codes"]) > 1:
                facts.insert(0, f"{_esc(label)} have the same numbers in every column and are"
                                " shown once.")
            facts.append("Closest translations: " + (", ".join(
                f"{_esc(o)} {sc:.0%}" for sc, o in partners[:4]) or "n/a") + ".")
            facts.append(f"Key word consistency: {e['cons_text']}.")
            extra = ""
            if e["repeated"]:
                extra += ("<p class='sub'>Changes it makes again and again:</p><ul>"
                          + "".join(f"<li>{_esc(l)}] <b>{_esc(r)}</b> \u00d7{n}</li>"
                                    for n, (l, r) in e["repeated"]) + "</ul>")
            if e["solo"]:
                extra += ("<p class='sub'>Solo readings (first 8):</p><ul>"
                          + "".join(f"<li>{_esc(v.ref)} {_esc(g.lemma)}] <b>{_esc(g.shown())}</b></li>"
                                    for v, g in e["solo"][:8]) + "</ul>")
            names = "; ".join(book.names.get(c, c) for c in e["codes"])
            blocks.append(f"<div class='prof' id='p-{_esc(anchor)}'><h4>{_esc(label)}"
                          f" <span class='sub'>{_esc(names)}</span></h4><p>"
                          + "<br>".join(facts) + "</p>" + extra + "</div>")
        intro = (
            "<p>The table compares all translations at a glance; a block for each follows."
            " Agreement counts only the places where some translation differs from the KJV."
            " Om. and additions count stored readings at every level. Whether a habit is one to"
            " follow or to avoid is left to you: the lists show what each translation does,"
            " with examples.</p>")
        table = self._table(
            ["Code", "Group", "Verses", "Agrees", "L1", "L2", "L3", "om.", "Added", "Solo",
             "Key words"], summary, "narrow")
        return intro + table + "\n".join(blocks)

    # ------------------------------------------------- 6. text base

    def text_base(self):
        """Readings that follow the Greek or Latin text.

        Two tables: readings where the Greek (BST) and at least one Latin
        translation (DRC, CPD) agree, which is real evidence of a different
        text, and readings held by the Latin translations alone, which are
        two relatives of one Latin source and are listed closed. In both a
        reading needs greek_latin_min of these translations and at most
        greek_latin_max_others others.
        """
        greek, latin = set(self.greek), set(self.latin)
        both_rows, latin_rows = [], []
        for verse in self.book.verses:
            for g in verse.groups:
                mine = g.codes & (greek | latin)
                others = g.codes - greek - latin
                if (len(mine) < self.s["greek_latin_min"]
                        or len(others) > self.s["greek_latin_max_others"]):
                    continue
                row = [_esc(verse.ref), _esc(g.lemma), f"<b>{_esc(g.shown())}</b>",
                       f"<span class='sig'>{_esc(self.book.sigla(mine))}</span>",
                       f"<span class='sig'>{_esc(self.book.sigla(others))}</span>"]
                if mine & greek and mine & latin:
                    both_rows.append(row)
                elif mine <= latin:
                    latin_rows.append(row)
        intro = (f"<p>Readings shared by at least {self.s['greek_latin_min']} of the translations"
                 f" made from the Greek ({_esc(' '.join(self.greek)) or 'none'}) or the Latin"
                 f" ({_esc(' '.join(self.latin)) or 'none'}) and by no more than"
                 f" {self.s['greek_latin_max_others']} other translation(s). When the Greek and"
                 " the Latin agree against the Hebrew-based translations, they probably"
                 " follow a different text, not a different choice of English, and the reading"
                 " is best recorded as a variant. Ruth 1:21 is an example: the Hebrew"
                 " \u2018anah bi\u2019 (\u201ctestified against me\u201d) has the same"
                 " consonants as a form of the verb \u201cto humble\u201d, and the Greek and"
                 " Latin read it that way (\u201chumbled me\u201d). Readings held only by the"
                 " Latin translations are listed below, closed: those two are close relatives"
                 " of one Latin source, so their agreement is weaker evidence.</p>")
        if len(self.greek_latin) < self.s["greek_latin_min"]:
            return intro + "<p class='none'>Too few of these translations have text in this range.</p>"
        headers = ["Ref", "KJV", "Reading", "Greek/Latin", "Also"]
        out = intro + f"<h4>Greek and Latin together ({len(both_rows)})</h4>"
        out += self._table(headers, both_rows) if both_rows else "<p class='none'>None.</p>"
        if latin_rows:
            out += (f"<details><summary>Latin only ({len(latin_rows)})</summary>"
                    + self._table(headers, latin_rows) + "</details>")
        return out

    # ------------------------------------------------- 7. artifacts

    def artifacts(self):
        """Readings that probably reach into the neighbouring phrase.

        Three signs are checked, on stored readings at every level:
        - edge: the reading ends with the KJV words of its part and has
          extra words before them, at least one of them a content word, and
          the KJV word just before the part ends with phrase punctuation
          ("law; but" read as "goodbye but"). The same is checked the other
          way round at the end of the part, except at the end of the verse,
          where there is no next phrase.
        - capital: the reading has more sentence starts inside it than the
          KJV words of its part. A start is a capitalized word after the
          first (when the same word is written in lower case elsewhere in
          the KJV of the range, so names do not count, and it is not a
          pronoun some translations capitalize for God), or, in the KJV, a
          word after a full stop, question mark or exclamation mark.
          "why] handed Why" and "house] home May" are caught this way, but
          "said, Turn again] replied Go back" is not.
        - sentence end: the KJV words of the part run across the end of a
          sentence ("wroughtest thou? blessed"), so the readings mix two
          sentences.
        """
        lower_words = set()
        for v in self.book.verses:
            lower_words.update(_letters(w) for w in v.raw if w[:1].islower())
        stem = LevelClassifier._stem

        def is_start(word):
            """A capital inside a reading that looks like a sentence start."""
            lw = _letters(word)
            return _capitalized(word) and lw in lower_words and lw not in DEITY_CAPITALS

        def ends_sentence(raw_word):
            word = raw_word.rstrip("’'\"”)")
            return bool(word) and word[-1] in ".?!"

        flagged = {}     # (verse id, start, end, display) -> [verse, reading, codes, reasons]
        for verse in self.book.verses:
            seen = set()
            last_token = len(verse.norms)
            for code, readings in verse.readings.items():
                for r in readings:
                    if id(r) in seen or not r.display:
                        continue
                    seen.add(id(r))
                    reasons = []
                    base = [stem(n) for n in verse.norms[r.start:r.end]]
                    norm_words = r.norm.split()
                    words = [stem(w) for w in norm_words]
                    n = len(base)
                    if n and len(words) > n:
                        extra = norm_words[:-n]
                        if (words[-n:] == base and _ends_phrase(verse.word_before(r.start))
                                and any(w not in FUNCTION_WORDS for w in extra)):
                            reasons.append("extra words before, across \u201c"
                                           + verse.word_before(r.start) + "\u201d")
                        extra = norm_words[n:]
                        if (words[:n] == base and r.end < last_token
                                and _ends_phrase(verse.word_at(r.end - 1))
                                and any(w not in FUNCTION_WORDS for w in extra)):
                            reasons.append("extra words after, across \u201c"
                                           + verse.word_at(r.end - 1) + "\u201d")
                    # Printed KJV words of the part.
                    kjv = verse.raw[verse.raw_index[r.start]:verse.raw_index[r.end - 1] + 1]
                    kjv_starts = sum(1 for k, w in enumerate(kjv[1:], 1)
                                     if is_start(w) or ends_sentence(kjv[k - 1]))
                    shown = r.display.split()
                    starts = [w for w in shown[1:] if is_start(w)]
                    if len(starts) > kjv_starts:
                        reasons.append(f"capital \u201c{starts[0]}\u201d inside the reading")
                    breaks = [w for w in kjv[:-1] if ends_sentence(w)]
                    if breaks:
                        reasons.append(f"KJV words run across a sentence end at \u201c{breaks[0]}\u201d")
                    if reasons:
                        flagged[(verse.id, r.start, r.end, r.display)] = [verse, r, r.codes, reasons]
        items = sorted(flagged.values(), key=lambda x: (x[0].chapter, x[0].verse, x[1].start))
        by_code = Counter(c for _, _, codes, _ in items for c in codes)
        intro = (
            "<p>These readings were probably cut at the wrong place by the comparison: their"
            " first or last words belong to the next phrase, so they say more about the"
            " alignment than about the translation. Treat them with care in the other sections."
            "</p>")
        if not items:
            return intro + "<p class='none'>None found.</p>"
        counts = ("<p class='sub'>Per translation: " + ", ".join(
            f"{_esc(c)} {n}" for c, n in by_code.most_common()) + ".</p>")
        rows = [[_esc(v.ref), _esc(r.lemma), f"<b>{_esc(r.display)}</b>", str(r.level),
                 f"<span class='sig'>{_esc(self.book.sigla(codes))}</span>",
                 _esc("; ".join(reasons))] for v, r, codes, reasons in items]
        headers = ["Ref", "KJV", "Reading", "Level", "Translations", "Why it is suspect"]
        # Only the first rows are shown open; the rest are there for checking.
        out = intro + counts + self._table(headers, rows[:ARTIFACT_ROWS])
        if len(rows) > ARTIFACT_ROWS:
            out += (f"<details><summary>{len(rows) - ARTIFACT_ROWS} more</summary>"
                    + self._table(headers, rows[ARTIFACT_ROWS:]) + "</details>")
        return out

    # ------------------------------------------------- the page

    # ------------------------------------- 10 to 13. echoes.db sections

    def _in_range(self, chapter):
        """True when an English chapter number is in the report's range."""
        chapters = self.book.chapters
        return not chapters or chapters[0] <= chapter <= chapters[1]

    def _verse_at(self, chapter, verse, book=None):
        """The Verse for an English reference, in this book or (with book)
        another one, loaded a chapter at a time; None when it is missing."""
        if book is None or book == self.book.name:
            if not hasattr(self, "_verse_index"):
                self._verse_index = {(v.chapter, v.verse): v for v in self.book.verses}
            found = self._verse_index.get((chapter, verse))
            if found or book is None:
                return found
        key = (book, chapter)
        if key not in self._other_books:
            try:
                other = Book(self.book.db_path, book, (chapter, chapter), self.book.level)
            except SystemExit:
                other = None
            self._other_books[key] = other
        other = self._other_books[key]
        if not other:
            return None
        return next((v for v in other.verses if v.verse == verse), None)

    @staticmethod
    def _tokens_for(verse, numbers):
        """KJV token indexes of the Strong's numbers in a verse, joined, or
        () when the KJV has none of them placed. When a number comes more
        than once, the uses closest together are taken, so "eat ... eat
        ... left" in Ruth 2:14 gives the short phrase, not the whole verse."""
        choices = defaultdict(list)     # number -> [token tuple]
        for num, toks, _morph in verse.strongs:
            if num in numbers:
                choices[num].append(toks)
        if not choices:
            return ()
        lists = list(choices.values())
        combos = 1
        for c in lists:
            combos *= len(c)
        if combos > 200:        # never in practice; keep the first use of each
            lists = [c[:1] for c in lists]
        best = min(product(*lists), key=lambda pick: (
            max(t for toks in pick for t in toks) - min(t for toks in pick for t in toks)))
        return tuple(sorted({t for toks in best for t in toks}))

    def _stem_set(self, verse, code, tokens):
        """The stemmed content words a translation uses over tokens, or None
        for a long rewording, an omission or no text."""
        if code not in verse.present:
            return None
        key, _label = self._rendering(verse, code, tokens)
        if key in (("(reworded)",), ("om.",)) or key[0].startswith("~"):
            return None
        return frozenset(key)

    def _root_consistency(self, uses, code):
        """How well one translation keeps one English word over a list of
        (verse, tokens): (best stem, uses with it, uses counted, label)."""
        stems = Counter()
        counted = 0
        labels = defaultdict(Counter)
        for verse, tokens in uses:
            found = self._stem_set(verse, code, tokens)
            if found is None:
                continue
            counted += 1
            label = self._rendering(verse, code, tokens)[1]
            for st in found:
                stems[st] += 1
                labels[st][label] += 1
        if not counted:
            return None, 0, 0, ""
        best, n = stems.most_common(1)[0]
        return best, n, counted, labels[best].most_common(1)[0][0]

    def _kjv_words(self, uses):
        """The KJV words used over (verse, tokens), with where:
        'return 1:7, 1:8; restorer 4:15'. Each word shows at most max_refs
        references, then how many more ("and 240 more")."""
        where = defaultdict(list)
        for verse, tokens in uses:
            where[self._rendering(verse, self.book.base, tokens)[1]].append(verse.ref)
        limit = self.s["max_refs"]

        def refs_text(refs):
            text = ", ".join(refs[:limit])
            if len(refs) > limit:
                text += f" and {len(refs) - limit} more"
            return text

        return "; ".join(f"<b>{_esc(w)}</b> {_esc(refs_text(refs))}"
                         for w, refs in sorted(where.items(), key=lambda x: -len(x[1])))

    def _keepers(self, uses):
        """Translations (not the KJV) that keep one English word over all
        the uses they render: {label: [codes]}, plus the KJV's (top, uses)."""
        keepers = defaultdict(list)
        kjv = (0, 0)
        for code in self.book.translations:
            best, n, counted, label = self._root_consistency(uses, code)
            if code == self.book.base:
                kjv = (n, counted)
            elif counted >= 2 and n == counted:
                keepers[label].append(code)
        return keepers, kjv

    def _keeper_text(self, keepers):
        return "<br>".join(
            f"<b>{_esc(label)}</b> <span class='sig'>{_esc(self.book.sigla(codes))}</span>"
            for label, codes in sorted(keepers.items(), key=lambda x: -len(x[1]))) or "-"

    def _root_uses(self):
        """echoes.db's root_uses for this book and range, placed on KJV
        tokens: {root_id: [(verse, tokens, strongs)]}, and the count of
        Hebrew words the KJV alignment could not place."""
        if hasattr(self, "_root_uses_cache"):
            return self._root_uses_cache
        by_root = defaultdict(list)
        missed = 0
        per_verse = defaultdict(Counter)    # (chapter, verse) -> Counter of numbers
        roots_of = {}
        for r in self.echo_db.rows(
                "SELECT eng_chapter, eng_verse, strongs, root_id FROM root_uses WHERE book_name = ?",
                (self.book.name,)):
            if self._in_range(r["eng_chapter"]):
                per_verse[(r["eng_chapter"], r["eng_verse"])][r["strongs"]] += 1
                roots_of[r["strongs"]] = r["root_id"]
        placed_uses = []
        for (ch, vs), numbers in per_verse.items():
            verse = self._verse_at(ch, vs)
            for num, count in numbers.items():
                placed = [toks for n, toks, _m in verse.strongs if n == num] if verse else []
                missed += max(count - len(placed), 0)
                placed_uses += [(verse, toks, num) for toks in placed[:count]]
        # Names (Moab, Judah) are not root echoes: a number whose KJV words
        # are mostly capitalized away from the start of the verse is left out.
        caps, total = Counter(), Counter()
        for verse, toks, num in placed_uses:
            total[num] += 1
            if _capitalized(verse.word_at(toks[0])) and verse.raw_index[toks[0]] > 0:
                caps[num] += 1
        for verse, toks, num in placed_uses:
            if caps[num] * 2 < total[num]:
                by_root[roots_of[num]].append((verse, toks, num))
        self._root_uses_cache = (by_root, missed)
        return self._root_uses_cache

    def _unconfirmed(self, root_id):
        """A warning when a root family rests only on Strong's derivations
        (no BDB root confirms it), or ''."""
        if "medium" in self.echo_db.family_confidence(root_id) and \
                "high" not in self.echo_db.family_confidence(root_id):
            return "<br><span class='warn'>root link from Strong's only, unconfirmed</span>"
        return ""

    def _skip_echo_section(self):
        """An explanation when sections 10 to 13 have nothing to read, or ''."""
        if not self.echo_db.found:
            return None
        if not self.echo_db.has_book(self.book.name):
            return (f"<p class='none'>{_esc(str(self.echo_db.path))} has no rows for"
                    f" {_esc(self.book.name)}; build it with: python build_echoes.py --books"
                    f" {_esc(self.book.name)}</p>")
        return ""

    def root_echoes(self):
        """10. Root families (a verb and the nouns made from it) used in the
        range under two or more Strong's numbers, where the KJV changes its
        English word, with the translations that keep one English word."""
        skip = self._skip_echo_section()
        if skip:
            return skip
        by_root, missed = self._root_uses()
        heads = {r["root_id"]: r for r in self.echo_db.rows(
            "SELECT * FROM roots WHERE strongs = root_id"
            " OR strongs IN (SELECT DISTINCT strongs FROM root_uses WHERE book_name = ?)",
            (self.book.name,))}
        # Families too common to notice as an echo (ben and bat, son and
        # daughter; asah, make) are left out. Schema 1 files have no uses
        # column, so nothing is left out for them.
        too_common = {rid for rid, r in heads.items()
                      if (r.get("uses") or 0) > self.s["root_echo_max_family_uses"]}
        # The key words of each chapter in the range (section 11) are
        # followed through the whole range here, wherever they come back.
        key_of = defaultdict(list)      # root_id -> ["ch. 1", ...]
        for k in self.echo_db.rows(
                "SELECT DISTINCT k.root_id, u.eng_chapter FROM keywords k JOIN root_uses u"
                " ON u.book_name = k.book_name AND u.chapter = k.chapter AND u.root_id = k.root_id"
                " WHERE k.book_name = ? AND k.scope = 'chapter' AND k.rank <= ?"
                " ORDER BY u.eng_chapter", (self.book.name, self.s["hebrew_key_words"])):
            if self._in_range(k["eng_chapter"]):
                key_of[k["root_id"]].append(f"ch. {k['eng_chapter']}")
        rows = []
        quiet = 0
        for root_id, found in by_root.items():
            numbers = sorted({n for _v, _t, n in found}, key=lambda x: int(x[1:]))
            chapters = {v.chapter for v, _t, _n in found}
            is_key = root_id in key_of and len(chapters) > 1
            if root_id in too_common:
                continue
            if len(found) < self.s["root_echo_min_uses"] or (len(numbers) < 2 and not is_key):
                continue
            uses = [(v, t) for v, t, _n in found]
            # Numbers (two / second / both) are not echoes, as in section 1;
            # a family counts as numbers when most of its KJV words are.
            kjv_all = [w for v, t in uses for w in self._rendering(v, self.book.base, t)[1].split()
                       if w.lower() not in FUNCTION_WORDS]
            if kjv_all and sum(_is_number(w) for w in kjv_all) * 3 >= len(kjv_all) * 2:
                continue
            keepers, (kjv_top, kjv_uses) = self._keepers(uses)
            if kjv_uses and kjv_top == kjv_uses:
                continue        # the KJV keeps one English word already
            if not keepers and not is_key:
                quiet += 1
                continue
            head = heads.get(root_id, {})
            glosses = ", ".join(f"{n} {self.lexicon.describe(n).split(' ', 1)[-1]}" for n in numbers)
            root_cell = (f"<b>{_esc(head.get('root_headword') or root_id)}</b>"
                         f"<br><span class='sub'>{_esc(glosses)}</span>"
                         + self._unconfirmed(root_id)
                         + (f"<br><span class='warn'>key word of {_esc(', '.join(dict.fromkeys(key_of[root_id])))}"
                            "</span>" if root_id in key_of else ""))
            kjv_words = Counter(self._rendering(v, self.book.base, t)[1] for v, t in uses)
            where = defaultdict(list)
            for v, t in uses:
                where[self._rendering(v, self.book.base, t)[1]].append(v.ref)
            self.root_echo_list.append({
                "root": head.get("root_headword") or root_id, "root_id": root_id,
                "strongs": numbers, "uses": len(found), "kjv_off_main": kjv_uses - kjv_top,
                "kjv": dict(where),
                "keep_one_word": {label: sorted(codes) for label, codes in keepers.items()},
                "key_word_of": list(dict.fromkeys(key_of.get(root_id, []))),
                "confirmed": not self._unconfirmed(root_id)})
            self._top("roots", (-(kjv_uses - kjv_top), -len(found)),
                      f"<b>{_esc(head.get('root_headword') or root_id)}</b> ({_esc(', '.join(numbers))}),"
                      f" {len(found)} uses: KJV "
                      + _esc(", ".join(f"{w} \u00d7{n}" for w, n in kjv_words.most_common(6)))
                      + (f". One word: {_esc('; '.join(f'{l} ({self.book.sigla(c)})' for l, c in keepers.items()))}"
                         if keepers else ". No translation keeps one word"))
            rows.append(((-(kjv_uses - kjv_top), -len(found)), [
                root_cell, str(len(found)), f"{kjv_top} of {kjv_uses}",
                self._kjv_words(uses), self._keeper_text(keepers)]))
        rows.sort(key=lambda r: r[0])
        rows = rows[: self.s["root_echoes"]]
        intro = (
            "<p>Section 1 follows one Strong's number at a time. This section joins the numbers"
            " that share a Hebrew root: a verb and the nouns made from it (go'el, the kinsman,"
            " and ge'ullah, the right of redemption). It lists root families used at least"
            f" {self.s['root_echo_min_uses']} times under two or more numbers where the KJV"
            " changes its English word, with the translations that keep one English word"
            " (sharing a stem) for every use. It also follows each chapter's key word (section"
            " 11) through the whole range, since a key word that comes back in another chapter"
            " is an echo too: shuv, “return”, in Ruth 1 and the “restorer” of 4:15. Names are"
            " left out, and so are families used more than"
            f" {self.s['root_echo_max_family_uses']:,} times in the Hebrew Bible (son and"
            " daughter, make), which are too common to be heard as an echo. Each English word"
            f" shows at most {self.s['max_refs']} references. The root families come from echoes.db: BDB's"
            " roots, checked so that a word only joins a root whose consonants it has, and the"
            " Strong's derivations, leaving out guesses (“perhaps”, “in the sense of”). A family"
            " that only the Strong's derivations join is marked unconfirmed. "
            + self.echo_db.source_line() + "</p>")
        if missed:
            intro += (f"<p class='sub'>{missed} Hebrew word(s) of the range could not be placed on"
                      " KJV words and are not counted.</p>")
        if not rows:
            return intro + "<p class='none'>None in this range.</p>"
        note = (f"<p class='sub'>{quiet} more root(s) where the KJV varies and no translation keeps"
                " one word are not listed.</p>") if quiet else ""
        return intro + note + self._table(
            ["Root and numbers", "Uses", "KJV keeps its main word", "KJV words and where",
             "Keep one word"], [r[1] for r in rows])

    def hebrew_key_words(self):
        """11. The Hebrew key words (Leitwoerter) of the book and each
        chapter, from echoes.db, with how each translation keeps them."""
        skip = self._skip_echo_section()
        if skip:
            return skip
        by_root, _missed = self._root_uses()
        per = self.s["hebrew_key_words"]
        rows = []
        for k in self.echo_db.rows(
                "SELECT k.*, v.eng_chapter AS eng_ch FROM keywords k"
                " LEFT JOIN (SELECT DISTINCT book_name, chapter, eng_chapter FROM root_uses) v"
                " ON v.book_name = k.book_name AND v.chapter = k.chapter"
                " WHERE k.book_name = ? AND k.rank <= ? ORDER BY k.scope, k.chapter, k.rank",
                (self.book.name, per)):
            if k["scope"] == "book":
                if self.book.chapters:
                    continue    # a book's key words only make sense over the whole book
                uses = [(v, t) for v, t, _n in by_root.get(k["root_id"], [])]
                where = "book"
            else:
                chapter = k["eng_ch"] or k["chapter"]
                if not self._in_range(chapter):
                    continue
                uses = [(v, t) for v, t, _n in by_root.get(k["root_id"], []) if v.chapter == chapter]
                where = f"ch. {chapter}"
            keepers, (kjv_top, kjv_uses) = self._keepers(uses)
            others = []
            for code in self.book.translations:
                if code != self.book.base:
                    _b, n, counted, _l = self._root_consistency(uses, code)
                    if counted:
                        others.append(n / counted)
            mean = f"{sum(others) / len(others):.0%}" if others else "-"
            if k["scope"] == "chapter" and k["rank"] == 1:
                kjv_words = Counter(self._rendering(v, self.book.base, t)[1] for v, t in uses)
                self._top("leitwort", (k["chapter"],),
                          f"{_esc(where)}: <b>{_esc(k['root_headword'] or '')}</b> {k['count']} times"
                          f" ({k['expected']:.1f} expected); KJV "
                          + _esc(", ".join(f"{w} \u00d7{n}" for w, n in kjv_words.most_common(5))))
            rows.append([
                _esc(where), str(k["rank"]),
                f"<b>{_esc(k['root_headword'] or '')}</b> <span class='sub'>{_esc(k['strongs'])}</span>"
                + self._unconfirmed(k["root_id"]),
                f"{k['count']} <span class='sub'>({k['expected']:.1f})</span>",
                f"{k['score']:.0f}",
                self._kjv_words(uses) or _esc(k["places"] or ""),
                f"{kjv_top} of {kjv_uses}" if kjv_uses else "-", mean,
                self._keeper_text(keepers)])
        intro = (
            "<p>A key word (Buber's <i>Leitwort</i>) is a Hebrew root a passage uses far more"
            " often than the Hebrew Bible as a whole does: shuv, “return”, twelve times in"
            " Ruth 1. The Hebrew counts and scores come from echoes.db; names and very common"
            f" words are left out, and at most {per} roots are shown for the book and for each"
            " chapter. Uses gives the count, with the count expected from the whole Bible in"
            " brackets; the score is a log-likelihood (above about 11 is unlikely by chance)."
            " The last three columns show whether the English lets a reader hear the"
            " repetition: how many uses keep the KJV's main word, the average for the other"
            " translations, and the translations that keep one English word (sharing a stem)"
            " throughout. " + self.echo_db.source_line() + "</p>")
        if not rows:
            return intro + "<p class='none'>None in this range.</p>"
        return intro + self._table(
            ["Where", "Rank", "Root", "Uses (expected)", "Score", "KJV words and where",
             "KJV keeps its main word", "Others' average", "Keep one word"], rows)

    def _phrase_wording(self, verse, numbers):
        """{code: stem set} for the KJV words behind a phrase in a verse."""
        tokens = self._tokens_for(verse, numbers)
        if not tokens:
            return {}, ""
        out = {}
        for code in self.book.translations:
            found = self._stem_set(verse, code, tokens)
            if found is not None:
                out[code] = found
        label = self._rendering(verse, self.book.base, tokens)[1]
        return out, label

    def shared_phrases(self):
        """12. Rare Hebrew phrases this range shares with other books, and
        whether each translation uses the same English at both ends."""
        skip = self._skip_echo_section()
        if skip:
            return skip
        found = self.echo_db.rows(
            "SELECT p.phrase_id, p.kind, p.strongs, p.hebrew, p.gloss, p.places, p.score, p.tsk_links,"
            " pp.eng_chapter, pp.eng_verse, pp.tsk_known FROM phrases p"
            " JOIN phrase_places pp USING (phrase_id) WHERE pp.book_name = ?"
            " ORDER BY p.score DESC", (self.book.name,))
        # The best few phrases of each verse, then in verse order.
        per_verse = defaultdict(list)
        for f in found:
            if self._in_range(f["eng_chapter"]) and f["score"] >= self.s["shared_phrase_min_score"]:
                per_verse[(f["eng_chapter"], f["eng_verse"])].append(f)
        found = [f for key in sorted(per_verse)
                 for f in per_verse[key][: self.s["shared_phrases_per_verse"]]]
        seen = set()
        rows = []
        limit = self.s["shared_phrases"]
        max_places = self.s["shared_phrase_places"]
        for f in found:
            if f["phrase_id"] in seen:
                continue
            seen.add(f["phrase_id"])
            numbers = set(f["strongs"].split())
            here = self._verse_at(f["eng_chapter"], f["eng_verse"])
            if not here:
                continue
            here_words, here_label = self._phrase_wording(here, numbers)
            if not here_label:
                continue
            others = self.echo_db.rows(
                "SELECT book_name, eng_chapter, eng_verse FROM phrase_places WHERE phrase_id = ?"
                " AND book_name != ?", (f["phrase_id"], self.book.name))
            known = set((f["tsk_known"] or "").split("; ")) - {""}
            # Cross-referenced places first, then in Bible order.
            others.sort(key=lambda o: f"{o['book_name']} {o['eng_chapter']}:{o['eng_verse']}" not in known)
            other_cells = []
            same = defaultdict(int)     # code -> places with the same wording
            compared = defaultdict(int)
            for o in others[:max_places]:
                ref = f"{o['book_name']} {o['eng_chapter']}:{o['eng_verse']}"
                verse = self._verse_at(o["eng_chapter"], o["eng_verse"], o["book_name"])
                words, label = self._phrase_wording(verse, numbers) if verse else ({}, "")
                mark = " <span class='warn'>cross-ref</span>" if ref in known else ""
                other_cells.append(f"{_esc(ref)}{mark}: <i>{_esc(label) or '?'}</i>")
                for code, stems in words.items():
                    if code in here_words:
                        compared[code] += 1
                        if stems == here_words[code] or (stems & here_words[code]
                                                         and len(stems & here_words[code]) >= len(numbers)):
                            same[code] += 1
            if len(others) > max_places:
                other_cells.append(f"<span class='sub'>and {len(others) - max_places} more</span>")
            keep = sorted(c for c in compared if same[c] == compared[c])
            part = sorted(c for c in compared if 0 < same[c] < compared[c])
            kjv = self.book.base
            kjv_cell = ("same" if kjv in keep else "partly" if kjv in part
                        else "differs" if kjv in compared else "-")
            first_other = other_cells[0] if other_cells else ""
            # Genealogies ("Ram begat Amminadab") score high but say little,
            # so they are kept off the Top findings page.
            if "H3205" not in numbers:
                # Phrases the cross-references confirm come first.
                # Words in a row (runs) before the looser pairs.
                self._top("phrases", (0 if known else 1, f["kind"] != "run", -f["score"]),
                          f"{_esc(here.ref)} <i>{_esc(here_label)}</i> = {first_other}"
                          f" <span class='sub'>({_esc(f['gloss'] or '')}; {len(others)} other"
                          f" place(s); KJV {kjv_cell})</span>")
            rows.append([
                f"<b>{_esc(f['hebrew'] or '')}</b><br><span class='sub'>{_esc(f['strongs'])};"
                f" {_esc(f['gloss'] or '')}; {_esc(f['kind'])}</span>",
                f"{_esc(here.ref)}: <i>{_esc(here_label)}</i>",
                "<br>".join(other_cells),
                kjv_cell,
                f"<span class='sig'>{_esc(self.book.sigla([c for c in keep if c != kjv])) or '-'}</span>",
                f"<span class='sig'>{_esc(self.book.sigla([c for c in part if c != kjv])) or '-'}</span>",
                f"{f['score']:.1f}"])
            if len(rows) >= limit:
                break
        intro = (
            "<p>Rare Hebrew phrases that this range shares with other books: a later writer"
            " echoing an earlier one, or two stories told in the same words. A <i>run</i> is two"
            " to four content words in a row (small words skipped); a <i>pair</i> is two rare"
            " words, often names, that come together here and within a few verses elsewhere."
            " <span class='warn'>cross-ref</span> marks a place the cross-references (the"
            " Treasury of Scripture Knowledge) already link to this verse; an unmarked place is a"
            " link they do not give. The last columns say whether a translation uses the same"
            " English for the phrase here and at every other place shown (same), at some"
            " (partly), and the KJV's own result. The score says how much more often the words"
            " meet than chance would bring them (0 is chance, 6 is strong); phrases under"
            f" {self.s['shared_phrase_min_score']} are left out. Phrases are in"
            f" verse order, the best {self.s['shared_phrases_per_verse']} of each verse, at most"
            f" {limit} in all. " + self.echo_db.source_line() + "</p>")
        if not rows:
            return intro + "<p class='none'>None in this range.</p>"
        return intro + self._table(
            ["Hebrew phrase", "Here (KJV)", "Elsewhere (KJV)", "KJV", "Same wording",
             "Partly", "Score"], rows)

    def sound_play(self):
        """13. Sound play and name play candidates from echoes.db."""
        skip = self._skip_echo_section()
        if skip:
            return skip
        found = self.echo_db.rows(
            "SELECT * FROM sound_play WHERE book_name = ? AND score >= ? AND review != 'rejected'"
            " ORDER BY score DESC, eng_chapter, eng_verse",
            (self.book.name, self.s["sound_play_min_score"]))
        found = [f for f in found if self._in_range(f["eng_chapter"])][: self.s["sound_play"]]

        def kjv(chapter, verse, number):
            v = self._verse_at(chapter, verse)
            tokens = self._tokens_for(v, {number}) if v else ()
            return self._rendering(v, self.book.base, tokens)[1] if tokens else "?"

        rows = []
        for f in found:
            # One row per pair of words; places lists every place they meet
            # (echoes.db schema 3), the first columns describe the best one.
            where = f.get("places") or f"{f['eng_chapter']}:{f['eng_verse']}"
            word_a = kjv(f["eng_chapter"], f["eng_verse"], f["strongs"])
            word_b = kjv(f["eng_chapter_b"], f["eng_verse_b"], f["strongs_b"])
            self._top("sound", (-f["score"],),
                      f"{_esc(where)} <b>{_esc(f['hebrew'])}</b> / <b>{_esc(f['hebrew_b'])}</b>"
                      f" <span class='sub'>({_esc(f['kind'])}; KJV {_esc(word_a)} /"
                      f" {_esc(word_b)})</span>")
            rows.append([
                _esc(f["kind"]), _esc(where).replace("; ", "<br>"),
                f"<b>{_esc(f['hebrew'])}</b> / <b>{_esc(f['hebrew_b'])}</b>"
                f"<br><span class='sub'>{_esc(f['strongs'])} / {_esc(f['strongs_b'])}</span>",
                _esc(f["consonants"] or ""),
                f"<i>{_esc(kjv(f['eng_chapter'], f['eng_verse'], f['strongs']))}</i> /"
                f" <i>{_esc(kjv(f['eng_chapter_b'], f['eng_verse_b'], f['strongs_b']))}</i>",
                f"{f['score']:.2f}", _esc(f["review"])])
        intro = (
            "<p>Candidates only: words a few verses apart that sound alike in Hebrew"
            " (<i>sound</i>), or a name next to the word it means (<i>name</i>: Mara and"
            " “dealt bitterly”). English cannot keep most of these, but a translator may want"
            " a footnote, and a reader may want to know the play is there. Consonants are"
            " compared without vowels; letters that sound alike (aleph and ayin, kaph and"
            " qoph) count as close. The score falls with the distance in verses (for a name,"
            " much less, since the meaning matters more). The same two words meeting again"
            " make one row, with every place listed. Rows marked"
            " rejected in echoes.db are left out; at most"
            f" {self.s['sound_play']} rows with a score of {self.s['sound_play_min_score']} or"
            " more are listed. " + self.echo_db.source_line() + "</p>")
        if not rows:
            return intro + "<p class='none'>None in this range.</p>"
        return intro + self._table(
            ["Kind", "Where", "Hebrew", "Consonants", "KJV", "Score", "Review"], rows)

    # ------------------------------------------------- 0. top findings

    def _top_echoes(self):
        """The hidden echoes for the Top findings page: two lists, those
        every translation loses and those some keep.

        Sorting by uses off the KJV's main word puts man / husband and
        said first. A reader notices a rare word coming back, and an echo is
        a word that comes back, so only words used at most
        top_echo_max_uses times in the Hebrew Bible are taken (counts from
        echoes.db), and they are sorted by how many chapters they span
        (chayil in Ruth 2, 3 and 4) and then by how rare they are. Without
        echoes.db the rows keep the section's order.
        """
        counts = self.echo_db.strongs_uses() if self.echo_db.found else {}

        def usable(r):
            if not counts:
                return True
            used = counts.get(r["num"], 0)
            # echoes.db counts content words only: a number it hardly knows
            # is mostly a small word (after, very).
            return max(r["uses"], 10) <= used <= self.s["top_echo_max_uses"]

        def order(r):
            return (-r["chapters"], counts.get(r["num"], 0)) if counts else (-r["off"],)

        def line(r):
            kjv = "; ".join(f"{w} {', '.join(refs[:4])}" + (" ..." if len(refs) > 4 else "")
                            for w, refs in sorted(r["kjv"].items(), key=lambda x: -len(x[1])))
            keep = ("" if not r["keepers"] else "; kept by " + "; ".join(
                f"{label} ({self.book.sigla(codes)})" for label, codes in r["keepers"].items()))
            note = f" <span class='warn'>{_esc(r['note'])}</span>" if r["note"] else ""
            return (f"{_esc(self.lexicon.describe(r['num']))}, {r['uses']} uses: KJV"
                    f" {_esc(kjv)}{_esc(keep)}{note}")

        rows = sorted((r for r in self.echo_rows if usable(r)), key=order)
        limit = self.s["top_findings_echoes"]
        lost_rows = [r for r in rows if not r["keepers"]][:limit]
        kept_rows = [r for r in rows if r["keepers"]][:limit]
        self.top_echo_nums = {"lost": [r["num"] for r in lost_rows],
                              "kept": [r["num"] for r in kept_rows]}
        return [line(r) for r in lost_rows], [line(r) for r in kept_rows]

    def top_findings(self):
        """0. One page with the best few rows of each section, to take into
        the translation workbench. Built after the other sections."""
        n = self.s["top_findings"]
        lost, kept_echoes = self._top_echoes()
        parts = [
            ("echoes", "Hidden echoes every translation loses", lost),
            ("echoes", "Hidden echoes some translations keep", kept_echoes),
            ("false", "False echoes (one KJV word, different Hebrew words)", None),
            ("roots", "Root echoes", None),
            ("leitwort", "Key word of each chapter", None),
            ("kept", "Echoes the KJV keeps", None),
            ("phrases", "Phrases shared with other books", None),
            ("sound", "Sound play and name play", None),
            ("outvoted", "Sense changes where the KJV is outvoted", None),
        ]
        blocks = []
        for anchor, heading, lines in parts:
            if lines is None:
                found = self.top_rows.get(anchor, [])
                # Each phrase or play is listed once per line text, and a
                # phrase once per verse (the first word of its line).
                lines = list(dict.fromkeys(line for _key, line in sorted(found, key=lambda x: x[0])))
                if anchor == "phrases":
                    by_verse = {}
                    for line in lines:
                        by_verse.setdefault(line.split(" ", 1)[0], line)
                    lines = list(by_verse.values())
            if not lines:
                continue
            limit = len(lines) if anchor in ("leitwort", "echoes") else n
            items = "".join(f"<li>{line}</li>" for line in lines[:limit])
            blocks.append(f"<h4><a href='#{anchor}'>{_esc(heading)}</a></h4><ul>{items}</ul>")
        intro = (
            f"<p>The best {n} rows of each section, to take into the translation workbench."
            f" Hidden echoes get two lists of up to {self.s['top_findings_echoes']}: those every"
            " translation loses and those some keep. Only words used at most"
            f" {self.s['top_echo_max_uses']} times in the Hebrew Bible are taken (a reader"
            " notices a rare word coming back), sorted by how many chapters the echo spans,"
            " then by rarity. Every chapter's top key word is shown. The other lists keep their"
            " section's order, except that phrases confirmed by a cross-reference come first (runs"
            " of words before looser pairs) and"
            " genealogies (“Ram begat Amminadab”) are left off."
            " Follow a heading to"
            " the full section.</p>")
        return intro + ("\n".join(blocks) if blocks else "<p class='none'>Nothing found.</p>")

    def html(self):
        book = self.book
        key_html, consistency = self.key_words()
        sections = [
            ("echoes", "1. Hidden echoes", self.echoes()),
            ("false", "2. False echoes (one KJV word for different words)", self.false_echoes()),
            ("kept", "3. Echoes the KJV keeps and others break", self.kept_echoes()),
            ("outvoted", "4. Where the KJV is outvoted", self.outvoted()),
            ("literal", "5. Where the literal translations break away", self.literal_breaks()),
            ("keywords", "6. Key word rendering consistency", key_html),
            ("profiles", "7. Translation profiles", self.profiles(consistency)),
            ("textbase", "8. Text-base differences (Greek / Latin)", self.text_base()),
            ("artifacts", "9. Alignment artifacts", self.artifacts()),
        ]
        # Sections from echoes.db, only when the file is there.
        if self.echo_db.found:
            sections += [
                ("roots", "10. Root echoes (Hebrew roots across Strong's numbers)", self.root_echoes()),
                ("leitwort", "11. Hebrew key words of each chapter", self.hebrew_key_words()),
                ("phrases", "12. Phrases shared with other books", self.shared_phrases()),
                ("sound", "13. Sound play and name play (candidates)", self.sound_play()),
            ]
        # The Top findings page goes first, built from the rows above.
        sections.insert(0, ("top", "0. Top findings", self.top_findings()))
        title = f"{book.title()}: evaluation"
        groups = (f"Base text {_esc(book.base)}; level {book.level} (1 meaning, 2 grammar, 3 style)."
                  f"<br>Literal: {_esc(' '.join(self.literal)) or '(none)'}."
                  f" Greek/Latin: {_esc(' '.join(self.greek_latin)) or '(none)'}."
                  f" Readable: {_esc(' '.join(self.readable)) or '(none)'}."
                  f"<br>Families in sigla: "
                  + _esc("; ".join(f"{f} = {' '.join(sorted(m))}" for f, m in book.families.items()))
                  + ".<br>Groups and thresholds come from evaluate_groups.json.")
        toc = "".join(f"<li><a href='#{a}'>{_esc(t)}</a></li>" for a, t, _ in sections)
        body = [f"<h1>{_esc(title)}</h1>", f"<p class='key'>{groups}</p>", f"<ul class='toc'>{toc}</ul>"]
        for anchor, heading, content in sections:
            body.append(f"<h2 id='{anchor}'>{_esc(heading)}</h2>\n{content}")
        return PAGE.format(title=_esc(title), body="\n".join(body))


PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>
body {{ font-family: Georgia, serif; max-width: 70em; margin: 2em auto; padding: 0 1em; line-height: 1.4; }}
h2 {{ border-bottom: 1px solid #ccc; margin-top: 2em; }}
h4 {{ margin: 1.4em 0 0.3em; }}
table {{ border-collapse: collapse; margin: 0.5em 0 1em; font-size: 0.92em; }}
th, td {{ border: 1px solid #ddd; padding: 0.25em 0.5em; vertical-align: top; text-align: left; }}
th {{ background: #f3f3f3; }}
tbody tr:nth-child(even) {{ background: #fafafa; }}
.sig {{ font-family: monospace; font-size: 0.9em; color: #555; }}
.sub {{ color: #666; font-size: 0.9em; font-weight: normal; }}
.key {{ color: #444; font-size: 0.95em; }}
.none {{ color: #888; font-style: italic; }}
.prof {{ border-left: 3px solid #ddd; padding-left: 0.8em; margin: 1em 0; }}
.prof ul {{ margin-top: 0; }}
.toc {{ columns: 2; }}
.warn {{ color: #a33; font-size: 0.85em; }}
summary {{ cursor: pointer; color: #335; margin: 0.5em 0; }}
</style></head><body>
{body}
</body></html>
"""


# =========================================================================
# Command line
# =========================================================================

def main():
    parser = argparse.ArgumentParser(description="Write an evaluation report for one book.")
    parser.add_argument("--book", required=True, help="book name or abbreviation")
    parser.add_argument("--chapters", help="chapter or range, for example 3 or 1-5")
    parser.add_argument("--db", default=str(DEFAULT_PREP_DB), help="translation_prep.db to read")
    parser.add_argument("--groups", default=str(DEFAULT_GROUPS), help="settings file (JSON)")
    parser.add_argument("--level", type=int, default=1, choices=(1, 2, 3),
                        help="readings at this level or lower count as changes (default 1)")
    parser.add_argument("--out", help="output HTML file (default output/<Book>_evaluation.html)")
    args = parser.parse_args()

    settings = load_settings(args.groups)
    chapters = _parse_chapters(args.chapters)
    book = Book(args.db, args.book, chapters, args.level)
    evaluation = Evaluation(book, settings)
    report = evaluation.html()
    out = Path(args.out) if args.out else HERE / "output" / (
        book.name.replace(" ", "_")
        + (f"_{chapters[0]}-{chapters[1]}" if chapters else "")
        + ("" if args.level == 1 else f"_L{args.level}")
        + "_evaluation.html")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    # The hidden echoes as data, for other tools (one entry per Strong's
    # number, in the report's order).
    echoes_path = out.with_name(out.name.replace("_evaluation.html", "") + "_echoes.json")
    echoes_path.write_text(json.dumps({
        "book": book.title(), "base": book.base, "level": book.level,
        "built_from": str(book.db_path), "echoes": evaluation.echo_list,
        # The two hidden echo lists of the Top findings page (Strong's
        # numbers), and the root echoes of section 10 (from echoes.db).
        "top_echoes": evaluation.top_echo_nums,
        "root_echoes": sorted(evaluation.root_echo_list, key=lambda r: -r["kjv_off_main"])},
        indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{book.title()}: {len(book.verses):,} verses, {len(book.translations) - 1} translations"
          f" besides {book.base}")
    if book.strongs_total:
        print(f"Strong's numbers placed: {book.strongs_found:,} of {book.strongs_total:,}"
              f" ({book.strongs_found / book.strongs_total:.1%})")
    print(f"Wrote {out}\nWrote {echoes_path}")
    book.conn.close()


if __name__ == "__main__":
    main()
