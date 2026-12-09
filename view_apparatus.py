#!/usr/bin/env python3
"""
Browse and search translation_prep.db in a web browser.

    python3 view_apparatus.py                 # opens http://127.0.0.1:8000
    python3 view_apparatus.py --port 8080 --no-browser
    python3 view_apparatus.py --db /tmp/other.db
    python3 view_apparatus.py --source /path/to/bibles.db

The page shows one chapter at a time, laid out like the printed comparison
(base verse with entry numbers, then the entries), with the same filters as
`build_apparatus.py print`: level (1 meaning, 2 grammar, 3 style), minimum
number of translations, and family codes. "Only readings of" limits the
chapter to one translation's readings (each still lists every translation
that shares it, with the chosen one in bold). Clicking a verse number
opens every translation's full text of that verse (from bibles.db), with
the words that differ from the KJV marked, and in the KJV row the words
other translations leave out (with how many). Searches:

  * KJV text        verses whose base text contains the words
  * Readings        readings whose wording contains the words ("redeem")
  * Changed words   readings whose base words contain the words ("kinsman")

Typing a reference ("Ruth 3:13", "Gen 1", "1 Sam 17:4") jumps there.
Readings and changed-word searches can be limited to one translation.
They only find wording that differs from the base text: where a translation
agrees with the KJV, the build stores nothing for it.

The Stop viewer button (bottom of the left column) shuts the program down.

Only the Python standard library is used. The server listens on 127.0.0.1
only, so it is not reachable from other machines, and it opens the database
read-only, so browsing can never change it.
"""

import argparse
import json
import re
import sqlite3
import threading
import webbrowser
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

# The printer's own code is reused, so the viewer groups, filters and labels
# readings exactly as the printed files do.
from difflib import SequenceMatcher

from build_apparatus import (DEFAULT_PREP_DB, FUNCTION_WORDS, NAME_SIMILARITY, ApparatusPrinter,
                             LevelClassifier, Normalizer, _capitalized,
                             apply_divine_name, divine_name_vote)

# Most search results returned at once. The page says when there are more.
SEARCH_LIMIT = 300

# Rows read from SQLite before the whole-word filter is applied in Python.
# Common words ("the") match far more rows than can be shown anyway.
SEARCH_SCAN_LIMIT = 20000


# =========================================================================
# Database access
# =========================================================================

class Viewer:
    """Answers the page's questions from translation_prep.db.

    Every request opens its own read-only connection, because the server
    handles requests on several threads and SQLite connections should not be
    shared between threads.
    """

    def __init__(self, db_path, source=None):
        self.db_path = Path(db_path)
        # bibles.db, for the full texts. By default the file the build read
        # (stored in the meta table); --source overrides it.
        self.source = Path(source) if source else None
        if not self.db_path.exists():
            raise SystemExit(f"{self.db_path} not found. Run build_apparatus.py build first.")

    def _connect(self):
        """New read-only connection to the database."""
        return sqlite3.connect(f"file:{self.db_path.as_posix()}?mode=ro", uri=True)

    # ------------------------------------------------------------ books
    def books(self):
        """Books that have verses in the database, in Bible order, each with
        its list of chapters, plus the translation codes and build notes."""
        conn = self._connect()
        try:
            books = []
            for book_id, name, abbr in conn.execute(
                    "SELECT id, name, abbreviation FROM books ORDER BY order_index, id"):
                chapters = [c for (c,) in conn.execute(
                    "SELECT DISTINCT chapter FROM verses WHERE book_id = ? ORDER BY chapter",
                    (book_id,))]
                if chapters:
                    books.append({"id": book_id, "name": name, "abbr": abbr or "",
                                  "chapters": chapters})
            translations = [{"code": code, "name": name or ""} for code, name in conn.execute(
                "SELECT code, name FROM translations WHERE included = 1 ORDER BY code")]
            meta = dict(conn.execute("SELECT key, value FROM meta"))
            return {"books": books, "translations": translations,
                    "base": meta.get("base_translation", "KJV"),
                    "built_on": meta.get("built_on", "")}
        finally:
            conn.close()

    # ------------------------------------------------------------ chapter
    def chapter(self, book_id, chapter, level, min_support, families, translation=None):
        """One chapter as the printer would show it, as plain data.

        Returns the verses, each with its words (and the entry numbers that
        follow each word) and its entries. An entry is a list of parts, and a
        part is the base words with the readings shown for them.

        With translation (a code), only that translation's readings are kept
        (see _only_translation), and the entry numbers are counted again.
        """
        printer = ApparatusPrinter(self.db_path, level=level, min_support=min_support,
                                   families=families)
        conn = self._connect()
        try:
            codes, family_sets, order = printer._load_codes(conn)
            name = conn.execute("SELECT name FROM books WHERE id = ?", (book_id,)).fetchone()
            if not name:
                return {"error": "Book not found."}
            rows = conn.execute(
                "SELECT id, verse, base_text, base_tokens FROM verses"
                " WHERE book_id = ? AND chapter = ? ORDER BY verse",
                (book_id, chapter)).fetchall()
            verses = []
            for verse_id, verse, base_text, token_list in rows:
                units = printer._units_for(conn, verse_id, codes)
                if translation:
                    units = self._only_translation(units, translation)
                tokens = printer._base_tokens(token_list)
                pieces = printer._marked_text(base_text, units, tokens)
                entries = []
                for start, end, parts in units:
                    shown_parts = []
                    for p_start, p_end, lemma, shown in parts:
                        label = (printer._short_lemma(lemma)
                                 + printer._occurrence(parts, p_start, p_end, lemma, tokens))
                        readings = [{
                            "text": display,          # '' means words left out
                            "sigla": printer._sigla(trs, family_sets, order),
                            # Every code, for the tooltip when families are used.
                            "codes": sorted(trs, key=lambda c: order.get(c, 0)),
                        } for display, trs in shown]
                        shown_parts.append({"lemma": label, "full_lemma": lemma,
                                            "readings": readings})
                    entries.append(shown_parts)
                verses.append({"id": verse_id, "verse": verse, "words": pieces,
                               "entries": entries})
            legend = {fam: sorted(m) for fam, m in family_sets.items()}
            return {"book": name[0], "book_id": book_id, "chapter": chapter,
                    "verses": verses, "families": legend}
        finally:
            conn.close()

    @staticmethod
    def _only_translation(units, code):
        """Keep only the readings that include the translation code.

        units is the printer's list of (start, end, parts), where a part is
        (part start, part end, lemma, shown) and shown is a list of
        (wording, codes). A reading keeps all its codes, so the page still
        shows who agrees with the translation. Parts and entries left with
        no reading are dropped, each entry's start..end is narrowed to the
        parts that remain (so its marker moves to the right word), and the
        entries are put back in marker order, as the printer does.
        """
        kept = []
        for _start, _end, parts in units:
            new_parts = []
            for p_start, p_end, lemma, shown in parts:
                mine = [(display, trs) for display, trs in shown if code in trs]
                if mine:
                    new_parts.append((p_start, p_end, lemma, mine))
            if new_parts:
                kept.append((min(pt[0] for pt in new_parts),
                             max(pt[1] for pt in new_parts), new_parts))
        kept.sort(key=lambda u: (u[1], u[0]))
        return kept

    # ------------------------------------------------------------ full texts
    def _source_path(self, conn):
        """Path of bibles.db, or None when it cannot be found."""
        if self.source:
            return self.source if self.source.exists() else None
        row = conn.execute("SELECT value FROM meta WHERE key = 'source_file'").fetchone()
        if row and Path(row[0]).exists():
            return Path(row[0])
        return None

    def texts(self, verse_id):
        """Every included translation's full text of one verse, base first.

        Verse and translation ids are the same in both databases. Each text
        comes as a list of printed words, and each word as a list of pieces
        [text, changed, left out by]. Most words are one piece; a word the
        build splits ("Beth-lehem-judah" into "Bethlehem" and "Judah") is cut
        into its pieces (see _pieces_of), so each can be marked on its own.
        changed marks what differs from the base text after the build's
        smoothing (thee / you, old spellings, the divine name and so on), so
        only real differences are marked. "same" is True when the whole verse
        matches the base after smoothing.

        In the base text, "left out by" lists the codes of the translations
        that leave the piece out (empty in other texts). A word counts as left out when
        the comparison drops it with nothing in its place and the translation
        is short of it: only as many dropped copies are marked as the base
        has more of the word than the translation, where other forms of the
        root and other spellings of a name count as the same word (see
        _same_word). So a word that only moved, changed form or was
        respelled is not counted.
        """
        conn = self._connect()
        try:
            source = self._source_path(conn)
            if source is None:
                return {"error": "bibles.db not found. Start the viewer with --source PATH."}
            base_code = dict(conn.execute("SELECT key, value FROM meta")).get(
                "base_translation", "KJV")
            included = {tid: code for tid, code in conn.execute(
                "SELECT id, code FROM translations WHERE included = 1")}
        finally:
            conn.close()
        src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
        try:
            rows = src.execute(
                "SELECT t.id, t.abbreviation, t.name, vt.text FROM verse_texts vt"
                "  JOIN translations t ON t.id = vt.translation_id"
                " WHERE vt.verse_id = ?", (verse_id,)).fetchall()
        finally:
            src.close()
        rows = [r for r in rows if r[0] in included or r[1] == base_code]
        if not rows:
            return {"error": "No texts for this verse in bibles.db."}

        # A fresh normalizer that has learned only this verse's texts: enough
        # to join dashed names that most translations write as one word
        # ("Beth-lehem" / "Bethlehem"), without reading the whole Bible.
        normalizer = Normalizer()
        for row in rows:
            normalizer.learn(row[3])
        tokens = {row[1]: normalizer.tokenize(row[3]) for row in rows}
        # The divine name vote, as in the build ("Lord" read as the name).
        others = {code: toks for code, toks in tokens.items() if code != base_code}
        if divine_name_vote(others):
            for toks in tokens.values():
                apply_divine_name(toks)
        base_toks = tokens.get(base_code, [])
        base_norms = [t.norm for t in base_toks]
        base_counts = Counter(base_norms)

        changed = {}                    # code -> token numbers it changed
        left_out = defaultdict(list)    # base token number -> codes
        for code, toks in tokens.items():
            if code == base_code or not base_norms:
                continue
            norms = [t.norm for t in toks]
            counts = Counter(norms)
            marks = set()
            ops = SequenceMatcher(None, base_norms, norms, autojunk=False).get_opcodes()
            for tag, i1, i2, j1, j2 in ops:
                if tag in ("replace", "insert"):
                    marks.update(range(j1, j2))
            # Left out: base words the comparison drops with nothing in their
            # place. A word that only moved (or changed form, or is another
            # spelling of a name) is not left out, so for each word only the
            # translation's shortfall is marked: how many more times the base
            # has it than the translation, counting other forms of the root
            # and other spellings of a name as the same word (_same_word).
            # "Then went Boaz up" / "Booz went up" has no shortfall; LEB in
            # Ruth 3:13 has "redeem" three times against four, so one of the
            # dropped ones is marked. The earliest dropped ones are marked.
            marked = Counter()          # word key -> dropped copies marked so far
            # Base positions the translation replaces with other words.
            replaced_at = {i for tag, i1, i2, _j1, _j2 in ops if tag == "replace"
                           for i in range(i1, i2)}
            for tag, i1, i2, j1, j2 in ops:
                if tag != "delete":
                    continue
                for i in range(i1, i2):
                    tok = base_toks[i]
                    if base_norms[i] in FUNCTION_WORDS:
                        # Small words: exact counts only. They occur
                        # everywhere, so other forms are not looked for.
                        key = ("small", base_norms[i])
                        shortfall = base_counts[base_norms[i]] - counts[base_norms[i]]
                    else:
                        same_base = [k for k, b in enumerate(base_toks) if _same_word(tok, [b])]
                        key = ("word", same_base[0])    # first copy names the word
                        shortfall = len(same_base) - sum(1 for t in toks if _same_word(tok, [t]))
                        # Copies replaced by other words take their share of
                        # the shortfall first: that is where the translation
                        # rewords them, shown as a change in its own row
                        # ("of whom Boaz spake" / "of whom he had spoken").
                        # Only the rest is charged to dropped copies, so the
                        # first Boaz of Ruth 4:1, which only moved, is not.
                        shortfall -= sum(1 for k in same_base if k in replaced_at)
                    if marked[key] >= shortfall:
                        continue
                    marked[key] += 1
                    left_out[i].append(code)
            changed[code] = marks

        out = []
        for tid, code, name, text in sorted(rows, key=lambda r: (r[1] != base_code, r[1])):
            toks = tokens[code]
            norms = [t.norm for t in toks]
            mine = changed.get(code, set())
            gone = left_out if code == base_code else {}
            words = []
            for pieces in _pieces_of(text, toks):
                words.append([[piece, any(k in mine for k in ks),
                               sorted({c for k in ks for c in gone.get(k, [])})]
                              for piece, ks in pieces])
            out.append({"code": code, "name": name or "", "words": words,
                        "same": code != base_code and norms == base_norms})
        return {"base": base_code, "texts": out}

    # ------------------------------------------------------------ search
    def search(self, query, mode, level, translation, book_id, whole_word):
        """Search the base text or the readings.

        mode is "text" (KJV verse text), "reading" (wording of a reading) or
        "lemma" (the base words a reading replaces). Matching ignores case.
        With whole_word, "redeem" does not match "redeemer". translation
        (a code) and book_id limit reading searches; level limits them to
        readings of that level or lower.
        """
        query = query.strip()
        if not query:
            return {"results": [], "more": False}
        # LIKE does the rough match in SQLite; % and _ in the query are taken
        # literally. The exact (and whole-word) test is done in Python.
        like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        flags = re.IGNORECASE
        pattern = re.compile(r"\b" + re.escape(query) + r"\b" if whole_word
                             else re.escape(query), flags)
        conn = self._connect()
        try:
            results = []
            more = False
            if mode == "text":
                sql = ("SELECT b.id, b.name, v.chapter, v.verse, v.base_text"
                       "  FROM verses v JOIN books b ON b.id = v.book_id"
                       " WHERE v.base_text LIKE ? ESCAPE '\\'")
                params = [like]
                if book_id:
                    sql += " AND v.book_id = ?"
                    params.append(book_id)
                sql += " ORDER BY b.order_index, v.chapter, v.verse LIMIT ?"
                params.append(SEARCH_SCAN_LIMIT)
                for bid, name, chapter, verse, text in conn.execute(sql, params):
                    if not pattern.search(text):
                        continue
                    if len(results) == SEARCH_LIMIT:
                        more = True
                        break
                    results.append({"book_id": bid, "book": name, "chapter": chapter,
                                    "verse": verse, "text": text})
            else:
                column = "r.display" if mode == "reading" else "r.lemma"
                sql = ("SELECT b.id, b.name, v.chapter, v.verse, r.lemma, r.display, r.level,"
                       "       (SELECT group_concat(t.code, ' ') FROM witnesses w"
                       "          JOIN translations t ON t.id = w.translation_id"
                       "         WHERE w.reading_id = r.id) AS codes"
                       "  FROM readings r"
                       "  JOIN units u ON u.id = r.unit_id"
                       "  JOIN verses v ON v.id = u.verse_id"
                       "  JOIN books b ON b.id = v.book_id"
                       f" WHERE {column} LIKE ? ESCAPE '\\' AND r.level <= ?")
                params = [like, level]
                if translation:
                    sql += (" AND EXISTS (SELECT 1 FROM witnesses w JOIN translations t"
                            " ON t.id = w.translation_id"
                            " WHERE w.reading_id = r.id AND t.code = ?)")
                    params.append(translation)
                if book_id:
                    sql += " AND v.book_id = ?"
                    params.append(book_id)
                sql += " ORDER BY b.order_index, v.chapter, v.verse, r.base_start LIMIT ?"
                params.append(SEARCH_SCAN_LIMIT)
                for bid, name, chapter, verse, lemma, display, lvl, codes in conn.execute(sql, params):
                    if not pattern.search(display if mode == "reading" else lemma):
                        continue
                    if len(results) == SEARCH_LIMIT:
                        more = True
                        break
                    results.append({"book_id": bid, "book": name, "chapter": chapter,
                                    "verse": verse, "lemma": lemma, "reading": display,
                                    "level": lvl, "codes": sorted((codes or "").split())})
            return {"results": results, "more": more}
        finally:
            conn.close()

    # ------------------------------------------------------------ references
    def find_reference(self, text):
        """Book id, chapter and verse for a reference such as "Ruth 3:13",
        "gen 1" or "1 Sam 17:4", or None when the text is not a reference.
        The book may be its full name, its abbreviation, or the start of its
        name ("Deut")."""
        match = re.fullmatch(r"\s*((?:[1-3]\s*)?[A-Za-z][A-Za-z .]*?)\s*(\d+)(?:\s*[:.]\s*(\d+))?\s*",
                             text)
        if not match:
            return None
        book_text = re.sub(r"\s+", " ", match.group(1).replace(".", "")).strip().lower()
        squeezed = book_text.replace(" ", "")
        conn = self._connect()
        try:
            found = None
            for book_id, name, abbr in conn.execute(
                    "SELECT id, name, abbreviation FROM books ORDER BY order_index, id"):
                names = [name.lower(), name.lower().replace(" ", ""),
                         (abbr or "").lower(), (abbr or "").lower().replace(" ", "")]
                if book_text in names or squeezed in names:
                    found = book_id         # exact name or abbreviation wins
                    break
                if found is None and name.lower().replace(" ", "").startswith(squeezed):
                    found = book_id         # first book whose name starts so
            if found is None:
                return None
            return {"book_id": found, "chapter": int(match.group(2)),
                    "verse": int(match.group(3)) if match.group(3) else None}
        finally:
            conn.close()


def _letters(text):
    """Lower case letters and digits only, for matching pieces to tokens."""
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def _pieces_of(text, toks):
    """Cut each printed word of text into the pieces its tokens stand for.

    Returns one list per printed word (text.split()), each a list of
    (piece text, token numbers). Usually a word is one piece with one token.
    The build splits some words into several tokens: dashes
    ("Beth-lehem-judah" gives "Bethlehem" and "Judah") and punctuation
    inside a word ('said,"Let' gives "said" and "Let"). Such a word is cut
    into letter runs and the runs are given to its tokens in order, so each
    piece can be marked on its own; the dashes and marks between pieces are
    pieces with no token. A token that stands for several printed words
    ("every thing", an idiom) belongs to each of them. When the runs do not
    match the tokens the word stays whole, with all its tokens.
    """
    words = text.split()
    by_word = defaultdict(list)     # printed word number -> token numbers
    for k, tok in enumerate(toks):
        # A token remembers its last printed word; one standing for several
        # words ("every thing") covers the ones before it too.
        width = max(1, len(tok.display.split()))
        for n in range(tok.raw_index - width + 1, tok.raw_index + 1):
            by_word[n].append(k)
    out = []
    for n, word in enumerate(words):
        ks = by_word.get(n, [])
        if len(ks) < 2 or any(len(toks[k].display.split()) > 1 for k in ks):
            out.append([(word, ks)])
            continue
        runs = re.findall(r"[\w'\u2019]+|[^\w'\u2019]+", word)
        pieces, r = [], 0
        for k in ks:
            target = _letters(toks[k].display)
            # Marks before the piece (a dash, a quote) stand alone.
            while r < len(runs) and not _letters(runs[r]):
                pieces.append((runs[r], []))
                r += 1
            taken = ""
            while r < len(runs) and _letters(taken) != target:
                taken += runs[r]
                r += 1
            if _letters(taken) != target:
                pieces = None           # no match: keep the word whole
                break
            pieces.append((taken, [k]))
        if pieces is None:
            out.append([(word, ks)])
            continue
        pieces.extend((rest, []) for rest in runs[r:])     # closing marks
        out.append(pieces)
    return out


def _same_word(base_tok, candidates):
    """The first token in candidates that is base_tok moved or respelled, or
    None. Same root counts ("went" / "goeth"), and so does another spelling
    of a capitalized name ("Boaz" / "Booz"), by the build's own rules
    (LevelClassifier._stem and name_similarity with NAME_SIMILARITY)."""
    stem = LevelClassifier._stem(base_tok.norm)
    is_name = _capitalized(base_tok.display)
    for tok in candidates:
        if LevelClassifier._stem(tok.norm) == stem:
            return tok
        if (is_name and _capitalized(tok.display)
                and LevelClassifier.name_similarity(base_tok.norm, tok.norm) >= NAME_SIMILARITY):
            return tok
    return None


# =========================================================================
# Web server
# =========================================================================

class Handler(BaseHTTPRequestHandler):
    """Serves the page and its small JSON API."""

    viewer = None   # set in main()

    def do_GET(self):
        url = urlparse(self.path)
        args = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/":
                self._send(200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
            elif url.path == "/api/books":
                self._json(self.viewer.books())
            elif url.path == "/api/chapter":
                self._json(self.viewer.chapter(
                    int(args["book_id"]), int(args["chapter"]),
                    _level(args), _int(args.get("min_support"), 1, 1, 99),
                    args.get("families", "1") == "1",
                    args.get("translation") or None))
            elif url.path == "/api/search":
                self._json(self.viewer.search(
                    args.get("q", ""), args.get("mode", "text"), _level(args),
                    args.get("translation") or None,
                    _int(args.get("book_id"), 0, 0, 10**6) or None,
                    args.get("whole", "0") == "1"))
            elif url.path == "/api/texts":
                self._json(self.viewer.texts(int(args["verse_id"])))
            elif url.path == "/api/ref":
                self._json(self.viewer.find_reference(args.get("q", "")))
            else:
                self._send(404, "text/plain", b"Not found")
        except (KeyError, ValueError) as exc:
            self._json({"error": f"Bad request: {exc}"}, status=400)

    def do_POST(self):
        """Only /api/stop: shut the viewer down (the page's Stop button).

        The request must carry the header X-Viewer-Stop. A web page from
        another site cannot add such a header to a request to this server
        without first asking permission (a CORS preflight), which this server
        never gives, so only the viewer's own page can stop it.
        """
        if urlparse(self.path).path != "/api/stop":
            self._send(404, "text/plain", b"Not found")
            return
        if self.headers.get("X-Viewer-Stop") != "1":
            self._send(403, "text/plain", b"Forbidden")
            return
        self._json({"stopped": True})
        # shutdown() waits for serve_forever() to return, and serve_forever()
        # is waiting for this request to finish, so it runs on its own thread.
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def _json(self, data, status=200):
        self._send(status, "application/json", json.dumps(data).encode("utf-8"))

    def _send(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        """Keep the terminal quiet; errors still raise."""


def _int(value, default, low, high):
    """value as an int kept within low..high, or default when missing."""
    if value in (None, ""):
        return default
    return max(low, min(high, int(value)))


def _level(args):
    """The level argument, 1 to 3 (default 1)."""
    return _int(args.get("level"), 1, 1, 3)


# =========================================================================
# The page (HTML, CSS and JavaScript in one string)
# =========================================================================
# All text from the database is put into the page with textContent, never as
# HTML, so readings cannot change the page.

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Translation apparatus viewer</title>
<style>
  :root { --accent: #a33; --muted: #666; --line: #ddd; --hit: #fff3b0; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: Georgia, 'Times New Roman', serif; color: #222;
         display: grid; grid-template-columns: 20rem 1fr; height: 100vh; }
  /* Left column: navigation, filters and search. */
  #side { border-right: 1px solid var(--line); padding: 0.8rem; overflow-y: auto;
          font-family: system-ui, sans-serif; font-size: 0.9rem; background: #fafafa; }
  #side h1 { font-size: 1.05rem; margin: 0 0 0.6rem; }
  #side fieldset { border: 1px solid var(--line); margin: 0 0 0.8rem; padding: 0.5rem; }
  #side legend { font-weight: 600; padding: 0 0.3rem; }
  #side label { display: block; margin: 0.25rem 0; }
  #side select, #side input[type=text], #side input[type=number] { width: 100%; padding: 0.25rem; }
  .row { display: flex; gap: 0.4rem; align-items: center; }
  .row > * { flex: 1; }
  button { padding: 0.3rem 0.6rem; cursor: pointer; }
  #results { list-style: none; padding: 0; margin: 0.4rem 0 0; }
  #results li { padding: 0.35rem 0.2rem; border-bottom: 1px solid var(--line); cursor: pointer; }
  #results li:hover { background: #eef; }
  #results .ref { font-weight: 600; }
  #results .lvl { color: var(--muted); font-size: 0.8rem; }
  #results mark { background: var(--hit); }
  #status { color: var(--muted); font-size: 0.85rem; margin-top: 0.3rem; }
  #stop { width: 100%; margin-top: 0.4rem; color: var(--accent); }
  .hint { color: var(--muted); font-size: 0.8rem; }
  /* Right column: the chapter. */
  #main { overflow-y: auto; padding: 1rem 2rem 4rem; }
  #main h2 { margin: 0 0 0.2rem; }
  #key { color: var(--muted); font-size: 0.85rem; margin-bottom: 1rem; font-family: system-ui, sans-serif; }
  .verse { margin: 0 0 0.7rem; padding: 0.2rem 0.4rem; border-radius: 4px; }
  .verse.hit { background: var(--hit); }
  .vtext { line-height: 1.5; }
  .vnum { font-weight: 700; margin-right: 0.3rem; color: #444; }
  .vtext sup { color: var(--accent); font-size: 0.7rem; }
  .app { font-size: 0.85rem; line-height: 1.35; color: #333; margin: 0.15rem 0 0 1rem; }
  .app .num { color: var(--accent); font-size: 0.7rem; vertical-align: super; margin-right: 0.15rem; }
  .entry { margin-right: 0.9rem; }
  .sig { font-variant: small-caps; color: var(--muted); }
  .om { font-style: italic; }
  .quiet { color: var(--muted); font-size: 0.8rem; margin-left: 1rem; }
  .vnum { cursor: pointer; border-bottom: 1px dotted #999; }
  .texts { margin: 0.35rem 0 0.2rem 1rem; padding: 0.4rem 0.6rem; border-left: 3px solid var(--line);
           font-size: 0.88rem; line-height: 1.4; }
  .texts table { border-collapse: collapse; }
  .texts td { padding: 0.12rem 0.5rem 0.12rem 0; vertical-align: top; }
  .texts td.code { font-variant: small-caps; color: var(--muted); white-space: nowrap; }
  .texts tr.base td { font-weight: 600; }
  .texts tr.chosen { background: #eef3ff; }
  .texts tr.same td.txt { color: var(--muted); }
  #main.marks .chg { background: #ffe2c6; border-radius: 2px; }
  #main.marks .omit { text-decoration: underline dotted var(--accent) 2px; text-underline-offset: 3px; }
  #main.marks .omit.mine { outline: 1px solid var(--accent); border-radius: 2px; }
  .omitn { display: none; }
  #main.marks .omitn { display: inline; font-size: 0.65rem; color: var(--accent);
                       vertical-align: super; font-weight: 400; margin-left: 1px; }
  .texts .err { color: var(--accent); }
  .pager { display: flex; justify-content: space-between; margin-top: 1.5rem; font-family: system-ui, sans-serif; }
</style></head>
<body>
<div id="side">
  <h1>Apparatus viewer</h1>

  <fieldset><legend>Go to</legend>
    <label>Book <select id="book"></select></label>
    <div class="row">
      <label>Chapter <select id="chapter"></select></label>
    </div>
    <div class="row">
      <button id="prev" title="Previous chapter (left arrow)">&larr; Prev</button>
      <button id="next" title="Next chapter (right arrow)">Next &rarr;</button>
    </div>
  </fieldset>

  <fieldset><legend>Show</legend>
    <label>Level
      <select id="level">
        <option value="1">1 meaning</option>
        <option value="2">2 add grammar</option>
        <option value="3">3 add style</option>
      </select></label>
    <label>Shared by at least <input type="number" id="minsup" min="1" max="30" value="2"> translations</label>
    <label><input type="checkbox" id="families" checked> Use family codes (WEB+ ...)</label>
    <label><input type="checkbox" id="marks" checked> Mark words that differ from the KJV in full texts,
      and KJV words others leave out (with how many)</label>
    <div class="row">
      <button id="allTexts" title="Open every verse's full texts in this chapter">Open all texts</button>
      <button id="noTexts" title="Close every full-text panel">Close all</button>
    </div>
    <div class="hint">Click a verse number to see every translation's full text.</div>
    <label>Only readings of
      <select id="only"><option value="">all translations</option></select></label>
    <div class="hint">With one translation chosen, set "shared by" to 1 to see
      every place it differs from the KJV.</div>
  </fieldset>

  <fieldset><legend>Search</legend>
    <input type="text" id="q" placeholder="redeem, kinsman, or Ruth 3:13">
    <label>In
      <select id="mode">
        <option value="text">KJV text</option>
        <option value="reading">Readings (translation wording)</option>
        <option value="lemma">Changed words (KJV words a reading replaces)</option>
      </select></label>
    <label>Translation
      <select id="translation"><option value="">any</option></select></label>
    <label><input type="checkbox" id="thisbook"> This book only</label>
    <label><input type="checkbox" id="whole" checked> Whole words</label>
    <button id="go">Search</button>
    <div class="hint">Readings searches use the level above, and only find wording that
      differs from the KJV (where a translation agrees, nothing is stored).
      Arrow keys change chapter.</div>
    <div id="status"></div>
    <ul id="results"></ul>
  </fieldset>
  <div class="hint" id="built"></div>
  <button id="stop" title="Shut down the viewer program; reopen it from the Project Launcher">Stop viewer</button>
</div>

<div id="main"><p>Loading...</p></div>

<script>
"use strict";
// ---------------------------------------------------------------- state
let BOOKS = [];                 // [{id, name, abbr, chapters}]
let current = null;             // {book_id, chapter}
const $ = (id) => document.getElementById(id);

// Small helper: make an element with optional class and text.
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

async function api(path, params) {
  const url = path + "?" + new URLSearchParams(params || {}).toString();
  const res = await fetch(url);
  return res.json();
}

function showParams() {
  return { level: $("level").value, min_support: $("minsup").value || 1,
           families: $("families").checked ? "1" : "0",
           translation: $("only").value };
}

function bookById(id) { return BOOKS.find(b => b.id === id); }

// ---------------------------------------------------------------- navigation
function fillChapters(book) {
  const sel = $("chapter");
  sel.innerHTML = "";
  for (const c of book.chapters) sel.appendChild(new Option(c, c));
}

// Load a chapter and optionally scroll to (and highlight) one verse.
async function openChapter(bookId, chapter, verse) {
  const book = bookById(bookId);
  if (!book) return;
  if (!book.chapters.includes(chapter)) chapter = book.chapters[0];
  current = { book_id: bookId, chapter: chapter };
  $("book").value = bookId;
  fillChapters(book);
  $("chapter").value = chapter;
  // The address remembers the place and filters, so reload and Back work.
  const hash = `#${bookId}/${chapter}` + (verse ? `/${verse}` : "") +
               `?l=${$("level").value}&m=${$("minsup").value}&f=${$("families").checked ? 1 : 0}` +
               ($("only").value ? `&t=${encodeURIComponent($("only").value)}` : "");
  if (location.hash !== hash) history.pushState(null, "", hash);
  const data = await api("/api/chapter", { book_id: bookId, chapter: chapter, ...showParams() });
  render(data, verse);
}

function step(delta) {
  if (!current) return;
  const idx = BOOKS.findIndex(b => b.id === current.book_id);
  const book = BOOKS[idx];
  const pos = book.chapters.indexOf(current.chapter) + delta;
  if (pos >= 0 && pos < book.chapters.length) return openChapter(book.id, book.chapters[pos]);
  // Past the end of a book: go to the next or previous book.
  const other = BOOKS[idx + delta];
  if (other) openChapter(other.id, delta > 0 ? other.chapters[0] : other.chapters[other.chapters.length - 1]);
}

// ---------------------------------------------------------------- chapter view
function render(data, verse) {
  const main = $("main");
  main.innerHTML = "";
  if (data.error) { main.appendChild(el("p", "", data.error)); return; }
  main.appendChild(el("h2", "", `${data.book} ${data.chapter}`));
  const lvlNames = { 1: "meaning", 2: "grammar", 3: "style" };
  let key = `Base text KJV. Readings at level ${$("level").value} or lower ` +
            `(1 meaning, 2 grammar, 3 style), shared by at least ${$("minsup").value} translations. ` +
            "om. = words left out.";
  if ($("only").value) key += ` Only readings of ${$("only").value} (in bold).`;
  const fams = Object.entries(data.families || {}).map(([f, m]) => `${f} = ${m.join(" ")}`);
  if (fams.length) key += " Families: " + fams.join("; ") + ".";
  main.appendChild(el("div", "", "")).id = "key";
  $("key").textContent = key;

  for (const v of data.verses) {
    const box = el("div", "verse");
    box.id = "v" + v.verse;
    // Verse text with entry numbers after the words they belong to.
    const p = el("div", "vtext");
    const num = el("span", "vnum", String(v.verse));
    num.title = "Show every translation's full text of this verse";
    num.onclick = () => toggleTexts(box, v.id);
    box.dataset.vid = v.id;
    p.appendChild(num);
    v.words.forEach(([word, marker], i) => {
      p.appendChild(document.createTextNode((i ? " " : "") + word));
      if (marker) p.appendChild(el("sup", "", marker));
    });
    box.appendChild(p);
    // The entries: "base words] reading SIGLA | reading SIGLA; ..."
    if (v.entries.length) {
      const app = el("div", "app");
      v.entries.forEach((parts, n) => {
        const entry = el("span", "entry");
        entry.appendChild(el("span", "num", String(n + 1)));
        parts.forEach((part, k) => {
          if (k) entry.appendChild(document.createTextNode("; "));
          const lem = el("span", "", part.lemma + "] ");
          lem.title = part.full_lemma;
          entry.appendChild(lem);
          part.readings.forEach((r, j) => {
            if (j) entry.appendChild(document.createTextNode(" | "));
            entry.appendChild(r.text ? el("span", "", r.text) : el("span", "om", "om."));
            entry.appendChild(document.createTextNode(" "));
            entry.appendChild(sigla(r, data.families || {}));
          });
        });
        app.appendChild(entry);
      });
      box.appendChild(app);
    } else {
      box.appendChild(el("div", "quiet", "nothing to show at this level"));
    }
    main.appendChild(box);
  }

  // Previous / next links at the bottom too.
  const pager = el("div", "pager");
  const prev = el("button", "", "← Previous chapter"); prev.onclick = () => step(-1);
  const next = el("button", "", "Next chapter →"); next.onclick = () => step(1);
  pager.append(prev, next);
  main.appendChild(pager);

  if (verse && $("v" + verse)) {
    const target = $("v" + verse);
    target.classList.add("hit");
    target.scrollIntoView({ block: "center" });
  } else {
    main.scrollTop = 0;
  }
}

// The codes of one reading. With a translation chosen in "Only readings
// of", its code is bold, or the family code that contains it (WEB+ for WEB).
function sigla(reading, families) {
  const sig = el("span", "sig");
  sig.title = reading.codes.join(" ");
  const only = $("only").value;
  reading.sigla.split(" ").forEach((code, i) => {
    if (i) sig.appendChild(document.createTextNode(" "));
    const mine = only && (code === only || (families[code] || []).includes(only));
    sig.appendChild(mine ? el("b", "", code) : document.createTextNode(code));
  });
  return sig;
}

// ---------------------------------------------------------------- full texts
// Open or close the panel with every translation's text under one verse.
async function toggleTexts(box, verseId) {
  const open = box.querySelector(".texts");
  if (open) { open.remove(); return; }
  const panel = el("div", "texts", "Loading...");
  box.appendChild(panel);
  const data = await api("/api/texts", { verse_id: verseId });
  panel.textContent = "";
  if (data.error) { panel.appendChild(el("span", "err", data.error)); return; }
  const table = el("table");
  const only = $("only").value;
  for (const t of data.texts) {
    const row = el("tr", t.code === data.base ? "base" : (t.same ? "same" : ""));
    if (only && t.code === only) row.classList.add("chosen");
    const code = el("td", "code", t.code);
    code.title = t.name + (t.same ? " (same as " + data.base + " after smoothing)" : "");
    const txt = el("td", "txt");
    // Each word is a list of pieces [text, changed, left out by]; most
    // words are one piece, a dashed name can be several ("Beth-lehem-judah").
    t.words.forEach((pieces, i) => {
      if (i) txt.appendChild(document.createTextNode(" "));
      for (const [piece, changed, gone] of pieces) {
        if (gone.length) {
          // In the base text: a piece other translations leave out, with how many.
          const w = el("span", "omit", piece);
          w.title = `Left out by ${gone.length}: ${gone.join(" ")}`;
          if (only && gone.includes(only)) w.classList.add("mine");
          txt.appendChild(w);
          txt.appendChild(el("span", "omitn", String(gone.length)));
        } else {
          txt.appendChild(changed ? el("span", "chg", piece) : document.createTextNode(piece));
        }
      }
    });
    row.append(code, txt);
    table.appendChild(row);
  }
  panel.appendChild(table);
}

// Open (or close) the full-text panels of every verse in the chapter.
async function allTexts(open) {
  for (const box of document.querySelectorAll("#main .verse")) {
    const has = !!box.querySelector(".texts");
    if (open !== has) await toggleTexts(box, box.dataset.vid);
  }
}

// ---------------------------------------------------------------- search
// Put the matching words in <mark>, building the nodes safely.
function highlighted(text, query, whole) {
  const span = el("span");
  if (!query) { span.textContent = text; return span; }
  const esc = query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const re = new RegExp(whole ? `\\b${esc}\\b` : esc, "gi");
  let last = 0, m;
  while ((m = re.exec(text)) !== null) {
    span.appendChild(document.createTextNode(text.slice(last, m.index)));
    span.appendChild(el("mark", "", m[0]));
    last = m.index + m[0].length;
    if (m[0].length === 0) re.lastIndex++;
  }
  span.appendChild(document.createTextNode(text.slice(last)));
  return span;
}

async function search() {
  const q = $("q").value.trim();
  const list = $("results");
  list.innerHTML = "";
  if (!q) { $("status").textContent = ""; return; }
  // A reference such as "Ruth 3:13" jumps straight there.
  const ref = await api("/api/ref", { q });
  if (ref && ref.book_id) {
    $("status").textContent = "";
    return openChapter(ref.book_id, ref.chapter, ref.verse);
  }
  $("status").textContent = "Searching...";
  const mode = $("mode").value;
  const whole = $("whole").checked;
  const params = { q, mode, level: $("level").value, whole: whole ? "1" : "0",
                   translation: $("translation").value };
  if ($("thisbook").checked && current) params.book_id = current.book_id;
  const data = await api("/api/search", params);
  if (data.error) { $("status").textContent = data.error; return; }
  const n = data.results.length;
  $("status").textContent = n ? `${n}${data.more ? "+" : ""} result${n === 1 ? "" : "s"}` +
                                (data.more ? " (first " + n + " shown)" : "")
                              : "No matches.";
  for (const r of data.results) {
    const li = el("li");
    li.appendChild(el("div", "ref", `${r.book} ${r.chapter}:${r.verse}`));
    if (mode === "text") {
      li.appendChild(highlighted(r.text, q, whole));
    } else {
      const line = el("div");
      line.appendChild(mode === "lemma" ? highlighted(r.lemma, q, whole) : el("span", "", r.lemma));
      line.appendChild(document.createTextNode("] "));
      if (r.reading) line.appendChild(mode === "reading" ? highlighted(r.reading, q, whole) : el("span", "", r.reading));
      else line.appendChild(el("span", "om", "om."));
      line.appendChild(document.createTextNode(" "));
      line.appendChild(el("span", "sig", r.codes.join(" ")));
      line.appendChild(el("span", "lvl", `  level ${r.level}`));
      li.appendChild(line);
    }
    li.onclick = () => openChapter(r.book_id, r.chapter, r.verse);
    list.appendChild(li);
  }
}

// ---------------------------------------------------------------- stop
// Shut the viewer program down. The custom header is what the server checks
// (see do_POST), so pages from other sites cannot stop it.
async function stopViewer() {
  if (!confirm("Stop the viewer? This page will stop working until the viewer is started again.")) return;
  try {
    await fetch("/api/stop", { method: "POST", headers: { "X-Viewer-Stop": "1" } });
  } catch (e) {
    // The server may close before the answer arrives; it is stopped either way.
  }
  document.body.innerHTML = "";
  const box = el("div");
  box.style.cssText = "padding:3rem;font-family:system-ui,sans-serif;grid-column:1/-1";
  box.appendChild(el("h2", "", "The viewer has stopped."));
  box.appendChild(el("p", "", "You can close this tab. Start it again from the Project Launcher " +
                              "or with: python3 view_apparatus.py"));
  document.body.appendChild(box);
}

// ---------------------------------------------------------------- start up
// Read "#book/chapter/verse?l=1&m=2&f=1" from the address.
function fromHash() {
  const m = location.hash.match(/^#(\d+)\/(\d+)(?:\/(\d+))?(?:\?(.*))?$/);
  if (!m) return null;
  const opts = new URLSearchParams(m[4] || "");
  if (opts.get("l")) $("level").value = opts.get("l");
  if (opts.get("m")) $("minsup").value = opts.get("m");
  if (opts.get("f")) $("families").checked = opts.get("f") === "1";
  $("only").value = opts.get("t") || "";
  return { book_id: +m[1], chapter: +m[2], verse: m[3] ? +m[3] : null };
}

async function start() {
  const info = await api("/api/books");
  BOOKS = info.books;
  for (const b of BOOKS) $("book").appendChild(new Option(b.name, b.id));
  for (const t of info.translations) {
    $("translation").appendChild(new Option(t.name ? `${t.code} (${t.name})` : t.code, t.code));
    $("only").appendChild(new Option(t.name ? `${t.code} (${t.name})` : t.code, t.code));
  }
  $("built").textContent = `Base ${info.base}. Database built ${info.built_on.replace("T", " ")}.`;

  $("book").onchange = () => openChapter(+$("book").value, bookById(+$("book").value).chapters[0]);
  $("chapter").onchange = () => openChapter(current.book_id, +$("chapter").value);
  $("prev").onclick = () => step(-1);
  $("next").onclick = () => step(1);
  for (const id of ["level", "minsup", "families", "only"]) {
    $(id).onchange = () => current && openChapter(current.book_id, current.chapter);
  }
  $("go").onclick = search;
  $("allTexts").onclick = () => allTexts(true);
  $("noTexts").onclick = () => allTexts(false);
  $("marks").onchange = () => $("main").classList.toggle("marks", $("marks").checked);
  $("main").classList.toggle("marks", $("marks").checked);
  $("stop").onclick = stopViewer;
  $("q").addEventListener("keydown", (e) => { if (e.key === "Enter") search(); });
  // Arrow keys change chapter, except while typing in a field.
  document.addEventListener("keydown", (e) => {
    if (["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName)) return;
    if (e.key === "ArrowLeft") step(-1);
    if (e.key === "ArrowRight") step(1);
  });
  window.addEventListener("popstate", () => {
    const h = fromHash();
    if (h) openChapter(h.book_id, h.chapter, h.verse);
  });

  const h = fromHash();
  if (h && bookById(h.book_id)) openChapter(h.book_id, h.chapter, h.verse);
  else if (BOOKS.length) openChapter(BOOKS[0].id, BOOKS[0].chapters[0]);
}
start();
</script>
</body></html>
"""


# =========================================================================
# Command line
# =========================================================================

# How many ports after the chosen one to try when it is taken by another
# program (8000, 8001, ... 8010).
PORT_TRIES = 11


def _viewer_running(port):
    """True when this viewer already answers on the port."""
    try:
        with urlopen(f"http://127.0.0.1:{port}/api/books", timeout=2) as res:
            return "books" in json.loads(res.read().decode("utf-8"))
    except (OSError, ValueError):
        return False


def _start_server(port, no_browser):
    """Listen on the port, or a later one if another program has it.

    Returns (server, port). When the viewer itself is already running on a
    port (for example started twice from the Project Launcher, which gives it
    no terminal to report an error in), the browser is sent to that viewer
    and (None, port) is returned, so the second copy just exits.
    """
    for candidate in range(port, port + PORT_TRIES):
        try:
            # 127.0.0.1 only: the viewer is for this computer, not the network.
            return ThreadingHTTPServer(("127.0.0.1", candidate), Handler), candidate
        except OSError:
            if _viewer_running(candidate):
                url = f"http://127.0.0.1:{candidate}/"
                print(f"The viewer is already running at {url}")
                if not no_browser:
                    webbrowser.open(url)
                return None, candidate
            # Another program has this port: try the next one.
    raise SystemExit(f"No free port between {port} and {port + PORT_TRIES - 1}.")


def main():
    parser = argparse.ArgumentParser(description="Browse and search translation_prep.db.")
    parser.add_argument("--db", default=str(DEFAULT_PREP_DB), help="translation_prep.db to read")
    parser.add_argument("--source", default=None,
                        help="bibles.db for the full texts (default: the file the build read)")
    parser.add_argument("--port", type=int, default=8000, help="port to listen on (default 8000)")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser")
    args = parser.parse_args()

    Handler.viewer = Viewer(args.db, args.source)
    server, port = _start_server(args.port, args.no_browser)
    if server is None:
        return      # a viewer was already running; the browser was sent to it
    url = f"http://127.0.0.1:{port}/"
    print(f"Viewer for {args.db} at {url}  (Ctrl+C to stop)")
    if not args.no_browser:
        # Open the browser just after the server starts listening.
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
