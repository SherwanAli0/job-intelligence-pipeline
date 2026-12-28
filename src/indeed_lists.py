"""
indeed_lists.py - Indeed read as complete lists (28 December 2026).

Until now Indeed was asked 84 keyword searches a run ("Werkstudent Data Science",
"Praktikum Datenanalyse" and so on). Each came back whole, so nothing looked wrong. But an
ad that none of the 84 word pairs matches was never seen. Measured over the week to 28
December against the full lists: of 247 student and internship ads with tech work in the
title the pipeline had met 137 through Indeed and 28 through another source, and 82 (33%)
never; of 65 junior ones 38 never (58%).

The full lists are short: one search for one form word ("werkstudent") returns every ad with
it, 100 to a page and with its text. All student, internship, trainee and junior ads of a
week in Germany were 2,500, read in 45 requests and a minute. So each run now asks for the
form words themselves, and the filters after it decide what fits, as for any other source.

Indeed stops every search near 600 results ("mitarbeiter" for all of Germany: 599). A search
that comes near that is asked again for each of the 16 states, which holds the rest: for one
week of "werkstudent" 526 results for Germany, 770 with the states. The longest state list then
held 182. One that is too long all the same counts as read, since asking again would bring the
same ads, and the email names it.

A list asks for the last _HOURS, or for everything since it was last read to its end when
that is longer (sweep.py), so a failed run or a holiday loses nothing. Its first reading asks
for a week. Ads seen before cost nothing: they are dropped by their id. A row carries the
name of its list like the rows of an employer's board, because the list was read whole: an ad
that is new on it is new, also when it prints an old date (3 to 5% do), and the backlog of the
first reading passes the age rule within the limit for new boards (main._board_standing).

One request at a time with a pause, as before, and fewer searches than before.
JOBHUNTER_INDEED_LISTS=off: the 84 searches again.
"""
from __future__ import annotations

import os
import time
from collections import Counter

import scrapers
import sweep

# The words an ad for a student, an intern or a beginner carries, each a search of its own:
# Indeed reads several words as "all of them", and its OR is not reliable.
STUDENT = ("werkstudent", "werkstudentin", "werkstudierende", '"working student"', "student", "studenten",
           '"studentische hilfskraft"', '"wissenschaftliche hilfskraft"', '"studentische aushilfe"',
           '"studentischer mitarbeiter"', '"student assistant"', '"research assistant"', "studentenjob", "hiwi")
INTERN = ("praktikum", "praktikant", "praktikantin", "internship", "intern", "praxissemester")
ENTRY = ("trainee", "junior", "berufseinsteiger", "berufseinstieg", "absolvent", "graduate", '"entry level"',
         "associate")
# Regular jobs whose title names the work. Their number is small, and the filters after this
# keep the English ones for beginners.
TECH = ('"data scientist"', '"data analyst"', '"data engineer"', '"machine learning"', '"artificial intelligence"',
        '"künstliche intelligenz"', '"ai engineer"', '"business intelligence"', '"analytics engineer"', "llm",
        '"python developer"', '"python entwickler"', "mlops", '"data science"', '"deep learning"', '"generative ai"',
        '"power bi"', '"software engineer"', "softwareentwickler")
# Part-time jobs ("teilzeit" alone is tens of thousands): the six searches asked before.
PART_TIME = ("Teilzeit Data", "Teilzeit Informatik", "Teilzeit Softwareentwicklung", "Teilzeit Data Analyst",
             "Part-time Data Analyst", "Part-time Software Developer")
WORDS = STUDENT + INTERN + ENTRY + TECH + PART_TIME

STATES = ("Nordrhein-Westfalen", "Bayern", "Baden-Württemberg", "Berlin", "Hessen", "Hamburg", "Niedersachsen",
          "Sachsen", "Rheinland-Pfalz", "Bremen", "Schleswig-Holstein", "Brandenburg", "Thüringen",
          "Sachsen-Anhalt", "Saarland", "Mecklenburg-Vorpommern")

_HOURS = 48                  # never less: Indeed lists some ads a day after their own date
_FIRST_HOURS = 168           # the first reading of a list
_FULL = 450                  # from here on a search may have been cut short: asked by state too
_ASK = 1000                  # more than Indeed gives, so that Indeed ends the search and not the reader
_PAUSE = 1.0
_SECONDS = 600               # for the whole reading
_STATE_RADIUS = 5            # miles around a state, so that neighbours do not fill its list

REPORT: dict = {}            # what the last reading did


def switched_on() -> bool:
    return os.environ.get("JOBHUNTER_INDEED_LISTS", "on").strip().lower() != "off"


def _ask(word: str, place: str, hours: int, radius: int | None = None):
    """(the table of one search or None, what went wrong or "")."""
    try:
        from jobspy import scrape_jobs  # type: ignore
        extra = scrapers._jobspy_call_kwargs()
        if radius is not None:
            extra["distance"] = radius
        table = scrape_jobs(site_name=["indeed"], search_term=word, location=place, results_wanted=_ASK,
                            hours_old=hours, country_indeed="Germany", **extra)
    except Exception as e:
        return None, type(e).__name__
    errors = ((getattr(table, "attrs", None) or {}).get("errors") or {}).values()
    return table, "; ".join(str(e)[:80] for e in errors)


def read(clock=time.monotonic) -> list[dict]:
    """Every ad of the lists, each once. What is read is handed over list by list, so a
    timeout keeps it (scrapers._JOBSPY_PARTIAL)."""
    results: list[dict] = scrapers._JOBSPY_PARTIAL
    results.clear()
    REPORT.clear()
    seen: set[str] = set()
    started, problems, split, unread, full = clock(), Counter(), [], [], []
    done = requests = 0

    def take(table, key: str) -> None:
        rows: list[dict] = []
        scrapers._jobspy_rows_to_jobs(table, rows, seen)
        for row in rows:
            row["_board"] = key
        results.extend(rows)

    def record(key: str, complete: bool, hours: int, why: str, **numbers) -> None:
        # A run that took this reading as it stood before the end gets no more of it, so
        # what is read after that must not count as read (scrapers._ABANDONED).
        if "scrape_indeed" not in scrapers._ABANDONED:
            sweep.record(key, complete, hours, why, **numbers)

    def ask(word: str, place: str, hours: int, radius: int | None = None):
        """(the ads of one search or None, was it read to its end?). Asked once more after an
        error; what came before the error is kept."""
        nonlocal requests
        best = None
        for attempt in (1, 2):
            requests += 1
            table, wrong = _ask(word, place, hours, radius)
            time.sleep(_PAUSE if not wrong else 5 * attempt)
            if table is not None and not wrong:
                return table, True
            if table is not None and len(table) > (0 if best is None else len(best)):
                best = table
            problems[wrong] += 1
        return best, False

    for word in WORDS:
        key = f"board|indeed|{word}".lower()
        if clock() - started > _SECONDS:
            unread.append(word)
            continue
        hours = max(_HOURS, sweep.window_hours(key, _FIRST_HOURS))
        table, complete = ask(word, "Germany", hours)
        if table is None:
            unread.append(word)
            record(key, False, hours, "error")
            continue
        take(table, key)
        if len(table) >= _FULL:
            split.append(word)
            for state in STATES:
                part, whole = ask(word, state, hours, _STATE_RADIUS) if clock() - started <= _SECONDS else (None, False)
                complete = complete and whole
                if part is not None:
                    take(part, key)
                    if len(part) >= _FULL:
                        full.append(f"{word} in {state}")
        done += complete
        if not complete:
            unread.append(word)
        record(key, complete, hours, "end" if complete else "part", read=len(table))

    REPORT.update({"lists": len(WORDS), "done": done, "ads": len(results), "requests": requests,
                   "by_state": split, "unread": unread, "full": full, "problems": dict(problems),
                   "seconds": round(clock() - started)})
    new = sum(1 for j in results if j.get("id") not in scrapers.KNOWN_JOB_IDS)
    print(f"  [Indeed] {done} of {len(WORDS)} lists read to the end: {len(results)} ads, {new} not seen before, "
          f"{requests} searches in {REPORT['seconds']}s"
          + (f"; by state as well: {', '.join(split)}" if split else "")
          + (f"; not read: {', '.join(unread)}" if unread else "")
          + (f"; still too long: {', '.join(full)}" if full else "")
          + (f"; errors: {', '.join(f'{m} ({n}x)' for m, n in problems.most_common(3))}" if problems else ""))
    return list(results)


def warnings() -> list[str]:
    """For the email: nothing when every list was read to its end."""
    if not REPORT:
        return []
    out = []
    if not REPORT["ads"]:
        out.append(f"Indeed gave no ads at all from {REPORT['lists']} lists"
                   + (f" ({next(iter(REPORT['problems']))})" if REPORT["problems"] else "") + ".")
    elif REPORT["unread"]:
        out.append(f"Indeed: {len(REPORT['unread'])} of {REPORT['lists']} lists could not be read to the end "
                   f"({', '.join(REPORT['unread'][:6])}); the next run asks for these hours again.")
    if REPORT["full"]:
        out.append(f"Indeed: these lists are longer than it shows: {', '.join(REPORT['full'][:6])}.")
    return out


def note() -> str:
    """One sentence for the email: how much of Indeed this run read."""
    if not REPORT or not REPORT["ads"]:
        return ""
    return (f"Indeed: {REPORT['done']} of {REPORT['lists']} lists read to the end "
            f"({REPORT['ads']} student, internship, beginner and data ads).")
