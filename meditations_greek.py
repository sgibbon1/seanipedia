"""Attach the original Greek to Marcus Aurelius quotes in the daily journal
(A Calendar of Wisdom, and since 2027 Sententiae Antiquae).

WHY THIS EXISTS
---------------
Sean sometimes adds a passage from the *Meditations* under ## A Calendar of
Wisdom, as a citation line and his English translation:

    Marcus Aurelius, *Meditations*, 2.2
    Quit your books... don't let this directing mind of yours be enslaved ...

Before --parse saves the day to _journal/, this module looks up the Greek in
Wikisource's edition (Farquharson, 1944) and lays the entry out the way
sententiae_format lays out Sententiae Antiquae:

    **Marcus Aurelius, *Meditations* 2.2**

    > “Quit your books... don't let this directing mind of yours ...”

    *ἄφες τὰ βιβλία˙ … μηκέτι τὸ εἱμαρμένον ἢ παρὸν δυσχερᾶναι ἢ μέλλον ὑπιδέσθαι.*

HOW THE GREEK IS FOUND
----------------------
1. Each book is fetched once from el.wikisource.org and cached on disk
   (~/Library/Caches/seanipedia/meditations/). Wikisource rate-limits bursts of
   requests, and the Greek text never changes, so one fetch per book is enough.
2. Sean usually quotes a slice of a chapter, so Claude picks the Greek that
   matches his English. It is shown the cited chapter AND its neighbours,
   because Wikisource's chapter breaks drift from the usual English numbering
   in a few books (e.g. Book 4 has 50 chapters there, 51 in Loeb/Hays).
3. LOAD-BEARING CHECK: every Greek segment Claude returns must appear letter
   for letter in the Wikisource chapter it named. A language model can write
   plausible-looking Greek that isn't in the text; this check is what stops
   that from reaching a permanent record. Failing it means "no Greek".

WHAT IT NEVER DOES
------------------
It never changes Sean's words: the English and any Greek he typed himself are
kept exactly (only line-joined and marked up). If he already supplied the
Greek, nothing is fetched. If anything fails — network, Claude, the check —
the entry is still formatted, just without Greek, and the reason is printed to
the parse log. Anything it doesn't recognise passes through verbatim.
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

CACHE_DIR = Path.home() / "Library" / "Caches" / "seanipedia" / "meditations"
WIKISOURCE_API = "https://el.wikisource.org/w/api.php"
# Generic client name (Wikimedia asks for a descriptive User-Agent; no personal
# contact details go in it).
USER_AGENT = "seanipedia-meditations-greek/1.0 (personal journal tool)"

# "Marcus Aurelius, *Meditations*, 2.2" / "Marcus Aurelius, Meditations 2.14.2"
# (bold, italics and the comma before the number are all optional).
_CITE = re.compile(
    r"^\**\s*Marcus Aurelius,?\s+\*?Meditations\*?,?\s+(\d+)\.(\d+)((?:\.\d+)*)\s*\**\s*$")
_GREEK_CHAR = re.compile(r"[Ͱ-Ͽἀ-῿]")
_OPEN_QUOTE = re.compile(r"^[“\"‘]")


def _is_greek(line: str) -> bool:
    letters = [c for c in line if c.isalpha()]
    return bool(letters) and sum(bool(_GREEK_CHAR.match(c)) for c in letters) / len(letters) > 0.6


def _norm(s: str) -> str:
    """Collapse whitespace (the Wikisource text has stray double spaces)."""
    return re.sub(r"\s+", " ", s).strip()


# ── Wikisource text ─────────────────────────────────────────────────────────

def _fetch_book(book: int) -> list[str]:
    """Return the chapters of one book (index 0 = chapter 1), cached on disk."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / f"book{book:02d}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    query = urllib.parse.urlencode({
        "action": "parse", "page": f"Τα εις εαυτόν/{book}",
        "prop": "wikitext", "format": "json"})
    req = urllib.request.Request(f"{WIKISOURCE_API}?{query}",
                                 headers={"User-Agent": USER_AGENT})
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                wikitext = json.load(resp)["parse"]["wikitext"]["*"]
            break
        except Exception as exc:    # rate limit or network: back off and retry
            last_exc = exc
            time.sleep(5 * (attempt + 1))
    else:
        raise RuntimeError(f"Wikisource fetch failed for book {book}: {last_exc}")
    # Each chapter is one numbered-list item ("#…") in the wikitext.
    chapters = [_norm(m) for m in re.findall(r"^#(?![#:*])(.*)$", wikitext, re.MULTILINE)]
    if not chapters:
        raise RuntimeError(f"no chapters found in Wikisource book {book}")
    path.write_text(json.dumps(chapters, ensure_ascii=False, indent=0), encoding="utf-8")
    return chapters


# ── Matching English → Greek ────────────────────────────────────────────────

_SYSTEM = (
    "You align an English translation of Marcus Aurelius's Meditations with the "
    "original Greek. You are given the English excerpt, its citation, and several "
    "numbered Greek chapters from that book. Find the chapter that the English "
    "translates and return the Greek that corresponds to the excerpt.\n"
    "Rules:\n"
    "- Copy Greek EXACTLY, character for character, from the chapter text given. "
    "Never edit, normalise accents, or supply Greek from memory.\n"
    "- Return one or more segments, each a contiguous substring of that chapter, "
    "in order. Use several segments only where the English skips part of the "
    "chapter (e.g. an ellipsis); otherwise return one.\n"
    "- Each segment should begin and end at a natural word or clause boundary "
    "and cover what the English translates, no more.\n"
    "- If no chapter matches, return chapter 0 and no segments."
)

_SCHEMA = {
    "type": "object",
    "properties": {
        "chapter": {"type": "integer"},
        "segments": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["chapter", "segments"],
}


def find_greek(book: int, chapter: int, english: str) -> str | None:
    """Return the matching Greek (segments joined by ' … '), or None."""
    chapters = _fetch_book(book)
    lo, hi = max(1, chapter - 2), min(len(chapters), chapter + 2)
    if lo > hi:
        print(f"  Meditations: {book}.{chapter} is past the end of book {book}")
        return None
    shown = "\n\n".join(f"[Chapter {n}]\n{chapters[n - 1]}" for n in range(lo, hi + 1))
    user = (f"Citation: Meditations {book}.{chapter}\n\n"
            f"English excerpt:\n{english}\n\n"
            f"Greek chapters from Book {book}:\n\n{shown}")

    from llm import complete     # imported here so formatting works without it
    raw = complete(system=_SYSTEM, user=user, max_tokens=4000,
                   anthropic_model="claude-opus-5-5", project="seanipedia",
                   script="meditations_greek.py", label=f"greek {book}.{chapter}",
                   response_schema=_SCHEMA)
    try:
        data = json.loads(re.sub(r"^```(?:json)?|```$", "", raw.strip()).strip())
        got_ch, segments = int(data["chapter"]), [_norm(s) for s in data["segments"]]
    except Exception as exc:
        print(f"  Meditations: unreadable answer for {book}.{chapter} ({exc})")
        return None
    if not segments or not (lo <= got_ch <= hi):
        print(f"  Meditations: no Greek match found for {book}.{chapter}")
        return None
    # The verbatim check (see module docstring): each segment must occur in the
    # named chapter, in order.
    source, pos = chapters[got_ch - 1], 0
    for seg in segments:
        i = source.find(seg, pos)
        if not seg or i < 0:
            print(f"  Meditations: Greek for {book}.{chapter} failed the verbatim "
                  f"check — left out")
            return None
        pos = i + len(seg)
    if got_ch != chapter:
        print(f"  Meditations: {book}.{chapter} matched Wikisource chapter {got_ch}")
    return " … ".join(segments)


# ── Formatting ──────────────────────────────────────────────────────────────

def _format_entry(lines: list[str]) -> str | None:
    """Format one citation + English (+ optional Greek) entry, or None."""
    m = _CITE.match(lines[0])
    if not m or len(lines) < 2:
        return None
    book, chapter, sub = int(m.group(1)), int(m.group(2)), m.group(3)
    body = lines[1:]
    if any(re.match(r"\s*(?:[-*+]|\d+[.)])\s", l) for l in body):
        return None      # a list of notes, not a passage: leave it as written
    # A comment typed straight after a quoted passage isn't part of the quote.
    comment: list[str] = []
    if _OPEN_QUOTE.match(body[0]):
        end = next((i for i, l in enumerate(body) if re.search(r"[”\"][.,;:!?]*$", l)), None)
        if end is not None:
            after = next((i for i in range(end + 1, len(body)) if not _is_greek(body[i])),
                         len(body))
            body, comment = body[:after], body[after:]
    split = next((i for i, l in enumerate(body) if _is_greek(l)), len(body))
    english, greek = " ".join(l.strip() for l in body[:split]), \
                     " ".join(l.strip() for l in body[split:])
    if not english:
        return None
    if not greek:
        try:
            greek = find_greek(book, chapter, english) or ""
        except Exception as exc:
            print(f"  Meditations: Greek lookup failed for {book}.{chapter} — {exc}")
            greek = ""
    quoted = english if _OPEN_QUOTE.match(english) else f"“{english}”"
    out = f"**Marcus Aurelius, *Meditations* {book}.{chapter}{sub}**\n\n> {quoted}"
    if greek:
        greek = greek.strip("*_ ")
        out += f"\n\n*{greek}*"
    if comment:
        out += "\n\n" + "\n".join(comment)
    return out


def format_calendar(body: str) -> str:
    """Return the Calendar of Wisdom section with any Meditations entries
    formatted; everything else (e.g. the Tolstoy reading) is left verbatim."""
    paras = re.split(r"(\n\s*\n)", body)     # keep the separators
    out: list[str] = []
    i = 0
    while i < len(paras):
        para = paras[i]
        lines = [l for l in para.splitlines() if l.strip()]
        if lines and _CITE.match(lines[0]) and not lines[0].startswith("**"):
            # Greek typed as its own paragraph right after the English belongs
            # to this entry.
            if i + 2 < len(paras):
                nxt = [l for l in paras[i + 2].splitlines() if l.strip()]
                if nxt and all(_is_greek(l) for l in nxt):
                    lines += nxt
                    i += 2
            formatted = _format_entry(lines)
            out.append(formatted if formatted else para)
        else:
            out.append(para)
        i += 1
    return "".join(out)


# ── Backfill an existing journal day ────────────────────────────────────────

def fix_journal(path: Path, year: int) -> bool:
    """Format the Meditations entries in one year's Calendar of Wisdom section
    of an existing _journal/MM-DD.md. Returns True if the file changed."""
    import journal_years
    text = path.read_text(encoding="utf-8")
    blocks = journal_years.parse_year_blocks(text)
    block = blocks.get(year)
    if not block:
        return False
    m = re.search(r"(^### A Calendar of Wisdom[ \t]*\n)(.*?)(?=^### |\Z)", block,
                  re.MULTILINE | re.DOTALL)
    if not m:
        return False
    new_section = format_calendar(m.group(2).strip())
    if new_section == m.group(2).strip():
        return False
    blocks[year] = block[:m.start(2)] + "\n" + new_section + "\n\n" + block[m.end(2):].lstrip()
    month_day = re.search(r'^date_display: "(.+)"', text, re.MULTILINE).group(1)
    path.write_text(journal_years.render_file(month_day, blocks), encoding="utf-8")
    return True


if __name__ == "__main__":
    # python3 meditations_greek.py <journal file> [year]   — backfill one day
    import os
    from dotenv import load_dotenv
    here = Path(__file__).parent
    load_dotenv(Path.home() / ".config" / "seanipedia" / ".env", override=True)
    load_dotenv(here / ".env")
    sys.path.insert(0, str(here))
    target = Path(sys.argv[1])
    yr = int(sys.argv[2]) if len(sys.argv) > 2 else int(time.strftime("%Y"))
    print("changed" if fix_journal(target, yr) else "unchanged")
