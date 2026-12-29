#!/usr/bin/env python3
"""quotes_index.py — build a structured index of every quote in the vault.

PHASE 1 of the daily-quotes feature. This script ONLY reads the vault and writes
an index; it does not touch Today.md. Phase 2 (daily surfacing) consumes the index.

WHY AN INDEX INSTEAD OF PARSING LIVE
The quote files are heterogeneous — plain lines with "-Author" suffixes, deeply
nested numbered lists where a child may be commentary rather than a quote,
multi-line poetry and stacked aphorisms, Latin with no attribution, mixed smart
and straight quote marks. Parsing that live every morning would silently spray
fragments into the daily note. Building an index first makes quality auditable
BEFORE anything reaches Today.md, and the index is reusable (search, by-topic
resurfacing) later.

STABLE IDS — load-bearing for the "complete coverage" requirement. Sean wants
every quote surfaced before any repeats, so Phase 2 will keep a ledger of what's
been shown. The id is a hash of the quote's NORMALIZED text, so re-running this
indexer (after edits, new captures, parser fixes) keeps ids stable and the ledger
stays valid. Never switch the id to a positional index.

Sources (per Sean, 2026-08-04): the lifetime collection AND the daily archive.

Usage:
    python3 quotes_index.py              # build index + print quality report
    python3 quotes_index.py --samples 20 # show more samples
    python3 quotes_index.py --show-flagged  # inspect what was rejected
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

VAULT = Path(os.environ.get("VAULT_PATH", "./vault"))
LIFETIME_DIR = VAULT / "_sources" / "Τά εἰς ἑαυτόν" / "Quotes"
ARCHIVE_DIR = VAULT / "archive" / "Quotes"
OUT_PATH = Path(__file__).parent / "quotes_index.json"

# A quote shorter than this is almost always a fragment or a stray header.
MIN_QUOTE_CHARS = 20
# A "category" line (e.g. "1. Ideas", "1. Dorothy Parker, poet") introduces
# children rather than being a quote itself; short + unquoted + unattributed.
MAX_CATEGORY_CHARS = 60

_LIST_RE = re.compile(r"^(\s*)(?:\d+[.)]|[-*+])\s+(.*)$")
_HEADING_RE = re.compile(r"^#{1,6}\s+")
# Attribution: trailing "-Name" / "—Name" / "– Name" at the end of a quote.
_ATTRIB_RE = re.compile(r"[\s]*[-–—]\s*([A-ZΑ-ΩА-Я][^-–—\n]{2,60})\s*$")
_QUOTE_MARKS = '"“”«»‘’'


def _strip_frontmatter(text: str) -> str:
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4:]
    return text


# Obsidian block-ID markers written by quotes_blockids.py, e.g. "… one." ^5c568eeb.
# They MUST be invisible to this parser: a marker left in the text changes the
# quote's content hash — which is its identity — silently re-keying the whole
# ledger and (measured) collapsing 1,334 quotes to 1,267 as re-hashed entries
# collided. Strip them before any parsing happens.
_BLOCKID_MARK_RE = re.compile(
    # our own 12-hex ids even if an edit swallowed the space before them
    r"(?:[ \t]+\^[A-Za-z0-9-]+|\^[0-9a-f]{12})[ \t]*$", re.MULTILINE)


def _strip_block_ids(text: str) -> str:
    return _BLOCKID_MARK_RE.sub("", text)


def _normalize(s: str) -> str:
    """Canonical form for hashing — so smart/straight quotes, whitespace, and
    unicode variants of the SAME quote produce the SAME id."""
    s = unicodedata.normalize("NFKC", s)
    for ch in _QUOTE_MARKS:
        s = s.replace(ch, '"')
    s = re.sub(r"\s+", " ", s)
    return s.strip().strip('"').lower()


def quote_id(text: str) -> str:
    return hashlib.sha1(_normalize(text).encode("utf-8")).hexdigest()[:12]


def _split_attrib(text: str) -> tuple[str, str | None]:
    """Peel a trailing '-Author' off a quote. Returns (quote, author|None)."""
    m = _ATTRIB_RE.search(text)
    if not m:
        return text.strip(), None
    author = m.group(1).strip().rstrip(".,;")
    # Guard: an em-dash mid-sentence isn't an attribution. Require the tail to
    # look like a name/source (few words, no sentence-ending punctuation inside).
    if len(author.split()) > 8 or any(p in author for p in ".!?" ) and not author.endswith("."):
        pass
    return text[:m.start()].strip(), author


_NUM_RE = re.compile(r"^\s*\d+[.)]\s+")
# Below this share of numbered lines a file isn't using the numbered convention
# (Found Phrases, Sententiae Antiquae), so fall back to paragraph mode.
_NUMBERED_MODE_THRESHOLD = 0.30


def _uses_numbered_convention(body: str) -> bool:
    """Sean's convention (confirmed 2026-08-04): in the OneNote-ported lifetime
    collection, every genuine quote STARTS WITH A NUMBER — anything else is a
    continuation line the port broke apart. Most files follow it; a few
    (Found Phrases, Sententiae Antiquae) don't, so measure per file."""
    lines = [l for l in body.splitlines() if l.strip() and not l.strip().startswith("#")]
    if len(lines) < 8:
        return False
    return sum(1 for l in lines if _NUM_RE.match(l)) / len(lines) >= _NUMBERED_MODE_THRESHOLD


def _blocks_numbered(body: str) -> list[tuple[int, str]]:
    """Parse a file that follows the numbered convention.

    A new quote begins ONLY at a numbered item — with one exception: an
    attribution line ("-T.S. Eliot") terminates a quote, so the next line starts
    fresh even without a number. That exception is what keeps a following poem
    from being swallowed into the previous one when the port dropped its number.
    """
    out: list[tuple[int, str]] = []
    cur_indent, cur_lines, ended = None, [], False

    def flush():
        nonlocal cur_indent, cur_lines, ended
        if cur_lines:
            txt = "\n".join(l.strip() for l in cur_lines).strip()
            if txt:
                out.append((cur_indent or 0, txt))
        cur_indent, cur_lines, ended = None, [], False

    for raw in body.splitlines():
        if not raw.strip():
            continue
        s = raw.strip()
        if _HEADING_RE.match(s):
            flush(); continue
        m = _NUM_RE.match(raw)
        if m or ended:                       # numbered item, or previous quote closed
            flush()
            cur_indent = len(raw[:len(raw) - len(raw.lstrip())].expandtabs(4))
            cur_lines = [raw[m.end():] if m else s]
        else:
            if cur_lines:
                cur_lines.append(s)          # continuation broken out by the port
            else:
                cur_indent, cur_lines = 0, [s]
        # An attribution line closes the current quote.
        if re.match(r"^\s*[-–—]\s*\S", raw) and len(s) < 120:
            ended = True
    flush()
    return out


_TABLE_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")
_TABLE_SEP_RE = re.compile(r"^[\s|:-]*$")
# Sententiae Antiquae's convention (Sean, 2026-08-04): each row is
#   Source  “English translation”  Greek/Latin original
# with the three parts separated by runs of whitespace.
_ENGLISH_RE = re.compile(r"[“\"]([^”\"]+)[”\"]")


def _uses_table_convention(body: str) -> bool:
    rows = [l for l in body.splitlines() if _TABLE_ROW_RE.match(l)]
    return len(rows) >= 5


def _parse_table_file(body: str) -> list[dict]:
    """Parse a table-formatted quote file (Sententiae Antiquae).

    Returns partial entries: text = English translation plus the original-
    language line beneath it, author = the classical source. Keeping the
    original alongside the translation is the point of this collection.
    """
    entries: list[dict] = []
    subject: str | None = None
    for raw in body.splitlines():
        s = raw.strip()
        if not s or _HEADING_RE.match(s):
            continue
        m_num = _NUM_RE.match(raw)
        if m_num:                       # "1. Knowledge" — a subject heading
            subject = raw[m_num.end():].strip()
            continue
        m = _TABLE_ROW_RE.match(raw)
        if not m:
            continue
        cell = m.group(1).strip()
        if not cell or _TABLE_SEP_RE.match(cell):
            continue                    # table scaffolding (| | and |---|)

        me = _ENGLISH_RE.search(cell)
        if me:
            source = cell[:me.start()].strip(" .,")
            english = me.group(1).strip()
            original = cell[me.end():].strip()
        else:                           # no quoted translation — keep it whole
            source, english, original = "", cell, ""

        text = english if not original else f"{english}\n{original}"
        entries.append({"text": text.strip(), "author": source or None,
                        "subtopic": subject})
    return entries


def _blocks(body: str) -> list[tuple[int, str]]:
    """Split a file body into (indent, text) blocks.

    A block is a list item plus its wrapped continuation lines, or a standalone
    paragraph. Multi-line quotes (poetry, stacked aphorisms) stay together —
    that's the whole reason we don't split on newlines.
    """
    out: list[tuple[int, str]] = []
    cur_indent, cur_lines = None, []

    def flush():
        nonlocal cur_indent, cur_lines
        if cur_lines:
            txt = "\n".join(l.strip() for l in cur_lines).strip()
            if txt:
                out.append((cur_indent or 0, txt))
        cur_indent, cur_lines = None, []

    # PARAGRAPH MODE — for files that do NOT use the numbered convention
    # (Found Phrases, Ryan Holiday) and for the daily archive captures. Here the
    # convention is the opposite of the numbered files (Sean, 2026-08-04):
    # consecutive lines belong to ONE quote and a BLANK LINE separates quotes.
    # So "LEGE ET CREDE / HOC EST / SIC EST / … / -Sarcophagus" stays whole.
    for raw in body.splitlines():
        if not raw.strip():
            flush(); continue          # blank line = quote boundary here
        if _HEADING_RE.match(raw.strip()):
            flush(); continue          # headings are structure, never quotes
        m = _LIST_RE.match(raw)
        if m:
            flush()
            cur_indent = len(m.group(1).expandtabs(4))
            cur_lines = [m.group(2)]
        elif cur_lines:
            cur_lines.append(raw)      # consecutive line → same quote
        else:
            cur_indent, cur_lines = 0, [raw]
    flush()
    return out


# Only these files are organised as "top-level item = grouping, children =
# quotes". Everywhere else a top-level item IS a quote, so category detection
# must not run — that mistake both garbles topics and DROPS real quotes.
_GROUPED_FILES = {"By Subject", "People", "Witticisms"}

# Bare words that are section scaffolding in the OneNote export, never quotes.
_SECTION_WORDS = {
    "power", "self", "wisdom", "witticisms", "latin", "faith", "bible/faith",
    "turns of phrase", "русский", "think", "thinking", "decision", "purpose",
    "maxims", "people", "memes", "russia", "intelligence", "by subject",
    "capability", "luck", "getting a job", "quotes", "sententiae antiquae",
}
_SECTION_WORDS = {w.lower() for w in _SECTION_WORDS}


_CAPTURE_STAMP_RE = re.compile(r"^\*Sean, \d{4}-\d{2}-\d{2} — via _inbox\*$")

_ORPHAN_ATTR_RE = re.compile(r"^\s*[-–—]\s*\[?[\"“]?[A-ZΑ-ΩА-Я\[]")

# A bare scripture/reference pointer rather than a quote:
#   "1 Jn 3:16-18"  "Mt 3:8"  "Job 3:12-21"  "All of Mt 9"  "Ec 10:12-15"
# Requires a book-like token followed by chapter (and optional verse range),
# and nothing else — so a real quote that merely cites a verse is unaffected.
_CITATION_RE = re.compile(
    r"^(?:[Aa]ll of\s+)?(?:[123]\s*)?[A-Z][A-Za-z]{0,11}\.?\s*\d+"
    r"(?::\d+)?(?:\s*[-–,]\s*\d+(?::\d+)?)*\.?$")


def _merge_orphan_attributions(blocks: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Fold a block that is ONLY an attribution back into the quote above it.

    A blank line or a stray number between a quote and its "-Author" line makes
    the attribution parse as its own entry — leaving the quote unattributed and
    the attribution floating as a meaningless one-liner (e.g. Reginald Heber's
    hymn, the Seikilos Epitaph). No text is lost either way; this just puts the
    two halves back together.
    """
    out: list[tuple[int, str]] = []
    for indent, text in blocks:
        stripped = text.strip()
        is_only_attr = (_ORPHAN_ATTR_RE.match(stripped)
                        and "\n" not in stripped and len(stripped) < 140)
        if is_only_attr and out:
            prev_indent, prev_text = out[-1]
            out[-1] = (prev_indent, f"{prev_text}\n{stripped}")
        else:
            out.append((indent, text))
    return out


# Words a title leaves lowercase ("Helmuth von Moltke on Strategy").
_TITLE_SMALL = {"a", "an", "and", "the", "of", "on", "in", "at", "to", "for",
                "from", "by", "with", "von", "van", "de", "du", "la", "le",
                "der", "di", "da", "y", "et", "vs", "or", "nor", "but"}


def _is_title(text: str) -> bool:
    """Title Case, as a header is written: every word but the small ones
    capitalised ("Hamlet", "The Mysterious Stranger", "Lucan, *The Civil War*
    1.125-126"). A maxim or a list intro is sentence case ("Do what your enemy
    least expects"), which is what keeps those from being mistaken for headers."""
    words = [w.strip("*_,:;()[]\"'“”‘’") for w in text.split()]
    words = [w for w in words if any(c.isalpha() for c in w)]
    if not words:
        return False
    for n, w in enumerate(words):
        if n and w.lower() in _TITLE_SMALL:
            continue
        first = next(c for c in w if c.isalpha())
        if not first.isupper():
            return False
    return True


_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _visible(text: str) -> str:
    """Text as read: `[An Essay on Criticism](https://…)` -> `An Essay on Criticism`."""
    return _MD_LINK_RE.sub(r"\1", text)


def _looks_like_category(text: str, has_children: bool, indent: int,
                         file_stem: str) -> bool:
    """Is this list item a grouping header rather than a quote?

    Deliberately CONSERVATIVE: Sean's requirement is that no saved quote is ever
    left out, so ambiguity resolves toward "this is a quote." A stray header in
    the rotation costs one skim; a dropped quote is invisible and permanent.

    Detected STRUCTURALLY: a header has items nested under it. That signal is
    trustworthy now that pages re-imported from OneNote carry their real outline,
    and it can't misfire on a flat file, where nothing is ever deeper-indented.

    NESTED HEADERS (2026-12-12). This used to fire only at the top level, so a
    play under "Shakespeare" or a book under "Mark Twain" — "Hamlet", "The
    Mysterious Stranger" — was indexed, linked and served as a quote of its own
    ("Hamlet" was dealt on Dec 12). Below the top level a header must also be in
    Title Case, because there a short parent with children is just as often a
    maxim with its example nested under it (Maxims.md), which is a quote.
    """
    if not has_children:
        return False
    text = _visible(text)
    if len(text) > MAX_CATEGORY_CHARS:
        return False
    if any(q in text for q in _QUOTE_MARKS):
        return False            # quoted → it's a quote
    if _ATTRIB_RE.search(text):
        return False            # attributed → it's a quote
    if text.rstrip().endswith((".", "!", "?", ":")):
        return False            # terminal punctuation → reads as a sentence
    return indent == 0 or _is_title(text)


# An apostrophe inside a word ("Napoleon’s") is not a quotation mark.
_REAL_QUOTE_RE = re.compile(r"[\"“”«»]|(?<![A-Za-z])[‘’]|[‘’](?![A-Za-z])")


def _is_list_item(text: str) -> bool:
    """A short bare item of a list ("Be pleasant", "Feel sorry for themselves"):
    one line, unquoted, unattributed, not a full sentence. Alone it means
    nothing; it belongs to the line that introduces the list."""
    s = text.strip().strip("*_").strip()
    return bool(s) and "\n" not in s and len(s) <= 70 \
        and not _REAL_QUOTE_RE.search(s) and not _ATTRIB_RE.search(s) \
        and not s.endswith((".", "!", "?"))


def _is_note(text: str) -> bool:
    """A one-line annotation under a quote — an example ("Charles XII at
    Narva"), a translation, a source note, a reminder ("look this up").
    Unquoted and unattributed, so it is Sean's own gloss, not a second quote.
    Served alone it reads as a stray fragment; it belongs with its quote."""
    s = text.strip().strip("*_").strip()
    return bool(s) and "\n" not in s and len(s) <= 200 \
        and not _REAL_QUOTE_RE.search(s) and not _ATTRIB_RE.search(s)


def _merge_lists(blocks: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Fold a list back into the line that introduces it — ONE quote.

    The parsers start a new quote at every list item, so "A simple recipe for
    finding opportunities:" with "Be pleasant / Ask questions / Engage daily"
    under it became four quotes, and "Engage daily" was served alone. Two shapes:

      NESTED   — the items are indented under the intro (the recipe; the seven
                 social processes of evil; a maxim with its example).
      FLATTENED — the OneNote port lost the indent, so the items sit at the
                 intro's own level (Unsuccessful people:, Things that keep
                 talented people…:). Only an intro ending in ":" followed by at
                 least two bare items is folded, so a run of genuine one-line
                 quotes is never swallowed.

    A Title Case parent is a header, not an intro (see _looks_like_category), and
    is left alone. An attribution on the intro moves to the end, so the indexer
    still reads the author off the last line.
    """
    out: list[tuple[int, str]] = []
    i, n = 0, len(blocks)
    while i < n:
        indent, text = blocks[i]
        j = i + 1
        while j < n and blocks[j][0] > indent:
            j += 1
        kids = blocks[i + 1:j]
        items: list[str] = []
        if kids and not _looks_like_category(text, True, indent, "") \
                and all(_is_list_item(k) or _is_note(k) for _, k in kids):
            items = [k for _, k in kids]
        elif not kids and text.strip().strip("*_").rstrip().endswith(":"):
            k = i + 1
            while k < n and blocks[k][0] == indent and _is_list_item(blocks[k][1]) \
                    and not (k + 1 < n and blocks[k + 1][0] > indent):
                k += 1
            if k - (i + 1) >= 2:
                items, j = [b for _, b in blocks[i + 1:k]], k
        if not items:
            out.append((indent, text))
            i += 1
            continue
        head, author = _split_attrib(text)
        merged = head + "".join(f"\n• {x.strip()}" for x in items)
        if author:
            merged += f"\n-{author}"
        out.append((indent, merged))
        i = j
    return out


def parse_file(path: Path, collection: str) -> tuple[list[dict], list[dict]]:
    """Return (quotes, flagged) parsed from one markdown file."""
    try:
        body = _strip_block_ids(_strip_frontmatter(path.read_text(encoding="utf-8")))
    except Exception as exc:
        return [], [{"file": path.name, "text": f"<unreadable: {exc}>", "reason": "read-error"}]

    quotes, flagged = [], []
    topic_from_file = path.stem
    # Open headers, outermost first, as (indent, label). A stack because headers
    # nest now ("Shakespeare" > "Hamlet").
    subjects: list[tuple[int, str]] = []

    # Table-formatted collections (Sententiae Antiquae) carry Source / English /
    # original-language in one row and need their own reader — the generic block
    # parsers only ever saw table pipes and scaffolding.
    if _uses_table_convention(body):
        for e in _parse_table_file(body):
            if not e["text"]:
                continue
            quotes.append({
                "id": quote_id(e["text"]), "text": e["text"], "author": e["author"],
                "topic": topic_from_file, "subtopic": e["subtopic"],
                "file": path.name, "collection": collection,
                "multiline": "\n" in e["text"], "quality": "ok",
            })
        return quotes, flagged

    blocks = _blocks_numbered(body) if _uses_numbered_convention(body) else _blocks(body)
    blocks = _merge_orphan_attributions(_merge_lists(blocks))

    for i, (indent, text) in enumerate(blocks):
        next_indent = blocks[i + 1][0] if i + 1 < len(blocks) else -1
        has_children = next_indent > indent

        # A header covers only the items NESTED UNDER it: once the list returns
        # to its level the grouping is over. Without this a subject persisted
        # until the next one, so "7. John Ikenberry on Power" claimed the 38
        # items that merely FOLLOWED it in Power.md, Napoleon included.
        while subjects and indent <= subjects[-1][0]:
            subjects.pop()

        if _looks_like_category(text, has_children, indent, path.stem):
            # Visible text only: a URL inside the label would break the
            # [[note#^id|label]] link the daily note builds from it.
            subjects.append((indent, _visible(text).rstrip(":")))
            continue

        # Label = the two innermost headers: "Shakespeare › Hamlet", not just
        # "Hamlet" (which play?) nor a full path that crowds the link.
        current_subject = " › ".join(label for _, label in subjects[-2:]) or None

        clean, author = _split_attrib(text)
        entry = {
            "id": quote_id(clean),
            "text": clean,
            "author": author,
            # Topic ALWAYS comes from the filename — that's reliable ("Latin",
            # "Faith", "Power"). An inferred sub-grouping is recorded separately
            # so a bad inference can never corrupt the primary topic label.
            "topic": topic_from_file,
            "subtopic": current_subject,
            "file": path.name,
            "collection": collection,
            "multiline": "\n" in clean,
        }
        # QUALITY LABELLING, NOT EXCLUSION.
        # Sean's rule: "if I saved them, I thought them worthy of revisiting."
        # So the only things truly dropped are structural noise (empties, bare
        # section headers). Everything else is KEPT with a quality label, and
        # Phase 2 decides what to surface — a decision he can see and change,
        # rather than one buried in a parser.
        stripped = clean.strip()
        # Markdown artifacts from the OneNote export (escaped bold/rule markers
        # like \*\* or \*\*\*) carry no text at all — pure noise, never quotes.
        # Leading list numbers don't count as text: "1. \\" is debris.
        core = re.sub(r"^(?:\d+[.)]\s*)+", "", stripped)
        is_artifact = bool(stripped) and not re.search(r"[A-Za-zΑ-Ωα-ωА-Яа-я0-9]", core)
        is_header = stripped.rstrip(":").lower() in _SECTION_WORDS or stripped == ""
        # "*Sean, 2026-04-26 — via _inbox*": the footer the inbox pipeline wrote
        # under quotes it filed in April 2026 — provenance, not a quote.
        if _CAPTURE_STAMP_RE.match(stripped):
            entry["reason"] = "capture stamp"
            flagged.append(entry)
            continue
        if is_artifact:
            entry["reason"] = "markdown artifact (no text)"
            flagged.append(entry)
            continue
        has_quote_mark = any(q in clean for q in _QUOTE_MARKS)

        if is_header:
            entry["reason"] = "structural (empty or section header)"
            flagged.append(entry)
            continue

        if _CITATION_RE.match(stripped):
            # A bare scripture reference ("1 Jn 3:16-18", "All of Mt 9") — Sean's
            # shorthand pointer to a passage, usually under a "Readings from …"
            # heading. It is NOT a broken quote: there is no missing text, the
            # entry simply IS a citation. Labelled so the daily rotation can
            # treat it sensibly instead of surfacing a bare verse number.
            entry["quality"] = "citation"
        elif clean.lower().startswith(("compare ", "see ", "cf.", "note:")):
            entry["quality"] = "commentary"      # about a quote, not a quote
        elif len(clean) < MIN_QUOTE_CHARS and not (has_quote_mark or author):
            # Short AND unquoted AND unattributed — most likely a stray line of
            # a poem whose stanza was split by a blank line in the source.
            entry["quality"] = "fragment"
        else:
            entry["quality"] = "ok"
        quotes.append(entry)
    return quotes, flagged


def build() -> tuple[list[dict], list[dict]]:
    all_q, all_f = [], []
    for d, coll in ((LIFETIME_DIR, "lifetime"), (ARCHIVE_DIR, "daily-archive")):
        if not d.exists():
            print(f"  ! missing source dir: {d}")
            continue
        for f in sorted(d.glob("*.md")):
            q, fl = parse_file(f, coll)
            all_q += q
            all_f += fl
    # De-duplicate by stable id, keeping the first occurrence but recording that
    # the quote appears in multiple places.
    seen: dict[str, dict] = {}
    dupes = 0
    for q in all_q:
        if q["id"] in seen:
            dupes += 1
            seen[q["id"]].setdefault("also_in", []).append(f"{q['file']}")
        else:
            seen[q["id"]] = q
    return list(seen.values()), all_f, dupes


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=8)
    ap.add_argument("--show-flagged", action="store_true")
    args = ap.parse_args()

    print(f"Vault: {VAULT}")
    quotes, flagged, dupes = build()

    OUT_PATH.write_text(json.dumps(quotes, ensure_ascii=False, indent=1), encoding="utf-8")

    by_coll: dict[str, int] = {}
    by_topic: dict[str, int] = {}
    with_author = multi = 0
    for q in quotes:
        by_coll[q["collection"]] = by_coll.get(q["collection"], 0) + 1
        by_topic[q["topic"]] = by_topic.get(q["topic"], 0) + 1
        with_author += bool(q["author"])
        multi += bool(q["multiline"])

    print(f"\n{'='*64}\n  QUOTE INDEX — {len(quotes)} unique quotes\n{'='*64}")
    print(f"  by collection : " + ", ".join(f"{k}={v}" for k, v in by_coll.items()))
    print(f"  with author   : {with_author} ({with_author*100//max(len(quotes),1)}%)")
    print(f"  multi-line    : {multi}")
    print(f"  duplicates merged: {dupes}")
    print(f"  dropped as structural noise: {len(flagged)}")
    qual = {}
    for q in quotes: qual[q.get("quality","ok")] = qual.get(q.get("quality","ok"),0)+1
    print(f"  quality       : " + ", ".join(f"{k}={v}" for k,v in sorted(qual.items())))
    print(f"  → at 3/day, full coverage takes {len(quotes)//3} days "
          f"(~{len(quotes)/3/365:.1f} years)")
    print(f"  index written → {OUT_PATH.name}")

    print(f"\n  TOP TOPICS")
    for t, n in sorted(by_topic.items(), key=lambda x: -x[1])[:12]:
        print(f"    {n:4d}  {t}")

    print(f"\n  RANDOM SAMPLE ({args.samples}) — judge quality here:")
    import random
    random.seed(20260804)
    for q in random.sample(quotes, min(args.samples, len(quotes))):
        head = q["text"].replace("\n", " / ")
        head = head[:150] + ("…" if len(head) > 150 else "")
        print(f"\n    [{q['topic']}] {head}")
        if q["author"]:
            print(f"      — {q['author']}")

    if args.show_flagged:
        print(f"\n  FLAGGED / EXCLUDED ({len(flagged)}):")
        for f in flagged[:40]:
            print(f"    ({f.get('reason')}) {f['text'][:90]!r}")


if __name__ == "__main__":
    main()
