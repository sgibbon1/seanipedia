"""daily_decks.py — the day's word and the day's rhetorical device.

Two small decks live in decks/ as plain text, one entry per line:
  decks/words.txt     → the "*Word of the day*" block in ## Quotes & Words
  decks/rhetoric.txt  → the ## Rhetoric — <device> section

They are LOCAL files rather than a daily web or AI lookup so the 5:30am run
can't fail on them, and so definitions can be checked once and corrected by
editing a line.

Dealing works like quotes_daily.py: shuffled, recorded in decks_ledger.json,
and idempotent per day (a re-run returns the same entry, never a fresh one).
The two decks end differently, on purpose:
  - words are each served ONCE. A word already in _words.md is skipped, since
    the point is a NEW word. When few are left the note says so.
  - rhetoric RESHUFFLES when it runs out: practising a device again is useful.

Usage:
    python3 daily_decks.py            # what is left in each deck
"""
from __future__ import annotations

import json
import random
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).parent
WORDS_DECK = HERE / "decks" / "words.txt"
RHETORIC_DECK = HERE / "decks" / "rhetoric.txt"
LEDGER_PATH = HERE / "decks_ledger.json"

WORD_LABEL = "*Word of the day*"   # daily.py also stops filing quotes at this line
RHETORIC_HEADING = "Rhetoric"
LOW_WATER = 21                     # start warning when this many words remain

_FIELDS = {
    WORDS_DECK: ("word", "definition", "origin"),
    RHETORIC_DECK: ("term", "page", "definition", "example", "source", "exercise"),
}


def load_deck(path: Path) -> list[dict]:
    fields = _FIELDS[path]
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(" | ")]
        if len(parts) != len(fields):
            # One bad hand-edit shouldn't cost the whole section.
            print(f"  ({path.name} line {n}: expected {len(fields)} fields, skipped)")
            continue
        out.append(dict(zip(fields, parts)))
    return out


def load_ledger() -> dict:
    if not LEDGER_PATH.exists():
        return {}
    return json.loads(LEDGER_PATH.read_text(encoding="utf-8"))


def _deal(name: str, deck: list[dict], key: str, day: str, *,
          skip=lambda e: False, reshuffle: bool) -> tuple[dict | None, int]:
    """(today's entry, how many unseen remain after it). Records the deal."""
    ledger = load_ledger()
    st = ledger.setdefault(name, {"shown": [], "last_date": None, "last": None})
    by_key = {e[key]: e for e in deck}
    unseen = [e for e in deck if e[key] not in set(st["shown"]) and not skip(e)]
    if st["last_date"] == day and st["last"] in by_key:
        return by_key[st["last"]], len(unseen)
    if not unseen and reshuffle and deck:
        st["shown"] = []
        # Don't open the new cycle with yesterday's device.
        unseen = [e for e in deck if e[key] != st["last"]] or deck
    if not unseen:
        return None, 0
    entry = random.Random(f"{name}-{day}").choice(unseen)
    st["shown"].append(entry[key])
    st["last_date"], st["last"] = day, entry[key]
    LEDGER_PATH.write_text(json.dumps(ledger, ensure_ascii=False, indent=1),
                           encoding="utf-8")
    return entry, len(unseen) - 1


def word_block(day: str, known) -> str:
    """Markdown for the day's word. `known(word)` → already in _words.md?"""
    entry, left = _deal("words", load_deck(WORDS_DECK), "word", day,
                        skip=lambda e: known(e["word"]), reshuffle=False)
    if entry is None:
        return f"{WORD_LABEL}\n\n(The word deck is used up. Ask Claude for more.)"
    url = "https://en.wiktionary.org/wiki/" + quote(entry["word"].replace(" ", "_"))
    text = (f"{WORD_LABEL}\n\n[**{entry['word']}**]({url}): {entry['definition']} "
            f"({entry['origin']})")
    if left <= LOW_WATER:
        text += f"\n\n({left} new words left in the deck.)"
    return text


def _render_rhetoric(e: dict) -> str:
    url = "https://en.wikipedia.org/wiki/" + quote(e["page"].replace(" ", "_"), safe="()_,")
    example = "\n".join(f"> {l}" for l in e["example"].split(" / "))
    return (f"{e['definition']} [More]({url})\n\n"
            f"{example}\n> — {e['source']}\n\n"
            f"*Try it:* {e['exercise']}")


def rhetoric_section(day: str) -> tuple[str, str]:
    """(heading text, served body) for the day's device."""
    entry, _ = _deal("rhetoric", load_deck(RHETORIC_DECK), "term", day, reshuffle=True)
    if entry is None:
        return RHETORIC_HEADING, ""
    return f"{RHETORIC_HEADING} — {entry['term']}", _render_rhetoric(entry)


def own_writing(heading: str, body: str) -> str:
    """What Sean wrote in a Rhetoric section, with the served lines removed.

    Decides whether there is anything to file. Matching whole served lines
    (rather than a divider) means his writing counts wherever he puts it, and
    an untouched section leaves nothing. If the deck entry was edited since,
    the old served text counts as his: the harmless direction to be wrong in.
    """
    term = heading.split("—", 1)[1].strip() if "—" in heading else ""
    entry = next((e for e in load_deck(RHETORIC_DECK) if e["term"] == term), None)
    served = set(_render_rhetoric(entry).splitlines()) if entry else set()
    keep = [l for l in body.splitlines()
            if l.strip() and l.strip() != "---" and l.rstrip() not in served]
    return "\n".join(keep).strip()


if __name__ == "__main__":
    led = load_ledger()
    for name, path in (("words", WORDS_DECK), ("rhetoric", RHETORIC_DECK)):
        st = led.get(name, {})
        print(f"{name}: {len(st.get('shown', []))} of {len(load_deck(path))} shown; "
              f"last: {st.get('last')} ({st.get('last_date')})")
