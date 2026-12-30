"""Tidy a raw ## Sententiae Antiquae paste into the journal's display layout.

WHY THIS EXISTS
---------------
Sean pastes each day's passage from a PDF, so it arrives as three loose runs of
hard-wrapped lines — citation, translation, original — with no markup:

    Seneca, *De Vita Beata* 18.1
    “For all these people were talking not about how they were living
    themselves but about how they should live.”
    omnes enim isti dicebant non quemadmodum ipsi viverent, sed
    quemadmodum esset ipsis vivendum

The OneNote-era entries (Oct 2025 – Apr 2026) were imported in a cleaner
layout, and that is what `## On This Day` shows when a day laps:

    **Seneca, *De Vita Beata* 18.1**

    > “For all these people were talking ... about how they should live.”

    *omnes enim isti dicebant ... quemadmodum esset ipsis vivendum*

--parse runs every new entry through `format_sententiae` before it is written
to _journal/, so next year's On This Day shows this year's passage the same way.

LOAD-BEARING: this never drops or rewrites Sean's words. It only joins wrapped
lines and adds markup, and anything it can't confidently identify (no
translation in quotes, an entry already formatted, a comment after the
passage) is passed through verbatim. A wrong guess costs a little formatting;
a lost line would be a hole in a permanent record.
"""

from __future__ import annotations

import re

_OPEN_QUOTE  = re.compile(r"^[“\"‘]")
# A translation's last line ends in a closing DOUBLE quote, perhaps followed by
# punctuation that sat outside it (“… ‘themselves’”.). Not ’: a translation that
# quotes speech can end a line on a single quote mid-passage (Phaedrus 4.23).
_CLOSE_QUOTE = re.compile(r"[”\"][.,;:!?]*$")
_GREEK       = re.compile(r"[Ͱ-Ͽἀ-῿]")


def _is_greek(line: str) -> bool:
    letters = [c for c in line if c.isalpha()]
    return bool(letters) and sum(bool(_GREEK.match(c)) for c in letters) > len(letters) / 2


# Everyday words that are not also common Latin words ("in", "a", "me", "at",
# "is", "his", "an" and "dies" are, so they must not be listed here).
_ENGLISH = set("""the and of to that this it was were are be been have has had not with
for from by as you your my i we our they their he she him her what when which who how
why if but so because about would could should will can just only more than then there
these those don't it's i'm""".split())


def _is_english(lines: list[str]) -> bool:
    """True for Sean's own comment, which must not be italicised as the original.

    Since 2027 this section holds notes on modern books, where the lines after a
    quoted passage are his remarks. Everyday words make up a large share of any
    English sentence and almost none of a Latin one; a single stray match isn't
    enough, so a short Latin line is safe.
    """
    words = re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?",
                       " ".join(lines).lower().replace("’", "'"))
    hits = sum(w in _ENGLISH for w in words)
    return hits >= 1 and hits / len(words) >= 0.15


def _join(lines: list[str]) -> str:
    return " ".join(l.strip() for l in lines if l.strip())


def _bold(text: str) -> str:
    # A citation the size of the whole bolded line already (**…**) stays as is.
    return text if text.startswith("**") and text.endswith("**") else f"**{text}**"


def _italic(text: str) -> str:
    return text if re.fullmatch(r"\*[^*].*\*|_.*_", text) else f"*{text}*"


def _format_entry(lines: list[str]) -> tuple[str, list[str]] | None:
    """Format one passage from the top of `lines` (blank lines removed).

    Returns (formatted text, the lines left over), or None if the lines don't
    look like citation + quoted translation + original.
    """
    # Translation starts at the first line opening with a quote mark; the
    # citation is everything above it (long titles wrap onto a second line).
    start = next((i for i, l in enumerate(lines[:4]) if i and _OPEN_QUOTE.match(l)), None)
    if start is None:
        # Some pastes lose the opening quote but keep the closing one:
        # one citation line, then a translation that ends in ”.
        if len(lines) >= 3 and any(_CLOSE_QUOTE.search(l) for l in lines[1:4]):
            start = 1
        else:
            return None
    end = next((i for i in range(start, len(lines)) if _CLOSE_QUOTE.search(lines[i])), None)
    if end is None:
        # …and some lose the closing quote: then a Greek original marks where
        # the translation stopped. A Latin original can't be told apart from
        # English this way, so that case is left alone.
        greek = next((i for i in range(start + 1, len(lines)) if _is_greek(lines[i])), None)
        if greek is None:
            return None
        end = greek - 1
    rest = lines[end + 1:]
    if not rest:
        return None
    original = []
    for l in rest:
        # Hashtags and "Cp.:" asides are Sean's notes, not the original text.
        if l.lstrip().startswith(("#", "Cp.")):
            break
        original.append(l)
    if not original:
        return None
    if _is_english(original):
        # No original, just a comment: lay out the passage, leave the comment be.
        text = (f"{_bold(_join(lines[:start]))}\n\n"
                f"> {_join(lines[start:end + 1])}")
        return text, rest
    leftover = rest[len(original):]
    text = (f"{_bold(_join(lines[:start]))}\n\n"
            f"> {_join(lines[start:end + 1])}\n\n"
            f"{_italic(_join(original))}")
    return text, leftover


def _is_formatted(para: str) -> bool:
    """Already in the display layout: a re-parse, or a Meditations entry that
    meditations_greek laid out just before this ran. Judged per paragraph, so
    one finished entry doesn't stop the day's other passages being formatted."""
    p = para.strip()
    return p.startswith(("**", ">")) or bool(re.fullmatch(r"\*[^*\n].*\*", p))


def _is_whole_entry(para: str) -> bool:
    lines = [l for l in para.splitlines() if l.strip()]
    return not _OPEN_QUOTE.match(lines[0]) and _format_entry(lines) is not None


def format_sententiae(body: str) -> str:
    """Return `body` in the display layout, or unchanged if it doesn't fit."""
    body = body.strip()
    if not body:
        return body
    # Blank-line-separated paragraphs. A day can hold two passages (a second
    # citation after a blank line), and a translation can itself contain blank
    # lines, so paragraphs are consumed greedily: each passage takes as many as
    # it needs, and whatever no passage claims is kept verbatim.
    paras = [p for p in re.split(r"\n\s*\n", body) if p.strip()]
    out: list[str] = []
    i = 0
    while i < len(paras):
        done = None
        if _is_formatted(paras[i]):
            out.append(paras[i].strip()); i += 1
            continue
        # Try the shortest run of paragraphs that forms a whole passage.
        for j in range(i + 1, min(i + 4, len(paras)) + 1):
            # Don't reach into a neighbour that stands on its own, or a comment
            # paragraph would be swallowed into the next passage's citation.
            if j > i + 1 and (_is_formatted(paras[j - 1]) or _is_whole_entry(paras[j - 1])):
                break
            lines = [l for p in paras[i:j] for l in p.splitlines() if l.strip()]
            res = _format_entry(lines)
            if res and not res[1]:
                done = (res[0], j)
                break
            if res and res[1] and j == i + 1:
                # Passage plus trailing notes in the same paragraph.
                done = (res[0] + "\n\n" + "\n".join(res[1]), j)
                break
        if done:
            out.append(done[0]); i = done[1]
        else:
            out.append(paras[i].strip()); i += 1
    return "\n\n".join(out)
