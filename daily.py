"""
daily.py — Daily note generation and end-of-day parsing.

Usage:
  python3 daily.py --generate   # 6am: create today's Obsidian daily note
  python3 daily.py --parse      # 10pm: route today's content into _outbox/

Sections in the daily note (in order):
  ## A Calendar of Wisdom  ─┐  (Meditations quotes here or under Sententiae: + Greek)
  ## Al-Anon                ├─ → _journal/MM-DD.md
  ## Sententiae Antiquae    │
  ## Words                 ─┘  (+ new words → _words.md)
  ## Quotes & Words            → _outbox/Quotes/YYYYMMDD.md (only what's above
                                  the served quotes and word of the day)
  ## Daily Study — [topic]     → _outbox/Daily Study/YYYYMMDD.md
  ## Rhetoric — [device]       → _outbox/Rhetoric/YYYYMMDD.md (if written in)
  ## Notes                     → _outbox/Notes/YYYYMMDD.md
  ## Reflections               → _outbox/Reflections/YYYYMMDD.md (verbatim)
  ## Therapy                   → _outbox/Therapy/YYYYMMDD.md
  ## Daily Intelligence Brief  → archive/Daily Intelligence Brief/YYYYMMDD.md
                                  (saved permanently, but NOT _outbox — never
                                  feeds the wiki or weekly reports)

Empty sections are skipped. _outbox pages use YYYYMMDD filenames;
_journal pages use MM-DD.md filenames.
"""

import argparse
import fcntl
import os
import re
import sqlite3
import subprocess
import time
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

# The year-stacked _journal/MM-DD.md format lives in its own module so the
# nightly parse and the one-time migration can't drift apart.
import daily_decks
import journal_years
import sententiae_format
import meditations_greek

# Secrets: LOCAL disk first (~/.config/seanipedia/.env), Drive copy as fallback.
# Reading .env off the Google Drive mount is what killed the 2026-08-12 scheduled
# run — Drive returns EDEADLK when the placeholder isn't hydrated, and this read
# happens at import, before any retry logic. resilient_run.sh keeps the local
# copy in sync whenever Drive is healthy. See daily_brief/daily_brief.py.
_LOCAL_ENV = Path.home() / ".config" / "seanipedia" / ".env"
# A VAULT_PATH already in the environment WINS over the .env, so a run can be
# pointed at a throwaway copy of the vault for testing. It used to lose to
# override=True, which meant a "sandbox" run silently parsed the real vault —
# consuming the real Today.md. Everything else still overrides, because stale
# exports of API keys and paths are what override=True exists to defeat.
_ENV_VAULT_PATH = os.environ.get("VAULT_PATH")
load_dotenv(dotenv_path=_LOCAL_ENV if _LOCAL_ENV.exists() else Path(__file__).parent / ".env",
            override=True)
if _ENV_VAULT_PATH:
    os.environ["VAULT_PATH"] = _ENV_VAULT_PATH

VAULT_PATH        = Path(os.environ.get("VAULT_PATH", "./vault"))
NATSEC_DB_PATH    = os.environ.get("NATSEC_DB_PATH", "")
OUTBOX_DIR        = VAULT_PATH / "_outbox"
JOURNAL_DIR       = VAULT_PATH / "_journal"
STUDY_DIR         = OUTBOX_DIR / "Daily Study"
THERAPY_DIR       = OUTBOX_DIR / "Therapy"
QUOTES_DIR        = OUTBOX_DIR / "Quotes"
NOTES_DIR         = OUTBOX_DIR / "Notes"
RHETORIC_DIR      = OUTBOX_DIR / "Rhetoric"
REFLECTIONS_DIR   = OUTBOX_DIR / "Reflections"
WORDS_FILE        = VAULT_PATH / "_words.md"
ARCHIVE_DIR       = VAULT_PATH / "archive"
BRIEF_ARCHIVE_DIR = ARCHIVE_DIR / "Daily Intelligence Brief"
WEEKLY_REPORTS_DIR = VAULT_PATH / "_weekly reports"
INBOX_DIR         = VAULT_PATH / "_inbox"
# Set STUDY_CALENDAR in .env to the macOS Calendar name to check for
# Study/Output/Career events (see README).
CALENDAR_NAME    = os.environ.get("STUDY_CALENDAR", "")

SCRIPT_DIR = Path(__file__).parent


# ── Calendar helpers ───────────────────────────────────────────────────────

def get_study_topic(for_date: date) -> tuple[str, str]:
    """
    Query Mac Calendar via AppleScript for a Study/Output/Career event today.
    Returns (short_title, description). Falls back to empty strings if not found
    (including when CALENDAR_NAME/STUDY_CALENDAR isn't set — see README).
    """
    if not CALENDAR_NAME:
        return "", ""
    # AppleScript string literal — CALENDAR_NAME comes from our own .env, not
    # untrusted input, but escape embedded quotes defensively anyway.
    calendar_name_escaped = CALENDAR_NAME.replace('"', '\\"')
    script = f"""
    tell application "Calendar"
        set theDate to date "{for_date.strftime('%A, %B %d, %Y')}"
        set dayStart to theDate - (time of theDate)
        set dayEnd to dayStart + (86400)
        set output to ""
        repeat with cal in calendars
            if name of cal is "{calendar_name_escaped}" then
                set evts to every event of cal whose start date >= dayStart and start date <= dayEnd
                repeat with evt in evts
                    set t to summary of evt
                    set tStr to t as string
                    if tStr contains "Study:" or tStr contains "Output:" or tStr contains "Career:" or tStr contains "Writing:" then
                        set d to description of evt
                        if d is missing value then set d to ""
                        set output to tStr & "|||" & (d as string)
                        exit repeat
                    end if
                end repeat
            end if
            if output is not "" then exit repeat
        end repeat
        return output
    end tell
    """
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=60
        )
        raw = result.stdout.strip()
        if "|||" in raw:
            title, desc = raw.split("|||", 1)
            return title.strip(), desc.strip()
        elif raw:
            return raw.strip(), ""
    except Exception:
        pass
    return "", ""


# ── Generate ───────────────────────────────────────────────────────────────

def _inject_todays_jobs(out_path: Path, today: date) -> None:
    """Pull today's jobs from the natsec DB and append a ## Today's Jobs section."""
    if not NATSEC_DB_PATH:
        return
    db_path = Path(NATSEC_DB_PATH)
    if not db_path.exists():
        return

    today_prefix = today.isoformat()  # "2026-05-28"
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT company, title, location, url, fit_score "
            "FROM jobs WHERE first_seen_utc LIKE ? "
            "ORDER BY COALESCE(fit_score, 0) DESC",
            (f"{today_prefix}%",),
        ).fetchall()
        conn.close()
    except Exception as exc:
        print(f"  Jobs DB error: {exc}")
        return

    if not rows:
        return

    # Group by company, sorted alphabetically
    grouped: dict[str, list] = {}
    for r in rows:
        grouped.setdefault(r["company"], []).append(r)

    lines: list[str] = []
    for company in sorted(grouped):
        lines.append(f"### {company}")
        for r in sorted(grouped[company], key=lambda x: x["title"].lower()):
            loc = r["location"] or "Unknown"
            score = r["fit_score"]
            score_str = f" · fit {score}" if score is not None else ""
            lines.append(f"- **{r['title']}** ({loc}){score_str}")
            lines.append(f"  {r['url']}")
        lines.append("")

    section_body = "\n".join(lines).strip()
    new_section = f"\n\n---\n## Today's Jobs\n\n{section_body}\n"

    text = out_path.read_text(encoding="utf-8")
    text = re.sub(r"\n\n---\n## Today's Jobs\n.*?(?=\n## |\Z)", "", text, flags=re.DOTALL)
    # Strip trailing --- so it doesn't double up
    text = re.sub(r"\n---\s*$", "", text.rstrip())
    out_path.write_text(text + new_section + "\n", encoding="utf-8")
    print(f"  Jobs: {len(rows)} job(s) injected from natsec DB.")


def _apply_carryover(out_path: Path, inbox_dir: Path) -> None:
    """If brief_carryover.md exists, inject its unread items into Today.md and delete it.

    `parse()`'s own carryover step (see "Brief carryover" below) already does the
    hard work: it splits yesterday's brief into blocks, keeps only the unchecked
    ones, and re-attaches each block's `###`/`####` heading (which sits ABOVE its
    checkbox in the source) to the right block. So brief_carryover.md arrives here
    already clean — unchecked-only, headings correctly attached.
    This function used to re-parse that file itself, splitting on `- [ ]`/`- [x]`
    lines and treating any 2-space-indented following line as part of the same
    item. That indentation rule matched the OLD per-email brief format
    (`_format_email_block` in daily_brief.py), which indents every summary line.
    The current trend-synthesis format (daily_brief_v2.py) writes flush-left prose
    with no indentation, so the old logic hit the first unindented prose line,
    decided the item had ended there, and dumped the rest — including the next
    block's heading — into a generic "other" bucket. That's how a topic's
    `### Topic` / `#### Overview` heading ended up detached from its own checkbox
    and prose. Since parse() already guarantees unchecked-only + correct headings,
    there's nothing left to re-parse — just pass the file through.
    """
    carryover_path = inbox_dir / "brief_carryover.md"
    if not carryover_path.exists():
        return

    raw = carryover_path.read_text(encoding="utf-8")

    date_m = re.search(r"<!-- carryover_date: (.+?) -->", raw)
    date_label = date_m.group(1) if date_m else "previous day"
    body = re.sub(r"<!--.*?-->\n?", "", raw).strip()

    carryover_path.unlink()

    if not body:
        print("  Brief carryover: all items read — nothing to inject.")
        return

    # Count REVIEWED boxes — each subsection also has a Flag box, so counting
    # every "- [ ]" reported twice the real number ("76 unread" for 38).
    n_unread = len(re.findall(r"^- \[ \] Reviewed\b", body, re.MULTILINE))
    section = f"\n---\n\n## Daily Intelligence Brief\n\n*{n_unread} unread from {date_label}*\n\n{body}\n"

    text = out_path.read_text(encoding="utf-8")
    out_path.write_text(text.rstrip() + "\n" + section, encoding="utf-8")
    print(f"  Brief carryover: {n_unread} unread item(s) injected from {date_label}.")


def refresh_study(today: date):
    """Re-populate the ## Daily Study heading in an existing note from calendar."""
    out_path = INBOX_DIR / "Today.md"
    if not out_path.exists():
        stem = today.strftime("%m-%d")
        out_path = INBOX_DIR / f"{stem}.md"
    if not out_path.exists():
        print(f"No note found for {today}. Run --generate first.")
        return

    study_title, study_desc = get_study_topic(today)
    if not study_title:
        print("No Study/Output/Career event found in calendar for today.")
        return

    clean_title = re.sub(r'^(Study|Output|Career|Writing):\s*', '', study_title)
    new_heading = f"## Daily Study — {clean_title}"
    # Mirror generate(): a populated study day gets the completion checkbox that
    # weekly_report.py reads, with study_desc (if any) following it.
    checkbox = "- [ ] Completed"
    study_context = f"{checkbox}\n{study_desc}\n" if study_desc else f"{checkbox}\n"

    text = out_path.read_text(encoding="utf-8")

    # Replace bare "## Daily Study" heading (no topic suffix) with the populated one
    if re.search(r'^## Daily Study\s*$', text, re.MULTILINE):
        text = re.sub(r'^## Daily Study\s*$', new_heading, text, count=1, flags=re.MULTILINE)
        # Insert the checkbox + study_context after the now-populated heading
        text = text.replace(new_heading, new_heading + "\n" + study_context, 1)
        out_path.write_text(text, encoding="utf-8")
        print(f"Refreshed study heading: {clean_title}")
    else:
        print("Study heading already populated — nothing to do.")


def _on_this_day(note_date: date) -> str:
    """Prior years' journal entries for this calendar day, newest year first.

    The perennial journal is keyed by calendar day (see journal_years.py), so
    once the practice laps, _journal/MM-DD.md already holds what Sean wrote on
    this day in earlier years — against the same Calendar of Wisdom reading.
    Prepending it to the daily note puts last year's response in front of him
    before he writes this year's.

    Read-only: this is a COPY of text that lives in _journal/, and the section
    heading is deliberately not one of SECTION_MAP's four, so `--parse` ignores
    it rather than routing it back into the journal and duplicating it a year
    at a time. The journal's sections sit at ###, so they nest at #### under
    their year here.
    """
    path = JOURNAL_DIR / note_date.strftime("%m-%d.md")
    if not path.exists():
        return ""
    try:
        blocks = journal_years.parse_year_blocks(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"  (on this day: skipped — {exc})")
        return ""
    prior = {y: b for y, b in blocks.items() if y < note_date.year and b.strip()}
    if not prior:
        return ""
    parts = ["## On This Day", ""]
    for year in sorted(prior, reverse=True):
        body = re.sub(r"^### ", "#### ", prior[year], flags=re.MULTILINE)
        parts += [f"### {year}", "", body, ""]
    years = ", ".join(str(y) for y in sorted(prior, reverse=True))
    print(f"  On This Day: {note_date:%B %-d} from {years}")
    return "\n".join(parts) + "\n---\n"


def generate(today: date):
    out_path = INBOX_DIR / "Today.md"

    if out_path.exists():
        raw = out_path.read_text(encoding="utf-8")
        stale_date = _get_note_date(raw, today - timedelta(days=1))
        # Today's note already exists: a re-run, or a backup trigger after the
        # first one succeeded. Regenerating would wipe whatever has been
        # written in it AND deal three fresh quotes from the ledger, burning
        # this morning's — so do nothing.
        if stale_date == today:
            print(f"Today.md for {today} already exists — nothing to generate.")
            return
        # Parse leftover note before creating today's (handles missed 3am run)
        print(f"Existing Today.md found (dated {stale_date}) — parsing before generating.")
        parse(stale_date)
        if out_path.exists():
            # parse() declined or failed — never overwrite an unparsed note.
            print("  ⚠ leftover note was not parsed — leaving it in place, not generating.")
            return

    INBOX_DIR.mkdir(parents=True, exist_ok=True)

    month_day    = today.strftime("%B %-d")
    date_display = today.strftime("%B %-d, %Y")
    sort_date    = today.strftime("%m-%d")

    month_slug = today.strftime("%B").lower()
    day_num    = today.day
    # TOC structure on the anarchist library page (verified against multiple anchors):
    #   toc1-3: front matter
    #   January:   header at toc4, days toc5-35
    #   February:  NO header,      days toc36-64  (always includes Feb 29)
    #   March-Nov: header then days
    #   December:  NO header,      days toc349-379
    _TOC_SECTIONS = [
        # (has_header, days_in_month)  — February always 29; non-leap years skip Feb 29 naturally
        (True,  31),  # January
        (False, 29),  # February
        (True,  31),  # March
        (True,  30),  # April
        (True,  31),  # May
        (True,  30),  # June
        (True,  31),  # July
        (True,  31),  # August
        (True,  30),  # September
        (True,  31),  # October
        (True,  30),  # November
        (False, 31),  # December
    ]
    toc_n = 3  # front matter
    for _m, (has_hdr, _days) in enumerate(_TOC_SECTIONS, start=1):
        if _m == today.month:
            if has_hdr:
                toc_n += 1
            toc_n += today.day
            break
        toc_n += (1 if has_hdr else 0) + _days

    # Off-by-one correction for a defect in the anarchist-library edition:
    # it is MISSING its "June 6" entry — the body jumps straight from "June 5"
    # (toc165) to "June 7" (toc166), so June has only 29 day-anchors, not 30.
    # That pushes every anchor from June 6 onward one too high. The shift would
    # normally run to year-end, but the _TOC_SECTIONS table above models December
    # as having no header (it actually does), and that single undercount happens
    # to cancel the June overcount from Dec 1 on. Net result: only Jun 6–Nov 30
    # resolve one day ahead, so we subtract one across exactly that window.
    # June 6 has no anchor at all in this edition, so it falls back to the nearest
    # prior day (June 5). Verified against the live page's body headings (2026-06);
    # remove this block if the site ever restores the missing June 6 entry.
    if (6, 6) <= (today.month, today.day) <= (11, 30):
        toc_n -= 1

    tolstoy_url = (
        f"https://theanarchistlibrary.org/library/leo-tolstoy-a-calendar-of-wisdom"
        f"#toc{toc_n}"
    )
    alanon_url = (
        f"https://dailyponderables.com/{month_slug}-{day_num}"
        f"-courage-to-change-{today.year}/"
    )
    # Reading aid only: --parse strips this line (see _strip_reading_links), so
    # the link never reaches the journal.
    one_day_url = (
        f"https://dailyponderables.com/{month_slug}-{day_num}"
        f"-one-day-at-a-time-in-al-anon-{today.year}/"
    )

    # Resurfaced quotes from the lifetime collection (quotes_index.json, dealt by
    # quotes_daily as a shuffled deck so every saved quote comes back around).
    # These are for REREADING and are NOT re-archived. The split is POSITIONAL:
    # everything ABOVE the "*From the archive*" divider is Sean's own capture and
    # gets routed out by --parse; everything from the divider down is resurfaced
    # and is left alone. Without that split, injected quotes would be re-archived,
    # re-indexed, and resurface in a feedback loop that also corrupts the
    # daily-capture record.
    quotes_block = "\n\n"
    try:
        import quotes_daily
        picked, ledger = quotes_daily.pick(
            quotes_daily.load_index(), quotes_daily.load_ledger(),
            quotes_daily.DEFAULT_COUNT)
        if picked:
            quotes_daily.save_ledger(ledger)
            quotes_block = ("\n*From the archive*\n\n"
                            + quotes_daily.render(picked) + "\n\n")
    except SystemExit:
        pass          # index not built yet — leave the section empty
    except Exception as exc:
        print(f"  (quotes: skipped — {exc})")

    # The day's new word sits below the quotes, in the served half, so --parse
    # never files it. Copying it up to ## Words is what adds it to _words.md.
    try:
        quotes_block = (quotes_block.rstrip() + "\n\n"
                        + daily_decks.word_block(today.isoformat(), _known_word())
                        + "\n\n")
    except Exception as exc:
        print(f"  (word of the day: skipped — {exc})")

    rhetoric_heading, rhetoric_body = daily_decks.RHETORIC_HEADING, ""
    try:
        rhetoric_heading, rhetoric_body = daily_decks.rhetoric_section(today.isoformat())
    except Exception as exc:
        print(f"  (rhetoric: skipped — {exc})")

    study_title, study_desc = get_study_topic(today)
    if study_title:
        # Strip the "Study:" / "Output:" / "Career:" prefix from the calendar title
        clean_title = re.sub(r'^(Study|Output|Career|Writing):\s*', '', study_title)
        study_heading = f"## Daily Study — {clean_title}"
        # Completion checkbox: check this off in the daily note once you've actually
        # done the study. weekly_report.py only credits CHECKED days, so leaving it
        # unchecked means the topic was assigned but skipped. Only added when there
        # IS an assigned topic — a bare "## Daily Study" with nothing scheduled gets
        # no box (nothing to complete).
        # With a description, the box hugs the description text; without one, a blank
        # line keeps the section's spacing in line with every other heading.
        checkbox = "- [ ] Completed\n"
        study_context = f"{checkbox}{study_desc}\n" if study_desc else f"{checkbox}\n"
    else:
        study_heading = "## Daily Study"
        study_context = "\n\n"

    # Last year's entry for this same calendar day, prepended so the past
    # reading is in front of him before he writes today's (see _on_this_day).
    on_this_day = _on_this_day(today)

    content = f"""---
date_sort: "{sort_date}"
date_display: "{month_day}"
date_full: "{date_display}"
type: journal
sections: [tolstoy, alanon, sententiae, words, quotes, study, rhetoric, notes, reflections, therapy]
---
# {month_day}
{on_this_day}## [A Calendar of Wisdom]({tolstoy_url})


---
## [Al-Anon]({alanon_url})
[{ONE_DAY_LABEL}]({one_day_url})


---
## Sententiae Antiquae


---
## Words


---
## Quotes & Words
{quotes_block}
---
{study_heading}
{study_context}---
## {rhetoric_heading}
{rhetoric_body}


---
## Notes


---
## Reflections


---
## Therapy

"""

    out_path.write_text(content, encoding="utf-8")
    print(f"Created: Today.md ({date_display})")
    if study_title:
        print(f"  Study topic: {study_title}")
    _apply_carryover(out_path, INBOX_DIR)
    _inject_todays_jobs(out_path, today)


# ── Parse ──────────────────────────────────────────────────────────────────

def _get_note_date(text: str, fallback: date) -> date:
    """Read date_sort (MM-DD) from frontmatter; return fallback if missing."""
    m = re.search(r'^date_sort:\s*"(\d{2}-\d{2})"', text, re.MULTILINE)
    if m:
        mm, dd = m.group(1).split("-")
        try:
            return date(fallback.year, int(mm), int(dd))
        except ValueError:
            pass
    return fallback


# Label of the reading link --generate puts under ## Al-Anon. --parse matches on
# this label to keep the link out of the journal, so changing it here changes
# both ends; notes generated under an older label would keep their link.
ONE_DAY_LABEL = "One Day at a Time"

SECTION_MAP = {
    "A Calendar of Wisdom": "tolstoy",
    "Al-Anon":              "alanon",
    "Sententiae Antiquae":  "sententiae",
    "Words":                "words",
}

def _plain_heading(h: str) -> str:
    """Strip markdown link syntax from a heading: [text](url) → text"""
    m = re.match(r'^\[(.+?)\]\(.+?\)$', h.strip())
    return m.group(1) if m else h


def _strip_reading_links(body: str) -> str:
    """Remove the generated One Day at a Time link from an Al-Anon section.

    The link is a pointer to that day's reading, not part of Sean's reflection,
    and _journal/ is his permanent record. Only the link goes: anything he wrote
    on the same line stays, since dropping it would lose his words.
    """
    link = rf"\[{re.escape(ONE_DAY_LABEL)}\]\(https?://[^)\s]+\)"
    # A line holding only the link goes entirely, so no blank line is left behind.
    body = re.sub(rf"^[ \t]*{link}[ \t]*\n?", "", body, flags=re.MULTILINE)
    return re.sub(rf"[ \t]*{link}", "", body).strip()


def extract_sections(text: str) -> dict[str, str]:
    """Return {heading_text: body} for every ## section in the note body."""
    sections = {}
    pattern = r"^## (.+?)\n(.*?)(?=^## |\Z)"
    for m in re.finditer(pattern, text, re.MULTILINE | re.DOTALL):
        heading = m.group(1).strip()
        body    = m.group(2).strip()
        sections[heading] = body
    return sections


def _has_content(body: str) -> bool:
    """Return True if body has meaningful content beyond bare --- dividers."""
    return bool(re.sub(r"^---\s*$", "", body, flags=re.MULTILINE).strip())


def _write_outbox_page(directory: Path, ymd: str, date_full: str, body: str,
                       topic: str = "") -> Path:
    """Write or append a section's content to a dated _outbox page."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{ymd}.md"
    title = f"{date_full}{' — ' + topic if topic else ''}"
    if path.exists():
        existing = path.read_text(encoding="utf-8")
        # Appending is for a day that legitimately produced two entries (e.g. a
        # second study topic). A VERBATIM repeat means the same note was parsed
        # twice — a backup trigger, or a note regenerated after a parse — so skip
        # it rather than filing the same brief or notes page twice.
        if body.strip() in existing:
            return path
        path.write_text(existing.rstrip() + f"\n\n---\n\n{body.strip()}\n", encoding="utf-8")
    else:
        path.write_text(f"# {title}\n\n{body.strip()}\n", encoding="utf-8")
    return path


def _extract_new_quotes(quotes_text: str) -> str:
    """Return the quotes Sean added himself: everything ABOVE the archive divider.

    POSITION is the signal, not a marker. The section has two halves — whatever
    Sean writes during the day sits at the top, and the quotes quotes_daily
    resurfaces each morning sit below the "*From the archive*" line. Only the top
    half is routed to _outbox/Quotes; re-archiving the injected ones would
    re-index them and feed them back into tomorrow's deck.

    This used to require tagging a quote "(new)", which silently dropped anything
    Sean pasted in without the tag — if he saved it, he meant to keep it. Leftover
    "(new)" markers from that era are stripped so old notes still parse cleanly.
    """
    out: list[str] = []
    for line in quotes_text.splitlines():
        stripped = line.strip()
        # The divider ends Sean's half. Matched loosely (any italic line
        # mentioning "archive") so notes written under the older, wordier
        # divider still split at the right place.
        if stripped.startswith("*") and stripped.endswith("*") and "archive" in stripped.lower():
            break
        # The served word ends it too, on a day when no quotes were dealt.
        if stripped == daily_decks.WORD_LABEL:
            break
        # Belt and braces: a resurfaced quote always carries a backlink into
        # _sources/. If the divider is ever missing or reworded, this still stops
        # us re-archiving the injected block — the failure that would corrupt the
        # lifetime collection.
        if "[[_sources/" in line:
            # The backlink is the LAST line of a resurfaced quote, so its
            # blockquote body is already in `out`. Unwind it, or the fallback
            # would archive the very block it exists to protect.
            while out and (not out[-1].strip() or out[-1].lstrip().startswith(">")):
                out.pop()
            break
        out.append(re.sub(r"\s*\(new\)", "", line, flags=re.IGNORECASE).rstrip())
    return "\n".join(out).strip()

# "Label: text" lines that sit under ## Words but aren't vocabulary: capture
# metadata (it leaked into 04-23) and notes about the entry above them.
_NOT_WORDS = {"author", "date", "topichint", "topic", "tags", "source",
              "note", "notes", "example", "examples", "see", "see also",
              "related", "compare", "etymology", "synonyms", "antonyms",
              "characteristics"}
_WORD_TAG = re.compile(r"\s*\(new\):?\s*", re.IGNORECASE)


def _clean_word_line(line: str) -> str:
    """Drop the '(new)' tag and any bullet or number; keep all other markup."""
    line = _WORD_TAG.sub(" ", line).strip()
    # Require a space after the dot/paren so a real value like "1.5x" survives.
    return re.sub(r"^(?:[-*+]\s+)?(?:\d+[.)]\s+)?", "", line).strip()


def _word_key(line: str):
    """The headword of a 'word: definition' line, for comparison; else None.

    Diacritics are KEPT (NFC only): pula and pulă are different words. The
    length cap keeps a sentence that merely contains a colon from counting.
    """
    if "via _inbox" in line:   # a capture stamp: "*Sean, 2026-04-23 — via _inbox*"
        return None
    # The colon can't be followed by a digit or slash: "Is 36:6", "https://"
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", _clean_word_line(line))
    text = unicodedata.normalize("NFC", re.sub(r"[*_]", "", text)).replace("’", "'")
    m = re.match(r"(.+?)\s*(?::(?![/\d])|\s[–—]\s)", text)
    if not m:
        return None
    # "Palaver (n.)" → "palaver"; "mantis(s)a" has no space, so it stays whole.
    head = re.sub(r"\s+\(.*$", "", m.group(1)).strip(" \"“”.").casefold()
    if (not re.search(r"[^\W\d_]", head) or head[0].isdigit()
            or len(head.split()) > 8 or head in _NOT_WORDS):
        return None
    return head


def _page_word_keys(page_lines: list[str]) -> set[str]:
    # ~70 old entries are a bare "**Belie**" with the definition on later lines,
    # so a page line with no colon is retried as if it had one.
    return {k for k in (_word_key(l) or _word_key(l + ":") for l in page_lines) if k}


def _known_word():
    """A test for "is this word already in _words.md?" (reads the page once)."""
    text = WORDS_FILE.read_text(encoding="utf-8") if WORDS_FILE.exists() else ""
    keys = _page_word_keys([l for l in text.splitlines() if l.strip()])
    return lambda word: _word_key(word + ":") in keys


def _append_new_words(words_text: str, today: date) -> None:
    """Append entries whose headword isn't in _words.md yet, numbered on.

    No label needed. This used to require "(new)", which silently dropped every
    word Sean forgot to tag (12 found on 2026-12-24) — the same trap quotes had.
    The day's served review word also sits in this section; it is skipped
    because its headword is already on the page.

    "(new)" still works, as an override: it files an entry even when the
    headword exists (a second sense) or the line isn't "word: definition".
    Indented lines (numbered senses) travel with the entry above them.
    """
    WORDS_FILE.touch()
    existing = WORDS_FILE.read_text(encoding="utf-8").rstrip()
    page   = [l for l in existing.splitlines() if l.strip()]
    keys   = _page_word_keys(page)
    bodies = {_clean_word_line(l) for l in page}   # catches headless entries

    blocks: list[list[str]] = []
    for line in words_text.splitlines():
        if not line.strip() or line.strip() == "---":
            continue
        if line[0] in " \t" and blocks:
            blocks[-1].append(line)
        else:
            blocks.append([line])

    new_entries = []
    for block in blocks:
        tagged = any("(new)" in l.lower() for l in block)
        first  = _clean_word_line(block[0])
        key    = _word_key(block[0])
        if key is None and len(block) > 1:
            # "belie" on its own line with its senses indented beneath it
            key = _word_key(first + ":")
        if not first or first in bodies:
            continue
        if not tagged and key is None:
            # Never drop silently: the log says what was left out.
            print(f"  Words: not filed (no 'word: definition'): {first[:70]}")
            continue
        if not tagged and key in keys:
            continue
        new_entries.append("\n".join(
            [first] + [_WORD_TAG.sub(" ", l) if "(new)" in l.lower() else l
                       for l in block[1:]]))
        bodies.add(first)
        if key:
            keys.add(key)

    if not new_entries:
        return

    # Find current highest word number
    nums = re.findall(r"^\d+\.", existing, re.MULTILINE)
    next_num = int(nums[-1].rstrip(".")) + 1 if nums else 1

    lines = [existing] if existing else []
    for entry in new_entries:
        lines.append(f"{next_num}. {entry}")
        next_num += 1

    WORDS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  Words: appended {len(new_entries)} new word(s) to _words.md")


def parse(today: date, allow_today: bool = False):
    today_path = INBOX_DIR / "Today.md"
    stem       = today.strftime("%m-%d")
    dated_path = INBOX_DIR / f"{stem}.md"

    if today_path.exists():
        note_path = today_path
    elif dated_path.exists():
        note_path = dated_path
    else:
        print(f"No daily note found for {today} (Today.md or {stem}.md). Nothing to parse.")
        return

    raw = note_path.read_text(encoding="utf-8")

    # Use date from frontmatter so outbox filenames are always correct
    note_date = _get_note_date(raw, today)

    # Parse closes out a FINISHED day. A note dated today was just created by
    # --generate and is still being written in — consuming it deletes the
    # day's workspace. That happened on 2026-10-30: the Mac slept through the
    # 3:00 and 4:30 parse triggers, the 6:00 backup fired in the same minute as
    # generate, and parse's retry two minutes later archived and deleted the
    # freshly generated note. Refusing is a SUCCESS (exit 0), so
    # resilient_run.sh doesn't keep retrying; --allow-today overrides for a
    # deliberate same-day parse.
    if note_date == date.today() and not allow_today:
        print(f"{note_path.name} is dated today ({note_date}) — still in use, "
              f"not parsing. (Use --allow-today to force.)")
        return
    ymd       = note_date.strftime("%Y%m%d")
    date_full = note_date.strftime("%B %-d, %Y")

    fm_match    = re.match(r"^---\n.*?\n---\n", raw, re.DOTALL)
    frontmatter = raw[:fm_match.end()] if fm_match else ""
    body        = raw[fm_match.end():] if fm_match else raw

    sections = extract_sections(body)

    # ── 1. Journal: Calendar of Wisdom, Al-Anon, Sententiae, Words ────────
    journal_sections = {}
    for heading, key in SECTION_MAP.items():
        match = next((v for k, v in sections.items()
                      if _plain_heading(k) == heading or _plain_heading(k).startswith(heading)), None)
        if match is not None:
            journal_sections[key] = _strip_reading_links(match) if key == "alanon" else match
    # A Marcus Aurelius passage gets bold citation, quoted English and the
    # original Greek from Wikisource (verbatim-checked). Any failure saves the
    # section exactly as written — see meditations_greek.py. Runs on Sententiae
    # too since 2027, when that section became Sean's book notes, starting with
    # the Meditations; it goes BEFORE format_sententiae, which would otherwise
    # bold the citation and hide it from this step.
    for key in ("tolstoy", "sententiae"):
        if journal_sections.get(key):
            try:
                journal_sections[key] = meditations_greek.format_calendar(
                    journal_sections[key])
            except Exception as exc:
                print(f"  Meditations: formatting skipped — {exc}")
    # A raw PDF paste → the journal's display layout (bold citation, quoted
    # translation, italic original), so next year's On This Day shows it the
    # way the OneNote-era entries look. See sententiae_format for the rules.
    if journal_sections.get("sententiae"):
        journal_sections["sententiae"] = sententiae_format.format_sententiae(
            journal_sections["sententiae"])

    if any(journal_sections.values()):
        # _journal/MM-DD.md is perennial — keyed by calendar day, because the
        # practice follows A Calendar of Wisdom's fixed day-by-day readings. Once
        # the collection passes a year (it lapped 2026-10-27) the day's file
        # already holds an earlier year's entry, so we SET THIS YEAR'S BLOCK and
        # leave the others alone. The old code wrote the file outright, which
        # would have erased last year's entry a day at a time.
        JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
        journal_path = JOURNAL_DIR / note_date.strftime("%m-%d.md")
        existing = journal_path.read_text(encoding="utf-8") if journal_path.exists() else None
        try:
            journal_text = journal_years.upsert_year_block(
                existing, note_date.year, note_date.strftime("%B %-d"), journal_sections)
        except journal_years.JournalFormatError as exc:
            # Loud failure, no write: an unreadable file keeps its content until
            # a human looks at it. Everything else in the parse still runs.
            print(f"  Journal: SKIPPED {journal_path.name} — {exc}")
        else:
            journal_path.write_text(journal_text, encoding="utf-8")
            years = ", ".join(str(y) for y in
                              sorted(journal_years.parse_year_blocks(journal_text), reverse=True))
            print(f"  Journal: {journal_path.name} (years: {years})")

        words_text = journal_sections.get("words", "")
        if words_text.strip():
            _append_new_words(words_text, note_date)
    else:
        print("  No journal content — skipping.")

    # ── 2. Quotes — archive ONLY newly-captured ones ───────────────────────
    # The ## Quotes & Words section contains BOTH resurfaced quotes (injected each
    # morning from the lifetime archive for rereading) and anything Sean adds
    # that day. Archiving the whole section would re-archive the resurfaced ones,
    # which then get re-indexed and resurface again — a feedback loop that also
    # corrupts the record of what was actually captured when. The split is
    # POSITIONAL: everything above the "*From the archive*" divider is Sean's own
    # and gets routed out; the divider and everything below it stays put. (Neither
    # quotes nor ## Words need a "(new)" marker any more — untagged entries were
    # being silently discarded.)
    # Plain "Quotes" is the pre-2026-12-31 heading; still read so an older or
    # hand-made note files correctly.
    quotes_body = sections.get("Quotes & Words", sections.get("Quotes", ""))
    new_quotes = _extract_new_quotes(quotes_body)
    # _has_content, not a bare truthiness test: a Quotes section Sean left empty
    # still yields the section's trailing "---" rule, which used to be archived
    # as a one-line quote page.
    if _has_content(new_quotes):
        _write_outbox_page(QUOTES_DIR, ymd, date_full, new_quotes)
        print(f"  Quotes: {ymd}.md ({new_quotes.count(chr(10)) + 1} new line(s))")

    # ── 3. Daily Study ─────────────────────────────────────────────────────
    study_heading = next((k for k in sections if k.startswith("Daily Study")), None)
    study_body    = sections.get(study_heading, "") if study_heading else ""
    if _has_content(study_body):
        topic = study_heading.replace("Daily Study", "").lstrip(" —").strip() if study_heading else ""
        _write_outbox_page(STUDY_DIR, ymd, date_full, study_body, topic=topic)
        print(f"  Daily Study: {ymd}.md")

    # ── 3b. Rhetoric — only on days Sean wrote something ───────────────────
    # The served definition is filed along with it, so the page makes sense
    # later, but an untouched section files nothing.
    rh_heading = next((k for k in sections
                       if k.split("—")[0].strip() == daily_decks.RHETORIC_HEADING), None)
    if rh_heading and daily_decks.own_writing(rh_heading, sections[rh_heading]):
        topic = rh_heading.split("—", 1)[1].strip() if "—" in rh_heading else ""
        rh_body = re.sub(r"\n+---\s*$", "", sections[rh_heading])
        _write_outbox_page(RHETORIC_DIR, ymd, date_full, rh_body, topic=topic)
        print(f"  Rhetoric: {ymd}.md ({topic or 'no device'})")

    # ── 4. Notes ───────────────────────────────────────────────────────────
    notes_body = sections.get("Notes", "")
    if _has_content(notes_body):
        _write_outbox_page(NOTES_DIR, ymd, date_full, notes_body)
        print(f"  Notes: {ymd}.md")

    # ── 5. Reflections (verbatim — secretary role) ─────────────────────────
    reflections_body = sections.get("Reflections", "")
    if _has_content(reflections_body):
        _write_outbox_page(REFLECTIONS_DIR, ymd, date_full, reflections_body)
        print(f"  Reflections: {ymd}.md")

    # ── 6. Therapy ─────────────────────────────────────────────────────────
    therapy_body = sections.get("Therapy", "")
    if _has_content(therapy_body):
        _write_outbox_page(THERAPY_DIR, ymd, date_full, therapy_body)
        print(f"  Therapy: {ymd}.md")

    # ── 7. Brief archive — keep a permanent copy, outside _outbox/wiki flow ─
    brief_body = sections.get("Daily Intelligence Brief", "")
    if _has_content(brief_body):
        _write_outbox_page(BRIEF_ARCHIVE_DIR, ymd, date_full, brief_body)
        print(f"  Brief archive: {ymd}.md")

    # ── 8. Brief carryover — save unchecked items for tomorrow ────────────
    if brief_body:
        # Drop the run-report sections that close every brief. They describe
        # THIS run — which emails were filtered as off-domain, which were
        # already read before it started, what's on the events calendar — and
        # tomorrow's run writes its own from fresh data (events come back from
        # daily_brief_v2's events_store.json regardless). Carrying them meant
        # brief_carryover.md was mostly yesterday's 108-email coverage dump,
        # and 6am re-injected it into the new note, where it read as today's.
        # "Upcoming Events" carries a Reviewed box, so it formed a carry block
        # of its own and dragged the two box-less sections below it along as
        # trailing content; daily_brief_v2's own collect_carryover() ignores
        # all three (it keeps topic sections only), so this just aligns the
        # note with what actually feeds tomorrow's brief.
        brief_body = re.split(
            r"^#{1,6}\s+(?:Upcoming Events|Coverage|Read Before This Run)\b",
            brief_body, maxsplit=1, flags=re.MULTILINE)[0].rstrip()
        # Each email is a "- [ ]" or "- [x]" block; split on those markers.
        # A block's ### / #### heading + --- divider sit ABOVE its checkbox,
        # so a plain split lands them at the END of the PRECEDING block
        # instead of the start of their own (and the very first heading,
        # having no preceding block, was dropped outright). Peel any
        # trailing heading/divider lines off each raw block and carry them
        # into the front of the next one so re-injected items keep theirs.
        #
        # Split ONLY on "Reviewed" checkboxes, not "Flag" ones. Each subsection
        # now carries BOTH a Reviewed box and a Flag box (daily_brief_v2.py's
        # _tracker_boxes), immediately adjacent with no heading/divider between
        # them. Splitting on every checkbox line treated Reviewed and Flag as
        # two SEPARATE carry-forward items — Reviewed (with the heading, no
        # body) as one, Flag+prose (with no heading) as another — and joining
        # those two "items" with the "\n\n---\n\n" separator below put a stray
        # "---" directly between Reviewed and Flag in every carried section.
        # Reviewed is the actual per-subsection review gate; Flag rides inside
        # the same block rather than being its own carry unit.
        raw_blocks = re.split(r"(?=^- \[[ x]\] Reviewed\b)", brief_body, flags=re.MULTILINE)
        blocks: list[str] = []
        carried_heading = ""
        for raw in raw_blocks:
            lines = raw.splitlines()
            split_at = len(lines)
            while split_at > 0 and (
                re.match(r"^#{1,6}\s+\S", lines[split_at - 1])
                or lines[split_at - 1].strip() in ("---", "")
            ):
                split_at -= 1
            blocks.append(carried_heading + "\n".join(lines[:split_at]))
            trailing = "\n".join(lines[split_at:])
            carried_heading = trailing + "\n" if trailing else ""
        # A block may now start with a carried-forward heading rather than the
        # checkbox itself, so check for the unchecked box anywhere in it.
        # Gate specifically on REVIEWED, not "any unchecked box" — Flag is an
        # independent marker (may sit unchecked, or checked, regardless of
        # whether the section has been reviewed) and shouldn't by itself force
        # a reviewed section back into tomorrow's carryover. Matches
        # daily_brief_v2.py's own collect_carryover(), which gates the same way.
        # Standalone "---" lines inside a block are separators from an earlier
        # carry (the join below adds one between blocks, and the peel above
        # moves it onto the next block's front). Kept, they compound: an item
        # carried for five days arrived under five stacked rules. Drop them so
        # the join adds exactly one, however many days a block is carried.
        blocks = [re.sub(r"^---[ \t]*$\n?", "", b, flags=re.MULTILINE) for b in blocks]
        unchecked = [b.strip() for b in blocks if re.search(r"^- \[ \] Reviewed\b", b, re.MULTILINE)]
        if unchecked:
            carryover_path = INBOX_DIR / "brief_carryover.md"
            date_label = note_date.strftime("%B %-d")
            carryover_path.write_text(
                f"<!-- carryover_date: {date_label} -->\n"
                + "\n\n---\n\n".join(unchecked)
                + "\n",
                encoding="utf-8",
            )
            print(f"  Brief: {len(unchecked)} unread item(s) carried forward to tomorrow.")
        else:
            print("  Brief: all items marked read — nothing carried forward.")

    # ── Remove daily note from inbox ───────────────────────────────────────
    # missing_ok: if another process removed it after we read it, the work
    # above is still done — crashing here is what turned the 10-30 race into a
    # retry that ate the next day's note.
    note_path.unlink(missing_ok=True)
    print(f"  Removed from inbox: {note_path.name}")
    print("\nParse complete.")


# ── Main ───────────────────────────────────────────────────────────────────

@contextmanager
def _inbox_lock(timeout_s: int = 900):
    """Exclusive lock on _inbox/.daily.lock for the duration of one job.

    flock is released automatically if the process dies, so a crash can't
    leave the inbox locked. Waits up to 15 minutes — longer than generate
    plus its own pre-parse takes — then proceeds with a warning rather than
    blocking the morning forever.
    """
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(INBOX_DIR / ".daily.lock", "w")
    deadline = time.monotonic() + timeout_s
    waited = False
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if not waited:
                print("  (another daily.py job is running — waiting for it)")
                waited = True
            if time.monotonic() > deadline:
                print("  ⚠ lock wait timed out — proceeding anyway")
                break
            time.sleep(2)
    try:
        yield
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--generate", action="store_true",
                        help="Create today's daily note (run at 6am)")
    parser.add_argument("--parse", action="store_true",
                        help="Route yesterday's note into the vault and remove it (3am)")
    parser.add_argument("--refresh", action="store_true",
                        help="Re-populate the study heading from calendar (if 6am sync lagged)")
    parser.add_argument("--allow-today", action="store_true",
                        help="Let --parse consume a note dated today (normally refused)")
    parser.add_argument("--date", type=str, default=None,
                        help="Override date (YYYY-MM-DD), for testing")
    args = parser.parse_args()

    today = date.fromisoformat(args.date) if args.date else date.today()

    if not (args.generate or args.parse or args.refresh):
        parser.print_help()
        return

    # One at a time. --generate, --parse and --refresh all read-modify-write
    # _inbox/Today.md, and launchd fires every missed trigger at once when the
    # Mac wakes — on 2026-10-30 parse and generate ran in the same second and
    # each parsed yesterday's note. An exclusive lock makes the second wait for
    # the first; the today's-note guard in parse() then makes waiting safe.
    with _inbox_lock():
        if args.generate:
            generate(today)
        elif args.parse:
            parse(today, allow_today=args.allow_today)
        elif args.refresh:
            refresh_study(today)


if __name__ == "__main__":
    main()
