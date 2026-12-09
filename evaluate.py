#!/usr/bin/env python3
"""Write an evaluation report for one book of translation_prep.db.

The report is one HTML file (output/<Book>_evaluation.html) with seven
sections:

1. Hidden echoes: Hebrew or Greek words used twice or more where the KJV
   varies its English, with the translations that keep one word throughout.
   Also written as output/<Book>_echoes.json.
2. Where the KJV is outvoted: places where fewer than a third of the
   compared translations keep the KJV's meaning, split into sense changes
   and vocabulary updates (one word swapped for one other word).
3. Where the literal translations break away: readings shared by several
   literal translations and few readable ones, changing a word with its own
   Strong's number and not just more old-fashioned, ranked by how often the
   same change comes back in the book.
4. Key word rendering consistency: for each frequent Strong's number, every
   English rendering each translation uses and a consistency score, most
   disputed words first.
5. A profile of each translation: agreement with the KJV, readings per
   level, words left out and added, solo readings, the translations it
   agrees with most, and the changes it makes again and again.
6. Text-base differences: readings where the Greek and Latin translations
   agree against the others, and (closed) readings of the Latin ones alone.
7. Alignment artifacts: readings whose first or last words probably belong
   to the next phrase, so the comparison and not the translation is at
   fault.

The groups of translations and the thresholds are read from
evaluate_groups.json, which can be edited.

Usage:
    python3 evaluate.py --book Ruth
    python3 evaluate.py --book Genesis --chapters 1-11
"""

import argparse
import html
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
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
EXTRA_ROOTS = {"drunk": "drink", "drunken": "drink", "goest": "go", "wentest": "go"}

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
    """Builds the seven sections of the report from a loaded Book."""

    def __init__(self, book, settings):
        self.book = book
        self.s = settings
        present = set(book.translations) - {book.base}
        self.literal = [c for c in settings["literal"] if c in present]
        self.greek = [c for c in settings["greek"] if c in present]
        self.latin = [c for c in settings["latin"] if c in present]
        self.greek_latin = self.greek + self.latin
        self.readable = sorted(present - set(self.literal) - set(self.greek_latin))

    # ---------------------------------------------------------------- helpers

    def _ref(self, verse):
        return f"{verse.ref}"

    def _table(self, headers, rows, cls=""):
        """An HTML table. Cells are already escaped HTML."""
        head = "".join(f"<th>{h}</th>" for h in headers)
        body = "\n".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
        return f"<table class='{cls}'><thead><tr>{head}</tr></thead><tbody>\n{body}\n</tbody></table>"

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
                rows.append((verse.chapter, verse.verse, start, [
                    _esc(verse.ref), _esc(main.lemma), readings,
                    f"{len(kept)}/{verse.compared}",
                    f"<span class='sig'>{_esc(self.book.sigla(kept)) or '(none)'}</span>"],
                    self._is_word_swap(verse, main)))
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
        """True when the group's reading swaps one KJV content word for one
        other content word and keeps every small word as it was ("corn] grain",
        "Turn again] Go back", since particles go with their verb). Everything
        else (words added or dropped, small words changed, om.) is a sense
        change."""
        if not group.wording:
            return False

        def split(words):
            words = [ARCHAIC_WORDS.get(w, w) for w in words]
            content = [w for w in words if w not in FUNCTION_WORDS and w not in PARTICLES]
            small = sorted(w for w in words if w in FUNCTION_WORDS)
            return content, small

        kjv_content, kjv_small = split(verse.norms[group.start:group.end])
        new_content, new_small = split(re.findall(r"[a-z']+", group.wording.lower()))
        return len(kjv_content) == 1 and len(new_content) == 1 and kjv_small == new_small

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
        want = Counter(top_key)
        top = sum(n for k, n in known.items() if not want - Counter(k))
        return top_key, top, sum(known.values())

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
        for verse in self.book.verses:
            for num, tokens, _morph in verse.strongs:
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
        quiet = 0
        notes = self.s.get("strongs_notes", {})
        self.echo_list = []     # for the JSON export (see export_echoes)
        for d in self._keyword_data():
            kjv_keys, kjv_labels = d["rows"].get(base, (Counter(), {}))
            # The KJV varies when it fails the same test a keeper passes:
            # forms of one root, and a word plus its neighbours, count as
            # the same word.
            kjv_main, kjv_top, kjv_uses = self._score(kjv_keys)
            if kjv_main is None or kjv_top == kjv_uses:
                continue        # the KJV already uses one word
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
            if not keepers:
                quiet += 1
                continue
            # Which KJV word is used where.
            where = defaultdict(list)
            for verse, tokens in d["found"]:
                where[self._rendering(verse, base, tokens)[1]].append(verse.ref)
            kjv_text = "; ".join(f"<b>{_esc(w)}</b> {_esc(', '.join(refs))}"
                                 for w, refs in sorted(where.items(), key=lambda x: -len(x[1])))
            keep_text = "<br>".join(
                f"<b>{_esc(label)}</b> <span class='sig'>{_esc(self.book.sigla(codes))}</span>"
                for label, codes in sorted(keepers.items(), key=lambda x: -len(x[1])))
            n_keep = sum(len(c) for c in keepers.values())
            note = notes.get(d["num"], "")
            num_cell = _esc(d["num"]) + (f"<br><span class='warn'>{_esc(note)}</span>" if note else "")
            order = (-off_main, -len(d["found"]), -n_keep, d["num"])
            rows.append((order, [
                num_cell, str(len(d["found"])), str(off_main), kjv_text, keep_text,
                _esc(", ".join(nearly)) or "-"]))
            self.echo_list.append((order, {
                "strongs": d["num"], "uses": len(d["found"]), "kjv_off_main": off_main,
                "kjv": {w: refs for w, refs in where.items()},
                "keep_one_word": {label: sorted(codes) for label, codes in keepers.items()},
                "all_but_once": nearly, "note": note}))
        rows.sort(key=lambda r: r[0])
        self.echo_list = [e for _, e in sorted(self.echo_list, key=lambda e: e[0])]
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
            " new translation can use this list to keep the echoes the original makes.</p>")
        if not rows:
            return intro + "<p class='none'>None in this range.</p>"
        note = (f"<p class='sub'>{quiet} more word(s) where the KJV varies and no translation"
                " keeps one word throughout are not listed.</p>") if quiet else ""
        return intro + note + self._table(
            ["Strong's", "Uses", "KJV off its main word", "KJV words and where",
             "Keep one word", "All but once"],
            [r[1] for r in rows])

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

    def html(self):
        book = self.book
        key_html, consistency = self.key_words()
        sections = [
            ("echoes", "1. Hidden echoes", self.echoes()),
            ("outvoted", "2. Where the KJV is outvoted", self.outvoted()),
            ("literal", "3. Where the literal translations break away", self.literal_breaks()),
            ("keywords", "4. Key word rendering consistency", key_html),
            ("profiles", "5. Translation profiles", self.profiles(consistency)),
            ("textbase", "6. Text-base differences (Greek / Latin)", self.text_base()),
            ("artifacts", "7. Alignment artifacts", self.artifacts()),
        ]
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
        "built_from": str(book.db_path), "echoes": evaluation.echo_list},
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
