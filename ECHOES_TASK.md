# Task: finding hidden echoes

This task adds new ways to find "echoes": places where the original
Hebrew (or Greek) repeats a word, a root, a phrase or a sound in a way a
reader should notice, and where English translations often hide it.

The work is split between two projects:

* **scripture_motifs_v2** (`/home/andrew/projects/scripture_motifs_v2`)
  holds the Hebrew text (OSHB, `data/oshb/`), the Septuagint, the Greek NT
  and the Strong's lexicon (`data/lexicon/strongs.csv`). Anything that needs
  the original-language text, roots or sounds is done there.
* **translation_prep** (`/home/andrew/projects/translation_prep`) holds the
  English comparison database (`translation_prep.db`) and the evaluation
  report (`evaluate.py`). Anything that compares English translations is
  done here.

scripture_motifs_v2 writes its results to a new SQLite file,
`echoes.db`, with a documented layout. translation_prep reads that file to
add sections to the evaluation report, and translation_workbench can later
import it as starting entries for the disposition table. Neither project
should need the other's code, only the database.

Before starting in each project, read its README and look at how existing
code is organized (scripture_motifs_v2 has CONTRIBUTING.md,
MOTIF_SCHEMA.md and DATA_SOURCES.md). Follow the house style: Python,
object oriented, standard library where possible, comments throughout so
Andrew can follow the code, works on Ubuntu and Windows 11, and no
em-dashes in code, comments, reports or docs. Do not change existing data
files or the motif database; only add new files and new tables.

Test everything on Ruth first, then Genesis, then the whole Hebrew Bible.
The Ruth examples below are known answers the methods should find.

---

## Part A: in translation_prep (do these first, they need no new data)

### A1. False echoes (one English word for different Hebrew words)

For each English word in the KJV, list the Strong's numbers it renders
within a book. Report words that stand for two or more different Strong's
numbers, with the verses. A KJV reader thinks these are the same word.

* Known answer in Ruth: "kinsman" in 2:1 is moda' (Strong's H4129 or the
  number the database gives, related to "know"), while "kinsman" in 2:20,
  3:9, 3:12 and chapter 4 is go'el (H1350). YLT and ROT say
  "acquaintance" in 2:1.
* Show, for each case, which translations keep the two Hebrew words apart
  with two different English words.
* Leave out small words (of, the, and) and words where the two Strong's
  numbers are just forms of one word (check the lexicon).

### A2. Echoes the KJV keeps but other translations break

Turn the existing hidden echoes check around: Strong's numbers used two or
more times in a book that the KJV renders with one English word every
time, listing the translations that split them.

* Known answer in Ruth: H7387 "empty" in 1:21 (Naomi: "brought me home
  again empty") and 3:17 (Boaz: "Go not empty unto thy mother in law").
  The barley answers her complaint.

### A3. Fixes to the existing hidden echoes section

* Use the same root merging for the KJV as for the keepers, so forms of
  one word (go / went / goest, drink / drunk, buy / bought, wept / wept
  again, two / both) do not count as the KJV varying.
* Sort by the number of uses where the KJV leaves its main word (H7704
  field: 8 of 16), not by how many different words it uses.
* Mark rows where one Strong's number covers two different Hebrew roots
  (H6030 answered / testified in 1:21) as "homograph?" rather than an
  echo.

### A4. Split section 2 (outvoted) into two lists

* Vocabulary updates: one word swapped for its modern equivalent with the
  same Strong's number (corn / grain, tarry / wait, grace / favour).
* Sense changes: everything else (Surely / Nay but in 1:10, ears / among
  the ears in 2:2).
* Add spelling pairs to the modernizing map: aught = ought, steadfastly =
  stedfastly.

---

## Part B: in scripture_motifs_v2 (needs the Hebrew text)

Create `echoes.db` with a `meta` table (schema version, build date,
sources) and one table per kind of echo below. Every row should carry
book, chapter, verse, the Strong's number(s), the Hebrew word(s) and a
score, so translation_prep can join it to its own tables by reference and
Strong's number.

### B1. Root groups

Group Strong's numbers that share a root, so a verb and the nouns made
from it count as one family. The Strong's lexicon entries usually say what
each word comes from ("from H7725"); follow those links to a root. Check
whether the OSHB data or the Gateway translation database already has
roots before building them.

* Known answer in Ruth: shuv (H7725, "return") comes about 12 times in
  chapter 1, and 4:15 "restorer of thy life" is the same root ("one who
  brings back the soul"). The root group should join them.
* Store a table: Strong's number, root id, root headword, how the link was
  made (lexicon, OSHB, manual), and a confidence flag.

### B2. Key words of a passage (Leitwoerter)

For each chapter (and each book), score each root by how much more often
it occurs there than in the Hebrew Bible as a whole (a keyness or tf-idf
style score, with a minimum count so one-off words do not rank high).

* Known answer: shuv should be at or near the top of Ruth 1.
* Store chapter, root id, count in the chapter, expected count, score.

### B3. Repeated phrases across books

Find sequences of 2 to 4 Strong's numbers (or roots) that are rare in the
whole Bible but occur in two or more places. Rank by rarity so common
formulas ("and he said") drop out.

* Known answer: Ruth 3:9 "spread thy skirt (wing) over" and Ezekiel 16:8
  "I spread my skirt over thee".
* Also expected: Ruth 4:11 Rachel and Leah with Genesis; Ruth 4:12 Perez
  and Tamar with Genesis 38.
* Check matches against the Treasury of Scripture Knowledge
  cross-references (`cross_references` table in the Bible Search Lite
  `bibles.db`) and mark which ones it already knows.

### B4. Sound play

Within a window of a few verses, find words of different roots whose
consonants are the same or nearly the same (ignore vowel points; treat
letters that sound alike as close). Also catch names whose meaning is
played on nearby.

* Known answers in Ruth: Bethlehem ("house of bread") and lechem
  ("bread") in 1:6; Naomi ("pleasant") and Mara ("bitter") in 1:20.
* This will give many weak matches. Score by closeness and distance, and
  keep a review flag so Andrew can accept or reject them.

---

## Part C: back in translation_prep

Add sections to `evaluate.py` that read `echoes.db` when it exists
(and skip quietly when it does not):

* Root echoes: root families repeated in the book, with how each
  translation renders the members (does it keep one English root?).
* Key words: the top roots for each chapter, with each translation's
  consistency on them.
* Cross-book phrases: the book's phrase echoes, with whether each
  translation keeps the same wording at both ends.
* Sound play: listed for reference, marked as candidates.

Update both READMEs, and the `evaluate_groups.json` settings if new
thresholds are added. When done, rebuild the Ruth report and report back
which of the known answers above were found and which were missed.
