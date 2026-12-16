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
# id -> vault-relative note path, for quotes_daily.py to link against.
MAP_PATH = HERE / "quotes_blockids.json"
LIFETIME_DIR = VAULT / "_sources" / "Τά εἰς ἑαυτόν" / "Quotes"
ARCHIVE_DIR = VAULT / "archive" / "Quotes"
BACKUP = Path.home() / "scripts" / f"quotes-blockid-backup-{date.today().isoformat()}"

_NUM_RE = re.compile(r"^\s*\d+[.)]\s+")          # same convention as quotes_index
_BLOCKID_RE = re.compile(r"\s\^[A-Za-z0-9-]+\s*$")
_BULLET_RE = re.compile(r"^[-*+•]\s+")
# The markers this script writes: a quote id, 12 hex digits. Anything else
# (a block id Sean made himself) is never touched.
_OWN_MARKER_RE = re.compile(r"[ \t]+\^([0-9a-f]{12})[ \t]*$")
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
    s = _BLOCKID_RE.sub("", s)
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


def place(lines: list[str], quotes: list[dict]) -> tuple[dict[int, str], list[dict]]:
    """Map file-line-index -> quote id, plus the quotes that couldn't be placed.

    Quotes appear in the index in document order, so we scan forward and never
    reuse a line. That ordering is also what disambiguates a quote whose closing
    line is repeated elsewhere in the page.
    """
    assigned: dict[int, str] = {}
    unplaced: list[dict] = []
    keys = [_key(l) for l in lines]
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
            unplaced.append(q)
            continue
        # The quote text may end on the line BEFORE its attribution ("“…”" then
        # "   —Vladimir Nabokov"). Obsidian only honours a ^id at the END of a
        # paragraph, so a marker on the quote line would be dead; it belongs on
        # the attribution line that closes the block. Skipped when the hit line
        # already carries a marker, so earlier placements are never moved (which
        # would leave the same id twice in one page).
        nxt = hit + 1
        if (nxt < len(lines) and nxt not in assigned
                and not _BLOCKID_RE.search(lines[hit])
                and lines[nxt][:1] in (" ", "\t")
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
            changed += 1

        copies = {q["id"] for q in qs if q.get("_copy")}
        for _i, _qid in assigned.items():
            if _qid not in copies:            # link target stays the first copy
                placed_map[_qid] = _note_path(coll, fname)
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

    # Record what was ACTUALLY stamped, so quotes_daily.py only emits a block
    # link for quotes that really carry a marker — an unplaced quote gets a
    # plain file link rather than a dead `#^id` anchor.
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
