"""
ba_lists.py - the Bundesagentur für Arbeit read as complete lists (28 December 2026).

The agency's search was asked 41 keyword searches a run for student jobs and internships
("Werkstudent Data Science" around Bonn, "Praktikum Machine Learning" with home office).
Read whole, one week of its board held 249 student, internship and beginner ads with tech
work in the title. By the owner's rule on places 152 of them were wanted; the pipeline had
met 54 through any source, 48 more come through the open index and Indeed's lists, and 50
through nothing: "Praktikum Corporate Reporting & Analytics" or "Werkstudent*in
IT-Sicherheit" in Essen match no keyword pair.

The agency marks internships, trainee and student posts itself (angebotsart 34), and all of
them for a day are two pages. So a run asks for that list and for the words such ads carry,
each to its end, and the title decides what is kept. The searches for regular and part-time
data work stay as they are (scrapers.scrape_arbeitsagentur).

A list asks for the last day, or for a week when it was last read longer ago (the interface
knows only 1, 7, 14 and 28 days). Its rows carry the list's name, as Indeed's do
(indeed_lists.py). The ad's text is one request more, so it is asked for ads not seen before
only: first those with tech work in the title, then the other student and internship ads,
whose text can still name Python or SQL (main._index_row_is_tech drops the rest). A run asks for
_TEXTS of them. What is left over is not handed on, and its list does not count as read: the
next run asks for the week again and goes on with the texts (the first reading: some 1,000).

After a refusal nothing more is asked in the run.

JOBHUNTER_BA_LISTS=off: the keyword searches again.
"""
from __future__ import annotations

import os
import re
import time

import scrapers
import sweep

LISTS = (("internships, trainees, students", {"angebotsart": 34}),) + tuple(
    (word, {"was": word}) for word in (
        "Werkstudent", "Werkstudentin", "Werkstudierende", "Working Student", "Student", "Studentische Hilfskraft",
        "Studentische Aushilfe", "Praktikum", "Praktikant", "Pflichtpraktikum", "Internship", "Intern", "Trainee",
        "Junior", "Berufseinstieg", "Berufseinsteiger", "Absolvent"))
_PAGES = 30                  # of 100 ads
_PAUSE = 0.5
_SECONDS = 420               # the lists and the texts together
_TEXTS = 300                 # texts asked in one run
_REFUSED = (403, 429, 451, 503)
_NO_ANSWER = 5               # texts in a row without an answer: the rest waits
_INTERN = re.compile(r"praktik|\bintern|trainee", re.IGNORECASE)

REPORT: dict = {}


def switched_on() -> bool:
    return os.environ.get("JOBHUNTER_BA_LISTS", "on").strip().lower() != "off"


def _days(key: str) -> int:
    """The smallest window the interface knows that covers the time since the last read."""
    covered = sweep.covered_until(key)
    hours = (sweep.run_start() - covered).total_seconds() / 3600 if covered is not None else None
    if hours is None or hours < 0:
        return 7                                    # the first reading
    days = next((d for d in scrapers._BA_WINDOWS if hours <= d * 24 - 4), scrapers._BA_WINDOWS[-1])
    asked = scrapers._li_time(sweep.mark_value(key, "asked"))
    if asked is not None and (sweep.run_start() - asked).total_seconds() < 3 * 86400:
        return min(days, 7)                         # read in the last days, only its texts are behind
    return days


def _rank(title: str) -> int:
    """main's rank of a title: 0 student or intern with tech work, 1 beginner, 2 other tech
    work, 3 student or intern without it, 4 the rest. Without the hook every title counts."""
    try:
        return int(scrapers.TEXT_RANK(title)) if scrapers.TEXT_RANK is not None else 0
    except Exception:
        return 0


def _wanted_place(item: dict, title: str) -> bool:
    """An internship or trainee post anywhere in Germany. Of the others, one that says no
    home office is wanted in North Rhine-Westphalia only."""
    return (bool(_INTERN.search(title)) or item.get("homeofficemoeglich") is not False
            or "Nordrhein-Westfalen" in scrapers._ba_location(item))


def _page(params: dict, days: int, page: int):
    """(the ads of one page or None, the number of all, the status)."""
    r = scrapers._guarded_get(
        scrapers._BA_SEARCH_URL, params={**params, "size": scrapers._BA_PAGE_SIZE, "page": page,
                                         "veroeffentlichtseit": days},
        headers={**scrapers.HEADERS, "X-API-Key": scrapers._BA_API_KEY}, timeout=25)
    if r.status_code != 200:
        return None, None, r.status_code
    data = r.json()
    items = data.get("ergebnisliste") or []
    return (items if isinstance(items, list) else None), data.get("maxErgebnisse"), 200


def read(clock=time.monotonic) -> list[dict]:
    """The rows of every list, each ad once, the new ones with their text."""
    REPORT.clear()
    started, found, kept, requests, unread, places = clock(), {}, [], 0, [], 0
    refused, marks = "", []
    for name, params in LISTS:
        key = f"board|arbeitsagentur|{name}".lower()
        days, read_, done, status = _days(key), 0, False, 200
        for page in range(1, _PAGES + 1):
            if refused or clock() - started > _SECONDS * 0.6:
                break
            try:
                items, total, status = _page(params, days, page)
            except Exception as e:
                items, total, status = None, None, type(e).__name__
            requests += 1
            if items is None:
                refused = str(status) if status in _REFUSED else ""
                break
            read_ += len(items)
            for item in items:
                ref = str(item.get("referenznummer") or "")
                title = " ".join(str(item.get("stellenangebotsTitel") or "").split())
                if not ref or not title or ref in found:
                    continue
                found[ref] = True
                rank = _rank(title)
                if rank >= 4 and not scrapers._BA_RELEVANT_TITLE.search(title):
                    continue
                if not _wanted_place(item, title):
                    places += 1
                    continue
                row = scrapers.job(title, (item.get("firma") or "Arbeitsagentur").strip(), scrapers._ba_location(item),
                                   f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{ref}", "Arbeitsagentur", "",
                                   posted_at=scrapers._ba_posted_at(item))
                row["_board"] = key
                kept.append((rank, ref, item, row))
            time.sleep(_PAUSE)
            if len(items) < scrapers._BA_PAGE_SIZE or (isinstance(total, int) and read_ >= total):
                done = True
                break
        if not done:
            unread.append(name)
        marks.append((key, done, days * 24, "end" if done else str(status), read_))

    new = sorted((k for k in kept if k[3]["id"] not in scrapers.KNOWN_JOB_IDS), key=lambda k: k[0])
    texts, silent, waiting = 0, 0, set()
    for rank, ref, item, row in new:
        if refused or silent >= _NO_ANSWER or texts >= _TEXTS or clock() - started > _SECONDS:
            waiting.add(ref)
            continue
        scrapers._PAGE_STATUS.code = None
        details = scrapers._ba_enrich(ref)
        texts += 1
        time.sleep(0.25)
        status = getattr(scrapers._PAGE_STATUS, "code", None)
        if not details and status in _REFUSED:
            refused = str(status)
            waiting.add(ref)
            continue
        silent = 0 if details else silent + 1
        text = details.get("description", "")
        for field in ("apply_url", "contact", "salary"):
            row[field] = details.get(field, "") or row[field]
        # Without this the work mode could not be told, and such a job read as on site.
        row["description"] = (("[Homeoffice möglich]\n" if item.get("homeofficemoeglich") else "") + text)[:5000]
    later = {row["_board"] for _rank_, ref, _item, row in kept if ref in waiting}
    if "scrape_arbeitsagentur" not in scrapers._ABANDONED:
        for key, done, hours, why, read_ in marks:
            sweep.record(key, done and key not in later, hours, "texts" if done and key in later else why, read=read_)
    REPORT.update({"lists": len(LISTS), "done": len(LISTS) - len(unread), "ads": len(found), "kept": len(kept),
                   "new": len(new), "texts": texts, "waiting": len(waiting), "requests": requests,
                   "other_places": places, "unread": unread, "refused": refused, "seconds": round(clock() - started)})
    print(f"  [Arbeitsagentur] {REPORT['done']} of {len(LISTS)} lists read to the end: {len(found)} ads, {len(kept)} kept "
          f"({places} on site elsewhere left out), {len(new)} not seen before, {texts} texts, {requests} searches in "
          f"{REPORT['seconds']}s" + (f"; {len(waiting)} wait for their text in the next run" if waiting else "")
          + (f"; not read: {', '.join(unread)}" if unread else "") + (f"; refused ({refused})" if refused else ""))
    return [row for _rank_, ref, _item, row in kept if ref not in waiting]


def warnings() -> list[str]:
    if not REPORT or not REPORT["unread"]:
        return []
    return [f"Arbeitsagentur: {len(REPORT['unread'])} of {REPORT['lists']} lists could not be read to the end "
            f"({', '.join(REPORT['unread'][:6])}{'; it refused' if REPORT['refused'] else ''}); the next run asks for "
            f"these days again."]


def note() -> str:
    """One sentence for the email."""
    if not REPORT or not REPORT["ads"]:
        return ""
    return (f"Arbeitsagentur: {REPORT['done']} of {REPORT['lists']} lists read to the end ({REPORT['ads']} ads, "
            f"{REPORT['kept']} kept by title and place).")
