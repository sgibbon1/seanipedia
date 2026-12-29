#!/usr/bin/env python3
"""quotes_blockids.py — stamp Obsidian block IDs onto quotes in the source pages.

WHY THIS EXISTS
The daily brief surfaces three quotes a day; each should link back to the exact
spot it came from. Obsidian offers only two link targets inside a note: a
HEADING (`[[file#Heading]]`) or a BLOCK (`[[file#^id]]`). The quote pages carry
exactly ONE heading each (`# By Subject`) — subjects like "Ideas" are numbered
list items, not headings — so heading links cannot reach a quote. Block refs are
the only mechanism that can, and they require an `^id` marker in the source.

WHY IT DOESN'T TOUCH THE PARSERS
quotes_index.py's three parsers (numbered / table / paragraph) are delicate — a
past bulk edit to these files destroyed nesting and doubled the fragment count.
Rather than refactor them to emit line numbers, this script locates each quote
INDEPENDENTLY by matching its final line against the file, so indexing behaviour
is bit-for-bit unchanged. Anything it cannot place unambiguously is SKIPPED and
reported, never guessed — an unlinked quote is a small loss, a mislinked one is
a lie about a source.

SAFETY
  - --dry-run is the default; --apply writes.
  - Backs up every file it touches first.
  - Idempotent: a line that already carries a `^id` is left alone, so re-running
    after a OneNote re-import (which rewrites the file and wipes markers) simply
    restores them.
  - Markers are invisible in Obsidian's reading view.

Usage:
    python3 quotes_blockids.py                 # dry run, prints coverage
    python3 quotes_blockids.py --apply
    python3 quotes_blockids.py --file "By Subject.md" --apply
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

HERE = Path(__file__).parent
# Secrets: LOCAL disk first (~/.config/seanipedia/.env), Drive copy as fallback.
# See daily_brief/daily_brief.py for why.
_LOCAL_ENV = Path.home() / ".config" / "seanipedia" / ".env"
load_dotenv(dotenv_path=_LOCAL_ENV if _LOCAL_ENV.exists() else HERE / ".env",
            override=True)

VAULT = Path(os.environ.get("VAULT_PATH", "./vault"))
INDEX_PATH = HERE / "quotes_index.json"
# id -> complete link target (note path plus #^id), for quotes_daily.py.
MAP_PATH = HERE / "quotes_blockids.json"
LIFETIME_DIR = VAULT / "_sources" / "Τά εἰς ἑαυτόν" / "Quotes"
ARCHIVE_DIR = VAULT / "archive" / "Quotes"
BACKUP = Path.home() / "scripts" / f"quotes-blockid-backup-{date.today().isoformat()}"

_NUM_RE = re.compile(r"^\s*\d+[.)]\s+")          # same convention as quotes_index
_BLOCKID_RE = re.compile(r"\s\^[A-Za-z0-9-]+\s*$")
_BULLET_RE = re.compile(r"^[-*+•]\s+")
# The markers this script writes: a quote id, 12 hex digits. Anything else
# (a block id Sean made himself) is never touched.
# The space before it is optional: hand-editing a line can swallow it
# ("…his lessons^357d6416dd2f"), which leaked the id into the quote's text.
_OWN_MARKER_RE = re.compile(r"[ \t]*\^([0-9a-f]{12})[ \t]*$")
# Pruning trusts the index to be complete; a broken build that indexed only a
# handful of quotes must not strip the markers of everything else.
_MIN_INDEX_FOR_PRUNE = 1000


def _dir_for(collection: str) -> Path:
    return LIFETIME_DIR if collection == "lifetime" else ARCHIVE_DIR


def _note_path(collection: str, fname: str) -> str:
    """Vault-relative path WITHOUT .md, for an unambiguous wikilink.

    Date-named quote archives collide with journal and study notes of the same
    name, so `[[20260425#^id]]` would resolve arbitrarily. Qualifying the path
    pins it."""
    stem = fname[:-3] if fname.endswith(".md") else fname
    if collection == "lifetime":
        return f"_sources/\u03a4\u03ac \u03b5\u1f30\u03c2 \u1f11\u03b1\u03c5\u03c4\u03cc\u03bd/Quotes/{stem}"
    return f"archive/Quotes/{stem}"


# A quote's text as INDEXED is not what sits on the source line: quotes_index
# splits the attribution off ("… -T.E. Lawrence" -> text + author), the table
# file wraps cells in pipes, and some lines carry ** emphasis. So an exact line
# match finds only ~58% of the corpus. We match by CONTAINMENT instead, guarded
# by length: a 25-character-plus verbatim run is specific enough that a false
# positive is implausible, while short lines still demand exact equality.
_MIN_CONTAINMENT = 25


def _key(s: str) -> str:
    """Comparison key: drop a leading list number, collapse whitespace.

    Deliberately does NOT normalise quote marks or case — the index stores text
    verbatim, so matching on the raw characters is what makes a hit trustworthy.
    """
    # Strip any marker ALREADY on the line, or a stamped line stops matching its
    # own quote on a re-run — which would send the tool hunting for another line
    # and stamp the wrong one. This is what makes the script safely idempotent.
    s = _OWN_MARKER_RE.sub("", _BLOCKID_RE.sub("", s))
    s = _NUM_RE.sub("", s.strip())
    # A list folded into one quote (quotes_index._merge_lists) carries its items
    # as "• item"; the source has "3. item" or "- item". Strip both sides alike.
    s = _BULLET_RE.sub("", s)
    return re.sub(r"\s+", " ", s).strip()


_QUOTE_MARKS = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"})


def _loose(s: str) -> str:
    """Case- and quote-mark-insensitive key, used only to find a quote's copies."""
    return s.translate(_QUOTE_MARKS).casefold()


_ATTRIB_TAIL_RE = re.compile(r"^\s*[-–—]\s*\S")


def _matches(line_key: str, want: str) -> bool:
    """Is `want` (an indexed quote's last line) the content of this source line?"""
    if not want:
        return False
    if len(want) >= _MIN_CONTAINMENT:
        return want in line_key
    # Short quotes ("Ultima Ratio Regum", "All politics is local.") are too brief
    # to trust anywhere in a line, but they're safe when the line STARTS with
    # them and the only thing following is an attribution — which is exactly the
    # shape the indexer split off in the first place.
    if line_key == want:
        return True
    if line_key.startswith(want):
        rest = line_key[len(want):]
        return not rest.strip() or bool(_ATTRIB_TAIL_RE.match(rest))
    return False


# "- item" / "3. item". Group 1 = indent, 2 = number (None for a bullet).
_LIST_ITEM_RE = re.compile(r"^([ \t]*)(?:(\d+)[.)]|[-*+])[ \t]+")


def _is_row(line: str) -> bool:
    return line.lstrip().startswith("|")


def block_ends(lines: list[str]) -> list[int]:
    """For each line, the last line of the Markdown block Obsidian puts it in.

    Obsidian honours ONE ^id per block, on the block's last line; any other id
    in the block is dead and its link opens the top of the page. Two shapes
    here put several quotes in one block (found 2026-12-28: 94 dead ids):
      - a table (Sententiae Antiquae): all its rows are one block
      - "6. Fear" followed by an indented "7. …": Markdown only lets a nested
        list interrupt a paragraph if it starts at 1, so 7, 8, 9… are read as
        more of item 6's paragraph.
    """
    ends = list(range(len(lines)))
    start = None        # first line of the open block
    content = 0         # column where the open item's text begins
    table = False
    for i, line in enumerate(lines):
        if not line.strip() or line.startswith("#"):
            start = None
            continue
        if _is_row(line) != table:
            start = None
        table = _is_row(line)
        if start is not None and not table:
            m = _LIST_ITEM_RE.match(line)
            if m:
                indent = len(m.group(1).expandtabs(4))
                if not (indent >= content and m.group(2) not in (None, "1")):
                    start = None        # a real new item
        if start is None:
            start = i
            m = _LIST_ITEM_RE.match(line)
            content = len(m.group(0).expandtabs(4)) if m else 0
        for j in range(start, i + 1):
            ends[j] = i
    return ends


def place(lines: list[str], quotes: list[dict]) -> tuple[dict[int, str], list[dict]]:
    """Map file-line-index -> quote id, plus the quotes that couldn't be placed.

    Quotes appear in the index in document order, so we scan forward and never
    reuse a line. That ordering is also what disambiguates a quote whose closing
    line is repeated elsewhere in the page.
    """
    assigned: dict[int, str] = {}
    unplaced: list[dict] = []
    keys = [_key(l) for l in lines]
    ends = block_ends(lines)
    # NEVER stamp inside YAML frontmatter. quotes_index parses the body AFTER
    # frontmatter is stripped, so its line numbering and ours disagree there —
    # and a fallback scan once appended a marker to the opening `---`, which
    # corrupts the frontmatter block Obsidian reads for title/type/section.
    body_start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                body_start = i + 1
                break
    for i in range(body_start):
        keys[i] = "\x00"          # unmatchable sentinel
    cursor = body_start
    for q in quotes:
        tail = q["text"].splitlines()[-1] if q["text"].splitlines() else ""
        want = _key(tail)
        if not want:
            unplaced.append(q)
            continue
        hit = None
        for i in range(cursor, len(lines)):
            if i in assigned:
                continue
            if _matches(keys[i], want):
                hit = i
                break
        if hit is None:
            # Fall back to a full-file scan: the index de-duplicates across
            # files, so a quote's first occurrence may sit earlier than cursor.
            for i in range(body_start, len(lines)):
                if i not in assigned and _matches(keys[i], want):
                    hit = i
                    break
        if hit is None and q.get("_copy"):
            # A copy is a near-duplicate by the INDEX's looser rule (case and
            # curly-vs-straight quotes ignored), so "…choose Socialism" on one
            # page and "…choose socialism" on another share an id. Matching the
            # copy needs that same looseness; primaries keep the strict match.
            loose_want = _loose(want)
            for i in range(body_start, len(lines)):
                if i not in assigned and _matches(_loose(keys[i]), loose_want):
                    hit = i
                    break
        if hit is None:
            # A table row holds the whole quote on one line, so any long line of
            # it identifies the row. Needed when the LAST line is too short to
            # trust ("-Seneca the Younger", "ubi uber, ibi tuber"). Must be the
            # only matching row — never guess.
            for part in map(_key, q["text"].splitlines()):
                rows = [i for i in range(body_start, len(lines))
                        if i not in assigned and _is_row(lines[i])
                        and len(part) >= _MIN_CONTAINMENT and part in keys[i]]
                if len(rows) == 1:
                    hit = rows[0]
                    break
        if hit is None:
            unplaced.append(q)
            continue
        # The quote text may end on the line BEFORE its attribution ("“…”" then
        # "-James Clear"). An id only works on the block's last line, so it
        # belongs on the attribution. An id already sitting on the quote line is
        # moved (main() clears the old spot), unless it's someone else's.
        nxt = hit + 1
        held = _BLOCKID_RE.search(lines[hit])
        own = _OWN_MARKER_RE.search(lines[hit])
        if (nxt < len(lines) and nxt not in assigned and ends[hit] == nxt
                and (not held or (own and own.group(1) == q["id"]))
                and not _LIST_ITEM_RE.match(lines[nxt])
                and _ATTRIB_TAIL_RE.match(lines[nxt]) and len(lines[nxt].strip()) < 120):
            hit = nxt
        assigned[hit] = q["id"]
        cursor = hit + 1
    return assigned, unplaced


def q_text(qs: list[dict], qid: str) -> str:
    return next((q["text"][:70] for q in qs if q["id"] == qid), qid)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write the markers")
    ap.add_argument("--file", help="limit to one source file, e.g. 'By Subject.md'")
    args = ap.parse_args()

    if not INDEX_PATH.exists():
        raise SystemExit("quotes_index.json not found — run quotes_index.py first.")
    quotes = json.loads(INDEX_PATH.read_text(encoding="utf-8"))

    by_file: dict[tuple[str, str], list[dict]] = {}
    for q in quotes:
        if args.file and q["file"] != args.file:
            continue
        by_file.setdefault((q["collection"], q["file"]), []).append(q)
    # COPIES. The index merges a quote saved on several pages into one entry
    # (first occurrence wins, the rest listed in also_in). Without this, only
    # the first copy got a marker and the others looked unindexed. Every copy
    # now carries the SAME id — legal, since Obsidian block ids are per-page and
    # a link names the page. Copies go AFTER each page's own quotes so the
    # document-order scan in place() is undisturbed (its full-file fallback
    # finds them); they're flagged so the daily link keeps the first copy.
    for q in quotes:
        for other in q.get("also_in") or []:
            if args.file and other != args.file:
                continue
            coll = "lifetime" if (LIFETIME_DIR / other).exists() else "archive"
            if (coll, other) == (q["collection"], q["file"]):
                continue                      # duplicated within one page
            by_file.setdefault((coll, other), []).append({**q, "_copy": True})

    tot_placed = tot_unplaced = tot_existing = files_changed = tot_pruned = 0
    valid_ids = {q["id"] for q in quotes}
    prune = len(valid_ids) >= _MIN_INDEX_FOR_PRUNE
    if not prune:
        print(f"  ! index has only {len(valid_ids)} quotes — not pruning stale markers")
    placed_map: dict[str, str] = {}
    problems: list[str] = []

    for (coll, fname), qs in sorted(by_file.items(), key=lambda kv: kv[0][1]):
        path = _dir_for(coll) / fname
        if not path.exists():
            problems.append(f"{fname}: source file not found ({path})")
            tot_unplaced += len(qs)
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        # PRUNE FIRST. A marker whose id is no longer in the index belongs to a
        # line that stopped being a quote — a header ("Hamlet"), or one item of
        # a list now folded into a single quote — or to a quote whose text was
        # edited. Left in place it (a) makes a header look indexed and (b) sits
        # on the line a merged quote now ends on, where the "already stamped"
        # check below would keep the stale id and the daily link would dangle.
        pruned = 0
        if prune:
            for i, line in enumerate(lines):
                m = _OWN_MARKER_RE.search(line)
                if m and m.group(1) not in valid_ids:
                    lines[i] = line[:m.start()]
                    pruned += 1
        tot_pruned += pruned
        assigned, unplaced = place(lines, qs)

        new_lines = list(lines)
        changed = pruned
        for i, qid in list(assigned.items()):
            m = _OWN_MARKER_RE.search(new_lines[i])
            if m and m.group(1) == qid:
                tot_existing += 1
                continue                      # idempotent: already stamped
            if _BLOCKID_RE.search(new_lines[i]):
                # Another quote's marker (or one of Sean's own) holds this line.
                problems.append(f"{fname}: line {i+1} already marked — {q_text(qs, qid)!r}")
                del assigned[i]
                unplaced.append({"id": qid, "text": q_text(qs, qid)})
                continue
            new_lines[i] = new_lines[i].rstrip() + f" ^{qid}"
            prev = _OWN_MARKER_RE.search(new_lines[i - 1]) if i else None
            if prev and prev.group(1) == qid:      # moved down to the attribution
                new_lines[i - 1] = new_lines[i - 1][:prev.start()]
            changed += 1

        copies = {q["id"] for q in qs if q.get("_copy")}
        note = _note_path(coll, fname)
        ends = block_ends(new_lines)
        for _i, _qid in assigned.items():
            if _qid in copies:                # link target stays the first copy
                continue
            # Link to the one id Obsidian honours in this block: the quote's own
            # or, inside a table or run-on list, the last one in that block (it
            # highlights the whole block, so the quote is on screen).
            m = _OWN_MARKER_RE.search(new_lines[ends[_i]])
            placed_map[_qid] = f"{note}#^{m.group(1)}" if m else note
        for q in unplaced:                    # no id: at least open the page
            if q["id"] not in copies:
                placed_map.setdefault(q["id"], note)
        tot_placed += len(assigned)
        tot_unplaced += len(unplaced)
        status = f"{len(assigned)}/{len(qs)} placed"
        if unplaced:
            status += f", {len(unplaced)} UNPLACED"
        if pruned:
            status += f"  (-{pruned} stale)"
        added = changed - pruned
        print(f"  {fname:<34} {status}{'  (+%d markers)' % added if added else ''}")
        for q in unplaced[:2]:
            problems.append(f"{fname}: unplaced — {q['text'][:70]!r}")

        if changed and args.apply:
            BACKUP.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, BACKUP / fname)
            path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            files_changed += 1

    # Record the link target for each quote. A quote without a working id gets
    # a plain link to its page rather than a dead `#^id` anchor.
    if args.apply and not args.file:
        MAP_PATH.write_text(json.dumps(placed_map, ensure_ascii=False, indent=1),
                            encoding="utf-8")
        print(f"wrote {MAP_PATH.name} ({len(placed_map)} entries)")

    total = tot_placed + tot_unplaced
    pct = (tot_placed / total * 100) if total else 0
    print(f"\nplaced {tot_placed}/{total} ({pct:.1f}%)"
          f" · already stamped {tot_existing} · unplaced {tot_unplaced}"
          f" · stale markers removed {tot_pruned}")
    if problems:
        print("\nproblems (first 12):")
        for p in problems[:12]:
            print(f"  - {p}")
    if args.apply:
        print(f"\nwrote {files_changed} file(s). Backup: {BACKUP}")
        print("Now re-run: python3 quotes_index.py   (verify the corpus is unchanged)")
    else:
        print("\n[DRY RUN] nothing written. Re-run with --apply.")


if __name__ == "__main__":
    main()
