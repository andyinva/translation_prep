#!/usr/bin/env python3
"""
build_apparatus.py

Part of translation_prep.

Reads the Bible Search Lite database (bibles.db) and does two jobs:

  build : compares every translation with a base text (the KJV) verse by
          verse, distills the differences into "variation units", and stores
          them in translation_prep.db. This database is also the start of the
          evidence store for a new translation.

  print : reads translation_prep.db and writes a compact comparison of a
          book or chapter range, in the style of a critical apparatus:
          the base verse is printed once, and under it only the places where
          other translations differ, with each different reading printed
          once and followed by the codes of the translations that use it.

How the distilling works
------------------------
1. Every verse is split into words. Each word keeps its printed form
   (display) and gets a compare form (norm).
2. "Modernize" step: archaic forms are mapped to modern ones in the compare
   form only, so thee/you, hath/has, giveth/gives, honour/honor, the LORD /
   Yahweh / Jehovah and so on are NOT counted as differences.
3. Each translation is compared with the base. Changes that overlap between
   translations are joined into one "variation unit" (one span of base
   words), so each place in the verse is listed once.
4. Each reading gets a level:
      1 = meaning  (different content words, or words left out)
      2 = grammar  (same root words in another form: moved / moving)
      3 = style    (only small words or word order differ)
   The print step shows only readings at or below the level you choose.

Usage (works on Ubuntu and Windows 11, standard library only):
    python3 build_apparatus.py build
    python3 build_apparatus.py build --exclude WYC TYN COV
    python3 build_apparatus.py print --book Genesis --level 1
    python3 build_apparatus.py print --book Genesis --chapters 1-3 --level 2 --min-support 2
"""

import argparse
import html
import json
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from itertools import groupby
from pathlib import Path

# Folder this script lives in. Default file locations are worked out from it.
HERE = Path(__file__).resolve().parent

# Default location of the Bible Search Lite database (a sister project folder).
DEFAULT_SOURCE = HERE.parent / "bible-search-lite" / "database" / "bibles.db"

# Default location of the database this script writes.
DEFAULT_PREP_DB = HERE / "translation_prep.db"

# Translations left out unless --all is given. Their old spelling (heauen,
# begynnynge, erth) shows up as differences that tell nothing about meaning.
OLD_TRANSLATIONS = ("WYC", "TYD", "TYN", "COV", "GEN", "GN2", "BIS", "DRB", "HAW")

# Bump when the layout of translation_prep.db changes.
SCHEMA_VERSION = "4"


# =========================================================================
# Word lists used by the normalizer and the level classifier
# =========================================================================

# Archaic word -> modern word. Used only for comparing, never for printing.
ARCHAIC_WORDS = {
    "thee": "you", "thou": "you", "ye": "you",
    "thy": "your", "thine": "your",
    "hath": "has", "doth": "does", "saith": "says",
    "hast": "have", "art": "are", "shalt": "shall", "wilt": "will",
    "wast": "were", "wert": "were", "dost": "do", "didst": "did",
    "canst": "can", "couldest": "could", "shouldest": "should",
    "wouldest": "would", "mayest": "may", "mightest": "might",
    "unto": "to", "shew": "show", "shewed": "showed", "shewn": "shown",
    "sheweth": "shows", "spake": "spoke", "sware": "swore",
    "ere": "before", "whither": "where", "thither": "there", "hither": "here",
    # Old compound words and spellings with a one word modern form.
    "amongst": "among", "whatsoever": "whatever", "whosoever": "whoever",
    "whence": "where", "thence": "there", "subtil": "subtle",
    # "Nay, but" and "No, but" say the same thing.
    "nay": "no",
    # Two spellings of one word: the KJV prints "ought" for "aught"
    # (anything) and "stedfast" for "steadfast".
    "aught": "ought", "stedfast": "steadfast", "stedfastly": "steadfastly",
    # Divine name forms are counted as one word.
    "jehovah": "yahweh", "yhwh": "yahweh", "jhvh": "yahweh",
    # JPS writes the name as HaShem ("the Name").
    "hashem": "yahweh",
}

# Words ending in -eth that are NOT old verb endings (mostly names).
ETH_EXCEPTIONS = {
    "teeth", "seth", "beth", "heth", "japheth", "jepheth", "elizabeth",
    "nazareth", "jabesh", "zereth", "ziklag", "gilgal", "jetheth",
}

# Small "function" words. A reading that differs from the base only in these
# words (or only in word order) is a style difference (level 3).
FUNCTION_WORDS = {
    "a", "an", "the", "and", "but", "or", "nor", "now", "then", "so", "yet",
    "for", "that", "which", "who", "whom", "whose", "what", "this", "these",
    "those", "there", "it", "its", "to", "of", "in", "into", "on", "upon",
    "at", "by", "with", "from", "over", "unto", "as", "is", "was", "were",
    "be", "been", "being", "are", "am", "has", "have", "had", "do", "does",
    "did", "shall", "will", "should", "would", "may", "might", "can",
    "could", "he", "him", "his", "she", "her", "hers", "they", "them",
    "their", "we", "us", "our", "you", "your", "i", "me", "my", "mine",
    "behold", "lo", "also", "even", "indeed", "verily", "truly", "all",
    "o", "oh", "when", "while", "if", "not", "no", "let",
    # Linking words that work like "and" at the start of a clause.
    "thus", "therefore", "wherefore", "because",
    # Old small words: "thereof" is "of it", "therein" is "in it", "whereof"
    # is "of which", "yea" is an opening like "indeed". Leaving them out is a
    # style difference, not a meaning difference.
    "thereof", "therein", "whereof", "yea",
    # "neither" links clauses like "nor" (already listed above): "neither
    # shall ye touch it" / "and ye shall not touch it" is word order only.
    "neither",
}

# Longest insert (in words) the shift join in VerseAligner.change_spans()
# accepts: "the dry land Earth" / "the dry ground land" inserts one word.
SHIFT_INSERT_MAX = 2

# Forms of "be". The inversion join in VerseAligner.change_spans() only
# works around one of these ("Let there be lights" / "Let luminaries be").
BE_FORMS = {"be", "is", "was", "were", "are", "am", "been"}

# Two capitalized words whose similarity (see LevelClassifier.name_similarity)
# is at least this are taken as two spellings of one name (Pison / Pishon,
# Noah / Noe). Measured on Genesis: 0.7 keeps Ethiopia / Cush, Hiddekel /
# Tigris, Babel / Babylon, Edom / Adam and Lord / God apart. It also treats a
# few real textual variants as spellings (Hadar / Hadad, Dodanim / Rodanim),
# which then show at level 2, not 1.
NAME_SIMILARITY = 0.7

# Spelling conventions that differ between transliterations, rewritten to one
# form before names are compared (Pharao / Pharaoh, Chanaan / Canaan).
NAME_SPELLINGS = (("ph", "p"), ("th", "t"), ("sh", "s"), ("ch", "k"), ("c", "k"),
                  ("z", "s"), ("j", "y"), ("x", "ks"), ("q", "k"))

# Possessives before "Lord" mean a title (my lord, Adonai), not the divine
# name. Used by the divine name vote (see divine_name_vote()).
POSSESSIVES = {"my", "our", "your", "his", "her", "their", "thy"}

# Personal pronouns (compare forms, so thou and thee are already "you").
# Used by the pronoun rule in LevelClassifier.level(): a pronoun standing for
# a short noun phrase ("God" / "he") is a style difference.
PRONOUNS = {"i", "me", "my", "mine", "we", "us", "our", "you", "your",
            "he", "him", "his", "she", "her", "hers", "it", "its",
            "they", "them", "their"}

# Possessive -> the other pronouns of the same person. The pronoun rule uses
# it to spot a dropped noun: "thy desire" / "thou" keeps the person and loses
# "desire", which is a meaning difference, not a pronoun for the phrase.
SAME_PERSON = {
    "my": {"i", "me", "mine"}, "your": {"you"}, "his": {"he", "him"},
    "her": {"she", "her", "hers"}, "its": {"it"}, "our": {"we", "us"},
    "their": {"they", "them"},
}

# Longest noun phrase (in content words) the pronoun rule accepts. "Adam and
# his wife" / "they" is two content words; a longer phrase replaced by a
# pronoun is more likely a real rewording and stays a meaning difference.
PRONOUN_MAX_CONTENT = 2

# Grammatical person of each personal pronoun (compare forms, so thou, thee
# and ye are already "you"). Gender and number are left out on purpose: "his
# kind" / "its kind" / "their kind" is style, but "ye" / "we" (Gen 3:3 DRC)
# changes who is speaking or spoken to, which is a meaning difference.
PERSON = {
    "i": 1, "me": 1, "my": 1, "mine": 1, "myself": 1,
    "we": 1, "us": 1, "our": 1, "ours": 1, "ourselves": 1,
    "you": 2, "your": 2, "yours": 2, "yourself": 2, "yourselves": 2,
    "he": 3, "him": 3, "his": 3, "himself": 3, "she": 3, "her": 3, "hers": 3,
    "herself": 3, "it": 3, "its": 3, "itself": 3,
    "they": 3, "them": 3, "their": 3, "theirs": 3, "themselves": 3,
}

# Irregular verb forms -> root, so "said" and "will say" count as the same
# root word in another form (a grammar difference, level 2).
IRREGULAR_ROOTS = {
    "said": "say", "saw": "see", "seen": "see", "made": "make", "gave": "give",
    "given": "give", "came": "come", "went": "go", "gone": "go", "took": "take",
    "taken": "take", "brought": "bring", "spoke": "speak", "spake": "speak",
    "spoken": "speak", "sat": "sit", "stood": "stand", "knew": "know",
    "known": "know", "began": "begin", "ate": "eat", "eaten": "eat",
    "drank": "drink", "slew": "slay", "slain": "slay", "smote": "smite",
    "smitten": "smite", "fled": "flee", "found": "find", "heard": "hear",
    "kept": "keep", "left": "leave", "led": "lead", "met": "meet", "sent": "send",
    "told": "tell", "thought": "think", "wrote": "write", "written": "write",
    "rose": "rise", "risen": "rise", "arose": "arise", "fell": "fall",
    "fallen": "fall", "built": "build", "bare": "bear", "bore": "bear",
    "born": "bear", "borne": "bear", "done": "do", "wept": "weep", "slept": "sleep",
    "laid": "lay", "became": "become",
    # Old past tense of "work": "where wroughtest thou" / "where have you worked".
    "wrought": "work", "wroughtest": "work", "chose": "choose", "chosen": "choose",
    "drew": "draw", "drawn": "draw", "hid": "hide", "hidden": "hide",
    "held": "hold", "sold": "sell", "sought": "seek", "taught": "teach",
    "caught": "catch", "fought": "fight", "sang": "sing", "sung": "sing",
    "sware": "swear", "swore": "swear", "sworn": "swear", "threw": "throw",
    "grew": "grow", "blew": "blow", "flew": "fly", "shook": "shake", "ran": "run",
    "struck": "strike", "begat": "beget", "begotten": "beget", "dwelt": "dwell",
    "spread": "spread", "bought": "buy", "lent": "lend", "meant": "mean",
    "understood": "understand", "forsook": "forsake", "forsaken": "forsake",
    "says": "say", "sees": "see", "goes": "go", "does": "do", "has": "have",
    # Old past tenses: begot (begat), clave (cleaved, from cleave).
    "begot": "beget", "clave": "cleave",
    # Hebrew -im plurals, so cherubims / cherubim / cherubs share a root.
    "cherubims": "cherub", "cherubim": "cherub",
    "seraphims": "seraph", "seraphim": "seraph",
}

# Two words that are written as one word today. Normalizer.tokenize() joins
# each pair into one token with the modern compare form.
JOINED_WORDS = {
    ("every", "thing"): "everything",
    ("any", "thing"): "anything",
    ("for", "ever"): "forever",
    ("to", "day"): "today",
    ("to", "night"): "tonight",
    ("to", "morrow"): "tomorrow",
}

# Old idioms with a one-word modern sense. Normalizer.tokenize() replaces
# each with its modern compare form, so "do the part of a kinsman to thee"
# matches "redeem you" and only real differences are shown ("marry you",
# "act as kinsman"). Without this the four idioms of Ruth 3:13 (5 to 8 base
# words against 1 or 2) were long entries cut at different places for every
# translation, ten overlapping parts in one verse.
#
# Each entry is (pattern, output). The pattern is a tuple of compare forms,
# where "a|b" accepts either word. The output is a list of (compare form,
# number of pattern words it takes); the counts add up to the pattern length
# and each output token prints the words it took, in order. Longer patterns
# come first, as the first match wins.
_KINSMAN = "kinsman|redeemer"
IDIOMS = [
    # "perform unto thee the part of a kinsman" -> "redeem" + "you". The
    # helper words go with "redeem", so "will perform unto] agrees to marry"
    # reads naturally when only the verb differs.
    (("perform", "to|for", "you", "the", "part", "of", "a", _KINSMAN),
     [("redeem", 2), ("you", 6)]),
    # "do the part of a kinsman to thee" -> "redeem" + "you".
    (("do", "the", "part", "of", "a", _KINSMAN, "to|for", "you"),
     [("redeem", 7), ("you", 1)]),
    (("do", "the", "part", "of", "a", _KINSMAN), [("redeem", 6)]),
    (("do", "the", "kinsman's|redeemer's", "part"), [("redeem", 4)]),
]

# A word printed with dashes ("Beth-lehem-judah") is split into pieces, and
# two neighbouring pieces are joined again when the joined word occurs at
# least this often in the texts ("bethlehem"). "well-beloved" stays two
# words because "wellbeloved" is not a word the translations use.
DASH_JOIN_MIN = 3

# Longest change (in base words) that the lone function word join may build
# for a shared unit. Longer joins make the unit longer for every translation,
# so short readings such as "whirling" end up inside long, single-translation
# wordings and are hidden by --min-support. Joins longer than --max-span are
# still made, because they become their own entry and do not touch shared
# units. See VerseAligner.change_spans().
LONE_WORD_JOIN_MAX = 2

# Old verse-opening words that only link to the verse before.
OPENING_WORDS = {"and", "now", "then", "but", "so", "also"}


# =========================================================================
# Tokens and normalizing
# =========================================================================

def _capitalized(display):
    """True when the first letter of a printed word is a capital ("Perez", or
    with a quote mark before it); False for words with no letters."""
    for ch in display:
        if ch.isalpha():
            return ch.isupper()
    return False


def _capitalize_first(display):
    """The printed word with its first letter made a capital."""
    for k, ch in enumerate(display):
        if ch.isalpha():
            return display[:k] + ch.upper() + display[k + 1:]
    return display


class Token:
    """One word of a verse.

    display : the word as printed, with its punctuation (used in output)
    norm    : lower case compare form after modernizing (used to compare)
    """

    __slots__ = ("display", "norm", "raw_index")

    def __init__(self, display, norm, raw_index=0):
        self.display = display
        self.norm = norm
        self.raw_index = raw_index   # which space-separated word of the verse

    def __repr__(self):
        return f"Token({self.display!r}, {self.norm!r})"


class Normalizer:
    """Splits verse text into Tokens and builds the compare form.

    The modernizing rules that use a vocabulary (-eth, -est, -our) need to
    know which modern words exist. The vocabulary is filled from all verse
    texts before the comparison starts (see learn()).
    """

    # Hyphens and dashes become spaces so "well-beloved" is two words.
    _DASHES = re.compile(r"[‐-―\-]+")
    # "G-d" and "G d" (used in some Jewish translations) mean "God".
    _GOD = re.compile(r"\bG[‐-―\- ]d\b")
    # Curly apostrophes become straight ones.
    _APOSTROPHES = str.maketrans({"‘": "'", "’": "'", "ʼ": "'"})
    # Punctuation inside a printed word (anything but letters, digits and
    # apostrophes). Some texts leave out the space after a comma before a
    # quote ('said,“Let' in NET), and that must still be two words.
    _INNER = re.compile(r"[^\w']+")

    def __init__(self, modernize=True):
        self.modernize = modernize
        self.vocab = Counter()       # simple word -> how often seen
        self.cache = {}              # (word, previous word) -> compare form

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _simple(raw):
        """Lower case letters, digits and inner apostrophes only."""
        word = "".join(ch for ch in raw.lower() if ch.isalnum() or ch == "'")
        return word.strip("'")

    def _pieces(self, printed, join=True):
        """Split one printed word into the raw pieces that become words.

        Dashes split first, and with join=True neighbouring dash pieces are
        joined again where the joined word is common (see _join_dashed).
        Then every piece is split at punctuation inside it, which is never
        joined again: 'said,“Let' is "said" and "Let".
        """
        pieces = self._DASHES.sub(" ", printed.translate(self._APOSTROPHES)).split()
        if join:
            pieces = self._join_dashed(pieces)
        out = []
        for piece in pieces:
            out.extend(part for part in self._INNER.split(piece) if part)
        return out

    def learn(self, text):
        """Add the words of one verse to the vocabulary. Dash pieces are not
        joined here (the vocabulary is what decides joins later), and words
        are split at inner punctuation, so a missing space never adds a
        false word such as "saidlet"."""
        for printed in self._GOD.sub("God", text).split():
            for raw in self._pieces(printed, join=False):
                word = self._simple(raw)
                if word:
                    self.vocab[word] += 1

    def _modern(self, word, previous):
        """Return the modern compare form of one lower case word."""
        key = (word, previous)
        if key in self.cache:
            return self.cache[key]
        result = ARCHAIC_WORDS.get(word, word)
        # "till thou return" means "until", but "to till the ground" is the
        # verb, so "till" after "to" is left alone.
        if word == "till" and previous != "to":
            result = "until"
        vocab = self.vocab
        if result == word:
            # giveth -> gives, maketh -> makes, goeth -> goes
            if (word.endswith("eth") and len(word) >= 5
                    and word not in ETH_EXCEPTIONS):
                stem = word[:-3]
                for cand in (stem + "s", stem + "es"):
                    if vocab.get(cand, 0) >= 3:
                        result = cand
                        break
            # thou knowest -> you know, thou lovest -> you love
            elif previous in ("thou", "ye") and (word.endswith("est") or word.endswith("st")):
                for cand in (word[:-2], word[:-3]):
                    if len(cand) >= 2 and vocab.get(cand, 0) >= 3:
                        result = cand
                        break
            # honour -> honor, neighbours -> neighbors, honoured -> honored.
            # The ending after "our" is kept; at least six letters, so
            # "hours" and "yours" are left alone.
            elif len(word) > 5 and re.search(r"our(s|ed|ing|able|ably)?$", word):
                m = re.search(r"our(s|ed|ing|able|ably)?$", word)
                cand = word[:m.start()] + "or" + (m.group(1) or "")
                if vocab.get(cand, 0) >= 3:
                    result = cand
        self.cache[key] = result
        return result

    def _join_dashed(self, pieces):
        """Join the dash-split pieces of one printed word again where the
        joined word is a word the translations use ("Beth-lehem" ->
        "Bethlehem"). Pieces are joined left to right while the result is
        common enough, so "Beth-lehem-judah" gives "Bethlehem", "judah"."""
        if not self.modernize or len(pieces) < 2:
            return pieces
        out = [pieces[0]]
        for piece in pieces[1:]:
            joined = self._simple(out[-1] + piece)
            if joined and self.vocab.get(joined, 0) >= DASH_JOIN_MIN:
                out[-1] = out[-1] + piece
            else:
                out.append(piece)
        return out

    # ------------------------------------------------------------ main use
    def tokenize(self, text):
        """Return a list of Tokens for one verse.

        Each Token remembers which printed word (counting by spaces in the
        original text) it came from, so markers can be placed in the output.
        """
        tokens = []
        previous = ""
        text = self._GOD.sub("God", text)
        for raw_index, printed in enumerate(text.split()):
            pieces = self._pieces(printed)
            # In a name split at dashes the later pieces are often lower case
            # ("Beth-lehem-judah"). They are given a capital here, so the name
            # rules (cutting at names, names_only_differ) see "Judah" /
            # "Juda" as two spellings of a name. Small words are left alone
            # ("Mother-in-law" keeps its "in").
            if (len(pieces) > 1 and _capitalized(pieces[0])
                    and self._DASHES.search(printed)):
                pieces = [pieces[0]] + [
                    pc if self._simple(pc) in FUNCTION_WORDS else _capitalize_first(pc)
                    for pc in pieces[1:]]
            for raw in pieces:
                word = self._simple(raw)
                if not word:
                    continue  # a lone mark such as a paragraph sign
                norm = word
                if self.modernize:
                    # LORD and GOD in capitals stand for the divine name.
                    letters = "".join(ch for ch in raw if ch.isalpha())
                    if letters in ("LORD", "GOD", "JEHOVAH", "YAHWEH"):
                        norm = "yahweh"
                    else:
                        norm = self._modern(word, previous)
                    # "the LORD" and "Yahweh": drop the "the" before the name.
                    if norm == "yahweh" and tokens and tokens[-1].norm == "the":
                        tokens.pop()
                    # Old two-word spellings ("every thing", "for ever") become
                    # one token with the modern compare form and both words in
                    # its printed form. It takes the position of the second
                    # word, so a marker after it is printed after both words.
                    pair = (tokens[-1].norm, norm) if tokens else None
                    # "from day to day" is not "today": no join when the word
                    # before the pair is the pair's second word.
                    repeated = len(tokens) >= 2 and tokens[-2].norm == norm
                    if pair in JOINED_WORDS and not repeated:
                        joined = tokens.pop()
                        tokens.append(Token(joined.display + " " + raw, JOINED_WORDS[pair],
                                            raw_index))
                        previous = word
                        continue
                tokens.append(Token(raw, norm, raw_index))
                previous = word
        if self.modernize:
            tokens = self._replace_idioms(tokens)
        return tokens

    @staticmethod
    def _replace_idioms(tokens):
        """Replace the old idioms in IDIOMS with their modern compare forms.

        The new tokens print the words they replace, and each takes the
        position of its last word, so markers land after the whole phrase.
        """
        out, i = [], 0
        while i < len(tokens):
            for pattern, output in IDIOMS:
                end = i + len(pattern)
                if end <= len(tokens) and all(
                        tokens[i + k].norm in alternatives.split("|")
                        for k, alternatives in enumerate(pattern)):
                    pos = i
                    for norm, count in output:
                        taken = tokens[pos:pos + count]
                        out.append(Token(" ".join(t.display for t in taken), norm,
                                         taken[-1].raw_index))
                        pos += count
                    i = end
                    break
            else:
                out.append(tokens[i])
                i += 1
        return out


# =========================================================================
# Divine name in the base text
# =========================================================================
# In bibles.db the KJV prints the divine name in mixed case ("the Lord God"),
# so the capitals rule in Normalizer.tokenize() does not fire for it. Instead
# the translations of each verse vote: if at least half of them use the name,
# "Lord" is read as the name in every text of that verse.

def divine_name_vote(others):
    """Return True when at least half of the token lists in others (a dict
    translation id -> list of Tokens) contain the divine name."""
    if not others:
        return False
    voters = sum(1 for toks in others.values()
                 if any(t.norm == "yahweh" for t in toks))
    return voters * 2 >= len(others)


def apply_divine_name(tokens):
    """Change "Lord" to the divine name in one token list, in place.

    A "Lord" after a possessive (my lord) is left alone, and a "the" before
    the name is dropped, the same as Normalizer.tokenize() does for LORD.
    """
    out = []
    for t in tokens:
        prev = out[-1].norm if out else ""
        if t.norm == "lord" and prev not in POSSESSIVES:
            t.norm = "yahweh"
            if prev == "the":
                out.pop()
        out.append(t)
    tokens[:] = out     # change the caller's list, not a copy


# =========================================================================
# Comparing one translation with the base
# =========================================================================

class VerseAligner:
    """Compares the words of one translation with the base verse."""

    def __init__(self, merge_gap=0, max_span=6):
        # Two changes separated by this many matching words become one change,
        # so a single rewording stays in one piece.
        self.merge_gap = merge_gap
        # Changes longer than this become their own entry in the build. The
        # lone function word join needs it to tell which joins are safe.
        self.max_span = max_span

    def opcodes(self, base_norms, other_norms, base_caps=None, other_caps=None):
        """difflib opcodes for two lists of compare forms.

        base_caps and other_caps (optional) say which words are printed with
        a capital letter. When both are given, replace blocks are cut at
        name pairs (see _split_names), so a respelled name is its own change.
        """
        ops = SequenceMatcher(None, base_norms, other_norms,
                              autojunk=False).get_opcodes()
        if base_caps is None or other_caps is None:
            return ops
        out = []
        for op in ops:
            if op[0] == "replace":
                out.extend(self._split_names(op, base_norms, other_norms,
                                             base_caps, other_caps))
            else:
                out.append(op)
        return out

    @staticmethod
    def _split_names(op, base_norms, other_norms, base_caps, other_caps):
        """Cut one replace opcode at pairs of names spelled differently.

        "Pharez Pharez begat" against "Perez Perez became the father of" is
        one replace for difflib, so the whole part was a change of meaning
        and the spelling of the name was hidden inside it. Here each
        capitalized content word of the base is paired, in order, with the
        next capitalized content word of the translation whose
        name_similarity() is at least NAME_SIMILARITY. Every pair becomes a
        one-word replace of its own, and the words between pairs become
        replace, delete or insert opcodes. The result for the example is
        "Pharez] Perez", "Pharez] Perez" and "begat] became the father of".
        """
        _, i1, i2, j1, j2 = op
        pairs, j = [], j1
        for i in range(i1, i2):
            word = base_norms[i]
            if not base_caps[i] or word in FUNCTION_WORDS:
                continue
            for jj in range(j, j2):
                other = other_norms[jj]
                if (other_caps[jj] and other not in FUNCTION_WORDS
                        and LevelClassifier.name_similarity(word, other) >= NAME_SIMILARITY):
                    pairs.append((i, jj))
                    j = jj + 1
                    break
        if not pairs:
            return [op]

        def piece(a1, a2, b1, b2):
            """Opcode for base a1..a2 against other b1..b2 (None when empty)."""
            if a1 < a2 and b1 < b2:
                return ("replace", a1, a2, b1, b2)
            if a1 < a2:
                return ("delete", a1, a2, b1, b1)
            if b1 < b2:
                return ("insert", a1, a1, b1, b2)
            return None

        out, pi, pj = [], i1, j1
        for i, jj in pairs:
            out.append(piece(pi, i, pj, jj))
            out.append(("replace", i, i + 1, jj, jj + 1))
            pi, pj = i + 1, jj + 1
        out.append(piece(pi, i2, pj, j2))
        return [o for o in out if o]

    def change_spans(self, opcodes, base_len, base_norms=(), other_norms=(),
                     verse_roots=None):
        """Return the base spans (start, end) this translation changed.

        Inserts (new words with no base words) are widened to cover the base
        word that follows them, so every span has at least one base word.

        A rewording can be split in two when difflib anchors on one small
        word: "the same is it that compasseth the whole land" against "this
        river goes round all the land" becomes an insert, an equal "the", and
        a delete, which printed as an addition plus a false "om.". So a pure
        insert and a pure delete (in either order) separated by exactly one
        function word are joined into one change. base_norms are the base
        compare forms, needed to look at that one word.

        The join is made only when the joined change is at most
        LONE_WORD_JOIN_MAX base words long, or longer than max_span (then it
        becomes its own entry and does not grow the units other translations
        share).

        A second join handles an inversion around one small word: "Let there
        be lights" against "Let luminaries be" is a replace of "there", an
        equal "be", and a delete of "lights", which printed as "there]
        luminaries" plus a false "lights] om.". When one change replaces only
        small words with words that include a content word, and the other
        deletes content words, the new words stand for the deleted ones, so
        the two are joined with no length limit ("there be lights]
        luminaries be"). Either order is accepted. The one word between must
        be a form of "be" (BE_FORMS), the verb these inversions turn around,
        so "in the open firmament" / "under the firmament" (a replace and an
        omission around "the") is not joined. other_norms are the
        translation's compare forms, needed to look at the new words.

        A third join handles a word that shifted past a change: "called the
        dry land Earth" against "called the dry ground land" (Gen 1:10 NET)
        is an insert of "ground", an equal "land", and a delete of "Earth",
        which printed as "land] ground land" plus a false "Earth] om.". When
        an insert of at most SHIFT_INSERT_MAX words and a drop of exactly
        one content word sit on either side of one word (of any kind), they
        are joined ("land Earth] ground land"). The drop may be a delete, or
        a replace of at most two base words that only swaps small words
        around the content word ("Earth and" -> "but"), and the new words
        may be no more than the small words they replace ("left" -> "let"
        is a changed word, not a shift). The inserted words must not share a
        root with any base word of the verse (verse_roots, the stems of the
        whole base verse; computed from base_norms when not given): "Sit
        still" -> "will say Sit" (Ruth 3:18 SLT) inserts the moved "said",
        which is not a replacement for "still". The joined part is at most
        three base words long, so it cannot grow a shared unit much.
        """
        spans = []
        equal_run = None        # (i1, i2) of the equal run since the last change
        last_tag = None         # tag of the last change opcode
        last_base = ()          # base compare forms of the last change opcode
        last_new = ()           # the translation's words for the last change opcode

        def only_small(words):
            """True when every word is a function word (and there is one)."""
            return bool(words) and all(w in FUNCTION_WORDS for w in words)

        def has_content(words):
            """True when at least one word is a content word."""
            return any(w not in FUNCTION_WORDS for w in words)

        # Roots of the whole base verse, for the move test in the shift join.
        if verse_roots is None:
            verse_roots = {LevelClassifier._stem(w) for w in base_norms}
        for tag, i1, i2, j1, j2 in opcodes:
            if tag == "equal":
                equal_run = (i1, i2)
                continue
            gap = equal_run[1] - equal_run[0] if equal_run else None
            # End of the span if this change is joined to the one before. An
            # insert sits between base words, and reading_for() only takes
            # inserts inside a span, so a joined insert must cover the base
            # word after it (the same widening a lone insert gets below).
            # Without this the inserted words would be lost from the reading.
            end, joined_len = i2, 0         # defaults when there is no span before
            if spans:
                end = max(i2, min(i1 + 1, base_len)) if tag == "insert" else i2
                # The length limit counts only the changed words and the one
                # function word, not the matching word the widening adds.
                joined_len = max(spans[-1][1], i2) - spans[-1][0]
            # The narrow join: insert then delete, or delete then insert,
            # around one function word, and of a safe length.
            small_gap = (gap == 1
                         and equal_run[0] < len(base_norms)
                         and base_norms[equal_run[0]] in FUNCTION_WORDS)
            lone_word_join = (
                small_gap
                and {last_tag, tag} == {"insert", "delete"}
                and (joined_len <= LONE_WORD_JOIN_MAX or joined_len > self.max_span))
            # The inversion join: a replace of only small words next to a
            # delete of content words, in either order, around one small word.
            this_base = tuple(base_norms[i1:i2]) if base_norms else ()
            this_new = tuple(other_norms[j1:j2]) if other_norms else ()
            inversion_join = small_gap and base_norms[equal_run[0]] in BE_FORMS and (
                (last_tag == "replace" and tag == "delete"
                 and only_small(last_base) and has_content(last_new)
                 and has_content(this_base))
                or (last_tag == "delete" and tag == "replace"
                    and has_content(last_base)
                    and only_small(this_base) and has_content(this_new)))
            # The shift join: a short insert and a dropped content word, in
            # either order, around one word of any kind. The drop side is a
            # delete, or a replace that only swaps small words around the one
            # dropped content word ("Earth and" -> "but", Gen 1:10 ROT).
            if tag == "insert":
                inserted, drop_tag, dropped, drop_new = this_new, last_tag, last_base, last_new
            else:
                inserted, drop_tag, dropped, drop_new = last_new, tag, this_base, this_new
            dropped_small = [w for w in dropped if w in FUNCTION_WORDS]
            drop_ok = (
                drop_tag in ("delete", "replace")
                and len(dropped) <= 2
                and len(dropped) - len(dropped_small) == 1
                # A replace must swap small words for small words, no more
                # of them than the base had: "Earth and" -> "but".
                and (drop_tag == "delete"
                     or (only_small(drop_new)
                         and len(drop_new) <= len(dropped_small))))
            # A word that is moved from elsewhere in the verse is not a
            # replacement for the dropped word.
            moved = any(LevelClassifier._stem(w) in verse_roots
                        for w in inserted if w not in FUNCTION_WORDS)
            shift_join = (
                gap == 1
                and "insert" in (last_tag, tag) and last_tag != tag
                and drop_ok and not moved
                and 1 <= len(inserted) <= SHIFT_INSERT_MAX)
            # The split word join: one word whose root comes back one word
            # later, with small words left in its place. Mostly an old
            # one-word verb against a helper verb and the main verb after the
            # subject ("where wroughtest thou" / "where have you worked", Ruth
            # 2:19), but also a possessive turned around ("Naomi's husband" /
            # "the husband of Naomi", Ruth 1:3). One side replaces exactly one
            # content word with only small words ("have", "did", "the"), and
            # the other side, one word away, inserts a word with the same
            # root. Without it the small words print as a change of meaning
            # ("wroughtest] have") and the moved word is attached to the next
            # word ("blessed] worked blessed").
            if tag == "insert":
                verb_ins, rep_tag, rep_base, rep_new = this_new, last_tag, last_base, last_new
            else:
                verb_ins, rep_tag, rep_base, rep_new = last_new, tag, this_base, this_new
            split_verb_join = (
                gap == 1
                and "insert" in (last_tag, tag) and last_tag != tag
                and rep_tag == "replace"
                and len(rep_base) == 1 and has_content(rep_base)
                and only_small(rep_new)
                and LevelClassifier._stem(rep_base[0]) in
                    {LevelClassifier._stem(w) for w in verb_ins})
            if spans and gap is not None and (gap <= self.merge_gap or lone_word_join
                                              or inversion_join or shift_join
                                              or split_verb_join):
                spans[-1] = (spans[-1][0], max(spans[-1][1], end))
            else:
                spans.append((i1, i2))
            equal_run = None
            last_tag = tag
            last_base = tuple(base_norms[i1:i2]) if base_norms else ()
            last_new = tuple(other_norms[j1:j2]) if other_norms else ()
        widened = []
        for start, end in spans:
            if start == end:
                if start < base_len:
                    end = start + 1
                elif base_len:
                    start = base_len - 1
            widened.append((start, end))
        return widened

    @staticmethod
    def reading_for(opcodes, start, end, other_tokens, base_len):
        """Return the tokens of the other translation that stand for the
        base words start..end (end exclusive)."""
        out = []
        for tag, i1, i2, j1, j2 in opcodes:
            if tag == "equal":
                lo, hi = max(i1, start), min(i2, end)
                if lo < hi:
                    out.extend(other_tokens[j1 + (lo - i1): j1 + (hi - i1)])
            elif i1 == i2:
                # Pure insert at base position i1.
                if start <= i1 < end or (i1 == base_len and end == base_len):
                    out.extend(other_tokens[j1:j2])
            else:
                # Replace or delete: belongs to the span if it overlaps it.
                if i1 < end and start < i2:
                    out.extend(other_tokens[j1:j2])
        return out


# =========================================================================
# Reading levels
# =========================================================================

class LevelClassifier:
    """Decides how important the difference between two readings is."""

    MEANING, GRAMMAR, STYLE = 1, 2, 3

    @staticmethod
    def _stem(word):
        """Very rough root form: drops 's, -ward, -ing, -ed, -es, -s endings."""
        if word.endswith("'s"):
            word = word[:-2]
        word = IRREGULAR_ROOTS.get(word, word)
        # eastward -> east, northward -> north. At least four letters must
        # remain, so forward, toward and steward are left whole.
        if word.endswith("ward") and len(word) - 4 >= 4:
            return word[:-4]
        for ending in ("eth", "est", "ing", "ed", "es", "s"):
            if word.endswith(ending) and len(word) - len(ending) >= 3:
                word = word[: -len(ending)]
                break
        # A final e is dropped so make / makes / made all become "mak".
        if word.endswith("e") and len(word) > 3:
            word = word[:-1]
        return word

    @staticmethod
    def _content(norms):
        """Content words with a trailing 's removed."""
        words = []
        for w in norms:
            if w.endswith("'s"):
                w = w[:-2]
            if w not in FUNCTION_WORDS:
                words.append(w)
        return words

    @classmethod
    def _pronoun_for(cls, noun_norms, pronoun_norms):
        """True when pronoun_norms is only pronouns and small words (with at
        least one pronoun) standing for noun_norms, a phrase of one to
        PRONOUN_MAX_CONTENT content words ("Lord God" / "he").

        The noun phrase may hold possessives ("Adam and his wife" / "they")
        but no other pronoun. A phrase that keeps a pronoun did not replace
        it, it added words to it ("him" / "him a helper as his counterpart",
        "ye" / "Dying ye"), or changed who is meant ("ye" / "perhaps we"),
        and those stay meaning differences. The same holds when the noun
        phrase repeats the pronoun ("her" / "between her"), and when the
        pronoun is the same person as a possessive in the noun phrase ("thy
        desire" / "thou", Gen 3:16 DRC): the noun was dropped, not replaced.
        """
        noun_content = cls._content(noun_norms)
        return (not cls._content(pronoun_norms)
                and any(w in PRONOUNS for w in pronoun_norms)
                and 1 <= len(noun_content) <= PRONOUN_MAX_CONTENT
                and not any(w in PRONOUNS and w not in POSSESSIVES for w in noun_norms)
                # "her" can be a possessive or an object; a noun phrase that
                # repeats the pronoun itself ("her" / "between her") kept it.
                and not set(noun_norms) & set(pronoun_norms) & PRONOUNS
                # A pronoun of the same person as a possessive in the noun
                # phrase means the noun was dropped ("thy desire" / "thou").
                and not any(set(pronoun_norms) & SAME_PERSON.get(w, set())
                            for w in noun_norms))

    @staticmethod
    def _person_changed(base_norms, reading_norms):
        """True when both sides have personal pronouns and share no person
        ("ye" / "we" is 2nd against 1st person, "it" / "I" is 3rd against
        1st). Sides that share a person are not a change: "me and thee" /
        "us" (Gen 31:49) names the same people. A side without pronouns is
        not a change of person either: "God" / "he" is handled by the
        pronoun rule, and "neither shall ye" / "nor" by the small-word rule.
        """
        base_persons = {PERSON[w] for w in base_norms if w in PERSON}
        read_persons = {PERSON[w] for w in reading_norms if w in PERSON}
        return (bool(base_persons) and bool(read_persons)
                and not base_persons & read_persons)

    def level(self, base_norms, reading_norms, pronouns=True):
        """Return 1, 2 or 3 for a reading compared with the base words.

        pronouns=False leaves out the pronoun rule. level_in_context() uses
        that for the words left after moves are taken out, because the rule
        must see the whole part: with a moved "me" removed, "with me she" /
        "my companion" (Gen 3:12 DRC) would pass the same-person test.
        """
        base_content = self._content(base_norms)
        read_content = self._content(reading_norms)
        if not reading_norms and base_content:
            return self.MEANING                       # words left out
        # A change of grammatical person ("ye" / "we") is a meaning
        # difference even when only small words differ.
        if self._person_changed(base_norms, reading_norms):
            return self.MEANING
        if Counter(base_content) == Counter(read_content):
            return self.STYLE                         # small words or order only
        if Counter(map(self._stem, base_content)) == Counter(map(self._stem, read_content)):
            return self.GRAMMAR                       # same roots, other forms
        # A pronoun for a short noun phrase, or the noun phrase for a
        # pronoun, refers to the same person or thing: "God] he", "And he]
        # The man". It is a style difference. A longer phrase replaced by a
        # pronoun stays a meaning difference.
        if pronouns and (self._pronoun_for(base_norms, reading_norms)
                         or self._pronoun_for(reading_norms, base_norms)):
            return self.STYLE
        return self.MEANING

    def verse_roots(self, verse_counts):
        """Counter of roots for a Counter of compare forms (a whole verse)."""
        roots = Counter()
        for word, count in verse_counts.items():
            roots[self._stem(word)] += count
        return roots

    def level_in_context(self, base_norms, reading_norms, base_verse, other_verse,
                         base_roots=None, other_roots=None, added_pool=None,
                         dropped_pool=None):
        """Like level(), but words that were only moved do not count.

        base_verse and other_verse are Counters of all compare forms in the
        two whole verses. A word that the reading adds or drops, but that
        occurs the same number of times in both verses, was moved to another
        place in the verse, so it is left out before comparing. This stops
        moved words showing as "om." at one place and as an addition at
        another.

        Moves are also found by root: when the root occurs the same number of
        times on both sides, the word was moved and changed form (DRC swaps
        "heaven and earth" in Gen 2:4). A reading that is only moves is style
        (3) when every moved word kept its form, and grammar (2) when one
        changed form.

        base_roots and other_roots are the root counts to compare. The build
        passes the counts of one entry (the unit), not of the whole verse:
        over a whole verse, an unrelated word with the same root can balance
        the count by chance (Gen 1:29: KJV "herb bearing seed" made WEB
        "which bears fruit" look like a move, but there the KJV "bearing" is
        replaced by "yielding", not moved). Without them the whole verses
        are used.

        Moves in another form across entries are found with two pools of
        roots from the same translation's other parts in the verse:
        added_pool holds the roots of pure additions (parts whose base words
        are all small words, like "at] Cherubs at"), and dropped_pool the
        roots of pure omissions (parts with no content words in the reading,
        like "of God] he"). A word this reading drops is a move when its root
        was added elsewhere, and a word it adds is a move when its root was
        dropped elsewhere (Gen 3:24 "Cherubims] om." with "at] Cherubs at",
        Gen 3:21 "did Lord God make] om." with "Unto] And LORD God made
        for"). A replace elsewhere does not count, which keeps Gen 1:29 apart.
        """
        lvl = self.level(base_norms, reading_norms)
        if lvl != self.MEANING:
            return lvl
        if base_roots is None:
            base_roots = self.verse_roots(base_verse)
        if other_roots is None:
            other_roots = self.verse_roots(other_verse)
        words = set(base_norms) | set(reading_norms)
        # Moved with the same form: same count of the exact word.
        exact = {w for w in words if base_verse[w] == other_verse[w]}
        added_pool = added_pool or Counter()
        dropped_pool = dropped_pool or Counter()
        # Moved in another form: same count of the root in the entry, or a
        # pure addition / omission elsewhere in the verse that balances it.
        by_root = {w for w in words - exact
                   if base_roots[self._stem(w)] == other_roots[self._stem(w)]
                   or (w in base_norms and added_pool[self._stem(w)] > 0)
                   or (w in reading_norms and dropped_pool[self._stem(w)] > 0)}
        moved = exact | by_root
        base_left = [w for w in base_norms if w not in moved]
        read_left = [w for w in reading_norms if w not in moved]
        if not base_left and not read_left:
            # Nothing left but moves: grammar if a word changed form.
            return self.GRAMMAR if by_root else self.STYLE
        return self.level(base_left, read_left, pronouns=False)

    def added_stems(self, base_norms, reading_norms):
        """Roots of the content words a reading adds: the roots in the
        reading, minus the roots in the base words it replaces. Used by
        root_found_elsewhere()."""
        read_roots = Counter(map(self._stem, self._content(reading_norms)))
        base_roots = Counter(map(self._stem, self._content(base_norms)))
        return read_roots - base_roots

    def root_found_elsewhere(self, omitted_norms, added):
        """True when every content word of an omission has its root among the
        words the same translation adds in another part of the same entry.

        added is a Counter of roots from added_stems(), summed over the
        translation's other parts. In Gen 3:24 WEB has "and the flame of a"
        in one part and nothing for "flaming" in the next, so "flaming" was
        moved and changed form, not left out. Each added root can account
        for one omitted word only.
        """
        roots = Counter(map(self._stem, self._content(omitted_norms)))
        return bool(roots) and not (roots - added)

    @staticmethod
    def _name_skeleton(word):
        """Spelling-neutral form of a name: lower case letters only, with the
        NAME_SPELLINGS rewritten, every h dropped (often silent or optional),
        doubled letters made single and final vowels dropped (Noah / Noe,
        Judah / Juda)."""
        word = re.sub(r"[^a-z]", "", word.lower().replace("'s", ""))
        for old, new in NAME_SPELLINGS:
            word = word.replace(old, new)
        word = word.replace("h", "")
        word = re.sub(r"(.)\1+", r"\1", word)
        return re.sub(r"[aeiouy]+$", "", word) or word

    @classmethod
    def name_similarity(cls, a, b):
        """Similarity of two names from 0 to 1: the better of the plain
        spelling and the spelling-neutral skeleton (each catches pairs the
        other misses, e.g. Havilah / Hevilath and Noah / Noe)."""
        plain = SequenceMatcher(None, a.lower(), b.lower()).ratio()
        skeleton = SequenceMatcher(None, cls._name_skeleton(a), cls._name_skeleton(b)).ratio()
        return max(plain, skeleton)

    @classmethod
    def names_only_differ(cls, base_words, reading_words):
        """True when a reading differs from its base words only in how names
        are spelled ("Pison that" / "Pishon this", "Havilah" / "Hevilath").

        Both arguments are printed words. Their content words are paired in
        order and every pair must be the same word, or two capitalized words
        that are different words with a name_similarity() of at least
        NAME_SIMILARITY, or two words with the same root ("Pharez begat" /
        "Perez begot"). At least one pair must be a name pair.
        """
        def content(words):
            # Printed content words, paired with their lower case letters.
            out = []
            for w in words:
                simple = Normalizer._simple(w)
                if simple and simple not in FUNCTION_WORDS:
                    out.append((w, simple))
            return out

        base, reading = content(base_words), content(reading_words)
        if not base or len(base) != len(reading):
            return False
        names = 0
        for (b_word, b_simple), (r_word, r_simple) in zip(base, reading):
            if b_simple == r_simple:
                continue
            if (b_word[:1].isupper() and r_word[:1].isupper()
                    and cls.name_similarity(b_simple, r_simple) >= NAME_SIMILARITY):
                names += 1
                continue
            if cls._stem(b_simple) == cls._stem(r_simple):
                continue        # same root, another form (begat / begot)
            return False
        return names > 0

    @classmethod
    def signature(cls, norm, level):
        """Key used to merge readings that look the same at a printed level.

        Level 1 compares stemmed content words, level 2 compares content
        words, level 3 compares every word. Readings with the same key differ
        only in ways the chosen level does not show.
        """
        words = norm.split()
        if level >= cls.STYLE:
            return tuple(words)
        content = cls._content(words)
        if level == cls.MEANING:
            content = [cls._stem(w) for w in content]
        return tuple(sorted(content))


# =========================================================================
# The database this project writes
# =========================================================================

class PrepDatabase:
    """translation_prep.db: variation units, readings and witnesses.

    Plain SQLite with a documented layout, so the translation workbench and
    other projects can read it without this script.
    """

    TABLES = """
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

    -- Same ids as bibles.db so ids match across projects.
    CREATE TABLE IF NOT EXISTS translations (
        id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, name TEXT,
        included INTEGER NOT NULL DEFAULT 1        -- 0 = left out of the build
    );

    CREATE TABLE IF NOT EXISTS books (
        id INTEGER PRIMARY KEY, name TEXT, abbreviation TEXT, order_index INTEGER
    );

    -- One row per verse of the base text.
    CREATE TABLE IF NOT EXISTS verses (
        id INTEGER PRIMARY KEY,                    -- verse id from bibles.db
        book_id INTEGER, chapter INTEGER, verse INTEGER,
        base_text TEXT,
        compared INTEGER,                          -- translations that have this verse
        units_l1 INTEGER, units_l2 INTEGER, units_l3 INTEGER,
        disagreement REAL,                         -- 0 = all agree, higher = more spread
        name_vote INTEGER,                         -- 1 = "Lord" read as the divine name here
        base_tokens TEXT                           -- JSON [[compare form, printed word index], ...]
    );

    -- One row per place in a verse where translations differ.
    -- base_start / base_end are 0 based word positions in the base verse
    -- (after normalizing), end exclusive.
    CREATE TABLE IF NOT EXISTS units (
        id INTEGER PRIMARY KEY,
        verse_id INTEGER NOT NULL, seq INTEGER NOT NULL,
        base_start INTEGER, base_end INTEGER,
        lemma TEXT,                                -- the base words of the span
        level INTEGER,                             -- most important reading level
        agree INTEGER,                             -- translations that match the base here
        readings INTEGER,                          -- number of different readings
        wide INTEGER                               -- 1 = long entry: a free rendering of a whole clause
    );

    -- One row per distinct reading of a part of a unit. A unit is shared by
    -- all translations, but each reading covers only the base words that its
    -- translations changed (base_start..base_end, inside the unit, end
    -- exclusive), so a short reading is not hidden inside a long unit.
    CREATE TABLE IF NOT EXISTS readings (
        id INTEGER PRIMARY KEY,
        unit_id INTEGER NOT NULL,
        base_start INTEGER, base_end INTEGER,      -- part of the unit this reading replaces
        lemma TEXT,                                -- the base words of that part
        norm TEXT, display TEXT,                   -- display '' means words left out
        level INTEGER, support INTEGER             -- support = number of translations
    );

    -- Which translations give which reading.
    CREATE TABLE IF NOT EXISTS witnesses (
        reading_id INTEGER NOT NULL, translation_id INTEGER NOT NULL,
        PRIMARY KEY (reading_id, translation_id)
    ) WITHOUT ROWID;
    """

    INDEXES = """
    CREATE INDEX IF NOT EXISTS idx_verses_ref ON verses (book_id, chapter, verse);
    CREATE INDEX IF NOT EXISTS idx_units_verse ON units (verse_id);
    CREATE INDEX IF NOT EXISTS idx_readings_unit ON readings (unit_id);
    CREATE INDEX IF NOT EXISTS idx_readings_norm ON readings (norm);
    CREATE INDEX IF NOT EXISTS idx_witness_tr ON witnesses (translation_id);
    """

    def __init__(self, path):
        self.path = Path(path)
        self.conn = None

    def create_fresh(self):
        """Delete any old file and make empty tables."""
        if self.path.exists():
            self.path.unlink()
        self.conn = sqlite3.connect(str(self.path))
        self.conn.execute("PRAGMA journal_mode = OFF")
        self.conn.execute("PRAGMA synchronous = OFF")
        self.conn.executescript(self.TABLES)
        return self.conn

    def open_read(self):
        if not self.path.exists():
            sys.exit(f"{self.path} not found. Run the build step first.")
        self.conn = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True)
        return self.conn

    def finish(self, meta):
        self.conn.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", meta.items())
        self.conn.executescript(self.INDEXES)
        self.conn.commit()
        self.conn.execute("VACUUM")
        self.conn.close()


# =========================================================================
# Build step
# =========================================================================

class ApparatusBuilder:
    """Reads bibles.db, finds variation units, writes translation_prep.db."""

    def __init__(self, source, prep_db, base="KJV", exclude=(), include=(),
                 merge_gap=0, modernize=True, books=(), max_span=6):
        self.source = Path(source)
        self.prep = PrepDatabase(prep_db)
        self.base_code = base.upper()
        self.exclude = {c.upper() for c in exclude}
        self.include = {c.upper() for c in include}
        self.books = {b.lower() for b in books}
        self.normalizer = Normalizer(modernize)
        self.aligner = VerseAligner(merge_gap, max_span)
        self.classifier = LevelClassifier()
        self.merge_gap = merge_gap
        self.modernize = modernize
        self.max_span = max_span        # longer changes become their own entries

    # ------------------------------------------------------------ setup
    def _open_source(self):
        if not self.source.exists():
            sys.exit(f"Source database not found: {self.source}")
        uri = f"file:{self.source.resolve().as_posix()}?mode=ro"
        return sqlite3.connect(uri, uri=True)

    def _choose_translations(self, src, out):
        """Work out the base id and the ids to compare."""
        rows = src.execute("SELECT id, abbreviation, name FROM translations ORDER BY id").fetchall()
        by_code = {r[1].upper(): r[0] for r in rows}
        if self.base_code not in by_code:
            sys.exit(f"Base translation {self.base_code} not in {self.source.name}")
        base_id = by_code[self.base_code]
        compare = []
        for tid, code, name in rows:
            code = code.upper()
            use = tid != base_id and code not in self.exclude
            if self.include:
                use = use and code in self.include
            if use:
                compare.append(tid)
            out.execute("INSERT INTO translations VALUES (?,?,?,?)",
                        (tid, code, name, 1 if (use or tid == base_id) else 0))
        return base_id, compare

    def _book_filter(self, src):
        """Return the set of book ids to build, or None for all books."""
        if not self.books:
            return None
        ids = set()
        for bid, name, abbr in src.execute("SELECT id, name, abbreviation FROM books"):
            if name.lower() in self.books or abbr.lower() in self.books:
                ids.add(bid)
        if not ids:
            sys.exit("None of the books given with --books were found.")
        return ids

    # ------------------------------------------------------------ one verse
    def _units_for_verse(self, base_tokens, others):
        """Find the variation units of one verse.

        others : dict translation_id -> list of Tokens
        Returns a list of
            (start, end, {(part_start, part_end, norm): [display, [tids]]}, agree, wide)
        where part_start..part_end is the part of the unit a reading changes.
        wide = 1 for a long entry from one or more free renderings.
        """
        # The vote must come first, so every comparison below sees the same
        # compare forms. It changes the token lists in place.
        if divine_name_vote(others):
            for toks in [base_tokens, *others.values()]:
                apply_divine_name(toks)
        base_norms = [t.norm for t in base_tokens]
        n = len(base_norms)
        # Stems of the whole base verse. The re-diff inside a unit sees only
        # the unit's words, so it is given these for the shift join move test.
        verse_roots = {LevelClassifier._stem(w) for w in base_norms}
        # Which words are printed with a capital, for cutting at names.
        base_caps = [_capitalized(t.display) for t in base_tokens]
        per_tr = {}     # tid -> (opcodes, tokens)
        for tid, tokens in others.items():
            norms = [t.norm for t in tokens]
            if norms == base_norms:
                per_tr[tid] = None          # identical, nothing to do
                continue
            ops = self.aligner.opcodes(base_norms, norms, base_caps,
                                       [_capitalized(t.display) for t in tokens])
            per_tr[tid] = (ops, tokens, self.aligner.change_spans(ops, n, base_norms, norms))

        # Short spans (one rewording of a few words) are joined across all
        # translations into shared units. Long spans (a translation that
        # rewrote a whole clause) are kept as their own entries, so one free
        # translation does not swallow the rest of the verse into one unit.
        short_spans = []
        long_spans = defaultdict(list)      # (start, end) -> [tid]
        covered = defaultdict(list)         # tid -> [(start, end)] of its long spans
        for tid, data in per_tr.items():
            if data is None:
                continue
            for start, end in data[2]:
                if end - start > self.max_span:
                    long_spans[(start, end)].append(tid)
                    covered[tid].append((start, end))
                else:
                    short_spans.append((start, end))

        short_spans.sort()
        units = []
        for start, end in short_spans:
            if units and start < units[-1][1]:
                units[-1][1] = max(units[-1][1], end)
            else:
                units.append([start, end])

        results = []
        for start, end in units:
            lemma_norms = base_norms[start:end]
            readings = {}
            agree = 0
            for tid, data in per_tr.items():
                if data is None:
                    agree += 1
                    continue
                ops, tokens, _ = data
                overlaps = [(s, e) for s, e in covered[tid] if s < end and start < e]
                if overlaps:
                    # Part of this unit is in one of the translation's long
                    # entries, so those words are listed there. The rest of
                    # the unit is still compared, piece by piece: in Ruth 3:7
                    # NET's long entry covers "of corn and she came softly
                    # and", but its "grain" before "heap" lies outside it and
                    # would otherwise be lost when the unit grows over both.
                    # Such a translation is not counted as agreeing.
                    for p_start, p_end in self._free_pieces(start, end, overlaps):
                        self._add_reading(readings, tid, ops, tokens, p_start, p_end, n,
                                          base_norms[p_start:p_end], split=True,
                                          verse_roots=verse_roots,
                                          base_caps=base_caps[p_start:p_end])
                    continue
                if not self._add_reading(readings, tid, ops, tokens, start, end, n,
                                         lemma_norms, split=True,
                                         verse_roots=verse_roots,
                                         base_caps=base_caps[start:end]):
                    agree += 1
            if readings:
                results.append((start, end, readings, agree, 0))

        for (start, end), tids in sorted(long_spans.items()):
            readings = {}
            for tid in tids:
                ops, tokens, _ = per_tr[tid]
                # A long entry is one free rendering of a clause, so it is
                # kept whole and not cut into parts.
                self._add_reading(readings, tid, ops, tokens, start, end, n,
                                  base_norms[start:end], split=False)
            if readings:
                results.append((start, end, readings, 0, 1))
        results.sort(key=lambda r: (r[0], r[1]))
        return results

    @staticmethod
    def _free_pieces(start, end, covered):
        """Pieces of base words start..end not inside any covered (s, e) span.

        (22, 30) with (23, 30) covered gives [(22, 23)].
        """
        pieces, pos = [], start
        for s, e in sorted(covered):
            if s > pos:
                pieces.append((pos, min(s, end)))
            pos = max(pos, e)
            if pos >= end:
                break
        if pos < end:
            pieces.append((pos, end))
        return [(s, e) for s, e in pieces if s < e]

    def _add_reading(self, readings, tid, ops, tokens, start, end, n, lemma_norms,
                     split=True, verse_roots=None, base_caps=None):
        """Add one translation's reading of base words start..end to readings.
        Returns False when the translation agrees with the base here.

        A unit is the union of the changes of all translations, so it can be
        much longer than what one translation changed. With split=True the
        translation's words for the unit are compared with the unit's base
        words again, and only the parts that differ are stored, each with its
        own position. "the garden of Eden along with a whirling" against
        "the garden of Eden Cherubims and a flaming" gives two readings:
        "Cherubims and" -> "along with" and "flaming" -> "whirling", and the
        second can then group with other translations that say "whirling".
        verse_roots (stems of the whole base verse) is passed on to
        change_spans() for the shift join move test, and base_caps (which of
        the unit's base words are capitalized) to opcodes() for name cuts.
        """
        toks = VerseAligner.reading_for(ops, start, end, tokens, n)
        norms = [t.norm for t in toks]
        if norms == lemma_norms:
            return False
        if split:
            # Same aligner and rules as the whole verse, inside the unit.
            other_caps = [_capitalized(t.display) for t in toks]
            sub_ops = self.aligner.opcodes(lemma_norms, norms, base_caps,
                                           other_caps if base_caps else None)
            parts = self.aligner.change_spans(sub_ops, len(lemma_norms), lemma_norms,
                                              norms, verse_roots)
        else:
            sub_ops, parts = None, [(0, len(lemma_norms))]
        added = False
        for sub_start, sub_end in parts:
            if sub_ops is None:
                part_toks = toks
            else:
                part_toks = VerseAligner.reading_for(sub_ops, sub_start, sub_end,
                                                     toks, len(lemma_norms))
            part_norms = [t.norm for t in part_toks]
            if part_norms == lemma_norms[sub_start:sub_end]:
                continue    # can happen when an insert is widened over a match
            # Positions are stored in base verse terms, not unit terms.
            key = (start + sub_start, start + sub_end, " ".join(part_norms))
            if key not in readings:
                display = " ".join(_strip_edges(t.display) for t in part_toks)
                readings[key] = [display, []]
            # Two parts of one translation can land on the same base words
            # (a widened insert next to another change), which gives the same
            # reading twice. Each translation is counted once per reading.
            if tid not in readings[key][1]:
                readings[key][1].append(tid)
            added = True
        return added

    # ------------------------------------------------------------ build
    def build(self):
        started = time.time()
        src = self._open_source()
        out = self.prep.create_fresh()
        base_id, compare = self._choose_translations(src, out)
        out.executemany("INSERT INTO books VALUES (?,?,?,?)",
                        src.execute("SELECT id, name, abbreviation, order_index FROM books"))
        book_ids = self._book_filter(src)
        wanted = set(compare) | {base_id}

        locations = {r[0]: (r[1], r[2], r[3]) for r in src.execute(
            "SELECT id, book_id, chapter, verse_number FROM verses")}
        if book_ids is not None:
            locations = {k: v for k, v in locations.items() if v[0] in book_ids}

        # First pass: learn the vocabulary the modernizing rules need.
        print("Reading vocabulary...")
        for (text,) in src.execute("SELECT text FROM verse_texts"):
            self.normalizer.learn(text)

        print(f"Comparing {len(compare)} translations with {self.base_code}...")
        cur = out.cursor()
        verse_count = unit_count = 0
        rows = src.execute("SELECT verse_id, translation_id, text FROM verse_texts ORDER BY verse_id")
        for verse_id, group in groupby(rows, key=lambda r: r[0]):
            if verse_id not in locations:
                continue
            texts = {tid: text for _, tid, text in group if tid in wanted and text}
            base_text = texts.pop(base_id, None)
            if not base_text:
                continue
            base_tokens = self.normalizer.tokenize(base_text)
            others = {tid: self.normalizer.tokenize(t) for tid, t in texts.items()}
            # Taken before _units_for_verse changes the tokens, so the print
            # step can repeat exactly what was done to the base verse.
            name_vote = 1 if divine_name_vote(others) else 0
            units = self._units_for_verse(base_tokens, others)

            counts = Counter()
            spread = 0.0
            base_norms = [t.norm for t in base_tokens]
            # Word counts of whole verses, used to spot words that only moved.
            base_verse = Counter(base_norms)
            other_verse = {tid: Counter(t.norm for t in toks) for tid, toks in others.items()}
            # Roots of each translation's pure additions and pure omissions in
            # the whole verse, for moves across entries (see
            # LevelClassifier.level_in_context). part_pools remembers what each
            # part put in, so a part is not matched with itself.
            stem = self.classifier._stem
            content = self.classifier._content
            added_pools = defaultdict(Counter)
            dropped_pools = defaultdict(Counter)
            part_pools = {}         # (key, tid) -> (added roots, dropped roots)
            for _, _, unit_readings, _, _ in units:
                for key, (_, tids) in unit_readings.items():
                    part_start, part_end, norm = key
                    base_c = content(base_norms[part_start:part_end])
                    read_c = content(norm.split() if norm else [])
                    added = Counter(map(stem, read_c)) if not base_c else Counter()
                    dropped = Counter(map(stem, base_c)) if not read_c else Counter()
                    for tid in tids:
                        added_pools[tid].update(added)
                        dropped_pools[tid].update(dropped)
                        part_pools[(key, tid)] = (added, dropped)

            for seq, (start, end, readings, agree, wide) in enumerate(units, 1):
                lemma = " ".join(_strip_edges(t.display) for t in base_tokens[start:end])
                # key -> {level: [tids]}. The same words can be a move in one
                # translation and a real change in another (ROT has no
                # "cursed" anywhere in Gen 3:14, the others only moved it), so
                # each translation is classified on its own and the reading is
                # stored once per level. The reading is compared with the base
                # words of its own part only.
                # Roots each translation adds in this entry, per part, so an
                # omission can be checked against the translation's other
                # parts. key -> Counter of roots, and tid -> [keys] it gives.
                part_added = {}
                tid_keys = defaultdict(list)
                for key, (display, tids) in readings.items():
                    part_start, part_end, norm = key
                    part_added[key] = self.classifier.added_stems(
                        base_norms[part_start:part_end], norm.split() if norm else [])
                    for tid in tids:
                        tid_keys[tid].append(key)

                # Root counts of this entry, for moves that changed form. The
                # translation's side is the base words of the entry with each
                # of its parts swapped for its reading.
                roots_of = self.classifier.verse_roots
                unit_base_roots = roots_of(Counter(base_norms[start:end]))
                unit_other_roots = {}
                for tid, keys in tid_keys.items():
                    roots = Counter(unit_base_roots)
                    for p_start, p_end, p_norm in keys:
                        roots.subtract(roots_of(Counter(base_norms[p_start:p_end])))
                        roots.update(roots_of(Counter(p_norm.split() if p_norm else [])))
                    unit_other_roots[tid] = roots

                by_level = {}
                for key, (display, tids) in readings.items():
                    part_start, part_end, norm = key
                    split = defaultdict(list)
                    for tid in tids:
                        lvl = self.classifier.level_in_context(
                            base_norms[part_start:part_end], norm.split() if norm else [],
                            base_verse, other_verse[tid],
                            unit_base_roots, unit_other_roots[tid],
                            added_pools[tid] - part_pools[(key, tid)][0],
                            dropped_pools[tid] - part_pools[(key, tid)][1])
                        # A word "left out" whose root this translation uses
                        # in another part of the entry was moved and changed
                        # form, which is a grammar difference (level 2).
                        if lvl == LevelClassifier.MEANING and not norm:
                            added = sum((part_added[k] for k in tid_keys[tid] if k != key),
                                        Counter())
                            if self.classifier.root_found_elsewhere(
                                    base_norms[part_start:part_end], added):
                                lvl = LevelClassifier.GRAMMAR
                        # Another spelling of the same name (Pison / Pishon)
                        # is a form difference (level 2), not a meaning one.
                        if lvl == LevelClassifier.MEANING and norm and \
                                self.classifier.names_only_differ(
                                    " ".join(_strip_edges(t.display) for t in
                                             base_tokens[part_start:part_end]).split(),
                                    display.split()):
                            lvl = LevelClassifier.GRAMMAR
                        split[lvl].append(tid)
                    by_level[key] = split
                unit_level = min(min(split) for split in by_level.values())
                counts[unit_level] += 1
                # Spread: share of translations that do not agree with the base,
                # weighted so meaning differences count most.
                if others and not wide:
                    spread += (len(others) - agree) / len(others) * (4 - unit_level)
                cur.execute(
                    "INSERT INTO units (verse_id, seq, base_start, base_end, lemma,"
                    " level, agree, readings, wide) VALUES (?,?,?,?,?,?,?,?,?)",
                    (verse_id, seq, start, end, lemma, unit_level, agree, len(readings), wide))
                unit_id = cur.lastrowid
                unit_count += 1
                for key, (display, _) in readings.items():
                    part_start, part_end, norm = key
                    part_lemma = " ".join(_strip_edges(t.display)
                                          for t in base_tokens[part_start:part_end])
                    # One row per level, each with only its own translations.
                    for lvl, tids in sorted(by_level[key].items()):
                        cur.execute(
                            "INSERT INTO readings (unit_id, base_start, base_end, lemma,"
                            " norm, display, level, support) VALUES (?,?,?,?,?,?,?,?)",
                            (unit_id, part_start, part_end, part_lemma, norm, display,
                             lvl, len(tids)))
                        rid = cur.lastrowid
                        cur.executemany("INSERT INTO witnesses VALUES (?,?)",
                                        [(rid, tid) for tid in sorted(tids)])

            book_id, chapter, verse = locations[verse_id]
            # The base words as compared, with the printed word each came from.
            # Positions in units and readings count these words, so the print
            # step reads them here and does not have to split the verse again.
            token_list = json.dumps([[t.norm, t.raw_index] for t in base_tokens])
            cur.execute("INSERT INTO verses VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (verse_id, book_id, chapter, verse, base_text, len(others),
                         counts[1], counts[2], counts[3], round(spread, 3), name_vote,
                         token_list))
            verse_count += 1
            if verse_count % 2000 == 0:
                out.commit()
                print(f"  {verse_count:6d} verses  ({time.time() - started:5.0f} s)")

        self.prep.finish({
            "schema_version": SCHEMA_VERSION,
            "built_on": datetime.now().isoformat(timespec="seconds"),
            "source_file": str(self.source),
            "base_translation": self.base_code,
            "merge_gap": str(self.merge_gap),
            "max_span": str(self.max_span),
            "modernize": "yes" if self.modernize else "no",
            "levels": "1 = meaning, 2 = grammar (same roots), 3 = style (small words or order)",
        })
        src.close()
        print(f"Done: {verse_count:,} verses, {unit_count:,} variation units, "
              f"{time.time() - started:.0f} s")
        print(f"Wrote {self.prep.path}")


def _strip_edges(word):
    """Remove punctuation from both ends of a printed word."""
    return re.sub(r"^[^\w]+|[^\w']+$", "", word) or word


# =========================================================================
# Print step
# =========================================================================

# Families of translations that usually agree. When every member of a family
# gives the same reading, the family code is printed instead of each member.
# Edit this list to suit. A family is used only if all members were compared.
FAMILIES = {
    "WEB+": ("WEB", "NHE", "NHJ", "NHM"),
    "OEB+": ("OEB", "OEC"),
    "RV+": ("ERV", "ASV"),
}

SUPERSCRIPT = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")


class ApparatusPrinter:
    """Writes the compact comparison as a text file and an HTML file."""

    def __init__(self, prep_db, level=1, min_support=1, families=True):
        self.prep = PrepDatabase(prep_db)
        self.level = level
        self.min_support = min_support
        self.use_families = families

    def _load_codes(self, conn):
        """translation id -> code, and the families that can be used."""
        codes = {}
        included = set()
        for tid, code, inc in conn.execute("SELECT id, code, included FROM translations"):
            codes[tid] = code
            if inc:
                included.add(code)
        families = {}
        if self.use_families:
            for fam, members in FAMILIES.items():
                if all(m in included for m in members):
                    families[fam] = set(members)
        order = {code: i for i, code in enumerate(sorted(codes.values()))}
        return codes, families, order

    def _sigla(self, codes_list, families, order):
        """Turn a list of codes into a short string, using family codes."""
        left = set(codes_list)
        parts = []
        for fam, members in families.items():
            if members <= left:
                parts.append(fam)
                left -= members
        parts.extend(left)
        return " ".join(sorted(parts, key=lambda c: order.get(c.rstrip("+"), 0)))

    @staticmethod
    def _short_lemma(lemma):
        words = lemma.split()
        if len(words) > 4:
            return f"{words[0]} {words[1]} … {words[-1]}"
        return lemma

    def _verses(self, conn, book, chapters):
        """Yield (verse row, list of shown units) for the chosen range."""
        row = conn.execute(
            "SELECT id, name FROM books WHERE lower(name) = lower(?) OR lower(abbreviation) = lower(?)",
            (book, book)).fetchone()
        if not row:
            sys.exit(f"Book not found: {book}")
        book_id, book_name = row
        sql = ("SELECT id, chapter, verse, base_text, base_tokens FROM verses WHERE book_id = ?")
        params = [book_id]
        if chapters:
            sql += " AND chapter BETWEEN ? AND ?"
            params += list(chapters)
        sql += " ORDER BY chapter, verse"
        verses = conn.execute(sql, params).fetchall()
        if not verses:
            sys.exit("No verses in that range. Was the book included in the build?")
        return book_name, verses

    def _units_for(self, conn, verse_id, codes):
        """Units of one verse with only the readings that pass the filters.

        Returns a list of (start, end, parts), one per unit with something to
        show. parts is a list of (part start, part end, lemma, shown) in verse
        order, one per part of the unit that readings change, and shown is a
        list of (wording, codes). start..end covers the parts that are shown, so the
        entry marker goes after the last of them.

        Within each part, readings that look the same at the chosen level
        (for example "birds multiply on" and "the birds multiply in" at level
        1) are merged into one group first, and --min-support is then applied
        to whole groups, so single readings that agree with others are not
        hidden.
        """
        units = []
        for (uid,) in conn.execute(
                "SELECT id FROM units WHERE verse_id = ? ORDER BY seq", (verse_id,)):
            # (part start, part end, part lemma) -> signature -> [(norm, display, codes)]
            by_part = defaultdict(lambda: defaultdict(list))
            for rid, p_start, p_end, p_lemma, norm, display in conn.execute(
                    "SELECT id, base_start, base_end, lemma, norm, display FROM readings"
                    " WHERE unit_id = ? AND level <= ? ORDER BY support DESC, display",
                    (uid, self.level)):
                tr = [codes[t] for (t,) in conn.execute(
                    "SELECT translation_id FROM witnesses WHERE reading_id = ?", (rid,))]
                signature = LevelClassifier.signature(norm, self.level)
                by_part[(p_start, p_end, p_lemma)][signature].append((norm, display, tr))
            # Parts that are the same change cut at different word boundaries
            # are merged before --min-support is applied.
            by_part = self._merge_same_change(by_part)
            # Groups too small to show on their own are counted with a
            # narrower group whose change they contain.
            by_part = self._merge_contained(by_part, self.min_support)
            parts = []
            for (p_start, p_end, p_lemma), groups in sorted(by_part.items()):
                shown = []
                for members in groups.values():
                    all_codes = [c for _, _, tr in members for c in tr]
                    if len(all_codes) >= self.min_support:
                        shown.append((self._group_wording(members), all_codes))
                shown.sort(key=lambda r: -len(r[1]))    # largest group first
                if shown:
                    parts.append((p_start, p_end, p_lemma, shown))
            if parts:
                start = min(pt[0] for pt in parts)
                end = max(pt[1] for pt in parts)
                units.append((start, end, parts))
        # Number entries in the order their markers appear in the verse.
        units.sort(key=lambda u: (u[1], u[0]))
        return units

    @staticmethod
    def _merge_same_change(by_part):
        """Merge parts of one entry that are the same change cut at different
        word boundaries ("And Adam] The man" and "Adam] the man", or
        "and replenish] fill" and "replenish] fill").

        by_part maps (start, end, lemma) -> signature -> [(norm, display,
        codes)]. Two groups are the same change when their parts overlap in
        the verse, their base words have the same content words, and their
        readings have the same signature. The overlap test keeps two places
        apart that happen to have the same words (the two "sorrow"s of Gen
        3:16). The merged group goes to the part of its largest member, so
        the base words and wording printed are the ones most translations
        use.
        """
        def content(lemma):
            # Compare form of the printed base words, content words only.
            words = [Normalizer._simple(w) for w in lemma.split()]
            return tuple(LevelClassifier._content([w for w in words if w]))

        # (content, signature) -> clusters, each [start, end, part, members,
        # size of its part]. Parts are taken in verse order, so the result
        # does not depend on dictionary order.
        merged = defaultdict(list)
        for part, groups in sorted(by_part.items()):
            for sig, members in groups.items():
                size = sum(len(tr) for _, _, tr in members)
                clusters = merged[(content(part[2]), sig)]
                for cluster in clusters:
                    if part[0] < cluster[1] and cluster[0] < part[1]:   # overlap
                        cluster[0] = min(cluster[0], part[0])
                        cluster[1] = max(cluster[1], part[1])
                        cluster[3].extend(members)
                        if size > cluster[4]:
                            cluster[2], cluster[4] = part, size     # larger part wins
                        break
                else:
                    clusters.append([part[0], part[1], part, list(members), size])
        out = defaultdict(dict)
        for (_, sig), clusters in merged.items():
            for _, _, part, members, _ in clusters:
                # Best supported members first, as _group_wording() expects.
                members.sort(key=lambda m: -len(m[2]))
                out[part][sig] = members
        return out

    @staticmethod
    def _change(lemma, norm):
        """(added, dropped) content stems of a reading against its base words.

        lemma is the printed base text of the part, norm the reading's
        compare form. Only content words count, stemmed, so "die a death"
        against "die" adds {"death"} and drops nothing.
        """
        base = {LevelClassifier._stem(w) for w in LevelClassifier._content(
            [w for w in (Normalizer._simple(x) for x in lemma.split()) if w])}
        new = {LevelClassifier._stem(w)
               for w in LevelClassifier._content(norm.split())}
        return new - base, base - new

    @classmethod
    def _merge_contained(cls, by_part, min_support):
        """Count a small group with a narrower group whose change it contains.

        One translation can make the same change as others plus one more next
        to it, and then its part is wider and its reading different: "surely
        die] die the death" (Gen 3:4 DRC) holds "die] die a death" (CPD), and
        "flesh instead thereof] place with flesh" (Gen 2:21 NET) holds
        "flesh] place with flesh" (JPS). Each alone has too few translations
        for --min-support, so both were hidden.

        A group A is merged into a group B when A has fewer translations than
        min_support, B's part lies inside A's part (and is not the same
        part), B adds at least one content word, and A adds every content
        word B adds and drops every content word B drops. When B also drops
        words (a replacement), A must add exactly B's words and nothing more,
        so a new word in A is never paired with the wrong old word, and A
        must still have every base word B keeps. A's translations
        are then listed with B's best wording, since they share that change;
        A's extra change is not shown, as it was not shown before either.
        Groups that pass min_support alone are never merged, so nothing
        changes at --min-support 1. When several groups could take A, the
        one with the most translations wins (then the earliest, for a stable
        result).
        """
        if min_support <= 1:
            return by_part

        def support(members):
            return sum(len(tr) for _, _, tr in members)

        def kept(lemma, norm):
            """Base words (any kind) the reading still has: "die] die a
            death" keeps "die"."""
            words = set(norm.split())
            return {w for w in (Normalizer._simple(x) for x in lemma.split())
                    if w and w in words}

        # Every group with its part, signature, change and kept base words.
        groups = []
        for part, sigs in by_part.items():
            for sig, members in sigs.items():
                norm = members[0][0]
                groups.append((part, sig, members, cls._change(part[2], norm),
                               kept(part[2], norm)))
        moves = []      # (small group, target group)
        for a in groups:
            a_part, _, a_members, (a_add, a_drop), _ = a
            a_words = set(a_members[0][0].split())
            if support(a_members) >= min_support:
                continue
            targets = []
            for b in groups:
                b_part, _, b_members, (b_add, b_drop), b_kept = b
                if b is a or b_part == a_part:
                    continue
                inside = a_part[0] <= b_part[0] and b_part[1] <= a_part[1]
                # When B replaces words, A may add nothing more than B adds,
                # or there is no telling which of A's new words stands for
                # B's dropped ones ("herb bearing] plant seeding" is not
                # "herb] seed").
                # A must also still have every base word B keeps, or B's
                # wording claims a word A left out ("without] waste and
                # without" is not "was without form] had become waste").
                if (inside and b_add and b_add <= a_add and b_drop <= a_drop
                        and (not b_drop or a_add == b_add)
                        and b_kept <= a_words):
                    targets.append(b)
            if targets:
                best = max(targets, key=lambda b: (support(b[2]), -b[0][0], -b[0][1]))
                moves.append((a, best))
        out = defaultdict(dict)
        for part, sigs in by_part.items():
            for sig, members in sigs.items():
                out[part][sig] = list(members)
        for (a_part, a_sig, a_members, _, _), (b_part, b_sig, _, _, _) in moves:
            if a_sig not in out[a_part] or b_sig not in out[b_part]:
                continue    # already moved, or its target was moved away
            target = out[b_part][b_sig]
            norm, display, _ = target[0]
            # A's translations under B's best wording.
            target.append((norm, display, [c for _, _, tr in a_members for c in tr]))
            target.sort(key=lambda m: -len(m[2]))
            del out[a_part][a_sig]
        return {part: sigs for part, sigs in out.items() if sigs}

    @staticmethod
    def _group_wording(members):
        """Choose the wording printed for a group of merged readings.

        members is a list of (norm, display, codes). The wording used by the
        most translations wins. On a tie (often every reading has one
        translation), the wording that is closest to all the others is used,
        so the printed text is the most typical one and not simply the first
        in alphabetical order. Each member's closeness is weighted by how
        many translations use the other wording.
        """
        top = max(len(tr) for _, _, tr in members)
        candidates = [m for m in members if len(m[2]) == top]
        if len(candidates) == 1:
            return candidates[0][1]

        def closeness(cand):
            """Sum of word similarity to every other member of the group."""
            words = cand[0].split()
            return sum(len(other[2]) * SequenceMatcher(None, words, other[0].split()).ratio()
                       for other in members if other is not cand)

        # max() keeps the first of equal scores, and members are already in
        # alphabetical order, so the choice is stable from run to run.
        return max(candidates, key=closeness)[1]

    @staticmethod
    def _base_tokens(token_list):
        """Tokens of the base verse as the build stored them (verses.base_tokens),
        so word positions line up exactly. Only the compare form and the
        printed word index are needed here."""
        return [Token("", norm, raw_index) for norm, raw_index in json.loads(token_list)]

    @staticmethod
    def _occurrence(parts, p_start, p_end, lemma, tokens):
        """Label telling which occurrence of its base words a part is, or ''.

        Only needed when another part of the same entry has the same base
        words at another place (Gen 3:16 has "thy sorrow" and "in sorrow" in
        one entry). The number counts occurrences in the whole verse, so
        " (2)" is the second "sorrow" of the verse.
        """
        if not any(pt[2].lower() == lemma.lower() and pt[0] != p_start for pt in parts):
            return ""
        target = [t.norm for t in tokens[p_start:p_end]]
        width = len(target)
        starts = [i for i in range(len(tokens) - width + 1)
                  if [t.norm for t in tokens[i:i + width]] == target]
        return f" ({starts.index(p_start) + 1})" if p_start in starts else ""

    @staticmethod
    def _marked_text(base_text, units, tokens):
        """Base verse with entry numbers after the last word of each unit.

        units must already be numbered 1, 2, 3 ... in reading order, and
        tokens come from _base_tokens(). Returns a list of (printed word,
        "1,2" or None) pieces so text and HTML output can show the markers
        in their own way.
        """
        markers = defaultdict(list)
        for i, (start, end, _) in enumerate(units, 1):
            if 0 < end <= len(tokens):
                markers[tokens[end - 1].raw_index].append(str(i))
        return [(word, ",".join(markers[n]) if n in markers else None)
                for n, word in enumerate(base_text.split())]

    def write(self, book, chapters, out_stem):
        conn = self.prep.open_read()
        codes, families, order = self._load_codes(conn)
        book_name, verses = self._verses(conn, book, chapters)

        text_lines = []
        html_parts = []
        title = f"{book_name}" + (f" {chapters[0]}-{chapters[1]}" if chapters else "")
        legend = [f"{fam} = {' '.join(sorted(m))}" for fam, m in families.items()]
        # List only translations that have text in this range (a New
        # Testament translation has nothing to say about Genesis).
        first, last = verses[0][0], verses[-1][0]   # verse ids of the range
        included = [c for (c,) in conn.execute(
            "SELECT DISTINCT t.code FROM translations t"
            "  JOIN witnesses w ON w.translation_id = t.id"
            "  JOIN readings r ON r.id = w.reading_id"
            "  JOIN units u ON u.id = r.unit_id"
            " WHERE t.included = 1 AND u.verse_id BETWEEN ? AND ? ORDER BY t.code",
            (first, last))]
        header = (f"{title}: base text KJV, readings at level {self.level} or lower"
                  f" (1 meaning, 2 grammar, 3 style)"
                  + (f", shared by at least {self.min_support} translations" if self.min_support > 1 else ""))
        text_lines += [header, "Translations: " + " ".join(included)]
        if legend:
            text_lines.append("Families: " + "; ".join(legend))
        text_lines.append("om. = words left out")

        html_parts.append(f"<h1>{html.escape(title)}</h1>")
        html_parts.append(f"<p class='key'>{html.escape(header)}.<br>Translations: "
                          f"{html.escape(' '.join(included))}."
                          + (f"<br>Families: {html.escape('; '.join(legend))}." if legend else "")
                          + "<br><i>om.</i> = words left out.</p>")

        shown_units = quiet_verses = 0
        current_chapter = None
        for verse_id, chapter, verse, base_text, token_list in verses:
            if chapter != current_chapter:
                current_chapter = chapter
                text_lines.append(f"\n{book_name} {chapter}")
                html_parts.append(f"<h2>{html.escape(book_name)} {chapter}</h2>")
            units = self._units_for(conn, verse_id, codes)
            tokens = self._base_tokens(token_list)
            pieces = self._marked_text(base_text, units, tokens)

            # ---- plain text
            words = [p + (str(m).translate(SUPERSCRIPT) if m else "") for p, m in pieces]
            text_lines.append(f"{verse} " + " ".join(words))
            # ---- HTML
            hwords = [html.escape(p) + (f"<sup>{m}</sup>" if m else "") for p, m in pieces]
            html_parts.append(f"<p class='v'><b>{verse}</b> " + " ".join(hwords) + "</p>")

            if not units:
                quiet_verses += 1
                continue
            app_text = []
            app_html = []
            for i, (start, end, parts) in enumerate(units, 1):
                # One entry per unit. Each part prints as "base words]
                # readings", and the parts of one entry are joined with "; ".
                part_text = []
                part_html = []
                for p_start, p_end, lemma, shown in parts:
                    lem = (self._short_lemma(lemma)
                           + self._occurrence(parts, p_start, p_end, lemma, tokens))
                    rd_text = []
                    rd_html = []
                    for display, trs in shown:
                        sig = self._sigla(trs, families, order)
                        reading = display if display else "om."
                        rd_text.append(f"{reading} {sig}")
                        shown_reading = (html.escape(display) if display else "<i>om.</i>")
                        rd_html.append(f"{shown_reading} <span class='sig'>{html.escape(sig)}</span>")
                    part_text.append(f"{lem}] " + " | ".join(rd_text))
                    part_html.append(f"{html.escape(lem)}] " + " | ".join(rd_html))
                app_text.append(f"{i} " + "; ".join(part_text))
                app_html.append(f"<sup>{i}</sup>" + "; ".join(part_html))
                shown_units += 1
            text_lines.append("    " + "   ".join(app_text))
            html_parts.append("<p class='app'>" + " &nbsp; ".join(app_html) + "</p>")

        # ---- write the files
        out_stem = Path(out_stem)
        out_stem.parent.mkdir(parents=True, exist_ok=True)
        txt_path = out_stem.with_suffix(".txt")
        txt_path.write_text("\n".join(text_lines) + "\n", encoding="utf-8")
        html_path = out_stem.with_suffix(".html")
        html_path.write_text(HTML_PAGE.format(title=html.escape(title),
                                              body="\n".join(html_parts)), encoding="utf-8")

        # ---- size report: how much smaller than printing every translation
        full_chars = 0
        ids = [v[0] for v in verses]
        src_file = conn.execute("SELECT value FROM meta WHERE key='source_file'").fetchone()
        if src_file and Path(src_file[0]).exists():
            src = sqlite3.connect(f"file:{Path(src_file[0]).as_posix()}?mode=ro", uri=True)
            inc_ids = [t for (t,) in conn.execute("SELECT id FROM translations WHERE included = 1")]
            q = (f"SELECT SUM(LENGTH(text)) FROM verse_texts WHERE verse_id IN ({','.join('?'*len(ids))})"
                 f" AND translation_id IN ({','.join('?'*len(inc_ids))})")
            full_chars = src.execute(q, ids + inc_ids).fetchone()[0] or 0
            src.close()
        out_chars = len(txt_path.read_text(encoding="utf-8"))
        print(f"{len(verses):,} verses, {shown_units:,} apparatus entries, "
              f"{quiet_verses:,} verses with nothing to show at this level")
        if full_chars:
            print(f"Size: {out_chars:,} characters, against {full_chars:,} to print "
                  f"every translation in full ({out_chars / full_chars:.1%})")
        print(f"Wrote {txt_path}\nWrote {html_path}")
        conn.close()


HTML_PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>
  /* Two columns on paper, like a reference Bible. */
  @page {{ size: letter; margin: 0.6in; }}
  body {{ font-family: Georgia, 'Times New Roman', serif; font-size: 11pt;
         line-height: 1.35; max-width: 9in; margin: auto; padding: 1em; }}
  .cols {{ column-count: 2; column-gap: 0.35in; }}
  h1 {{ font-size: 16pt; margin: 0 0 4pt; }}
  h2 {{ font-size: 12pt; margin: 8pt 0 2pt; column-span: none; break-after: avoid; }}
  p {{ margin: 0; }}
  .key {{ font-size: 9pt; color: #444; margin-bottom: 8pt; }}
  .v {{ margin-top: 3pt; break-after: avoid; }}
  .app {{ font-size: 8.5pt; line-height: 1.25; color: #333; padding-left: 0.8em;
          break-inside: avoid; }}
  .sig {{ font-variant: small-caps; color: #666; }}
  sup {{ font-size: 7pt; color: #a33; }}
</style></head>
<body><div class="cols">
{body}
</div></body></html>
"""


# =========================================================================
# Command line
# =========================================================================

def _parse_chapters(value):
    """'3' -> (3, 3); '1-5' -> (1, 5)."""
    if not value:
        return None
    if "-" in value:
        a, b = value.split("-", 1)
        return int(a), int(b)
    return int(value), int(value)


def main():
    parser = argparse.ArgumentParser(description="Distill Bible translation differences.")
    sub = parser.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build", help="compare translations and write translation_prep.db")
    b.add_argument("--source", default=str(DEFAULT_SOURCE), help="path to bibles.db")
    b.add_argument("--db", default=str(DEFAULT_PREP_DB), help="translation_prep.db to write")
    b.add_argument("--base", default="KJV", help="base translation code")
    b.add_argument("--exclude", nargs="*", default=[],
                   help="more translation codes to leave out")
    b.add_argument("--all", action="store_true",
                   help="also compare the old translations: " + " ".join(OLD_TRANSLATIONS))
    b.add_argument("--include", nargs="*", default=[], help="compare only these codes")
    b.add_argument("--books", nargs="*", default=[], help="only these books (name or abbreviation)")
    b.add_argument("--merge-gap", type=int, default=0,
                   help="join changes separated by this many matching words (default 0)")
    b.add_argument("--max-span", type=int, default=6,
                   help="changes longer than this many words are listed as their own entry")
    b.add_argument("--no-modernize", action="store_true",
                   help="count archaic forms (thee/you, hath/has) as differences")

    p = sub.add_parser("print", help="write the compact comparison for a book")
    p.add_argument("--db", default=str(DEFAULT_PREP_DB), help="translation_prep.db to read")
    p.add_argument("--book", required=True, help="book name or abbreviation")
    p.add_argument("--chapters", help="chapter or range, for example 3 or 1-5")
    p.add_argument("--level", type=int, default=1, choices=(1, 2, 3),
                   help="1 meaning only, 2 add grammar, 3 add style")
    p.add_argument("--min-support", type=int, default=1,
                   help="show only readings shared by at least this many translations")
    p.add_argument("--no-families", action="store_true", help="list every translation code")
    p.add_argument("--out", help="output file name without extension (default in output folder)")

    args = parser.parse_args()
    if args.command == "build":
        exclude = list(args.exclude) + ([] if args.all else list(OLD_TRANSLATIONS))
        ApparatusBuilder(args.source, args.db, args.base, exclude, args.include,
                         args.merge_gap, not args.no_modernize, args.books,
                         args.max_span).build()
    else:
        chapters = _parse_chapters(args.chapters)
        stem = args.out or str(HERE / "output" / (
            f"{args.book.replace(' ', '_')}"
            + (f"_{chapters[0]}-{chapters[1]}" if chapters else "")
            + f"_L{args.level}"))
        ApparatusPrinter(args.db, args.level, args.min_support,
                         not args.no_families).write(args.book, chapters, stem)


if __name__ == "__main__":
    main()
