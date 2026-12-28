"""
open_index.py - two open job APIs that cover what no list of employers can
(27 December 2026), and an open list of entry jobs (28 December).

freehire.me (source "FreeHire") collects the job pages of employers on 187
recruiting systems (softgarden, Personio, SuccessFactors, rexx, Workday,
d.vinci, JOIN, Umantis, Phenom and more) and some 270 job boards, and serves
them as one open API with the full ad text. On 27 December it held 594,000 open jobs in Germany, 77,000 of them
internships and student jobs. Without a key it is free for "your own job
search, research, or a tool you run for yourself" (its terms, 28 October
2026); its robots.txt allows the API except /api/v1/go/, the links that lead
on to the employer, which only a reader's click follows. It covers employers
this pipeline cannot read itself or is often refused by: DHL, Deutsche
Telekom, Debeka, CompuGroup Medical, Covestro, Henkel, Ford, AXA.

workingstudentjobs.de (source "WorkingStudentJobs") lists working-student
jobs and internships in Germany and says for each whether German is required.
Its terms allow programs the public API and nothing else, and the API gives no
ad text. So only the ads for which English is enough are asked for, and each
row carries a summary of the API's own fields in place of the text (marked in
the email as a short excerpt).

Each search is read newest first, back to its last read by a delivered run
(sweep.py, as for a board read as a whole) plus an overlap, so a run sends
about ten requests. Both sites ask programs to name themselves: these requests
do, with a name that says nothing about the owner. A refusal (403, 429 or 451)
ends the source for the run after one wait.

github.com/heynish/werkstudent-praktikum-jobs (source "EntryJobsDACH") is a file of the
student, internship, graduate and junior jobs that 240 employers in Germany, Austria and
Switzerland list on their own recruiting systems, renewed every morning and free to use
("Frei nutzbar"). One request reads it. Most of it comes through other sources already: of
66 fitting ads of two weeks 61 did. So it closes gaps, and coverage.py measures once a week
with it how much of it the pipeline had found by itself.

JOBHUNTER_OPEN_INDEX=off, JOBHUNTER_STUDENT_BOARD=off and JOBHUNTER_ENTRY_LIST=off switch
them off.
"""
from __future__ import annotations

import math
import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import filters
import scrapers
import sweep

INDEX, BOARD, ENTRY = "FreeHire", "WorkingStudentJobs", "EntryJobsDACH"
INDEX_API = "https://freehire.me/api/v1/agent/jobs/search"
INDEX_PAGE = "https://freehire.me/jobs/"
BOARD_API = "https://www.workingstudentjobs.de/api/v1/jobs"
ENTRY_FILE = "https://raw.githubusercontent.com/heynish/werkstudent-praktikum-jobs/main/jobs.json"
CLIENT = "personal-job-digest"
HEADERS = {"User-Agent": f"{CLIENT}/1.0", "Accept": "application/json"}

_PAGE_SIZE = 100
_PAUSE = 0.7                 # the index allows two requests a second with an offset
_SECONDS = 240               # for one source in one run
_MAX_PAGES = 40              # of one search
_WAIT_MAX = 60               # the longest wait one refusal is given
_FIRST_HOURS = 72            # the first read of a search
_FRESH_HOURS = 48            # an ad older than this by its date needs the mark "new on this board"
_OVERLAP_HOURS = 3
_LEAST_WORDS = 30            # an ad with fewer goes to the list to check by hand
_MAX_DAYS = 14               # never further back; and an older ad counts by the date it prints

# Apprenticeships and dual study are most of the index's "intern" level.
_NO_APPRENTICE = ("-ausbildung -auszubildende -auszubildender -auszubildenden -azubi -azubis -duales -dualer "
                  "-umschulung -schülerpraktikum -ausbildungsplatz")
_TECH = ("data_engineering,data_science,data_analytics,ml_ai,ai_engineering,software_engineering,backend,frontend,"
         "fullstack,devops,qa,business_analysis,it_support,solutions_engineering")
# What the owner's rules can keep: every student and internship ad in Germany,
# full-time ones only in English, part-time ones in tech. The two title searches
# catch the ads the index gave neither the intern level nor the internship type. Remote
# work that is open to Germany carries Germany among its countries; a search for all of
# the EU brought jobs in Ukraine, Albania and England instead (28 December).
SEARCHES = (
    ("student", {"countries": "DE", "seniority": "intern", "q": _NO_APPRENTICE, "q_fields": "title"}),
    ("internship", {"countries": "DE", "employment_type": "internship", "seniority_exclude": "intern",
                    "q": _NO_APPRENTICE, "q_fields": "title"}),
    ("student title", {"countries": "DE", "seniority_exclude": "intern", "employment_type_exclude": "internship",
                       "q": 'title:werkstudent OR title:werkstudentin OR title:"working student" '
                            'OR title:"studentische hilfskraft" OR title:"student assistant"'}),
    ("internship title", {"countries": "DE", "seniority_exclude": "intern", "employment_type_exclude": "internship",
                          "q": "title:praktikum OR title:praktikant OR title:praktikantin OR title:internship "
                               "OR title:intern"}),
    ("junior", {"countries": "DE", "seniority": "junior", "posting_language": "en"}),
    ("part-time", {"countries": "DE", "employment_type": "part_time", "is_tech": "tech"}),
    ("tech", {"countries": "DE", "category": _TECH, "posting_language": "en",
              "seniority_exclude": "intern,junior,senior,lead,staff,principal,c_level"}),
)

REPORT: dict = {}            # source -> what its last read did


def _switched_off(name: str) -> bool:
    return os.environ.get(name, "on").strip().lower() == "off"


def _when(value) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _since(key: str, now: datetime) -> datetime:
    """The moment to read back to: the last read by a delivered run less the
    overlap, _FIRST_HOURS on the first read, never more than _MAX_DAYS."""
    covered = sweep.covered_until(key)
    back = timedelta(hours=_FIRST_HOURS) if covered is None else now - covered + timedelta(hours=_OVERLAP_HOURS)
    return now - min(max(back, timedelta(hours=_OVERLAP_HOURS)), timedelta(days=_MAX_DAYS))


def _note_new(row: dict, posted: datetime | None, now: datetime) -> dict:
    """These searches give what the site recorded since the last read, so an ad is new
    to the pipeline also when it prints an earlier date (main._mark_new_on_read_boards
    tells that from a board's whole list). Not one dated more than _MAX_DAYS back: the
    index finds new employers with ads that have stood for months, and there the date
    decides."""
    if posted is not None and timedelta(hours=_FRESH_HOURS) < now - posted <= timedelta(days=_MAX_DAYS):
        row["_new_on_board"] = True
    return row


def _ask(url: str, params: dict | None, until: float) -> tuple[dict | None, object]:
    """(the answer or None, its status). One more try after a refusal or a server
    error, once the wait it asked for has passed; none when that wait is too long."""
    status: object = None
    for attempt in (1, 2):
        try:
            r = scrapers._guarded_get(url, params=params, headers=HEADERS, timeout=40)
            status, wait = r.status_code, 5.0
            if status == 200:
                data = r.json()
                return (data, 200) if isinstance(data, dict) else (None, "no object")
            if status not in (429, 500, 502, 503, 504):
                return None, status
            asked = scrapers._retry_after(r)
            wait = asked if asked is not None else (30.0 if status == 429 else 5.0)
        except Exception as e:                       # no connection, or an answer that is no JSON
            status, wait = type(e).__name__, 5.0
        if attempt == 2 or wait > _WAIT_MAX or time.monotonic() + wait > until:
            break
        time.sleep(wait)
    return None, status


_REFUSED = (403, 429, 451)


# -- freehire.me ------------------------------------------------------------------
_RE_HOST = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}$", re.IGNORECASE)
_HOST_WORDS = frozenset({"www", "career", "careers", "job", "jobs", "karriere", "stellen", "apply", "recruiting"})


def _employer(name) -> str:
    """The employer as the index names it. Some systems give only the address of
    the job site: its main word, or for a numbered address "Employer not named"."""
    name = re.sub(r"\s*[-–]\s*inaktiv$", "", " ".join(str(name or "").split()), flags=re.IGNORECASE)
    if not _RE_HOST.match(name):
        return name
    first, *_rest = name.lower().split(".")
    if re.match(r"^recruitingapp-\d+$", first):
        return f"Employer not named ({first})"
    parts = [p for p in name.lower().split(".")[:-1] if p not in _HOST_WORDS]
    return parts[-1].replace("-", " ").title() if parts else name


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _place(r: dict) -> str:
    """The place with its country, which many ads leave out: the location filter
    would take "Bickendorf, Köln" but not every village. A place abroad stays as it
    is, also when the index counts the ad to Germany."""
    countries = [str(c).lower() for c in _list(r.get("countries"))]
    loc = " ".join(str(r.get("location") or "").split())
    if not loc:
        loc = ", ".join(str(c) for c in _list(r.get("cities"))[:2])
    if not loc and r.get("work_mode") == "remote":
        loc = "Remote"
    if (countries == ["de"] and not re.search(r"germany|deutschland", loc, re.IGNORECASE)
            and not filters.is_foreign_location(loc)):
        loc = f"{loc}, Germany" if loc else "Germany"
    return loc


def _pay(r: dict) -> str:
    e = r.get("enrichment") if isinstance(r.get("enrichment"), dict) else {}
    low, high = e.get("salary_min"), e.get("salary_max")
    amounts = [f"{v:,.0f}" for v in dict.fromkeys(v for v in (low, high) if isinstance(v, (int, float)) and v > 0)]
    if not amounts:
        return ""
    period = str(e.get("salary_period") or "")
    period = f" {'an' if period == 'hour' else 'a'} {period}" if period else ""
    return f"{'-'.join(amounts)} {e.get('salary_currency') or ''}".strip() + period


def index_row(r: dict, now: datetime) -> dict | None:
    """A job row from one ad of the index; None for a closed or nameless one."""
    title, slug = " ".join(str(r.get("title") or "").split()), str(r.get("public_slug") or "")
    if not title or not slug or r.get("closed_at"):
        return None
    posted = _when(r.get("posted_at"))
    row = scrapers.job(title=title, company=_employer(r.get("company")), location=_place(r),
                       url=INDEX_PAGE + slug, source=INDEX, description=str(r.get("description") or ""),
                       posted_at=str(r.get("posted_at") or r.get("created_at") or ""),
                       apply_url=str(r.get("apply_url") or ""), salary=_pay(r))
    row["_origin"] = str(r.get("source") or "")
    row["_tech"] = r.get("is_tech") == "tech"        # its own mark, for main._index_row_is_tech
    if len(row["description"].split()) < _LEAST_WORDS:
        # Without a text there is nothing to judge, and the index's own page would give no
        # more: listed by hand, so no later step asks for that page.
        row["_by_hand"] = True
        row["_hand_note"] = "The job index has no text for it, so it has no score."
    return _note_new(row, posted, now)


def _rows(items, make, source: str) -> tuple[list[dict], bool]:
    """(the rows of the ads that can be read, were they readable at all). One odd ad never
    costs the others; when none of them can be read, the site has changed its answers and
    nothing counts as read."""
    out, odd = [], 0
    for item in items:
        try:
            row = make(item)
        except Exception:
            odd += 1
            continue
        if row is not None:
            out.append(row)
    if odd:
        print(f"  [{source}] {odd} of {len(items)} ads could not be read")
    return out, not items or odd < len(items)


def _read_search(query: dict, since: datetime, now: datetime, until: float) -> tuple[list[dict], bool, int, object]:
    """(the ads first recorded since `since`, read to that point, requests, last status)."""
    days = max(1, math.ceil((now - since).total_seconds() / 86400))
    ads: list[dict] = []
    for page in range(_MAX_PAGES):
        if time.monotonic() > until:
            return ads, False, page, "time"
        if page:
            time.sleep(_PAUSE)
        data, status = _ask(INDEX_API, {**query, "open_within_days": days, "sort": "created_at", "order": "desc",
                                        "limit": _PAGE_SIZE, "offset": page * _PAGE_SIZE,
                                        "description_format": "text"}, until)
        found = data.get("data") if data else None
        if not isinstance(found, list):
            return ads, False, page + 1, status
        ads.extend(r for r in found if isinstance(r, dict))
        meta = data.get("meta")
        total = meta.get("total") if isinstance(meta, dict) else None
        recorded = [w for w in (_when(r.get("created_at")) for r in found if isinstance(r, dict)) if w]
        # A page can hold fewer ads than asked for (closed ones are taken out), so
        # the end is the total, an empty page or an ad recorded before `since`.
        if (not found or (recorded and min(recorded) < since)
                or (isinstance(total, int) and (page + 1) * _PAGE_SIZE >= total)):
            return [r for r in ads if (_when(r.get("created_at")) or now) >= since], True, page + 1, status
    return ads, False, _MAX_PAGES, "pages"


def read_index() -> list[dict]:
    """The ads of every search the index recorded since its last read."""
    REPORT.pop(INDEX, None)
    if _switched_off("JOBHUNTER_OPEN_INDEX"):
        print(f"  [{INDEX}] switched off (JOBHUNTER_OPEN_INDEX)")
        return []
    now, until = sweep.run_start(), time.monotonic() + _SECONDS
    rows: dict[str, dict] = {}
    parts, read, requests, stopped = [], [], 0, None      # read: the searches read to their end
    for name, query in SEARCHES:
        if requests:
            time.sleep(_PAUSE)
        key = f"board|{INDEX}|{name}".lower()
        ads, done, sent, status = _read_search(query, _since(key, now), now, until)
        requests += sent
        before = len(rows)
        made, readable = _rows(ads, lambda r: index_row(r, now), INDEX)
        for row in made:
            rows.setdefault(row["url"], row)
        if done and readable:
            read.append(name)
        parts.append(f"{name} {len(rows) - before}" + ("" if done else f" (cut short: {status})"))
        if status in _REFUSED or status == "time":
            stopped = status
            break
    if rows:                                         # nothing at all does not show that it was read
        for name in read:                            # the mark alone: each row says itself what is new
            scrapers._board_read("scrape_open_index", INDEX, name, [])
    origins: dict[str, int] = {}
    for row in rows.values():
        origins[row["_origin"]] = origins.get(row["_origin"], 0) + 1
    REPORT[INDEX] = {"rows": len(rows), "requests": requests, "searches_read": len(read),
                     "searches": len(SEARCHES), "stopped": stopped, "origins": origins}
    top = ", ".join(f"{o} {n}" for o, n in sorted(origins.items(), key=lambda x: -x[1])[:8])
    print(f"  [{INDEX}] {len(rows)} new ads from employers' own pages in {requests} requests: {'; '.join(parts)}"
          + (f"; stopped: {stopped}" if stopped else "") + (f" | from {top}" if top else ""))
    return list(rows.values())


# -- workingstudentjobs.de ----------------------------------------------------------
_MODES = {"onsite": "on site", "hybrid": "hybrid, partly from home", "remote": "remote"}


def _span(value, unit: str) -> str:
    value = value if isinstance(value, dict) else {}
    ends = [str(v) for v in dict.fromkeys((value.get("min"), value.get("max"))) if v]
    return f"{' to '.join(ends)} {unit}" if ends else ""


def board_summary(x: dict) -> str:
    """The ad in the words of the API's fields: it gives no ad text."""
    loc = x.get("location") if isinstance(x.get("location"), dict) else {}
    d = x.get("details") if isinstance(x.get("details"), dict) else {}
    types = x.get("types") or []
    kind = ("Working student job or internship" if len(types) > 1
            else "Internship" if "internship" in types else "Working student job")
    where = ", ".join(str(v) for v in (loc.get("city"), loc.get("state")) if v)
    mode = _MODES.get(str(x.get("working_mode")), "")
    field = " and ".join(str(v).replace("-", " ") for v in (x.get("field"), x.get("sub_field")) if v)
    german = str((x.get("languages") or {}).get("german") or "")
    start = d.get("start") if isinstance(d.get("start"), dict) else {}
    facts = [
        f"{kind} in {where + ', ' if where else ''}Germany" + (f" ({mode})" if mode else "") + ".",
        f"Field: {field}." if field else "",
        f"Skills named in the ad: {', '.join(str(s) for s in x['skills'])}." if x.get("skills") else "",
        "The working language is English. " + ("German is a plus." if german == "optional" else "German is not required."),
        "Enrolment at a university is required." if d.get("enrolment") == "required" else "",
        f"Fields of study: {', '.join(str(s) for s in d['study_fields'])}." if d.get("study_fields") else "",
        f"Hours: {_span(d.get('hours_per_week'), 'a week')}." if _span(d.get("hours_per_week"), "a week") else "",
        f"Duration: {_span(d.get('duration_months'), 'months')}." if _span(d.get("duration_months"), "months") else "",
        f"Start: {start['date']}." if start.get("date") else "",
        "This is a summary of the job board's data and not the ad itself. The full ad is behind the link.",
    ]
    return " ".join(f for f in facts if f)


def board_row(x: dict, now: datetime) -> dict | None:
    """A job row from one ad of the student board; None outside Germany."""
    title, link = " ".join(str(x.get("title") or "").split()), str(x.get("url") or "")
    loc = x.get("location") if isinstance(x.get("location"), dict) else {}
    if not title or not link.startswith("http") or str(loc.get("country_code") or "DE").upper() != "DE":
        return None
    types = x.get("types") or []
    if types == ["internship"] and not re.search(r"\bintern|praktik", title, re.IGNORECASE):
        title += " (Internship)"                     # the form is read from the title
    place = ", ".join(str(v) for v in (loc.get("city"), loc.get("state")) if v)
    place = f"{place}, Germany" if place else "Remote, Germany" if x.get("working_mode") == "remote" else "Germany"
    company = x.get("company") if isinstance(x.get("company"), dict) else {}
    row = scrapers.job(title=title, company=str(company.get("name") or ""), location=place, url=link, source=BOARD,
                       description=board_summary(x), posted_at=str(x.get("posted_at") or x.get("first_seen_at") or ""),
                       apply_url=str(x.get("apply_url") or ""), salary=str(x.get("salary") or "")
                       if isinstance(x.get("salary"), str) else "")
    row["_student"] = True                           # the board holds nothing else
    row["_tech"] = x.get("field") == "tech"
    return _note_new(row, _when(x.get("posted_at") or x.get("first_seen_at")), now)


def read_student_board() -> list[dict]:
    """The student jobs and internships for which English is enough, new since the last read."""
    REPORT.pop(BOARD, None)
    if _switched_off("JOBHUNTER_STUDENT_BOARD"):
        print(f"  [{BOARD}] switched off (JOBHUNTER_STUDENT_BOARD)")
        return []
    now, until = sweep.run_start(), time.monotonic() + _SECONDS
    since = _since(f"board|{BOARD}|english".lower(), now)
    url: str = BOARD_API
    params: dict | None = {"ref": CLIENT, "language": "en", "limit": 300,
                           "since": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    rows, requests, done, status, followed = [], 0, False, None, set()
    while requests < _MAX_PAGES and time.monotonic() < until:
        if requests:
            time.sleep(1.0)                          # it allows 60 requests a minute
        data, status = _ask(url, params, until)
        requests += 1
        found = data.get("data") if data else None
        if not isinstance(found, list):
            break
        made, readable = _rows(found, lambda x: board_row(x, now), BOARD)
        rows += made
        if not readable:
            status = "ads that could not be read"
            break
        links = data.get("links")
        following = links.get("next") if isinstance(links, dict) else None
        if not found or not following:
            done = True
            break
        url, params = urllib.parse.urljoin(BOARD_API, str(following)), None      # the link carries the filters
        if not url.startswith(BOARD_API) or url in followed:
            status = "a link that leads elsewhere"
            break
        followed.add(url)
    if done and rows:
        scrapers._board_read("scrape_student_board", BOARD, "english", [])
    REPORT[BOARD] = {"rows": len(rows), "requests": requests, "read_to_the_end": done}
    print(f"  [{BOARD}] {len(rows)} student jobs and internships for which English is enough, in {requests} requests"
          + ("" if done else f" (cut short: {status})"))
    return rows


# -- The open list of entry jobs ------------------------------------------------------------
_ENTRY_DAYS = 21             # older ones have been in the file for weeks


def entry_row(x: dict, now: datetime) -> dict | None:
    """A job row from one role of the list; None outside Germany, for an old one, and for
    the ones it has from Adzuna, which the pipeline reads itself."""
    title, link = " ".join(str(x.get("title") or "").split()), str(x.get("raw_url") or "")
    place = " ".join(str(x.get("location") or "").split())
    posted = _when(x.get("posted"))
    if (not title or not link.startswith("http") or x.get("source") == "adzuna"
            or not re.search(r"germany|deutschland", place, re.IGNORECASE)
            or (posted is not None and now - posted > timedelta(days=_ENTRY_DAYS))):
        return None
    row = scrapers.job(title=title, company=str(x.get("company") or ""), location=place, url=link, source=ENTRY,
                       posted_at=str(x.get("posted") or ""))
    row["_stub"] = True                              # its text stands on the employer's page
    return row


def read_entry_list() -> list[dict]:
    """The roles in Germany that the list holds."""
    REPORT.pop(ENTRY, None)
    if _switched_off("JOBHUNTER_ENTRY_LIST"):
        print(f"  [{ENTRY}] switched off (JOBHUNTER_ENTRY_LIST)")
        return []
    now = sweep.run_start()
    data, status = _ask(ENTRY_FILE, None, time.monotonic() + 90)
    roles = data.get("roles") if data else None
    if not isinstance(roles, list):
        print(f"  [{ENTRY}] could not be read ({status})")
        return []
    rows, readable = _rows([r for r in roles if isinstance(r, dict)], lambda x: entry_row(x, now), ENTRY)
    if rows and readable:
        scrapers._board_read("scrape_entry_list", ENTRY, "all", rows)
    REPORT[ENTRY] = {"rows": len(rows), "roles": len(roles)}
    print(f"  [{ENTRY}] {len(rows)} jobs in Germany of the last {_ENTRY_DAYS} days among {len(roles)} in the list")
    return rows
