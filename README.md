# translation_prep

Tools for learning from the translations in the Bible Search Lite database,
as preparation for a new translation.

## build_apparatus.py

Compares every translation with the KJV, verse by verse, and keeps only the
places where they differ. The results go into `translation_prep.db`, and a
compact printable comparison can be written from it.

### Step 1: build the database (once, or after bibles.db changes)

    python3 build_apparatus.py build

Reads `../bible-search-lite/database/bibles.db`. Options:

* Old translations (WYC TYD TYN COV GEN GN2 BIS DRB HAW) are left out; `--all` puts them back
* `--exclude JUB NET` leaves more translations out
* `--books Genesis Ruth` builds only some books (faster for trying things)
* `--max-span 6` changes longer than this become their own entry; the
  translation's other changes in a shared entry next to it are still
  listed there (only the words of the long entry are left out)
* `--no-modernize` counts thee/you, hath/has and similar as differences

### Step 2: print a comparison

    python3 build_apparatus.py print --book Genesis --chapters 1-3 --level 1

Writes a `.txt` and an `.html` file in the `output` folder. Open the HTML
file in a browser and print it (two columns on paper).

* `--level 1` meaning only, `2` adds grammar (same root, other form), `3` adds style
* `--min-support 2` hides readings found in only one translation
* Each entry lists only the words each translation changed, part by part:
  `3 Cherubims and a] and the flame of a WEB+; flaming] whirling BSB NET`
* Readings that look the same at the chosen level are printed as one group
  (at level 1, "birds multiply on" and "the birds multiply in" are one
  reading), and `--min-support` counts the translations in the whole group
* `--no-families` lists every code instead of family codes such as WEB+

### Step 3 (optional): browse and search in a web browser

    python3 view_apparatus.py

Opens http://127.0.0.1:8000 with one chapter at a time, laid out like the
printed comparison, with the same level, minimum support and family
options. "Only readings of" shows just one translation's readings (with
everyone who shares each one; set "shared by" to 1 to see all its
differences). Click a verse number to see every translation's full text
of that verse (read from bibles.db), with the words that differ from the
KJV marked after the same smoothing the build uses (thee / you, old
spellings, the divine name), so only real differences stand out. In the
KJV row, words other translations leave out are underlined with the
number of translations that drop them (hover for the codes). A word that
only moved, changed form or is another spelling of a name ("Then went
Boaz up" / "Booz went up") is not counted: only as many copies are
marked as the translation is short of the word. "Open
all texts" does it for the whole chapter. Use the book and chapter lists, the Prev / Next buttons or the
arrow keys to move through the text. The search box finds words in the KJV
text, in the readings (translation wording, optionally for one
translation), or in the KJV words that readings replace; typing a reference
such as `Ruth 3:13` jumps to it. Readings only hold wording that differs
from the KJV, so a search for a word a translation shares with the KJV finds
nothing there. Options: `--port 8080`, `--no-browser`, `--db other.db`, `--source bibles.db`.
If the port is taken by another program the next free one is used; if the
viewer is already running, starting it again just opens the browser on it.
It is also in the Project Launcher as "Translation Apparatus Viewer".
The Stop viewer button at the bottom of the left column shuts it down. The
viewer uses only the Python standard library, listens on this computer
only, and opens the database read-only.

### Step 4 (optional): an evaluation report for a book

    python3 evaluate.py --book Ruth
    python3 evaluate.py --book Genesis --chapters 1-11

This writes `output/<Book>_evaluation.html` with seven sections:

1. **Hidden echoes**: Hebrew or Greek words (Strong's numbers) used at least
   twice where the KJV varies its English, with the translations that keep
   one word every time and those that keep it every time but once. Forms
   of one root (go / went / goest, drink / drunk) and a verb with or
   without its particle (wept / wept again, left / left off) count as one
   word, for the KJV and for the others alike. Rows are sorted by how many
   uses leave the KJV's main word, so H7704 field / country (8 of 16) comes
   first. Other finds in Ruth: H1540 uncover (3:4, 3:7, and "advertise" in
   4:4; LIT YLT), H8199 judge ("the judges ruled", 1:1; RV+ ACV JPS LIT
   WEB+), H3671 wing (2:12, 3:9; ROT SLT) and H1692 cling. A note from
   `strongs_notes` in the settings marks a number that may stand for two
   Hebrew words (H6030 answer / Ruth 1:21 "testified against"). The list is
   also written as `output/<Book>_echoes.json` for other tools.
2. **Where the KJV is outvoted**: places where fewer than a third of the
   translations compared in the verse keep the KJV's meaning, with the main
   readings of the others and who keeps the KJV. They are split into
   **sense changes** (words added, dropped or restructured: Surely] Nay but,
   ears] among the ears) and **vocabulary updates** (one word swapped for
   one other word, everything else the same: corn] grain, tarry] wait),
   which are listed closed. The split is a word count, so "floor] threshing
   floor" still counts as a sense change.
3. **Where the literal translations break away**: readings shared by at
   least 3 literal translations and at most 1 readable one (the Greek and
   Latin translations may share them too), ranked by how often the same
   change comes back. Only changes to a word with its own Strong's number
   are kept (not small words, or words such as why and then), and readings
   with more old words than the KJV ("Why] Wherefore") are left out as
   style.
4. **Key word rendering consistency**: Strong's numbers from bibles.db
   (`verse_strongs`) are placed on the KJV words (99.8% in Ruth, nearly 100%
   in Genesis). verse_strongs names only the last word of a phrase, so a
   number on a particle or on "law" is widened to the whole phrase ("sat
   down", "lay her down", "keep fast", "mother in law"). For each number
   used at least 3 times every translation's renderings are listed with a
   consistency score (the share of uses that take its most common
   rendering; long rewordings and readings cut in the wrong place are not
   counted). Words are ranked by how much the translations disagree, so
   go'el (H1350) comes before "said". The KJV row shows the KJV's own words.
   Names, God and Lord are left out.
5. **Translation profiles**: agreement with the KJV, readings per level,
   words left out and added, solo readings (no one outside its own family
   shares them), which group it shares readings with, its closest
   translations, the changes it makes again and again, and examples.
   Translations of one family with identical numbers (NHE = NHJ = NHM) are
   shown once. These are facts; deciding which habits to follow or avoid is
   left to you.
6. **Text-base differences**: readings where the Greek (BST) and at least
   one Latin translation (DRC, CPD) agree, with at most 1 other translation
   (Ruth 1:21 "testified against me] humbled", probably the same Hebrew
   consonants read as "humbled me"). Readings of the two Latin translations
   alone are listed closed below, since they are relatives of one source.
7. **Alignment artifacts**: readings the comparison probably cut in the
   wrong place: extra content words across KJV punctuation ("but] goodbye
   but" in 1:14), a sentence start inside a reading that the KJV words do
   not have ("why] handed Why" in 1:21), or KJV words that run across the
   end of a sentence ("wroughtest thou? blessed" in 2:19). The counts per
   translation and the first 30 rows are shown; the rest are closed. These
   are pointers for checking, not proof.

The groups and thresholds are in `evaluate_groups.json`, which you can
edit: `literal` (YLT SLT LIT ROT JPS), `greek` (BST), `latin` (DRC CPD),
`kjv_kept_below` (0.333), `literal_min`, `literal_max_others`,
`greek_latin_min`, `greek_latin_max_others`, `key_word_min_count`,
`key_words` and `strongs_notes`. Every other translation with text in the book counts as
readable. Options: `--level 2` counts grammar changes too,
`--groups other.json`, `--db other.db`, `--out file.html`. The report reads
translation_prep.db and, for which translations have text and for Strong's
numbers, the bibles.db named in it.

Known problems in bibles.db (to fix in Bible Search Lite, not here): NET's
text includes its section headings ("A Family Tragedy", "Ruth Returns to
Naomi"), ASV Ruth 4:7 has "wasthe customin" and ERV Ruth 2:5 has "this r".
They show up in NET's profile and in the artifacts section.

### Reading levels

| Level | Meaning | Example |
|-------|---------|---------|
| 1 | different content words, or words left out | firmament / expanse |
| 2 | same root word in another form | said / will say |
| 3 | only small words or word order | And / Now |

Words that only moved to another place in the verse (same number of times
in both whole verses) are not counted, so a change of word order is not
shown as a word left out. A word that moved and changed form (heaven /
heavens, make / made) counts as level 2: within one entry when the root
occurs the same number of times on both sides, and across entries when the
same translation drops the root at one place and adds it at another
(a pure omission paired with a pure addition, not a replacement).

Parts of one entry that are the same change cut at different word
boundaries ("And Adam] The man" and "Adam] the man") are printed as one.

With `--min-support` above 1, a reading too rare to show on its own is
counted with a narrower reading in the same entry whose change it contains:
"surely die] die the death" (DRC) is listed under "die] die a death" (CPD),
so both reach the cut. This only happens when the wider reading adds every
word the narrower one adds, drops every word it drops, and still has every
base word it keeps. If the narrower reading replaces a word, the wider
reading may add nothing more, so a new word is never matched with the
wrong old one. The wider reading's extra change is not shown, as it would
not have been shown alone either. At `--min-support 1` nothing is merged.
When the same base words occur twice in one entry, each is labelled with
its place in the verse: `sorrow (1)] pain …; sorrow (2)] pain …`.

Another spelling of the same name (Pison / Pishon, Noah / Noe, Canaan /
Chanaan) counts as level 2. Names are compared after smoothing out
spelling conventions (ph / p, ch / k, sh / s, doubled letters); the cutoff
is `NAME_SIMILARITY` in the script. Different names (Ethiopia / Cush,
Hiddekel / Tigris) stay at level 1.

A respelled name is kept apart from changes next to it: "Pharez begat" /
"Perez became the father of" gives "Pharez] Perez" (level 2) and "begat]
became the father of" (level 1), not one level 1 change. Capitalized words
inside a changed passage are paired, in order, with similar capitalized
words in the translation. The later parts of a dashed name count as
capitalized ("Beth-lehem-judah" / "Juda").

Spelling is smoothed before comparing: words split by dashes are joined
again when the joined word is common ("Beth-lehem" / "Bethlehem"), old
two-word spellings become one word ("to day", "for ever", "every thing"),
"-our" becomes "-or" with its endings ("neighbours" / "neighbors"), and
words are split at punctuation inside them, so a missing space
('said,"Let') does not make a new word.

A few old idioms with a one-word modern sense are compared as that word
(`IDIOMS` in the script): "do the part of a kinsman to thee" counts as
"redeem you", so translations that say "redeem you" agree with it and only
real differences show ("marry you", "act as kinsman"). The printed base text
keeps the old words.

An inversion around "be" ("Let there be lights" / "Let luminaries be") is
shown as one reading, not as a change plus a word left out.

A word that shifts past a change is shown as one reading too: "called the
dry land Earth" / "called the dry ground land" gives "land Earth] ground
land", not "land] ground land" plus a false "Earth] om.". This needs a
short insert (at most `SHIFT_INSERT_MAX` words) on one side of a single
word and one dropped content word on the other. The drop may swap small
words ("Earth and" / "but"), but a changed word ("left" / "let") does not
count. Inserted words that come from elsewhere in the verse ("Sit still" /
"will say Sit") are a move, not a replacement, and are not joined.

A word split around its subject is one reading as well: "where wroughtest
thou" / "where have you worked" gives "wroughtest thou] have you worked", a
grammar difference (level 2), not "wroughtest] have" plus "worked" added to
the next word. The same rule joins "Naomi's husband" / "the husband of
Naomi". It needs one word replaced by small words only, and a word with the
same root inserted one word later.

A pronoun for a short noun phrase, or the noun phrase for a pronoun, is a
style difference (level 3): "God / he", "Adam and his wife / they", "he /
the man". It stays a meaning difference when the other side keeps a
pronoun ("him / him a helper", "ye / Dying ye") or the pronoun is the same
person as a possessive in the phrase ("thy desire / thou", a dropped noun).

A change of grammatical person is a meaning difference (level 1), even when
only small words differ: "ye / we", "it / I", "his / your". It counts only
when the two sides share no person, so "me and thee / us" is not a change,
and gender or number alone ("his kind / its kind / their kind") is style.

### The divine name

In bibles.db the KJV prints the divine name in mixed case ("the Lord God").
For each verse the translations vote: if at least half of them use the name
(LORD, Yahweh, Jehovah, and JPS's HaShem), "Lord" is read as the name in
every text of that verse, unless a possessive comes before it ("my lord").
The old-word smoothing also reads "nay" as "no", so "Nay, but" and "No,
but" (Ruth 1:10) count as one reading, and treats "aught" / "ought" and
"stedfast(ly)" / "steadfast(ly)" as one spelling.

### What is in translation_prep.db

| Table | One row per |
|-------|-------------|
| verses | base verse, with counts of units at each level, a disagreement score, name_vote (1 = "Lord" read as the divine name), and base_tokens (the compared words, so the print step places markers without splitting the verse again) |
| units | place in a verse where translations differ (the KJV words are the lemma) |
| readings | different reading of one part of a unit (base_start, base_end and lemma give the base words it replaces), with its level and how many translations use it |
| witnesses | translation that gives a reading |
| translations | translation, and whether it was included in the build |

Hotspots, the verses where translators disagree most:

    SELECT b.name, v.chapter, v.verse, v.disagreement
    FROM verses v JOIN books b ON b.id = v.book_id
    ORDER BY v.disagreement DESC LIMIT 50;
