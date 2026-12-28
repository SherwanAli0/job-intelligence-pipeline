"""
scrapers.py - pulls jobs from all configured sources.

Sources:
  1. JobSpy       → LinkedIn + Indeed (reliable, no Glassdoor - Cloudflare blocked)
  2. Arbeitnow    → free JSON API, English-language jobs, Germany-focused
  3. Remotive     → free JSON API, remote jobs worldwide
  4. Arbeitsagentur → official German employment agency API
  5. Workday      → BMW, Siemens, Bosch, SAP, Telekom, Zalando, etc.
  6. SuccessFactors → VW, Adidas, Porsche, E.ON, etc.
  7. Greenhouse   → Zalando, DeepL, Delivery Hero, N26, etc.
  8. Lever        → HelloFresh, etc.
  9. Company pages → direct career pages (GIZ, Bosch, BMW, etc.)
 10. Brave Search → official web search API (finds jobs across the whole web)
 11. DuckDuckGo   → fallback web search
"""

import hashlib
import html as _html
import json
import os
import re
import threading
import time
import traceback
import urllib.parse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import requests
from bs4 import BeautifulSoup

import evidence as _evidence

# -- Concurrent board fetching ------------------------------------------------
# The ATS scrapers fetch 300+ company boards, and almost all of that time is
# spent waiting on the network rather than doing work: sequentially, one full
# scrape took 36 minutes, which exceeds AWS Lambda's 15-minute ceiling.
# Fetching boards in parallel removes the waiting without changing what is
# collected.
#
# Set JOBHUNTER_SCRAPE_WORKERS=1 to restore the exact sequential behaviour -
# that switch is what makes an A/B comparison of the two modes possible, and
# it is the escape hatch if a provider ever starts rate-limiting.
#
# Deliberately NOT parallelised: JobSpy (LinkedIn/Indeed self-throttle and are
# IP-reputation sensitive), the Brave/DuckDuckGo web searches (Brave's free
# tier allows one query per second), and the Arbeitsagentur detail enrichment.
SCRAPE_WORKERS = max(1, int(os.environ.get("JOBHUNTER_SCRAPE_WORKERS", "6")))

# Per-scraper wall time from the last scrape_all(), for the run-stats record.
SCRAPER_TIMINGS: dict[str, float] = {}

# -- Per-scraper timeout ------------------------------------------------------
# Observed live: after several full scrapes in one evening, LinkedIn/Indeed
# began rate-limiting and JobSpy retried silently forever. Both a local run and
# a Fargate task sat at the same line for over 20 minutes with no output and no
# error. Without a timeout, one throttled source stalls the whole run - on
# Fargate that means paying for a container that will never deliver a digest.
#
# The scraper runs on a daemon thread we can abandon: Python cannot kill a
# thread, but a daemon does not block process exit, and the run continues with
# every other source. Losing one source's jobs beats losing the entire digest.
SCRAPER_TIMEOUT_SECONDS = int(os.environ.get("JOBHUNTER_SCRAPER_TIMEOUT", "600"))

# -- Background sources -------------------------------------------------------
# Some sources are slow for reasons we cannot fix: LinkedIn/Indeed (via JobSpy)
# and the DuckDuckGo web search both self-throttle deliberately, and going
# faster risks being blocked outright. Measured on Fargate: jobspy 600s+ and
# web_search 428s, together more than half of a 27-minute scrape.
#
# Running them sequentially means the whole pipeline waits on sources that are
# only ~5% of the jobs. Instead they are STARTED FIRST and collected at the
# end, so their unavoidable slowness overlaps the ~15 minutes of ATS scraping
# that has to happen anyway. Same jobs, roughly a third less wall time.
_BACKGROUND_SCRAPERS = {"scrape_jobspy", "scrape_web_search",
                        # 2026-11-17: LinkedIn has its own paced lane, and python-jobspy
                        # then runs for Indeed alone (see scrape_linkedin).
                        "scrape_indeed", "scrape_linkedin",
                        # 2026-12-04: each web-search request takes a minute or more.
                        "scrape_claude_web_search"}

# How long to wait for a background source once everything else is done. They
# have already had the full sequential scrape to work in, so this is a final
# grace period rather than the budget itself.
# 420s -> 900s on 2026-10-04: JobSpy now runs EVERY query on the one daily run
# (see _jobspy_active_queries), and a 21-query slice was already taking 23-29
# minutes. The extra grace costs at most eight minutes of Fargate time.
BACKGROUND_JOIN_SECONDS = int(os.environ.get("JOBHUNTER_BACKGROUND_JOIN", "1800"))   # 900 -> 1800 on 2026-10-14: 20 full-time queries joined the 42 student ones


def _start_scraper(scraper):
    """Start a scraper on a daemon thread and return (name, box, thread)."""
    import threading

    box: dict = {"jobs": [], "t0": time.time()}

    def _target():
        try:
            box["jobs"] = scraper() or []
        except Exception:
            box["failed"] = True
            traceback.print_exc()

    t = threading.Thread(target=_target, daemon=True, name=scraper.__name__)
    t.start()
    return scraper.__name__, box, t


# Scrapers that blew the timeout, kept so their results can be collected if
# they finish while the remaining sources are still running. Observed live: a
# throttled JobSpy timed out at 420s, then completed with 696 real jobs while
# later scrapers ran for another 20 minutes - those jobs were simply thrown
# away. The thread is already running and already paid for; discarding a
# completed result is pure waste.
_PENDING_SCRAPERS: list = []

# Jobs JobSpy has collected so far this run. Read by the timeout handler so a
# slow LinkedIn scrape yields partial results instead of nothing at all.
_JOBSPY_PARTIAL: list = []
# The same for the LinkedIn guest search (2026-11-13): it hit its 600 s limit
# in 6 of 20 runs, and on a timeout its jobs came back only if the thread
# finished within the late grace period.
_LI_GUEST_PARTIAL: list = []
# The same for the paced LinkedIn lane (scrape_linkedin).
_LI_SWEEP_PARTIAL: list = []
# ...and for the web search (web_search.py, 2026-12-04): its rows are paid for.
_WEB_SEARCH_PARTIAL: list = []
_PARTIAL_BUFFERS = {"scrape_jobspy": _JOBSPY_PARTIAL, "scrape_indeed": _JOBSPY_PARTIAL,
                    "scrape_linkedin_guest": _LI_GUEST_PARTIAL,
                    "scrape_linkedin": _LI_SWEEP_PARTIAL,
                    "scrape_claude_web_search": _WEB_SEARCH_PARTIAL}
# Scrapers whose unfinished result was taken as it stood. A scraper that
# keeps a record of what it read to the end (scrape_linkedin, sweep.py) must
# not write that record once it is in here: what it reads after the snapshot
# reaches nobody.
_ABANDONED: set = set()


def _salvage_background(name: str) -> list[dict]:
    """What a still-running background scraper has accumulated so far.

    Snapshot, not handoff: the thread may still be appending, so copy under
    the GIL and let the daemon die with the process. JobSpy and the LinkedIn
    lanes publish partial progress; anything else returns empty. The name is
    noted first, so the scraper can see that it was cut off (_ABANDONED)."""
    _ABANDONED.add(name)
    return list(_PARTIAL_BUFFERS.get(name, []))
# [fetched, needed, skipped_on_title] accumulated across per-query enrichment
_JOBSPY_DESC_STATS: list = [0, 0, 0]


def _run_scraper_guarded(scraper) -> tuple[list, bool]:
    """Run one scraper with a wall-clock limit. Returns (jobs, timed_out)."""
    import threading

    box: dict = {"jobs": [], "t0": time.time()}

    def _target():
        try:
            box["jobs"] = scraper() or []
        except Exception:
            traceback.print_exc()

    t = threading.Thread(target=_target, daemon=True, name=scraper.__name__)
    t.start()
    t.join(SCRAPER_TIMEOUT_SECONDS)
    if t.is_alive():
        # Keep whatever the scraper has accumulated so far. A timeout used to
        # discard everything: six runs of history show LinkedIn/Indeed
        # returning either ~380 jobs or exactly 0, never anything between,
        # because a slow run lost the lot. Partial results are worth far more
        # than none - they still get filtered and scored like any other job.
        partial = _salvage_background(scraper.__name__)
        if partial:
            print(f"  [{scraper.__name__}] timed out \u2014 keeping {len(partial)} "
                  f"jobs collected so far, still watching for the rest")
        _PENDING_SCRAPERS.append((scraper.__name__, box, t))
        return partial, True
    return box["jobs"], False


def _recover_late_scrapers(grace_seconds: int = 300) -> list[dict]:
    """Collect results from timed-out scrapers that have since finished."""
    recovered: list[dict] = []
    for name, box, t in _PENDING_SCRAPERS:
        t.join(grace_seconds if t.is_alive() else 0)
        took = round(time.time() - box.get("t0", time.time()), 1)
        if not t.is_alive() and box["jobs"]:
            print(f"  [{name}] finished late \u2014 recovering {len(box['jobs'])} jobs")
            recovered.extend(box["jobs"])
            _boards_done(name)
            SCRAPER_TIMINGS[name + " (late)"] = took
        else:
            # Hung, or died with an exception after the timeout: whatever it
            # published so far is still real jobs (ids already returned at the
            # timeout are removed by scrape_all's id dedup).
            partial = _salvage_background(name)
            state = "still hung after the grace period" if t.is_alive() else "ended without a result"
            if partial:
                print(f"  [{name}] {state} \u2014 keeping {len(partial)} jobs it had collected")
                recovered.extend(partial)
            else:
                print(f"  [{name}] {state} \u2014 permanently skipped")
            SCRAPER_TIMINGS[name + " (late)"] = took
    _PENDING_SCRAPERS.clear()
    return recovered


def _parallel_collect(items: list, fetch_one, label: str = "",
                      workers: int | None = None) -> list[dict]:
    """
    Map fetch_one over items and concatenate the resulting lists.

    Order is preserved exactly as in the sequential version (ThreadPoolExecutor
    .map yields results in input order), so downstream cross-source dedup -
    which keeps the FIRST occurrence of a duplicate - behaves identically.

    fetch_one must swallow its own exceptions and return a list; one dead board
    must never take down the rest of the batch.

    `workers` overrides SCRAPE_WORKERS for this one call (a slow lane for a
    host that drops concurrent requests). Never lower the module global for
    that: calls overlap across threads and a save/restore of a shared global
    can leave it stuck at the lower value for the rest of the run.
    """
    n = SCRAPE_WORKERS if workers is None else workers
    if n <= 1 or len(items) <= 1:
        out = []
        for item in items:
            out.extend(fetch_one(item) or [])
        return out

    with ThreadPoolExecutor(max_workers=n) as pool:
        batches = list(pool.map(fetch_one, items))
    out = []
    for batch in batches:
        out.extend(batch or [])
    return out

from config import max_posting_age_hours as _max_age_hours
from config import (
    GREENHOUSE_SLUGS,
    LEVER_SLUGS,
    LOCATION,
    SEARCH_QUERIES,
)

# COMPANY_PAGES is restored per "attempt everything, tolerate errors"
# policy. Import lazily so the file loads even on an older config.
try:
    from config import COMPANY_PAGES
except ImportError:
    COMPANY_PAGES: list[dict] = []

# These are imported lazily below to allow config.py to define them after the
# first import; not strictly necessary but defensive against load order issues.
try:
    from config import PERSONIO_SLUGS
except ImportError:
    PERSONIO_SLUGS: list[str] = []
try:
    from config import SMARTRECRUITERS_SLUGS
except ImportError:
    SMARTRECRUITERS_SLUGS: list[str] = []
try:
    from config import WORKDAY_CXS_TENANTS
except ImportError:
    WORKDAY_CXS_TENANTS: list[tuple[str, str, str]] = []
try:
    from config import ASHBY_SLUGS
except ImportError:
    ASHBY_SLUGS: list[str] = []
try:
    from config import RECRUITEE_SLUGS
except ImportError:
    RECRUITEE_SLUGS: list[str] = []

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}


# -- robots.txt guard (2026-11-13) --------------------------------------------
# Every request in this module goes through _guarded_get / _guarded_post. A
# documented public job API (governed by its own documentation and terms) is
# exempt; every other address is checked against the host's robots.txt with
# the rules in robots.py, and a disallowed one is not requested at all. The
# audit that led here (13 Nov 2026): /services/rss/job/ was disallowed on all
# 13 CSB employer sites, XING disallows its GraphQL search, service.bund.de its
# job search. python-jobspy and duckduckgo_search make their own requests.
import robots as _robots

_robots.FETCH_HEADERS = HEADERS

_ROBOTS_API_PREFIXES = (
    "https://boards-api.greenhouse.io/", "https://api.lever.co/", "https://api.ashbyhq.com/",
    "https://api.smartrecruiters.com/", "https://rest.arbeitsagentur.de/", "https://api.adzuna.com/",
    "https://www.arbeitnow.com/api/", "https://remotive.com/api/", "https://jobicy.com/api/",
    "https://apply.workable.com/api/", "https://api.search.brave.com/", "https://hn.algolia.com/api/",
)
_ROBOTS_API_RE = re.compile(r"^https://[^/]+\.(?:jobs\.personio\.(?:de|com)/xml|recruitee\.com/api/)")


class _RobotsBlocked:
    """Stand-in response for an address robots.txt disallows: callers see a
    failed request (status 451) with an empty body and never reach the host."""
    status_code = 451
    text = ""
    content = b""
    reason = "disallowed by robots.txt"

    def __init__(self, url: str = ""):
        self.url = url
        self.headers: dict = {}

    def json(self):
        return {}

    def raise_for_status(self):
        raise requests.HTTPError(f"robots.txt disallows {self.url}")


def _robots_exempt(url: str) -> bool:
    url = url or ""
    return url.startswith(_ROBOTS_API_PREFIXES) or bool(_ROBOTS_API_RE.match(url))


def _robots_full_url(url: str, params) -> str:
    if not params:
        return url
    try:
        return requests.Request("GET", url, params=params).prepare().url or url
    except Exception:
        return url


_PAGE_STATUS = threading.local()       # .code: what the last page asked in this thread was answered


def _guarded_get(url, *args, **kwargs):
    _PAGE_STATUS.code = None
    if not _robots_exempt(url) and not _robots.allowed(_robots_full_url(url, kwargs.get("params"))):
        return _RobotsBlocked(url)
    r = requests.get(url, *args, **kwargs)
    _PAGE_STATUS.code = getattr(r, "status_code", None)
    return r


def _guarded_post(url, *args, **kwargs):
    if not _robots_exempt(url) and not _robots.allowed(url):
        return _RobotsBlocked(url)
    return requests.post(url, *args, **kwargs)


# Body-fetch outcomes per host for this run (fix list item 9): which hosts
# fail, and why, instead of one "70/108 fetched" number.
_BODY_LOCK = threading.Lock()
_BODY_OUTCOMES: dict = {}


def _body_note(url: str, outcome: str) -> None:
    host = urllib.parse.urlsplit(url or "").netloc.lower() or "?"
    with _BODY_LOCK:
        _BODY_OUTCOMES.setdefault(host, Counter())[outcome] += 1


def body_fetch_report(top: int = 8) -> str:
    """'host failed/tried (reasons)' for the hosts with the most failures."""
    with _BODY_LOCK:
        rows = []
        for host, c in _BODY_OUTCOMES.items():
            failed = sum(v for k, v in c.items() if k != "ok")
            if failed:
                why = ", ".join(f"{k} {v}" for k, v in c.most_common() if k != "ok")
                rows.append((failed, f"{host} {failed}/{sum(c.values())} ({why})"))
    rows.sort(key=lambda r: -r[0])
    return "; ".join(r for _, r in rows[:top])


# -- Refusals in this run (2026-12-09) ----------------------------------------------
# The owner's rule: a site that refuses is waited out or left alone, never asked
# again at once. From 4 to 9 December the Workday reader asked an employer's next
# single ad 0.15 s after a refusal (10,459 refused single-ad requests in 62 runs),
# and the later text fetch (main._fill_missing_bodies) asked a refused page again
# 2 s later, also on hosts that had refused earlier in the run. A host that
# answers 429, 451 or 503 (LinkedIn also 403 and 999, as in its lane) is now noted
# for the run: the Workday reader asks none of that employer's single ads again
# (_wd_refuse) and the later text fetch asks that host nothing more, nor a host
# the Workday reader found refusing. Their rows go on without text to the retry
# path, which keeps their count (main._body_retry_update). Nothing waits in a
# loop and nothing is asked faster to make up for it.
# JOBHUNTER_REFUSALS_LEFT_ALONE=off restores the old behaviour.
_REFUSALS = (429, 451, 503)
_TEXT_REFUSED: set = set()          # hosts that refused the later text fetch in this run
_TEXT_ASKING = threading.local()    # .on while a worker of the later text fetch asks one page


def refusals_left_alone() -> bool:
    return os.environ.get("JOBHUNTER_REFUSALS_LEFT_ALONE", "on").strip().lower() != "off"


def _url_host(url: str) -> str:
    return urllib.parse.urlsplit(url or "").netloc.lower()


def _is_refusal(url: str, status) -> bool:
    return status in _REFUSALS or (status in _LI_REFUSED and "linkedin.com" in _url_host(url))


def _text_refuse(url: str) -> None:
    with _BODY_LOCK:
        _TEXT_REFUSED.add(_url_host(url))


def _text_refused(url: str) -> bool:
    """Has the host of `url` refused in this run: the later text fetch, or the Workday reader?"""
    host = _url_host(url)
    with _BODY_LOCK:
        if host in _TEXT_REFUSED:
            return True
    return _wd_refused_run(host)


def refused_hosts() -> set:
    """The hosts that refused in this run (main._body_retry_update: their ads were not asked)."""
    with _BODY_LOCK:
        hosts = set(_TEXT_REFUSED)
    with _WD_STATS_LOCK:
        return hosts | _WD_REFUSED_RUN


# -- What a page fetch was answered, and a second ask after a refusal (2026-12-09, follow-up) --
# Every caller of _fetch_full_description outside the later text fetch (JobSpy's
# Indeed pages, the Brave and DuckDuckGo page reads, the web search's page reads,
# the LinkedIn guest search) still asked a refused page again two seconds later.
# A refused page (429, 451, 503; LinkedIn also 403 and 999) is now not asked again
# at once by any caller: its row goes on without the text, the later text fetch
# asks it again under its own rules, and a row still without text is kept for the
# next runs (main._body_retry_rows). A 500, 502 or 504 keeps its one paced second
# ask: it is no refusal. What the last request of a fetch was answered is kept for
# the caller on its own thread, and the later text fetch sets how many requests a
# page may still take (_ask_take). JOBHUNTER_REFUSED_PAGE_LATER=off asks a refused
# page again after two seconds, as before; JOBHUNTER_REFUSALS_LEFT_ALONE=off turns
# this off with the rest.
_PAGE_ANSWER = threading.local()    # .refused, .retry_after, .requests of this thread's last page fetch


def refused_page_later() -> bool:
    return (refusals_left_alone()
            and os.environ.get("JOBHUNTER_REFUSED_PAGE_LATER", "on").strip().lower() != "off")


def _answer_reset() -> None:
    _PAGE_ANSWER.refused, _PAGE_ANSWER.retry_after, _PAGE_ANSWER.requests = False, None, 0
    _PAGE_ANSWER.status, _PAGE_ANSWER.statuses = None, []


def _ask_take() -> bool:
    """May this page fetch send one more request? Counts it. Only the later text
    fetch sets a limit (_TEXT_ASKING.left): a page is never asked more often than
    the fetch of before asked it."""
    left = getattr(_TEXT_ASKING, "left", None)
    if left is not None:
        if left <= 0:
            return False
        _TEXT_ASKING.left = left - 1
    _PAGE_ANSWER.requests = (getattr(_PAGE_ANSWER, "requests", 0) or 0) + 1
    return True


def _ask_left() -> bool:
    """Has this page fetch a request left (without taking it)?"""
    left = getattr(_TEXT_ASKING, "left", None)
    return left is None or left > 0


def _host_quiet() -> bool:
    """Has the later text fetch's host stayed without a refusal since this ask
    began? Always yes outside the later text fetch."""
    quiet = getattr(_TEXT_ASKING, "quiet", None)
    try:
        return True if quiet is None else bool(quiet())
    except Exception:
        return False


def _retry_after(r):
    """The seconds a Retry-After header asks for (a number or an HTTP date), or None."""
    try:
        raw = (getattr(r, "headers", None) or {}).get("Retry-After")
    except Exception:
        return None
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        pass
    try:
        from datetime import datetime, timezone
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(str(raw).strip())
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return None


def _answer_note(url: str, r) -> None:
    """Keep what this request was answered, for the caller of the page fetch."""
    status = getattr(r, "status_code", None)
    refused = _is_refusal(url, status)
    _PAGE_ANSWER.status = status
    _PAGE_ANSWER.refused = refused
    _PAGE_ANSWER.retry_after = _retry_after(r) if refused else None
    _answer_step(status)


def _answer_step(outcome) -> None:
    """One more outcome of this page fetch, in turn: a status, "error" or "robots"."""
    steps = getattr(_PAGE_ANSWER, "statuses", None)
    if steps is None:
        steps = _PAGE_ANSWER.statuses = []
    steps.append(outcome)


# -- Boards that were read as a whole (2026-11-17) -------------------------------
# Greenhouse, Lever, Ashby, Personio, Recruitee, Workable, Teamtailor and
# Breezy hand over a company's whole list of open jobs in one answer. A job this run sees for the first time on
# such a board, when an earlier run has read the board, is new THERE, whatever
# date it prints (a re-opened ad keeps its first date, some boards print the
# day the requisition was created). The freshness rule used to drop it for
# that date (owner, 2026-11-17, on such ads: "keep them").
#
# A scraper names each board it read and tags the board's rows with it; when
# the scraper's result has been taken, scrape_all passes the boards on to
# sweep.py, which keeps the time of the read. main._new_on_a_read_board does
# the rest. A board whose answer held no job at all is not named: an answer
# with nothing in it does not show that the board was read.
_BOARDS_READ: dict = {}          # scraper name -> {board key: numbers to keep with the mark}
_BOARDS_LOCK = threading.Lock()


def _board_read(scraper: str, source: str, board: str, rows: list[dict], **numbers) -> list[dict]:
    """Note that `board` was read by `scraper`, and tag its rows. Returns the rows."""
    key = f"board|{source}|{board}".lower()
    for row in rows:
        row["_board"] = key
    with _BOARDS_LOCK:
        _BOARDS_READ.setdefault(scraper, {})[key] = numbers
    return rows


def _boards_done(scraper: str) -> None:
    """The scraper's result has been taken: its boards count as read in this run."""
    with _BOARDS_LOCK:
        boards = _BOARDS_READ.pop(scraper, {})
    if not boards:
        return
    import sweep
    for key, numbers in boards.items():
        sweep.record(key, True, 24, "read", **numbers)


# -- Ad pages an earlier run has read (2026-12-28) --------------------------------
# Some boards give a list of links, and each ad is a page of its own. Their readers opened
# the first 60 to 150 links of the list in every run, the same ones again and again. In 28 to
# 30 of 30 runs Fraunhofer stood at its 120 and EY, Vodafone and Lufthansa at their 60, while
# they listed 235, 126, 169 and 71. Some lists move, so that each ad comes by once
# (Fraunhofer's others had all been seen on earlier days). Others do not: of the next 300 ads
# of EY, Vodafone, Deloitte and Zurich 154 had never been seen, and nothing said so.
# Now a page that a delivered run has read is not opened again as long as it is listed, and
# the limit is for new pages. What does not fit follows in the next run.
#
# A page counts as read once its ad is marked as seen: main.node_persist writes it to
# seen_jobs beside the ad's id, so an ad that waits for its text or a score is opened again.
# A page that answers without an ad (an expired one: 71 of the first 150 at Absolventa) is
# asked once more, behind the new ones, and then left alone. One that was refused, or did not
# answer, is asked again until it does, behind the new ones too. A site none of whose new pages gives an ad
# has changed or refuses: nothing is noted, and it counts as silent for the dead-source alarm.
# JOBHUNTER_PAGE_MEMORY=off opens the first ones of the list in every run, as before.
PAGES_BEFORE: dict[str, set] = {}      # source -> pages listed now that an earlier run read
PAGES_EMPTY: dict[str, set] = {}       # source -> marks of the pages that gave no ad in this run
PAGE_OF_ROW: dict[str, str] = {}       # id of a row made in this run -> its page
_PAGES_BROKEN = 5                      # so many new pages without one ad: the site has changed


def _page_id(url: str, kind: str = "page") -> str:
    return f"{kind}-" + hashlib.md5((url or "").encode()).hexdigest()


def _page_memory_on() -> bool:
    return os.environ.get("JOBHUNTER_PAGE_MEMORY", "on").strip().lower() != "off"


def _pages_to_read(source: str, urls: list[str], cap: int) -> list[str]:
    """The pages of `urls` to open in this run, in their order: those no earlier run has
    read, at most `cap`. One that gave no ad last time comes after the others, so that pages
    which always fail never keep the ones behind them from being read."""
    if not _page_memory_on():
        return urls[:cap]
    before = {_page_id(u) for u in urls} & set(KNOWN_JOB_IDS)
    if before:
        PAGES_BEFORE.setdefault(source, set()).update(before)
    new = sorted((u for u in urls if _page_id(u) not in before),
                 key=lambda u: _page_id(u, "void") in KNOWN_JOB_IDS or _page_id(u, "late") in KNOWN_JOB_IDS)
    if len(new) > cap:
        print(f"  [{source}] {len(new)} pages not read before: {cap} now, the others in the next runs")
    return new[:cap]


def _read_pages(source: str, urls: list[str], fetch_one, workers: int | None = None) -> list[dict]:
    """The rows of these pages, each remembered with its page, and the pages without one."""
    empty: list[str] = []                # answered, and no ad on it
    silent: list[str] = []               # refused, or no answer

    def one(url: str) -> list[dict]:
        rows = fetch_one(url)
        for row in rows:
            PAGE_OF_ROW[row["id"]] = _page_id(url)
        if not rows and getattr(_PAGE_STATUS, "code", None) in (200, 404, 410):
            empty.append(url)
        elif not rows:
            silent.append(url)
        return rows

    out = _parallel_collect(urls, one, source, **({"workers": workers} if workers else {}))
    if not _page_memory_on():
        return out
    if silent:
        PAGES_EMPTY.setdefault(source, set()).update(_page_id(u, "late") for u in silent)
    again = {u for u in empty if _page_id(u, "void") in KNOWN_JOB_IDS}      # empty for the second time
    if out:
        PAGES_EMPTY.setdefault(source, set()).update(
            _page_id(u) if u in again else _page_id(u, "void") for u in empty)
    elif len(empty) - len(again) + len(silent) >= _PAGES_BROKEN:
        PAGES_BEFORE.pop(source, None)
    return out


# -- One test of titles for every reader (2026-12-28) -------------------------------
# Several readers decided by short word lists of their own which ads are worth a look. Those
# lists knew "data" and "software" but not "IT", "Digitalisierung", "SAP", "Cyber" or
# "Engineer": Arbeitnow's dropped 35 of 46 student, internship and beginner titles that name
# tech work, XING's 144 of 393 in two days, Stellenwerk's 15 of 73. Now a title that main's
# own test ranks as one of those (main._text_rank 0 or 1) is taken too; the words of each
# reader still count. JOBHUNTER_TITLE_TEST=off: those words alone.
def _wanted_title(title: str) -> bool:
    if TEXT_RANK is None or os.environ.get("JOBHUNTER_TITLE_TEST", "on").strip().lower() == "off":
        return False
    return _li_rank(title) <= 1


def _slug_words(url: str) -> str:
    """The last part of an address as words: '.../werkstudent-it-support-123.html'."""
    last = urllib.parse.unquote((url or "").rstrip("/").rsplit("/", 1)[-1])
    return " ".join(re.sub(r"\.html?$", "", last).replace("-", " ").replace("_", " ").split())


# -- helpers --------------------------------------------------------------------

def make_id(url: str, title: str, company: str) -> str:
    raw = f"{url}{title}{company}".lower()
    return hashlib.md5(raw.encode()).hexdigest()


# Soft hyphens and zero-width characters. Some boards deliver titles with a
# soft hyphen after every syllable ("Soft|wa|re|ent|wick|ler:in", each bar one), which no
# title pattern matches: such a row failed every keyword test unread.
_RE_INVISIBLE = re.compile("[" + "".join(map(chr, (0xAD, 0x200B, 0x200C, 0x2060, 0xFEFF))) + "]")


def _visible(value):
    return _RE_INVISIBLE.sub("", value) if isinstance(value, str) else value


def job(title, company, location, url, source, description="", posted_at="",
        apply_url="", contact="", salary=""):
    title, company, location, description = (_visible(title), _visible(company),
                                             _visible(location), _visible(description))
    return {
        "id": make_id(url, title, company),
        "title": title,
        "company": company,
        "location": location,
        "url": url,
        "source": source,
        "description": description[:5000],  # cap size - must be long enough that the requirements section isn't lost behind a verbose intro
        "posted_at": posted_at,  # ISO 8601 string, empty if source doesn't expose it
        # -- Enrichment fields (additive; empty when the source doesn't expose them) --
        "apply_url": apply_url,   # direct "apply on company site" link (skips the board relay)
        "contact":   contact,     # named contact / email / phone pulled from the ad body
        "salary":    salary,      # salary band string, e.g. "50,000-60,000 €"
        "score": 0,
        "reason": "",
    }


# -- 1. JobSpy (LinkedIn + Indeed + Google Jobs) -------------------------------

def _jobspy_active_queries() -> list[str]:
    """
    Every query, every run, interleaved by employment form.

    This used to return HALF the list, chosen by the UTC hour, so that two
    daily runs covered everything between them. The afternoon run was switched
    off on 2026-08-18 and the split was never removed: the 10:00 run always
    drew slice A, and every internship and part-time query sat in slice B.
    Production printed "query slice A (1-21) of 42" on every run for six
    weeks, so Indeed and JobSpy-LinkedIn were never once asked for an
    internship or a part-time role.

    The order is round-robin across the three forms (student, internship,
    part-time). JobSpy is time-boxed and salvages whatever finished, so a slow
    LinkedIn day now costs depth on every form equally instead of erasing
    whichever form happened to be listed last.
    """
    order = _queries_by_form()
    print(f"  [JobSpy] all {len(order)} queries, interleaved by form "
          f"(student / internship / part-time / full-time)")
    return order


def _queries_by_form() -> list[str]:
    """config.SEARCH_QUERIES, one form after the other in turn (see above)."""
    groups: dict[str, list[str]] = {"student": [], "intern": [], "part": [], "full": []}
    for q in SEARCH_QUERIES:
        ql = q.lower()
        if "teilzeit" in ql or "part-time" in ql or "part time" in ql:
            groups["part"].append(q)
        elif re.search(r"praktik|praxissemester|intern", ql):
            groups["intern"].append(q)
        elif re.search(r"werkstudent|working student|studentische|hiwi|hilfskraft|student", ql):
            groups["student"].append(q)
        else:
            groups["full"].append(q)                 # junior / entry level / remote ...
    lanes = [groups["student"], groups["intern"], groups["part"], groups["full"]]
    order: list[str] = []
    while any(lanes):
        for lane in lanes:
            if lane:
                order.append(lane.pop(0))
    return order


# Phase two of JobSpy scraping: fetch full descriptions, in parallel, only for
# postings whose title could plausibly survive the filter chain.
#
# Why this exists: fetching every description inline (JobSpy's
# linkedin_fetch_description) cost one request per posting and pushed the
# scraper past its timeout, at which point the run discarded ALL LinkedIn and
# Indeed jobs. Measured across six runs, it was binary - finish under the
# timeout and get ~380 jobs, exceed it and get 0.
#
# Descriptions are not optional: without them the filters cannot see the
# requirements section, which is exactly what let "4+ years" and German-C1
# roles into the digest for weeks. So the fix is to fetch fewer of them, not
# to stop fetching.
_JOBSPY_DESC_WORKERS = 6      # polite concurrency against one host
_JOBSPY_DESC_CAP = 700        # hard ceiling on requests per run
_LINKEDIN_SLOW_LANE_WORKERS = 2   # LinkedIn drops concurrent description fetches


def _enrich_jobspy_descriptions(jobs: list[dict], quiet: bool = False,
                                screen_titles: bool = True, stats: list | None = None,
                                linkedin_workers: int | None = None,
                                linkedin_pause: float = 0.5, once: list | None = None,
                                leave_refused: bool | None = None) -> None:
    """Fill in descriptions for title-plausible jobs. Mutates in place.

    A quiet call adds [fetched, needed, skipped on title] to `stats`, or to
    the JobSpy counters when no list is given.

    `linkedin_workers` and `linkedin_pause` set LinkedIn's slow lane for one
    call: the LinkedIn lane fetches one at a time with its own pause. With
    `once` a LinkedIn page is asked one time and the status of its answer is
    appended (2026-12-04): the lane waits out a refusal as it does for a
    search page, instead of asking again one and two seconds later.

    `screen_titles=False` is for main._fill_missing_bodies: its candidates have
    already passed the employment-form filter, so a seniority word in the
    title ("Intern - Office of the Chief Data Officer", "Praktikum Expert
    Systems") is no reason to skip the fetch - skipping there meant the ad
    could only ever fail the language test.

    `leave_refused` (2026-12-09), by default on for that call, the later text
    fetch of a run: a refused page is not asked again at once, and a host that
    refused in this run (here, or the Workday reader) is asked nothing more; see
    "Refusals in this run" above. The call starts the run's record afresh.
    Since the follow-up of 9 December such a host is waited out instead
    (_text_fetch_waiting, JOBHUNTER_TEXT_FETCH_WAIT); a Workday employer that
    refused the reader is still asked nothing."""
    from filters import title_is_worth_fetching

    leave = ((not screen_titles) if leave_refused is None else bool(leave_refused)) and refusals_left_alone()
    wait_out = leave and once is None and text_fetch_waits()
    if leave:
        with _BODY_LOCK:
            _TEXT_REFUSED.clear()

    need, skipped_title, already = [], 0, 0
    for j in jobs:
        if len(j.get("description") or "") >= 400 and not j.get("_stub"):
            already += 1
            continue
        if screen_titles and not title_is_worth_fetching(j.get("title", "")):
            skipped_title += 1
            continue
        need.append(j)

    truncated = 0
    if len(need) > _JOBSPY_DESC_CAP:
        truncated = len(need) - _JOBSPY_DESC_CAP
        need = need[:_JOBSPY_DESC_CAP]

    def _ask(u: str) -> str:
        if not leave:
            return _fetch_full_description(u)
        if _text_refused(u):
            _body_note(u, "refused earlier in this run")
            return ""
        _TEXT_ASKING.on = True
        try:
            return _fetch_full_description(u)
        finally:
            _TEXT_ASKING.on = False

    def _fetch(j):
        url = j.get("url", "")
        if once is not None and "linkedin.com" in url:
            text = _fetch_full_description(url, once=once)
            if len(text) > len(j.get("description") or ""):
                j["description"] = text[:5000]
            return [j] if text else []
        _answer_reset()
        text = _ask(url)
        refused = bool(getattr(_PAGE_ANSWER, "refused", False)) and refused_page_later()
        if not text and "linkedin.com" in url and not (leave and _text_refused(url)) and not refused:
            # LinkedIn softly throttles bursts by serving empty pages rather
            # than a status code. One paced retry recovers most of them. Never
            # after a refusal (2026-12-09; for every caller since its follow-up).
            time.sleep(1.0)
            text = _ask(url)
        # The employer's own page, when the aggregator page gave nothing.
        direct = j.get("apply_url") or ""
        if not text and direct.startswith("http") and direct != url:
            text = _ask(direct)
        if len(text) > len(j.get("description") or ""):
            j["description"] = text[:5000]
        return [j] if text else []

    # LinkedIn drops concurrent description requests (measured: 5/5 fetched
    # sequentially, 38/200 at 6 workers), so its URLs go through a slow lane -
    # low concurrency plus pacing - while every other host keeps the full pool.
    li = [j for j in need if "linkedin.com" in (j.get("url") or "")]
    other = [j for j in need if j not in li]
    fetched = []
    if wait_out:
        fetched = _text_fetch_waiting(need)
    if other and not wait_out:
        fetched += _parallel_collect(other, _fetch, "desc")
    if li and not wait_out:
        def _fetch_paced(j):
            if not (leave and _text_refused(j.get("url") or "")):    # no pause for a page not asked
                time.sleep(linkedin_pause)
            return _fetch(j)
        fetched += _parallel_collect(li, _fetch_paced, "desc-linkedin",
                                     workers=linkedin_workers or _LINKEDIN_SLOW_LANE_WORKERS)

    if quiet:
        tally = _JOBSPY_DESC_STATS if stats is None else stats
        tally[0] += len(fetched); tally[1] += len(need)
        tally[2] += skipped_title
        return
    print(f"  [JobSpy] descriptions: {len(fetched)}/{len(need)} fetched "
          f"({skipped_title} skipped on title, {already} already had one"
          + (f", {truncated} over the {_JOBSPY_DESC_CAP} cap" if truncated else "") + ")")


# -- The later text fetch waits a refusing host out (2026-12-09, follow-up) ----------------------
# Left alone for the run after its first refusal (above), a host had none of its
# other pages asked in the later text fetch: on the task logs of 4 to 9 December
# about 197 of the 258 LinkedIn pages LinkedIn answered there came after the first
# refusal of their run. Those ads waited as ids for a source to list them again,
# which LinkedIn ads rarely do. The owner's rule lets a refusing site be waited out,
# so the text fetch now does that: after a host's first, second and third refusal it
# asks that host nothing for 60, 120 and 240 seconds (the LinkedIn lane's waits,
# _LI_WAITS; a longer Retry-After counts, up to 240), the refused page goes to the
# end of that host's queue, and the pages of other hosts go on meanwhile. The
# host's fourth refusal, the waiting budget used up, or a Retry-After longer than
# 240 seconds or than the time left (2026-12-10) leaves it alone for the run,
# as does a Workday employer that refused the reader in this run (its ads come back
# with the next list). LinkedIn pages are asked one at a time at the lane's pace: its
# pace at the end of the lane in this run, slower after a refusal and back down
# after _LI_EASE_AFTER answers, as in the lane, never under _LI_PACE. A Workday
# host, and any host once it has refused in the run, is asked one page at a time
# (2026-12-10: rows without text are kept and asked between the Workday reader's
# runs). No page is
# asked more often than the fetch of before asked it (a refused page again two
# seconds later, a LinkedIn page again a second after an empty answer): twice at
# most, a second ask is one request and so is every LinkedIn ask, a page that
# fetch never asked again (a 451 outside LinkedIn) is not asked again, a 500's
# second ask two seconds later is not made once its host has refused meanwhile,
# and the employer's own page is asked only where that fetch would have gone on
# to it (_text_old_done). The rows still without a text are kept for the next
# runs (main._body_retry_rows).
# The budget: _TEXT_WAIT_SECONDS of waiting with nothing else to ask lets one host
# wait out all three pauses (60 + 120 + 240 s) and one more host its first, and
# _TEXT_FETCH_SECONDS holds the whole text fetch, LinkedIn's pace included; pages
# not asked by then wait for the next run. The runs of 4 to 9 December took 43
# minutes at most, 40 of them the LinkedIn lane and about two the filters with the
# text fetch, so a run still ends within about an hour, an hour before the next
# two-hourly slot. JOBHUNTER_TEXT_FETCH_WAIT=off leaves a host alone after its first
# refusal, as on 9 December; JOBHUNTER_TEXT_WAIT_SECONDS and
# JOBHUNTER_TEXT_FETCH_SECONDS set the two limits.
_TEXT_LEFT_AFTER = 4          # the refusal in a run that leaves a host alone for the rest of it
_TEXT_WAIT_MAX = 240          # a longer Retry-After counts, up to this; above it the host is left alone
_TEXT_WD_GAP = 0.3            # between two pages of a Workday host, as the Workday reader pauses between list pages
_TEXT_WAIT_SECONDS = 480      # waiting with nothing else to ask, in one text fetch
_TEXT_FETCH_SECONDS = 900     # the whole text fetch, LinkedIn's pace and the waits included
_TEXT_CALLS = 2               # asks of one page in a run: the first, and one more
TEXT_FETCH_REPORT: dict = {}  # what the last text fetch waited for and left (run statistics)


def text_fetch_waits() -> bool:
    return (refusals_left_alone()
            and os.environ.get("JOBHUNTER_TEXT_FETCH_WAIT", "on").strip().lower() != "off")


def _seconds_setting(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return max(0.0, float(raw)) if raw else float(default)
    except ValueError:
        return float(default)


class _TextClock:
    """The text fetch's clock: monotonic time, plus the part of a wait that a
    sleep did not take (a test's sleep returns at once), so that a wait counts
    as passed once it has been slept."""

    def __init__(self):
        self.extra = 0.0

    def now(self) -> float:
        return time.monotonic() + self.extra

    def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        t0 = time.monotonic()
        time.sleep(seconds)
        short = seconds - (time.monotonic() - t0)
        if short > 0:
            self.extra += short


def _text_linkedin_pace() -> float:
    """The LinkedIn lane's pace at its end in this run, never under _LI_PACE; the
    slowest pace when the lane has not said (it did not run, or still runs)."""
    slowest = max(_LI_PACE, _LI_PACE_MAX)
    try:
        pace = float(LINKEDIN_REPORT.get("pace_end"))
    except (TypeError, ValueError):
        return slowest
    return min(max(pace, _LI_PACE), slowest)


def _text_wait(refusals: int, retry_after=None) -> float:
    """The pause after a host's n-th refusal: the LinkedIn lane's wait, or a
    longer Retry-After, never over _TEXT_WAIT_MAX (a host that asks for more
    is left alone for the run, 2026-12-10)."""
    base = float(_LI_WAITS[max(1, min(refusals, len(_LI_WAITS))) - 1])
    try:
        asked = float(retry_after) if retry_after is not None else 0.0
    except (TypeError, ValueError):
        asked = 0.0
    return min(float(_TEXT_WAIT_MAX), max(base, asked))


def _text_most(url: str) -> int:
    """The requests the text fetch of before could send for one page in a run."""
    if "linkedin.com" in _url_host(url):
        return 4          # the page and its 2 s second ask, twice (the ask a second after an empty page)
    if _SR_URL_RE.search(url or "") or re.search(r"xing\.com/jobs/", url or ""):
        return 3          # the API or XING request, then the page and its 2 s second ask
    return 2              # the page and its 2 s second ask


_OLD_SECOND_ASK = (429, 500, 502, 503, 504)     # the fetch of before asked these again 2 s later


def _text_old_done(url: str, steps: list) -> bool:
    """Had the fetch of before sent this page every request it would have sent,
    given these answers in turn (none with a text)? Only then did it go on to
    the employer's own page; the later text fetch does no sooner, so that page
    is never asked where the fetch of before would not have asked it."""
    a = list(steps or ())
    if "linkedin.com" in _url_host(url):
        k = 2 if a and a[0] in _OLD_SECOND_ASK else 1       # the page, its 2 s second ask
        if len(a) < k + 1:
            return False
        return len(a) >= k + 1 + (1 if a[k] in _OLD_SECOND_ASK else 0)   # the ask a second later, its 2 s ask
    if re.search(r"xing\.com/jobs/", url or ""):
        if len(a) < 2:
            return False
        return len(a) >= 2 + (1 if a[1] in _OLD_SECOND_ASK else 0)      # XING's request, the page, its 2 s ask
    if not a:
        return False
    return len(a) >= 1 + (1 if a[0] in _OLD_SECOND_ASK else 0)          # the page, its 2 s ask


def _text_ask(url: str, left: int, again: bool = False, quiet=None) -> tuple[str, dict]:
    """One ask of the later text fetch, on the worker's own thread: the text, and
    what the site answered (a refusal, its Retry-After, the requests sent). On a
    page's second ask a SmartRecruiters API that gave nothing is not asked again.
    `quiet()` says whether the page's host has refused since this ask began: a
    500's second ask two seconds later is not made once it has."""
    _answer_reset()
    _TEXT_ASKING.on, _TEXT_ASKING.left, _TEXT_ASKING.again = "wait", left, again
    _TEXT_ASKING.quiet = quiet
    try:
        text = _fetch_full_description(url) or ""
    except Exception:
        text = ""
    finally:
        _TEXT_ASKING.on, _TEXT_ASKING.left, _TEXT_ASKING.again = False, None, False
        _TEXT_ASKING.quiet = None
    return text, {"refused": bool(getattr(_PAGE_ANSWER, "refused", False)),
                  "status": getattr(_PAGE_ANSWER, "status", None),
                  "statuses": list(getattr(_PAGE_ANSWER, "statuses", None) or []),
                  "retry_after": getattr(_PAGE_ANSWER, "retry_after", None),
                  "requests": int(getattr(_PAGE_ANSWER, "requests", 0) or 0)}


def _text_fetch_waiting(need: list[dict]) -> list[dict]:
    """The later text fetch with refusing hosts waited out (see above). Fills in
    the description of each row that gets a text and marks each row
    `_text_unasked` when no request for it was answered other than with a
    refusal (main._body_retry_update then keeps its count). Returns the rows
    that got a text. Since 2026-12-11 LinkedIn first waits out what the lane
    still owed it (linkedin_handover_on)."""
    from collections import deque
    from concurrent.futures import FIRST_COMPLETED
    from concurrent.futures import wait as _wait_for

    clock = _TextClock()
    begun = clock.now()
    limit = _seconds_setting("JOBHUNTER_TEXT_FETCH_SECONDS", _TEXT_FETCH_SECONDS)
    deadline = begun + limit
    budget = _seconds_setting("JOBHUNTER_TEXT_WAIT_SECONDS", _TEXT_WAIT_SECONDS)
    workers = max(1, int(SCRAPE_WORKERS))
    pace, clean = [_text_linkedin_pace()], [0]
    hosts: dict = {}
    report = {"pages": len(need), "waits": 0, "waited_s": 0, "left_alone": {}, "time_left": 0,
              "linkedin_pace": round(pace[0], 1)}
    TEXT_FETCH_REPORT.clear()
    handover = linkedin_handover_on()    # the wait the LinkedIn lane still owed (2026-12-11)

    def host_of(url: str) -> dict:
        name = _url_host(url)
        # Every LinkedIn host name shares one entry (2026-12-10): one LinkedIn page
        # at a time at one pace, whichever name its link carries.
        key = "linkedin.com" if "linkedin.com" in name else name
        h = hosts.get(key)
        if h is None:
            li = key == "linkedin.com"
            h = hosts[key] = {"name": name, "names": {name}, "queue": deque(), "busy": 0, "refusals": 0,
                              "epoch": 0, "until": begun, "next": begun + (pace[0] if li else 0.0),
                              "left": "", "li": li, "wd": name.endswith("myworkdayjobs.com"),
                              "started": float("-inf")}
            if _wd_refused_run(name):
                h["left"] = report["left_alone"][name] = "it refused the Workday reader in this run"
            elif li and handover:
                take_over(h)
        else:
            h["names"].add(name)
            if h.get("lane_left"):
                with _BODY_LOCK:
                    _TEXT_REFUSED.add(name)          # every LinkedIn name, as when it is left alone later
        return h

    def take_over(h: dict) -> None:
        """LinkedIn's entry takes over what the lane left (2026-12-11): a lane
        that gave up leaves LinkedIn alone; the wait it still owed is waited out
        before the first LinkedIn page (or LinkedIn is left alone when that wait
        ends after this fetch's time), and LinkedIn's next refusal is the next
        step of the lane's waits."""
        owed = LINKEDIN_REPORT.get("wait_owed")
        owed = owed if isinstance(owed, dict) else {}
        # The wait still owed counts from now, when LinkedIn's entry is made, not
        # from this fetch's start (2026-12-11, after the check of that day): an
        # entry made late, when a board row goes on to its apply link on LinkedIn,
        # had LinkedIn asked before the lane's wait was over.
        now = clock.now()
        try:
            # on the lane's clock: time.monotonic, as the lane kept it
            left_s = max(0.0, float(owed["until_mono"]) - _li_clock()) if owed else 0.0
        except (KeyError, TypeError, ValueError):
            left_s = 0.0
        step = owed.get("ladder") if owed else LINKEDIN_REPORT.get("ladder_end")
        if not isinstance(step, int) or isinstance(step, bool) or step < 0:
            step = 0
        # what was still owed when this fetch began, as its first ask is counted
        report["linkedin_owed_s"] = round(min(left_s + (now - begun) if left_s else 0.0, 86400.0))
        report["linkedin_first_ask_s"] = None
        if owed.get("gave_up"):
            h["lane_left"] = True
            leave(h, f"LinkedIn refused the lane after {_LI_GIVE_UP_AFTER} waits without an answer in this run")
            return
        until = now + left_s
        if until > deadline:
            h["lane_left"] = True
            leave(h, "the wait LinkedIn was owed ends after the text fetch's time")
            return
        h["carried"] = h["refusals"] = min(step, _TEXT_LEFT_AFTER - 1)
        h["until"] = until
        h["next"] = max(until, now + pace[0])

    def onward(item: dict) -> None:
        """On from the page just ended to the employer's own page, but only where
        the fetch of before would have gone on (_text_old_done); else the row
        waits for the next run."""
        url = item["urls"][item["at"]]
        item["at"] += 1
        if item["at"] < len(item["urls"]) and not _text_old_done(url, item["steps"].get(url)):
            item["at"] = len(item["urls"])

    def place(item: dict) -> None:
        """Queue the row at the host of its next page; a row with no page left is done."""
        while item["at"] < len(item["urls"]):
            url = item["urls"][item["at"]]
            h = host_of(url)
            if not h["left"]:
                h["queue"].append(item)
                return
            _body_note(url, "refused earlier in this run")
            onward(item)

    def leave(h: dict, why: str) -> None:
        """Ask the host nothing more in this run; its queued rows go on to their next page."""
        h["left"] = report["left_alone"][h["name"]] = why
        with _BODY_LOCK:
            _TEXT_REFUSED.update(h["names"])
        queued = list(h["queue"])
        h["queue"].clear()
        for item in queued:
            _body_note(item["urls"][item["at"]], "refused earlier in this run")
            onward(item)
            place(item)
        print(f"  [Body fetch] {h['name']}: nothing more asked of it in this run ({why})")

    def eased() -> None:
        clean[0] += 1
        if pace[0] > _LI_PACE and clean[0] >= _LI_EASE_AFTER:
            pace[0], clean[0] = max(_LI_PACE, pace[0] / _LI_SLOWER), 0

    def refused(h: dict, now: float, retry_after) -> None:
        h["refusals"] += 1
        h["epoch"] += 1
        if h["li"]:
            pace[0], clean[0] = min(pace[0] * _LI_SLOWER, max(_LI_PACE, _LI_PACE_MAX)), 0
        if h["refusals"] >= _TEXT_LEFT_AFTER:
            carried = h.get("carried") or 0          # refusals taken over from the LinkedIn lane (2026-12-11)
            leave(h, f"it refused {h['refusals']} times"
                  + (f", {carried} of them in the LinkedIn lane" if carried else ""))
            return
        # A host that asks for a longer wait than this run gives (2026-12-10):
        # asked again after 240 s it would be asked before it said it may be.
        asked = retry_after if isinstance(retry_after, (int, float)) else None
        if asked is not None and (asked > _TEXT_WAIT_MAX or now + asked > deadline):
            leave(h, f"it asked to be left alone for {asked:.0f}s, longer than this run waits")
            return
        wait = _text_wait(h["refusals"], retry_after)
        h["until"] = max(h["until"], now + wait)
        report["waits"] += 1
        print(f"  [Body fetch] {h['name']} refused: nothing asked of it for {wait:.0f}s, "
              f"the refused page waits at the end of its queue")

    def can_ask(item: dict, url: str) -> bool:
        return item["calls"][url] < _TEXT_CALLS and item["made"][url] < _text_most(url)

    def slots(h: dict) -> int:
        """Pages of one host at a time: one for LinkedIn, and since 2026-12-10 one for
        a Workday host (its kept rows are asked between the reader's runs) and for a
        host that has refused in this run; the full pool for the others, as before."""
        return 1 if h["li"] or h["wd"] or h["refusals"] else workers

    def pick(now: float):
        ready = [h for h in hosts.values()
                 if h["queue"] and not h["left"] and now >= h["until"] and now >= h["next"]
                 and h["busy"] < slots(h)]
        return min(ready, key=lambda h: (h["busy"], h["started"])) if ready else None

    def start(h: dict, now: float) -> tuple:
        item = h["queue"].popleft()
        url = item["urls"][item["at"]]
        item["calls"][url] += 1
        h["busy"] += 1
        h["started"] = now
        left = _text_most(url) - item["made"][url]
        if h["li"]:
            h["next"] = float("inf")                  # one LinkedIn page at a time
            if "linkedin_first_ask_s" in report and report["linkedin_first_ask_s"] is None:
                report["linkedin_first_ask_s"] = round(now - begun, 1)    # 2026-12-11
        if h["li"] or item["calls"][url] > 1:
            left = min(left, 1)                       # every LinkedIn request at the pace; a second ask one request
        return item, url, (left, item["calls"][url] > 1), h["epoch"]

    def finish(h: dict, item: dict, url: str, epoch: int, text: str, info: dict) -> None:
        now = clock.now()
        h["busy"] -= 1
        item["made"][url] += max(1, int(info.get("requests") or 0))
        # What the page was answered, in turn (a page fetch that keeps no record
        # counts as one answer that is no refusal).
        item["steps"].setdefault(url, []).extend(
            info.get("statuses") or ([] if info.get("requests") else ["error"]))
        if h["li"]:
            h["next"] = now + pace[0]
        elif h["wd"]:
            h["next"] = now + _TEXT_WD_GAP           # 2026-12-10: not back to back
        j = item["job"]
        if text:
            item["answered"] = item["got"] = True
            if len(text) > len(j.get("description") or ""):
                j["description"] = text[:5000]
            if h["li"]:
                eased()
            return
        if info.get("refused"):
            if epoch == h["epoch"]:                   # not one already on its way when the host last refused
                refused(h, now, info.get("retry_after"))
            # Asked again only where the fetch of before asked again (a 429 or
            # 503 two seconds later, a LinkedIn page a second later): a 451
            # elsewhere waits for the next run.
            again = h["li"] or info.get("status") in (429, 503)
            if again and not h["left"] and can_ask(item, url):
                h["queue"].append(item)               # the end of that host's queue, after the pause
                return
        else:
            item["answered"] = True
            if h["li"]:
                eased()
                if can_ask(item, url):
                    h["queue"].append(item)           # an empty LinkedIn page: once more, at the pace
                    return
        onward(item)                                  # the employer's own page, when there is one
        place(item)

    items = []
    for j in need:
        url = j.get("url") or ""
        urls = [url]
        direct = j.get("apply_url") or ""
        if direct.startswith("http") and direct != url:
            urls.append(direct)
        item = {"job": j, "urls": urls, "at": 0, "calls": Counter(), "made": Counter(), "steps": {},
                "answered": False, "got": False}
        items.append(item)
        place(item)

    pool = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
    on_way: dict = {}
    waited = 0.0
    try:
        while True:
            now = clock.now()
            started = False
            while now < deadline and len(on_way) < workers:
                h = pick(now)
                if h is None:
                    break
                item, url, (left, again), epoch = start(h, now)
                started = True
                quiet = (lambda h=h, epoch=epoch: h["epoch"] == epoch)
                if pool is None:
                    finish(h, item, url, epoch, *_text_ask(url, left, again, quiet))
                    now = clock.now()
                else:
                    on_way[pool.submit(_text_ask, url, left, again, quiet)] = (h, item, url, epoch)
            if on_way:
                # Until one comes back, or until a waiting host may be asked again
                # while a worker is free.
                timeout = None
                if len(on_way) < workers and now < deadline:
                    pending = [h for h in hosts.values() if h["queue"] and not h["left"]]
                    soon = min((max(h["until"], h["next"]) for h in pending), default=None)
                    timeout = None if soon is None else min(max(0.05, soon - now), 60.0)
                done, _ = _wait_for(list(on_way), timeout=timeout, return_when=FIRST_COMPLETED)
                for fut in done:
                    h, item, url, epoch = on_way.pop(fut)
                    try:
                        text, info = fut.result()
                    except Exception:
                        text, info = "", {"refused": False, "retry_after": None, "requests": 1}
                    finish(h, item, url, epoch, text, info)
                continue
            if started:
                continue
            pending = [h for h in hosts.values() if h["queue"] and not h["left"]]
            if not pending or now >= deadline:
                break
            first = min(pending, key=lambda h: max(h["until"], h["next"]))
            delay = max(0.01, max(first["until"], first["next"]) - now)
            if now + delay > deadline:
                break
            paused = max(0.0, min(delay, first["until"] - now))
            if paused > 0 and waited + paused > budget:
                for h in pending:
                    if h["until"] > now:
                        leave(h, "the waiting budget of the text fetch was used up")
                continue
            clock.sleep(delay)
            waited += paused
    except Exception as e:
        # Never a run lost to this step: what has no text yet waits for the next run.
        print(f"  [Body fetch] the text fetch stopped early ({type(e).__name__}); "
              "the pages not read wait for the next run")
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)

    for h in hosts.values():
        for item in h["queue"]:
            _body_note(item["urls"][item["at"]], "time limit of the text fetch")
            report["time_left"] += 1
        h["queue"].clear()
    got = []
    for item in items:
        item["job"]["_text_unasked"] = not item["answered"]
        if item["got"]:
            got.append(item["job"])
    report["waited_s"] = round(waited)
    report["seconds"] = round(clock.now() - begun)
    TEXT_FETCH_REPORT.update(report)
    if report["waits"] or report["left_alone"] or report["time_left"]:
        print(f"  [Body fetch] refusals waited out: {report['waits']} pauses ({report['waited_s']}s with "
              f"nothing else to ask); left alone for the run: "
              + (", ".join(f"{name} ({why})" for name, why in report["left_alone"].items()) or "none")
              + (f"; {report['time_left']} pages not asked in the text fetch's {limit:.0f}s"
                 if report["time_left"] else ""))
    li = hosts.get("linkedin.com")
    if li is not None and (report.get("linkedin_owed_s") or li.get("carried")):
        # What the text fetch took over from the LinkedIn lane (2026-12-11).
        first = report.get("linkedin_first_ask_s")
        print(f"  [Body fetch] LinkedIn: {report.get('linkedin_owed_s') or 0}s of the lane's wait were still to run"
              + (f", {li['carried']} refusals in a row taken over" if li.get("carried") else "")
              + "; " + (f"its first page was asked {first:.0f}s after the text fetch began" if first is not None
                        else "none of its pages was asked"))
    return got


def _cell(value) -> str:
    """A dataframe cell as text. python-jobspy 1.4.0 returns None for an empty
    description, which str() turned into the literal "None"; NaN does the
    same as "nan"."""
    if value is None:
        return ""
    text = str(value)
    return "" if text.strip().lower() in ("nan", "none", "nat") else text


def _jobspy_rows_to_jobs(df, results: list[dict], seen_urls: set | None = None,
                         lock=None) -> None:
    """Convert a JobSpy dataframe into job() dicts, appending to results.

    `seen_urls` carries the URLs earlier queries already produced. The queries
    overlap heavily ("Werkstudent Data Science" / "Werkstudent Data Analyst" /
    "Working Student Data Analytics" return many of the same postings), and
    every repeated row used to cost another description fetch. Skipping them
    is what makes room for all 42 queries inside the time box."""
    for _, row in df.iterrows():
        url = _cell(row.get("job_url")) or _cell(row.get("url"))
        if not url:
            continue
        if seen_urls is not None:
            if lock is not None:
                with lock:
                    dup = url in seen_urls
                    seen_urls.add(url)
            else:
                dup = url in seen_urls
                seen_urls.add(url)
            if dup:
                continue
        posted = row.get("date_posted", "") or ""
        # job_url_direct = the "apply on company site" link JobSpy resolves -
        # applying at the ATS source (vs the LinkedIn/Indeed relay) lands in the
        # same queue earlier and isn't deprioritized as an aggregated apply.
        direct = str(row.get("job_url_direct", "") or "")
        if direct.lower() in ("nan", "none"):
            direct = ""
        results.append(job(
            title=_cell(row.get("title")),
            company=_cell(row.get("company")),
            location=_cell(row.get("location")),
            url=url,
            source=_cell(row.get("site")) or "jobspy",
            description=_cell(row.get("description")),
            posted_at=str(posted) if posted else "",
            apply_url=direct,
        ))


# Per-site progress of the current JobSpy run: site -> [queries done, total].
# Printed when the run finishes AND when a timeout salvages it, so a cut-off
# run says how much of the query list each site actually covered.
_JOBSPY_PROGRESS: dict = {}

# LinkedIn depth per query. Measured 2026-11-11: one LinkedIn query at
# results_wanted=100 takes ~45s (ten paced pages) against <1s on Indeed, so
# 62 queries needed more than the whole 54-minute scrape and the run was cut
# off with an unknown part of the list never asked. 50 results halves the
# pages; every query now gets asked instead of the first ones getting depth.
_JOBSPY_LINKEDIN_RESULTS = int(os.environ.get("JOBHUNTER_LINKEDIN_RESULTS", "50"))
# Indeed answers in pages of 100, sorted by relevance, in under a second each.
# 100 results meant one page: a query with more for its window lost the rest,
# and not the oldest part of it. 300 since 2026-11-17, and the run log now
# names the queries that still came back full (_jobspy_lane).
_JOBSPY_INDEED_RESULTS = int(os.environ.get("JOBHUNTER_INDEED_RESULTS", "300"))


# Ids already in seen_jobs, set by main.node_scrape before the scrape starts.
# A posting seen on an earlier day is dropped by node_filter's first line
# whatever its text says, so downloading its description again is pure cost.
# Measured 2026-11-11: 10,442 of 11,092 scraped jobs were already seen, and
# three LinkedIn queries took 229s, most of it paced description fetches.
KNOWN_JOB_IDS: set = set()
_JOBSPY_KNOWN_SKIPPED: list = [0]


def jobspy_progress_line() -> str:
    """'indeed 62/62, linkedin 41/62' for the current or last JobSpy run."""
    return ", ".join(f"{site} {done}/{total}"
                     for site, (done, total) in sorted(_JOBSPY_PROGRESS.items()))


_RE_INTERNSHIP_QUERY = re.compile(r"\bintern(?:ship|s)?\b|praktik|student researcher",
                                  re.IGNORECASE)


def _query_hours_old(query: str) -> int:
    """Search window for one JobSpy query. Internship queries look back a week
    (2026-11-11): with a 24h window a single failed run lost that day's
    internship postings for good. Postings already seen cost no description
    fetch, so the wider window adds almost no time."""
    import config as _cfg
    base = _max_age_hours()
    if _cfg.source_window_narrowed():
        # Second run of the day: the morning run made the week-long sweep,
        # this one asks only for what was published since.
        return base
    if _cfg.internship_lane_on() and _RE_INTERNSHIP_QUERY.search(query):
        return max(base, _cfg.INTERNSHIP_SOURCE_HOURS)
    return base


# Per-lane result of the current JobSpy run: rows returned and the errors
# python-jobspy reported. Since 1.2.0 a blocked board no longer raises; it
# returns an empty frame and (1.4.0) names the error in df.attrs["errors"],
# so a broken lane looked like "linkedin 84/84" with zero rows.
_JOBSPY_LANE_REPORT: dict = {}


def _jobspy_call_kwargs() -> dict:
    """Keyword arguments for this python-jobspy version: fetch_description
    replaced linkedin_fetch_description in 1.2.0, and verbose went to 1."""
    import inspect
    from jobspy import scrape_jobs  # type: ignore
    params = inspect.signature(scrape_jobs).parameters
    kw = {"verbose": 0} if "verbose" in params else {}
    if "fetch_description" in params:
        kw["fetch_description"] = False
    else:
        kw["linkedin_fetch_description"] = False
    return kw


def jobspy_lane_warnings() -> list[str]:
    """Health warnings for lanes that returned nothing (for the digest)."""
    out = []
    for site, rep in sorted(_JOBSPY_LANE_REPORT.items()):
        if rep["rows"] == 0 and rep["queries"]:
            why = ", ".join(f"{m} ({n}x)" for m, n in rep["errors"].most_common(2)) or "no error reported"
            out.append(f"JobSpy {site} returned 0 jobs from {rep['queries']} queries: {why}")
    return out


def _jobspy_lane(site: str, queries: list[str], results: list[dict],
                 seen_urls: set, lock, results_wanted: int, pause: float) -> None:
    """Run every query against ONE site, appending to the shared buffer.

    Each site gets its own lane (thread) because their speeds differ by two
    orders of magnitude. In the old combined call a query took as long as its
    slowest site, so Indeed - which answers in under a second - waited on
    LinkedIn for every query and was cut off with it at the timeout."""
    from jobspy import scrape_jobs  # type: ignore

    _JOBSPY_PROGRESS[site] = [0, len(queries)]
    report = _JOBSPY_LANE_REPORT.setdefault(site, {"rows": 0, "queries": 0, "errors": Counter()})
    extra = _jobspy_call_kwargs()
    for query in queries:
        try:
            df = scrape_jobs(
                site_name=[site],
                search_term=query,
                location=LOCATION,
                results_wanted=results_wanted,
                # 24h normally; 168h during a catch-up window and always for
                # internship queries (see _query_hours_old)
                hours_old=_query_hours_old(query),
                country_indeed="Germany",
                # Descriptions come from phase two (title-screened, parallel),
                # not inline: inline fetching cost one request per posting and
                # timed the whole source out (see _jobspy_call_kwargs).
                **extra,
            )
            report["queries"] += 1
            for msg in ((getattr(df, "attrs", None) or {}).get("errors") or {}).values():
                report["errors"][str(msg)[:80]] += 1
            # A query that came back with as many rows as were asked for has
            # more: the board sorts by relevance, so what was left out is not
            # the oldest part. Counted, so a cut-off query can be seen.
            if len(df) >= results_wanted:
                report["full"] = report.get("full", 0) + 1
            fresh: list[dict] = []
            _jobspy_rows_to_jobs(df, fresh, seen_urls, lock)
            report["rows"] += len(fresh)
            # Enrich THIS query's jobs before publishing them, so whatever a
            # timeout salvages already has descriptions and filters properly.
            unseen = [j for j in fresh if j.get("id") not in KNOWN_JOB_IDS]
            _JOBSPY_KNOWN_SKIPPED[0] += len(fresh) - len(unseen)
            _enrich_jobspy_descriptions(unseen, quiet=True)
            with lock:
                results.extend(fresh)
        except Exception as e:
            report["queries"] += 1
            report["errors"][type(e).__name__] += 1
        finally:
            _JOBSPY_PROGRESS[site][0] += 1
        time.sleep(pause)


def scrape_indeed() -> list[dict]:
    """Indeed, read as complete lists since 2026-12-28 (indeed_lists.py), or with
    JOBHUNTER_INDEED_LISTS=off by the 84 keyword searches. LinkedIn is read by
    scrape_linkedin."""
    import indeed_lists
    if indeed_lists.switched_on():
        _JOBSPY_LANE_REPORT.clear()
        return indeed_lists.read()
    indeed_lists.REPORT.clear()
    return scrape_jobspy(sites=("indeed",))


def scrape_jobspy(sites: tuple = ("indeed", "linkedin")) -> list[dict]:
    try:
        import threading
        import jobspy  # type: ignore  # noqa: F401 - fail fast if missing

        # Accumulate into the module-level buffer so a timeout can salvage
        # whatever finished.
        results: list[dict] = _JOBSPY_PARTIAL
        results.clear()
        _JOBSPY_DESC_STATS[:] = [0, 0, 0]
        _JOBSPY_PROGRESS.clear()
        _JOBSPY_LANE_REPORT.clear()
        _JOBSPY_KNOWN_SKIPPED[0] = 0
        active = _jobspy_active_queries()
        seen_urls: set[str] = set()
        lock = threading.Lock()

        # LinkedIn + Indeed - the reliable pair (glassdoor = Cloudflare
        # blocked; Google Jobs removed, 0 results for months, upstream #302).
        setup = {"indeed": (_JOBSPY_INDEED_RESULTS, 1.0), "linkedin": (_JOBSPY_LINKEDIN_RESULTS, 3.0)}
        lanes = [
            threading.Thread(target=_jobspy_lane, daemon=True, name=f"jobspy-{site}",
                             args=(site, active, results, seen_urls, lock, *setup[site]))
            for site in ("indeed", "linkedin") if site in sites
        ]
        for t in lanes:
            t.start()
        for t in lanes:
            t.join()

        print(f"  [JobSpy] {len(results)} titles from "
              f"{'LinkedIn+Indeed' if len(lanes) == 2 else ' and '.join(s.capitalize() for s in sites)} "
              f"(queries done: {jobspy_progress_line()})")
        f_, n_, s_ = _JOBSPY_DESC_STATS
        print(f"  [JobSpy] descriptions: {f_}/{n_} fetched, {s_} skipped on title, "
              f"{_JOBSPY_KNOWN_SKIPPED[0]} skipped as already seen")
        print(f"  [JobSpy] {len(results)} jobs total")
        for site, rep in sorted(_JOBSPY_LANE_REPORT.items()):
            errs = ", ".join(f"{m} ({n}x)" for m, n in rep["errors"].most_common(3))
            limit = setup.get(site, (0, 0))[0]
            print(f"  [JobSpy] {site}: {rep['rows']} rows from {rep['queries']} queries"
                  + (f"; {rep['full']} queries reached the limit of {limit} results and have more"
                     if rep.get("full") else "")
                  + (f"; errors: {errs}" if errs else ""))
        return results
    except Exception as e:
        print(f"  [JobSpy] failed: {e}")
        return []


# -- 2. Arbeitnow API (free JSON API - English-language jobs, Germany-focused) --

_ARBEITNOW_KEYWORDS = {
    "data scientist", "data science", "machine learning", "ml engineer",
    "data analyst", "ai engineer", "nlp", "deep learning", "data engineer",
    "junior data", "internship data", "praktikum data",
}


def scrape_arbeitnow() -> list[dict]:
    """
    Arbeitnow.com free JSON API.
    All listings are English-language; Germany is the primary market.
    API docs: https://www.arbeitnow.com/api/job-board-api
    """
    results = []
    seen_slugs: set[str] = set()
    try:
        for page in range(1, 6):  # up to 5 pages (~100 jobs total)
            r = _guarded_get(
                "https://www.arbeitnow.com/api/job-board-api",
                params={"page": page},
                headers=HEADERS,
                timeout=15,
            )
            if r.status_code != 200:
                break
            data = r.json()
            items = data.get("data", [])
            if not items:
                break

            for item in items:
                title = item.get("title", "")
                slug = item.get("slug", "")
                if not title or slug in seen_slugs:
                    continue

                title_lower = title.lower()
                tags_str = " ".join(item.get("tags", [])).lower()
                if (not any(kw in title_lower or kw in tags_str for kw in _ARBEITNOW_KEYWORDS)
                        and not _wanted_title(title)):
                    continue

                seen_slugs.add(slug)
                location = item.get("location", "Germany")
                company = item.get("company_name", "")
                url = item.get("url", "")
                description = BeautifulSoup(
                    item.get("description", ""), "html.parser"
                ).get_text()[:5000]
                # Arbeitnow exposes created_at as Unix timestamp
                created = item.get("created_at")
                posted_at = ""
                if created:
                    try:
                        from datetime import datetime, timezone
                        posted_at = datetime.fromtimestamp(int(created), tz=timezone.utc).isoformat()
                    except Exception:
                        posted_at = ""
                results.append(job(title, company, location, url, "Arbeitnow", description, posted_at))

            time.sleep(1)
    except Exception as e:
        print(f"  [Arbeitnow] failed: {e}")
    print(f"  [Arbeitnow] {len(results)} jobs")
    return results


# -- 2b. Jobicy API (free JSON, remote jobs; added 2026-11-11) -----------------
# Public endpoint, no key. Terms on jobicy.com/jobs-rss-feed: link back to the
# Jobicy page (the job URL is theirs) and poll at most hourly; this runs once
# a day. geo=germany returns roles open to Germany, including "Europe"/"EMEA".
_JOBICY_GEO_OK = re.compile(r"germany|deutschland|europe|emea|dach|\beu\b|anywhere|worldwide",
                            re.IGNORECASE)


def scrape_jobicy() -> list[dict]:
    results: list[dict] = []
    try:
        r = _guarded_get("https://jobicy.com/api/v2/remote-jobs",
                         params={"count": 50, "geo": "germany"},
                         headers=HEADERS, timeout=15)
        if r.status_code == 200:
            for item in r.json().get("jobs", []):
                title, url = item.get("jobTitle", ""), item.get("url", "")
                geo = str(item.get("jobGeo", "") or "")
                if not title or not url or not _JOBICY_GEO_OK.search(geo):
                    continue
                description = BeautifulSoup(
                    item.get("jobDescription", "") or item.get("jobExcerpt", ""),
                    "html.parser").get_text(separator=" ", strip=True)[:5000]
                results.append(job(title, item.get("companyName", ""), f"Remote, {geo}",
                                   url, "Jobicy", description, str(item.get("pubDate", "") or "")))
    except Exception as e:
        print(f"  [Jobicy] failed: {type(e).__name__}")
    print(f"  [Jobicy] {len(results)} jobs")
    return results


# -- 3. Remotive API (free JSON API - remote jobs worldwide) -------------------

def scrape_remotive() -> list[dict]:
    """
    Remotive.com free API - remote-only jobs, international.
    API docs: https://remotive.com/api/remote-jobs
    """
    results = []
    seen_ids: set[int] = set()
    queries = [
        "data scientist", "machine learning", "data analyst",
        "AI engineer", "NLP engineer", "data engineer",
    ]
    try:
        for q in queries:
            r = _guarded_get(
                "https://remotive.com/api/remote-jobs",
                params={"search": q, "limit": 20},
                headers=HEADERS,
                timeout=15,
            )
            if r.status_code != 200:
                continue
            data = r.json()
            for item in data.get("jobs", []):
                job_id = item.get("id")
                if not job_id or job_id in seen_ids:
                    continue
                seen_ids.add(job_id)
                title = item.get("title", "")
                company = item.get("company_name", "")
                location = item.get("candidate_required_location", "Remote") or "Remote"
                url = item.get("url", "")
                description = BeautifulSoup(
                    item.get("description", ""), "html.parser"
                ).get_text()[:5000]
                if title:
                    posted_at = item.get("publication_date", "") or ""
                    results.append(job(title, company, location, url, "Remotive", description, posted_at))
            time.sleep(1)
    except Exception as e:
        print(f"  [Remotive] failed: {e}")
    print(f"  [Remotive] {len(results)} jobs")
    return results


# -- 3b. Hacker News "Who is hiring?" monthly thread --------------------------
# Hidden gem: posted on the 1st of every month, ~600 hiring comments from
# YC and YC-adjacent companies. Founder-direct applications, much smaller
# applicant pools (10-30 typical) than LinkedIn. Free Algolia API.

_HN_SEARCH_API = "https://hn.algolia.com/api/v1/search"
_HN_ITEM_API   = "https://hn.algolia.com/api/v1/items"

# A comment must mention at least one of these to count as Germany/EU-relevant
_HN_LOCATION_KEYWORDS = (
    "berlin", "germany", "deutschland", "munich", "münchen", "muenchen",
    "hamburg", "frankfurt", "cologne", "köln", "stuttgart", "düsseldorf",
    "remote eu", "remote europe", "remote (eu", "remote (europe",
    "remote, eu", "remote, europe", "remote/eu", "remote/europe",
    "europe-wide", "eu-wide", "eu remote", "europe remote",
    "remote in eu", "remote in europe", "remote within eu",
    "remote within europe", "remote across europe", "remote across the eu",
    "anywhere in europe", "anywhere in the eu", "dach region",
)

# AND must mention at least one of these to be a relevant role
_HN_ROLE_KEYWORDS = (
    "ml", " ai ", "ai ", " ai,", " ai.", "machine learning", "data scientist",
    "data science", "data engineer", "data analyst", "llm", "nlp",
    "deep learning", "applied scientist", "research engineer", "ml engineer",
    "ai engineer", "foundation model", "generative ai", "genai",
    "junior", "intern", "graduate", "entry-level", "entry level",
    "python", "pytorch", "tensorflow", "applied ai",
)


def scrape_hn_who_is_hiring() -> list[dict]:
    """
    Scrape the latest 'Ask HN: Who is hiring?' monthly threads.
    Returns relevant comments as job postings - small pool, often founder-direct.
    """
    results = []
    try:
        # Find the latest "Who is hiring?" threads (posted by user `whoishiring`)
        r = _guarded_get(
            _HN_SEARCH_API,
            params={
                "query": "Ask HN: Who is hiring?",
                "tags": "story,author_whoishiring",
                "hitsPerPage": 3,
            },
            timeout=15,
        )
        if r.status_code != 200:
            print(f"  [HN-Hiring] Search API returned {r.status_code}")
            return []
        hits = r.json().get("hits", [])
        if not hits:
            print("  [HN-Hiring] No 'Who is hiring' threads found.")
            return []

        # Take the 2 most recent threads (current month + previous, in case a
        # month just turned and the new thread is small)
        thread_ids = [h["objectID"] for h in hits[:2]]

        for thread_id in thread_ids:
            try:
                r = _guarded_get(f"{_HN_ITEM_API}/{thread_id}", timeout=20)
                if r.status_code != 200:
                    continue
                thread = r.json()
                comments = thread.get("children", []) or []

                for c in comments:
                    text = (c.get("text") or "").strip()
                    if not text or len(text) < 80:
                        continue
                    text_lower = text.lower()

                    # Must mention a Germany/EU location
                    if not any(loc in text_lower for loc in _HN_LOCATION_KEYWORDS):
                        continue
                    # Must mention a relevant role/skill
                    if not any(kw in text_lower for kw in _HN_ROLE_KEYWORDS):
                        continue

                    # Strip HTML
                    clean = BeautifulSoup(text, "html.parser").get_text(separator="\n").strip()

                    # HN convention: "Company | Role | Location | Onsite/Remote | ..."
                    first_line = clean.split("\n", 1)[0].strip()
                    parts = [p.strip() for p in first_line.split("|")]
                    company = (parts[0][:80] if parts and parts[0] else "HN Hiring")
                    title = (parts[1][:120] if len(parts) > 1 and parts[1] else first_line[:120])
                    location = (parts[2][:80] if len(parts) > 2 and parts[2] else "See post")

                    # Posted timestamp (HN gives Unix ts via created_at_i)
                    posted_at = ""
                    ts = c.get("created_at_i")
                    if ts:
                        try:
                            from datetime import datetime, timezone
                            posted_at = datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
                        except Exception:
                            posted_at = c.get("created_at", "") or ""
                    else:
                        posted_at = c.get("created_at", "") or ""

                    url = f"https://news.ycombinator.com/item?id={c.get('id')}"

                    results.append(job(
                        title=title,
                        company=company,
                        location=location,
                        url=url,
                        source="HN-Hiring",
                        description=clean[:1800],
                        posted_at=posted_at,
                    ))
                time.sleep(1)
            except Exception as e:
                print(f"  [HN-Hiring] thread {thread_id} failed: {e}")
                continue
    except Exception as e:
        print(f"  [HN-Hiring] failed: {e}")

    print(f"  [HN-Hiring] {len(results)} jobs")
    return results


# -- 4. Greenhouse API ----------------------------------------------------------

# -- Germany-or-remote test shared by the Greenhouse and Lever scrapers -------
# Both used to keep a posting only when its location string contained
# "germany", "deutschland" or "remote". A location written as a bare city -
# "Düsseldorf", "Köln", "Bielefeld", which is how most German employers write
# it - matched nothing and was dropped inside the scraper, before any shared
# filter saw it. Measured live on 2026-10-04: 698 German-city postings dropped
# across the Greenhouse boards, trivago's entire Düsseldorf board among them,
# on the very boards that were added FOR their Köln and Düsseldorf offices.
#
# This is a recall gate only. The real geography decision (Germany-attendable,
# remote / hybrid / on-site, NRW) is made once, downstream, on every source
# alike. Whole-word matching keeps "Tennessee" and "Copenhagen" from passing
# on the strength of "essen" and "hagen".
_DE_EXTRA_PLACES = (
    "aachen", "augsburg", "bielefeld", "braunschweig", "bremen", "chemnitz",
    "darmstadt", "dresden", "duisburg", "erfurt", "erlangen", "freiburg",
    "garching", "gelsenkirchen", "göttingen", "gütersloh", "halle", "hannover",
    "hanover", "heidelberg", "heilbronn", "ingolstadt", "jena", "karlsruhe",
    "kassel", "kiel", "krefeld", "lübeck", "magdeburg", "mainz", "mannheim",
    "mönchengladbach", "münster", "nürnberg", "nuremberg", "oberhausen",
    "oldenburg", "osnabrück", "paderborn", "potsdam", "regensburg", "rostock",
    "saarbrücken", "ulm", "walldorf", "wiesbaden", "wolfsburg", "wuppertal",
    "würzburg", "koeln", "duesseldorf", "dusseldorf", "muenchen",
    "north rhine-westphalia", "lower saxony", "niedersachsen", "thüringen",
    "schleswig-holstein", "brandenburg", "saarland",
)
_DE_PLACE_RE = None


def _foreign_place(loc: str) -> bool:
    from filters import is_foreign_location
    return is_foreign_location(loc or "")


def _de_place(loc: str) -> bool:
    """True when the string names Germany or a German place. One list for the
    whole pipeline (filters.is_german_location, with its foreign-country veto)
    so the Greenhouse/Lever recall gate and the scorer cannot drift apart."""
    from filters import is_german_location
    return is_german_location(loc)


def _de_or_remote(loc: str) -> bool:
    """Recall gate for a PRIMARY location: German, remote, or unstated."""
    loc = (loc or "").strip()
    return (not loc) or ("remote" in loc.lower()) or _de_place(loc)


def _greenhouse_board(slug: str) -> list[dict]:
    out = []
    try:
        r = _guarded_get(
            f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
            timeout=15,
        )
        data = r.json()
    except Exception:
        return out
    for j in data.get("jobs", []) or []:
        # One malformed row must not cost the rest of the board: a posting
        # with a null location used to raise here and the bare except then
        # returned only the rows before it.
        try:
            title = j.get("title", "") or ""
            primary = ((j.get("location") or {}).get("name") or "").strip()
            # Secondary locations: a role listed as "Amsterdam" with a Cologne
            # office attached is a Cologne role too.
            german_offices: list[str] = []
            for o in (j.get("offices") or []):
                for v in ((o or {}).get("location"), (o or {}).get("name")):
                    if v and _de_place(str(v)) and str(v) not in german_offices:
                        german_offices.append(str(v))
                        break
            if _de_or_remote(primary):
                location = primary
            elif german_offices:
                location = "; ".join(german_offices[:2] + [primary])
            else:
                continue
            url = j.get("absolute_url", "") or ""
            description = BeautifulSoup(j.get("content", "") or "", "html.parser").get_text()[:5000]
            posted_at = j.get("updated_at", "") or j.get("first_published", "") or ""
            out.append(job(title, slug.title(), location, url, "Greenhouse", description, posted_at))
        except Exception:
            continue
    if getattr(r, "status_code", 200) == 200 and data.get("jobs"):
        _board_read("scrape_greenhouse", "Greenhouse", slug, out)
    return out


def scrape_greenhouse() -> list[dict]:
    results = _parallel_collect(GREENHOUSE_SLUGS, _greenhouse_board, "Greenhouse")
    print(f"  [Greenhouse] {len(results)} jobs")
    return results


# -- 5. Lever API ---------------------------------------------------------------

def _lever_board(slug: str) -> list[dict]:
    out = []
    try:
        r = _guarded_get(
            f"https://api.lever.co/v0/postings/{slug}?mode=json",
            timeout=15,
        )
        postings = r.json()
    except Exception:
        return out
    for p in postings if isinstance(postings, list) else []:
        try:
            cat = p.get("categories") or {}
            primary = (cat.get("location") or "").strip()
            german_extra = [str(x) for x in (cat.get("allLocations") or [])
                            if x and str(x) != primary and _de_place(str(x))]
            country = (p.get("country") or "").strip().upper()
            if _de_or_remote(primary):
                location = primary
            elif country == "DE":
                # Lever's own country field says Germany; the city is simply
                # one this list does not know (Oberhaching, Unterföhring ...).
                location = f"{primary}, Germany"
            elif german_extra:
                location = "; ".join(german_extra[:2] + [primary])
            else:
                continue
            # Lever states the work arrangement as a field. Carry it in the
            # location so the remote / hybrid tagging downstream can read it.
            wt = (p.get("workplaceType") or "").strip().lower()
            if wt in ("remote", "hybrid") and wt not in location.lower():
                location = f"{location} ({wt.title()})" if location else wt.title()
            title = p.get("text", "") or ""
            url = p.get("hostedUrl", "") or ""
            description = BeautifulSoup(
                p.get("descriptionPlain", "") or p.get("description", "") or "", "html.parser"
            ).get_text()[:5000]
            # Lever createdAt is epoch ms
            created_ms = p.get("createdAt")
            posted_at = ""
            if created_ms:
                try:
                    from datetime import datetime, timezone
                    posted_at = datetime.fromtimestamp(int(created_ms) / 1000, tz=timezone.utc).isoformat()
                except Exception:
                    posted_at = ""
            out.append(job(title, slug.title(), location, url, "Lever", description, posted_at))
        except Exception:
            continue
    if getattr(r, "status_code", 200) == 200 and isinstance(postings, list) and postings:
        _board_read("scrape_lever", "Lever", slug, out)
    return out


def scrape_lever() -> list[dict]:
    results = _parallel_collect(LEVER_SLUGS, _lever_board, "Lever")
    print(f"  [Lever] {len(results)} jobs")
    return results


# -- 7. Arbeitsagentur (German Federal Employment Agency - official API) --------

# Werkstudent-only across the four tracks (AI / ML / Data Science / Data
# Analyst). The Arbeitsagentur API is the official German employment agency,
# and Werkstudent is a German-law employment form, so the German phrasings
# carry most of the volume here.
# Germany-wide homeoffice pass: remote Werkstudent roles have office
# addresses anywhere, so the radius pass alone would never see them.
ARBEITSAGENTUR_REMOTE_QUERIES = [
    "Werkstudent Data",
    "Werkstudent Machine Learning",
    "Werkstudent Softwareentwicklung",
    "Working Student Data",
    "Praktikum Data Science",
    "Praktikum Machine Learning",
]

# Germany-wide English pass (added 2026-09-07 with the English-only rule):
# the radius pass is anchored on Bonn and phrased in German, so an English
# "Working Student" ad in Hamburg or Munich never appeared. Runs FIRST so the
# jobdetails enrichment budget goes to the ads most likely to survive the
# English filter.
ARBEITSAGENTUR_NATIONWIDE_QUERIES = [
    "Working Student", "Student Assistant", "Internship Data",
    "Internship Software", "Intern Machine Learning",
]

# Germany-wide student jobs and internships (2026-12-28). The passes around Bonn are the
# only ones with German wording, so "Werkstudent (w/m/d) KI" with home office in Hamburg
# or a data internship in Coburg never appeared. angebotsart=34 is the agency's own class
# for internships, trainee and student posts: in the week to 27 December it held 277 ads
# for these words, 83 of them with a wanted title. An internship passes anywhere in
# Germany; of the others, one that says no home office is kept in North Rhine-Westphalia.
ARBEITSAGENTUR_STUDENT_QUERIES = [
    "Werkstudent", "Data", "KI", "Informatik", "Software", "Python", "IT", "Digitalisierung", "Internship",
]

# Part-time pass (added 2026-09-03). arbeitszeit=tz is the API's own Teilzeit
# filter, so this is a structured query rather than a keyword guess: every
# hit is a part-time contract, and the tech keyword narrows it to IT work.
# Radius-anchored on Bonn - a part-time role, unlike a remote one, has to be
# reachable.
ARBEITSAGENTUR_PARTTIME_QUERIES = [
    "Data", "Informatik", "Softwareentwicklung", "Data Analyst",
    "Künstliche Intelligenz", "Python", "IT",
]

# Regular full-time, entry level (2026-10-14). The index is German, so these are
# plain German/technical terms rather than "Junior ...": measured, "Junior Data
# Scientist" returns about nothing while "Data Scientist" returns 107 Germany-
# wide and 23 in NRW. Two passes: wo=Nordrhein-Westfalen (verified to return
# only NRW rows) for on-site roles, and Germany-wide rows kept only when the
# API says home office is possible (hybrid/remote anywhere in Germany). The
# experience, senior-title and English filters that follow do the narrowing.
ARBEITSAGENTUR_FULLTIME_QUERIES = [
    "Data Scientist", "Datenanalyst", "Data Analyst", "Machine Learning",
    "KI Entwickler", "Data Engineer", "Softwareentwickler Python",
    "Business Intelligence",
]

ARBEITSAGENTUR_QUERIES = [
    # AI
    "Werkstudent Künstliche Intelligenz",
    "Werkstudent AI",
    "Working Student AI",
    # ML
    "Werkstudent Machine Learning",
    "Working Student Machine Learning",
    # Data Science
    "Werkstudent Data Science",
    "Werkstudent Data Scientist",
    # Data Analyst
    "Werkstudent Data Analyst",
    "Werkstudent Datenanalyse",
    "Werkstudent Business Intelligence",
    # Adjacent (Tier 2/3: software work with a data/Python component)
    "Werkstudent Informatik",
    "Werkstudent Softwareentwicklung",
    "Werkstudent Python",
    "Studentische Hilfskraft Informatik",
    "Studentische Hilfskraft Data",
    # Internships (added 2026-08-16)
    "Praktikum Data Science",
    "Praktikum Künstliche Intelligenz",
    "Praktikum Machine Learning",
    "Praktikum Informatik",
    "Praktikum Datenanalyse",
    "Pflichtpraktikum Informatik",
]

# -- Arbeitsagentur enrichment (idea 3 + idea 1-lite) -------------------------
# The search endpoint returns only a snippet. The jobdetails endpoint returns
# the FULL ad text, salary band, contract type, a staffing-agency flag, and
# (sometimes) the employer's own application URL. Verified live 2026-07-02:
# stellenangebotsBeschreibung present on 15/15 sampled jobs; salary on ~4/12;
# externeUrl on ~4/12; a contact email/phone appears inline in the body on
# ~25% of ads. We cap detail fetches per run so runtime stays bounded.
import base64 as _b64
import re as _re_ba

_BA_ENRICH_CAP = 350  # max jobdetails calls per run (each ~0.3s); raised 2026-09-07 for the nationwide pass

# -- Arbeitsagentur endpoint configuration ------------------------------------
# SEARCH is v6-only (v4/v5 return 403 since ~2026-08-10). DETAILS are v4-only
# (v5/v6 return 403). Both verified live before shipping this.
_BA_SEARCH_URL = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs"
_BA_DETAIL_URL = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v4/jobdetails"
_BA_API_KEY = "jobboerse-jobsuche"     # the documented public key for this API
_BA_ANCHOR = "Bonn"                    # radius searches are centred on the uni city
_BA_RADIUS_KM = 75                     # covers Köln, Düsseldorf, Koblenz, Leverkusen
_BA_PAGE_SIZE = 100
_BA_MAX_PAGES = 5                      # 500 hits per query is far past the useful tail
# Publication windows the search API accepts, in days. Measured 2026-10-05:
# 0, 1, 7, 14 and 28 filter; any other value (2, 3, 5, 30, 100 ...) is
# silently IGNORED and returns the whole unfiltered list. The pipeline used
# to send 3, so a normal run read the first 500 of ~3,900 "Werkstudent"
# listings in an order that is not newest-first: it reached 38 of the 74
# postings from the last day, and 20 of 274 for "Praktikum".
_BA_WINDOWS = (1, 7, 14, 28)


def _ba_window_days() -> int:
    """Smallest accepted window that covers the source window: 1 day on a
    normal run, 7 on a catch-up day."""
    need = max(1, -(-_max_age_hours() // 24))          # ceil, at least a day
    return next((w for w in _BA_WINDOWS if w >= need), _BA_WINDOWS[-1])

# The API matches "Werkstudent Data Science" loosely and cheerfully returns
# Werkstudent roles in law, purchasing and gastronomy. Two reasons that
# matters: the ad text costs one extra request each (a budget of 150 spent on
# Werkstudent Recht buys nothing), and a posting with no fetched description
# sails through the language filter and reaches the scorer as an empty shell.
# So the title has to look like technical work before this source keeps it.
_BA_RELEVANT_TITLE = re.compile(
    r"data|analyt|analys|machine\s+learning|\bml\b|\bki\b|künstlich"
    r"|artificial|intelligen|informatik|software|entwickl|programmier"
    r"|python|\bit\b|\bbi\b|business\s+intelligence|digital|tech|cloud"
    r"|statistik|datenbank|web|report"
    # 2026-11-11: "Werkstudent AI", "Hilfskraft NLP" and research-assistant
    # titles matched nothing above and were discarded before any filter ran.
    r"|\bai\b|\bllm|\bnlp\b|genai|deep\s+learning|computer\s+vision"
    r"|forsch|research|wissenschaftl|hilfskraft|hiwi"
    # "dev" catches DevOps, Developer and compounds like DevClient-Management
    # (a real BWI IT role in Bonn that the first version of this screen threw
    # away because "IT" only appears inside another word).
    r"|\bdev",
    re.IGNORECASE,
)

_BA_EMAIL   = _re_ba.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_BA_PHONE   = _re_ba.compile(r"(?:\+49|0)[\s\-/()]?\d[\d\s\-/()]{6,}\d")
_BA_CONTACT = _re_ba.compile(
    r"(?:ansprechpartner(?:in)?|ihr(?:e)?\s+kontakt|kontaktperson|bei\s+fragen[^:\n]{0,30})"
    r"[:\s]+((?:herr|frau|dr\.?|mr\.?|ms\.?)?\s*[A-ZÄÖÜ][a-zäöüß]+(?:\s+[A-ZÄÖÜ][a-zäöüß]+){0,2})",
    _re_ba.IGNORECASE,
)


def _ba_extract_contact(desc: str) -> str:
    """Best-effort: pull a named contact / email / phone from the ad body."""
    parts = []
    m = _BA_CONTACT.search(desc)
    if m:
        parts.append(m.group(1).strip())
    em = _BA_EMAIL.search(desc)
    if em:
        parts.append(em.group(0))
    ph = _BA_PHONE.search(desc)
    if ph:
        parts.append(ph.group(0).strip())
    return " · ".join(dict.fromkeys(parts))  # dedupe, keep order


def _ba_enrich(ref: str) -> dict:
    """
    Fetch the full jobdetails for a BA refnr. Returns a dict with any of:
    description, apply_url, salary, contact, is_staffing. Empty dict on failure.
    """
    try:
        enc = _b64.b64encode(ref.encode()).decode()
        r = _guarded_get(
            f"{_BA_DETAIL_URL}/{enc}",
            headers={**HEADERS, "X-API-Key": _BA_API_KEY},
            timeout=12,
        )
        if r.status_code != 200:
            return {}
        d = r.json()
        out = {}
        desc = str(d.get("stellenangebotsBeschreibung", "") or "")
        if desc:
            out["description"] = desc
            contact = _ba_extract_contact(desc)
            if contact:
                out["contact"] = contact
        ext = d.get("externeUrl") or d.get("externeURL")
        if ext:
            out["apply_url"] = str(ext)
        lo, hi = d.get("gehaltsspanneVon"), d.get("gehaltsspanneBis")
        if lo or hi:
            out["salary"] = f"{lo or '?'}\u2013{hi or '?'} € / Jahr"
        if d.get("istArbeitnehmerueberlassung") or d.get("istArbeitnehmerUeberlassung"):
            out["is_staffing"] = True
        return out
    except Exception:
        return {}


def _ba_location(item: dict) -> str:
    """First posting location as 'Ort, Region'. v6 nests these under
    stellenlokationen[].adresse."""
    locs = item.get("stellenlokationen") or []
    if not locs:
        return "Deutschland"
    addr = (locs[0] or {}).get("adresse") or {}
    ort = (addr.get("ort") or "").strip()
    key = (addr.get("region") or "").strip().upper()
    region = _BA_REGIONS.get(key) or key.replace("_", " ").title()
    land = (addr.get("land") or "").strip()
    country = "Germany" if land.upper() == "DEUTSCHLAND" else land.title()
    return ", ".join(x for x in (ort, region, country) if x) or "Deutschland"


# The API's region codes, as the states are normally written. "Nordrhein
# Westfalen" (no hyphen) matched nothing that looked for "nordrhein-westfalen".
_BA_REGIONS = {
    "BADEN_WUERTTEMBERG": "Baden-Württemberg", "BAYERN": "Bayern", "BERLIN": "Berlin",
    "BRANDENBURG": "Brandenburg", "BREMEN": "Bremen", "HAMBURG": "Hamburg",
    "HESSEN": "Hessen", "MECKLENBURG_VORPOMMERN": "Mecklenburg-Vorpommern",
    "NIEDERSACHSEN": "Niedersachsen", "NORDRHEIN_WESTFALEN": "Nordrhein-Westfalen",
    "RHEINLAND_PFALZ": "Rheinland-Pfalz", "SAARLAND": "Saarland", "SACHSEN": "Sachsen",
    "SACHSEN_ANHALT": "Sachsen-Anhalt", "SCHLESWIG_HOLSTEIN": "Schleswig-Holstein",
    "THUERINGEN": "Thüringen",
}


def _ba_posted_at(item: dict) -> str:
    """When THIS listing went live. datumErsteVeroeffentlichung is the first
    ever publication, which for re-posted ads can be months earlier, so the
    current publication window wins and the change date is the fallback."""
    window = item.get("veroeffentlichungszeitraum") or {}
    return str(window.get("von") or item.get("aenderungsdatum") or "")


def scrape_arbeitsagentur() -> list[dict]:
    """Bundesagentur für Arbeit job search - Germany's official federal job
    board, and the densest source of German Werkstudent ads.

    API VERSIONS ARE SPLIT, which is why this broke silently for five days:
    the pc/v4 and pc/v5 SEARCH endpoints now return HTTP 403, and only pc/v6
    answers. v6 also renamed every field (stellenangebote -> ergebnisliste,
    titel -> stellenangebotsTitel, arbeitgeber -> firma, arbeitsort ->
    stellenlokationen[].adresse), so a version bump alone would have parsed
    into nothing. The jobdetails endpoint is the opposite way round: v6 and
    v5 return 403 and only v4 still serves the full ad text. Both quirks are
    verified live, not assumed.

    Two passes, because Werkstudent work is either close enough to reach
    between lectures or fully remote:
      1. radius pass  - wo=Bonn with umkreis, so the API does the distance
         filtering server-side and returns entfernung (km) per hit
      2. homeoffice pass - arbeitszeit=ho nationwide, catching DE-remote roles
         whose office address is nowhere near Bonn
    """
    results: list[dict] = []
    seen_refs: set[str] = set()
    listed: dict[str, dict] = {}                    # reference -> its row from the complete lists
    enriched = 0

    def collect(query: str, params: dict, label: str) -> None:
        nonlocal enriched
        for page in range(1, _BA_MAX_PAGES + 1):
            try:
                r = _guarded_get(
                    _BA_SEARCH_URL,
                    params={"was": query, "size": _BA_PAGE_SIZE, "page": page,
                            "veroeffentlichtseit": _ba_window_days(),
                            **params},
                    headers={**HEADERS, "X-API-Key": _BA_API_KEY},
                    timeout=20,
                )
                if r.status_code != 200:
                    print(f"  [Arbeitsagentur] '{query}' ({label}) HTTP {r.status_code}")
                    return
                data = r.json()
                items = data.get("ergebnisliste") or []
                if not items:
                    return
                for item in items:
                    ref = str(item.get("referenznummer") or "")
                    if label == "teilzeit" and ref in listed:
                        listed[ref]["_part_time"] = True
                    if not ref or ref in seen_refs:
                        continue
                    seen_refs.add(ref)

                    # The Germany-wide full-time pass is for hybrid / remote
                    # roles only: on-site ones outside NRW are not wanted. Only
                    # an item that SAYS no home office is skipped; a missing
                    # flag is read like the ad (the work-mode tagging decides).
                    if label == "de-homeoffice" and item.get("homeofficemoeglich") is False:
                        continue

                    title = (item.get("stellenangebotsTitel") or "").strip()
                    if not title or not _BA_RELEVANT_TITLE.search(title):
                        continue
                    if (label == "student" and item.get("homeofficemoeglich") is False
                            and not re.search(r"praktik|\bintern", title, re.IGNORECASE)
                            and "Nordrhein-Westfalen" not in _ba_location(item)):
                        seen_refs.discard(ref)             # a later pass may want it
                        continue

                    description = ""
                    apply_url = contact = salary = ""
                    if enriched < _BA_ENRICH_CAP:
                        det = _ba_enrich(ref)
                        enriched += 1
                        description = det.get("description", "")
                        apply_url = det.get("apply_url", "")
                        contact = det.get("contact", "")
                        salary = det.get("salary", "")
                        time.sleep(0.25)

                    # The API states whether home office is possible; without
                    # this the work-mode tagging could not see it and every
                    # such role read as plain on-site.
                    if item.get("homeofficemoeglich"):
                        description = "[Homeoffice möglich]\n" + description

                    # Distance is only meaningful on the radius pass; on the
                    # homeoffice pass it is measured from an arbitrary point.
                    km = item.get("entfernung")
                    if label == "radius" and isinstance(km, (int, float)):
                        description = f"[{int(km)} km von Bonn]\n" + description

                    row = job(
                        title,
                        (item.get("firma") or "Arbeitsagentur").strip(),
                        _ba_location(item),
                        f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{ref}",
                        "Arbeitsagentur",
                        description,
                        posted_at=_ba_posted_at(item),
                        apply_url=apply_url, contact=contact, salary=salary,
                    )
                    if label == "teilzeit":
                        # Found through the API's own arbeitszeit=tz filter:
                        # part-time by the employer's declaration, whatever
                        # the title says.
                        row["_part_time"] = True
                    results.append(row)

                if len(items) < _BA_PAGE_SIZE:
                    return          # last page
                time.sleep(0.5)
            except Exception as e:
                print(f"  [Arbeitsagentur] '{query}' ({label}) page {page} failed: {e}")
                return

    import ba_lists
    whole = ba_lists.switched_on()
    ba_lists.REPORT.clear()
    if whole:
        # Every student, internship and beginner ad, as complete lists (2026-12-28): the
        # searches for them below are parts of these.
        results += ba_lists.read()
        if ba_lists.REPORT.get("refused"):          # it has said no: nothing more is asked in this run
            return results
        listed.update((r["url"].rsplit("/", 1)[-1], r) for r in results)
        seen_refs.update(listed)
    for query in () if whole else ARBEITSAGENTUR_NATIONWIDE_QUERIES:
        collect(query, {}, "nationwide")            # Germany-wide, English phrasing
    for query in () if whole else ARBEITSAGENTUR_QUERIES:
        collect(query, {"wo": _BA_ANCHOR, "umkreis": _BA_RADIUS_KM}, "radius")
    for query in () if whole else ARBEITSAGENTUR_REMOTE_QUERIES:
        collect(query, {"arbeitszeit": "ho"}, "homeoffice")
    for query in ARBEITSAGENTUR_PARTTIME_QUERIES:
        collect(query, {"wo": _BA_ANCHOR, "umkreis": _BA_RADIUS_KM,
                        "arbeitszeit": "tz"}, "teilzeit")
    if not whole and os.environ.get("JOBHUNTER_BA_STUDENT", "on").strip().lower() != "off":
        for query in ARBEITSAGENTUR_STUDENT_QUERIES:       # after the pass that marks part-time work
            collect(query, {"angebotsart": 34}, "student")
    for query in ARBEITSAGENTUR_FULLTIME_QUERIES:
        collect(query, {"wo": "Nordrhein-Westfalen"}, "nrw-fulltime")
    for query in ARBEITSAGENTUR_FULLTIME_QUERIES:
        collect(query, {}, "de-homeoffice")

    print(f"  [Arbeitsagentur] {len(results)} jobs "
          f"({enriched} enriched with the full ad text)")
    return results


# -- 8. Workday API (used by BMW, Siemens, Bosch, Telekom, SAP, etc.) ----------

# Companies using Workday - format: (tenant, site, display_name)
# 2026-12-11: the source below asks wd3 first, then wd5 and wd1, and a refusal
# (429, 403, 451 or 503) from the first host it asks leaves the employer alone
# for the run: an employer that lives on wd5 or wd1 is not read in a run in
# which wd3 refuses it. The three below live on wd3 (their saved job links).
# Before adding one that lives on wd5 or wd1, read its first log lines: "answers:
# 403 x1 on <tenant>.wd3; left alone for the run" means it was not read at all.
WORKDAY_TENANTS = [
    # -- Bonn commute belt (2026-08-15 regional sweep, verified live) ---------
    # Koblenz is 32-47 min from Bonn Hbf, and these two are the densest
    # Werkstudent employers found anywhere in the belt: a "Werkstudent" search
    # returned 14 and 8 open roles respectively, including Werkstudent
    # Mathematik, Werkstudent IT and Werkstudent Testautomatisierung.
    ("debeka", "Karriere", "Debeka"),
    ("cgm", "cgm", "CompuGroup Medical"),
    ("covestro", "cov_external", "Covestro"),   # Leverkusen/Dormagen Werkstudent roles
    # 2026-11-11: fourteen entries removed (BMW, Siemens, Bosch, Telekom,
    # Allianz, Continental, Infineon, Zalando, Delivery Hero, Bayer, BASF, DHL,
    # Lufthansa, Merck). Their tenant and site names were guesses: every one
    # answered HTTP 422/401/404 on all three datacentres, so each run printed
    # "0 (check tenant/site or Cloudflare-blocked)" fourteen times and got
    # nothing. Those companies do not host these boards on Workday. Verified
    # Workday tenants live in config.WORKDAY_CXS_TENANTS.
]

WORKDAY_KEYWORDS = [
    "data science", "machine learning", "data analyst",
    "artificial intelligence", "data engineer", "NLP",
]

# -- The older Workday source after a refusal (2026-12-11) ---------------------
# For each of its six keywords this source asked wd3, wd5 and wd1 in turn and
# went on after any answer other than 200, without a word in the log and without
# a wait. It is no slow source, so it runs in every run (about 27 a day), and an
# employer that refused could get up to 18 requests within seconds. "[Workday]
# Covestro: 0 (check tenant/site or Cloudflare-blocked)" stood in 8 of the 12
# runs of 10 to 11 December, with 17 to 20 jobs in the others, and what it was
# answered was not logged. Now the data centres are asked in order only until
# one answers 200, and then only that one for the other keywords. A refusal
# (429, 403, 503, 451) leaves the employer alone for the rest of the run, no
# other keyword and no other data centre, and goes to the later text fetch
# (_wd_refuse), which then asks none of its pages. Any other answer (404, 400,
# 422, ...) moves on to the next data centre while none has answered 200, and
# with none left the employer ends. A 500, 502 or 504 moves on to the next data
# centre for that keyword as well while none has answered 200 (2026-12-11,
# follow-up: until then it ended the keyword, so an employer on wd5 or wd1 whose
# wd3 answered a server error got no job at all), but it says nothing about where
# the board is: its data centre is asked again for the next keyword, and a 200
# right behind it decides the data centre only when it brings postings (what a
# data centre that is not the employer's answers was never seen). Once one has
# answered 200, a server error ends only that keyword. When each data centre
# answers the same for every keyword, the source never asks more than the code
# of 10 December did. When an answer changes between keywords it can ask more (13
# requests against 8 in one of 3,000 scripted cases, 2026-12-17), but the total is
# never above 18, three data centres for each of six keywords, as with that code.
# An employer one of whose hosts asked the Workday reader for a longer wait in
# this run is not asked at all (_wd_asked_to_wait), as in both passes of the
# reader.
# What each employer answered is counted per host and status, said in its log
# line and kept in WORKDAY_LEGACY_REPORT. JOBHUNTER_WORKDAY_LEGACY_REFUSALS=off
# asks as before; with JOBHUNTER_REFUSALS_LEFT_ALONE=off a refusal counts as any
# other answer, and _wd_refuse keeps nothing.
_WD_LEGACY_DCS = ("wd3", "wd5", "wd1")
_WD_LEGACY_REFUSED = (429, 403, 503, 451)
_WD_LEGACY_KEYWORD_ONLY = (500, 502, 504)
WORKDAY_LEGACY_REPORT: dict = {}     # employer -> what it answered in this run, and its jobs


def workday_legacy_refusals() -> bool:
    return os.environ.get("JOBHUNTER_WORKDAY_LEGACY_REFUSALS", "on").strip().lower() != "off"


def _wd_legacy_postings(data: dict, tenant: str, site: str, company_name: str, dc: str,
                        out: list[dict]) -> None:
    """The postings of one list answer of the older source, as rows appended to `out`."""
    for item in data.get("jobPostings", []):
        title = item.get("title", "")
        location = item.get("locationsText", "Germany")
        path = item.get("externalPath", "")
        # externalPath starts with /job/: the link had it twice
        # ("/{site}/job//job/...") until 2026-12-09 (_wd_job_link).
        host = f"{tenant}.{dc}.myworkdayjobs.com"
        job_url = ("" if not path else _wd_job_link(host, site, path) if _wd_site_links()
                   else f"https://{host}/{site}/job/{path}")
        if title:
            out.append(job(title, company_name, location, job_url, "Workday"))


def _scrape_workday_tenant(tenant: str, site: str, company_name: str) -> list[dict]:
    if workday_legacy_refusals():
        return _wd_legacy_tenant(tenant, site, company_name)
    results = []
    for keyword in WORKDAY_KEYWORDS:
        try:
            for dc in ["wd3", "wd5", "wd1"]:
                url = f"https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
                payload = {
                    "appliedFacets": {},
                    "limit": 20,
                    "offset": 0,
                    "searchText": keyword,
                }
                r = _guarded_post(url, json=payload, headers=HEADERS, timeout=10)
                if r.status_code != 200:
                    continue
                data = r.json()
                _wd_legacy_postings(data, tenant, site, company_name, dc, results)
                break  # found working datacenter
        except Exception:
            continue
    return results


def _wd_legacy_tenant(tenant: str, site: str, company_name: str) -> list[dict]:
    """One employer of the older source with refusals left alone (2026-12-11, see
    above). What it answered goes to WORKDAY_LEGACY_REPORT[company_name]."""
    results: list[dict] = []
    answers: dict = {}                       # "tenant.dc" -> {status: count}
    note = WORKDAY_LEGACY_REPORT[company_name] = {"answers": answers, "end": ""}
    hosts = {dc: f"{tenant}.{dc}.myworkdayjobs.com" for dc in _WD_LEGACY_DCS}
    for dc, host in hosts.items():
        if _wd_asked_to_wait(host):
            note["end"] = f"not asked: {tenant}.{dc} asked the Workday reader for a longer wait in this run"
            return results

    def count(dc: str, status) -> None:
        per = answers.setdefault(f"{tenant}.{dc}", {})
        per[str(status)] = per.get(str(status), 0) + 1

    left_alone = refusals_left_alone()
    found = ""                               # the data centre that answered 200
    gone: set = set()                        # data centres whose answer said the board is not there
    for keyword in WORKDAY_KEYWORDS:
        erred = False                        # a server error moved this keyword on (2026-12-11)
        for dc in ((found,) if found else tuple(d for d in _WD_LEGACY_DCS if d not in gone)):
            payload = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": keyword}
            try:
                r = _guarded_post(f"https://{hosts[dc]}/wday/cxs/{tenant}/{site}/jobs", json=payload,
                                  headers=HEADERS, timeout=10)
            except Exception:
                count(dc, "error")
                break                        # a failed request ends only this keyword, as before
            status = r.status_code
            count(dc, status)
            if status == 200:
                before = len(results)
                try:
                    _wd_legacy_postings(r.json(), tenant, site, company_name, dc, results)
                except Exception:
                    pass
                if not erred or len(results) > before:
                    found = dc               # behind a server error only with postings (see above)
                break
            if left_alone and status in _WD_LEGACY_REFUSED:
                _wd_refuse(hosts[dc])        # the later text fetch asks none of its pages
                note["end"] = "refused"
                return results
            if found:
                break                        # ends only this keyword
            if status in _WD_LEGACY_KEYWORD_ONLY:
                erred = True                 # the next data centre; this one is asked again for the next keyword
                continue
            gone.add(dc)                     # not here: the next data centre
        if not found and len(gone) == len(_WD_LEGACY_DCS):
            note["end"] = "no data centre"
            return results
    return results


def _wd_legacy_line(jobs: list, note: dict) -> str:
    """'12 jobs (answers: 200 x6)', '0 (answers: 429 x1 on acme.wd3; left alone for
    the run)': one employer of the older source in the log (2026-12-11)."""
    end = note.get("end") or ""
    if end.startswith("not asked"):
        return f"0 ({end})"
    by_status: dict = {}
    for host, per in note.get("answers", {}).items():
        for status, n in per.items():
            entry = by_status.setdefault(status, [0, []])
            entry[0] += n
            entry[1].append(host)
    said = ", ".join(f"{status} x{n}" + ("" if status == "200" else " on " + " and ".join(where))
                     for status, (n, where) in by_status.items()) or "none"
    tail = {"refused": "; left alone for the run",
            "no data centre": "; no data centre answers: check tenant/site"}.get(end, "")
    return f"{f'{len(jobs)} jobs' if jobs else '0'} (answers: {said}{tail})"


def scrape_workday() -> list[dict]:
    results = []
    paced = workday_legacy_refusals()
    if paced:
        WORKDAY_LEGACY_REPORT.clear()
    for tenant, site, name in WORKDAY_TENANTS:
        try:
            jobs = _scrape_workday_tenant(tenant, site, name)
            results.extend(jobs)
            note = WORKDAY_LEGACY_REPORT.get(name) if paced else None
            if note is not None:
                note["jobs"] = len(jobs)
                print(f"  [Workday] {name}: {_wd_legacy_line(jobs, note)}")
            elif jobs:
                print(f"  [Workday] {name}: {len(jobs)} jobs")
            else:
                print(f"  [Workday] {name}: 0 (check tenant/site or Cloudflare-blocked)")
            time.sleep(1)
        except Exception as e:
            print(f"  [Workday] {name}: ERROR {type(e).__name__}: {e}")
            continue
    print(f"  [Workday] TOTAL {len(results)} jobs across {len(WORKDAY_TENANTS)} tenants")
    return results


# -- 9. SAP SuccessFactors (large German companies) ----------------------------

SF_COMPANIES = [
    ("volkswagen", "Volkswagen"),
    ("eon-energy", "E.ON"),
    ("munichre", "Munich Re"),
    ("tuigroup", "TUI Group"),
    ("henkel", "Henkel"),
    ("adidas", "Adidas"),
    ("porsche", "Porsche"),
]

SF_KEYWORDS = ["data", "machine learning", "analyst", "science", "AI", "intelligence"]

def scrape_successfactors() -> list[dict]:
    results = []
    for company_id, company_name in SF_COMPANIES:
        try:
            url = f"https://career4.successfactors.com/career?company={company_id}&resultType=XML"
            r = _guarded_get(url, headers=HEADERS, timeout=15)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "xml")
            for item in soup.find_all("job")[:50]:
                title = item.findtext("title") or item.findtext("jobTitle") or ""
                location = item.findtext("location") or item.findtext("city") or "Germany"
                job_url = item.findtext("url") or item.findtext("applyUrl") or ""

                title_lower = title.lower()
                if not any(kw in title_lower for kw in SF_KEYWORDS):
                    continue
                if "germany" not in location.lower() and "deutschland" not in location.lower() and "de" not in location.lower():
                    continue

                results.append(job(title, company_name, location, job_url, "SuccessFactors"))
            time.sleep(1)
        except Exception:
            continue
    print(f"  [SuccessFactors] {len(results)} jobs")
    return results


# -- 10. Brave Search API (official, reliable web search) ---------------------

# Per-run Brave query budget.
#
# DELIBERATE CHOICE: run the full query list. Coverage is worth more than the
# money here - a missed posting cannot be recovered later, whereas the cost is
# a few euros a month.
#
# Cost model: the plan bills $5.00 per 1,000 requests and includes $5 of credit
# monthly (~1,000 requests free). All 29 queries x 2 scheduled runs/day is
# ~1,800 requests/month, about $9 of usage, so roughly $4/month after the
# credit. The Brave dashboard's monthly spend override MUST be raised above $0
# or the account returns HTTP 402 once the credit is spent and the source dies
# silently for the rest of the month - which is exactly what happened.
#
# Lower this (or set BRAVE_MAX_QUERIES) to trade coverage for cost; the slice
# rotates, so a smaller budget still reaches every query over several days.
# 0 (the default) means no cap: run every query.
_BRAVE_MAX_QUERIES = int(os.environ.get("BRAVE_MAX_QUERIES", "0") or 0)


def _brave_query_slice() -> list[str]:
    """A rotating window of _WEB_QUERIES, so a smaller per-run budget still
    covers every query over time instead of permanently ignoring the tail.
    Rotates by day-of-year, which is stable within a run and across the two
    daily runs, so both of a day's runs search the same themes."""
    from datetime import date
    if _BRAVE_MAX_QUERIES < 0:
        return []               # 2026-12-04: a negative budget asks nothing (the 2-hour schedule passes -1)
    cap = _BRAVE_MAX_QUERIES or len(_WEB_QUERIES)
    if len(_WEB_QUERIES) <= cap:
        return list(_WEB_QUERIES)
    start = (date.today().timetuple().tm_yday * cap) % len(_WEB_QUERIES)
    doubled = list(_WEB_QUERIES) + list(_WEB_QUERIES)
    return doubled[start:start + cap]


def scrape_brave_search() -> list[dict]:
    """
    Brave Search API - official web search over company career pages.

    This scraper reports WHY it returned nothing. The previous version read
    `data["web"]["results"]` without ever checking the HTTP status, so a 401
    (revoked key), a 429 (rate limit) and a quota-exhausted response all
    decoded as valid JSON with no "web" key and printed a cheerful
    "[Brave] 0 jobs" - indistinguishable from a genuinely empty search. It
    silently returned 0 for two days before anyone noticed.

    Three distinct causes are now separated in the output:
      1. HTTP/auth/quota failure  -> status code + Brave's error message
      2. API returned results but our own filters removed them all
         (_SKIP_DOMAINS deliberately excludes the big job boards, so a shift
         in Brave's ranking toward LinkedIn et al. looks like "no results")
      3. The search genuinely found nothing
    """
    api_key = os.environ.get("BRAVE_API_KEY")
    if not api_key:
        print("  [Brave] BRAVE_API_KEY not set, skipping.")
        return []

    results = []
    seen_urls: set[str] = set()
    # Filter funnel - distinguishes "API gave us nothing" from "we dropped it all"
    raw_hits = queries_ok = 0
    drop_domain = drop_keyword = drop_dupe = 0
    http_errors: dict[int, int] = {}
    quota_note = ""

    # Stay inside the free tier. 29 queries x 2 scheduled runs/day is 1,740 a
    # month against a 2,000 allowance, which leaves no room for manual runs or
    # local testing - and it duly ran out. A smaller per-run budget, rotated so
    # every query still gets used across runs, keeps total usage well under the
    # cap while losing almost nothing: this source yields ~15 jobs out of ~8,900.
    queries = _brave_query_slice()

    for qi, query in enumerate(queries):
        r = None
        try:
            # Free tier allows 1 query/second; retry a throttled query twice
            # with backoff before giving up on it.
            for attempt in (1, 2, 3):
                r = _guarded_get(
                    "https://api.search.brave.com/res/v1/web/search",
                    headers={
                        "Accept": "application/json",
                        "Accept-Encoding": "gzip",
                        "X-Subscription-Token": api_key,
                    },
                    params={
                        "q": query,
                        "count": 20,
                        "country": "de",
                        "search_lang": "en",
                        "freshness": "pw",  # past week
                    },
                    timeout=15,
                )
                if r.status_code == 429 and attempt < 3:
                    time.sleep(2 * attempt)
                    continue
                break

            # Record remaining quota once - this is what makes a future
            # quota exhaustion diagnosable from the log alone.
            if qi == 0:
                remaining = (r.headers.get("X-RateLimit-Remaining")
                             or r.headers.get("x-ratelimit-remaining"))
                if remaining:
                    quota_note = f" | quota remaining: {remaining}"

            # Auth/quota failures affect every query, so fail fast instead of
            # making 28 more doomed calls.
            if r.status_code in (401, 403):
                detail = (r.text or "")[:160].replace("\n", " ")
                print(f"  [Brave] AUTH FAILED (HTTP {r.status_code}) \u2014 key rejected. "
                      f"Regenerate BRAVE_API_KEY at api-dashboard.search.brave.com "
                      f"and update the repo secret. Detail: {detail}")
                return []
            if r.status_code == 402:
                # Payment Required = the free tier's monthly allowance is spent.
                # Account-level, so every remaining query would fail too. It
                # resets on its own at the start of the next billing month.
                print(f"  [Brave] MONTHLY QUOTA EXHAUSTED (HTTP 402{quota_note}). "
                      f"The included $5/month credit covers ~1,000 requests and resets "
                      f"automatically at the start of the billing month. "
                      f"Reduce _BRAVE_MAX_QUERIES if it keeps running out.")
                return []
            if r.status_code != 200:
                http_errors[r.status_code] = http_errors.get(r.status_code, 0) + 1
                time.sleep(1.1)
                continue

            data = r.json()
            web_results = data.get("web", {}).get("results", []) or []
            raw_hits += len(web_results)
            queries_ok += 1

            for item in web_results:
                url = item.get("url", "")
                title = item.get("title", "")
                snippet = item.get("description", "")

                if not url or not title:
                    continue
                if url in seen_urls:
                    drop_dupe += 1
                    continue

                try:
                    domain = url.split("/")[2].replace("www.", "")
                except IndexError:
                    continue
                if any(skip in domain for skip in _SKIP_DOMAINS):
                    drop_domain += 1
                    continue

                title_lower = title.lower()
                url_lower = url.lower()
                if not any(kw in title_lower or kw in url_lower for kw in (
                    "job", "career", "stelle", "position", "work", "hiring",
                    "data", "machine", "analyst", "engineer", "scientist",
                    "werkstudent", "praktikum", "internship",
                )):
                    drop_keyword += 1
                    continue
                if _WEB_LISTING_TITLE_RE.search(title):
                    drop_keyword += 1     # directory page, not a posting
                    continue

                seen_urls.add(url)
                parts = domain.split(".")
                company = parts[-2].title() if len(parts) >= 2 else domain

                # Fetch full description from the page
                # 2026-12-11: and score it only when the page is the ad
                # (ad_page.verdict, as for the web search): a list of jobs, a
                # search page, a home page or a site's header keeps the snippet
                # and goes to the list to check by hand with a sentence saying
                # why. JOBHUNTER_WEB_AD_CHECK=off keeps the longer of page
                # text and snippet, as before.
                # Follow-up of the same day: such a row is no row known by
                # title only (_by_hand, which skipped the English, experience,
                # senior-title and master's filters). It carries the reason
                # (_page_not_ad): main asks its page no second time, judges it
                # on its snippet like any row and lists it by hand after every
                # check (main._web_rows_by_hand). The page text read is kept
                # beside it (_page_text, 5,000 characters at most, as
                # web_search.PAGE_TEXT_CHARS) for the place checks only.
                import ad_page
                hand_why = ""
                if ad_page.check_on():
                    facts: dict = {}
                    full_desc = _fetch_full_description(url, facts=facts)
                    ad_text, hand_why = ad_page.verdict(title, full_desc, facts, ad_page.MIN_CHARS)
                    description = ad_text or snippet
                else:
                    full_desc = _fetch_full_description(url)
                    description = full_desc if len(full_desc) > len(snippet) else snippet

                # Don't blindly tag as "Germany" - extract the actual location
                # from the description so the location filter can do its job.
                location_hint = _extract_location_hint(description) or _extract_location_hint(snippet)

                row = job(
                    title=title,
                    company=company,
                    location=location_hint,
                    url=url,
                    source="BraveSearch",
                    description=description,
                )
                if hand_why:
                    row["_page_not_ad"] = hand_why
                    row["_hand_note"] = ad_page.hand_note(hand_why)
                    if (full_desc or "").strip():
                        row["_page_text"] = full_desc.strip()[:5000]
                results.append(row)
            time.sleep(1.1)
        except Exception as e:
            print(f"  [Brave] query failed: {e}")
            time.sleep(1.1)
            continue

    print(f"  [Brave] {len(results)} jobs "
          f"({queries_ok}/{len(queries)} queries ok, {raw_hits} raw hits{quota_note})")
    if http_errors:
        detail = ", ".join(f"HTTP {code} x{n}" for code, n in sorted(http_errors.items()))
        print(f"  [Brave] request failures: {detail}"
              + (" \u2014 429 means the rate limit was hit" if 429 in http_errors else ""))
    if raw_hits and not results:
        print(f"  [Brave] all {raw_hits} results were filtered out "
              f"(job-board domain: {drop_domain}, no job keyword: {drop_keyword}, "
              f"duplicate: {drop_dupe}) \u2014 the API is healthy, our filters removed everything")
    elif queries_ok and not raw_hits:
        print("  [Brave] API healthy but returned no web results at all "
              "(freshness=past week may be too narrow)")
    return results


# -- 10b. Web search through the Claude API (until 13 December 2026) ------------

def scrape_claude_web_search() -> list[dict]:
    """Web search through the Claude API in place of Brave, within a daily cap
    in US dollars; see web_search.py. Started in the background."""
    import web_search
    return web_search.run()


# -- 10c. Two open job APIs (2026-12-27, open_index.py) ------------------------

def scrape_open_index() -> list[dict]:
    """The open index of employers' own job pages (freehire.me)."""
    import open_index
    return open_index.read_index()


def scrape_student_board() -> list[dict]:
    """Student jobs and internships for which English is enough (workingstudentjobs.de)."""
    import open_index
    return open_index.read_student_board()


def scrape_entry_list() -> list[dict]:
    """The open list of student, internship and junior jobs of 240 employers (2026-12-28)."""
    import open_index
    return open_index.read_entry_list()


# -- 11. Web search (DuckDuckGo - finds jobs on ANY company website) -----------

# Domains already covered by other scrapers - skip to avoid duplicates
_SKIP_DOMAINS = {
    "linkedin.com", "indeed.com", "glassdoor.com", "stepstone.de",
    "xing.com", "monster.de", "karriere.at", "jobs.ch", "jobware.de",
    "greenhouse.io", "lever.co", "workday.com", "smartrecruiters.com",
    "recruitee.com", "bamboohr.com", "join.com", "jobteaser.com",
    # Aggregators-of-aggregators and listing portals. A search hit on
    # these is a directory PAGE, not a posting - the 2026-08-16 digest
    # carried "Praktikum bei Telekom AG - freie Praktikumsplätze" (a
    # Praktikumsstellen index page) at score 72, and a Jobgether remint
    # of a SIXT Portugal role at 78. Real postings on real career pages
    # still come through; these hosts never carry one.
    "jobgether.com", "praktikumsstellen.de", "praktikum.info",
    "studentjob.de", "jooble.org", "talent.com", "whatjobs.com",
    "jobrapido.com", "kimeta.de", "stellenanzeigen.de",
    "meinestadt.de", "jobboerse.de", "renego.de", "jobisjob.de",
}

# Listing-page TITLES that survive the domain screen on unknown hosts:
# "freie Praktikumsplätze bei X", "127 Werkstudent Jobs in Köln", ...
_WEB_LISTING_TITLE_RE = re.compile(
    r"freie\s+(praktikumsplätze|stellen)|praktikumsplätze\s+bei"
    r"|\b\d+\s+(\w+\s+){0,2}(jobs?|stellen(angebote)?)\b"
    r"|stellenangebote\s|jobbörse|top\s+\d+\s",
    re.IGNORECASE,
)

# Broad queries designed to surface jobs on company career pages.
# Werkstudent-only across the four tracks, anchored on the Bonn commute belt
# (Bonn / Köln / Düsseldorf) plus genuinely Germany-remote roles.
# Used by the Brave + DuckDuckGo web-search scrapers.
_WEB_QUERIES = [
    # Core Werkstudent + track, Germany-wide (remote ads surface here)
    '"werkstudent" "data science" Germany',
    '"werkstudent" "machine learning" Germany',
    '"werkstudent" "artificial intelligence" OR "künstliche intelligenz"',
    '"werkstudent" "data analyst" OR "datenanalyse"',
    '"working student" "data" Germany "English"',
    '"working student" "AI" OR "machine learning" Germany "English"',
    # Commute belt: Bonn / Köln / Düsseldorf
    '"werkstudent" data Bonn',
    '"werkstudent" data Köln OR Cologne',
    '"werkstudent" "künstliche intelligenz" Köln OR Bonn',
    '"werkstudent" data Düsseldorf',
    '"werkstudent" informatik Bonn OR Köln',
    '"werkstudent" python Bonn OR Köln OR Düsseldorf',
    # German phrasings and adjacent student-employment forms
    '"studentische hilfskraft" "data science" OR "machine learning"',
    '"studentische hilfskraft" informatik Bonn OR Köln',
    '"werkstudent" "business intelligence" OR "power bi"',
    '"werkstudent" "softwareentwicklung" python Köln OR Bonn',
    # Remote within Germany
    '"werkstudent" remote "data" Deutschland',
    '"working student" remote Germany "English"',
    '"werkstudent" "100% remote" OR "deutschlandweit"',
    '"werkstudent" "machine learning" OR "LLM" remote',
    # Regular full-time, entry level (2026-10-14)
    '"junior data scientist" Germany "English" remote OR hybrid',
    '"junior machine learning engineer" Germany "English"',
    '"junior data analyst" NRW OR Köln OR Düsseldorf OR Bonn "English"',
    '"entry level" "AI engineer" Germany "English" hybrid',
]


def _extract_location_hint(text: str) -> str:
    """
    Cheap heuristic to pull a location hint from a JD description.
    Returns the first matching city/country phrase, or empty string if none.
    Used for web-search scrapers where we don't get a structured location field.
    Returning empty is now SAFE for keep-on-unknown: main.py's location filter
    treats empty as 'pass through to the scorer'.
    """
    t = text.lower()[:3000]
    # German cities first - expanded list per recall fix
    GERMAN_CITIES = (
        "berlin", "munich", "münchen", "muenchen", "hamburg", "frankfurt",
        "köln", "cologne", "düsseldorf", "duesseldorf", "stuttgart", "leipzig",
        "bochum", "dortmund", "essen", "bonn", "germany", "deutschland",
        # Newly added cities - expanded recall
        "heidelberg", "nürnberg", "nuernberg", "nuremberg",
        "mannheim", "karlsruhe", "aachen", "bremen",
        "hannover", "hanover", "mainz", "wiesbaden",
        "münster", "muenster", "augsburg", "freiburg",
        "bielefeld", "dresden", "duisburg", "wuppertal",
        "kiel", "lübeck", "luebeck", "rostock", "jena",
        "kassel", "braunschweig",
    )
    for city in GERMAN_CITIES:
        if city in t:
            return city.title()
    # Other places - surface them so the location filter can drop accordingly
    for place in ("london", "paris", "amsterdam", "madrid", "warsaw", "milan",
                  "new york", "san francisco", "boston", "toronto",
                  "sydney", "dubai", "singapore", "mumbai", "bangalore",
                  "são paulo", "bogotá", "remote", "worldwide", "anywhere"):
        if place in t:
            return place.title()
    return ""


# -- Page text with its lines, and a cut that keeps the language lines (2026-11-16) --
# get_text(" ") joined a job page into ONE line, so a requirements list read
# "... English and German skills Strong analytical skills ..." and nothing told
# where an item ended. The German-level gate then took the "strong" of the next
# item for the level of German, and a softener of the next item ("Idealerweise
# Auslandserfahrung") excused a hard demand. get_text("\n") is no answer either:
# it breaks at every inline tag, also inside "<b>fluent</b> German".
_BLOCK_TAGS = ("p", "div", "li", "ul", "ol", "tr", "table", "section", "article", "h1", "h2", "h3",
               "h4", "h5", "h6", "dt", "dd", "blockquote", "pre", "hr")
_LANGUAGE_LINES_KEPT = 3


def _block_text(node) -> str:
    """Text of an HTML node: a line break at block elements and <br>, a space
    between inline pieces, no empty lines."""
    for br in node.find_all("br"):
        br.insert_before("\n")
        br.unwrap()            # not replace_with: html.parser may nest the following text in the <br>
    for tag in node.find_all(_BLOCK_TAGS):
        tag.insert_before("\n")
        tag.insert_after("\n")
    lines = (" ".join(line.split()) for line in node.get_text(" ").split("\n"))
    return "\n".join(line for line in lines if line)


def _cut_keeping_language_lines(text: str, limit: int) -> str:
    """`text` cut to `limit` characters without losing what the ad says about
    languages. Job pages often state the language requirement near the end: on
    2026-11-16, four of 25 ads read again in full demanded fluent German in a
    line the 3,000-character cut had removed, so neither the pre-screen nor the
    scorer ever saw it. Up to three such lines from the removed part are kept
    behind a "[...]" line, and the total stays within `limit`."""
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    if cut < limit * 0.6:
        cut = limit                                    # no line end near the cut: flattened text
    kept = []
    for line in text[cut:].split("\n"):
        line = line.strip()
        found = _evidence._RE_DEMAND_MENTION.search(_evidence._fold(line)) if line else None
        if not found:
            continue
        if len(line) > 300:                            # no line structure: a window around the mention
            start = max(0, found.start() - 150)
            line = line[start:start + 300].strip()
        kept.append(line)
        if len(kept) == _LANGUAGE_LINES_KEPT:
            break
    if not kept:
        return text[:limit]
    tail = "\n[...]\n" + "\n".join(kept)
    if len(tail) >= limit:
        return text[:limit]                            # a limit too small to hold the lines
    return text[:max(0, min(cut, limit - len(tail)))].rstrip() + tail


# Page blocks that hold a salary note, not the ad (see _fetch_full_description).
_RE_PAY_NOTE_CLASS = re.compile(r"compensation|salary|pay-range|payrange", re.IGNORECASE)


# -- What a page says about itself, for the web-search page check (2026-12-11) --
# _fetch_full_description(url, facts={}) fills `facts` from the same answer it
# reads the text from, and ad_page.verdict decides with them whether that text
# is the ad: what kind of text it is ("api" for SmartRecruiters' interface,
# "xing" for XING's JobPosting, else "page"), the page's headings (<title>,
# og:title, up to three h1 and three h2), every schema.org JobPosting in it as
# {title, text} (every JSON-LD block, also inside lists, @graph and ItemList
# items, and microdata), and where the text came from ("ld", "selector" or
# "fallback"). They are read before the noise removal, which drops the
# <header> an h1 often stands in and the JSON-LD scripts. No request is added.
_FACT_POSTINGS = 30         # JobPostings kept from one page at most
_FACT_HEAD_CHARS = 300


def _page_heads(soup) -> list[str]:
    """<title>, og:title, up to three h1 and three h2 of a page."""
    heads = [soup.title.get_text(" ", strip=True) if soup.title else ""]
    og = soup.find("meta", attrs={"property": "og:title"})
    heads.append(str(og.get("content") or "") if og else "")
    for name in ("h1", "h2"):
        heads += [h.get_text(" ", strip=True) for h in soup.find_all(name, limit=3)]
    return [" ".join(h.split())[:_FACT_HEAD_CHARS] for h in heads if h and h.strip()]


def _posting_text(description) -> str:
    """A JobPosting's description as the JSON-LD path below reads it."""
    return _cut_keeping_language_lines(_block_text(BeautifulSoup(str(description or ""), "html.parser")), 5000)


def _page_postings(html: str, soup) -> list[dict]:
    """Every JobPosting of a page as {title, text}: JSON-LD, then microdata."""
    postings = []
    for d in _jsonld_jobpostings(html)[:_FACT_POSTINGS]:
        title = d.get("title") or d.get("name") or ""
        postings.append({"title": " ".join(_html.unescape(str(title)).split()),
                         "text": _posting_text(d.get("description"))})

    def prop(name):
        return re.compile(rf"(?:^|\s){name}(?:\s|$)")
    for el in soup.find_all(attrs={"itemtype": re.compile(r"schema\.org/JobPosting", re.IGNORECASE)},
                            limit=_FACT_POSTINGS):
        if len(postings) >= _FACT_POSTINGS:
            break
        t = el.find(attrs={"itemprop": prop("title")})
        d = el.find(attrs={"itemprop": prop("description")})
        title = (t.get("content") or t.get_text(" ", strip=True)) if t else ""
        text = _posting_text(d.get("content") or str(d)) if d else ""   # str(d): the page itself stays as it is
        postings.append({"title": " ".join(str(title).split()), "text": text})
    return postings


def _fetch_full_description(url: str, once: list | None = None, facts: dict | None = None) -> str:
    """Visit a URL and extract meaningful text from the page. With `once` (a
    list) the page is asked one time, without the retry, and the status of the
    answer is appended: the LinkedIn lane waits out a refusal itself (2026-12-04).
    What the last request was answered is kept for the caller on this thread
    (_PAGE_ANSWER), and a refused page is not asked again at once (2026-12-09,
    follow-up; "What a page fetch was answered" above). With `facts` (a dict)
    it is filled from the same answer for the web-search page check
    (2026-12-11, _page_heads above); the text returned is the same with or
    without it."""
    _answer_reset()
    if isinstance(facts, dict):
        facts.clear()
        facts.update(kind="", heads=[], postings=[], text_from="")
    # SmartRecruiters: the public posting-detail API returns the ad as
    # structured sections, which is both more reliable and lighter than
    # scraping the rendered job page.
    m = _SR_URL_RE.search(url or "")
    if m and not getattr(_TEXT_ASKING, "again", False) and _ask_take():
        text = _sr_posting_text(m.group(1), m.group(2))
        if text:
            if isinstance(facts, dict):
                facts["kind"] = "api"
            return text
    # XING: the generic extractor below returned the "similar jobs" widget
    # instead of the ad; the page's JSON-LD JobPosting is the real text.
    if re.search(r"xing\.com/jobs/", url or "") and _ask_take():
        steps = len(getattr(_PAGE_ANSWER, "statuses", None) or [])
        text = _xing_fetch_description(url)
        if text:
            if isinstance(facts, dict):
                facts["kind"] = "xing"
            return text[:6000]
        if len(getattr(_PAGE_ANSWER, "statuses", None) or []) == steps:
            _answer_step("error")              # the request itself failed
        # A refusal of that request is a refusal of this very page: the
        # generic read below would ask it again at once (2026-12-09, follow-up).
        leave = getattr(_TEXT_ASKING, "on", False)
        if getattr(_PAGE_ANSWER, "refused", False) and (leave or refused_page_later()):
            if leave:
                _text_refuse(url)
            _body_note(url, f"HTTP {getattr(_PAGE_ANSWER, 'status', '')}")
            return ""
    if not _robots_exempt(url) and not _robots.allowed(url):
        _body_note(url, "robots.txt")
        _answer_step("robots")
        return ""
    if not _ask_take():
        return ""                          # the later text fetch has sent this page's requests
    steps = len(getattr(_PAGE_ANSWER, "statuses", None) or [])
    try:
        r = _guarded_get(url, headers=HEADERS, timeout=10)
        _answer_note(url, r)
        leave = getattr(_TEXT_ASKING, "on", False)     # the later text fetch (2026-12-09)
        if once is not None:
            once.append(r.status_code)
        elif leave and _is_refusal(url, r.status_code):
            _text_refuse(url)              # not asked again at once (its host is waited out or left alone)
        elif _is_refusal(url, r.status_code) and refused_page_later():
            pass                           # left for later, not asked again at once (2026-12-09, follow-up)
        elif r.status_code in (429, 500, 502, 503, 504) and _ask_left():
            # One paced retry: a throttled or briefly failing page is not a
            # verdict on the ad (43 of 101 body fetches failed on 2026-11-11).
            # Not made when the later text fetch's host has refused meanwhile
            # (2026-12-09, follow-up).
            time.sleep(2.0)
            if _host_quiet() and _ask_take():
                r = _guarded_get(url, headers=HEADERS, timeout=15)
                _answer_note(url, r)
                if leave and _is_refusal(url, r.status_code):
                    _text_refuse(url)
        if r.status_code != 200:
            _body_note(url, f"HTTP {r.status_code}")
            return ""
        if "pdf" in ((getattr(r, "headers", {}) or {}).get("content-type", "") or "").lower():
            _body_note(url, "PDF")             # binary, no page text to extract
            return ""
        # The page decoded once, by its real character set (2026-12-11,
        # _response_text): r.text read a UTF-8 page without a charset in its
        # header as ISO-8859-1.
        html = _response_text(r) if page_charset_on() else r.text
        soup = None
        if isinstance(facts, dict):
            # What the page says about itself, from this same answer and
            # before the noise removal (2026-12-11, see _page_heads).
            facts["kind"] = "page"
            try:
                soup = BeautifulSoup(html, "html.parser")
                facts["heads"] = _page_heads(soup)
                facts["postings"] = _page_postings(html, soup)
            except Exception:
                pass                           # the text below does not depend on them
        # Second path: schema.org JobPosting. Script-rendered career pages
        # ship an empty <main> but still carry the whole ad as JSON-LD.
        try:
            ld = _parse_jsonld_jobposting(html)
            if ld and ld.get("description"):
                ld_text = _block_text(BeautifulSoup(str(ld["description"]), "html.parser"))
                if len(ld_text) > 200:
                    _body_note(url, "ok")
                    if isinstance(facts, dict):
                        facts["text_from"] = "ld"
                    return _cut_keeping_language_lines(ld_text, 5000)
        except Exception:
            pass
        if soup is None:
            soup = BeautifulSoup(html, "html.parser")

        # Remove noise
        for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
            tag.decompose()

        # Try to find the main job content block first
        for selector in [
            # LinkedIn's own container for the ad text. Without it the generic
            # "description" selector below took the first element whose class
            # CONTAINS the word, and on a page with a pay range that is the
            # salary note ("compensation--above-description"): about one
            # LinkedIn ad in ten was judged on "This range is provided by
            # <employer>. Your actual pay will be based on your skills and
            # experience" instead of its text (2026-11-17, 18 of 188 pages).
            "div.show-more-less-html__markup", "[class*='description__text']",
            "[class*='job-description']", "[class*='job-detail']",
            "[class*='description']", "[class*='content']",
            "main", "article", "[role='main']",
        ]:
            # The first element that is not a pay note, not just the first.
            el = next((e for e in soup.select(selector, limit=8)
                       if not _RE_PAY_NOTE_CLASS.search(" ".join(e.get("class") or []))), None)
            if el:
                text = _block_text(el)
                if len(text) > 200:
                    _body_note(url, "ok")
                    if isinstance(facts, dict):
                        facts["text_from"] = "selector"
                    return _cut_keeping_language_lines(text, 3000)

        # Fallback: full page text
        text = _cut_keeping_language_lines(_block_text(soup), 3000)
        _body_note(url, "ok" if len(text) > 200 else "no text")
        if isinstance(facts, dict):
            facts["text_from"] = "fallback"
        return text
    except Exception as e:
        _body_note(url, type(e).__name__)
        if len(getattr(_PAGE_ANSWER, "statuses", None) or []) == steps:
            _answer_step("error")              # no answer at all
        return ""


def scrape_web_search() -> list[dict]:
    """
    Two-stage web search:
    1. DuckDuckGo finds relevant URLs across the entire web
    2. We visit each URL and fetch the full job description
    """
    try:
        from duckduckgo_search import DDGS  # type: ignore
    except ImportError:
        print("  [WebSearch] duckduckgo-search not installed, skipping.")
        return []

    # Stage 1: collect candidate URLs from DDG
    candidates = []  # list of (url, title, snippet, company)
    seen_urls: set[str] = set()

    try:
        ddgs = DDGS()
        for query in _WEB_QUERIES:
            try:
                hits = list(ddgs.text(
                    query,
                    max_results=30,
                    region="de-de",
                    timelimit="w",
                ))
                for h in hits:
                    url = h.get("href", "")
                    title = h.get("title", "")
                    snippet = h.get("body", "")

                    if not url or not title or url in seen_urls:
                        continue

                    try:
                        domain = url.split("/")[2].replace("www.", "")
                    except IndexError:
                        continue
                    if any(skip in domain for skip in _SKIP_DOMAINS):
                        continue

                    title_lower = title.lower()
                    url_lower = url.lower()
                    if not any(kw in title_lower or kw in url_lower for kw in (
                        "job", "career", "stelle", "position", "work", "hiring",
                        "data", "machine", "analyst", "engineer", "scientist",
                        "werkstudent", "praktikum", "internship",
                    )):
                        continue

                    seen_urls.add(url)
                    parts = domain.split(".")
                    company = parts[-2].title() if len(parts) >= 2 else domain
                    candidates.append((url, title, snippet, company))

                time.sleep(2)
            except Exception as e:
                print(f"  [WebSearch] query '{query[:40]}' failed: {e}")
                continue
    except Exception as e:
        print(f"  [WebSearch] DDG search failed: {e}")

    print(f"  [WebSearch] Found {len(candidates)} candidate URLs, fetching full descriptions...")

    # Stage 2: visit each URL and fetch full description
    results = []
    for url, title, snippet, company in candidates:
        full_desc = _fetch_full_description(url)
        # Use full description if we got something meaningful, else fall back to snippet
        description = full_desc if len(full_desc) > len(snippet) else snippet
        # Extract real location from description rather than tagging "Germany"
        location_hint = _extract_location_hint(description) or _extract_location_hint(snippet)
        results.append(job(
            title=title,
            company=company,
            location=location_hint,
            url=url,
            source="WebSearch",
            description=description,
        ))
        time.sleep(1)  # be polite

    print(f"  [WebSearch] {len(results)} jobs with full descriptions")
    return results


# -- 12. Amazon Jobs API (custom public JSON) ---------------------------------
# Amazon is the largest single tech employer in Germany. Their own API is
# public, no auth, returns JSON. We run multiple queries because their search
# only matches the query string, not a category.

_AMAZON_API = "https://www.amazon.jobs/en/search.json"
_AMAZON_QUERIES = (
    "machine learning", "data scientist", "applied scientist",
    "AI engineer", "data engineer", "ML engineer",
    "research scientist", "applied AI", "data analyst",
    "software development engineer ML", "scientist intern",
    "machine learning intern", "data science intern",
)


def scrape_amazon() -> list[dict]:
    """
    Scrape Amazon Jobs for Germany-based AI/ML/data roles via their public API.
    Runs multiple targeted queries and dedupes by job_path.
    """
    seen_paths: set[str] = set()
    results: list[dict] = []

    for q in _AMAZON_QUERIES:
        try:
            r = _guarded_get(
                _AMAZON_API,
                params={
                    "base_query": q,
                    "country": "DEU",  # Germany only at API level
                    "result_limit": 100,
                    "offset": 0,
                },
                headers=HEADERS,
                timeout=15,
            )
            if r.status_code != 200:
                continue
            for jb in r.json().get("jobs", []) or []:
                path = jb.get("job_path", "")
                if not path or path in seen_paths:
                    continue
                seen_paths.add(path)
                title = jb.get("title", "") or ""
                location = (
                    jb.get("normalized_location", "")
                    or jb.get("location", "")
                    or "Germany"
                )
                url = "https://www.amazon.jobs" + path
                desc = (
                    jb.get("description_short", "")
                    or jb.get("description", "")
                    or ""
                )
                posted = jb.get("posted_date", "") or jb.get("updated_time", "")
                results.append(job(
                    title=title,
                    company="Amazon",
                    location=location,
                    url=url,
                    source="Amazon",
                    description=desc,
                    posted_at=posted,
                ))
            time.sleep(0.6)  # be polite to Amazon's endpoint
        except Exception as e:
            print(f"  [Amazon] query '{q}' failed: {e}")
            continue

    print(f"  [Amazon] {len(results)} jobs (deduped across {len(_AMAZON_QUERIES)} queries)")
    return results


# -- 13. Personio XML feeds ---------------------------------------------------
# Personio is the German Mittelstand's favourite HR system. Each company has
# a public XML feed at {slug}.jobs.personio.de/xml - no auth, full descriptions.

def _personio_text(el, tag):
    """Find a child tag by name and return its text, or empty string."""
    if el is None:
        return ""
    child = el.find(tag)
    if child is None:
        return ""
    return (child.text or "").strip()


def _personio_id_before_utf8(url: str, title: str, company: str) -> str:
    """The id an ad got while the feed was read as ISO-8859-1 (until
    2026-12-02): made from its title with every non-ASCII character garbled.
    On 2 December 2026, 392 of the 870 ads in the 75 live feeds had such a
    title. Without this, each of them would have looked new once, gone through
    the filters again and filled the run's limit of ads let past the age rule
    (with the warning that the memory of seen ads may have been reset)."""
    garbled = title.encode("utf-8", "replace").decode("latin-1")
    return make_id(url, _visible(garbled).strip(), company)


def scrape_personio() -> list[dict]:
    """
    Iterate PERSONIO_SLUGS, parse each company's XML feed, return all positions.
    Catches German AI/ML/Mittelstand companies that 404 on Greenhouse.
    """
    results: list[dict] = []
    for slug in PERSONIO_SLUGS:
        try:
            r = _guarded_get(
                f"https://{slug}.jobs.personio.de/xml",
                headers=HEADERS,
                timeout=15,
            )
            if r.status_code != 200:
                continue
            # The feeds answer "text/xml" without a charset, so r.text is
            # ISO-8859-1 by HTTP's old default and "Köln" became "KÃ¶ln"
            # (2026-12-01: four GESIS internships in Köln dropped as on-site
            # outside NRW). The bytes are UTF-8, as the feeds declare.
            soup = BeautifulSoup(_utf8_text(r), "xml")
            positions = soup.find_all("position")
            company_name = slug.replace("-", " ").title()
            rows: list[dict] = []

            for pos in positions:
                title = _personio_text(pos, "name") or _personio_text(pos, "title")
                if not title:
                    continue
                location = (
                    _personio_text(pos, "office")
                    or _personio_text(pos, "location")
                    or "Germany"
                )
                # Personio URLs come either as <url> or constructed via id
                url = _personio_text(pos, "url")
                if not url:
                    pid = _personio_text(pos, "id")
                    url = f"https://{slug}.jobs.personio.de/job/{pid}" if pid else ""

                # Build description from nested <jobDescription> blocks
                desc_parts: list[str] = []
                for jd in pos.find_all("jobDescription"):
                    section = _personio_text(jd, "name")
                    body = _personio_text(jd, "value")
                    if section:
                        desc_parts.append(section)
                    if body:
                        desc_parts.append(body)
                # Fallback: <recruitingCategory> or any <description>
                if not desc_parts:
                    fallback = (
                        _personio_text(pos, "description")
                        or _personio_text(pos, "subcompany")
                        or _personio_text(pos, "recruitingCategory")
                    )
                    if fallback:
                        desc_parts.append(fallback)
                desc_raw = "\n\n".join(desc_parts)
                # Strip nested HTML (Personio descriptions are often HTML inside XML)
                desc = BeautifulSoup(desc_raw, "html.parser").get_text(separator="\n")

                posted = _personio_text(pos, "createdAt") or _personio_text(pos, "createdDate")

                row = job(
                    title=title,
                    company=company_name,
                    location=location,
                    url=url,
                    source="Personio",
                    description=desc,
                    posted_at=posted,
                )
                # An ad already seen under its garbled title keeps that id.
                if not title.isascii():
                    seen_as = _personio_id_before_utf8(url, title, company_name)
                    if seen_as in KNOWN_JOB_IDS:
                        row["id"] = seen_as
                rows.append(row)
                results.append(row)
            if positions:
                _board_read("scrape_personio", "Personio", slug, rows)
            time.sleep(0.4)
        except Exception as e:
            print(f"  [Personio/{slug}] failed: {e}")
            continue

    print(f"  [Personio] {len(results)} jobs across {len(PERSONIO_SLUGS)} companies")
    return results


# -- 14. SmartRecruiters API (enterprise ATS) ---------------------------------
# Used by Bosch, Continental, Visa, Roland Berger, and many other large
# industrial/consultancy employers. Public API, country pre-filter, no auth.

_SR_API = "https://api.smartrecruiters.com/v1/companies/{slug}/postings"
# Only run the SR scraper if a relevant role title or function. Postings list
# does NOT include the full description - that requires per-posting fetch.
# We keep description as the company industry + function as a stub; main.py
# filters and Claude will see title + this stub.

# Kept for reference and for callers that still pre-screen titles; the
# scraper itself no longer filters on it (see _SR_QUERIES).
_SR_RELEVANT_KEYWORDS = (
    "data", "ai", "ml", "machine learning", "artificial intelligence",
    "scientist", "analyst", "intern", "praktikum", "research", "applied",
    "engineer", "developer", "software", "python", "junior", "graduate",
    "associate", "computer", "informatik",
    "werkstudent", "working student", "student", "praktik", "hiwi",
    "trainee", "teilzeit", "part-time", "part time",
)

# The postings API takes a free-text `q`. Until 2026-10-04 the scraper walked
# the first 500 German postings of each company and kept titles matching an
# AI/data keyword list that had NO student-form terms: "Werkstudent IT" and
# "Working Student Cloud Infrastructure" were dropped at the scraper, and
# Bosch (720+ German postings) and Bertelsmann (900+) were cut off half-way.
# Asking the API for the employment forms the pipeline actually hunts is both
# complete and smaller. Verified live for BoschGroup: 44 / 36 / 88 / 179 hits
# for the first four queries, against 720 German postings in total.
_SR_QUERIES = ("working student", "werkstudent", "intern", "praktikum",
               "student", "teilzeit", "part-time",
               # regular full-time, entry level (2026-10-14)
               "junior", "graduate", "entry level", "berufseinsteiger",
               "data scientist", "machine learning", "ai engineer")
_SR_MAX_PER_QUERY = 1000          # ten pages; no configured company is near it

_SR_URL_RE = re.compile(r"jobs\.smartrecruiters\.com/([^/?#]+)/(\d+)")


def _sr_posting_text(slug: str, pid: str) -> str:
    """The ad itself, from the public posting-detail API. The listing carries
    no description, so without this a SmartRecruiters row is metadata only."""
    try:
        r = _guarded_get(f"{_SR_API.format(slug=slug)}/{pid}", timeout=15)
        if r.status_code != 200:
            return ""
        secs = ((r.json().get("jobAd") or {}).get("sections") or {})
        parts = []
        # The job text first: the language test should read the ad, not the
        # company boilerplate that follows it.
        for k in ("jobDescription", "qualifications", "additionalInformation",
                  "companyDescription"):
            html_txt = (secs.get(k) or {}).get("text") or ""
            if html_txt:
                parts.append(BeautifulSoup(html_txt, "html.parser")
                             .get_text(separator=" ", strip=True))
        return "\n".join(p for p in parts if p)[:5000]
    except Exception:
        return ""


def scrape_smartrecruiters() -> list[dict]:
    """
    For each company, ask the postings API for the student and part-time
    forms (country=de), page each answer to its end, and merge by posting id.
    The description is a metadata stub flagged `_stub`: main._fill_missing_
    bodies fetches the real ad (via _sr_posting_text) for the rows that pass
    the employment-form filter, and the language test never judges the stub.
    """
    results: list[dict] = []
    for slug in SMARTRECRUITERS_SLUGS:
        seen_ids: set[str] = set()
        try:
            for q in _SR_QUERIES:
                offset = 0
                while offset < _SR_MAX_PER_QUERY:
                    r = _guarded_get(
                        _SR_API.format(slug=slug),
                        params={"country": "de", "q": q, "limit": 100, "offset": offset},
                        timeout=15,
                    )
                    if r.status_code != 200:
                        break
                    postings = (r.json().get("content") or [])
                    if not postings:
                        break
                    for p in postings:
                        pid = str(p.get("id") or "")
                        title = p.get("name", "") or ""
                        if not pid or not title or pid in seen_ids:
                            continue
                        seen_ids.add(pid)

                        loc_obj = p.get("location", {}) or {}
                        location = (
                            loc_obj.get("fullLocation", "")
                            or ", ".join(filter(None, [
                                loc_obj.get("city", ""),
                                loc_obj.get("country", ""),
                            ]))
                            or "Germany"
                        )
                        if loc_obj.get("remote") and "remote" not in location.lower():
                            location = f"{location} (Remote)"
                        url = f"https://jobs.smartrecruiters.com/{slug}/{pid}"

                        # Listing metadata only. Useful to the employment-form
                        # filter ("Employment type: Part-time"), never to the
                        # language test - hence the _stub flag below.
                        industry = (p.get("industry") or {}).get("label", "")
                        function = (p.get("function") or {}).get("label", "")
                        department = (p.get("department") or {}).get("label", "")
                        experience = (p.get("experienceLevel") or {}).get("label", "")
                        employment = (p.get("typeOfEmployment") or {}).get("label", "")
                        desc_parts = [
                            f"Industry: {industry}" if industry else "",
                            f"Function: {function}" if function else "",
                            f"Department: {department}" if department else "",
                            f"Experience level: {experience}" if experience else "",
                            f"Employment type: {employment}" if employment else "",
                        ]
                        row = job(
                            title=title,
                            company=slug,
                            location=location,
                            url=url,
                            source="SmartRecruiters",
                            description="\n".join(filter(None, desc_parts)),
                            posted_at=p.get("releasedDate", "") or "",
                        )
                        row["_stub"] = True
                        results.append(row)

                    if len(postings) < 100:
                        break
                    offset += 100
                    time.sleep(0.3)
                time.sleep(0.2)
            time.sleep(0.3)
        except Exception as e:
            print(f"  [SmartRecruiters/{slug}] failed: {e}")
            continue

    print(f"  [SmartRecruiters] {len(results)} relevant jobs across {len(SMARTRECRUITERS_SLUGS)} companies")
    return results


# -- 15. Workday CXS API (public POST endpoint) -------------------------------
# Each Workday-using company exposes a hosted career site at
# {tenant}.wd{N}.myworkdayjobs.com/{site}. The page is backed by the CXS API:
#   POST  https://{host}/wday/cxs/{tenant}/{site}/jobs        - list jobs
#   GET   https://{host}/wday/cxs/{tenant}/{site}/job/{path}  - job detail
# Public, no auth. Tenant slug + Workday region (wd1, wd3, wd5, wd12) + site
# name vary per company and must be discovered manually (browser network tab).
# We pre-filter at title level to AI/ML/data-relevant roles before fetching
# the full description, otherwise tenants like NVIDIA (2000+ jobs) would
# spam ~50 description fetches per scrape.

_WD_AI_KEYWORDS = (
    "machine learning", "deep learning", "data scientist", "data science",
    "ml engineer", "ml ", "ai engineer", " ai ", "artificial intelligence",
    "applied scientist", "research scientist", "research engineer",
    "data engineer", "data analyst", "analytics", "nlp",
    "computer vision", "llm", "generative", "junior", "intern",
    "praktikum", "graduate", "associate", "entry level", "entry-level",
    "python developer", "ml ops", "mlops",
    # Student/part-time employment forms: since the Werkstudent pivot these ARE
    # the target, and Debeka/Creditreform titles carry no AI keyword at all.
    "werkstudent", "working student", "studentische", "hilfskraft", "teilzeit",
    "part-time", "software", "informatik", "student", "trainee",
)

# Search strings run on every tenant that has no explicit one. Before this,
# 15 global tenants (NVIDIA, Salesforce, Intel, Philips, Sanofi, ...) were
# walked 200 postings deep in Workday's default order and the first 30 titles
# matching ANY keyword above were kept - "Senior Software Engineer" filled the
# slots and a German working-student role was reached only by luck.
_WD_STUDENT_SEARCHES = ("working student", "intern", "werkstudent")
# Regular full-time, entry level (2026-10-14).
_WD_FULLTIME_SEARCHES = ("junior", "graduate", "data scientist", "machine learning")
_WD_JUNIOR_TITLE = re.compile(
    r"\bjunior\b|\bjr\b|graduate|entry[\s-]?level|trainee|berufseinsteiger|absolvent",
    re.IGNORECASE)
_WD_STUDENT_TITLE = re.compile(
    r"werkstudent|working\s+student|student|\bintern(ship)?s?\b|praktik|trainee"
    r"|hiwi|hilfskraft|teilzeit|part[- ]time", re.IGNORECASE)
_WD_KEEP_PER_TENANT = 40          # detail fetches per tenant (30 -> 40 with the full-time searches)
_WD_WALK_LIMIT = 200              # postings walked for the plain (no-search) pass
_WD_SEARCH_LIMIT = 100            # postings walked per search string

# Wall-clock budgets for the Workday scrapers. A scraper that exceeds
# SCRAPER_TIMEOUT_SECONDS (600) is abandoned and everything it collected is
# lost; the four full-time searches added on 2026-10-14 pushed a local run past
# it. So Workday is TWO scrapers, each with its own guard and its own budget:
#   scrape_workday_cxs           student searches + plain walk (what production
#                                ran before the change): lists stop at 80% of
#                                the budget, details at 95%
#   scrape_workday_cxs_fulltime  the entry-level full-time searches, run right
#                                after: lists stop at 70% of ITS budget,
#                                details at 100%
# A slow base pass therefore can no longer cost the full-time pass its slot.
# An in-flight request adds at most its own timeout (15 s) on top.
_WD_BUDGET_SECONDS = int(os.environ.get("JOBHUNTER_WD_BUDGET", "480"))
_WD_FT_BUDGET_SECONDS = int(os.environ.get("JOBHUNTER_WD_FT_BUDGET", "300"))
_WD_KEEP_FULLTIME = 10            # of the detail slots, at most this many go to the full-time pass
_WD_STATS = {"searches_skipped": 0, "details_skipped": 0, "details_refused": 0}
# Tenants whose reply showed they ignore the Germany country facet (this run).
_WD_FACET_IGNORED: set = set()
_WD_STATS_LOCK = threading.Lock()
_WD_BASE_URLS: set = set()        # filled by the base scraper; the full-time pass skips these
# Ranking of full-time candidates: tech titles first, then junior ones.
_WD_FT_TECH_TITLE = re.compile(
    r"data|daten|machine learning|\bml\b|\bai\b|\bki\b|artificial|analytic|python|software|nlp|llm"
    r"|scientist|developer|entwickl|informatik|\bcloud\b|devops|mlops",
    re.IGNORECASE)


def _wd_plan(t0: float | None = None, budget: float | None = None) -> dict:
    """Absolute stop times (lists stop, details stop) of the base pass."""
    t0 = time.time() if t0 is None else t0
    b = _WD_BUDGET_SECONDS if budget is None else budget
    return {"base": (t0 + 0.80 * b, t0 + 0.95 * b)}


def _wd_ft_plan(t0: float | None = None, budget: float | None = None) -> dict:
    """Absolute stop times (lists stop, details stop) of the full-time pass."""
    t0 = time.time() if t0 is None else t0
    b = _WD_FT_BUDGET_SECONDS if budget is None else budget
    return {"fulltime": (t0 + 0.70 * b, t0 + b)}


def _wd_count(key: str, n: int = 1) -> None:
    with _WD_STATS_LOCK:
        _WD_STATS[key] += n


# Answers other than 200, per pass: (stage, status) -> count and -> tenants.
# Until 2026-11-19 such an answer ended a tenant without a word, and the
# source fell from about 1,250 jobs (13 and 15 November) to between 0 and 26
# with nothing in the log to say why. Now every one is counted and the log
# names the tenants; after a 429 or 503 a tenant waits once (Retry-After, at
# most _WD_RETRY_CAP seconds) and asks again. A 403, or a second 429 or 503,
# leaves the tenant alone for the rest of the pass instead of asking it once
# more for every search string; any other error ends only that search.
_WD_ANSWERS: Counter = Counter()
_WD_ANSWER_TENANTS: dict = {}
_WD_RETRY_CAP = 60
_WD_WARNINGS: list = []

# Employers (hosts) that refused in this run (2026-12-09, "Refusals in this run"
# above): the list stage left them alone (a 403, or a refusal it could not wait
# out), or a single ad was refused. None of their single ads is asked again in
# this run. The pass record goes with the pass's answers; the run record is shared
# by both passes and the later text fetch, and is cleared when a run, or its
# Workday read, begins. Which employers' lists answered, and which were cut short
# (left alone, an error, the time limit), is kept for the retry counts
# (main._body_retry_update).
_WD_REFUSED_PASS: set = set()
_WD_REFUSED_RUN: set = set()
_WD_LIST_READ: set = set()
_WD_LIST_CUT: set = set()
# Employers whose list asked for a longer wait (Retry-After) than the reader gives, and
# the longest such wait, in this run (2026-12-10): both passes leave them alone.
_WD_LONG_WAIT_RUN: set = set()
_WD_LONG_WAIT_MOST: list = [0.0]


def _wd_note(stage: str, status, tenant: str) -> None:
    with _WD_STATS_LOCK:
        _WD_ANSWERS[(stage, status)] += 1
        _WD_ANSWER_TENANTS.setdefault((stage, status), set()).add(tenant)


def _wd_refuse(host: str) -> None:
    """`host` refused: none of its single ads is asked again in this run."""
    if refusals_left_alone():
        with _WD_STATS_LOCK:
            _WD_REFUSED_PASS.add(host.lower())
            _WD_REFUSED_RUN.add(host.lower())


def _wd_refused(host: str) -> bool:
    if not refusals_left_alone():
        return False
    with _WD_STATS_LOCK:
        return host.lower() in _WD_REFUSED_PASS


def _wd_refused_run(host: str) -> bool:
    if not refusals_left_alone():
        return False
    with _WD_STATS_LOCK:
        return host.lower() in _WD_REFUSED_RUN


def _wd_run_reset() -> None:
    """A run, or its Workday read, begins: no employer has refused or been read yet."""
    with _WD_STATS_LOCK:
        _WD_REFUSED_PASS.clear()
        _WD_REFUSED_RUN.clear()
        _WD_LIST_READ.clear()
        _WD_LIST_CUT.clear()
        _WD_LONG_WAIT_RUN.clear()
        _WD_LONG_WAIT_MOST[0] = 0.0


def workday_lists() -> tuple[set, set]:
    """(hosts whose list answered in this run, hosts whose list was cut short in this run)."""
    with _WD_STATS_LOCK:
        return set(_WD_LIST_READ), set(_WD_LIST_CUT)


def _wd_retry_wait(r) -> float:
    """Seconds to wait after a 429 or 503: Retry-After when it is a number, 30 s
    otherwise. Since 2026-12-10 a date counts too, but never for less than those
    30 s: a date in the past or close by is a clock apart, not leave to ask at
    once (with JOBHUNTER_REFUSALS_LEFT_ALONE=off a date waits 30 s, as before)."""
    try:
        return min(float(_WD_RETRY_CAP), max(1.0, float((getattr(r, "headers", None) or {}).get("Retry-After"))))
    except (TypeError, ValueError):
        pass
    if refusals_left_alone():
        asked = _retry_after(r)
        if asked is not None:
            return min(float(_WD_RETRY_CAP), max(30.0, asked))
    return 30.0


def _wd_asks_longer(r) -> bool:
    """Does a refused answer ask for a longer wait (Retry-After, a number of seconds or
    a date) than the reader gives (_WD_RETRY_CAP)? Then the employer is left alone for
    the run, by both passes, instead of being asked again before it said it may be
    (2026-12-10). The answer is no with JOBHUNTER_REFUSALS_LEFT_ALONE=off, as before."""
    if not refusals_left_alone():
        return False
    asked = _retry_after(r)
    return asked is not None and asked > _WD_RETRY_CAP


def _wd_long_wait(host: str, asked) -> None:
    """`host` asked for a longer wait than the reader gives: noted for the run."""
    with _WD_STATS_LOCK:
        _WD_LONG_WAIT_RUN.add(host.lower())
        if isinstance(asked, (int, float)) and asked > _WD_LONG_WAIT_MOST[0]:
            _WD_LONG_WAIT_MOST[0] = float(asked)


def _wd_asked_to_wait(host: str) -> bool:
    with _WD_STATS_LOCK:
        return host.lower() in _WD_LONG_WAIT_RUN


def _wd_long_wait_line(label: str) -> str:
    """One log line for the employers left for a longer wait than the reader gives, or ""."""
    with _WD_STATS_LOCK:
        who = sorted(h.split(".")[0] for h in _WD_LONG_WAIT_RUN)
        most = _WD_LONG_WAIT_MOST[0]
    if not who:
        return ""
    longest = f"{most:.0f}s" if most < float("inf") else "no end given"
    return (f"  [{label}] {len(who)} employers asked for a longer wait than {_WD_RETRY_CAP}s so far in this run "
            f"(the longest {longest}): left alone for the run ({', '.join(who[:6])}"
            f"{', ...' if len(who) > 6 else ''})")


def _wd_answers_reset() -> None:
    with _WD_STATS_LOCK:
        _WD_ANSWERS.clear()
        _WD_ANSWER_TENANTS.clear()
        _WD_REFUSED_PASS.clear()


def _wd_answers_line(label: str) -> str:
    """One log line naming every answer other than 200 of this pass, or ""."""
    with _WD_STATS_LOCK:
        items = sorted(_WD_ANSWERS.items(), key=lambda kv: (kv[0][0], str(kv[0][1])))
        names = {k: sorted(v) for k, v in _WD_ANSWER_TENANTS.items()}
    if not items:
        return ""
    parts = []
    for (stage, status), n in items:
        who = names.get((stage, status), [])
        parts.append(f"{stage} {status} x{n} ({', '.join(who[:6])}{', ...' if len(who) > 6 else ''})")
    return f"  [{label}] answers other than 200: " + "; ".join(parts)


def _wd_refused_line(label: str) -> str:
    """One log line for the single ads this pass did not ask after a refusal, or ""."""
    with _WD_STATS_LOCK:
        n = _WD_STATS.get("details_refused", 0)
        who = sorted(h.split(".")[0] for h in _WD_REFUSED_PASS)
    if not n:
        return ""
    return (f"  [{label}] {n} single ads not asked, their employer having refused in this run "
            f"({len(who)}: {', '.join(who[:6])}{', ...' if len(who) > 6 else ''}); "
            "their rows go on without text, to the retry")


def workday_warnings() -> list[str]:
    """For the digest: the Workday company pages gave nothing and the reason is in the log."""
    return list(_WD_WARNINGS)

# Workday's shared reference id for Germany in the locationCountry facet
# (the same id on every tenant that supports the facet).
_WD_COUNTRY_DE = "dcc5b7608d8644b3a93716604e78e995"

_WD_PAYLOAD = {
    "appliedFacets": {},
    "limit": 20,
    "offset": 0,
    "searchText": "",
}


def _wd_headers(host: str) -> dict:
    return {
        "User-Agent": HEADERS["User-Agent"],
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": f"https://{host}",
        "Referer": f"https://{host}/",
    }


def _wd_site_links() -> bool:
    return os.environ.get("JOBHUNTER_WORKDAY_LINK_SITE", "on").strip().lower() != "off"


def _wd_job_link(host: str, site: str, path: str) -> str:
    """The public address of one posting: https://{host}/{site}{path}, where
    path is the list's externalPath (/job/...). Until 2026-12-09 the link was
    built without the site: such links answer 404 (681 times in the later text
    fetch from 4 to 9 December, and every Workday link in an email was dead),
    while the same address with the site answers 200 and carries the ad as
    JSON-LD. JOBHUNTER_WORKDAY_LINK_SITE=off builds the old link. "" without
    a path."""
    if not path:
        return ""
    if not path.startswith("/"):
        path = "/" + path
    return f"https://{host}/{site}{path}" if _wd_site_links() else f"https://{host}{path}"


def _wd_fetch_description(host: str, tenant: str, site: str, external_path: str) -> str:
    """
    Second-stage GET to pull the full job description.
    externalPath from the listing already starts with '/job/...', so the
    detail URL is just /wday/cxs/{tenant}/{site}{externalPath} - no extra
    /job/ prefix, that's how Workday wired it.
    """
    if not external_path:
        return ""
    if not external_path.startswith("/"):
        external_path = "/" + external_path
    detail_url = f"https://{host}/wday/cxs/{tenant}/{site}{external_path}"
    try:
        r = _guarded_get(detail_url, headers=_wd_headers(host), timeout=10)
        if r.status_code != 200:
            _wd_note("detail", r.status_code, tenant)
            if r.status_code in _REFUSALS or (r.status_code == 403 and refusals_left_alone()):
                _wd_refuse(host)            # 2026-12-09: no further single ad of it in this run (403 since 12-10)
            return ""
        info = (r.json().get("jobPostingInfo") or {})
        desc_html = info.get("jobDescription", "") or ""
        # Strip HTML, keep text
        return BeautifulSoup(desc_html, "html.parser").get_text(separator="\n").strip()
    except Exception:
        return ""


def _wd_has_facet(node, name: str) -> bool:
    """Is `name` a facetParameter anywhere in a Workday facets tree? Sanofi
    nests locationCountry under locationMainGroup; AstraZeneca and ING have no
    locationCountry at all (checked live 2026-11-13)."""
    if isinstance(node, dict):
        if node.get("facetParameter") == name:
            return True
        return any(_wd_has_facet(v, name) for v in node.values() if isinstance(v, (dict, list)))
    if isinstance(node, list):
        return any(_wd_has_facet(v, name) for v in node)
    return False


# -- Each employer's own filter for Germany (2026-12-28) ------------------------
# The country filter was asked under one name, locationCountry. 13 of the 43 employers
# name theirs otherwise (locationHierarchy1, Country, Location_Country) and 12 more list
# only single places, so all of them were searched worldwide, and a search reads its first
# 100 hits. Of the 7,040 Workday rows that reached the filters in December, 656 named a
# place in Germany, 4,204 one abroad and the others none that could be told.
# NVIDIA (31 open jobs in Germany on 28 December), Deutsche Bank (276), Thermo Fisher,
# AstraZeneca, Abbott, GE Vernova, KONE, Sartorius, Cisco, Roche and ING were read that way.
# Every list answer names the employer's filters. So when the usual name is refused or
# ignored, the whole list is asked once, and Germany is looked up in it: the country filter
# that has it, else every single place in Germany. The searches then ask for these alone,
# most of them one page instead of five. What was found holds for both passes of the run.
# An empty answer to a filter that is known to work is an empty answer: the search is not
# repeated worldwide. Among single places only those count that the place lists know, and
# de_towns.py for bare towns: Roche lists "Penzberg" and "Grenzach" without a country.
# JOBHUNTER_WORKDAY_OWN_FACET=off: the usual name or none, as before.
_WD_OWN_FACETS: dict = {}         # "tenant/site" -> its filter for Germany, {} when it has none
_RE_WD_GERMANY = re.compile(r"\s*(?:germany|deutschland)\s*", re.IGNORECASE)
_RE_WD_PLACE_PARAM = re.compile(r"countr|locat|region|land", re.IGNORECASE)     # not hiringCompany


def _wd_own_facet_on() -> bool:
    return os.environ.get("JOBHUNTER_WORKDAY_OWN_FACET", "on").strip().lower() != "off"


def _wd_facet_values(node, param: str = ""):
    """(facetParameter, descriptor, id) of every value in a Workday facets tree."""
    if isinstance(node, list):
        for v in node:
            yield from _wd_facet_values(v, param)
    elif isinstance(node, dict):
        name = str(node.get("facetParameter") or "")
        if not name and param and node.get("id") and node.get("descriptor"):
            yield param, str(node["descriptor"]), str(node["id"])
        yield from _wd_facet_values(node.get("values") or [], name or param)


def _wd_in_germany(place: str) -> bool:
    """Is this value of an employer's list of places in Germany? By the place lists of the
    whole pipeline, or as a bare town (de_towns.py) that names nothing abroad."""
    if _de_place(place):
        return True
    from de_towns import town_in_germany
    return town_in_germany(place) and not _foreign_place(place)


def _wd_germany_facet(data) -> dict:
    """The employer's own filter for Germany in a list answer: {parameter: [ids]}, or {}."""
    values = list(_wd_facet_values(data.get("facets") if isinstance(data, dict) else None))
    for param, name, value in values:
        if param != "locations" and _RE_WD_PLACE_PARAM.search(param) and _RE_WD_GERMANY.fullmatch(name):
            return {param: [value]}
    places = [value for param, name, value in values if param == "locations" and _wd_in_germany(name)]
    return {"locations": places} if places else {}


def _wd_known_skipped() -> bool:
    """An ad an earlier run has judged is dropped by its id whatever its text says, but
    its page was asked again in every run, up to 30 per employer. Its row now goes on
    without one, so that it counts as still listed, and the pages go to the new ads
    (2026-12-28). Such a row never stands for a new copy of the job from another source
    (main._better_copy). JOBHUNTER_WORKDAY_KNOWN_ADS=ask: as before."""
    return os.environ.get("JOBHUNTER_WORKDAY_KNOWN_ADS", "skip").strip().lower() != "ask"


def _wd_facet_honoured(data: dict, postings: list, name: str = "locationCountry") -> bool:
    """Did the tenant apply the Germany facet, or accept the parameter and
    ignore it? Until 2026-11-13 any 200 reply counted as "Germany", and nine
    tenants (pwc, micron, thermofisher, roche, cisco, ing, msd, gevernova,
    astrazeneca) put 395 foreign postings into three days of runs, labelled
    ", Germany" - two of them scored above the send threshold.

    A reply without that facet (`name`) did not apply it. A reply without
    any facets list (older tenants, test doubles) is judged by its postings:
    two or more foreign locations, or only foreign ones, means ignored."""
    facets = data.get("facets") if isinstance(data, dict) else None
    if isinstance(facets, list) and facets and not _wd_has_facet(facets, name):
        return False
    from filters import is_foreign_location
    locs = [str(jp.get("locationsText") or "") for jp in postings]
    locs = [l for l in locs if l]
    foreign = sum(1 for l in locs if is_foreign_location(l))
    return not (foreign >= 2 or (foreign and foreign == len(locs)))


def _workday_cxs_tenant(entry, deadlines=None, mode="all", known=frozenset()) -> list[dict]:
    """One Workday tenant. Extracted so tenants can be fetched concurrently:
    measured at 718s sequentially across 15 tenants, the second-largest cost
    in the whole scrape after JobSpy (which cannot be parallelised).

    mode: "base" = student searches + the plain walk (an explicit search string
          replaces both); "fulltime" = the entry-level full-time searches only
          (tenants with an explicit search string have none); "all" = both.
    deadlines: (list requests stop, detail fetches stop) as absolute times, or
          None for no limit.
    known: URLs the base pass already returned, so the full-time pass does not
          spend detail slots on them."""
    list_stop, detail_stop = deadlines or (float("inf"), float("inf"))
    out: list[dict] = []
    if not isinstance(entry, (tuple, list)) or len(entry) not in (3, 4, 5):
        return out
    tenant, region, site = entry[:3]
    # Optional 4th element (2026-09-07): a Workday search string. Airbus and
    # Stryker hold thousands of postings, and the 200-offset walk below would
    # otherwise only ever see a random slice of them.
    search_text = entry[3] if len(entry) >= 4 else ""
    host = f"{tenant}.{region}.myworkdayjobs.com"
    list_url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    if mode == "fulltime" and _wd_asked_to_wait(host):
        # Its list asked the base pass for a longer wait than the reader gives
        # (2026-12-10): the full-time pass asks it nothing either; its ads come
        # with a later run.
        with _WD_STATS_LOCK:
            _WD_LIST_CUT.add(host.lower())
        return out

    # Phase 1 - LIST. Collect candidates across every pass before spending a
    # single detail request, so the detail budget can go to the best ones.
    #
    # The Germany country facet is tried on EVERY tenant (2026-10-04; it used
    # to be opt-in). Verified live: Sanofi and Adobe accept it (49 and 7
    # German postings - the whole German list fits in one walk), NVIDIA,
    # Salesforce, Intel and Philips answer HTTP 400. Then the employer's own
    # filter is looked up (2026-12-28, _wd_germany_facet); without one the plain
    # request is asked, as after a facet that matches nothing.
    #
    # Order = value under a time limit: the student searches, then the plain
    # walk (both as in production before 2026-10-14), then the full-time ones.
    if search_text:
        searches = [search_text] if mode != "fulltime" else []
    else:
        base = [*_WD_STUDENT_SEARCHES, ""]
        searches = (base if mode == "base" else list(_WD_FULLTIME_SEARCHES) if mode == "fulltime"
                    else [*base, *_WD_FULLTIME_SEARCHES])
    if not searches:
        return out
    cands: dict[str, dict] = {}
    own_key = f"{tenant}/{site}"
    with _WD_STATS_LOCK:
        own = _WD_OWN_FACETS.get(own_key) if _wd_own_facet_on() else None
    de_facet = own or {"locationCountry": [_WD_COUNTRY_DE]}
    facet_ok = own != {}                # until the tenant answers 400 to it
    facet_judged = False                # the first faceted reply with postings decides
    own_asked_on = _wd_own_facet_on()
    own_asked = own is not None or not own_asked_on
    look_up = False                     # the next request asks for the tenant's own filter
    retried = False                     # one wait after a 429 or 503 per tenant
    refused = False                     # a 403, or a second 429/503: leave this tenant alone
    answered = cut = False              # for the retry counts (2026-12-09): a list answer; a search cut short
    try:
        for search in searches:
            if refused:
                break
            facets = de_facet if facet_ok else {}
            limit = _WD_SEARCH_LIMIT if search else _WD_WALK_LIMIT
            offset = 0
            while offset < limit:
                if time.time() >= list_stop:
                    if offset == 0:
                        _wd_count("searches_skipped")
                    cut = True
                    break
                payload = dict(_WD_PAYLOAD)
                payload["appliedFacets"] = {} if look_up else facets
                payload["searchText"] = "" if look_up else search
                payload["offset"] = 0 if look_up else offset
                payload["limit"] = 20
                r = _guarded_post(list_url, json=payload,
                                  headers=_wd_headers(host), timeout=15)
                if r.status_code == 400 and facets and not look_up:
                    facets = {}             # tenant rejects the facet: retry plain
                    facet_ok = False        # ...and stop offering it to this tenant
                    look_up = not own_asked
                    continue
                if r.status_code in (429, 503) and not retried:
                    retried = True
                    _wd_note("list", r.status_code, tenant)
                    wait = _wd_retry_wait(r)
                    longer = _wd_asks_longer(r)
                    if longer:
                        _wd_long_wait(host, _retry_after(r))
                    if time.time() + wait < list_stop and not longer:
                        time.sleep(wait)
                        continue            # the same page once more
                    refused = True
                    break
                if r.status_code != 200:
                    _wd_note("list", r.status_code, tenant)
                    # A refusal ends the tenant for this run; any other error
                    # (404 for one search, a 500) ends only this search. A 451
                    # is a refusal too (2026-12-09) and is not waited for: it is
                    # what the robots guard answers when robots.txt disallows the
                    # address or cannot be reached, which holds for the whole run
                    # (115 such answers on 5 December 08:00, one per search).
                    refused = r.status_code in (403, 429, 503) or (
                        r.status_code == 451 and refusals_left_alone())
                    if look_up and not refused:
                        look_up, own_asked = False, True    # no filter to be had: go on without one
                        continue
                    cut = True
                    break
                answered = True
                data = r.json() or {}
                if look_up:
                    look_up, own_asked = False, True
                    own = _wd_germany_facet(data)
                    with _WD_STATS_LOCK:
                        _WD_OWN_FACETS[own_key] = own
                    if own:
                        facets = de_facet = own
                        facet_ok, facet_judged = True, False
                    time.sleep(0.3)
                    continue                # the search itself, now for Germany
                postings = data.get("jobPostings", []) or []
                if not postings:
                    # An empty answer to a filter that works is no job in Germany; to one
                    # not proven yet it may be a filter that matches nothing: retry plain.
                    if facets and offset == 0 and not own and not (own_asked_on and facet_judged):
                        facets = {}
                        continue
                    break
                if facets and not facet_judged:
                    facet_judged = True
                    if not _wd_facet_honoured(data, postings, next(iter(facets))):
                        # Accepted and ignored: this reply IS the plain list.
                        # Keep it, but nothing in it is known to be German.
                        facets = {}
                        facet_ok = False
                        with _WD_STATS_LOCK:
                            if own:
                                own = _WD_OWN_FACETS[own_key] = {}
                            else:
                                _WD_FACET_IGNORED.add(tenant)
                        if not own_asked:
                            look_up = True      # ...unless it has a filter of its own
                            continue
                for jp in postings:
                    title = (jp.get("title") or "").strip()
                    if not title:
                        continue
                    if not any(k in title.lower() for k in _WD_AI_KEYWORDS):
                        continue
                    path = jp.get("externalPath", "") or ""
                    if path and _wd_job_link(host, site, path) in known:
                        continue
                    cands.setdefault(path or title, {
                        "title": title,
                        "location": (jp.get("locationsText", "")
                                     or (jp.get("locations") or [{}])[0].get("descriptor", "")
                                     or ""),
                        "posted": jp.get("postedOn", "") or "",
                        "path": path,
                        "de_facet": bool(facets),
                    })
                if len(postings) < 20:
                    break
                offset += 20
                time.sleep(0.3)
    except Exception as e:
        cut = True
        print(f"  [WD-CXS/{tenant}] failed: {e}")
    if refused:
        _wd_refuse(host)                # none of its single ads in this run (2026-12-09)
    with _WD_STATS_LOCK:
        if answered:
            _WD_LIST_READ.add(host.lower())
        if cut or refused:
            _WD_LIST_CUT.add(host.lower())

    # Phase 2 - RANK. Base / all: student-form titles first, then junior ones,
    # then the rest. Full-time pass: tech titles first (the title gate in
    # main._fulltime_title_ok drops the others anyway), junior before not.
    # Within each tier, postings known to be in Germany (facet hit or a German
    # place in the location text), then unknown ("2 Locations"), then clearly
    # elsewhere.
    def _rank(c: dict) -> tuple:
        t = c["title"]
        if mode == "fulltime":
            lead = (0 if _WD_FT_TECH_TITLE.search(t) else 1,
                    0 if _WD_JUNIOR_TITLE.search(t) else 1)
        else:
            lead = (0 if _WD_STUDENT_TITLE.search(t)
                    else 1 if _WD_JUNIOR_TITLE.search(t) else 2,)
        loc = c["location"]
        if c["de_facet"] or _de_place(loc):
            where = 0
        elif not loc or re.search(r"\d+\s+locations?", loc, re.IGNORECASE) or "remote" in loc.lower():
            where = 1
        else:
            where = 2
        return (*lead, where)

    keep = (_WD_KEEP_PER_TENANT - _WD_KEEP_FULLTIME if mode == "base"
            else _WD_KEEP_FULLTIME if mode == "fulltime" else _WD_KEEP_PER_TENANT)
    ranked = sorted(cands.values(), key=_rank)
    if _wd_known_skipped() and KNOWN_JOB_IDS:
        for c in ranked:
            c["known"] = make_id(_wd_job_link(host, site, c["path"]) or list_url, c["title"], tenant) in KNOWN_JOB_IDS
    # The limit is one on pages asked: a known ad asks for none, so it takes no slot.
    known_ads = [c for c in ranked if c.get("known")]
    picked = known_ads + [c for c in ranked if not c.get("known")][:keep]

    # Phase 3 - DETAIL. One GET per kept posting that is new.
    for n, c in enumerate(picked):
        if n >= len(known_ads) and time.time() >= detail_stop:
            _wd_count("details_skipped", len(picked) - n)   # the lowest-ranked ones
            break
        try:
            job_url = _wd_job_link(host, site, c["path"]) or list_url
            # 2026-12-09: once this employer has refused in this run (its list
            # left alone, or a single ad refused) none of its single ads is
            # asked; the row goes on without text, with its link, to the retry
            # path. No wait and no faster asking makes up for it.
            known_ad = bool(c.get("known"))
            ask = not known_ad and not _wd_refused(host)
            desc = _wd_fetch_description(host, tenant, site, c["path"]) if ask else ""
            if not ask and not known_ad:
                _wd_count("details_refused")
            location = c["location"]
            if c["de_facet"] and not _de_place(location) and not _foreign_place(location):
                # The facet proved Germany; "2 Locations" alone would be
                # judged as unknown by the geography filters. A place the
                # filters know is foreign is never relabelled (2026-11-13).
                location = f"{location}, Germany" if location else "Germany"
            row = job(
                title=c["title"],
                company=tenant,
                location=location,
                url=job_url,
                source="Workday-CXS",
                description=desc or f"View full job on Workday: {job_url}",
                posted_at=c["posted"],
            )
            if not desc:
                row["_stub"] = True       # a link is not an ad body
            if known_ad:
                row["_known_ad"] = True
            out.append(row)
            if ask:
                time.sleep(0.15)  # rate-limit description fetches
        except Exception:
            continue
    return out


def _wd_tenants_quick_first() -> list:
    """Tenants with an explicit search string take seconds: run them first so a
    slow day cannot starve them (stryker, harman, airbus)."""
    return sorted(WORKDAY_CXS_TENANTS,
                  key=lambda e: 0 if isinstance(e, (tuple, list)) and len(e) >= 4 and e[3] else 1)


def scrape_workday_cxs() -> list[dict]:
    """
    Scrape Workday CXS endpoints (the modern JSON API). Distinct from the
    older `scrape_workday()` which scrapes HTML.

    The base pass: student searches + the plain walk, inside its own budget.
    The entry-level full-time searches are scrape_workday_cxs_fulltime().
    """
    t0 = time.time()
    plan = _wd_plan(t0)
    with _WD_STATS_LOCK:
        _WD_STATS.update(searches_skipped=0, details_skipped=0, details_refused=0)
        _WD_FACET_IGNORED.clear()
        _WD_OWN_FACETS.clear()
    _wd_answers_reset()
    # What the reader of the nearby employers noted a moment ago stays (2026-12-28: it runs
    # first now): the later text fetch asks none of the pages of one that refused it.
    with _WD_STATS_LOCK:
        nearby = {h for h in _WD_REFUSED_RUN if h.split(".")[0] in {t for t, *_ in WORKDAY_TENANTS}}
    _wd_run_reset()
    with _WD_STATS_LOCK:
        _WD_REFUSED_RUN.update(nearby)
    _WD_WARNINGS.clear()
    results = _parallel_collect(_wd_tenants_quick_first(),
                                lambda e: _workday_cxs_tenant(e, plan["base"], "base"), "WD-CXS")
    for line in (_wd_answers_line("WD-CXS"), _wd_refused_line("WD-CXS"), _wd_long_wait_line("WD-CXS")):
        if line:
            print(line)
    with _WD_STATS_LOCK:
        refused = {t for (stage, _s), ts in _WD_ANSWER_TENANTS.items() if stage == "list" for t in ts}
    if not results and refused:
        _WD_WARNINGS.append(
            f"Workday company pages: no jobs from any of the {len(WORKDAY_CXS_TENANTS)} companies, and "
            f"{len(refused)} of them answered with an error (the run log names the codes and companies).")
    with _WD_STATS_LOCK:
        found = sorted({k.split("/")[0] for k, v in _WD_OWN_FACETS.items() if v})
        none = sorted({k.split("/")[0] for k, v in _WD_OWN_FACETS.items() if not v})
    if found:
        print(f"  [WD-CXS] {len(found)} employers asked with their own filter for Germany: {', '.join(found)}")
    ignored = sorted(_WD_FACET_IGNORED - set(found)) if _wd_own_facet_on() else sorted(_WD_FACET_IGNORED)
    if none or ignored:
        who = sorted(set(none) | set(ignored))
        print(f"  [WD-CXS] {len(who)} tenants have no filter for Germany; their "
              f"postings are not labelled Germany: {', '.join(who)}")
    _WD_BASE_URLS.clear()
    _WD_BASE_URLS.update(r["url"] for r in results)
    print(f"  [WD-CXS] {len(results)} AI/ML-relevant jobs across {len(WORKDAY_CXS_TENANTS)} tenants "
          f"in {time.time() - t0:.0f}s (budget {_WD_BUDGET_SECONDS}s)")
    if _WD_STATS["searches_skipped"] or _WD_STATS["details_skipped"]:
        print(f"  [WD-CXS] time limit reached: {_WD_STATS['searches_skipped']} search passes and "
              f"{_WD_STATS['details_skipped']} detail fetches skipped (lowest-ranked first)")
    return results


def scrape_workday_cxs_fulltime() -> list[dict]:
    """Workday, entry-level full-time searches (added 2026-10-14). Runs after
    scrape_workday_cxs with its OWN time budget; skips what the base pass found."""
    t0 = time.time()
    plan = _wd_ft_plan(t0)
    with _WD_STATS_LOCK:
        _WD_STATS.update(searches_skipped=0, details_skipped=0, details_refused=0)
    known = frozenset(_WD_BASE_URLS)
    with _WD_STATS_LOCK:
        long_waits_before = len(_WD_LONG_WAIT_RUN)    # for its own log line (2026-12-10)
    _wd_answers_reset()
    with _WD_STATS_LOCK:
        _WD_REFUSED_PASS.update(_WD_REFUSED_RUN)     # employers that refused the base pass (2026-12-09)
    results = _parallel_collect(_wd_tenants_quick_first(),
                                lambda e: _workday_cxs_tenant(e, plan["fulltime"], "fulltime", known), "WD-CXS-FT")
    print(f"  [WD-CXS-FT] {len(results)} entry-level full-time jobs in {time.time() - t0:.0f}s "
          f"(budget {_WD_FT_BUDGET_SECONDS}s)")
    with _WD_STATS_LOCK:
        new_long_waits = len(_WD_LONG_WAIT_RUN) > long_waits_before
    for line in (_wd_answers_line("WD-CXS-FT"), _wd_refused_line("WD-CXS-FT"),
                 _wd_long_wait_line("WD-CXS-FT") if new_long_waits else ""):
        if line:
            print(line)
    if _WD_STATS["searches_skipped"] or _WD_STATS["details_skipped"]:
        print(f"  [WD-CXS-FT] time limit reached: {_WD_STATS['searches_skipped']} search passes and "
              f"{_WD_STATS['details_skipped']} detail fetches skipped")
    return results


# -- 16. Adzuna API (aggregator) ----------------------------------------------
# Adzuna aggregates German job postings from company career pages that are
# otherwise impossible to scrape directly (Mercedes-Benz, BMW, VW, Audi,
# Porsche, Allianz, Deutsche Bank, Bayer, BASF, Henkel, P&G, Unilever, etc.).
# They've solved the Cloudflare-protected SPA scraping problem; we consume
# their API.
#
# Free tier: 1000 calls/month, 50 results per call.
# Setup: sign up at https://developer.adzuna.com (5 min), add as GH secrets:
#   ADZUNA_APP_ID    = your application ID
#   ADZUNA_APP_KEY   = your API key
# If either secret is missing, this scraper is a graceful no-op.

_ADZUNA_BASE = "https://api.adzuna.com/v1/api/jobs/de/search/{page}"

# Search terms designed to maximise AI/ML/data coverage in DE
_ADZUNA_QUERIES = (
    "Werkstudent Data",
    "Werkstudent KI",
    "Werkstudent Machine Learning",
    "Werkstudent Data Science",
    "Werkstudent Data Analyst",
    "Werkstudent Business Intelligence",
    "Werkstudent Informatik",
    "Werkstudent Python",
    "Working Student Data",
    "Working Student AI",
    "Studentische Hilfskraft Data",
    "Studentische Hilfskraft Informatik",
    "Praktikum Data Science",
    "Praktikum Informatik",
    "Internship Data Science",
    # full-time, entry level (2026-10-14)
    "Junior Data Scientist",
    "Junior Data Analyst",
    "Junior Machine Learning Engineer",
    "Junior AI Engineer",
    "Junior Python Developer",
)


# Lists instead of the 20 searches above (2026-12-28). A search gave its newest 50 ads and
# no more, and an ad that matched none of the word pairs was never seen: of the 207 student,
# internship and beginner ads in tech that Adzuna held for some days, 88 had been met through
# any source. Now it is asked for every ad with the form in
# its title and a word of tech work in its text, newest first, back to the last read. The
# lists take turns page by page, and a run sends at most _ADZUNA_CALLS requests: the free
# plan's month holds 1,000. JOBHUNTER_ADZUNA_LISTS=off: the searches above.
_ADZUNA_TECH = ("data daten python sql ki ai software it informatik digital digitalisierung analytics "
                "automatisierung cloud")
_ADZUNA_LISTS = {
    **{word: {"title_only": word, "what_or": _ADZUNA_TECH}
       for word in ("werkstudent", "praktikum", "praktikant", "junior", "trainee", "internship")},
    "working student": {"what_phrase": "working student"},
    "hilfskraft": {"title_only": "hilfskraft", "what_or": "studentische wissenschaftliche"},
}
_ADZUNA_CALLS = 30


def adzuna_lists_on() -> bool:
    return os.environ.get("JOBHUNTER_ADZUNA_LISTS", "on").strip().lower() != "off"


def scrape_adzuna() -> list[dict]:
    """
    Pull aggregated job listings from Adzuna for Germany. Adzuna indexes
    Mercedes, BMW, Allianz, Deutsche Bank, Bayer, P&G, Unilever, etc. that we
    can't reach via Greenhouse/Lever/Workday/SmartRecruiters.

    No-op if ADZUNA_APP_ID + ADZUNA_APP_KEY env vars (GH secrets) aren't set.
    """
    app_id = os.environ.get("ADZUNA_APP_ID", "").strip()
    app_key = os.environ.get("ADZUNA_APP_KEY", "").strip()
    if not app_id or not app_key:
        print("  [Adzuna] ADZUNA_APP_ID / ADZUNA_APP_KEY not set \u2014 skipping. "
              "Sign up at developer.adzuna.com (free) to enable.")
        return []

    results: list[dict] = []
    seen_urls: set[str] = set()
    stopped = [""]                                  # why nothing more is asked in this run

    def ask(name: str, query: dict, days: int, page: int = 1) -> list | None:
        """The postings of one page, newest first; None when it could not be read."""
        try:
            r = _guarded_get(
                _ADZUNA_BASE.format(page=page),
                params={
                    "app_id":           app_id,
                    "app_key":          app_key,
                    "results_per_page": 50,
                    **query,
                    "where":            "Deutschland",  # Germany
                    # Newest first with a short window (2026-10-04). The page
                    # used to be relevance-sorted over 14 days: nearly every
                    # query filled its 50 slots with ads the freshness filter
                    # then discarded, while fresh ads sat on page 2, unread.
                    "sort_by":          "date",
                    "max_days_old":     days,
                    "content-type":     "application/json",
                },
                headers=HEADERS,
                timeout=15,
            )
            if r.status_code != 200:
                # Free tier rate limit hit, or auth error
                if r.status_code == 401:
                    print("  [Adzuna] 401 unauthorized \u2014 check APP_ID/APP_KEY")
                    stopped[0] = "unauthorized"
                if r.status_code == 429:
                    print(f"  [Adzuna] 429 rate limit hit on '{name}', stopping early")
                    stopped[0] = "rate limit"
                return None
            return r.json().get("results") or []
        except Exception as e:
            print(f"  [Adzuna] query '{name}' failed: {e}")
            return None

    def take(postings: list) -> None:
        for posting in postings:
            url = posting.get("redirect_url", "") or posting.get("__CLASS__", "")
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)

            title = posting.get("title", "") or ""
            # Adzuna strips HTML from descriptions for us
            description = posting.get("description", "") or ""
            company_obj = posting.get("company", {}) or {}
            company = company_obj.get("display_name", "") or "Unknown"
            location_obj = posting.get("location", {}) or {}
            # Use the most specific location available
            area = location_obj.get("area", []) or []
            location = ", ".join(area[1:]) if len(area) > 1 else location_obj.get("display_name", "Germany")
            posted = posting.get("created", "") or ""

            results.append(job(
                title=title,
                company=company,
                location=location,
                url=url,
                source="Adzuna",
                description=description,
                posted_at=posted,
            ))

    if not adzuna_lists_on():
        for query in _ADZUNA_QUERIES:
            take(ask(query, {"what": query}, max(3, _max_age_hours() // 24)) or [])
            if stopped[0] == "unauthorized":
                return []
            if stopped[0]:
                break
            time.sleep(0.5)  # be polite - free tier
        print(f"  [Adzuna] {len(results)} jobs across {len(_ADZUNA_QUERIES)} queries")
        return results

    import sweep
    calls, page, unread = 0, 0, dict(_ADZUNA_LISTS)
    while unread and calls < _ADZUNA_CALLS and not stopped[0]:
        page += 1
        for name, query in list(unread.items()):
            if calls >= _ADZUNA_CALLS or stopped[0]:
                break
            key = f"board|adzuna|{name}"
            hours = sweep.window_hours(key, 72)     # since its last complete read, with slack
            postings = ask(name, query, max(1, -(-hours // 24)), page)
            calls += 1
            time.sleep(2.5)                         # 25 requests a minute are allowed
            if postings is None:
                unread.pop(name)
                sweep.record(key, False, hours, stopped[0] or "error")
                continue
            take(postings)
            oldest = _li_time(postings[-1].get("created")) if postings else None
            if len(postings) < 50 or (
                    oldest is not None and (sweep.run_start() - oldest).total_seconds() > hours * 3600):
                unread.pop(name)
                sweep.record(key, True, hours, "end")
    for name in unread:
        sweep.record(f"board|adzuna|{name}", False, 72, stopped[0] or "calls")
    print(f"  [Adzuna] {len(results)} jobs from {len(_ADZUNA_LISTS)} lists in {calls} requests"
          + (f"; not read to the end: {', '.join(unread)}" if unread else ""))
    return results


# -- 17. Ashby ATS (used by frontier AI startups: Perplexity, Deepgram, etc.) -
# Public, no auth: GET https://api.ashbyhq.com/posting-api/job-board/{slug}
# Response: top-level "jobs" array. Per-slug try/except so one bad slug
# never aborts the run.

def scrape_ashby() -> list[dict]:
    """
    Pull jobs from each company in ASHBY_SLUGS. Same Germany-eligibility logic
    as Greenhouse: keep Germany / Deutschland / remote / unknown; downstream
    filters in main.py make the final call.
    """
    results: list[dict] = []
    if not ASHBY_SLUGS:
        print("  [Ashby] no slugs configured \u2014 skipping")
        return results

    for slug in ASHBY_SLUGS:
        try:
            r = _guarded_get(
                f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
                params={"includeCompensation": "true"},
                headers=HEADERS,
                timeout=15,
            )
            if r.status_code != 200:
                print(f"  [Ashby/{slug}] HTTP {r.status_code}")
                continue
            data = r.json()
            per_slug = 0
            rows: list[dict] = []
            for jp in data.get("jobs", []) or []:
                if not jp.get("isListed", True):
                    continue

                title = (jp.get("title") or "").strip()
                if not title:
                    continue

                # Location signals - Ashby exposes location, isRemote, workplaceType
                location = jp.get("location") or ""
                is_remote = jp.get("isRemote") or jp.get("workplaceType") == "Remote"
                if is_remote and "remote" not in location.lower():
                    location = (location + " (Remote)").strip()

                # Same coarse filter as Greenhouse - keep DE / Deutschland /
                # Remote / Unknown. Downstream filter in main.py decides finally.
                loc_low = location.lower()
                if loc_low and not any(k in loc_low for k in (
                    "germany", "deutschland", "berlin", "munich", "münchen",
                    "hamburg", "frankfurt", "köln", "cologne", "düsseldorf",
                    "stuttgart", "bochum", "remote", "eu", "europe",
                )):
                    # Skip obviously non-EU specific cities; if location is
                    # empty/unknown we let it through.
                    if any(c in loc_low for c in (
                        "new york", "san francisco", "boston", "chicago",
                        "los angeles", "seattle", "austin", "denver",
                        "toronto", "vancouver", "sydney", "melbourne",
                        "tokyo", "singapore", "mumbai", "delhi", "bangalore",
                        "bengaluru", "são paulo", "bogotá", "mexico city",
                        "dubai", "nairobi", "lagos",
                    )):
                        continue

                desc = (jp.get("descriptionPlain") or "").strip()
                if not desc:
                    # Fall back to HTML description, strip tags
                    desc_html = jp.get("descriptionHtml") or jp.get("description") or ""
                    desc = BeautifulSoup(desc_html, "html.parser").get_text(separator="\n").strip()
                url = jp.get("jobUrl") or jp.get("applyUrl") or ""
                posted = jp.get("publishedAt") or jp.get("updatedAt") or ""

                row = job(
                    title=title,
                    company=slug,
                    location=location or "Unknown",
                    url=url,
                    source="Ashby",
                    description=desc,
                    posted_at=posted,
                )
                rows.append(row)
                results.append(row)
                per_slug += 1
            if data.get("jobs"):
                _board_read("scrape_ashby", "Ashby", slug, rows)
            if per_slug:
                print(f"  [Ashby/{slug}] {per_slug} jobs")
            time.sleep(0.3)
        except Exception as e:
            print(f"  [Ashby/{slug}] failed: {e}")
            continue

    print(f"  [Ashby] TOTAL {len(results)} jobs across {len(ASHBY_SLUGS)} companies")
    return results


# -- 18. Recruitee ATS (EU startups) ------------------------------------------
# Public, no auth: GET https://{slug}.recruitee.com/api/offers

def scrape_recruitee() -> list[dict]:
    """
    Pull jobs from each company in RECRUITEE_SLUGS. Same coarse Germany-
    eligibility filter as Ashby; downstream filters decide finally.
    """
    results: list[dict] = []
    if not RECRUITEE_SLUGS:
        print("  [Recruitee] no slugs configured \u2014 skipping")
        return results

    for slug in RECRUITEE_SLUGS:
        try:
            r = _guarded_get(
                f"https://{slug}.recruitee.com/api/offers",
                headers=HEADERS,
                timeout=15,
            )
            if r.status_code != 200:
                print(f"  [Recruitee/{slug}] HTTP {r.status_code}")
                continue
            data = r.json()
            per_slug = 0
            rows: list[dict] = []
            for offer in data.get("offers", []) or []:
                title = (offer.get("title") or "").strip()
                if not title:
                    continue

                # Recruitee location can be in city/country fields or a
                # 'location' string. Try multiple.
                loc_parts = [
                    offer.get("city", "") or "",
                    offer.get("country", "") or "",
                ]
                location = ", ".join(p for p in loc_parts if p) or (offer.get("location") or "")
                loc_low = location.lower()
                # Drop obviously non-EU specific cities; unknown → keep.
                if loc_low and any(c in loc_low for c in (
                    "new york", "san francisco", "boston", "chicago",
                    "los angeles", "seattle", "toronto", "sydney",
                    "tokyo", "singapore", "mumbai", "bangalore",
                    "são paulo", "bogotá", "mexico city",
                )):
                    continue

                desc_html = offer.get("description") or offer.get("requirements") or ""
                desc = BeautifulSoup(desc_html, "html.parser").get_text(separator="\n").strip()
                url = offer.get("careers_url") or offer.get("careers_apply_url") or ""
                posted = offer.get("created_at") or offer.get("published_at") or ""

                row = job(
                    title=title,
                    company=slug,
                    location=location or "Unknown",
                    url=url,
                    source="Recruitee",
                    description=desc,
                    posted_at=posted,
                )
                rows.append(row)
                results.append(row)
                per_slug += 1
            if data.get("offers"):
                _board_read("scrape_recruitee", "Recruitee", slug, rows)
            if per_slug:
                print(f"  [Recruitee/{slug}] {per_slug} jobs")
            time.sleep(0.3)
        except Exception as e:
            print(f"  [Recruitee/{slug}] failed: {e}")
            continue

    print(f"  [Recruitee] TOTAL {len(results)} jobs across {len(RECRUITEE_SLUGS)} companies")
    return results


# -- 19. germantechjobs.de RSS ------------------------------------------------
# Public, no auth: https://www.germantechjobs.de/rss
# Big German tech-jobs aggregator. Each <item> title is formatted as
# "{role} @ {company} [{salary range}]". We split on " @ " to lift the
# company out of the title. Feed is ~14 MB.
#
# Until 28 December 2026 the first 300 items were read. The feed held 1,983 then, 387 of
# them of one day, and of its 33 student and beginner ads of the last two weeks no run had
# seen 12. Now every item of the last _GTJ_DAYS is read. The text of an
# ad seen before is not worked out again.

_GERMANTECHJOBS_RSS = "https://www.germantechjobs.de/rss"
_GTJ_DAYS = 14


def _parse_gtj_title(raw: str) -> tuple[str, str]:
    """
    Split 'Role Title @ Company GmbH [salary range]' into (title, company).
    Falls back to (raw, '') if no ' @ ' separator.
    """
    raw = (raw or "").strip()
    if not raw:
        return "", ""
    # Strip trailing [salary] bracket
    bracket = raw.rfind("[")
    if bracket > 0 and raw.endswith("]"):
        raw = raw[:bracket].strip()
    # Split on " @ "
    if " @ " in raw:
        title, _, company = raw.rpartition(" @ ")
        return title.strip(), company.strip()
    return raw, ""


def scrape_germantechjobs() -> list[dict]:
    """
    Pull the germantechjobs.de RSS feed. Each <item> is a job posting with
    title, link, pubDate, and HTML description. No auth, no rate limit.
    """
    results: list[dict] = []
    try:
        r = _guarded_get(_GERMANTECHJOBS_RSS, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            print(f"  [GermanTechJobs] HTTP {r.status_code}, skipping")
            return results
        from datetime import datetime, timedelta, timezone
        from email.utils import parsedate_to_datetime
        from lxml import etree
        since = datetime.now(timezone.utc) - timedelta(days=_GTJ_DAYS)
        feed = etree.fromstring(r.content, etree.XMLParser(recover=True, huge_tree=True))
        for item in feed.iter("item") if feed is not None else ():
            raw_title = (item.findtext("title") or "").strip()
            title, company = _parse_gtj_title(raw_title)
            if not title:
                continue
            url = (item.findtext("link") or "").strip()
            posted = (item.findtext("pubDate") or "").strip()
            try:
                if parsedate_to_datetime(posted) < since:
                    continue
            except (TypeError, ValueError):
                pass                                # no date: read it, as before
            desc_html = item.findtext("description") or ""
            # Fall back to <content:encoded> for richer body if present
            encoded = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or ""
            if len(encoded) > len(desc_html):
                desc_html = encoded
            if make_id(url, title, company or "GermanTechJobs") in KNOWN_JOB_IDS:
                desc_html = ""
            desc = BeautifulSoup(desc_html, "html.parser").get_text(separator="\n").strip()
            results.append(job(
                title=title,
                company=company or "GermanTechJobs",
                location="Germany",   # feed is Germany-focused by definition
                url=url,
                source="GermanTechJobs",
                description=desc,
                posted_at=posted,
            ))
    except Exception as e:
        print(f"  [GermanTechJobs] failed: {e}")
        return results
    if results:
        _board_read("scrape_germantechjobs", "GermanTechJobs", "all", results)
    print(f"  [GermanTechJobs] {len(results)} jobs from RSS")
    return results


# -- 19b. Remote-EU boards (WorkingNomads + WeWorkRemotely) -------------------
# Two free, no-auth remote-job feeds discovered by mining peer projects
# (career-ops / EuroJobHunter). They're remote-focused, so the downstream
# location filter keeps only Germany/EU-remote-eligible roles and drops the
# US-only ones. Each source is wrapped in its own try/except.

def scrape_remote_eu_boards() -> list[dict]:
    results: list[dict] = []

    # WorkingNomads - clean JSON list
    try:
        r = _guarded_get("https://www.workingnomads.com/api/exposed_jobs/",
                         headers=HEADERS, timeout=15)
        if r.status_code == 200:
            for it in (r.json() or []):
                title = (it.get("title") or "").strip()
                url = (it.get("url") or "").strip()
                if not title or not url:
                    continue
                desc = BeautifulSoup(it.get("description", "") or "", "html.parser").get_text(" ").strip()
                results.append(job(
                    title=title,
                    company=(it.get("company_name") or "").strip() or "WorkingNomads",
                    location=(it.get("location") or "Remote").strip(),
                    url=url,
                    source="WorkingNomads",
                    description=desc,
                    posted_at=(it.get("pub_date") or ""),
                ))
    except Exception as e:
        print(f"  [WorkingNomads] failed: {e}")

    # WeWorkRemotely - programming + data RSS categories
    for cat in ("remote-programming-jobs", "remote-data-jobs"):
        try:
            r = _guarded_get(f"https://weworkremotely.com/categories/{cat}.rss",
                             headers=HEADERS, timeout=15)
            if r.status_code != 200 or "<item" not in r.text:
                continue
            soup = BeautifulSoup(r.text, "xml")
            for item in soup.find_all("item")[:60]:
                raw = (item.find("title").text if item.find("title") else "").strip()
                link = (item.find("link").text if item.find("link") else "").strip()
                if not raw or not link:
                    continue
                # WWR title format: "Company: Role"
                company, _, role = raw.partition(":")
                title = (role or raw).strip()
                region = (item.find("region").text if item.find("region") else "").strip()
                desc = BeautifulSoup(
                    item.find("description").text if item.find("description") else "",
                    "html.parser").get_text(" ").strip()
                results.append(job(
                    title=title,
                    company=company.strip() or "WeWorkRemotely",
                    location=region or "Remote",
                    url=link,
                    source="WeWorkRemotely",
                    description=desc,
                    posted_at=(item.find("pubDate").text if item.find("pubDate") else ""),
                ))
        except Exception as e:
            print(f"  [WeWorkRemotely/{cat}] failed: {e}")

    print(f"  [RemoteEU] {len(results)} jobs (WorkingNomads + WeWorkRemotely)")
    return results


# -- 20. Generic company career-page scraper (RESTORED) -----------------------
# Many large German companies use JavaScript-rendered SPAs, so this scraper
# often returns navigation links rather than real job titles. That is expected
# and accepted under the "attempt everything, tolerate errors" policy. We do
# not pre-exclude any URL here - every page is attempted on every run, errors
# are swallowed with a one-line status, and the rest of the pipeline continues.

def scrape_company_page(company_cfg: dict[str, Any]) -> list[dict]:
    results: list[dict] = []
    name = company_cfg["name"]
    url = company_cfg["url"]
    try:
        r = _guarded_get(url, headers=HEADERS, timeout=20)
        soup = BeautifulSoup(r.text, "html.parser")

        # Generic heuristic: look for job-like links
        job_links = soup.select(
            "a[href*='job'], a[href*='career'], a[href*='position'], "
            "a[href*='stelle'], a[href*='vacancy']"
        )
        seen_titles: set[str] = set()
        for link in job_links[:30]:
            title = link.get_text(strip=True)
            href = link.get("href", "")
            if not title or len(title) < 5 or len(title) > 120:
                continue
            if title in seen_titles:
                continue
            seen_titles.add(title)
            job_url = href if href.startswith("http") else f"https://{url.split('/')[2]}{href}"
            results.append(job(title, name, "Germany", job_url, name))
    except Exception as e:
        print(f"  [{name}] failed: {e}")
    return results


def scrape_company_pages() -> list[dict]:
    results: list[dict] = []
    for cfg in COMPANY_PAGES:
        try:
            jobs = scrape_company_page(cfg)
            results.extend(jobs)
        except Exception as e:
            print(f"  [{cfg.get('name', '?')}] aborted: {e}")
        time.sleep(1)
    print(f"  [Company pages] {len(results)} jobs across {len(COMPANY_PAGES)} pages")
    return results


# -- 21. berlinstartupjobs.com RSS (best-effort) ------------------------------
# Probed earlier and the feed was intermittently behind Cloudflare 403. Per
# "attempt everything, tolerate errors" we still try the RSS every run and
# no-op cleanly when the feed isn't reachable.

_BSJ_RSS = "https://berlinstartupjobs.com/feed/"


def scrape_berlinstartupjobs() -> list[dict]:
    results: list[dict] = []
    try:
        r = _guarded_get(_BSJ_RSS, headers=HEADERS, timeout=15)
        if r.status_code != 200 or "<item" not in r.text:
            print(f"  [BerlinStartupJobs] HTTP {r.status_code} or no feed, skipping")
            return results
        soup = BeautifulSoup(r.text, "xml")
        for item in soup.find_all("item")[:100]:
            title = (item.find("title").text if item.find("title") else "").strip()
            link  = (item.find("link").text  if item.find("link")  else "").strip()
            if not title or not link:
                continue
            posted = (item.find("pubDate").text if item.find("pubDate") else "").strip()
            desc_html = (item.find("description").text if item.find("description") else "")
            # Prefer content:encoded when present (richer body)
            encoded = item.find("encoded")
            if encoded and len(encoded.text) > len(desc_html):
                desc_html = encoded.text
            desc = BeautifulSoup(desc_html or "", "html.parser").get_text(separator="\n").strip()
            # Company isn't in the feed reliably; categories sometimes carry it
            cats = [c.text for c in item.find_all("category") if c.text]
            company = (cats[0] if cats else "Berlin Startup Jobs")
            results.append(job(
                title=title,
                company=company,
                location="Berlin",   # feed is Berlin-focused by definition
                url=link,
                source="BerlinStartupJobs",
                description=desc,
                posted_at=posted,
            ))
    except Exception as e:
        print(f"  [BerlinStartupJobs] failed: {e}")
        return results
    print(f"  [BerlinStartupJobs] {len(results)} jobs from RSS")
    return results


# -- 22. join.com (best-effort, no public listing API found) -----------------
# Probed earlier and every endpoint variant returned 404 or 401. Per
# "attempt everything, tolerate errors" we still try a few candidate URLs
# every run, accept that none may respond, and print a one-line status.

_JOIN_CANDIDATES = (
    "https://join.com/api/v1/jobs?country=de",
    "https://join.com/api/companies/jobs?country=de",
    "https://join.com/feed",
    "https://join.com/jobs.json",
    "https://join.com/api/v1/public/jobs",
)


def scrape_join() -> list[dict]:
    """
    Best-effort probe of join.com candidate endpoints. As of last check the
    public API is auth-gated, but we try anyway so we'll pick it up if it
    ever opens.
    """
    results: list[dict] = []
    for url in _JOIN_CANDIDATES:
        try:
            r = _guarded_get(url, headers=HEADERS, timeout=10)
            if r.status_code != 200:
                continue
            ct = r.headers.get("Content-Type", "")
            # Try JSON first
            if "json" in ct.lower() or r.text.lstrip().startswith(("{", "[")):
                try:
                    data = r.json()
                except Exception:
                    continue
                # Try common shapes - none confirmed working
                items = (
                    data.get("jobs") if isinstance(data, dict) else None
                    or (data.get("results") if isinstance(data, dict) else None)
                    or (data if isinstance(data, list) else None)
                    or []
                )
                for it in items[:50]:
                    title = (it.get("title") or it.get("name") or "").strip()
                    if not title:
                        continue
                    company = (it.get("company") or {}).get("name", "") if isinstance(it.get("company"), dict) else (it.get("company") or "join.com")
                    location = it.get("location") or it.get("city") or ""
                    job_url = it.get("url") or it.get("link") or it.get("applyUrl") or ""
                    desc = it.get("description") or it.get("summary") or ""
                    posted = it.get("createdAt") or it.get("postedAt") or ""
                    if isinstance(desc, str) and ("<" in desc and ">" in desc):
                        desc = BeautifulSoup(desc, "html.parser").get_text(separator="\n").strip()
                    results.append(job(
                        title=title,
                        company=company,
                        location=str(location) or "Germany",
                        url=str(job_url),
                        source="Join",
                        description=str(desc),
                        posted_at=str(posted),
                    ))
                if results:
                    print(f"  [Join] {len(results)} jobs from {url}")
                    return results
            # Try XML/RSS if it looks like a feed
            if "<item" in r.text or "<entry" in r.text:
                soup = BeautifulSoup(r.text, "xml")
                for item in soup.find_all("item")[:50] or soup.find_all("entry")[:50]:
                    title = (item.find("title").text if item.find("title") else "").strip()
                    link  = (item.find("link").text  if item.find("link")  else "").strip()
                    if title and link:
                        desc = (item.find("description").text if item.find("description") else "")
                        desc = BeautifulSoup(desc or "", "html.parser").get_text().strip()
                        results.append(job(
                            title=title,
                            company="join.com",
                            location="Germany",
                            url=link,
                            source="Join",
                            description=desc,
                            posted_at=(item.find("pubDate").text if item.find("pubDate") else ""),
                        ))
                if results:
                    print(f"  [Join] {len(results)} jobs from {url}")
                    return results
        except Exception as e:
            # try the next candidate URL; don't abort
            continue
    print(f"  [Join] no public endpoint responded \u2014 skipping (will retry next run)")
    return results


# -- 23. XING jobs (Germany's recruiter-native network) -----------------------
# XING carries German SME / Mittelstand roles that never reach LinkedIn - the
# channel new grads most often credit for interviews. Public GraphQL endpoint
# at xing-one/api; the operation/field shape below was reverse-engineered live
# (introspection is disabled, so it was derived from the endpoint's own
# semantic-error feedback). Search returns title/company/location/url/date;
# the full description is pulled from each job page's JSON-LD JobPosting so the
# English/experience/German filters and the scorer have real text to judge.

# 2026-11-13: XING's robots.txt disallows /xing-one/api and /graphql/, the
# search endpoint this source used since 2026-09. Job pages (/jobs/{slug}) and
# the job sitemaps are allowed, so the source now reads the sitemaps: ten files
# of 50,000 URLs each, every URL with a lastmod date and a descriptive slug
# ("/jobs/koeln-werkstudent-data-analytics-146268547"). Recent student or
# junior tech slugs are picked first, then each page's JSON-LD JobPosting
# gives title, company, location, date and the full ad.
_XING_SITEMAP_INDEX = "https://www.xing.com/jobs/sitemap.xml.gz"
_XING_SITEMAP_DAYS = 2          # sitemap lastmod at most this old
_XING_FORM_SLUG = re.compile(
    r"werkstudent|working-student|studentisch|studentenjob|hiwi|hilfskraft|praktik|internship"
    r"|-intern-|-intern$|trainee|junior|berufseinsteiger|absolvent|teilzeit|part-time",
    re.IGNORECASE)
_XING_TECH_SLUG = re.compile(
    r"data|daten|informatik|software|entwickl|developer|python|machine-learning|-ml-|-ki-|-ai-"
    r"|kuenstlich|artificial|analyst|analytics|business-intelligence|-bi-|cloud|devops|mlops"
    r"|nlp|llm",
    re.IGNORECASE)
_XING_URL_RE = re.compile(r"<url>\s*<loc>([^<]+)</loc>\s*(?:<lastmod>([^<]+)</lastmod>)?", re.S)

_XING_DESC_CAP = 60  # max job pages fetched per run

_XING_COUNTRIES = {"DE": "Germany", "AT": "Austria", "CH": "Switzerland", "LU": "Luxembourg",
                   "NL": "Netherlands", "BE": "Belgium", "FR": "France", "PL": "Poland",
                   "ES": "Spain", "IT": "Italy", "GB": "United Kingdom", "US": "United States"}


def _utf8_text(r) -> str:
    """Response text, decoded as UTF-8 when the server names no charset.
    XING (like Stellenwerk) sends "text/html" without one, so requests falls
    back to ISO-8859-1 and every umlaut and dash arrives as mojibake.
    Since 2026-12-11 the page reader's decoding below does this (XING, E.ON
    and the Personio feeds read the same); JOBHUNTER_PAGE_CHARSET=off keeps
    the reading of before."""
    if page_charset_on():
        return _response_text(r)
    ctype = (getattr(r, "headers", {}) or {}).get("content-type", "") or ""
    if "charset" in ctype.lower():
        return r.text
    content = getattr(r, "content", b"") or b""
    return content.decode("utf-8", "replace") if content else (getattr(r, "text", "") or "")


# -- A fetched page read by its real character set (2026-12-11) ---------------
# requests reads a "text/html" answer that names no charset as ISO-8859-1, the
# old default of HTTP, and the page reader (_fetch_full_description) took
# r.text. On 10 and 11 December 41 of the 91 ads judged carried text decoded
# that way: 34 of 35 Workday-CXS rows, all 5 Workday rows and 2 web-search
# pages ("weltweit fÃ¼hrend" for "weltweit führend"; "fließend" lost its "ß"
# to a control character). The German check read no demand above B1 in four
# Airbus ads and one Fresenius ad that had one once the text was repaired.
# The bytes received are now decoded once, in this order:
#   1. a byte order mark; without one, a NUL at every second byte of the start,
#      as UTF-16 text has it;
#   2. the charset the Content-Type header names; but a Latin-1 name
#      (iso-8859-1, latin-1, us-ascii, windows-1252) or iso-8859-15 over bytes
#      that are UTF-8 with letters of more than one byte is read as UTF-8: the
#      server's default header over a UTF-8 page;
#   3. a <meta charset> or http-equiv charset in the first 4,096 bytes, else
#      the encoding of an XML declaration (a feed has no <meta>), with the
#      same exception, which here holds for every name over valid UTF-8. A
#      UTF-16 or UTF-32 name there is passed over: bytes an ASCII search can
#      read are not UTF-16, and a wrong <meta charset="utf-16"> turned a page
#      into CJK characters. (In the header it is passed over only when the
#      bytes are valid UTF-8 without a NUL);
#   4. strict UTF-8;
#   5. with replacement characters for the broken bytes: the charset the header
#      names, as requests reads it, or the one the page names when it reads at
#      least four letters for each one it breaks; else, also under a name that
#      says UTF-8, whichever of UTF-8 and windows-1252 reads more of the page's
#      letters: UTF-8 when it has at least as many well-formed ones as there are
#      broken bytes that windows-1252 reads as a letter (_utf8_with_broken).
#      Before 2026-12-11 the last step was always windows-1252, and a UTF-8
#      answer with one broken byte and no charset named lost every umlaut
#      ("fÃ¼hrend") on XING, E.ON, the Personio feeds and the page reader; a real
#      Latin-1 page has no such letters and still reads as windows-1252.
# Answers with a wrong name or broken bytes that are read right since 2026-12-17:
#   - windows-1252 bytes that an XML declaration, a <meta> or the header calls
#     UTF-8, or a page calls UTF-16: every umlaut was a replacement character;
#   - valid UTF-8 that a page or feed calls iso-8859-15, shift_jis or the like,
#     or the header iso-8859-15: every umlaut was garbled;
#   - UTF-8 with more than three broken bytes, or one per 1,000 characters: ten
#     in an answer of 2,435 characters garbled 480 marks;
#   - UTF-8 with a broken byte that an old <meta> calls iso-8859-1, also under a
#     header that rightly says UTF-8 (against a Latin-1 name UTF-8 needs four
#     well-formed letters for each broken one);
#   - UTF-16 without its mark: it kept a NUL beside every letter;
#   - a feed that calls itself iso-8859-1 and holds quotes, dashes or euro signs:
#     they became control characters. The name means windows-1252, as in browsers.
# A name Python does not know, or one the bytes do not decode under, moves on
# to the next step. Only bytes already received through the robots guard are
# decoded: no request is added, changed or repeated. Rows kept with garbled
# text stay so until their page is read again. JOBHUNTER_PAGE_CHARSET=off reads
# r.text, as before.
_RE_HEADER_CHARSET = re.compile(r"charset\s*=\s*[\"']?\s*([\w.:-]+)", re.IGNORECASE)
_RE_META_CHARSET = re.compile(rb"<meta\b[^>]*?charset\s*=\s*[\"']?\s*([\w.:-]+)", re.IGNORECASE)
_RE_XML_ENCODING = re.compile(rb"^\s*<\?xml\b[^>]*?\bencoding\s*=\s*[\"']?\s*([\w.:-]+)", re.IGNORECASE)
_META_CHARSET_BYTES = 4096
_LATIN1_CODECS = ("iso8859-1", "ascii", "cp1252", "iso8859-15")   # the names of step 2, as codecs.lookup gives them
_WIDE_CODECS = ("utf-16", "utf-32")                       # never named by bytes an ASCII search can read
# A letter of more than one byte in UTF-8. DF as its first byte is left out: that
# script is on no page read here, and "ß" before a closing quote in windows-1252
# has the same bytes.
_RE_UTF8_LETTER = re.compile(rb"[\xc2-\xde][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}")
# Bytes that are no sign of windows-1252 when they stand alone: ASCII, FE and FF,
# and the first byte of a cut UTF-8 letter (C2, C3, E2, EF, F0).
_NO_CP1252_LETTER = bytes(range(0x80)) + b"\xc2\xc3\xe2\xef\xf0\xfe\xff"
_LETTERS_PER_BROKEN = 4                                   # keeps a name the page gives, or overrules a Latin-1 name
_BOMS = ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe\x00\x00", "utf-32"), (b"\x00\x00\xfe\xff", "utf-32"),
         (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16"))


def page_charset_on() -> bool:
    return os.environ.get("JOBHUNTER_PAGE_CHARSET", "on").strip().lower() != "off"


def _codec(name) -> str:
    """Python's name for the charset `name`, or "" when it knows no text
    encoding of that name."""
    import codecs
    try:
        codec = codecs.lookup(str(name or "").strip().strip("\"'")).name
        b"".decode(codec)                                  # "base64" and the like are no charsets
        return codec
    except (LookupError, ValueError):
        return ""


def _decode_strict(raw: bytes, codec: str):
    try:
        return raw.decode(codec)
    except (UnicodeDecodeError, LookupError, ValueError):
        return None


def _utf16_without_mark(raw: bytes) -> str:
    """Step 1 above: the UTF-16 codec of bytes that start like text in it: NULs in
    one half of the pairs (in most of them: a dash or a low quote has none) and
    none in the other half. Else ""."""
    first, second = raw[:64:2], raw[1:64:2]
    for codec, letters, high in (("utf-16-le", first, second), ("utf-16-be", second, first)):
        if high and 0 not in letters and 4 * high.count(0) >= 3 * len(high):
            return codec
    return ""


def _utf8_with_broken(raw: bytes, per_broken: int = 1):
    """Step 5 above: the bytes as UTF-8 with replacement characters when they hold
    at least `per_broken` well-formed letters of more than one byte for each broken
    byte that windows-1252 reads as a letter or mark, else None."""
    letters = len(_RE_UTF8_LETTER.findall(raw))
    broken = len(_RE_UTF8_LETTER.sub(b"", raw).translate(None, _NO_CP1252_LETTER))
    return raw.decode("utf-8-sig", "replace") if letters and letters >= per_broken * broken else None


def _response_text(r) -> str:
    """The text of a response, decoded by its real character set (see above).
    An answer without bytes (a fake, or a body already read) gives r.text."""
    try:
        raw = getattr(r, "content", None)
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            return getattr(r, "text", "") or ""
        raw = bytes(raw)
        for bom, codec in _BOMS:
            if raw.startswith(bom):
                text = _decode_strict(raw, codec)
                if text is None and codec.startswith(_WIDE_CODECS):
                    text = raw.decode(codec, "replace")    # cut in a letter, UTF-16 all the same (2026-12-17)
                if text is not None:
                    return text
                break
        wide = _utf16_without_mark(raw)                    # (2026-12-17)
        if wide:
            return raw.decode(wide, "replace")
        utf8 = _decode_strict(raw, "utf-8")
        multibyte = utf8 is not None and _RE_UTF8_LETTER.search(raw) is not None
        headers = getattr(r, "headers", None) or {}
        ctype = str(headers.get("content-type") or headers.get("Content-Type") or "")
        found = _RE_HEADER_CHARSET.search(ctype)
        named = [(found.group(1), False)] if found else []
        head = raw[:_META_CHARSET_BYTES]
        found = _RE_META_CHARSET.search(head) or _RE_XML_ENCODING.search(head)
        if found:
            named.append((found.group(1).decode("ascii", "ignore"), True))
        kept = None                                        # a named charset with replacement characters (step 5)
        for name, in_page in named:
            codec = _codec(name)
            if not codec:
                continue                                   # a name Python does not know
            if codec.startswith(_WIDE_CODECS) and (in_page or (utf8 is not None and 0 not in raw)):
                continue                                   # a UTF-16 name over ASCII or UTF-8 bytes (2026-12-11)
            latin1 = codec in _LATIN1_CODECS
            if multibyte and (latin1 or in_page):
                return utf8                                # a wrong name over UTF-8 bytes
            if utf8 is None and (latin1 or codec == "utf-8"):
                text = _utf8_with_broken(raw, _LETTERS_PER_BROKEN if latin1 else 1)
                if text is not None:
                    return text                            # UTF-8 with broken bytes (2026-12-17)
            text = raw.decode("cp1252", "replace") if codec == "iso8859-1" else _decode_strict(raw, codec)
            if text is not None:
                return text
            if kept is None and not latin1 and codec != "utf-8":
                text = raw.decode(codec, "replace")        # the bytes do not fit that name
                letters = len(re.findall(r"[^\x00-\x7f\ufffd]", text))
                if not in_page or letters >= _LETTERS_PER_BROKEN * text.count("\ufffd"):
                    kept = text
        if utf8 is not None:
            return utf8
        if kept is None:
            kept = _utf8_with_broken(raw)
        return kept if kept is not None else raw.decode("cp1252", "replace")
    except Exception:
        return getattr(r, "text", "") or ""


def _xing_location(loc) -> str:
    """'City, Germany' from XING's location object. XING only gave the bare
    city, and a bare German town the scorer's pre-screen did not know
    (Paderborn, Iserlohn, Nürnberg ...) was dropped as 'outside Germany'."""
    loc = loc or {}
    city = (loc.get("city") or "").strip()
    code = ((loc.get("country") or {}).get("countryCode") or "").strip().upper()
    country = _XING_COUNTRIES.get(code, code)
    if city and country:
        return f"{city}, {country}"
    return city or country or "Germany"


def _xing_fetch_description(url: str) -> str:
    """Pull the full description from a XING job page's JSON-LD JobPosting."""
    try:
        import json as _json
        r = _guarded_get(url, headers={"User-Agent": HEADERS["User-Agent"]}, timeout=12)
        _answer_note(url, r)              # a refusal is said to _fetch_full_description (2026-12-09)
        if r.status_code != 200:
            return ""
        soup = BeautifulSoup(_utf8_text(r), "html.parser")
        for s in soup.find_all("script", type="application/ld+json"):
            if not s.string:
                continue
            try:
                d = _json.loads(s.string)
            except Exception:
                continue
            if isinstance(d, dict) and d.get("@type") == "JobPosting":
                return BeautifulSoup(d.get("description", "") or "", "html.parser").get_text(" ", strip=True)
        return ""
    except Exception:
        return ""


def _xing_slug_wanted(url: str) -> bool:
    slug = url.rsplit("/", 1)[-1]
    return bool(_XING_FORM_SLUG.search(slug) and _XING_TECH_SLUG.search(slug)) or _wanted_title(_slug_words(url))


def _gunzip_text(content: bytes) -> str:
    import gzip
    try:
        return gzip.decompress(content).decode("utf-8", "replace")
    except Exception:
        return (content or b"").decode("utf-8", "replace")


def _xing_candidates(now=None) -> list[str]:
    """Recent student or junior tech job URLs from XING's job sitemaps, newest
    first."""
    from datetime import datetime, timedelta, timezone
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=_XING_SITEMAP_DAYS)).isoformat()
    r = _guarded_get(_XING_SITEMAP_INDEX, headers=HEADERS, timeout=30)
    if r.status_code != 200:
        print(f"  [XING] sitemap index HTTP {r.status_code}")
        return []
    files = [u for u in re.findall(r"<loc>([^<]+)</loc>", _gunzip_text(r.content))
             if re.search(r"/jobs/\d+-sitemap\.xml", u)]
    picked: list[tuple[str, str]] = []
    for f in files:
        rr = _guarded_get(f.strip(), headers=HEADERS, timeout=60)
        if rr.status_code != 200:
            continue
        for loc, lastmod in _XING_URL_RE.findall(_gunzip_text(rr.content)):
            if (lastmod or "") >= cutoff and _xing_slug_wanted(loc):
                m = re.search(r"-(\d+)$", loc.strip())
                picked.append((int(m.group(1)) if m else 0, loc.strip()))
    # A lastmod also moves when an old ad is edited; the id only grows with
    # new postings, so the highest ids are the freshest (an Exxeta ad from
    # August carried a lastmod of that week).
    picked.sort(reverse=True)
    return [u for _, u in picked]


def _xing_page(url: str) -> list[dict]:
    try:
        r = _guarded_get(url, headers={"User-Agent": HEADERS["User-Agent"]}, timeout=15)
        if r.status_code != 200:
            return []
        d = _parse_jsonld_jobposting(_utf8_text(r))
        if not d:
            return []
        title = (d.get("title") or "").strip()
        if not title:
            return []
        org = d.get("hiringOrganization") or {}
        company = (org.get("name") if isinstance(org, dict) else str(org or "")) or "XING"
        location = _ld_place(d)
        desc = BeautifulSoup(d.get("description") or "", "html.parser").get_text(" ", strip=True)
        return [job(title=title, company=company, location=location, url=url, source="XING",
                    description=desc, posted_at=str(d.get("datePosted") or ""))]
    except Exception:
        return []


_XING_NEW_CAP = 200   # postings newer than the last run's newest: all of them, up to this many


def _xing_id(url: str) -> int:
    m = re.search(r"-(\d+)$", (url or "").strip())
    return int(m.group(1)) if m else 0


def scrape_xing() -> list[dict]:
    """XING via its job sitemaps and each page's JSON-LD (see _XING_SITEMAP_INDEX).

    The sitemaps name every posting, and an id only grows with new postings,
    so this source can tell what is new: an id above the newest one the last
    delivered run saw (sweep.py keeps that number). All of those are read,
    then the list is filled up to _XING_DESC_CAP with the newest of the rest,
    as before. A row with a new id says so (_board_new): it is new on XING
    whatever date it prints, the filler is not."""
    try:
        cands = _xing_candidates()
    except Exception as e:
        print(f"  [XING] sitemap read failed: {e}")
        return []
    import sweep
    try:
        before = int(sweep.mark_value("board|xing|all", "top_id") or 0)
    except (TypeError, ValueError):
        before = 0
    # The new ones oldest first, so that when there are more than the cap the
    # number kept below can move on and the rest is read by the next run.
    new = sorted((u for u in cands if before and _xing_id(u) > before), key=_xing_id)[:_XING_NEW_CAP]
    taken = set(new)
    rest = [u for u in cands if u not in taken]
    picked = new + rest[:max(0, _XING_DESC_CAP - len(new))]
    results = _parallel_collect(picked, _xing_page, "XING", workers=4)
    for row in results:
        row["_board_new"] = bool(before) and _xing_id(row.get("url", "")) > before
    # The newest id up to which every new posting was really read. A page
    # that could not be read stops it there: kept as "read", that posting
    # and the ones after it would never count as new again.
    read = {_xing_id(row.get("url", "")) for row in results}
    if before:
        top = before
        for u in new:
            if _xing_id(u) not in read:
                break
            top = _xing_id(u)
    else:
        top = max(read, default=0)
    if top:
        _board_read("scrape_xing", "XING", "all", results, top_id=top)
    print(f"  [XING] {len(results)} jobs from {len(picked)} of {len(cands)} recent student/junior "
          f"tech postings in the sitemaps"
          + (f" ({len(new)} newer than the last run's newest)" if before else ""))
    return results


# -- Shared: JSON-LD JobPosting extractor -------------------------------------
# Many German boards embed a schema.org JobPosting block in each posting page.
# Pages often carry several ld+json blocks (BreadcrumbList, ItemList, ...), so
# the parser must select @type == JobPosting specifically.

_JSONLD_RE = re.compile(
    r"<script\b[^>]*\btype\s*=\s*[\"']?application/ld\+json[\"']?[^>]*>(.*?)</script>",
    re.S | re.I)


def _is_jobposting(item) -> bool:
    t = item.get("@type") if isinstance(item, dict) else None
    return t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t)


def _parse_jsonld_jobposting(html: str) -> dict | None:
    """The first schema.org JobPosting in a page. Since 2026-11-13 the script
    tag may carry other attributes or single quotes, the block may wrap its
    items in @graph, and @type may be a list; the old regex matched only the
    exact tag <script type="application/ld+json">."""
    for m in _JSONLD_RE.finditer(html or ""):
        try:
            d = json.loads(m.group(1).strip(), strict=False)
        except Exception:
            continue
        stack = d if isinstance(d, list) else [d]
        while stack:
            item = stack.pop(0)
            if not isinstance(item, dict):
                continue
            if _is_jobposting(item):
                return item
            graph = item.get("@graph")
            if isinstance(graph, list):
                stack.extend(graph)
    return None


def _jsonld_jobpostings(html: str) -> list[dict]:
    """Every schema.org JobPosting of a page, in page order (2026-12-11, the
    web-search page check): from every JSON-LD block, also inside lists,
    @graph, the items of an ItemList and a page's mainEntity.
    _parse_jsonld_jobposting keeps giving the first one, as before."""
    found = []
    for m in _JSONLD_RE.finditer(html or ""):
        try:
            d = json.loads(m.group(1).strip(), strict=False)
        except Exception:
            continue
        stack, steps = [d], 0
        while stack and steps < 5000:
            item = stack.pop(0)
            steps += 1
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                if _is_jobposting(item):
                    found.append(item)
                    continue
                for key in ("@graph", "itemListElement", "item", "mainEntity"):
                    if isinstance(item.get(key), (list, dict)):
                        stack.append(item[key])
    return found


def _jsonld_location(d: dict) -> str:
    locs = d.get("jobLocation") or []
    if isinstance(locs, dict):
        locs = [locs]
    cities = []
    for l in locs:
        addr = (l or {}).get("address") or {}
        c = addr.get("addressLocality") or addr.get("addressRegion")
        if c:
            cities.append(str(c))
    return ", ".join(cities[:3]) or "Germany"


# -- E.ON - jobs.eon.com sitemap + JSON-LD (2026-11-13) -----------------------
# E.ON's old CSB board (careers.eon.com) answers its search with a Cloudflare
# challenge and returned 0 jobs from 5 Nov 2026 on. The board moved to
# jobs.eon.com, whose robots.txt allows everything except /api/, /admin/ and
# newsletter pages and points to a sitemap of every posting (404 that day, 41
# of them student or trainee roles). Each ad page carries a JSON-LD JobPosting.
# Pages are about 420 KB, so slugs are filtered before any page is requested.
_EON_SITEMAP = "https://jobs.eon.com/sitemap.xml"
_EON_SLUG = re.compile(
    r"werkstudent|working[-_]student|studentisch|praktik|internship|\bintern\b|hilfskraft|trainee",
    re.IGNORECASE)
_EON_CAP = 45


def _ld_place(d: dict) -> str:
    """'City, Country' from a JSON-LD JobPosting's first jobLocation."""
    locs = d.get("jobLocation") or []
    locs = [locs] if isinstance(locs, dict) else locs
    addr = ((locs[0] if locs else {}) or {}).get("address") or {}
    if not isinstance(addr, dict):
        return "Germany"
    country = addr.get("addressCountry") or ""
    if isinstance(country, dict):
        country = country.get("name") or ""
    return _xing_location({"city": addr.get("addressLocality") or "",
                           "country": {"countryCode": str(country)[:2]}})


def _eon_page(url: str) -> list[dict]:
    try:
        r = _guarded_get(url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return []
        d = _parse_jsonld_jobposting(_utf8_text(r))
        if not d or not (d.get("title") or "").strip():
            return []
        org = d.get("hiringOrganization") or {}
        company = (org.get("name") if isinstance(org, dict) else str(org or "")) or "E.ON"
        desc = BeautifulSoup(d.get("description") or "", "html.parser").get_text("\n", strip=True)
        return [job(title=d["title"].strip(), company=company, location=_ld_place(d), url=url,
                    source="E.ON", description=desc, posted_at=str(d.get("datePosted") or ""))]
    except Exception:
        return []


def scrape_eon() -> list[dict]:
    try:
        r = _guarded_get(_EON_SITEMAP, headers=HEADERS, timeout=30)
        if r.status_code != 200:
            print(f"  [E.ON] sitemap HTTP {r.status_code}")
            return []
        urls = [_html.unescape(u.strip()) for u in re.findall(r"<loc>([^<]+)</loc>", _utf8_text(r))]
        urls = [u for u in urls if "/job/" in u
                and _EON_SLUG.search(urllib.parse.unquote(u).replace("-", " "))]
        picked = _pages_to_read("E.ON", urls, _EON_CAP)
        rows = _read_pages("E.ON", picked, _eon_page, workers=4)
        print(f"  [E.ON] {len(rows)} student/trainee roles from {len(picked)} of {len(urls)} in the sitemap")
        return rows
    except Exception as e:
        print(f"  [E.ON] failed: {e}")
        return []


# -- Absolventa (D2) - German graduate/trainee board via sitemap + JSON-LD ----
# Germany's dedicated graduate-entry board: trainee programmes and
# Direkteinstieg roles that ATS APIs never surface. sitemap-stellen.xml lists
# ~9,100 posting URLs (verified live); slugs are descriptive, so a vocabulary
# prefilter keeps the fetch volume to the data/AI subset before any page is
# requested. Detail pages carry a clean JSON-LD JobPosting (verified).
_ABSOLVENTA_SITEMAP = "https://www.absolventa.de/sitemap-stellen.xml"
_ABSOLVENTA_VOCAB = re.compile(
    r"data|analyst|machine|scientist|kuenstlich|artificial|intelligen|python"
    r"|-ki-|informatik|software|developer|entwickler",
    re.IGNORECASE,
)
# Since the Werkstudent pivot the slug must ALSO look like a student role.
# Absolventa mixes graduate-entry and student jobs in one sitemap, and the
# owner is only eligible for (and only wants) the student half.
_ABSOLVENTA_STUDENT = re.compile(
    r"werkstudent|working-student|studentische|studentenjob|hiwi"
    r"|praktik|internship|praxissemester"
    # entry-level full-time roles (2026-10-14: full-time is in the pool)
    r"|junior|trainee|berufseinsteiger|absolvent|graduate|einsteiger|entry",
    re.IGNORECASE,
)
# The board is full of retail/gastro/sales roles; exclude by slug before
# spending a fetch. Praktikum/Ausbildung are the wrong employment form.
_ABSOLVENTA_EXCLUDE = re.compile(
    r"schueler|ausbildung|verkauf|verkaeuf|bedienung"
    r"|vertrieb|gastro|filial|lager|kurier",
    re.IGNORECASE,
)
_ABSOLVENTA_CAP = 150


def _absolventa_id(url: str) -> int:
    """Numeric posting id in the URL (they grow with time: ~3,850 a day)."""
    m = re.search(r"/stellenangebote/(\d+)-", url)
    return int(m.group(1)) if m else 0


def _absolventa_page(url: str) -> list[dict]:
    try:
        r = _guarded_get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return []
        d = _parse_jsonld_jobposting(r.text)
        if not d:
            return []
        title = _html.unescape(d.get("title") or "").strip()      # "Engineering &amp; Technology"
        if not title:
            return []
        desc = BeautifulSoup(d.get("description") or "", "html.parser").get_text(separator="\n")
        org = d.get("hiringOrganization") or {}
        return [job(
            title=title,
            company=_html.unescape(org.get("name") or "Absolventa").strip(),
            location=_jsonld_location(d),
            url=url,
            source="Absolventa",
            description=desc,
            posted_at=d.get("datePosted") or "",
        )]
    except Exception:
        return []


def scrape_absolventa() -> list[dict]:
    try:
        r = _guarded_get(_ABSOLVENTA_SITEMAP, headers=HEADERS, timeout=30)
        if r.status_code != 200:
            print(f"  [Absolventa] sitemap HTTP {r.status_code}")
            return []
        urls = re.findall(r"<loc>(.*?)</loc>", r.text)
        candidates = []
        for u in urls:
            slug = u.rsplit("/", 1)[-1]
            if (((_ABSOLVENTA_VOCAB.search(slug) and _ABSOLVENTA_STUDENT.search(slug)) or _wanted_title(_slug_words(u)))
                    and not _ABSOLVENTA_EXCLUDE.search(slug)):
                candidates.append(u)
        # NEWEST first: the sitemap lists old ids first, so a plain slice kept the
        # stale postings and the freshness filter then dropped every one of them.
        candidates.sort(key=_absolventa_id, reverse=True)
        picked = _pages_to_read("Absolventa", candidates, _ABSOLVENTA_CAP)
        results = _read_pages("Absolventa", picked, _absolventa_page)
        print(f"  [Absolventa] {len(results)} jobs from {len(picked)} slug-matched pages "
              f"({len(candidates)} matched of {len(urls)} in sitemap)")
        return results
    except Exception as e:
        print(f"  [Absolventa] failed: {e}")
        return []


# -- get-in-IT (D1) - German entry-level IT board via sitemap + __NEXT_DATA__ -
# A board of junior/graduate IT roles in Germany, largely SMEs without a
# Greenhouse/Personio presence. Landing-page pagination is broken (verified:
# ?page=2 returns page 1's jobs), so the sitemap's ~1,200 individual posting
# URLs are the real index. Detail pages embed the posting as
# __NEXT_DATA__ props.initialState.jobJob.job (verified live).
_GETINIT_SITEMAP = "https://www.get-in-it.de/sitemap.xml"
_GETINIT_CAP = 80
_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)


def _getinit_page(url: str) -> list[dict]:
    try:
        r = _guarded_get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return []
        m = _NEXT_DATA_RE.search(r.text)
        if not m:
            return []
        data = json.loads(m.group(1))
        j = (((data.get("props") or {}).get("initialState") or {})
             .get("jobJob") or {}).get("job") or {}
        header = j.get("header") or {}
        title = (header.get("title") or "").strip()
        if not title:
            return []
        desc = BeautifulSoup(j.get("content") or "", "html.parser").get_text(separator="\n")
        info = j.get("jobInfo") or {}
        # The board tags target degrees; surfacing them lets the existing
        # Masters filter see e.g. "Master/Diplom, Promotion" requirements.
        degrees = ", ".join(info.get("degrees") or [])
        if degrees:
            desc += f"\nAbschluss: {degrees}"
        return [job(
            title=title,
            company=(header.get("companyName") or "get in IT").strip(),
            location=", ".join((header.get("locations") or [])[:3]) or "Germany",
            url=url,
            source="GetInIT",
            description=desc,
        )]
    except Exception:
        return []


def scrape_getinit() -> list[dict]:
    try:
        r = _guarded_get(_GETINIT_SITEMAP, headers=HEADERS, timeout=30)
        if r.status_code != 200:
            print(f"  [GetInIT] sitemap HTTP {r.status_code}")
            return []
        # Pair each job loc with its lastmod so fresh postings are fetched first.
        entries = re.findall(r"<loc>(.*?)</loc>\s*(?:<lastmod>(.*?)</lastmod>)?", r.text)
        changed = dict(entries)
        jobs_urls = sorted((u for u, _lm in entries if "/jobsuche/p" in u), key=lambda u: changed.get(u) or "",
                           reverse=True)
        picked = _pages_to_read("GetInIT", jobs_urls, _GETINIT_CAP)
        results = _read_pages("GetInIT", picked, _getinit_page)
        print(f"  [GetInIT] {len(results)} jobs from {len(picked)} pages "
              f"({len(jobs_urls)} in sitemap)")
        return results
    except Exception as e:
        print(f"  [GetInIT] failed: {e}")
        return []


# -- hiring.cafe (G1) - one aggregated feed over 40+ ATS platforms ------------
# hiring.cafe indexes ATS boards directly, including platforms this repo has
# no client for (Teamtailor, iCIMS, Avature, Dover, OracleCloud...). Its
# Next.js data route serves the search server-side filtered by country.
# The seniorityLevel="Entry Level" filter was dropped in the Werkstudent
# pivot: the keyword itself is now the narrow filter, and German student ads
# are tagged inconsistently (Entry Level vs Internship), so filtering on it
# silently lost eligible roles. Unofficial API: the buildId changes on every
# deploy, so it is re-bootstrapped from the homepage each run, and any
# breakage lands in the existing dead-source alarm.
_HIRINGCAFE_QUERIES = ("werkstudent", "working student",
                       "studentische hilfskraft", "praktikum", "internship")
_HIRINGCAFE_BUILDID_RE = re.compile(r'"buildId":"([^"]+)"')
_HIRINGCAFE_GERMANY = {
    "formatted_address": "Germany", "types": ["country"],
    "geometry": {"location": {"lat": 51.2, "lon": 6.7}},
    "id": "user_country",
    "address_components": [{"long_name": "Germany", "short_name": "DE", "types": ["country"]}],
    "options": {"flexible_regions": ["anywhere_in_continent", "anywhere_in_world"]},
}


def scrape_hiringcafe() -> list[dict]:
    results: list[dict] = []
    seen_urls: set[str] = set()
    try:
        import urllib.parse
        home = _guarded_get("https://hiringcafe.com", headers=HEADERS, timeout=20)
        m = _HIRINGCAFE_BUILDID_RE.search(home.text)
        if not m:
            print("  [HiringCafe] buildId not found on homepage \u2014 site redeployed with a new layout?")
            return []
        build_id = m.group(1)

        for query in _HIRINGCAFE_QUERIES:
            state = json.dumps({
                "searchQuery": query,
                "locations": [_HIRINGCAFE_GERMANY],
            })
            url = (f"https://hiringcafe.com/_next/data/{build_id}/index.json"
                   f"?searchState={urllib.parse.quote(state)}")
            r = _guarded_get(url, headers={**HEADERS, "x-nextjs-data": "1"}, timeout=25)
            if r.status_code != 200:
                print(f"  [HiringCafe] '{query}' HTTP {r.status_code}")
                continue
            hits = (r.json().get("pageProps") or {}).get("ssrHits") or []
            for h in hits:
                v5 = h.get("v5_processed_job_data") or {}
                countries = v5.get("workplace_countries") or []
                if countries and "DE" not in countries:
                    continue
                apply_url = (h.get("apply_url") or "").strip()
                if not apply_url or apply_url in seen_urls:
                    continue
                seen_urls.add(apply_url)
                title = (v5.get("core_job_title")
                         or (h.get("job_information") or {}).get("title") or "").strip()
                if not title:
                    continue
                cities = v5.get("workplace_cities") or []
                langs = v5.get("language_requirements") or []
                # Compose a description from the structured fields; the real
                # posting sits on the target ATS behind apply_url and the
                # language requirement matters most for downstream filters.
                desc_bits = [
                    f"Seniority: {v5.get('seniority_level', '')}",
                    f"Language requirements: {', '.join(langs)}" if langs else "",
                    f"Company sector: {v5.get('company_sector_and_industry', '')}",
                    str(v5.get("company_tagline") or ""),
                ]
                results.append(job(
                    title=title,
                    company=(v5.get("company_name") or "HiringCafe").strip(),
                    location=", ".join(str(c) for c in cities[:3]) or "Germany",
                    url=apply_url,
                    source="HiringCafe",
                    description="\n".join(b for b in desc_bits if b),
                    posted_at=v5.get("estimated_publish_date") or "",
                    apply_url=apply_url,
                ))
            time.sleep(1)
    except Exception as e:
        print(f"  [HiringCafe] failed: {e}")
    print(f"  [HiringCafe] {len(results)} student-role DE jobs "
          f"across {len(_HIRINGCAFE_QUERIES)} queries")
    return results


# -- LinkedIn guest API (direct, server-side filtered) -------------------------
# LinkedIn serves logged-out job search through a public guest endpoint that
# accepts filters JobSpy does not expose, crucially f_TPR (time range).
# LinkedIn rate-limits at roughly 10 requests per IP, so the budget has to be
# spent on postings that could actually be eligible.
#
# One request returns 10 cards, not 25 (measured 2026-11-17: start=0, 10 and
# 20 gave 30 different postings, and start=25 began with the 26th). The loop
# below used to ask for start = page * 25 and so read the cards 1-10, 26-35,
# 51-60 ... of every query: 15 of every 25 results were never read. The offset
# of a query now advances by the number of cards its last request returned.
#
# The f_E (experience level) filter was REMOVED in the Werkstudent pivot.
# "werkstudent" in the keyword is now the real filter, and German student ads
# are tagged inconsistently across Internship / Entry level / even Mid-Senior,
# so an f_E allowlist quietly dropped eligible roles. Recall matters more than
# budget here because the keyword already narrows the result set far below the
# per-IP ceiling. Fargate assigns a fresh public IP per task, so the budget
# resets every run.

_LI_GUEST_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
_LI_GUEST_QUERIES = (
    "werkstudent data", "werkstudent machine learning",
    "werkstudent künstliche intelligenz", "werkstudent informatik",
    "working student data", "working student AI",
    "studentische hilfskraft informatik",
    "praktikum data science", "praktikum machine learning",
    "internship data science germany",
    "teilzeit data", "part-time data analyst",
    # full-time, entry level (2026-10-14)
    "junior data scientist", "junior machine learning engineer",
    "junior data analyst", "entry level ai engineer",
)
_LI_GUEST_PAGES = 10          # LinkedIn throttles around page 10 per IP
_LI_GUEST_PAGE_SLEEP = 1.5    # pace like a human; stop instantly on 429
_LI_ID_RE = re.compile(r"/jobs/view/(?:[^/?]*-)?(\d{6,})")


def _li_canonical_url(href: str) -> str:
    """Normalize any LinkedIn job link to https://www.linkedin.com/jobs/view/<id>.

    Guest cards link with locale hosts and tracking params
    (de.linkedin.com/jobs/view/data-scientist-...-4432582958?position=3...),
    while JobSpy uses the bare form. Same posting must produce the same id or
    cross-source dedup treats them as two jobs."""
    m = _LI_ID_RE.search(href or "")
    return f"https://www.linkedin.com/jobs/view/{m.group(1)}" if m else (href or "")


def scrape_linkedin_guest() -> list[dict]:
    # Shared buffer, so a timeout can keep what was collected (see _PARTIAL_BUFFERS).
    results: list[dict] = _LI_GUEST_PARTIAL
    results.clear()
    seen_urls: set[str] = set()

    # BREADTH BEFORE DEPTH. LinkedIn throttles at roughly 10 pages per IP, and
    # the old query-by-query loop spent that entire budget on the FIRST query:
    # a real run 429'd on query 2 of 7 and the last five queries never ran at
    # all, so "werkstudent informatik" and the English phrasings contributed
    # nothing. Pages are therefore interleaved - page 1 of every query, then
    # page 2 of every query - so a throttle costs depth on every query equally
    # instead of erasing most of them. Page 1 is also where the freshest and
    # most relevant hits sit, so shallow-and-wide beats deep-and-narrow here.
    exhausted: set[str] = set()
    # Where the next request of each query starts: the cards read so far.
    offsets: dict[str, int] = {q: 0 for q in _LI_GUEST_QUERIES}

    for page in range(_LI_GUEST_PAGES):
        if len(exhausted) == len(_LI_GUEST_QUERIES):
            break
        for query in _LI_GUEST_QUERIES:
            if query in exhausted:
                continue
            try:
                r = _guarded_get(
                    _LI_GUEST_URL,
                    params={
                        "keywords": query,
                        "location": "Germany",
                        # Seconds window: 24h normally, 7 days in catch-up.
                        "f_TPR": f"r{_max_age_hours() * 3600}",
                        "start": offsets[query],
                    },
                    headers=HEADERS, timeout=15,
                )
                if r.status_code == 429:
                    # Per-IP budget exhausted. Keep what we have; pushing on
                    # just makes LinkedIn block harder.
                    print(f"  [LinkedIn-Guest] 429 at '{query}' page {page + 1} \u2014 "
                          f"stopping with {len(results)} jobs from "
                          f"{len(_LI_GUEST_QUERIES) - len(exhausted)} live queries")
                    exhausted.update(_LI_GUEST_QUERIES)
                    break
                if r.status_code != 200:
                    exhausted.add(query)
                    continue

                soup = BeautifulSoup(r.text, "html.parser")
                cards = soup.select("li")
                offsets[query] += len(cards)
                if len(cards) < 5:
                    # End of results for this query. The cards of this last,
                    # short page are still read below (they used to be thrown
                    # away with the page).
                    exhausted.add(query)

                for c in cards:
                    a = c.select_one("a.base-card__full-link") or c.select_one("a")
                    t = c.select_one(".base-search-card__title")
                    co = c.select_one(".base-search-card__subtitle")
                    loc = c.select_one(".job-search-card__location")
                    tm = c.select_one("time")
                    url = _li_canonical_url(a.get("href", "") if a else "")
                    if not url or not t or url in seen_urls:
                        continue
                    seen_urls.add(url)
                    results.append(job(
                        title=t.get_text(strip=True),
                        company=co.get_text(strip=True) if co else "LinkedIn",
                        location=loc.get_text(strip=True) if loc else "Germany",
                        url=url,
                        source="linkedin",     # same source label as JobSpy's rows:
                                               # the dead-source alarm and parity check
                                               # track LinkedIn coverage as a whole
                        description="",
                        posted_at=(tm.get("datetime") or "") if tm else "",
                    ))
                time.sleep(_LI_GUEST_PAGE_SLEEP)
            except Exception as e:
                print(f"  [LinkedIn-Guest] '{query}' page {page + 1} failed: {e}")
                exhausted.add(query)
                continue

    # Same two-phase enrichment as JobSpy: title-screen first, then parallel
    # description fetches for the plausible subset only. Postings seen on an
    # earlier day are dropped by node_filter's first line whatever their text
    # says, so their descriptions are not fetched (the JobSpy lanes skip them
    # the same way since 2026-11-11; this source did not until 2026-11-13).
    unseen = [j for j in results if j.get("id") not in KNOWN_JOB_IDS]
    _enrich_jobspy_descriptions(unseen)
    print(f"  [LinkedIn-Guest] {len(results)} student-role jobs "
          f"across {len(_LI_GUEST_QUERIES)} queries ({len(results) - len(unseen)} already seen, "
          f"descriptions not fetched)")
    return list(results)


# -- LinkedIn, one lane (2026-11-17) --------------------------------------------
# Until this lane, two things asked LinkedIn's public job search at the same
# time and from the same address: python-jobspy (84 queries, the first 50
# results of each, no pause after a refusal) and the guest lane above (16
# queries). In the run of 17 November 2026, 10:00, LinkedIn refused 48 of the
# 84 python-jobspy queries (HTTP 429) and the guest lane at its second
# request. Measured the same day from a home address, one request every four
# seconds: the search "Werkstudent Data Science" returned 379 results for the
# last SEVEN hours, in an order that is not by date (sortBy changes nothing
# on this address), with the wanted titles spread over the whole list: the
# first 50 held about four in ten of them. "Werkstudent" alone returned more
# than 410 for the same seven hours. About 125 requests in a quarter of an
# hour were answered, then came the first 429.
#
# So requests are the scarce thing, and this lane spends them in an order:
#   1. Lists for North Rhine-Westphalia, read to the END: one form word
#      ("Werkstudent", "Praktikum") with the state as location (checked: 10
#      of 10 cards lay in the state). On-site work counts only there (owner,
#      2026-09-07), and read to the end a list holds every such posting of
#      the window. Such a list is neither short nor pure: "Werkstudent" in
#      NRW had 272 results for six evening hours, 93 of them with a student
#      or intern title, and those stood anywhere in it (ranks 201 to 250
#      still held 14), so there is no point at which it can be left early.
#   2. (Until 24 November 2026: the first page of every keyword search.)
#   3. Lists for all of Germany, read to the end (_LI_POOLS_GERMANY).
#   4. The keyword searches (config.SEARCH_QUERIES and the guest queries),
#      ONE AT A TIME, each to its end or to _LI_DEPTH, the search that has
#      waited longest first; the ones a read does not reach go first in the
#      next. LinkedIn ranks them over the whole ad text, so they find the
#      posting whose title says nothing.
#      Until 24 November 2026 every read took the first page of each search
#      and then went page by page across all of them: LinkedIn's allowance
#      (70 to 140 requests a read) ran out on the first pages, 112 of 114
#      searches were cut short in every run, and the keyword searches had
#      not been read to the end for 124 to 159 hours. Over nine email runs
#      the first pages (335 of them) brought 56 postings no other search
#      found, while 15 deeper pages of three searches read from a home
#      address held 25 new postings the pipeline had never seen. Page one is
#      ranked, not new: depth finds what breadth does not.
#      A keyword search asks for what it has not read to its end, but never
#      for more than the age rule lets through (48 hours, a week for an
#      internship search): older postings fail that rule anyway.
# A list holds every posting with its word, most of them no tech work, and
# each kept card costs a description fetch. A list therefore keeps only the
# cards whose title names tech work (TITLE_IS_TECH, set by main.node_scrape).
#
# Stage 3 holds "Werkstudent" and "Praktikum" for all of Germany since
# 18 November 2026 (owner: "i want all jobs frm linkedin all of them to be in
# the run"). Measured from the production address at noon that day: 135
# postings in the last hour for "Werkstudent", read to the end in 15 requests.
# The workplace filter that would cut the list down to remote and hybrid work
# (f_WT) is ignored by this address (with 1, 2, 3 and without it the same 140
# postings came back), so the whole list is read and its cards keep only tech
# titles like the NRW lists. LinkedIn is read five times a day (two email runs
# and three LinkedIn-only reads, li_inbox.py), so a list covers three to
# eight hours, about 500 postings at the busiest time, under LinkedIn's 1,000.
# A list for all of Germany that reaches the 1,000 anyway counts as read
# (LinkedIn serves nothing past it, and asking again for a longer stretch
# would reach it again); the digest says so. Read for the first time, such a
# list asks only for the last _LI_POOL_FIRST_HOURS, so the first run with it
# does not spend its requests on a day's backlog the keyword searches had.
# A keyword search with a list word in it (or a word LinkedIn answers with the
# same postings, _LI_POOL_ALSO) goes to stage 4.
#
# One request at a time, a pause after each. After a refusal the lane waits
# and goes on more slowly; it does not drop the search. A search that could
# not be read as far as planned keeps its place: sweep.py remembers the time
# up to which each search has been read, the next run asks it for everything
# since then, and such searches go first within their stage.
# Since 4 December 2026 (a first version on 1 December): a list asks only for
# its new hours, since the read that last read it to its end or gave the rest
# up (_LI_LIST_RESTART_CARDS); the lists' new hours go first, then the hours
# they gave up before, then the keyword searches with what is left. Every hour
# a list gives up is kept with its mark, said in the email and read again
# while it is fresh. A keyword search that a read cuts short goes on in
# the next read (_LI_RESUME_HOURS), its newest results first. A job page is
# asked like a search page. JOBHUNTER_LINKEDIN_SHARE=off restores the above.
_LI_PAGE_SIZE = 10            # cards per request
_LI_RESULT_LIMIT = 1000       # LinkedIn serves nothing beyond the first 1,000 results
# A list is stopped here, and counts as cut short. LinkedIn matches loosely:
# "Trainee" with NRW as location returned 600 results for six hours, nearly
# all apprenticeships ("Ausbildung zum ..."), and "Junior" a list in which 19
# of the first 250 titles said junior. A word that behaves like that must not
# eat the requests of everything after it, and the digest then says that a
# list has gone unread. The lists that are read ("Werkstudent" 272 and
# "Praktikum" 339 results for six evening hours) stay well below it.
_LI_LIST_LIMIT = 800
_LI_PACE = float(os.environ.get("JOBHUNTER_LINKEDIN_PACE", "3"))          # seconds between requests
# Results read per keyword search: 50, as with python-jobspy on the days
# LinkedIn let its query through. The lane started with 30, not knowing what
# LinkedIn would answer from the production address. Its first run (17
# November, 21:08) read 95 searches, 333 requests in 1,303 seconds, and not
# one was refused: 3.9 seconds a request with the description fetches in
# between. Five pages for each of the 93 keyword searches are 465 requests,
# the two NRW lists around 100 more, about 37 minutes. A search the lane
# cannot finish keeps its place for the next run (sweep.py).
# Since 24 November 2026 a keyword search is read to its end (see above), so
# this is only the most one search may take in one read: 200 results, 20
# requests, a fifth of a daytime read, so one broad search cannot eat a read.
# Since 28 December 2026 60 results: LinkedIn answers some 40 search pages in a read,
# and two searches of 200 took them all (see "Taking turns" below).
_LI_DEPTH = int(os.environ.get("JOBHUNTER_LINKEDIN_DEPTH", "60"))
# The lane's time, waits and description fetches included. python-jobspy's
# LinkedIn lane ran for about 33 minutes of a run (the 14 minutes of the
# other sources plus 19 on its own); the scrape as a whole took 40.
_LI_SECONDS = int(os.environ.get("JOBHUNTER_LINKEDIN_SECONDS", "2400"))
_LI_WAITS = (60, 120, 240)    # after the first, the second and every later refusal in a row
_LI_GIVE_UP_AFTER = 4         # waits in a row without one answer: the next refusal ends the lane
# After a refusal the pause grows by half (never past _LI_PACE_MAX), and after
# _LI_EASE_AFTER answers in a row it shrinks by the same step again, never
# below _LI_PACE. Before 18 November it only grew: in the run of 18 November
# 10:00 the fourth of seven refusals came at minute 22, and from then on the
# lane asked once every 12 seconds, about 70 requests in its last 18 minutes,
# so 93 of 95 searches were cut short. The same scheme (grow on a refusal,
# ease after 20 clean answers) is what spinlud/py-linkedin-jobs-scraper uses.
_LI_SLOWER = 1.5
_LI_PACE_MAX = 12.0
_LI_EASE_AFTER = 20
_LI_EMPTY_PAGE_CHARS = 400    # an answer without cards that is longer than this is no empty result
_LI_POOL_HOURS = 48           # a pool is never asked for more: older ads fail the freshness rule
_LI_PUBLISH_EVERY = 40        # cards between two description fetches
_LI_NRW = "North Rhine-Westphalia, Germany"
# Two words are enough. Read to the end for the same six hours, "Werkstudent"
# and "Working Student" kept 62 and 59 cards and shared 55, "Praktikum" and
# "Internship" 59 and 56 and shared 56; the English words added two school
# placements and nothing else. Each list costs about 30 requests for six hours.
_LI_POOLS_NRW = ("Werkstudent", "Praktikum")
# Empty again since 19 November 2026. With "Werkstudent" and "Praktikum" for
# all of Germany on, five reads in a row (18 November 13:30 to 19 November
# 10:00) never finished either list: they came after the first pages of the
# keyword searches and LinkedIn's allowance ran out first (0, 0, 0, 120 and
# 160 cards while their window grew to 28 hours). Read first they would not
# fit either: at three times the NRW size they need 100 to 230 requests a
# read, and from 18 November 11:58 on LinkedIn refused every read within its
# first 1 to 17 requests and then about every fifth, so a read got 96 to 176.
# The NRW lists finished in every read. Remote and hybrid student roles
# elsewhere come from the keyword searches (_LI_REMOTE_QUERIES among them).
_LI_POOLS_GERMANY: tuple = ()
# Part-time (owner, 2026-11-18: "also adds the ones with part time"). Not as a
# list: "Teilzeit" in NRW alone had more than 118 postings in one hour (the
# measurement was refused before the end), 5 of them with tech work in the
# title and none with both part-time and tech work in it. LinkedIn matches
# every ad that mentions the word, "Vollzeit oder Teilzeit" included, so the
# list would spend LinkedIn's small daytime allowance on nothing. Instead,
# keyword searches that pair part-time with tech work, read like the other
# keyword searches: with NRW as location (on-site there is wanted) ...
_LI_NRW_QUERIES = ("Teilzeit Data", "Teilzeit Informatik", "Teilzeit Softwareentwicklung", "Teilzeit Python",
                   "Teilzeit Datenanalyse", "Part-time Data", "Part-time Software Developer")
# ... and for all of Germany with the words of remote and hybrid work, next to
# the part-time searches config.SEARCH_QUERIES already has.
_LI_PART_TIME_QUERIES = ("Teilzeit KI", "Teilzeit Machine Learning", "Teilzeit Business Intelligence",
                         "Teilzeit Remote Data", "Teilzeit Homeoffice Informatik", "Part-time Remote Data",
                         "Part-time Machine Learning")
# Student roles with the words of remote and hybrid work, for all of Germany
# (2026-11-19): what the lists for all of Germany were meant to bring, as
# keyword searches LinkedIn ranks over the whole ad text.
_LI_REMOTE_QUERIES = ("Werkstudent remote", "Werkstudent Homeoffice", "Working Student remote",
                      "Praktikum remote", "Internship remote")
# Words LinkedIn answers with the same postings as a list word (NRW, 17
# November: "Working Student" and "Werkstudent" kept 59 and 62 cards and
# shared 55, "Internship" and "Praktikum" 56 and 59 and shared 56).
_LI_POOL_ALSO = {"werkstudent": ("working student",), "praktikum": ("internship",)}
_LI_POOL_FIRST_HOURS = 3
# The order of a read (2026-12-04): the lists' new hours, then the hours the
# lists gave up before, then the keyword searches with what is left. From 28
# November LinkedIn refused 147 of 395 requests in the email runs (37%), and a
# read got 23 to 64 answered requests (median 38). The two NRW lists need about
# 15 of them at 06:30 and 11 at 10:00, 33 at 13:30, 57 at 17:00 and 40 at 22:30
# (medians of the reads that read both to their end, 19 to 30 November) when
# they ask only for their new hours. On 1 December the keyword searches got
# half of every read, even when the lists alone would have fitted: in a
# simulation with 17% refused the lists then kept 77% of their tech postings
# against 99% with the lists first, and what a list did not reach was given up.
# Shared half and half with the keyword searches, the hours a list gave up were
# read again too slowly when reads come every two hours (a simulation of 4
# December): the window from their start to now grows with every read, and
# they went past the list's 48 hours unread. The keyword searches cannot keep
# up from this address in any order: every one of them needed its 20 pages
# since 24 November (801 of 801 first pages were full before), 2,240 requests
# for one round of the 112 against about 40 answered a read.
# A keyword search that a read cut short goes on in the next read from where
# it stopped (sweep.open_pass), one page before it, for the same stretch plus
# the hours since. Started again from its first page, as until 1 December
# 2026, it took the same pages in every read that could not finish it: from
# 24 to 30 November 278 of 727 keyword pages (38%) went to reads that cut
# their search short and were read again from the first page later
# ("Werkstudent Data Science": 9, 19 and 9 pages, then all 20), and half of a
# median read (19) is one page short of a search read to its depth. A reading
# is gone on with only if it began at most this many hours before: two gaps
# between reads, three reads in a row (17:00, 22:30, 06:30 is 13.5 hours);
# after longer the order of the results has moved on too far.
# Since 2026-12-04 that read first reads the search's newest results, for the
# hours since the reading began: postings published since then can rank above
# the point and push older results past the depth (a check of 4 December: 28
# of the first 200 were never read when the new postings ranked on top). If
# the newest results end before the depth, at most that many postings came in
# above any older result, so the rest is read to the depth plus that many.
# Only then does the search count as read. A reading is gone on with once.
_LI_RESUME_HOURS = 16
# The page before the point it stopped is read again: results that moved up
# by up to a page since (a posting closed, a ranking that changed) are still
# read. Without it they would fall between the two reads.
_LI_RESUME_OVERLAP = _LI_PAGE_SIZE
# A list that a read cut short after this many of its cards starts afresh in the
# next read: it is asked only for the hours since that read (sweep.window_hours_from).
# Asked again for everything since its last complete read, it brought back the
# same first cards, because the order is not by date: on 1 December 10:00 both
# lists read 200 cards of 26 hours, 25 were kept and all 25 had been seen
# before. Cut short after fewer cards, it keeps its stretch: re-reading up to
# five pages costs little. Since 2026-12-04 what it did not reach is kept with
# its mark ("owed"), said in the next email and read again while it is fresh
# (_li_again_plan); before, those hours were dropped without a word.
_LI_LIST_RESTART_CARDS = 50
# Turns of a keyword search kept with its mark: what it found that no other
# search or list found, for the run statistics (2026-12-04).
_LI_TURNS_KEPT = 10
_LI_DONE = ("end", "depth", "limit", "dry")
_LI_REFUSED = (429, 403, 999)
# Why a search was cut short, in words (run log and digest note).
_LI_WHY = {"time": "the time for LinkedIn was up", "refused": "LinkedIn refused further requests",
           "error": "requests failed", "long": "a list was longer than planned",
           "not reached": "not reached",
           "newest": "only the newest results of a search could be read"}
_li_clock = time.monotonic


# -- Sixty ads an answer, and lists that hold them all (2026-12-28) ----------------------
# The lane asked the address with which LinkedIn's result page loads more ads: 10 an
# answer. The result page itself gives the first 60 in one answer, with LinkedIn's own
# count of all results, and the address above goes on from there: the first 60 and three
# pages of 10 were 90 different ads. So every search begins with that page, and a keyword
# search of 60 results takes one request instead of six.
#
# LinkedIn searches by meaning. "Werkstudent" and "Working Student" bring the same number
# of results and mostly the same ads, and so do "Praktikum" and "Internship". Joined by AND
# with words of tech work, "Werkstudent" and "Praktikum" for all of Germany held in their
# first 60 results 29 of the 32 student and internship ads with a tech title that eleven
# searches of the same 24 hours found together; the three others were an engineer's
# internship, an HR job and a thesis in optics. "Trainee" and "Entry Level" held all 18
# beginner ads that six searches found. Before, only NRW was read as a list. The rest of
# Germany came from 84 keyword searches, of which a read reached a few: in twelve days 23 of
# all 112 had a turn, so an ad could wait for days.
#
# So a read begins with the first page of each list in _LI_WIDE, the most likely ads.
# Then it goes deeper into them by turns, into each until two pages in a row bring no new
# ad of the kind the list is for ("dry"; the results come in the order of relevance), for
# half of the read at most (_LI_WIDE_SECONDS). Then come the texts of
# the new ads (text_lookup.py first, so that fewer pages are asked), and with the time left
# the keyword searches that are no part of a list. The lists for NRW and the keyword
# searches for student, internship and beginner jobs are parts of the new lists and are not
# asked. The pace, the waits and the time of a read are unchanged, so no request is added.
# JOBHUNTER_LINKEDIN_WIDE=off: ten ads an answer, the NRW lists, every keyword search.
_LI_PAGE_URL = "https://www.linkedin.com/jobs/search"
_LI_FIRST_PAGE = 60
# So many result pages that cannot be read, and the read goes on with the other address: a
# changed page must not cost LinkedIn as a whole.
_LI_PAGE_UNREAD = 2
_LI_WIDE_DRY = 2
# The lists get at most this much of a read, so that the texts of what they found and the
# other searches get the rest; what a list did not reach is read again (_li_again_plan). In
# a usual read they end long before; the first one asks for a week of internships.
_LI_WIDE_SECONDS = 1200
_LI_TECH_WORDS = ('(Python OR SQL OR Informatik OR Software OR Softwareentwicklung OR "Data Science" OR "Machine Learning"'
                  ' OR "Künstliche Intelligenz" OR KI OR AI OR "Power BI" OR Automatisierung OR Datenanalyse)')
_LI_DATA_WORDS = ('("Data Science" OR "Machine Learning" OR "Data Analyst" OR "Data Engineer" OR Python OR SQL OR KI OR AI'
                  ' OR "Business Intelligence")')
# (name, words, place, the hours its first read asks for, the last _text_rank that counts as
# its kind: 0 student and internship titles with tech work, 1 beginner ones, 2 other tech work).
# NRW has a list of its own for student jobs, short enough to be read whole at busy hours.
_LI_WIDE = (
    ("werkstudent nrw", f"Werkstudent AND {_LI_TECH_WORDS}", _LI_NRW, 48, 1),
    ("werkstudent", f"Werkstudent AND {_LI_TECH_WORDS}", LOCATION, 48, 1),
    ("praktikum", f"Praktikum AND {_LI_TECH_WORDS}", LOCATION, 168, 1),
    ("trainee", f"Trainee AND {_LI_DATA_WORDS}", LOCATION, 48, 1),
    ("entry level", f'"Entry Level" AND {_LI_DATA_WORDS}', LOCATION, 48, 1),
    ("junior", f"Junior AND {_LI_DATA_WORDS}", LOCATION, 48, 1),
    ("data and ai titles", '"Data Scientist" OR "Data Analyst" OR "Data Engineer" OR "Machine Learning Engineer"'
                           ' OR "AI Engineer" OR "KI Entwickler"', LOCATION, 48, 2),
)
# A keyword search with one of these words is a part of a list above.
_LI_IN_A_LIST = re.compile(
    r"werkstud|student|praktik|praxissemester|\bintern(?:ship)?\b|hilfskraft|\bhiwi\b|trainee|junior|absolvent"
    r"|graduate|entry level|berufseinst", re.IGNORECASE)
_LI_LIST_KEYS = ("linkedin|nrw|", "linkedin|de|", "linkedin|all|")
# Wanted ads of earlier runs looked up in the open index before a read asks pages for them.
_LI_WAITING_LOOKUPS = 25


def linkedin_wide_on() -> bool:
    return linkedin_share_on() and os.environ.get("JOBHUNTER_LINKEDIN_WIDE", "on").strip().lower() != "off"


def linkedin_first_list() -> str:
    """The mark of the list every read begins with: how long ago LinkedIn was read."""
    return f"linkedin|all|{_LI_WIDE[0][0]}" if linkedin_wide_on() else "linkedin|nrw|werkstudent"


def _li_rank(title: str) -> int:
    """main's rank of a title (TEXT_RANK, main._text_rank). Without it every title counts, and
    a list is read to its end."""
    try:
        return int(TEXT_RANK(title)) if TEXT_RANK is not None else 0
    except Exception:
        return 0


# Set by main.node_scrape: title -> does it name tech work? None keeps every pool card.
TITLE_IS_TECH = None
# What the last run of the lane did (run log, digest note, run statistics).
LINKEDIN_REPORT: dict = {}


# -- The lane's text gate (2026-12-11) -------------------------------------------
# Job pages were 223 of the lane's 502 requests in the 12 runs of 10 to 11
# December. LinkedIn refused 78 of them, and the waits after those refusals took
# 12,660 s, 45% of the lane's time. The lane asked a page for every unseen card
# but ineligible or hard-senior titles (filters.title_is_worth_fetching), while
# main drops many rows on their title alone later: of the 269 LinkedIn rows of
# those runs in the audit, 72 fell to the Full-time title filter and 17 to the
# Employment-form filter. Now the lane asks no page for a card main drops on its
# title whatever its ad says, by main's own check (the hook below, set by
# main.node_scrape and main.read_linkedin_only like TITLE_IS_TECH): a form that is
# no job here (a thesis, an Ausbildung, a PhD, freelance work), which main's
# Employment-form filter reads from the title alone. Such a card counts as skipped
# on title and goes on without text; main drops it under the same filter, and the
# later text fetch never asks it, as that filter runs before it. The Full-time
# title filter is not used: it drops a row only as a full-time one, and main takes
# the form from the ad text too ("IT-Service-Mitarbeiter (m/w/d)" and "Research
# assistant with a bachelor's degree" got their student or part-time form from it
# alone). A first version also skipped a title without a student, part-time or
# tech word that named a non-tech, lead, manager or consultant role. The check of
# 2026-12-11 found "IT Support (m/w/d)" and "Junior IT Consultant (m/w/d)" among
# those, which main keeps once their ad says Werkstudent, so such a card was
# dropped on its title and lost. Kept to titles that say full-time themselves,
# which no ad text can change, that part would have spared no page of the 921
# LinkedIn rows of 10 and 11 December, so it is gone. Without the hook (a test
# without main) every page is asked as before. JOBHUNTER_LINKEDIN_TEXT_GATE=off
# asks a page for every unseen card, as before.
TITLE_FORM_OK = None          # title -> does main's Employment-form filter let it through?


def linkedin_text_gate_on() -> bool:
    return os.environ.get("JOBHUNTER_LINKEDIN_TEXT_GATE", "on").strip().lower() != "off"


def _li_title_skips(title: str) -> bool:
    """Does the lane leave the job page of a card with this title unasked (the
    text gate, 2026-12-11)? Only on main's word, for a title main drops whatever
    its ad says: a hook that fails asks the page."""
    if not linkedin_text_gate_on():
        return False
    try:
        return TITLE_FORM_OK is not None and not TITLE_FORM_OK(title)
    except Exception:
        return False


# -- Whose job page is asked first (2026-12-25) ---------------------------------
# From 18 to 25 December the rows kept without their text grew from 97 to 230, 198 of
# them from LinkedIn, and on 25 December the later text fetch got none of its 165
# LinkedIn pages: it comes after the lane, when LinkedIn has already refused. The lane
# gets pages, but only asked those of cards it had just found, in the order found. Now:
# - the lane begins with up to _LI_WAITING_TEXTS pages of wanted ads that wait for their
#   text (WAITING_TEXTS, set by main: student, internship and junior tech titles, the
#   newest first), at its own pace and inside its own time, so they take the place of
#   other requests and add none;
# - of the cards it has just found, the wanted ones are asked first (TEXT_RANK).
# An ad that got its text goes on like a card found in this read. A page answered
# without a text is named in LINKEDIN_REPORT["waiting_texts"], and main offers it once
# more at most. JOBHUNTER_LINKEDIN_WAITING_TEXTS sets the number (0 or off: none);
# JOBHUNTER_TEXT_ORDER=off asks in the order found and begins with none, as before.
_LI_WAITING_TEXTS = 6
WAITING_TEXTS: list = []      # rows of earlier runs still without their text, in the order to ask
TEXT_RANK = None              # title -> 0 for the most wanted; the lower, the sooner its page is asked


def text_order_on() -> bool:
    return os.environ.get("JOBHUNTER_TEXT_ORDER", "on").strip().lower() != "off"


def _li_waiting_texts_max() -> int:
    raw = os.environ.get("JOBHUNTER_LINKEDIN_WAITING_TEXTS", "").strip().lower()
    if raw == "off" or not text_order_on():
        return 0
    try:
        return max(0, int(raw)) if raw else _LI_WAITING_TEXTS
    except ValueError:
        return _LI_WAITING_TEXTS


def _by_text_rank(rows: list[dict]) -> list[dict]:
    """The rows with the most wanted titles first, equals in the order given."""
    if not text_order_on() or TEXT_RANK is None:
        return rows
    try:
        return sorted(rows, key=lambda j: TEXT_RANK(j.get("title") or ""))
    except Exception:
        return rows


# -- The wait the lane still owes LinkedIn, taken over by the text fetch (2026-12-11) --
# In 10 of the 12 runs of 10 to 11 December the lane ended on a refusal whose next
# wait (60, 120 or 240 s) no longer fitted its time. That refusal went unlogged and
# nothing kept when LinkedIn might be asked again, so the later text fetch began
# LinkedIn afresh, after only the lane's pace: in all ten runs LinkedIn refused it
# again 25 to 105 s after the lane had ended. Now the lane keeps, at such an end,
# what it still owes LinkedIn (LINKEDIN_REPORT["wait_owed"]: the wait, when it ends,
# the step of the waits it was on, and whether the lane gave up after four waits
# without an answer) and says in the log when LinkedIn may be asked again; it asks no
# job page in that wait either. The text fetch (_text_fetch_waiting) then asks
# LinkedIn nothing before that wait has passed, carries on with the lane's steps (a
# lane that ended on its second wait has the text fetch's first refusal wait 240 s,
# not 60, and the fourth refusal in the run leaves LinkedIn alone), and leaves
# LinkedIn alone for the run when the lane gave up or when the wait ends after the
# text fetch's own time. A lane that ended owing nothing keeps the step it ended on
# (LINKEDIN_REPORT["ladder_end"], 0 after an answer) and the text fetch starts at the
# lane's pace, as before. JOBHUNTER_LINKEDIN_HANDOVER=off takes over only the lane's
# pace, as before.
def linkedin_handover_on() -> bool:
    return os.environ.get("JOBHUNTER_LINKEDIN_HANDOVER", "on").strip().lower() != "off"


# -- The full lists, read only when due (2026-12-11) -----------------------------
# With the runs back to back (about 50 minutes apart on 10 to 11 December), every
# read of the two NRW lists asked for three hours (the hours since the last read
# rounded up, plus sweep.SLACK_HOURS), so two thirds of each list read repeated
# the read before. In the 12 runs the lists took 91 answered search pages and
# found 3 cards no other search found (0.03 a page); the keyword searches took 93
# pages and found 306 (3.29 a page), and only one keyword search got a turn in a
# run. A list is now asked only when its last read (its sweep "covered" or
# "from" mark) is at least JOBHUNTER_LINKEDIN_LIST_GAP_MIN minutes old, 100 by
# default. A list never read before, a catch-up run, and a list with hours owed
# or given up are asked as before. A list that is not due keeps its marks and
# owes nothing: its next read asks for the hours since its last read plus the
# same two hours of slack (about four), so the lists still cover every hour. The
# order is unchanged (_li_order): the requests the lists do not use go to the
# hours given up before and then to the keyword searches, the ones going on
# first. The five usual runs are at least 3.5 hours apart, so then the lists are
# always due. JOBHUNTER_LINKEDIN_LIST_GAP_MIN=0 (or off) asks the lists in every
# read, as before.
# 2026-12-28: 300 minutes. The two email runs come 3.5 hours after a LinkedIn-only read,
# so they leave the lists to those three reads, which cover the same hours, and give
# their own requests to the keyword searches.
_LI_LIST_GAP_MIN = 300


# -- Taking turns (2026-12-28) ------------------------------------------------------
# The lists went first, and on working days nothing was left after them: from 16 to 18
# December they took all 390 answered search pages of fifteen reads, on 19 December the
# hours they had given up took 142 more, and in twelve days 23 of the 112 keyword
# searches got a turn ("werkstudent data science" none since 12 December). A page of
# them is worth less: since 19 November 6,927 pages of the lists brought 1,308 ads the
# pipeline did not have, 4,330 pages of the keyword searches 9,330. Of the December ads
# 6.5 in 100 of the kind the lists keep fitted and 1.9 in 100 of the others, so a
# keyword page brought about three times as many fitting ads. Now the pages take turns: one for the lists
# (their new hours, then the hours they gave up), _LI_WORD_PAGES for the keyword
# searches; whoever has nothing left to read gives its turns to the other.
#
# Among the keyword searches the one that has waited longest still goes first, but the
# hours of a search for student jobs, internships or trainee posts count three times: of
# those ads with tech work in the title 6.6 in 100 fitted, of the full-time ones 1.0.
# Of the new cards, those whose title names neither tech work nor a student form (2 of
# 1,114 fitted) are not asked for their page here; the later text fetch does that by its
# own rules. No request is added. JOBHUNTER_LINKEDIN_TURNS=off: the order as before (the
# depth and the gap have settings of their own).
_LI_WORD_PAGES = 2
_LI_STUDENT_WEIGHT = 3
_LI_STUDENT_SEARCH = re.compile(
    r"werkstud|working student|student|praktik|praxissemester|\bintern(?:ship)?\b|hilfskraft|\bhiwi\b|trainee", re.IGNORECASE)


def linkedin_turns_on() -> bool:
    return os.environ.get("JOBHUNTER_LINKEDIN_TURNS", "on").strip().lower() != "off"


def _li_no_page_here(j: dict) -> bool:
    """A card of the last group of TEXT_RANK (main._text_rank): its title names neither
    tech work nor a student form."""
    try:
        return text_order_on() and TEXT_RANK is not None and TEXT_RANK(j.get("title") or "") >= 4
    except Exception:
        return False


def _li_list_gap_min() -> float:
    # "off" reads as 0, the lists in every read, as every other switch of this change
    # goes off with "off" (2026-12-11, follow-up: until then "off" kept the 100).
    if os.environ.get("JOBHUNTER_LINKEDIN_LIST_GAP_MIN", "").strip().lower() == "off":
        return 0.0
    gap = _seconds_setting("JOBHUNTER_LINKEDIN_LIST_GAP_MIN", _LI_LIST_GAP_MIN)
    return gap if gap < float("inf") else float(_LI_LIST_GAP_MIN)


def linkedin_lane_on() -> bool:
    """The paced lane reads LinkedIn, unless JOBHUNTER_LINKEDIN_LANE=legacy asks
    for the two lanes it replaced (python-jobspy and the guest lane)."""
    return os.environ.get("JOBHUNTER_LINKEDIN_LANE", "").strip().lower() != "legacy"


def linkedin_share_on() -> bool:
    """The lane of 4 December 2026 (see above): the lists' new hours first,
    then the keyword searches and the hours the lists gave up, each such hour
    said in the email and read again while fresh, a keyword search going on
    where a read stopped, job pages asked like search pages. Unless
    JOBHUNTER_LINKEDIN_SHARE=off asks for the lane as it was before 1 December:
    the lists first with their growing windows, every keyword search from its
    first page, main's job-page fetch, main's marks and main's warning. The
    switch can be turned back on at any time: what the lane keeps with the
    marks stays, and what is too old by then is said as lost."""
    return os.environ.get("JOBHUNTER_LINKEDIN_SHARE", "").strip().lower() != "off"


def _li_cards(html: str) -> tuple[int, list[dict]]:
    """(cards on the page, the cards that carry a link and a title)."""
    return _li_read_cards(BeautifulSoup(html or "", "html.parser").select("li"))


def _li_first_page(html: str) -> tuple[int | None, int, list[dict]]:
    """(LinkedIn's count of all results, cards on the page, the cards that carry a link and
    a title) of the result page. No count: the page says that it found nothing, or it is no
    result page (_li_found_nothing)."""
    soup = BeautifulSoup(html or "", "html.parser")
    count = soup.select_one(".results-context-header__job-count")
    digits = re.sub(r"\D", "", count.get_text()) if count else ""
    n_cards, cards = _li_read_cards(soup.select("ul.jobs-search__results-list > li"))
    return (int(digits) if digits else None), n_cards, cards


def _li_found_nothing(html: str) -> bool:
    """LinkedIn's result page for a search without results (and not a wall)."""
    return "no-results" in html and "jobs_guest_search" in html


def _li_read_cards(cards) -> tuple[int, list[dict]]:
    out = []
    for c in cards:
        a = c.select_one("a.base-card__full-link") or c.select_one("a")
        t = c.select_one(".base-search-card__title")
        url = _li_canonical_url(a.get("href", "") if a else "")
        if not url or not t:
            continue
        co = c.select_one(".base-search-card__subtitle")
        loc = c.select_one(".job-search-card__location")
        tm = c.select_one("time")
        out.append({"url": url, "title": t.get_text(strip=True),
                    "company": co.get_text(strip=True) if co else "LinkedIn",
                    "location": loc.get_text(strip=True) if loc else "Germany",
                    "posted_at": (tm.get("datetime") or "") if tm else ""})
    return len(cards), out


def _linkedin_plan() -> list[dict]:
    """The searches of one run and the stage each belongs to (see above)."""
    def search(key, words, stage, location, pool, depth):
        return {"key": f"linkedin|{key}", "words": words, "stage": stage,
                "location": location, "pool": pool, "depth": depth}

    wide = linkedin_wide_on()
    if wide:                                      # the lists of 28 December 2026
        plan = [{**search(f"all|{name}", words, 0, place, True, 0), "wide": True, "first_hours": hours, "kind": kind}
                for name, words, place, hours, kind in _LI_WIDE]
    else:
        plan = [search(f"nrw|{w.lower()}", w, 1, _LI_NRW, True, 0) for w in _LI_POOLS_NRW]
    pool_words = tuple(w.lower() for w in _LI_POOLS_GERMANY)
    pool_words += tuple(a for w in pool_words for a in _LI_POOL_ALSO.get(w, ()))
    taken: set[str] = set()
    for query in (list(_queries_by_form()) + list(_LI_GUEST_QUERIES) + list(_LI_PART_TIME_QUERIES)
                  + list(_LI_REMOTE_QUERIES)):
        name = " ".join(query.lower().split())
        if name in taken or (wide and _LI_IN_A_LIST.search(name)):
            continue
        taken.add(name)
        covered = any(w in name for w in pool_words)
        plan.append(search(f"q|{name}", query, 4 if covered else 2, LOCATION, False, _LI_DEPTH))
    for query in _LI_NRW_QUERIES:                 # keyword searches with NRW as location
        name = " ".join(query.lower().split())
        plan.append(search(f"nrwq|{name}", query, 2, _LI_NRW, False, _LI_DEPTH))
    plan += [search(f"de|{w.lower()}", w, 3, LOCATION, True, 0) for w in _LI_POOLS_GERMANY]
    return plan


def _li_order(plan: list[dict], on: bool = False, again: list | tuple = (), room=lambda: True):
    """The searches in the order they are asked, one page per turn: the lists
    page by page across each other, then the keyword searches one at a time,
    each until it is done (see above). With the lane of 4 December (`on`) the
    lists ask only for their new hours; after them come `again`, the hours the
    lists gave up before, read again, and then the keyword searches. A keyword
    search that goes on where an earlier read stopped comes first among them.
    Since 28 December 2026 the lists and the keyword searches take turns."""
    turns = on and linkedin_turns_on()

    def waited(s: dict) -> float:
        return s["unread"] * (_LI_STUDENT_WEIGHT if turns and not s["pool"] and _LI_STUDENT_SEARCH.search(s["words"]) else 1)

    def still_open(stages):
        group = [s for s in plan if s["stage"] in stages and not s["status"]]
        # going on where an earlier read stopped, then the longest unread: first
        return sorted(group, key=lambda s: (not s.get("continued"), -waited(s)))

    def keyword():
        for s in still_open((2, 4)):
            while not s["status"]:
                yield s

    wide = [s for s in plan if s.get("wide")]
    for s in wide:                                # the first page of every list (2026-12-28)
        while not s["status"] and not s.get("pages"):
            yield s
    while room():                                 # then the rest of them, page by page in turn
        group = [s for s in wide if not s["status"]]
        if not group:
            break
        yield min(group, key=lambda s: s.get("pages", 0))

    if not on:
        while still_open((1,)):
            yield from still_open((1,))
        while still_open((3,)):
            yield from still_open((3,))
        yield from keyword()
        return

    def lists():
        turn = 0
        for stage in (1, 3):
            last, answered = None, 0
            while True:
                group = still_open((stage,))
                if not group:
                    break
                if last is not None and last.get("pages", 0) == answered and len(group) > 1:
                    # The list just asked got no answer (refused, failed): the other
                    # list goes first, as in the lists-first order, so the refused
                    # request is not asked again one pause sooner (a check of
                    # 4 December: 60.8 s after the refusal against 66.1 s before).
                    group = [s for s in group if s is not last] or group
                # The list with the fewest pages answered in this read, between
                # equals the one asked longest ago: the lists stay level after a
                # refusal (with three requests in eight refused and a strict turn,
                # one list got 40 cards a read and the other 120).
                last = min(group, key=lambda s: (s.get("pages", 0), s.get("turn", -1)))
                answered, turn = last.get("pages", 0), turn + 1
                last["turn"] = turn
                yield last
        for s in again:
            while not s["status"]:
                yield s

    if not turns:
        yield from lists()
        yield from keyword()
        return
    waiting = {"lists": lists(), "words": keyword()}
    while waiting:
        for name in ("lists",) + ("words",) * _LI_WORD_PAGES:
            if name in waiting:
                s = next(waiting[name], None)
                if s is None:
                    del waiting[name]
                else:
                    yield s


def _li_going_on(s: dict) -> tuple[int, int, int] | None:
    """(the result to go on from, the hours to ask for, the hours since the
    reading began) when a keyword search goes on with a reading an earlier read
    left unfinished (2026-12-01): one page before where it stopped, the oldest
    time of that reading's window to now. None: it starts from its first page."""
    import math

    import sweep
    held = sweep.open_pass(s["key"])
    if held is None:
        return None
    read, age, hours = held
    start = read - _LI_RESUME_OVERLAP
    if age > _LI_RESUME_HOURS or not 0 < start < (s["depth"] or _LI_RESULT_LIMIT) or hours > sweep.MAX_HOURS:
        return None
    return start, hours, math.ceil(age)


# -- The hours a list gave up (2026-12-04) -----------------------------------------
# A list keeps with its mark ("owed") every stretch it could not read to its end
# and gave up: {"since", "until"} (the window the read asked), "read" (postings
# of it read, the point to go on from), "at" (when), "state" ("open": to be read
# again; "read": read again; "lost": its start left the list's window before
# that) and "said" (the state an email last said). A LinkedIn-only read sends no
# email, so what it gives up waits there for the next email run; only a
# delivered email run marks the entries said, and drops those read again or lost.
_LI_OWED_STATES = ("open", "read", "lost")
_LI_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_LI_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _li_time(value):
    """An ISO time as an aware datetime, or None."""
    from datetime import datetime, timezone
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _li_owed_entries(value) -> list[dict]:
    """The usable stretches stored with a list's mark (anything else is left out)."""
    out = []
    for e in value if isinstance(value, list) else ():
        if not isinstance(e, dict):
            continue
        since, until, read = _li_time(e.get("since")), _li_time(e.get("until")), e.get("read")
        if since is None or until is None or not since < until:
            continue
        if not isinstance(read, int) or isinstance(read, bool) or read < 0:
            read = 0
        state = e.get("state") if e.get("state") in _LI_OWED_STATES else "open"
        said = e.get("said") if e.get("said") in _LI_OWED_STATES else ""
        out.append({"since": e["since"], "until": e["until"], "read": read,
                    "at": str(e.get("at") or e["until"]), "state": state, "said": said})
    return out


def _li_span_text(since: str, until: str) -> str:
    """'Wed 3 Dec 11:00 to 17:00' in Berlin time (the day again when it differs)."""
    def local(value):
        when = _li_time(value)
        try:
            from zoneinfo import ZoneInfo
            return when.astimezone(ZoneInfo("Europe/Berlin")), ""
        except Exception:
            from datetime import timezone
            return when.astimezone(timezone.utc), " UTC"

    (a, zone), (b, _) = local(since), local(until)
    day = lambda t: f"{_LI_DAYS[t.weekday()]} {t.day} {_LI_MONTHS[t.month - 1]}"
    return (f"{day(a)} {a:%H:%M} to " + ("" if a.date() == b.date() else f"{day(b)} ")
            + f"{b:%H:%M}{zone}")


def _li_hours(entry: dict) -> int:
    return round((_li_time(entry["until"]) - _li_time(entry["since"])).total_seconds() / 3600)


def _li_list_window(s: dict, base: int, cap: int, now, owed: dict, given_up: dict) -> int:
    """The hours a list asks for (2026-12-04): its new hours, since the read that
    last read it to its end or gave the rest up (sweep "from"). Fills owed[key]
    with its stretches as stored, plus what this read gives up at its start: the
    rest of a stretch an old mark (written before 1 December) left unread, hours
    older than the list's window (lost: they cannot be asked any more), and a
    stretch whose start has left that window (lost)."""
    from datetime import timedelta

    import sweep
    key, name = s["key"], s["key"].split("|", 1)[1]
    entries = _li_owed_entries(sweep.mark_value(key, "owed"))
    stamp = now.isoformat(timespec="seconds")
    full = sweep.window_hours(key, base)
    fresh = sweep.window_hours_from(key, base)
    begun = sweep.resume_from(key)
    if sweep.mark_value(key, "from") is None and fresh < full and begun is not None:
        # An old mark: its last read cut it short (sweep._resume_from) and the
        # rest of that read's window is given up now; how much of it that read
        # read is not known.
        entries.append({"since": (now - timedelta(hours=full)).isoformat(timespec="seconds"),
                        "until": begun.isoformat(timespec="seconds"), "read": 0, "at": stamp,
                        "state": "open", "said": ""})
        given_up[name] = _li_hours(entries[-1])
    if fresh > cap:
        # LinkedIn is never asked for more than the list's window: older hours
        # since its last read cannot be read any more.
        lost_from = now - timedelta(hours=fresh)
        latest = max((_li_time(e["until"]) for e in entries), default=None)
        if latest is not None and latest > lost_from:
            lost_from = latest
        lost_until = now - timedelta(hours=cap)
        if (lost_until - lost_from).total_seconds() >= 3600:
            entries.append({"since": lost_from.isoformat(timespec="seconds"),
                            "until": lost_until.isoformat(timespec="seconds"), "read": 0, "at": stamp,
                            "state": "lost", "said": ""})
    for e in entries:
        if e["state"] == "open" and (now - _li_time(e["since"])).total_seconds() > cap * 3600:
            e["state"] = "lost"             # its start has left the list's window
    owed[key] = entries
    return min(fresh, cap)


def _li_again_plan(s: dict, entries: list[dict], now, cap: int) -> dict | None:
    """The list's open stretches read again (2026-12-04): one window from the
    oldest start among them, less the slack every window has, to now, going on
    one page before the fewest postings any of them had read (or before the
    point an earlier reading again reached from the same start). LinkedIn's
    time filter only counts back from now, so the newer hours are in the window
    too. Under a stable order (a longer window brought back the same first cards
    on 1 December) the postings a stretch did not reach still rank at or after
    its point: postings that come into the window, older or newer, only push
    them down, and the page before covers up to ten taken down above it. Newer
    postings ranked above the point were read by the list's new hours since."""
    import math

    import sweep
    open_ = [e for e in entries if e["state"] == "open"]
    if not open_:
        return None
    since = min(_li_time(e["since"]) for e in open_)
    point = min(e["read"] for e in open_)
    held = sweep.mark_value(s["key"], "again")
    if isinstance(held, dict) and _li_time(held.get("since")) == since:
        read = held.get("read")
        if isinstance(read, int) and not isinstance(read, bool) and read > point:
            point = read
    hours = min(cap, max(1, math.ceil((now - since).total_seconds() / 3600)) + sweep.SLACK_HOURS)
    return {"key": s["key"], "words": s["words"], "stage": s["stage"], "location": s["location"], "kind": s.get("kind"),
            "pool": True, "depth": 0, "again": True, "list": s, "since": since, "hours": hours,
            "offset": max(0, point - _LI_RESUME_OVERLAP), "unread": 0.0, "ids": set(), "errors": 0,
            "status": "", "continued": False}


def _li_tech_title(title: str) -> bool:
    """Does a list keep a card with this title? TITLE_IS_TECH decides; without
    it, or when it fails, the card is kept."""
    if TITLE_IS_TECH is None:
        return True
    try:
        return bool(TITLE_IS_TECH(title))
    except Exception:
        return True


def _li_ask(s: dict, first: bool = False) -> tuple[str, str]:
    """('ok' | 'refused' | 'error', body) for the next page of one search. `first`: the
    result page itself, with 60 ads."""
    params = {"keywords": s["words"], "location": s["location"], "f_TPR": f"r{s['hours'] * 3600}"}
    if not first:
        params["start"] = s["offset"]
    try:
        r = _guarded_get(_LI_PAGE_URL if first else _LI_GUEST_URL, params=params, headers=HEADERS,
                         timeout=25 if first else 15)
    except Exception:
        return "error", ""
    if r.status_code in _LI_REFUSED:
        return "refused", ""
    if r.status_code != 200:
        return "error", ""
    return "ok", r.text or ""


def _li_search_yield(plan: list[dict], found_by: dict, row_known: dict) -> dict:
    """Per search read in this run: [pages answered, postings found, postings
    no other search found, of those the ones not seen before]. A search that
    keeps finding nothing of its own only repeats the others: over several
    runs these numbers say which searches can go. A list's hours read again
    (2026-12-04) count as pages of that list."""
    found, only, only_new = Counter(), Counter(), Counter()
    for url, keys in found_by.items():
        for key in keys:
            found[key] += 1
        if len(keys) == 1:
            (key,) = keys
            only[key] += 1
            if url in row_known and not row_known[url]:
                only_new[key] += 1
    pages: Counter = Counter()
    for s in plan:
        if s.get("pages"):
            pages[s["key"]] += s["pages"]
    return {key.split("|", 1)[1]: [n, found[key], only[key], only_new[key]] for key, n in pages.items()}


def _li_turns(value) -> list[list]:
    """A keyword search's last turns as stored: [[read start, pages, postings only it brought], ...]."""
    out = []
    for t in value if isinstance(value, list) else ():
        if (isinstance(t, list) and len(t) == 3 and isinstance(t[0], str)
                and all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in t[1:])):
            out.append(t)
    return out[-_LI_TURNS_KEPT:]


def scrape_linkedin(with_inbox: bool = True) -> list[dict]:
    """LinkedIn's public job search in one paced lane (see above). An email
    run (`with_inbox`) puts the postings that the LinkedIn-only reads found
    since (li_inbox.py) in front of what it reads itself."""
    from datetime import timedelta

    import config as _cfg
    import sweep

    results: list[dict] = _LI_SWEEP_PARTIAL
    results.clear()
    LINKEDIN_REPORT.clear()
    import text_lookup
    text_lookup.begin()
    waiting: list[dict] = []
    inbox_unreadable = False
    if with_inbox:
        import li_inbox
        waiting = li_inbox.load(skip_ids=KNOWN_JOB_IDS)
        inbox_unreadable = li_inbox.LOAD_FAILED
        results.extend(waiting)
    plan = _linkedin_plan()
    base = _max_age_hours()
    on = linkedin_share_on()
    turns = on and linkedin_turns_on()
    catchup = _cfg.is_catchup()
    keep = on and not catchup                   # the windows, marks and hours given up of 2026-12-04
    now = sweep.run_start()
    stamp = now.isoformat(timespec="seconds")
    owed: dict[str, list] = {}                  # list key -> its stretches given up, as kept
    given_up: dict[str, int] = {}               # list -> hours given up in this read
    gap = _li_list_gap_min() if keep else 0.0   # a list is due this many minutes after its last read (2026-12-11)
    not_due: dict[str, int] = {}                # list key -> minutes since its last read, when not due
    for s in plan:
        going_on = None
        if catchup:
            hours = base
        elif s["pool"] and s["stage"] == 3 and sweep.covered_until(s["key"]) is None:
            hours = min(base, _LI_POOL_FIRST_HOURS)        # first read of a list for all of Germany
        elif s["pool"]:
            cap = s["cap"] = max(base, _LI_POOL_HOURS, s.get("first_hours", 0))
            if keep:
                hours = _li_list_window(s, s.get("first_hours", base), cap, now, owed, given_up)
                # Not due (2026-12-11): read less than `gap` minutes ago, and
                # nothing owed or given up, now or before.
                last = (sweep.resume_from(s["key"])
                        if gap and not s.get("wide") and not owed.get(s["key"]) and s["key"].split("|", 1)[1] not in given_up else None)
                if last is not None and 0 <= (now - last).total_seconds() < gap * 60:
                    not_due[s["key"]] = int((now - last).total_seconds() // 60)    # whole minutes
            else:
                hours = min(sweep.window_hours(s["key"], base), cap)
        else:
            # Everything since the search was last read to its end, but never
            # more than the age rule lets through (an internship search: a week).
            # Until 24 November 2026 never less than the usual window either, so
            # a search read to its end an hour before asked for two days again.
            usual = _query_hours_old(s["words"])
            hours = min(sweep.window_hours(s["key"], usual), max(usual, _cfg.max_filter_age_hours()))
            if keep:
                going_on = _li_going_on(s)
                if going_on:
                    # Cut short by an earlier read: its newest results first, for
                    # the hours since that reading began, then on from the point.
                    hours = going_on[2] + sweep.SLACK_HOURS
                    s.update(going_on=going_on, part="newest")
        # `unread` orders the searches, not `hours`: an internship search asks
        # for a week in every run and would always stand first.
        unread = sweep.hours_unread(s["key"])
        if keep and not s["pool"]:
            # A keyword search whose last look was closed without counting as
            # read waits behind the others all the same (2026-12-04).
            looked = _li_time(sweep.mark_value(s["key"], "looked"))
            if looked is not None:
                unread = min(unread, max(0.0, round((now - looked).total_seconds() / 3600, 2)))
        s.update(hours=int(hours), unread=unread, offset=0, ids=set(), errors=0, status="",
                 continued=bool(going_on))
    if not_due:
        # Out of this read's plan (2026-12-11): not asked, not recorded, its
        # marks stay as they are, and it owes nothing.
        plan = [s for s in plan if s["key"] not in not_due]
        for key in not_due:
            owed.pop(key, None)
        print("  [LinkedIn] lists not due: " + ", ".join(
            f"{key.split('|', 1)[1]} last read {minutes} min ago" for key, minutes in not_due.items())
            + f" (a list is asked again {gap:g} min after its last read)")
    again = [a for a in (_li_again_plan(s, owed.get(s["key"]) or [], now, s.get("cap") or max(base, _LI_POOL_HOURS))
                         for s in plan if keep and s["pool"]) if a]

    started = _li_clock()
    seen_urls: set[str] = {r["url"] for r in waiting}
    # Which searches found each posting, and whether its row was seen before:
    # the record that tells which searches only repeat others (2026-11-19).
    found_by: dict[str, set] = {}
    row_known: dict[str, bool] = {}
    made_by: dict[str, dict] = {}        # url -> the search whose page made its row (2026-12-04)
    counts: Counter = Counter()
    parts = {"lists": Counter(), "keyword": Counter(), "again": Counter()}  # requests, refused, answered, cards
    texts: Counter = Counter()           # job pages asked like search pages (2026-12-04)
    tally = [0, 0, 0]                    # descriptions fetched, needed, skipped on title
    batch: list[dict] = []
    wide = linkedin_wide_on()            # the lists and first pages of 28 December 2026
    pace, refusals, streak, halt, clean, top = _LI_PACE, 0, 0, "", 0, _LI_PACE
    # What the search requests of this read cost (the pause after each, the
    # waits after refusals; the waits alone), what the job pages cost (their
    # number, the pauses before them and the waits after a refusal), and the
    # pause still to come after the page just read (2026-12-04).
    slept, paged, pending = [0.0, 0.0], [0, 0.0], [0.0]
    silent = [0]                         # refusals since LinkedIn last answered anything
    handover = linkedin_handover_on()    # what the lane still owes LinkedIn at its end (2026-12-11)

    def owe(what: str, wait: int, step: int, gave_up: bool) -> None:
        """The lane ends on a refusal (2026-12-11, see above): its wait no longer
        fits the lane's time, or LinkedIn refused after four waits without an
        answer. What LinkedIn is still owed is kept for the later text fetch,
        and the log says when LinkedIn may be asked again."""
        if not handover:
            return
        from datetime import datetime, timezone
        at = datetime.now(timezone.utc)
        until = at + timedelta(seconds=wait)
        LINKEDIN_REPORT["wait_owed"] = {
            "wait_s": wait, "ladder": step, "gave_up": bool(gave_up),
            # on the lane's clock (time.monotonic outside the tests), for the text fetch
            "until_mono": _li_clock() + wait,
            "at": at.isoformat(timespec="seconds"), "until": until.isoformat(timespec="seconds")}
        if gave_up:
            print(f"  [LinkedIn] {what} after {_LI_GIVE_UP_AFTER} waits without an answer: "
                  "LinkedIn is asked nothing more in this run")
        else:
            print(f"  [LinkedIn] {what}: the {wait}s wait no longer fits the lane's time; "
                  f"LinkedIn is not asked again before {until:%H:%M:%S} UTC")

    def page_text(j: dict, owner: dict, again: bool = True) -> bool:
        """The job page of one new card, asked like a search page (2026-12-04):
        a pause before it, one request, and after a refusal the lane's wait and
        the slower pace; a refused page is asked again only after that wait,
        and the lane stops after four waits without any answer. LinkedIn may
        count job pages and search pages against one allowance, and job pages,
        rarely refused, made a read that finds more new cards send more
        requests a minute (a check of 4 December: twice the requests of a
        read). So a job page waits until the read's requests so far, this one
        included, come no faster than its search requests did on average. Once
        LinkedIn has refused in the read, that is a search request at the
        slowest pace plus the read's waits: the lists-first lane sends more
        search requests in the same time, so its pace grows faster, and while
        its lists are behind it re-reads cards it has seen and asks hardly any
        job pages (simulations of 4 December: with the read's own average
        instead, 17% refused and the lists behind, a read sent up to 209
        requests against its 164). Without refusals all of this is the lane's
        pause, as before. False: the lane stops. With `again` off a refused page
        is left after the lane's wait instead of asked again (2026-12-25)."""
        nonlocal pace, streak, halt, clean, top
        while True:
            searches = max(1, counts["requests"])
            if slept[1] or texts["refused"]:     # LinkedIn has refused in this read
                per_request = _LI_PACE_MAX + slept[1] / searches
            else:
                per_request = (slept[0] + pending[0]) / searches
            spent = slept[0] + pending[0] + paged[1]
            pause = max(pace, (counts["requests"] + paged[0] + 1) * per_request - spent)
            elapsed = _li_clock() - started
            # past the lane's time nothing more is asked; a longer pause than
            # the lane's own is not begun when it would end past that time
            if elapsed > _LI_SECONDS or (pause > pace and elapsed + pause > _LI_SECONDS):
                counts["texts_left"] += 1
                halt = halt or "time"
                return False
            answer: list = []
            fetched, needed = tally[0], tally[1]
            if _li_title_skips(j.get("title") or ""):
                tally[2] += 1                       # main drops it on its title: no request (2026-12-11)
                counts["title_gate"] += 1
                return True
            _enrich_jobspy_descriptions([j], quiet=True, stats=tally, linkedin_workers=1,
                                        linkedin_pause=pause, once=answer)
            if tally[1] == needed:
                return True                         # no request: skipped on its title, or it had a text
            paged[0] += 1
            paged[1] += pause
            owner["texts"] = owner.get("texts", 0) + 1
            texts["asked"] += 1
            if answer and answer[0] in _LI_REFUSED:
                texts["refused"] += 1
                # the wait of the search pages: an answered job page does not
                # shorten the next one (only an answered search page does)
                wait = _LI_WAITS[min(streak, len(_LI_WAITS) - 1)]
                if silent[0] >= _LI_GIVE_UP_AFTER or _li_clock() - started + wait > _LI_SECONDS:
                    owe("job page refused", wait, streak + 1, silent[0] >= _LI_GIVE_UP_AFTER)
                    halt = "refused"
                    return False
                streak += 1
                silent[0] += 1
                print(f"  [LinkedIn] job page refused: waiting {wait}s, then going on more slowly")
                time.sleep(wait)
                texts["waited_s"] += wait
                paged[1] += wait
                pace = min(pace * _LI_SLOWER, _LI_PACE_MAX)
                top = max(top, pace)
                clean = 0
                if not again:
                    return True
                continue
            silent[0] = 0
            if tally[0] == fetched:
                texts["failed"] += 1                # no text: left for the email run's own fetch
            return True

    def publish() -> bool:
        """Descriptions for the cards found since the last call, then hand them over.
        They are fetched one at a time with the lane's own pause: LinkedIn
        refuses bursts, and two fetches at once between the search pages were
        bursts. False: the lane must stop (a job page was refused too often)."""
        if not batch:
            return True
        unseen = [j for j in batch if j["id"] not in KNOWN_JOB_IDS]
        counts["known"] += len(batch) - len(unseen)
        # Once the lane has ended on a refusal it owes LinkedIn that wait
        # (2026-12-11): the cards still without a text are handed over without
        # one, and the later text fetch asks their pages after the wait.
        owing = handover and halt == "refused"
        going = not owing
        for j in _by_text_rank(unseen):              # the wanted titles first (2026-12-25)
            if wide and elsewhere(j):
                continue
            if on:
                if going and turns and _li_no_page_here(j):
                    counts["texts_left"] += 1        # neither tech work nor a student form (2026-12-28)
                elif going:
                    going = page_text(j, made_by.get(j["url"], {}))
                else:
                    counts["texts_left"] += 1
                continue
            # The lane's time counts the texts too: past it they are left for
            # the email run's own fetch (main._fill_missing_bodies), which asks
            # only for the postings that passed the checks before it.
            if owing or _li_clock() - started > _LI_SECONDS:
                counts["texts_left"] += 1
                continue
            _enrich_jobspy_descriptions([j], quiet=True, stats=tally,
                                        linkedin_workers=1, linkedin_pause=pace)
        if not wide:
            results.extend(batch)
        batch.clear()
        return going

    def elsewhere(j: dict) -> bool:
        """The text of another copy of this ad (2026-12-28, text_lookup.py): no request to
        LinkedIn. Not for a title that gets no text here at all."""
        import text_lookup
        from filters import title_is_worth_fetching
        title = j.get("title") or ""
        if (_li_clock() - started > _LI_SECONDS or _li_no_page_here(j) or _li_title_skips(title)
                or not title_is_worth_fetching(title) or not text_lookup.fill(j)):
            return False
        counts["texts_elsewhere"] += 1
        return True

    def waiting_texts() -> bool:
        """The pages of wanted ads that wait for their text, before the first search
        (2026-12-25, see WAITING_TEXTS). LinkedIn's first refusal ends them: it is waited
        out and the searches go on, so refused job pages never take a read's searches.
        A page asked here is not asked again in this read when a search lists its ad.
        False: the lane must stop."""
        most = _li_waiting_texts_max() if on else 0
        offered = [r for r in WAITING_TEXTS if r.get("id") not in KNOWN_JOB_IDS and r.get("url")
                   and r["url"] not in made_by]              # not one this read has just found
        if not most or not offered:
            return True
        # A posting of the reads in between is in this run's rows already: its row gets the text.
        here = {r["id"]: r for r in waiting}
        report = {"offered": len(offered), "asked": 0, "got": 0, "failed": []}
        LINKEDIN_REPORT["waiting_texts"] = report
        going = True
        if wide:
            # A copy elsewhere first: it costs LinkedIn nothing.
            found = set()
            for r in offered[:_LI_WAITING_LOOKUPS]:
                held = here.get(r["id"])
                j = held if held is not None else dict(r)
                if len(j.get("description") or "") < 400 and elsewhere(j):
                    found.add(r["id"])
                    seen_urls.add(j["url"])
                    if held is None:
                        results.append(j)
            report["elsewhere"] = len(found)
            offered = [r for r in offered if r["id"] not in found]
        if halt:                             # LinkedIn has ended this read: no page is asked
            return False
        for r in offered[:most]:
            held = here.get(r["id"])
            if held is not None and len(held.get("description") or "") >= 400:
                continue
            j = held if held is not None else dict(r)
            asked, missed, refused = texts["asked"], texts["failed"], texts["refused"]
            going = page_text(j, {}, again=False)
            if texts["asked"] > asked:
                report["asked"] += 1
                seen_urls.add(j["url"])
            if texts["refused"] > refused:
                break
            if texts["failed"] > missed:
                report["failed"].append(j["id"])
            elif going and texts["asked"] > asked:
                j.pop("_stub", None)
                report["got"] += 1
                if held is None:
                    results.append(j)
            if not going:
                break
        if report["asked"] and going:
            time.sleep(pace)                         # before the first search, as between two pages
            slept[0] += pace
        print(f"  [LinkedIn] {report['offered']} wanted ads of earlier runs wait for their text: "
              f"{report['asked']} pages asked first, {report['got']} texts"
              + (f"; {report['elsewhere']} more from another copy" if report.get("elsewhere") else ""))
        return going

    # With the lists of 28 December the texts come after them: first the new ads', then
    # those of the wanted ads that wait. Before, the waiting ones came first of all.
    lists_first = wide
    unread_pages = 0                     # result pages that were no result page, or held no readable card

    def room() -> bool:
        return _li_clock() - started <= min(_LI_WIDE_SECONDS, _LI_SECONDS / 2)
    for s in _li_order(plan, on, again, room) if wide or waiting_texts() else ():
        if _li_clock() - started > _LI_SECONDS:
            halt = "time"
            break
        if lists_first and not s.get("wide"):
            lists_first = False
            if not publish() or not waiting_texts():
                break
            if _li_clock() - started > _LI_SECONDS:
                halt = "time"
                break
        first = wide and not s["offset"] and unread_pages < _LI_PAGE_UNREAD
        outcome, body = _li_ask(s, first)
        counts["requests"] += 1
        part = parts["again" if s.get("again") else "lists" if s["pool"] else "keyword"]
        part["requests"] += 1
        n_cards, cards = 0, []
        if outcome == "ok" and first:
            total, n_cards, cards = _li_first_page(body)
        elif outcome == "ok":
            n_cards, cards = _li_cards(body)
        if (outcome == "ok" and not n_cards and len(body.strip()) > _LI_EMPTY_PAGE_CHARS
                and not (first and _li_found_nothing(body))):
            outcome = "refused"          # a page of something else: a wall, not an empty result
            unread_pages += first
        elif outcome == "ok" and n_cards and not cards:
            unread_pages += first
            # Cards, and not one of them readable: LinkedIn's page has changed.
            # That is not the end of a search, and nothing was read.
            outcome = "error"
            counts["unreadable"] += 1
        if first and unread_pages == _LI_PAGE_UNREAD and outcome != "ok":
            print("  [LinkedIn] the result page cannot be read: going on with the address that gives 10 ads an answer")
        if outcome == "refused":
            wait = _LI_WAITS[min(streak, len(_LI_WAITS) - 1)]
            refusals += 1
            part["refused"] += 1
            if streak >= _LI_GIVE_UP_AFTER or _li_clock() - started + wait > _LI_SECONDS:
                owe(f"refused at request {counts['requests']} ('{s['words']}')", wait, streak + 1,
                    streak >= _LI_GIVE_UP_AFTER)
                halt = "refused"         # LinkedIn lets nothing through in this run
                break
            streak += 1
            print(f"  [LinkedIn] refused at request {counts['requests']} ('{s['words']}'): "
                  f"waiting {wait}s, then going on more slowly")
            time.sleep(wait)
            counts["waited"] += wait
            slept[0] += wait
            slept[1] += wait
            silent[0] += 1
            pace = min(pace * _LI_SLOWER, _LI_PACE_MAX)
            top = max(top, pace)
            clean = 0
            continue
        if outcome == "error":
            counts["errors"] += 1
            s["errors"] += 1
            if s["errors"] >= 2:
                s["status"] = "error"
            if counts["errors"] >= 10 and not counts["answered"]:
                halt = "error"           # nothing answers at all: no point in asking 100 more
                break
            time.sleep(pace)
            slept[0] += pace
            continue

        counts["answered"] += 1
        part["answered"] += 1
        streak = 0
        silent[0] = 0
        clean += 1
        if pace > _LI_PACE and clean >= _LI_EASE_AFTER:
            pace = max(_LI_PACE, pace / _LI_SLOWER)      # LinkedIn answers again: one step faster
            clean = 0
            counts["eased"] += 1
        counts["cards"] += n_cards
        part["cards"] += n_cards
        counts["cards_unread"] += n_cards - len(cards)
        s["pages"] = s.get("pages", 0) + 1
        if first:
            s["total"] = total           # LinkedIn's own count; None when the page has none
        fresh = 0                        # new ads of the kind this list is for
        for c in cards:
            found_by.setdefault(c["url"], set()).add(s["key"])
        new = [c for c in cards if c["url"] not in s["ids"]]
        s["ids"].update(c["url"] for c in cards)
        s["offset"] += n_cards
        if s["location"] == _LI_NRW:
            counts["nrw_cards"] += len(cards)
            counts["nrw_in_state"] += sum(
                1 for c in cards if re.search(r"rhine-westphalia|nordrhein-westfalen", c["location"], re.I))
        for c in new:
            if c["url"] in seen_urls:
                continue
            if s["pool"] and not _li_tech_title(c["title"]):
                counts["pool_other"] += 1
                continue
            seen_urls.add(c["url"])
            # source "linkedin" as before: the dead-source alarm and the
            # parity check track LinkedIn as a whole.
            row = job(title=c["title"], company=c["company"], location=c["location"],
                      url=c["url"], source="linkedin", description="", posted_at=c["posted_at"])
            if s["pool"]:
                # From a list that is read to its end: when it was read as
                # planned before, a card not seen yet is new on it.
                row["_board"] = s["key"]
            row_known[c["url"]] = row["id"] in KNOWN_JOB_IDS
            made_by[c["url"]] = s
            batch.append(row)
            if wide:
                results.append(row)      # handed over at once; its text follows in place
            if s.get("kind") is not None and not row_known[c["url"]] and _li_rank(c["title"]) <= s["kind"]:
                fresh += 1
        if s.get("kind") is not None and not first and not (s.get("again") and s["pages"] == 1):
            # Not the first page of hours read again: it repeats the last page read of them.
            s["dry"] = 0 if fresh else s.get("dry", 0) + 1
        if s.get("total") is not None:
            at_end = s["offset"] >= s["total"]
        else:
            at_end = n_cards < (_LI_FIRST_PAGE if first else _LI_PAGE_SIZE)
        if not new or at_end or (not first and n_cards < _LI_PAGE_SIZE):
            s["status"] = "end"
        elif s.get("kind") is not None and s.get("dry", 0) >= _LI_WIDE_DRY:
            s["status"] = "dry"          # the rest ranks below: nothing new of its kind in two pages
        elif s["depth"] and s["offset"] >= s["depth"]:
            s["status"] = "depth"
        elif s["pool"] and s["stage"] == 1 and s["offset"] >= _LI_LIST_LIMIT and not s.get("again"):
            s["status"] = "long"         # a list for NRW; one for all of Germany runs to the 1,000
        elif s["offset"] >= _LI_RESULT_LIMIT:
            s["status"] = "limit"
        if s.get("part") == "newest" and s["status"] == "end":
            # Its newest results are read, and they held s["offset"] postings: at
            # most that many can rank above an older result since the reading
            # began, so the rest is read that much deeper (2026-12-04).
            start, old_hours, _ = s["going_on"]
            s.update(part="old", newest=s["offset"], offset=start, hours=old_hours, ids=set(), status="",
                     depth=(s["depth"] or _LI_RESULT_LIMIT) + s["offset"])
        pending[0] = pace
        if len(batch) >= _LI_PUBLISH_EVERY and not lists_first and not publish():
            break
        pending[0] = 0.0
        time.sleep(pace)
        slept[0] += pace
    publish()
    if lists_first:                      # the read ended with its lists, or in them
        waiting_texts()

    for s in plan:
        if s.get("part") == "newest" and s["status"] in _LI_DONE:
            # Gone on with, its newest results reached the depth: more postings
            # than that may have come in above the point, so the rest could not be
            # joined on and the search is not read as far as planned (2026-12-04).
            s["status"] = "newest"
    cut = [s for s in plan if s["status"] not in _LI_DONE]
    for s in cut:
        s["status"] = s["status"] or halt or "not reached"
    for a in again:
        a["status"] = a["status"] or halt or "not reached"

    def complete(s: dict) -> bool:
        # A keyword search that went on counts only with its rest read after its
        # newest results, in this read (2026-12-04).
        return s["status"] in _LI_DONE and (not s.get("continued") or s.get("part") == "old")

    per_search = _li_search_yield(plan + again, found_by, row_known)
    # Everything found has been handed over above. If the run took the lane's
    # result as it stood before that (a snapshot), what was read to the end
    # afterwards reached nobody and must not count as read.
    recorded = "scrape_linkedin" not in _ABANDONED
    said: dict[str, list] = {}           # list -> its stretches as this email says them
    only_here: dict[str, list] = {}
    for s in plan:
        name = s["key"].split("|", 1)[1]
        done = s["status"] in _LI_DONE
        if not keep:
            if recorded:
                sweep.record(s["key"], done, s["hours"], s["status"], read=s["offset"])
            continue
        if s["pool"]:
            entries = [dict(e) for e in owed.get(s["key"], [])]
            progress = sweep.mark_value(s["key"], "again")
            if recorded:
                a = next((x for x in again if x["list"] is s), None)
                if a is not None and a["status"] in ("end", "limit", "dry"):
                    for e in entries:
                        if e["state"] == "open":
                            e["state"] = "read"
                elif a is not None and a.get("pages"):
                    progress = {"since": a["since"].isoformat(timespec="seconds"), "read": a["offset"]}
                if not done and s["offset"] >= _LI_LIST_RESTART_CARDS:
                    # Read in part: the next read asks only for the hours since
                    # this one (sweep "from"), and the rest is kept to be read again.
                    entries.append({"since": (now - timedelta(hours=s["hours"])).isoformat(timespec="seconds"),
                                    "until": stamp, "read": s["offset"], "at": stamp, "state": "open",
                                    "said": ""})
                    given_up[name] = given_up.get(name, 0) + s["hours"]
                    progress = None              # a new stretch: the next reading again starts at its point
            if not any(e["state"] == "open" for e in entries):
                progress = None
            if entries:
                said[name] = [dict(e) for e in entries]
            if not recorded:
                continue
            if with_inbox:
                # An email run says them now (linkedin_lane_warnings); what it
                # says was read again or lost leaves the mark once it is saved.
                for e in entries:
                    e["said"] = e["state"]
                entries = [e for e in entries if e["state"] == "open"]
            sweep.record(s["key"], done, s["hours"], s["status"], read=s["offset"],
                         restart=s["offset"] >= _LI_LIST_RESTART_CARDS, owed=entries, again=progress)
            continue
        turns = _li_turns(sweep.mark_value(s["key"], "turns"))
        if s.get("pages") and recorded:
            turns = (turns + [[stamp, per_search[name][0], per_search[name][3]]])[-_LI_TURNS_KEPT:]
        if turns:
            only_here[name] = [len(turns), sum(t[1] for t in turns), sum(t[2] for t in turns)]
        if not recorded:
            continue
        extra = {"continued": s["continued"]}
        if s["continued"]:
            if s.get("pages"):
                extra["looked"] = True           # gone on with once: finished or closed now
        elif done:
            extra["looked"] = True
        elif s.get("pages"):
            # How far it got, for the next read to go on (sweep "pass").
            extra.update(pass_read=s["offset"], pass_hours=s["hours"])
        if s.get("pages"):
            extra["turns"] = turns
        sweep.record(s["key"], complete(s), s["hours"], s["status"], read=s["offset"], **extra)
    reasons = Counter(s["status"] for s in cut)
    # Keyword searches not read as far as planned in the time the freshness
    # rule lets an ad live: what they alone would find in it can be missed.
    limit = _cfg.max_filter_age_hours()
    unread_h: dict[str, int] = {}
    for s in plan:
        if keep and not s["pool"] and not complete(s):
            covered = sweep.covered_until(s["key"])
            hours = (now - covered).total_seconds() / 3600 if covered is not None else s["hours"]
            if hours > limit:
                unread_h[s["key"].split("|", 1)[1]] = round(hours)
    # Requests, answers and cards per part, and how many searches of each got
    # a turn and were read as far as planned: whether the order works.
    by_part = {}
    for name, members in (("lists", [s for s in plan if s["pool"]]), ("again", again),
                          ("keyword", [s for s in plan if not s["pool"]])):
        by_part[name] = {"searches": len(members), "turns": sum(1 for s in members if s.get("pages")),
                         "done": sum(1 for s in members if complete(s)),
                         **{k: parts[name][k] for k in ("requests", "refused", "answered", "cards")},
                         "texts": sum(s.get("texts", 0) for s in members)}
    # keyword searches that went on where an earlier read had stopped
    by_part["keyword"]["continued"] = sum(1 for s in plan if s.get("continued") and s.get("pages"))
    LINKEDIN_REPORT.update({
        "searches": len(plan), "done": len(plan) - len(cut), "cut_short": len(cut), "halt": halt,
        "per_search": per_search,
        "reasons": dict(reasons),
        "requests": counts["requests"], "refusals": refusals, "waited_s": counts["waited"],
        "cards": counts["cards"], "kept": len(results) - len(waiting), "known": counts["known"],
        "pool_cards_left_out": counts["pool_other"], "described": tally[0],
        "unreadable_pages": counts["unreadable"], "cards_unread": counts["cards_unread"],
        "seconds": round(_li_clock() - started), "recorded": recorded,
        "pace_top": round(top, 1), "pace_end": round(pace, 1), "eased": counts["eased"],
        "waiting": len(waiting), "inbox_unreadable": inbox_unreadable,
        "texts_left": counts["texts_left"],
        "pools": {s["key"].split("|", 1)[1]: {"read": s["offset"], "hours": s["hours"], "status": s["status"],
                                              **({"total": s["total"]} if s.get("total") is not None else {})}
                  for s in plan if s["pool"]},
        "texts_elsewhere": counts["texts_elsewhere"], "result_page_unread": unread_pages >= _LI_PAGE_UNREAD,
        "switch": "on" if on else "off", "parts": by_part, "lists_given_up_h": given_up,
        "texts": {k: texts[k] for k in ("asked", "refused", "failed", "waited_s")} if on else {},
        "owed": said, "only_here": only_here, "unread_h": unread_h,
    })
    if handover and "wait_owed" not in LINKEDIN_REPORT:
        # Nothing owed (2026-12-11): the refusals in a row the lane ended on, each
        # waited out (0 after an answer), so that the text fetch's next refusal
        # is the lane's next step.
        LINKEDIN_REPORT["ladder_end"] = streak
    if gap:
        # The lists left out of this read, not due yet (2026-12-11).
        LINKEDIN_REPORT.update(lists_skipped=len(not_due), lists_not_due_min={
            key.split("|", 1)[1]: minutes for key, minutes in not_due.items()})
    if on and linkedin_text_gate_on():
        LINKEDIN_REPORT["title_gate"] = counts["title_gate"]     # job pages main's title checks spared (2026-12-11)

    why = ", ".join(f"{_LI_WHY.get(reason, reason)}: {n}" for reason, n in reasons.most_common())
    print(f"  [LinkedIn] {len(plan)} searches: {len(plan) - len(cut)} read as far as planned"
          + (f", {len(cut)} cut short ({why})" if cut else "")
          + f"; {counts['requests']} requests in {LINKEDIN_REPORT['seconds']}s, {refusals} refused"
          + (f" (waited {counts['waited']}s; pause up to {top:.1f}s, {pace:.1f}s at the end,"
             f" {counts['eased']} steps back down)" if refusals else ""))
    if on:
        lp, kp, ap = by_part["lists"], by_part["keyword"], by_part["again"]
        print(f"  [LinkedIn] by part: the full lists' new hours {lp['answered']} answered requests "
              f"({lp['refused']} refused), {lp['cards']} cards, {lp['texts']} job pages"
              + (f"; hours the lists gave up, read again: {ap['answered']} answered ({ap['refused']} refused), "
                 f"{ap['texts']} job pages, {ap['done']} of {ap['searches']} lists to the end"
                 if ap["searches"] else "")
              + f"; keyword searches {kp['answered']} answered ({kp['refused']} refused), {kp['cards']} cards, "
              f"{kp['texts']} job pages, {kp['turns']} of {kp['searches']} got a turn, "
              f"{kp['done']} read as far as planned"
              + (f", {kp['continued']} went on where an earlier read stopped" if kp["continued"] else ""))
        print(f"  [LinkedIn] job pages asked like search pages: {texts['asked']}, {texts['refused']} refused"
              + (f" (waited {texts['waited_s']}s)" if texts["refused"] else "")
              + (f", {texts['failed']} without a text" if texts["failed"] else ""))
        if given_up:
            print("  [LinkedIn] full lists gave up hours in this read, kept to be read again: " + "; ".join(
                f"{name} {hours} h" for name, hours in given_up.items()))
    if LINKEDIN_REPORT["pools"] or not not_due:          # none read: the "not due" line says why
        print("  [LinkedIn] full lists: " + "; ".join(
            f"{name} {p['read']}" + (f" of {p['total']}" if "total" in p else "") + f" in {p['hours']}h ({p['status']})"
            for name, p in LINKEDIN_REPORT["pools"].items()))
    if wide:
        import text_lookup
        if text_lookup.line():
            print(text_lookup.line())
    print(f"  [LinkedIn] {counts['cards']} cards read, {len(results) - len(waiting)} postings kept "
          f"({counts['pool_other']} from the full lists left out, no tech work in the title), "
          f"{counts['known']} already seen; descriptions: {tally[0]}/{tally[1]} fetched, "
          f"{tally[2]} skipped on title"
          + (f", {counts['texts_left']} left for later (the time was up)" if counts["texts_left"] else ""))
    if with_inbox:
        print(f"  [LinkedIn] {len(waiting)} postings from the LinkedIn reads in between, not seen yet")
    if per_search:
        alone = sum(1 for v in per_search.values() if v[2] == 0)
        print(f"  [LinkedIn] of {len(per_search)} searches read, {alone} found nothing no other search found"
              f" (the numbers per search are in the run statistics)")
    if counts["nrw_cards"] >= 20 and counts["nrw_in_state"] * 10 < counts["nrw_cards"] * 3:
        print(f"  [LinkedIn] note: only {counts['nrw_in_state']} of {counts['nrw_cards']} cards of the "
              f"NRW lists name the state: the location may not be honoured")
    if counts["unreadable"] or counts["cards_unread"]:
        print(f"  [LinkedIn] {counts['unreadable']} answers held cards of which none could be read, "
              f"{counts['cards_unread']} single cards could not be read: has the page changed?")
    if not recorded:
        print("  [LinkedIn] the run took this lane's result before it had finished: "
              "nothing is recorded as read to the end")
    return list(results)


def _li_owed_sentences(owed: dict) -> list[str]:
    """What the email says about the hours the lists gave up (2026-12-04): every
    stretch whose state no email has said yet."""
    def item(name, e, read=False):
        words = name.split("|", 1)[1].capitalize()
        try:
            span = f"{_li_hours(e)} hours ({_li_span_text(e['since'], e['until'])}"
        except Exception:               # never lose the sentence over the clock text
            span = f"the hours from {e.get('since')} to {e.get('until')} ("
        return (f"'{words}' {span}" + (f"; {e['read']} postings of them read" if read and e.get("read") else "")
                + ")")

    groups = {state: [] for state in _LI_OWED_STATES}
    for name, entries in (owed or {}).items():
        for e in entries:
            if name.startswith("all|") and e.get("state") != "lost" and (e.get("read") or 0) >= _LI_FIRST_PAGE:
                continue                 # its most likely ads were read, the rest comes in the next read
            if e.get("state") in groups and e.get("state") != e.get("said"):
                groups[e["state"]].append((name, e))
    out = []
    if groups["open"]:
        out.append("LinkedIn: full lists that could not read all their hours: "
                   + ", ".join(item(n, e, read=True) for n, e in groups["open"])
                   + ". These hours are asked for again while they are fresh.")
    if groups["read"]:
        out.append("LinkedIn: full lists that read again hours they had missed: "
                   + ", ".join(item(n, e) for n, e in groups["read"]) + ".")
    if groups["lost"]:
        out.append("LinkedIn: full lists that lost hours: " + ", ".join(item(n, e) for n, e in groups["lost"])
                   + ". They went past the freshness rule before they could be read again, so an ad in "
                   "them is missed unless a keyword search found it.")
    return out


def _li_keyword_turns(r: dict) -> str:
    """'the full lists' new hours 19 of 38 answered requests, ...' (after "This
    run gave"), or '' with the switch off."""
    parts = r.get("parts") or {}
    kp = parts.get("keyword")
    if r.get("switch") != "on" or not kp:
        return ""
    answered = sum(p.get("answered", 0) for p in parts.values())
    lp, ap = parts.get("lists") or {}, parts.get("again") or {}
    going_on = kp.get("continued") or 0
    return (f"the full lists' new hours {lp.get('answered', 0)} of {answered} answered requests, the keyword "
            f"searches {kp['answered']}: {kp['turns']} of {kp['searches']} got a turn"
            + (f" ({going_on} where an earlier read had stopped)" if going_on else "")
            + f", {kp['done']} were read as far as planned"
            + (f"; the hours the lists gave up {ap.get('answered', 0)}" if ap.get("searches") else ""))


def linkedin_lane_note() -> str:
    """One sentence for the digest: how much of LinkedIn this run read."""
    r = LINKEDIN_REPORT
    if not r:
        return ""
    text = f"LinkedIn: {r['done']} of {r['searches']} searches were read as far as planned"
    lists = [p for name, p in (r.get("pools") or {}).items() if name.startswith("all|")]
    if lists:
        # LinkedIn's own count against what was read (2026-12-28).
        read, others = sum(1 for p in lists if p["status"] in _LI_DONE), r["searches"] - len(lists)
        text = (f"LinkedIn: {sum(p['read'] for p in lists):,} of "
                f"{sum(max(p.get('total') or 0, p['read']) for p in lists):,} matching ads read, the most likely ones "
                f"first. {read} of {len(lists)} lists and {r['done'] - read} of {others} other searches were finished")
        if r["cut_short"]:
            reasons = r.get("reasons") or {r.get("halt") or "": r["cut_short"]}
            text += f" ({_LI_WHY.get(max(reasons, key=reasons.get), 'the reading stopped early')}); the rest follows"
        if r.get("waiting"):
            text += f". {r['waiting']} ads came from the LinkedIn reads in between"
        return text + "."
    if r["cut_short"]:
        reasons = r.get("reasons") or {r.get("halt") or "": r["cut_short"]}
        main_reason = max(reasons, key=reasons.get)
        why = _LI_WHY.get(main_reason, "the lane stopped early")
        text += f"; {r['cut_short']} were cut short ({why}) and are asked first in the next run"
        turns = _li_keyword_turns(r)
        if turns:
            text += "; this run gave " + turns
    if r.get("waiting"):
        text += f"; {r['waiting']} postings came from the LinkedIn reads in between"
    return text + "."


def linkedin_lane_warnings(hours: int = 48) -> list[str]:
    """A warning once a search has gone unread for longer than the freshness
    rule allows: from then on, what it finds late is dropped as too old.
    With the lane of 4 December 2026: every hour a full list gave up, read
    again or lost that no email has said yet, and the keyword searches not
    read as far as planned within the freshness rule's hours, which clears
    once every keyword search is read in that time."""
    import sweep
    out = []
    unreadable = LINKEDIN_REPORT.get("unreadable_pages", 0)
    if unreadable >= 3:
        # Said the same day: a changed page reads as "no jobs", and the
        # dead-source alarm needs three empty runs to notice.
        out.append(f"LinkedIn: {unreadable} answers held job cards that could not be read. "
                   f"The page layout has probably changed; the LinkedIn lane needs a look.")
    if LINKEDIN_REPORT.get("result_page_unread"):
        out.append("LinkedIn: its result page could not be read, so this run went on with 10 ads an answer instead "
                   "of 60. If this comes back, the page has changed and the reader needs a look.")
    if LINKEDIN_REPORT.get("inbox_unreadable"):
        out.append("LinkedIn: the postings found by the LinkedIn reads between the email runs could not "
                   "be read in this run. They stay kept for three days and follow in the next run.")
    full = [(name, p) for name, p in (LINKEDIN_REPORT.get("pools") or {}).items()
            if name.startswith("de|") and p.get("status") == "limit"]
    for name, p in full:
        out.append(f"LinkedIn: the list for all of Germany '{name.split('|', 1)[1]}' reached LinkedIn's "
                   f"limit of {_LI_RESULT_LIMIT} postings for {p.get('hours')} hours; the postings past it "
                   f"were not read.")
    late = sweep.overdue(hours, "linkedin|")
    if LINKEDIN_REPORT.get("switch") != "on":
        if late:
            lists = sum(1 for key, _ in late if not key.startswith("linkedin|q|"))
            out.append(f"LinkedIn: {len(late)} searches ({lists} of them full lists) have not been read as "
                       f"far as planned for more than {hours} hours (longest: {late[0][1]:.0f} h). "
                       f"What they find later can be too old for the freshness rule.")
        return out
    out += _li_owed_sentences(LINKEDIN_REPORT.get("owed"))
    # The lists are said above, hour by hour: their new hours are read first.
    late = [key for key, _ in late if not key.startswith(_LI_LIST_KEYS)]
    if late:
        rows = sweep.outcomes("linkedin|")
        keyword = [k for k in rows if not k.startswith(_LI_LIST_KEYS)]
        day = sum(1 for k in keyword if rows[k]["complete"] or 0 < sweep.hours_unread(k) <= 24)
        out.append(f"LinkedIn: {len(late)} of {len(keyword)} keyword searches were not read as far as planned "
                   f"in the last {hours} hours, so ads that only they would find can be missed; "
                   f"{day} {'was' if day == 1 else 'were'} read in the last day. What each search found "
                   f"that no other search found is in the run statistics (linkedin_lane, only_here).")
    return out


# -- Stellenwerk - the university job boards of Bonn, Köln and Düsseldorf -----
# The single best-matched source in the pipeline: stellenwerk.de/bonn-rhein-sieg
# is the joint board of the University of Bonn and Hochschule Bonn-Rhein-Sieg,
# i.e. a board run by a university for its own students. Werkstudent
# and HiWi roles posted here are aimed at exactly the target situation and many never
# reach LinkedIn or Indeed.
#
# Access is sitemap + JSON-LD on the detail page. NOTE: the site also exposes a
# convenient /jobs-feed JSON endpoint, and robots.txt explicitly disallows it,
# so this deliberately does NOT use it. The sitemap path is permitted and
# carries the same postings.
_STELLENWERK_SITEMAP = "https://www.stellenwerk.de/sitemap.xml"
# Germany-wide since 2026-09-07: every city board. Measured that day on the
# sitemap, slug-matched student tech postings: Hamburg 21, Stuttgart 13,
# Düsseldorf 9, Köln 8, Erlangen-Nürnberg 8, Berlin 6 - and Bonn's own board
# 1. The belt boards stay listed as the documented origin; the URL pattern
# accepts any board, and the location filter runs downstream.
_STELLENWERK_CITIES = ("bonn-rhein-sieg", "koeln", "duesseldorf")
# /{city}/{slug}-{YYMMDD}-{id} - the trailing id is the dedup key, because
# roughly a quarter of postings are cross-listed under several cities.
_STELLENWERK_URL_RE = re.compile(
    r"stellenwerk\.de/(?:[a-z0-9\-]+)/[^/]+-(\d{6})-(\d+)$"
)
_STELLENWERK_CAP = 150


def _stellenwerk_page(url: str) -> list[dict]:
    try:
        r = _guarded_get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return []
        # The response carries no charset, so requests falls back to
        # ISO-8859-1 and every umlaut arrives as mojibake ("KÃ¶ln"). Company
        # names and locations are full of them, and a mangled company name
        # breaks the cross-source dedup key.
        d = _parse_jsonld_jobposting(r.content.decode("utf-8", "replace"))
        if not d:
            return []
        title = (d.get("title") or "").strip()
        if not title:
            return []
        desc = BeautifulSoup(d.get("description") or "", "html.parser").get_text(separator="\n")
        org = d.get("hiringOrganization") or {}
        return [job(
            title=title,
            company=(org.get("name") if isinstance(org, dict) else str(org)) or "Stellenwerk",
            location=_jsonld_location(d),
            url=url,
            source="Stellenwerk",
            description=desc,
            posted_at=str(d.get("datePosted") or ""),
        )]
    except Exception:
        return []


def scrape_stellenwerk() -> list[dict]:
    try:
        r = _guarded_get(_STELLENWERK_SITEMAP, headers=HEADERS, timeout=30)
        if r.status_code != 200:
            print(f"  [Stellenwerk] sitemap HTTP {r.status_code}")
            return []
        urls = re.findall(r"<loc>(.*?)</loc>", r.text)

        seen_ids: set[str] = set()
        picked: list[str] = []
        for u in urls:
            m = _STELLENWERK_URL_RE.search(u)
            if not m:
                continue
            job_id = m.group(2)
            if job_id in seen_ids:
                continue
            slug = u.rsplit("/", 1)[-1]
            # The board is mostly retail, tutoring and events; the slug carries
            # enough signal to skip those without spending a request.
            if (not (_STELLENWERK_STUDENT.search(slug) and _STELLENWERK_VOCAB.search(slug))
                    and not _wanted_title(_slug_words(u))):
                continue
            seen_ids.add(job_id)
            picked.append(u)

        picked = _pages_to_read("Stellenwerk", picked, _STELLENWERK_CAP)
        results = _read_pages("Stellenwerk", picked, _stellenwerk_page)
        print(f"  [Stellenwerk] {len(results)} jobs from {len(picked)} slug-matched pages")
        return results
    except Exception as e:
        print(f"  [Stellenwerk] failed: {e}")
        return []


_STELLENWERK_STUDENT = re.compile(
    r"werkstud|studentische|studierende|hilfskraft|hiwi|working-student|student"
    r"|praktik|internship|praxissemester",
    re.IGNORECASE,
)
_STELLENWERK_VOCAB = re.compile(
    r"data|analyt|analys|informatik|software|entwickl|python|\bki\b|machine"
    r"|intelligen|statistic|statistik|\bit\b|digital|cloud|\bdev|web|technical",
    re.IGNORECASE,
)


# -- Fraunhofer + DLR (SAP SuccessFactors RMK) --------------------------------
# Two of the strongest AI/ML research employers inside the commute belt run the
# SAME job platform, so one scraper serves both:
#   * Fraunhofer IAIS / FKIE - Sankt Augustin and Wachtberg, both ~20-30 min
#     from Bonn, and among the largest AI research institutes in Germany
#   * DLR - Köln-Porz and Bonn
# Their studentische-Hilfskraft roles ("Agentic AI", "Robotics and Autonomous
# Systems") are precisely on target and are not reliably syndicated elsewhere.
#
# The city AND postal code sit in the URL path, so regional filtering costs no
# extra requests. There is NO JSON-LD on these pages (checked), and the CSS
# classes are unreliable - .jobTitle resolves to the "Jetzt bewerben" button -
# so the og:title and meta-description tags are the trustworthy fields.
_RMK_SITES = (
    ("https://jobs.fraunhofer.de", "Fraunhofer"),
    ("https://jobs.dlr.de", "DLR"),
)
_RMK_REGION = re.compile(
    r"/job/(Sankt-Augustin|Bonn|K%C3%B6ln|Koeln|Wachtberg|Siegburg|Troisdorf"
    r"|Br%C3%BChl|Euskirchen|Leverkusen|Remagen|Koblenz|D%C3%BCsseldorf)",
    re.IGNORECASE,
)
# The words a student role's address carries. The title of such a role holds
# the same word, and the title rules read it.
_RMK_STUDENT_WORDS = (r"Studentische|Student-assistant|Student-Assistant|Werkstudent|Hilfskr"
                      r"|Praktik|Internship|Praxissemester")
# DLR titles its student roles "Studentin (w/m/d) ..." and "Student (f/m/x) ..."
# (2026-11-17: the words above picked 41 of its job addresses). No title rule
# reads these as student work, so a row picked by them alone says so itself
# (_rmk_picked_by_spelling).
_RMK_STUDENT_SPELLED = r"Studentin\b|Student(?:in)?-%28|Studierende"
_RMK_STUDENT = re.compile(_RMK_STUDENT_WORDS + r"|" + _RMK_STUDENT_SPELLED, re.IGNORECASE)
_RMK_STUDENT_WORDS_RE = re.compile(_RMK_STUDENT_WORDS, re.IGNORECASE)
_RMK_STUDENT_SPELLED_RE = re.compile(_RMK_STUDENT_SPELLED, re.IGNORECASE)


def _rmk_picked_by_spelling(url: str) -> bool:
    """An address the picker takes for DLR's own spelling and for nothing
    else. "Werkstudent-(wmd)", "Werkstudentin" and "Praktikum fuer
    Studierende" hold the same letters, but they were picked before that
    spelling was added, and their rows stay exactly what they were."""
    url = url or ""
    return bool(_RMK_STUDENT_SPELLED_RE.search(url)) and not _RMK_STUDENT_WORDS_RE.search(url)
# Match the city by NAME. Splitting the URL path on dashes instead produced
# locations like "Wachtberg STUDENTISCHE", because the title follows the city
# in the same path segment with no separator to key on.
_RMK_CITY_RE = re.compile(
    r"/job/(Sankt Augustin|Bonn|Köln|Koeln|Wachtberg|Siegburg|Troisdorf|Brühl"
    r"|Euskirchen|Leverkusen|Remagen|Koblenz|Düsseldorf|Neuss|Hennef"
    # Germany-wide since 2026-09-07: the institute cities outside the belt
    r"|Berlin|München|Muenchen|Munich|Hamburg|Frankfurt|Stuttgart|Dresden"
    r"|Leipzig|Karlsruhe|Erlangen|Nürnberg|Nuernberg|Aachen|Darmstadt"
    r"|Kaiserslautern|Freiburg|Bremen|Hannover|Braunschweig|Oberpfaffenhofen"
    r"|Göttingen|Goettingen|Jena|Ilmenau|Magdeburg|Rostock|Kiel|Lübeck|Würzburg"
    r"|Augsburg|Ulm|Saarbrücken|Mainz|Wiesbaden|Kassel|Paderborn|Dortmund"
    r"|Duisburg|Essen|Bochum|Münster|Bielefeld|Oldenburg|Potsdam|Cottbus"
    r"|Chemnitz|Halle|Heilbronn|Tübingen|Regensburg|Bayreuth|Erfurt|Lüneburg"
    r"|Stade|Lampoldshausen|Neustrelitz|Trauen|Weilheim|Jülich|Itzehoe|Fürth)",
    re.IGNORECASE,
)
_RMK_CAP = 120      # 40 -> 80 on 2026-09-07 (Germany-wide), 120 on 2026-10-04
# Other NRW institute cities. With _RMK_REGION (the Bonn belt) these are
# sorted to the front before the cap is applied: when the belt pre-filter was
# removed on 2026-09-07 the cap simply took the first 80 student URLs in
# sitemap order, so Sankt Augustin and Wachtberg - the reason this source
# exists - were no longer guaranteed a slot.
_RMK_NRW = re.compile(
    r"/job/(Aachen|Dortmund|Duisburg|Oberhausen|Paderborn|Schmallenberg|Lemgo"
    r"|Essen|Bochum|M%C3%BCnster|Muenster|Bielefeld|J%C3%BClich|Juelich"
    r"|Gelsenkirchen|Wuppertal|Siegen)",
    re.IGNORECASE,
)


# Pages a site would not hand out in this run, by host. On 17 November 2026
# jobs.dlr.de began to answer every job page with HTTP 403 and "Policy ID:
# cq_botdefence_system_policy", while its sitemap and robots.txt stayed open.
# A site that says no to a program is not asked in another way (the rule of
# this repository: no way around a bot wall), and not asked 120 times a run
# either: after three refusals the rest of its pages are left alone. What the
# sitemap address itself says (place, title, link) is still public, and such
# a role goes to the digest as a row to check by hand (_rmk_stub).
_RMK_REFUSED: dict = {}
_RMK_ANSWERS: dict = {}          # host -> page requests finished in this run, failed ones too
_RMK_GATES: dict = {}            # host -> lock that lets its first pages through one by one
_RMK_LOCK = threading.Lock()
_RMK_REFUSALS_BEFORE_STOP = 3
_RMK_REFUSED_STATUS = (401, 403, 429)
_RMK_GENDER_TAG = re.compile(r"\((wmd|mwd|fmx|mfx|fmd|mfd|wmx|mwx|gn)\)", re.IGNORECASE)
# An address drops the slash of "Praktikum/Masterarbeit" and "Internship/Master
# thesis": the two words stand glued together. Only after these words, so that
# "JavaScript" and "DevOps" stay whole.
_RMK_GLUED = re.compile(r"\b(Praktikum|Praktikant(?:in)?|Internship|Abschlussarbeit|Masterarbeit"
                        r"|Bachelorarbeit|Studienarbeit|Werkstudent(?:in)?)(?=[A-ZÄÖÜ])")


def _rmk_stub(url: str, source: str) -> dict | None:
    """A row from the sitemap address alone: '/job/{Place}-{Title}/{id}/'."""
    path = urllib.parse.unquote(url or "").split("/job/", 1)[-1].strip("/")
    head, _, tail = path.rpartition("/")
    slug = head if head and tail.isdigit() else path
    text = " ".join(slug.replace("-", " ").split())
    m = _RMK_CITY_RE.search("/job/" + text)
    place = m.group(1) if m else ""
    title = text[len(place):].strip() if place else text
    title = _RMK_GENDER_TAG.sub(lambda g: "(" + "/".join(g.group(1).lower()) + ")", title)
    title = _RMK_GLUED.sub(lambda g: g.group(1) + " / ", title)
    if not re.search(r"[^\W\d_]", title):
        return None                              # no title in the address, only a number
    row = job(title=title, company=source, location=f"{place}, Germany" if place else "Deutschland",
              url=url, source=source, description=title)
    row["_stub"] = True
    row["_by_hand"] = True
    row["_student"] = True                       # picked as a student role by its address
    return row


def _rmk_place(soup) -> str:
    """The place the page itself states: 'Köln, NW, DE, 51149' becomes 'Köln, NW, Germany'.
    One abroad keeps its code, which the place filter knows ('Katowice, PL'). '' without one.
    Until 28 December 2026 a town outside the list above was called "Deutschland", and EY's
    and Zurich's lists hold the jobs of the whole world."""
    shown = soup.select_one(".jobGeoLocation")
    data = {m.get("itemprop"): m.get("content") or "" for m in soup.select("meta[itemprop]")}
    for text in (shown.get_text(" ", strip=True) if shown else "", data.get("streetAddress", ""),
                 ", ".join(data.get(k, "") for k in ("addressLocality", "addressRegion", "addressCountry"))):
        parts = [p for p in (" ".join(x.split()) for x in text.split(",")) if p]
        codes = [n for n, p in enumerate(parts) if re.fullmatch(r"[A-Z]{2}", p)]
        if codes:
            country, town = parts[codes[-1]], parts[:codes[-1]]
            if country == "DE":
                return ", ".join(town + ["Germany"])
            return ", ".join((town or ["Office"]) + [country])      # the filter reads "place, code"
    return ""


def _rmk_page(url: str, source: str) -> list[dict]:
    try:
        host = urllib.parse.urlsplit(url).netloc
        with _RMK_LOCK:
            # The pages that are asked before a host has answered three times
            # go one at a time (the workers that were already waiting too): a
            # site that refuses from the start is then asked exactly three
            # times, not once per worker.
            gate = (_RMK_GATES.setdefault(host, threading.Lock())
                    if _RMK_ANSWERS.get(host, 0) < _RMK_REFUSALS_BEFORE_STOP else None)
        if gate:
            gate.acquire()
        try:
            with _RMK_LOCK:
                refused = _RMK_REFUSED.setdefault(host, set())
                if len(refused) >= _RMK_REFUSALS_BEFORE_STOP:
                    refused.add(url)             # the site has said no: not asked again in this run
                    return []
            r = _guarded_get(url, headers=HEADERS, timeout=15)
            if r.status_code in _RMK_REFUSED_STATUS:
                with _RMK_LOCK:
                    _RMK_REFUSED.setdefault(host, set()).add(url)
        finally:
            # An attempt that failed counts too: a host that only times out
            # would otherwise keep every one of its pages in single file.
            with _RMK_LOCK:
                _RMK_ANSWERS[host] = _RMK_ANSWERS.get(host, 0) + 1
            if gate:
                gate.release()
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.text, "html.parser")

        og = soup.find("meta", property="og:title")
        title = (og.get("content") or "").strip() if og else ""
        meta = soup.find("meta", attrs={"name": "description"})
        meta_txt = (meta.get("content") or "").strip() if meta else ""
        if not title:
            title = meta_txt
        if not title:
            return []

        # meta description is "{City} {Title}, {PLZ}" on Fraunhofer and bare
        # title on DLR, so the URL path is the dependable city source.
        m = _RMK_CITY_RE.search(urllib.parse.unquote(url).replace("-", " "))
        location = _rmk_place(soup) or (f"{m.group(1)}, Germany" if m else "Deutschland")

        body = soup.select_one(".jobdescription") or soup.select_one("#content") or soup.body
        desc = body.get_text(separator="\n", strip=True) if body else ""
        if meta_txt and meta_txt not in desc:
            desc = f"{meta_txt}\n{desc}"

        row = job(
            title=title,
            company=source,
            location=location,
            url=url,
            source=source,
            description=desc,
        )
        if _rmk_picked_by_spelling(url):
            # The source says so: DLR titles a student role "Studentin (w/m/d)
            # ...", which no title rule reads as student work. Not for the
            # other addresses the picker takes: their words (Werkstudent,
            # Praktikum, Hilfskraft) stand in the title, and the title rules
            # read them as they always did.
            row["_student"] = True
        return [row]
    except Exception:
        return []


def _rmk_pick(urls: list[str], source: str = "") -> list[str]:
    """Student-role URLs, home region first, capped (a page read before does not count).

    Ordering only - nothing is filtered by region. Stable sort: Bonn belt,
    then the rest of NRW, then everything else in sitemap order, so the cap
    can only ever cut the last group."""
    student = [u for u in urls if _RMK_STUDENT.search(u)]
    student.sort(key=lambda u: 0 if _RMK_REGION.search(u)
                 else 1 if _RMK_NRW.search(u) else 2)
    return _pages_to_read(source, student, _RMK_CAP)


def scrape_research_institutes() -> list[dict]:
    results: list[dict] = []
    with _RMK_LOCK:
        _RMK_REFUSED.clear()
        _RMK_ANSWERS.clear()
    for host, source in _RMK_SITES:
        try:
            r = _guarded_get(f"{host}/sitemap.xml", headers=HEADERS, timeout=30)
            if r.status_code != 200:
                print(f"  [{source}] sitemap HTTP {r.status_code}")
                continue
            urls = [u for u in re.findall(r"<loc>(.*?)</loc>", r.text) if "/job/" in u]
            # Germany-wide since 2026-09-07: every institute's student roles,
            # not only the Bonn-area ones; the location filter runs downstream
            # and the digest shows the city.
            picked = _rmk_pick(urls, source)
            got = _read_pages(source, picked, lambda u, s=source: _rmk_page(u, s))
            results.extend(got)
            with _RMK_LOCK:
                refused = set(_RMK_REFUSED.get(urllib.parse.urlsplit(host).netloc, ()))
            by_hand = [row for row in (_rmk_stub(u, source) for u in picked if u in refused) if row]
            results.extend(by_hand)
            print(f"  [{source}] {len(got)} student roles "
                  f"from {len(urls)} postings"
                  + (f"; the site refused its pages ({len(refused)} not read): {len(by_hand)} roles "
                     f"are known by title only, to check by hand" if refused else ""))
        except Exception as e:
            print(f"  [{source}] failed: {e}")
    return results


# -- BWI GmbH - the Bundeswehr's IT company, headquartered in Bonn ------------
# The densest single Werkstudent employer found in the Bonn region: 16 open
# student roles at one company, in Bonn, Meckenheim and Koblenz, covering
# DevClient management, IT project work, testing and the Cyber Innovation Hub.
#
# TYPO3 site. The jobs sitemap URL carries a rotating cHash cache token, so it
# is discovered from the sitemap index on every run rather than hardcoded.
# robots.txt disallows "/*cHash" in general but then explicitly re-allows
# "/sitemap.xml?sitemap=*&cHash=*", which is exactly the path used here.
# -- Workable, Teamtailor and Breezy employer feeds (2026-11-13) ---------------
# Three applicant-tracking systems with a public per-company feed, each checked
# live on 2026-11-13 (robots.txt allows all three paths):
#   Workable   apply.workable.com/api/v1/widget/accounts/{slug}?details=true
#              (JSON with the full ad; an old duplicate slug answers 200 with 0 jobs)
#   Teamtailor {site}/jobs.rss?per_page=1000 (RSS with the full ad and tt:locations;
#              per_page=200 cut a 448-job site off at 200)
#   Breezy     {slug}.breezy.hr/json (JSON without the ad text: rows are stubs)
# Only jobs with a German location, or remote ones, are kept; the geography
# filters judge the rest downstream as for every source.
_WORKABLE_ACCOUNTS = (
    ("socialsweethearts", "social sweethearts"),      # Bonn, Köln, Düsseldorf
    ("circonomit", "Circonomit"),                     # Köln
    ("envalior", "Envalior"),                         # NRW
    ("vivaldi-group", "Vivaldi Group"),               # consulting, Düsseldorf
    ("quistor", "Broadpin"),                          # Münster
    ("tetrascience", "TetraScience"),
    ("infosys-consulting-europe", "Infosys Consulting"),
    ("fioneer", "SAP Fioneer"),
    ("animore", "Animore"),                           # AI, student and intern roles
    ("avomind", "Avomind"),                           # tech recruiter
    ("onodrim-industries", "Onodrim Industries"),
    ("usercentrics", "Usercentrics"),
    ("unit8", "Unit8"),
    ("visium", "Visium"),
    ("skeletontech", "Skeleton Technologies"),
    ("getolo", "getolo"),
    ("universalquantum", "Universal Quantum"),
    ("twocircles", "Two Circles"),
)
_TEAMTAILOR_SITES = (
    ("coacgmbh-1728891424.teamtailor.com", "coac"),   # Köln
    ("grouponede.teamtailor.com", "group.one"),       # Dortmund
    ("heydata.teamtailor.com", "heyData"),
    ("ailoys-1732528276.teamtailor.com", "Ailoys"),
    ("appsfactory.teamtailor.com", "Appsfactory"),
    ("huaweiresearchcentergermanyaustria.teamtailor.com", "Huawei Research Center Germany"),
    ("tibber.teamtailor.com", "Tibber"),
)
_BREEZY_ACCOUNTS = (
    ("eigenblue", "eigenblue"),                       # industrial AI
    ("transparent-hiring", "Transparent Hiring"),
    ("ablefy", "Ablefy"),
    ("alasco", "Alasco"),
    ("gecko", "GECKO"),
)
_TT_NS = "{https://teamtailor.com/locations}"


def _german_or_remote(places: list[str], remote: bool) -> bool:
    from filters import is_german_location
    return remote or any(is_german_location(p.lower()) for p in places if p)


def _workable_rows(data: dict, company: str) -> list[dict]:
    out = []
    for j in (data or {}).get("jobs") or []:
        title = (j.get("title") or "").strip()
        url = j.get("url") or j.get("shortlink") or ""
        if not title or not url:
            continue
        locs = j.get("locations") or [{"city": j.get("city"), "country": j.get("country")}]
        places = []
        for l in locs:
            country = (l.get("country") or "").strip() or _XING_COUNTRIES.get((l.get("countryCode") or "").upper(), "")
            places.append(", ".join(x for x in ((l.get("city") or "").strip(), country) if x))
        remote = str(j.get("telecommuting")).strip().lower() == "true"
        if not _german_or_remote(places, remote):
            continue
        location = "; ".join(p for p in places if p) or "Germany"
        if remote and "remote" not in location.lower():
            location = f"Remote, {location}"
        desc = BeautifulSoup(j.get("description") or "", "html.parser").get_text("\n", strip=True)
        out.append(job(title=title, company=(data.get("name") or company).strip(), location=location, url=url,
                       source="Workable", description=desc,
                       posted_at=str(j.get("published_on") or j.get("created_at") or "")))
    return out


def _teamtailor_rows(content: bytes, company: str) -> list[dict]:
    import xml.etree.ElementTree as ET
    out = []
    for it in ET.fromstring(content).iter("item"):
        title = (it.findtext("title") or "").strip()
        url = (it.findtext("link") or "").strip()
        if not title or not url:
            continue
        places = []
        for loc in it.iter(_TT_NS + "location"):
            places.append(", ".join(x for x in ((loc.findtext(_TT_NS + "city") or "").strip(),
                                                (loc.findtext(_TT_NS + "country") or "").strip()) if x))
        status = (it.findtext("remoteStatus") or "").strip().lower()
        # Live values on 2026-11-13: none, hybrid, onsite, temporary, fully.
        remote = status in ("remote", "fully")
        if not _german_or_remote(places, remote):
            continue
        location = "; ".join(p for p in places if p) or "Germany"
        label = "Remote" if remote else "Hybrid" if status == "hybrid" else ""
        if label and label.lower() not in location.lower():
            location = f"{label}, {location}"
        desc = BeautifulSoup(it.findtext("description") or "", "html.parser").get_text("\n", strip=True)
        out.append(job(title=title, company=company, location=location, url=url, source="Teamtailor",
                       description=desc, posted_at=_rss_date(it.findtext("pubDate") or "")))
    return out


def _breezy_rows(data: list, company: str) -> list[dict]:
    out = []
    for x in data or []:
        title = (x.get("name") or "").strip()
        url = x.get("url") or ""
        if not title or not url:
            continue
        locs = x.get("locations") or [x.get("location") or {}]
        de = [l for l in locs if ((l.get("country") or {}).get("id") or "").upper() == "DE"]
        remote = any(l.get("is_remote") for l in locs)
        if not de and not remote:
            continue
        places = [f"{(l.get('city') or '').strip()}, Germany".lstrip(", ") for l in de] or \
                 [str((locs[0] or {}).get("name") or "")]
        location = "; ".join(p for p in places if p) or "Germany"
        if remote:
            location = f"Remote, {location}"
        kind = (x.get("type") or {}).get("name") or ""
        row = job(title=title, company=((x.get("company") or {}).get("name") or company).strip(), location=location,
                  url=url, source="Breezy", description=f"{title}\n{kind}\n{x.get('department') or ''}",
                  posted_at=str(x.get("published_date") or "")[:10])
        row["_stub"] = True
        out.append(row)
    return out


def scrape_employer_feeds() -> list[dict]:
    """Workable, Teamtailor and Breezy employers (see _WORKABLE_ACCOUNTS)."""
    out: list[dict] = []
    counts = {"Workable": 0, "Teamtailor": 0, "Breezy": 0}
    # Each call: platform, address, row parser, the board's name, and how many
    # jobs the answer holds before the Germany-or-remote check. An answer
    # with at least one job is a whole board that was read (_board_read).
    calls = ([("Workable", f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true",
               lambda r, c=company: _workable_rows(r.json(), c), slug,
               lambda r: len((r.json() or {}).get("jobs") or [])) for slug, company in _WORKABLE_ACCOUNTS]
             + [("Teamtailor", f"https://{site}/jobs.rss?per_page=1000",
                 lambda r, c=company: _teamtailor_rows(r.content, c), site,
                 lambda r: (r.content or b"").count(b"<item")) for site, company in _TEAMTAILOR_SITES]
             + [("Breezy", f"https://{slug}.breezy.hr/json",
                 lambda r, c=company: _breezy_rows(r.json(), c), slug,
                 lambda r: len(r.json() or [])) for slug, company in _BREEZY_ACCOUNTS])

    def fetch(call):
        platform, url, parse, board, count = call
        try:
            r = _guarded_get(url, headers=HEADERS, timeout=25)
            if r.status_code != 200:
                print(f"  [{platform}] {url.split('/')[2]} HTTP {r.status_code}")
                return []
            rows = parse(r)
            try:
                held = count(r)
            except Exception:
                held = len(rows)
            if held:
                _board_read("scrape_employer_feeds", platform, board, rows)
            return rows
        except Exception as e:
            print(f"  [{platform}] {url.split('/')[2]} failed: {type(e).__name__}")
            return []
    for row in _parallel_collect(calls, fetch, "employer-feeds", workers=6):
        counts[row["source"]] += 1
        out.append(row)
    print("  [Employer feeds] " + ", ".join(f"{k} {v}" for k, v in counts.items())
          + " jobs in Germany or remote")
    return out


# -- Research feeds: Helmholtz job XML and Max Planck RSS (2026-11-13) --------
# Helmholtz publishes one XML of jobs across its centres (255 that day: KIT 59,
# FZ Jülich 50, AWI 20, DESY 19, HZB 15, HZDR 14, GFZ 13, DZNE 12, DKFZ 12 ...),
# valid UTF-8, robots.txt Crawl-delay 30, so it is read once per run. The Max
# Planck RSS lists the 30 newest ads of all institutes. Neither carries the ad
# text, so rows are stubs and the body fetch reads the linked page.
_HELMHOLTZ_XML = "https://www.helmholtz.de/hochschul-jobde/"
_MPG_RSS = "https://www.mpg.de/feeds/stellenangebote.rss"
_RESEARCH_FEEDS = (("Helmholtz", _HELMHOLTZ_XML), ("Max Planck", _MPG_RSS))
_RESEARCH_STUDENT = re.compile(
    r"werkstudent|working student|studentisch|hilfskr|\bhiwi\b|\bshk\b|\bwhk\b|praktik|internship"
    r"|\bintern\b|praxissemester|student assistant|student research", re.IGNORECASE)
# School-pupil and non-student placements are not student jobs.
_RESEARCH_NOT_STUDENT = re.compile(r"sch(?:ü|ue)ler|ohne studienbezug|grund-/vorpraktikum|vorpraktikum",
                                   re.IGNORECASE)
_MPG_CITY_RE = re.compile(r"\bin ([A-ZÄÖÜ][a-zäöüß]+(?:[ -][A-ZÄÖÜ][a-zäöüß]+)?)")


def _rss_date(value: str) -> str:
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(value).date().isoformat()
    except Exception:
        return ""


def _helmholtz_rows(content: bytes) -> tuple[list[dict], int]:
    import xml.etree.ElementTree as ET
    out: list[dict] = []
    jobs = list(ET.fromstring(content).iter("job"))
    for jb in jobs:
        title = (jb.findtext("title") or "").strip()
        position = (jb.findtext("position") or "").strip()
        if not title or not (_RESEARCH_STUDENT.search(title) or _RESEARCH_STUDENT.search(position)):
            continue
        if _RESEARCH_NOT_STUDENT.search(title):
            continue
        institute = (jb.findtext("institute") or "").strip() or "Helmholtz"
        city = (jb.findtext("location") or "").strip()
        url = (jb.findtext("url") or "").strip() or _HELMHOLTZ_XML
        row = job(title=title, company=institute, location=f"{city}, Germany" if city else "Germany",
                  url=url, source="Helmholtz", description=f"{title}\n{institute}\n{position}")
        row["_stub"] = True
        out.append(row)
    return out, len(jobs)


def _mpg_rows(content: bytes) -> tuple[list[dict], int]:
    import xml.etree.ElementTree as ET
    from filters import is_german_location
    out: list[dict] = []
    items = list(ET.fromstring(content).iter("item"))
    for it in items:
        title = (it.findtext("title") or "").strip()
        if not title or not _RESEARCH_STUDENT.search(title) or _RESEARCH_NOT_STUDENT.search(title):
            continue
        text = BeautifulSoup(it.findtext("description") or "", "html.parser").get_text(" ", strip=True)
        city = next((c for c in _MPG_CITY_RE.findall(text) if is_german_location(c.lower())), "")
        row = job(title=title, company="Max-Planck-Gesellschaft",
                  location=f"{city}, Germany" if city else "Germany",
                  url=(it.findtext("link") or "").strip(), source="MaxPlanck",
                  description=f"{title}\n{text}", posted_at=_rss_date(it.findtext("pubDate") or ""))
        row["_stub"] = True
        out.append(row)
    return out, len(items)


def scrape_research_feeds() -> list[dict]:
    out: list[dict] = []
    for name, url, parse in (("Helmholtz", _HELMHOLTZ_XML, _helmholtz_rows), ("Max Planck", _MPG_RSS, _mpg_rows)):
        try:
            r = _guarded_get(url, headers=HEADERS, timeout=30)
            if r.status_code != 200:
                print(f"  [{name}] HTTP {r.status_code}")
                continue
            rows, total = parse(r.content)
            out.extend(rows)
            print(f"  [{name}] {len(rows)} student roles of {total} in the feed")
        except Exception as e:
            print(f"  [{name}] failed: {e}")
    return out


_BWI_SITEMAP_INDEX = "https://www.bwi.de/sitemap.xml"
_BWI_STUDENT_URL = re.compile(
    r"werkstudent|studentische|hilfskraft|praktik|internship", re.IGNORECASE)
_BWI_CAP = 30


def _bwi_page(url: str) -> list[dict]:
    try:
        r = _guarded_get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return []
        html = r.content.decode("utf-8", "replace")
        d = _parse_jsonld_jobposting(html)
        if not d:
            return []
        # Titles arrive with raw HTML entities ("Communications &amp; Marketing").
        title = _html.unescape((d.get("title") or "").strip())
        if not title:
            return []
        # The JSON-LD description is only a ~200-char teaser, which is too thin
        # for the scorer to judge a role on, so the rendered body is appended.
        desc = BeautifulSoup(d.get("description") or "", "html.parser").get_text(separator="\n")
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        main = soup.select_one("main") or soup.body
        if main:
            body = main.get_text(separator="\n", strip=True)
            if len(body) > len(desc):
                desc = f"{desc}\n{body}" if desc else body
        return [job(
            title=title,
            company="BWI GmbH",
            location=_jsonld_location(d),
            url=url,
            source="BWI",
            description=desc,
            posted_at=str(d.get("datePosted") or ""),
        )]
    except Exception:
        return []


def scrape_bwi() -> list[dict]:
    try:
        idx = _guarded_get(_BWI_SITEMAP_INDEX, headers=HEADERS, timeout=25)
        if idx.status_code != 200:
            print(f"  [BWI] sitemap index HTTP {idx.status_code}")
            return []
        subs = [s.replace("&amp;", "&") for s in re.findall(r"<loc>(.*?)</loc>", idx.text)]
        jobs_sitemap = next((s for s in subs if "sitemap=jobs" in s), "")
        if not jobs_sitemap:
            print("  [BWI] no jobs sitemap in the index \u2014 site restructured?")
            return []

        sm = _guarded_get(jobs_sitemap, headers=HEADERS, timeout=25)
        urls = [u.replace("&amp;", "&") for u in re.findall(r"<loc>(.*?)</loc>", sm.text)]
        picked = _pages_to_read("BWI", [u for u in urls if _BWI_STUDENT_URL.search(u)], _BWI_CAP)
        results = _read_pages("BWI", picked, _bwi_page)
        print(f"  [BWI] {len(results)} student roles from {len(urls)} postings")
        return results
    except Exception as e:
        print(f"  [BWI] failed: {e}")
        return []


# -- igus GmbH - Köln, custom JSON API ----------------------------------------
# One of the best single finds of the regional sweep: karriere.igus.de/api/jobs
# is clean JSON with the FULL ad text inline (introduction/tasks/profile/offer),
# so zero per-job fetches. Live tonight: "Werkstudent AI & Workflow Automation",
# "Werkstudent Digitalisierung & Excel Automatisierung", both Köln.
_IGUS_API = "https://karriere.igus.de/api/jobs"
_IGUS_STUDENT = re.compile(r"werkstudent|praktik|internship|praxissemester", re.IGNORECASE)


def scrape_igus() -> list[dict]:
    try:
        r = _guarded_get(_IGUS_API, headers=HEADERS, timeout=25)
        if r.status_code != 200:
            print(f"  [Igus] HTTP {r.status_code}")
            return []
        payload = r.json()
        # The API wraps the list: {"data": [...]}. Iterating the dict
        # instead of the list silently yields zero - the exact failure
        # class this repo keeps finding, caught here in the live test.
        rows = payload.get("data", []) if isinstance(payload, dict) else payload
        out = []
        for it in rows if isinstance(rows, list) else []:
            title = (it.get("title") or "").strip()
            if not title or not _IGUS_STUDENT.search(title):
                continue
            desc = "\n".join(str(it.get(k) or "") for k in
                              ("introduction", "tasks", "profile", "offer"))
            desc = BeautifulSoup(desc, "html.parser").get_text(separator="\n")
            out.append(job(
                title=title,
                company="igus GmbH",
                location=(it.get("location") or "Köln").strip() or "Köln",
                # Real pattern per their sitemap: /offer/{slug}/{uuid}
                # (the slug is truncated in their own links; the uuid is
                # what routes).
                url=(f"https://karriere.igus.de/offer/"
                     f"{(it.get('slug') or 'x')[:35]}/{it.get('id')}"),
                source="Igus",
                description=desc,
                posted_at=str(it.get("createdAt") or ""),
            ))
        print(f"  [Igus] {len(out)} student roles from {len(rows)} postings")
        return out
    except Exception as e:
        print(f"  [Igus] failed: {e}")
        return []


# -- REWE Group - Köln HQ, custom JSON search API -----------------------------
# jobs.rewe-group.com/api/job-search honours term+limit and returns clean JSON
# (verified live). REWE and rewe_digital post Werkstudent data/engineering
# roles in Köln and Hürth continuously.
_REWE_API = "https://jobs.rewe-group.com/api/job-search"
_REWE_TERMS = ("Werkstudent", "Praktikum")


def scrape_rewe() -> list[dict]:
    out: list[dict] = []
    seen_ids: set[str] = set()
    for term in _REWE_TERMS:
        try:
            items: list = []
            for page in range(1, 11):               # 100 is the most one page gives (2026-12-28)
                r = _guarded_get(_REWE_API, params={"term": term, "limit": 100, "page": page},
                                 headers=HEADERS, timeout=25)
                if r.status_code != 200:
                    print(f"  [REWE] '{term}' HTTP {r.status_code}")
                    break
                found = r.json() or []
                items += found
                if len(found) < 100:
                    break
                time.sleep(0.5)
            for it in items:
                jid = str(it.get("id") or "")
                if not jid or jid in seen_ids:
                    continue
                seen_ids.add(jid)
                title = (it.get("title") or "").strip()
                if not title:
                    continue
                url = str(it.get("url") or "").replace("http://", "https://")
                out.append(job(
                    title=title,
                    company="REWE Group",
                    location=(it.get("location") or "Köln").strip(),
                    url=url or f"https://jobs.rewe-group.com/{jid}",
                    source="REWE",
                    description=str(it.get("details") or ""),
                    posted_at=str(it.get("created_at") or ""),
                ))
            time.sleep(0.5)
        except Exception as e:
            print(f"  [REWE] '{term}' failed: {e}")
    print(f"  [REWE] {len(out)} student postings across {len(_REWE_TERMS)} terms")
    return out


# -- d.vinci cluster - one scraper, four Köln employers -----------------------
# Generali Deutschland, RheinEnergie, DER Touristik and REWE digital all run
# d.vinci: GET https://{slug}.dvinci-hr.com/de/jobs with Accept:
# application/json returns the whole board as JSON (verified live; Generali
# alone carries 21 student roles right now, incl. Controlling/Data Quality).
# The payload has no location field, so each tenant's home city is the
# default - all four are Köln companies, which is the reason they are here.
_DVINCI_TENANTS = (
    ("generali-gruppe", "Generali Deutschland", "Köln"),
    ("rheinenergie", "RheinEnergie", "Köln"),
    ("dertouristik", "DER Touristik", "Köln"),
    ("rewe-digital", "REWE digital", "Köln"),
    # A value containing a dot is a full host, not a *.dvinci-hr.com slug.
    ("jobs.dzne.de", "DZNE", "Bonn"),          # neuroscience research, English ads
    ("inverto", "INVERTO", "Köln"),            # BCG procurement consultancy - English "Consulting Intern - Digital & AI"
    # Research centres on d.vinci (checked 2026-11-13): KIT 74 jobs, DKFZ 12.
    ("jobs.pse.kit.edu", "KIT", "Karlsruhe"),
    ("jobs.dkfz.de", "DKFZ", "Heidelberg"),
)
_DVINCI_STUDENT = re.compile(r"werkstudent|praktik|internship|praxissemester|studentische"
                             r"|student (research )?assistant|hilfskraft|working student",
                             re.IGNORECASE)


def scrape_dvinci() -> list[dict]:
    out: list[dict] = []
    for slug, company, city in _DVINCI_TENANTS:
        try:
            # d.vinci sniffs the User-Agent: a browser-like UA gets HTML
            # no matter what Accept says, a plain one gets JSON. Verified
            # by A/B-ing the exact same request with both UAs.
            base = slug if "." in slug else f"{slug}.dvinci-hr.com"
            r = _guarded_get(f"https://{base}/de/jobs",
                             headers={"User-Agent": "job-hunter/1.0",
                                      "Accept": "application/json"},
                             timeout=25)
            if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
                print(f"  [d.vinci] {slug} HTTP {r.status_code} \u2014 not JSON")
                continue
            n = 0
            for it in r.json() or []:
                title = (it.get("position") or "").strip()
                if not title or not _DVINCI_STUDENT.search(title):
                    continue
                url = str(it.get("jobPublicationURL") or "")
                if not url:
                    continue
                desc = "\n".join(str(it.get(k) or "") for k in
                                  ("subtitle", "pageDescription"))
                out.append(job(
                    title=title, company=company, location=city, url=url,
                    source=company.split()[0], description=desc,
                ))
                n += 1
            print(f"  [d.vinci] {company}: {n} student roles")
            time.sleep(0.5)
        except Exception as e:
            print(f"  [d.vinci] {slug} failed: {e}")
    return out


# -- Universität Bonn - university HiWi page ---------------------------------
# A single server-rendered page listing SHK/WHF (studentische Hilfskraft)
# openings as PDF links. Tiny volume, zero overlap with anything else, and it
# is a direct university employer. robots.txt allows it with Crawl-delay: 1,
# honoured by the single-request design (one page, no PDF fetches).
_UNIBONN_URL = ("https://www.uni-bonn.de/de/universitaet/arbeiten-an-der-uni/"
                "stellenangebote/stellenangebote-fuer-studierende-und-praktikant-innen")


def scrape_unibonn() -> list[dict]:
    try:
        r = _guarded_get(_UNIBONN_URL, headers=HEADERS, timeout=25)
        if r.status_code != 200:
            print(f"  [UniBonn] HTTP {r.status_code}")
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        out = []
        for a in soup.find_all("a", href=True):
            if ".pdf" not in a["href"].lower():
                continue
            title = a.get_text(" ", strip=True)
            if len(title) < 15:
                continue
            href = a["href"]
            if href.startswith("/"):
                href = "https://www.uni-bonn.de" + href
            out.append(job(
                title=title,
                company="Universität Bonn",
                location="Bonn, Germany",
                url=href,
                source="UniBonn",
                # The ad itself is a PDF; the title carries role, hours and
                # deadline, which is enough for the student filter and scorer.
                description=title,
            ))
        print(f"  [UniBonn] {len(out)} SHK/WHF postings")
        return out
    except Exception as e:
        print(f"  [UniBonn] failed: {e}")
        return []


# -- SuccessFactors Career Site Builder - Zurich, Bayer, DEUTZ ----------------
# The replacement for the dead career4.successfactors.com XML API: CSB serves
# a server-rendered search page with a.jobTitle-link anchors (verified live -
# Zurich has an open-ended "Initiativstelle Werkstudent" in Köln, DEUTZ runs
# Werkstudent Frontend Development in Köln). TÜV Rheinland's search returned
# zero and is deliberately not listed. Hrefs are pre-filtered to the commute
# belt via _RMK_REGION, and detail pages are parsed by the same og:title/meta
# routine the Fraunhofer/DLR scraper uses - same product family, same markup.
_CSB_SITES = (
    ("https://www.careers.zurich.com", "Zurich"),
    ("https://jobs.bayer.com", "Bayer"),
    ("https://career.deutz.com", "DEUTZ"),
    # Sector sweep 2026-09 (verified live via the RSS endpoint):
    ("https://job.hdi.group", "HDI"),               # Köln - 20 Werkstudent in feed
    ("https://karriere.nrwbank.de", "NRWBANK"),     # Düsseldorf - Werkstudent IT Kapitalmarkt
    ("https://karriere.stadt-koeln.de", "StadtKoeln"),
    ("https://jobs.uniper.energy", "Uniper"),         # Düsseldorf - English "Working student" ads
    ("https://jobs.swd-ag.de", "SWD"),                # Stadtwerke Düsseldorf - Werkstudent CX Systeme
    ("https://career.1and1.org", "1und1"),            # Düsseldorf/Montabaur - Conversational AI, Data Analytics
    ("https://opportunities.vodafone.com", "Vodafone"),
    ("https://jobs.deloitte.de", "Deloitte"),         # 39 in feed, 8 Düsseldorf/Köln Werkstudent
    ("https://careers.ey.com", "EY"),                 # 38 in feed, 5 belt incl. EY-Parthenon Decision Modelling
    # Germany-wide English sweep 2026-09-07 (verified live via the RSS endpoint):
    ("https://jobs.rwe.com", "RWE"),                  # Essen - Working Student IT Security Governance, English ad
    # careers.eon.com left 2026-11-13: its search answers with a Cloudflare
    # challenge and its board moved to jobs.eon.com (scrape_eon).
)
# Student-type slugs in a CSB sitemap ("/job/Hilden-Werkstudentin-Robotics-.../").
_CSB_STUDENT_SLUG = re.compile(
    r"werkstudent|working[\s-]student|student|praktik|\bintern\b|internship|hilfskr|praxissemester",
    re.IGNORECASE)
_CSB_SITEMAP_FILES = 4      # child sitemaps read when the root is an index


def _csb_sitemap_links(host: str) -> dict[str, str]:
    """{job URL: title} for student-type jobs in the host's sitemap. Replaces
    the RSS feed on 2026-11-13: robots.txt disallows /services/ on all 13 CSB
    hosts, and the sitemap is allowed and lists the same postings (HDI: 23
    student-type URLs that day). Deloitte's /sitemap.xml is itself an RSS feed,
    so from 13 November its sitemap gave nothing, and with the broken link join
    in scrape_csb its search gave nothing either: 0 roles until 19 November."""
    out: dict[str, str] = {}
    try:
        r = _guarded_get(f"{host}/sitemap.xml", headers=HEADERS, timeout=25)
        if r.status_code != 200:
            return out
        text = r.text
        children = re.findall(r"<sitemap>\s*<loc>([^<]+)</loc>", text)
        if children:
            text = ""
            for u in children[:_CSB_SITEMAP_FILES]:
                rr = _guarded_get(_html.unescape(u.strip()), headers=HEADERS, timeout=25)
                if rr.status_code == 200:
                    text += rr.text
        pairs = [(_html.unescape(loc.strip()), "") for loc in re.findall(r"<loc>([^<]+)</loc>", text)]
        if not pairs:
            # Some hosts serve their RSS feed at /sitemap.xml (Deloitte: 590
            # items, no <loc>, on 2026-11-19); each item has the link and the
            # real title.
            pairs = _csb_rss_items(text)
        for u, item_title in pairs:
            slug = urllib.parse.unquote(urllib.parse.urlsplit(u).path)
            if "/job/" not in slug:
                continue
            seg = slug.split("/job/", 1)[1].strip("/").split("/")[0]
            title = item_title or re.sub(r"\s+", " ", seg.replace("-", " ")).strip()
            if _CSB_STUDENT_SLUG.search(slug.replace("-", " ")) or _wanted_title(title):
                out[u] = title
    except Exception:
        pass
    return out


def _csb_rss_items(text: str) -> list[tuple[str, str]]:
    """(link, title) of every <item> in an RSS feed."""
    out = []
    for item in re.findall(r"<item>(.*?)</item>", text or "", re.S):
        link = re.search(r"<link>\s*(?:<!\[CDATA\[\s*)?([^<\s\]]+)\s*(?:\]\]>)?\s*</link>", item)
        if not link:
            continue
        title = re.search(r"<title>(.*?)</title>", item, re.S)
        title = re.sub(r"^\s*<!\[CDATA\[|\]\]>\s*$", "", title.group(1)) if title else ""
        out.append((_html.unescape(link.group(1)), re.sub(r"\s+", " ", _html.unescape(title)).strip()))
    return out
# "Student" catches the English "Working student" phrasing Uniper and Vodafone use.
# "Student" first (2026-10-04): links are queued in query order and the cap
# cuts the tail, so with the German forms first the English "Working Student"
# and "Student Assistant" ads - the ones the English-only rule can actually
# send - were the ones cut. Deloitte and EY alone carry ~39 student links.
_CSB_QUERIES = ("Student", "Werkstudent", "Praktikum")
_CSB_CAP_PER_SITE = 60      # 20 -> 40 on 2026-09-07, 60 on 2026-10-04


def scrape_csb() -> list[dict]:
    out: list[dict] = []
    for host, source in _CSB_SITES:
        try:
            hrefs: list[str] = []
            seen: set[str] = set()
            rss_titles: dict[str, str] = {}
            for q in _CSB_QUERIES:
                r = _guarded_get(f"{host}/search/", params={"q": q},
                                 headers=HEADERS, timeout=25)
                if r.status_code != 200:
                    continue
                soup = BeautifulSoup(r.text, "html.parser")
                for a in soup.select("a.jobTitle-link"):
                    href = a.get("href") or ""
                    if not href or href in seen:
                        continue
                    seen.add(href)
                    # urljoin, not host.split("/jobs"): on a host that starts
                    # with "jobs." (Bayer, Uniper, SWD, Deloitte, RWE) the split
                    # cut at "//jobs." and a relative link became
                    # "https://job/..." (2026-11-19).
                    full = href if href.startswith("http") else urllib.parse.urljoin(host + "/", href)
                    hrefs.append(full)      # Germany-wide since 2026-09-07
                time.sleep(0.5)
            # The sitemap adds what the HTML search misses (NRW.BANK's search
            # page returned nothing while the role was live; HDI's HTML list
            # is JS-paginated). It replaced the RSS feed on 2026-11-13, which
            # robots.txt disallows (/services/) on every CSB host.
            for link, slug_title in _csb_sitemap_links(host).items():
                rss_titles.setdefault(link, slug_title)
                if link not in seen:
                    seen.add(link)
                    hrefs.append(link)
            # German towns first: EY's and Zurich's lists hold the jobs of the whole world.
            hrefs.sort(key=lambda u: not _RMK_CITY_RE.search(urllib.parse.unquote(u).replace("-", " ")))
            picked = _pages_to_read(source, hrefs, _CSB_CAP_PER_SITE)
            got = _read_pages(source, picked, lambda u, s=source: _rmk_page(u, s))
            # Some CSB hosts (HDI) serve a generic og:title ("Apply online for
            # jobs at HDI AG") and no parseable body. The RSS item carries the
            # real title, and the visible page text is a usable description.
            for j in got:
                if j["title"].lower().startswith("apply online") or len(j["description"]) < 120:
                    j["title"] = rss_titles.get(j["url"], j["title"])
                    j["description"] = _page_text(j["url"]) or j["description"]
            out.extend(got)
            print(f"  [{source}] {len(got)} student roles (Germany-wide)")
        except Exception as e:
            print(f"  [{source}] failed: {e}")
    return out


# -- BeeSite (milch & zucker) JSON search - GIZ, LVR, BaFin, BARMER -----------
# One JSON endpoint shared by several Bonn/Köln public-sector and NGO
# employers. GET {host}/search/?data=<urlencoded JSON> returns every published
# posting with title, city and career level; the public ad sits at
# PositionURI. Verified live 2026-09-03: GIZ 60 postings (28 student-level,
# many "Intern (m/f/d)" in English), LVR 320 (Studentische Hilfskraft), BaFin
# 11, BARMER 69.
_BEESITE_HOSTS = (
    ("giz-beesite-production-gjb.app.beesite.de", "GIZ", "Bonn"),
    ("lvr-beesite-gjb.app.beesite.de", "LVR", "Köln"),
    ("bafin-production-gjb.app.beesite.de", "BaFin", "Bonn"),
    ("barmer-beesite-production-gjb.app.beesite.de", "BARMER", "Bonn"),
    ("api-bewerbung.wdr.de", "WDR", "Köln"),                 # 39 postings, Werkstudent Köln
    ("api-apply.lufthansagroup.careers", "Lufthansa", "Köln"),  # 356 postings, ~90 student, many English
)
_BEESITE_QUERY = {
    "LanguageCode": "DE",
    "SearchParameters": {"FirstItem": 1, "CountItem": 10000,
                         "MatchedObjectDescriptor": ["ID", "PositionTitle", "PositionURI",
                                                     "PositionLocation.CityName",
                                                     "PublicationStartDate", "CareerLevel.Name"]},
    "SearchCriteria": [{"CriterionName": "PublicationChannel.Code", "CriterionValue": ["12"]}],
}
_BEESITE_STUDENT = re.compile(
    r"werkstudent|working student|studentische|hilfskraft|praktik|\bintern\b|internship"
    r"|teilzeit|part-time|duales studium", re.IGNORECASE)
_BEESITE_CAP = 60      # 25 -> 60 on 2026-10-04: Lufthansa alone lists ~90 student roles


def _page_text(url: str) -> str:
    """Visible text of an ad page (main/body), for sources whose list API
    carries no description. Empty string on any failure."""
    try:
        r = _guarded_get(url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return ""
        soup = BeautifulSoup(r.text, "html.parser")
        for t in soup(["script", "style", "nav", "footer", "header"]):
            t.decompose()
        main = soup.select_one("main") or soup.body
        return main.get_text(separator="\n", strip=True)[:6000] if main else ""
    except Exception:
        return ""


def scrape_beesite() -> list[dict]:
    import urllib.parse
    out: list[dict] = []
    for host, company, default_city in _BEESITE_HOSTS:
        try:
            url = f"https://{host}/search/?data={urllib.parse.quote(json.dumps(_BEESITE_QUERY))}"
            r = _guarded_get(url, headers=HEADERS, timeout=30)
            if r.status_code != 200:
                print(f"  [BeeSite/{company}] HTTP {r.status_code}")
                continue
            items = ((r.json().get("SearchResult") or {}).get("SearchResultItems") or [])
            picked = [it.get("MatchedObjectDescriptor") or {} for it in items
                      if _BEESITE_STUDENT.search(json.dumps(it.get("MatchedObjectDescriptor") or {},
                                                            ensure_ascii=False))]
            n = 0
            to_read = set(_pages_to_read(company, [(d.get("PositionURI") or "").strip() for d in picked], _BEESITE_CAP))
            for d in picked:
                title = (d.get("PositionTitle") or "").strip()
                uri = (d.get("PositionURI") or "").strip()
                if not title or not uri or uri not in to_read:
                    continue
                loc = d.get("PositionLocation") or {}
                if isinstance(loc, list):
                    loc = loc[0] if loc else {}
                city = (loc.get("CityName") if isinstance(loc, dict) else "") or default_city
                level = d.get("CareerLevel") or {}
                level = level.get("Name", "") if isinstance(level, dict) else str(level)
                desc = f"{title}\nCareer level: {level}\n{_page_text(uri)}"
                out.append(job(title=title, company=company, location=city, url=uri,
                               source=company, description=desc,
                               posted_at=str(d.get("PublicationStartDate") or "")))
                PAGE_OF_ROW[out[-1]["id"]] = _page_id(uri)
                n += 1
            print(f"  [BeeSite/{company}] {n} student roles of {len(items)} postings")
            time.sleep(0.5)
        except Exception as e:
            print(f"  [BeeSite/{company}] failed: {e}")
    return out


# -- service.bund.de RSS - every federal agency in Bonn, plus Interamt imports -
# The federal job portal re-imports Interamt ads and exposes a server-rendered
# search with an RSS switch. One feed per keyword, 30 km around Bonn, covers
# BSI, BfArM, Bundesnetzagentur, BaFin, ITZBund, BMZ, BLE, BIBB, DFG, DW and
# more. Verified live 2026-09-03: a "Werkstudentinnen / Werkstudenten (w/m/d)
# BSI-2026-092" ad sat at the top of the feed.
_BUND_RSS = ("https://www.service.bund.de/Content/DE/Stellen/Suche/Formular.html"
             "?nn=4642046&view=processForm&resultsPerPage=100&sortOrder=dateOfIssue_dt+desc"
             "&city_zipcode=Bonn&ambit_distance=30&templateQueryString={q}&jobsrss=true")
_BUND_QUERIES = ("Werkstudent", "Studentische Hilfskraft", "Praktikum Informatik",
                 "Teilzeit Informatik", "Data")
_BUND_CAP = 30
_BUND_EMP = re.compile(r"Arbeitgeber:?\s*(.+?)(?:\s{2,}|\||Ort:|$)", re.S)
_BUND_ORT = re.compile(r"Ort:?\s*(.+?)(?:\s{2,}|\||Bewerbungsfrist|$)", re.S)


def _bund_items(xml: str) -> list[dict]:
    """Parse the RSS body into {title, link, desc} dicts (pure, testable)."""
    import html as _h
    out = []
    for item in re.findall(r"<item>(.*?)</item>", xml, re.S):
        link = re.search(r"<link>(.*?)</link>", item, re.S)
        title = re.search(r"<title>(.*?)</title>", item, re.S)
        desc = re.search(r"<description>(.*?)</description>", item, re.S)
        if not link or not title:
            continue
        raw = _h.unescape(desc.group(1)) if desc else ""
        out.append({
            "title": _h.unescape(title.group(1)).strip(),
            "link": link.group(1).strip(),
            "desc": _h.unescape(re.sub(r"<[^>]+>", " ", raw)).strip(),
        })
    return out


# 2026-12-11: every one of the 60 requests of the 12 runs of 10 to 11 December
# answered HTTP 404 (five searches a run, about 135 requests a day), and the
# source has given no row since 13 November. The first 404 now ends the source
# for the run: one request a run until the search address is repaired by hand.
# JOBHUNTER_BUND_STOP_ON_404=off asks all five searches, as before.
def bund_stop_on_404() -> bool:
    return os.environ.get("JOBHUNTER_BUND_STOP_ON_404", "on").strip().lower() != "off"


def scrape_bund_rss() -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    fetched = 0
    why = _robots.blocked_by(_BUND_RSS.format(q="Werkstudent"))
    if why:
        # robots.txt: "Disallow: /Content/DE/Stellen/Suche/" (checked 2026-11-13)
        print(f"  [service.bund.de] robots.txt disallows the job search ({why}) \u2014 source off")
        return out
    for q in _BUND_QUERIES:
        try:
            r = _guarded_get(_BUND_RSS.format(q=q.replace(" ", "+")), headers=HEADERS, timeout=30)
            if r.status_code != 200:
                print(f"  [service.bund.de] '{q}' HTTP {r.status_code}")
                if r.status_code == 404 and bund_stop_on_404():
                    print("  [service.bund.de] search address answers 404; no federal postings since 13 Nov; "
                          "repair by hand")
                    break
                continue
            for it in _bund_items(r.text):
                if it["link"] in seen:
                    continue
                seen.add(it["link"])
                emp = _BUND_EMP.search(it["desc"])
                ort = _BUND_ORT.search(it["desc"])
                company = (emp.group(1).strip() if emp else "Bund (service.bund.de)")[:80]
                city = (ort.group(1).strip() if ort else "Bonn")[:60]
                body = ""
                if fetched < _BUND_CAP:
                    body = _page_text(it["link"])
                    fetched += 1
                out.append(job(title=it["title"], company=company, location=city,
                               url=it["link"], source="BundDE",
                               description=f"{it['desc']}\n{body}"))
            time.sleep(0.5)
        except Exception as e:
            print(f"  [service.bund.de] '{q}' failed: {e}")
    print(f"  [service.bund.de] {len(out)} federal postings within 30 km of Bonn")
    return out


# -- Universitätsklinikum Bonn - WordPress REST -------------------------------
# The UKB careers site is WordPress with the standard REST API left open:
# /wp-json/wp/v2/jobs lists every posting (49 at verification, incl. several
# Studentische/Wissenschaftliche Hilfskraft roles). The list carries no body,
# so the ad page is fetched for the student-looking ones only.
_UKB_API = "https://karriereamukb.de/wp-json/wp/v2/jobs"
_UKB_STUDENT = re.compile(r"werkstudent|studentische|hilfskraft|hiwi\b|praktik|teilzeit|aushilfe",
                          re.IGNORECASE)
_UKB_CAP = 20


def scrape_ukb() -> list[dict]:
    import html as _h
    out: list[dict] = []
    try:
        r = _guarded_get(_UKB_API, params={"per_page": 100}, headers=HEADERS, timeout=30)
        if r.status_code != 200:
            print(f"  [UKB] HTTP {r.status_code}")
            return []
        rows = r.json()
        for x in rows:
            title = _h.unescape(re.sub(r"<[^>]+>", "", (x.get("title") or {}).get("rendered", ""))).strip()
            link = (x.get("link") or "").strip()
            if not title or not link or not _UKB_STUDENT.search(title):
                continue
            if len(out) >= _UKB_CAP:
                break
            out.append(job(title=title, company="Universitätsklinikum Bonn", location="Bonn",
                           url=link, source="UKB", description=_page_text(link) or title,
                           posted_at=str(x.get("date") or "")))
        print(f"  [UKB] {len(out)} student roles of {len(rows)} postings")
    except Exception as e:
        print(f"  [UKB] failed: {e}")
    return out


# -- rhenag Rheinische Energie - job list embedded in the page ----------------
# karriere.rhenag.de renders its whole job list into a data-pages attribute as
# entity-escaped JSON ({title, uriPathSegment, jobDetailPageTags, date}). At
# verification: 45 postings, 9 Werkstudent incl. "KI & Innovation" and
# "Digitalisierung & Projektmanagement" (Köln). The detail-URL prefix is
# discovered from a real anchor on the page so a routing change cannot
# silently produce dead links.
_RHENAG_URL = "https://karriere.rhenag.de/"
_RHENAG_STUDENT = re.compile(r"werkstud|praktik|studentische|teilzeit", re.IGNORECASE)


def scrape_rhenag() -> list[dict]:
    import html as _h
    out: list[dict] = []
    try:
        r = _guarded_get(_RHENAG_URL, headers=HEADERS, timeout=30)
        m = re.search(r'data-pages="([^"]+)"', r.text)
        if r.status_code != 200 or not m:
            print(f"  [rhenag] HTTP {r.status_code} \u2014 data-pages attribute not found")
            return []
        rows = json.loads(_h.unescape(m.group(1)))
        picked = [x for x in rows if _RHENAG_STUDENT.search(
            f"{x.get('title', '')} {x.get('jobDetailPageTags', '')}")]
        for x in picked:
            seg = x.get("uriPathSegment") or ""
            title = (x.get("title") or "").strip()
            if not seg or not title:
                continue
            hit = re.search(r'href="([^"]*' + re.escape(seg) + r'[^"]*)"', r.text)
            url = hit.group(1) if hit else f"{_RHENAG_URL}{seg}"
            if url.startswith("/"):
                url = "https://karriere.rhenag.de" + url
            tags = x.get("jobDetailPageTags") or ""
            city = next((t for t in tags.split(",") if t.strip() and "studier" not in t.lower()), "Köln")
            posted = ((x.get("date") or {}).get("date") if isinstance(x.get("date"), dict) else "") or ""
            out.append(job(title=title, company="rhenag Rheinische Energie", location=city.strip(),
                           url=url, source="rhenag", description=_page_text(url) or f"{title}\n{tags}",
                           posted_at=str(posted)[:10]))
        print(f"  [rhenag] {len(out)} student roles of {len(rows)} postings")
    except Exception as e:
        print(f"  [rhenag] failed: {e}")
    return out


# -- Deutsche Bahn - db.jobs search JSON --------------------------------------
# db.jobs exposes its search as JSON (view=json). The result is a list of
# postings with jobId, jobTitleInternational, locations (a stringified list)
# and pubExternalDate. Only rows located in the Bonn belt are kept; the
# detail page is fetched for the description.
_DB_API = "https://db.jobs/service/search/de-de/6561052"
# "Studentische Hilfskraft" makes db.jobs answer with HTML instead of JSON every
# run (the two-word query trips its search), so it is left out.
_DB_QUERIES = ("Werkstudent", "Praktikum Informatik")
_DB_BELT = re.compile(r"Köln|Koeln|Bonn|Düsseldorf|Duesseldorf|Koblenz|Neuss|Leverkusen|Siegburg|Troisdorf",
                      re.IGNORECASE)
_DB_CAP = 20


def _db_date(v) -> str:
    """db.jobs ships epoch milliseconds as a string; the pipeline wants ISO."""
    try:
        from datetime import datetime, timezone
        return datetime.fromtimestamp(int(v) / 1000, tz=timezone.utc).date().isoformat()
    except Exception:
        return ""


def scrape_db_jobs() -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for q in _DB_QUERIES:
        try:
            r = _guarded_get(_DB_API, params={"qli": "true", "query": q, "pageNum": 0,
                                              "itemsPerPage": 200, "view": "json"},
                             headers=HEADERS, timeout=30)
            if r.status_code != 200:
                continue
            rows = r.json() or []
            if not isinstance(rows, list):
                continue
            for x in rows:
                jid = str(x.get("jobId") or "")
                if not jid or jid in seen or not _DB_BELT.search(str(x.get("locations") or "")):
                    continue
                seen.add(jid)
                title = (x.get("jobTitleInternational") or x.get("title") or x.get("jobTitle") or "").strip()
                if not title:
                    continue
                target = str(x.get("target") or "")
                # target is a site-relative path ("/de-de/Suche/..."); the id-only
                # form is the fallback when it is missing.
                url = (target if target.startswith("http")
                       else "https://db.jobs" + target if target.startswith("/")
                       else f"https://db.jobs/de-de/jobs/{jid}")
                loc = re.sub(r"[\[\]']", "", str(x.get("locations") or "")).strip() or "Köln"
                if len(out) >= _DB_CAP:
                    break
                out.append(job(title=title, company="Deutsche Bahn", location=loc, url=url,
                               source="DeutscheBahn", description=_page_text(url) or title,
                               posted_at=_db_date(x.get("pubExternalDate"))))
            time.sleep(0.5)
        except Exception as e:
            # One query returning HTML (or nothing) must not discard the others.
            print(f"  [DB] '{q}' failed: {e}")
    print(f"  [DB] {len(out)} Bonn-belt student postings")
    return out


# -- Main entry point -----------------------------------------------------------

# -- Internship watchlist ------------------------------------------------------
# Employers whose internship programmes matter and that no other source reads
# directly (added 2026-11-11). Until now Google, Apple and SAP reached the
# pipeline only if a LinkedIn or Indeed search happened to return them, and
# Forschungszentrum Jülich not at all. Each entry is the employer's own career
# page, read once per run. WATCHLIST_STATUS records, per employer, whether the
# page could be read and how many rows it listed, so main.py can say so in the
# digest: a page that fails is named the same day.
#
# Tried and left out because the public page carries no job rows without a
# browser: Microsoft, Meta, DeepMind, Max Planck (mpg.de/jobboard), DFKI (403)
# and the Helmholtz portal. Their postings still arrive through LinkedIn.
WATCHLIST_STATUS: dict[str, dict] = {}
_WL_STUDENT = re.compile(
    r"\bintern(?:ship|s)?\b|praktik|praxissemester|student|hilfskr|\bhiwi\b|trainee",
    re.IGNORECASE)
_WL_CAP = 30            # ad pages fetched per employer and run
_WL_GOOGLE = ("https://www.google.com/about/careers/applications/jobs/results/"
              "?location=Germany&employment_type=INTERN")
_WL_APPLE = "https://jobs.apple.com/de-de/search?location=germany-DEU&team=internships-STDNT-INTRN"
_WL_SAP = "https://careers.sap.com/search/?q={q}&locationsearch=germany&startrow={start}"
_WL_FZJ = "https://www.fz-juelich.de/de/karriere/stellenangebote"
# The page lists about 25 jobs; the RSS feed all of them (97 on 2026-11-13),
# with the same recruiting.fz-juelich.de links, so known jobs keep their ids.
_WL_FZJ_RSS = ("https://www.fz-juelich.de/++api++/@@rss?portal_type=Joboffer"
               "&path=/Plone/de/karriere/stellenangebote")
# ESO in Garching (2026-12-28): paid internships in engineering and software for
# students at universities in its member states, in English, on no job board. The
# list is one table on the start page; Chile is on it too.
_WL_ESO = "https://recruitment.eso.org/"
# RWTH Aachen's own job list (2026-12-28), the 50 latest on one page with title, subject,
# institute and deadline. Its chairs look here for student assistants, some of them in
# English (an LLM assistant for exam preparation at the Chair of AI Methodology), and none
# of it stands on the student boards or in the open index. robots.txt allows everything.
_WL_RWTH = "https://www.rwth-aachen.de/cms/root/wir/karriere/~buym/rwth-jobportal/?lidx=1"
_WL_DE_MONTHS = {"jan": 1, "feb": 2, "mär": 3, "mrz": 3, "apr": 4, "mai": 5, "jun": 6,
                 "jul": 7, "aug": 8, "sep": 9, "okt": 10, "nov": 11, "dez": 12}


def _wl_get(url: str) -> str:
    r = _guarded_get(url, headers=HEADERS, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    return r.text


def _wl_slug(title: str) -> str:
    return re.sub(r" +", "-", re.sub(r"[^a-z0-9 ]", "", title.lower()).strip())


def _wl_google_rows(text: str) -> list[dict]:
    slugs = list(dict.fromkeys(re.findall(r"jobs/results/(\d{10,}-[a-z0-9-]+)", text)))
    titles = [_html.unescape(t).strip() for t in re.findall(r"<h3[^>]*>([^<]+)</h3>", text)]
    rows = []
    for slug in slugs:
        tail = slug.split("-", 1)[1]
        title = next((t for t in titles if _wl_slug(t) == tail), tail.replace("-", " ").title())
        rows.append({"title": title, "location": "Germany", "posted": "",
                     "url": "https://www.google.com/about/careers/applications/jobs/results/" + slug})
    return rows


def _wl_apple_date(s: str) -> str:
    m = re.match(r"\s*(\d{1,2})\.\s*([A-Za-zä]{3})\w*\.?\s*(\d{4})", s or "")
    mon = _WL_DE_MONTHS.get(m.group(2).lower()) if m else None
    return f"{m.group(3)}-{mon:02d}-{int(m.group(1)):02d}" if mon else ""


def _wl_apple_rows(text: str) -> list[dict]:
    rows, seen = [], set()
    for m in re.finditer(r'<h3><a[^>]+href="(/de-de/details/[^"?]+)[^"]*"[^>]*>([^<]+)</a></h3>', text):
        path, title = m.group(1), _html.unescape(m.group(2)).strip()
        if path in seen:
            continue
        seen.add(path)
        block = text[m.end():m.end() + 900]
        d = re.search(r'class="job-posted-date"[^>]*>([^<]+)<', block)
        c = re.search(r'id="search-store-name-container-\d+"[^>]*>([^<]+)<', block)
        rows.append({"title": title, "url": "https://jobs.apple.com" + path,
                     "location": (_html.unescape(c.group(1)).strip() + ", Germany") if c else "Germany",
                     "posted": _wl_apple_date(d.group(1)) if d else ""})
    return rows


def _wl_apple_body(url: str) -> str:
    """Apple's ad page is rendered in the browser; the ad text sits in an
    escaped JSON blob between "jobSummary" and "internalDetails"."""
    try:
        t = _wl_get(url)
    except Exception:
        return ""
    i = t.find("jobSummary")
    j = t.find("internalDetails", i)
    if i < 0 or j < 0:
        return ""
    chunk = t[i + len("jobSummary"):j]
    chunk = re.sub(r'\\+"\w+\\+":', "\n", chunk)      # \"description\": -> newline
    chunk = re.sub(r"\\+n", "\n", chunk)
    chunk = re.sub(r"\\+u[0-9a-fA-F]{4}", " ", chunk)
    chunk = chunk.replace("\\", "").replace('"', " ")
    return re.sub(r"[ \t]+", " ", chunk).strip(" :,\n")[:6000]


def _wl_sap_rows(text: str) -> list[dict]:
    rows = []
    for block in text.split('<tr class="data-row">')[1:]:
        a = re.search(r'<a href="(/job/[^"]+)" class="jobTitle-link">([^<]+)</a>', block)
        if not a:
            continue
        loc = re.search(r'<span class="jobLocation">\s*([^<]+?)\s*</span>', block)
        rows.append({"title": _html.unescape(a.group(2)).strip(),
                     "url": "https://careers.sap.com" + a.group(1),
                     "location": _html.unescape(loc.group(1)).strip() if loc else "Germany",
                     "posted": ""})
    return rows


def _wl_fzj_rows(text: str) -> list[dict]:
    rows, seen = [], set()
    for m in re.finditer(r'"description":"(https:[^"]*recruiting\.fz-juelich\.de[^"]*)"', text):
        t = re.search(r'"title":"((?:[^"\\]|\\.)*)"', text[m.end():m.end() + 800])
        if not t:
            continue
        try:
            url = json.loads('"' + m.group(1) + '"')
            if url in seen:             # the page embeds every row twice
                continue
            seen.add(url)
            rows.append({"title": json.loads('"' + t.group(1) + '"').strip(),
                         "url": url, "location": "Jülich", "posted": ""})
        except Exception:
            continue
    return rows


def _wl_google() -> list[dict]:
    return _wl_google_rows(_wl_get(_WL_GOOGLE))


def _wl_apple() -> list[dict]:
    rows: list[dict] = []
    for page in (1, 2, 3):
        got = _wl_apple_rows(_wl_get(_WL_APPLE + (f"&page={page}" if page > 1 else "")))
        new = [r for r in got if r["url"] not in {x["url"] for x in rows}]
        rows.extend(new)
        if len(new) < 20:
            break
    return rows


def _wl_sap() -> list[dict]:
    rows: dict[str, dict] = {}
    for q in ("intern", "praktikum"):
        for start in (0, 25, 50, 75):
            got = _wl_sap_rows(_wl_get(_WL_SAP.format(q=q, start=start)))
            for r in got:
                rows.setdefault(r["url"], r)
            if len(got) < 25:
                break
    return list(rows.values())


def _wl_fzj_rss_rows(content: bytes) -> list[dict]:
    import xml.etree.ElementTree as ET
    rows = []
    for it in ET.fromstring(content).iter("item"):
        title = (it.findtext("title") or "").strip()
        ad = (it.findtext("description") or "").strip()
        url = ad if ad.startswith("http") else (it.findtext("link") or "").strip()
        if title and url:
            rows.append({"title": title, "url": url, "location": "Jülich",
                         "posted": _rss_date(it.findtext("pubDate") or "")})
    return rows


def _wl_fzj() -> list[dict]:
    try:
        r = _guarded_get(_WL_FZJ_RSS, headers=HEADERS, timeout=30)
        if r.status_code == 200:
            rows = _wl_fzj_rss_rows(r.content)
            if rows:
                return rows
    except Exception:
        pass
    return _wl_fzj_rows(_wl_get(_WL_FZJ))


def _wl_eso_rows(text: str) -> list[dict]:
    rows = []
    for tr in re.findall(r"<tr>(.*?)</tr>", text, re.S):
        a = re.search(r'<a href="(/jobs/[^"]+)" class="jobs">(.*?)</a>', tr, re.S)
        if not a:
            continue
        cells = [_html.unescape(re.sub(r"<[^>]+>", " ", c)).strip() for c in re.findall(r"<td>(.*?)</td>", tr, re.S)]
        place = cells[3] if len(cells) > 3 else ""
        rows.append({"title": re.sub(r"\s+", " ", _html.unescape(a.group(2))).strip(),
                     "url": urllib.parse.urljoin(_WL_ESO, a.group(1)),
                     # Every place but Garching is in Chile (Santiago, Vitacura, Paranal, La Silla).
                     "location": "Garching, Germany" if "garching" in place.lower() or not place
                                 else f"{place}, Chile",
                     "posted": ""})
    return rows


def _wl_eso() -> list[dict]:
    return _wl_eso_rows(_wl_get(_WL_ESO))


def _wl_rwth_rows(text: str) -> list[dict]:
    rows = []
    for tr in re.findall(r"<tr>(.*?)</tr>", text, re.S):
        a = re.search(r'<a href="(/go/id/[^"]+/file/V\d+[^"]*)"[^>]*>(.*?)</a>(.*?)</td>', tr, re.S)
        if not a:
            continue
        title, about = (re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", part))).strip()
                        for part in (a.group(2), a.group(3)))
        title = re.sub(r"\s*\[V\d+\]$", "", title)
        title = re.sub(r"\s*\(in German only\)$", "", title)
        # "Research Assistant with a bachelor's degree" is the English name of the job of an
        # enrolled Master's student (wissenschaftliche Hilfskraft), not of a staff scientist.
        if re.search(r"assistant with an? bachelor", title, re.IGNORECASE):
            title += " (student job)"
        about = about.split("[published")[0].strip()
        rows.append({"title": f"{title} - {about}" if about else title,
                     "url": urllib.parse.urljoin(_WL_RWTH, a.group(1)),
                     "location": "Aachen, Germany",
                     # The list holds open jobs only, up to about four weeks old. With its date a
                     # job would be dropped as old on the first read; the page names the deadline.
                     "posted": ""})
    return rows


def _wl_rwth() -> list[dict]:
    return _wl_rwth_rows(_wl_get(_WL_RWTH))


_WATCHLIST = (
    ("Google", _WL_GOOGLE, _wl_google, None),
    ("Apple", _WL_APPLE, _wl_apple, _wl_apple_body),
    ("SAP", "https://careers.sap.com/search/?q=intern&locationsearch=germany", _wl_sap, None),
    ("Forschungszentrum Jülich", _WL_FZJ, _wl_fzj, None),
    ("ESO", _WL_ESO, _wl_eso, None),
    ("RWTH Aachen University", _WL_RWTH, _wl_rwth, None),
)


def scrape_internship_watchlist() -> list[dict]:
    out: list[dict] = []
    WATCHLIST_STATUS.clear()
    for name, url, fetch, fetch_body in _WATCHLIST:
        try:
            rows = fetch()
            if not rows:
                # An employer page with no rows at all is a layout change, not
                # a quiet day: every one of these lists jobs all year.
                raise RuntimeError("page read but no job rows found")
            picked = sorted((r for r in rows if _WL_STUDENT.search(r["title"])),
                            key=lambda r: make_id(r["url"], r["title"], name) in KNOWN_JOB_IDS)[:_WL_CAP]
            for r in picked:
                known = make_id(r["url"], r["title"], name) in KNOWN_JOB_IDS
                body = "" if known else (fetch_body or _page_text)(r["url"])
                out.append(job(title=r["title"], company=name, location=r["location"],
                               url=r["url"], source="Watchlist",
                               description=body or r["title"], posted_at=r["posted"]))
            WATCHLIST_STATUS[name] = {"ok": True, "listed": len(rows), "kept": len(picked), "url": url}
            print(f"  [Watchlist] {name}: {len(picked)} student roles of {len(rows)} listed")
        except Exception as e:
            WATCHLIST_STATUS[name] = {"ok": False, "error": str(e)[:80] or type(e).__name__, "url": url}
            print(f"  [Watchlist] {name} failed: {e}")
    return out


def scrape_all() -> list[dict]:
    print("Scraping all sources...")
    _robots.reset()
    PAGES_BEFORE.clear()
    PAGES_EMPTY.clear()
    PAGE_OF_ROW.clear()
    with _BODY_LOCK:
        _BODY_OUTCOMES.clear()
        _TEXT_REFUSED.clear()
    TEXT_FETCH_REPORT.clear()
    _wd_run_reset()           # refusals and Workday lists are this run's alone (2026-12-09)
    all_jobs: list[dict] = []

    scrapers_in_order = [
        scrape_jobspy,             # LinkedIn + Indeed (Indeed alone when scrape_linkedin runs)
        scrape_linkedin,           # LinkedIn in one paced lane (2026-11-17)
        scrape_arbeitnow,          # Free JSON API - English jobs, Germany-focused
        scrape_remotive,           # Free JSON API - remote jobs worldwide
        scrape_jobicy,             # Free JSON API - remote jobs open to Germany/Europe
        # HN-Hiring DISABLED - produced dead links and unparseable rows.
        # The function is kept defined in case we want it back with cleaning.
        # scrape_hn_who_is_hiring,
        scrape_arbeitsagentur,     # Official German employment agency API
        scrape_open_index,         # freehire.me - employers' own pages on 187 systems, and boards (2026-12-27)
        scrape_student_board,      # workingstudentjobs.de - student jobs in English (2026-12-27)
        scrape_entry_list,         # an open list of 240 employers' entry jobs, one file (2026-12-28)
        scrape_stellenwerk,        # Uni Bonn + H-BRS + Köln + Düsseldorf student boards
        scrape_research_institutes,  # Fraunhofer (IAIS/FKIE) + DLR student roles
        scrape_research_feeds,     # Helmholtz job XML + Max Planck RSS (2026-11-13)
        scrape_internship_watchlist,  # Google, Apple, SAP, FZ Jülich career pages
        scrape_bwi,                # BWI GmbH - Bundeswehr IT, Bonn/Meckenheim
        scrape_igus,               # igus Köln - JSON API, full ad text inline
        scrape_rewe,               # REWE Group Köln - JSON search API
        scrape_dvinci,             # Generali/RheinEnergie/DER Touristik/REWE digital
        scrape_unibonn,            # Uni Bonn SHK/HiWi page
        scrape_csb,                # Zurich/Bayer/DEUTZ/HDI/NRW.BANK/Stadt Köln - SuccessFactors CSB
        scrape_eon,                # E.ON - jobs.eon.com sitemap + JSON-LD (2026-11-13)
        scrape_beesite,            # GIZ/LVR/BaFin/BARMER - BeeSite JSON
        scrape_bund_rss,           # service.bund.de - federal Bonn agencies + Interamt imports
        scrape_ukb,                # Universitätsklinikum Bonn - WordPress REST
        scrape_rhenag,             # rhenag Köln - embedded job JSON (Werkstudent KI & Innovation)
        scrape_db_jobs,            # Deutsche Bahn - db.jobs search JSON, belt-filtered
        scrape_amazon,             # Amazon Jobs API (Germany filter at API level)
        scrape_personio,           # German Mittelstand + AI startups (20 companies)
        scrape_smartrecruiters,    # Bosch, Continental, Visa, Roland Berger
        # Before the reader below since 2026-12-28: after its 43 employers Workday refused
        # these three at the first request on the mornings of 22, 23, 25, 26 and 27 December,
        # and they are the nearest to Bonn.
        scrape_workday,            # Debeka, CompuGroup Medical, Covestro
        scrape_workday_cxs,        # NVIDIA, Adobe, Salesforce, AstraZeneca, Pfizer, Sanofi, Intel, Philips, etc. (15 tenants)
        scrape_workday_cxs_fulltime,  # the same tenants, entry-level full-time searches (own time budget)
        scrape_adzuna,             # Aggregator - Mercedes, BMW, Allianz, DB, P&G, Unilever, etc. (needs ADZUNA_APP_ID/KEY)
        # scrape_successfactors DISABLED 2026-08-16 - silent zero.
        # career4.successfactors.com/career?company=X&resultType=XML now returns
        # a ~3.5KB HTML error page with HTTP 200 for ALL SEVEN configured
        # companies (volkswagen, adidas, porsche, henkel, munichre, tuigroup,
        # eon-energy), verified individually. The parser finds no rows and
        # reports success, so it has been costing scrape time for nothing.
        # These employers moved to SuccessFactors Career Site Builder, which
        # serves {host}/search/?q= plus a real sitemap.xml - a different
        # scraper, not a URL swap. The RMK-style pattern in
        # scrape_research_institutes is the closest working template.
        # scrape_successfactors,   # VW, Adidas, Porsche, etc.
        scrape_greenhouse,         # Zalando, DeepL, Delivery Hero, 108 companies
        scrape_lever,              # Mistral, Qonto, MoonPay, Neon, TrustYou, Nuri
        scrape_ashby,              # Perplexity, Deepgram, Ramp, Supabase, Linear, etc.
        scrape_recruitee,          # Limehome and other EU startups
        scrape_employer_feeds,     # Workable, Teamtailor, Breezy employers (2026-11-13)
        scrape_germantechjobs,     # germantechjobs.de RSS - German tech aggregator
        scrape_remote_eu_boards,   # WorkingNomads + WeWorkRemotely (remote-EU, location-filtered)
        scrape_linkedin_guest,     # LinkedIn guest API - server-side entry-level filter
        # scrape_hiringcafe DISABLED 2026-09-04 - hiringcafe.com now sits behind a
        # Cloudflare challenge (homepage HTTP 403 "Just a moment..."), so the
        # buildId bootstrap can never succeed. The dead-source alarm caught it
        # after three zero runs (median 490). Same rule as StepStone: no bot-
        # evasion in a public repo, so it stays off until the block is gone.
        # scrape_hiringcafe,       # hiring.cafe - 40+ ATS platforms
        scrape_absolventa,         # Absolventa - German graduate/trainee board
        scrape_getinit,            # get-in-IT - German entry-level IT board
        scrape_xing,               # XING GraphQL - German SME / recruiter-native market
        scrape_berlinstartupjobs,  # berlinstartupjobs.com RSS (best-effort, Cloudflare-intermittent)
        scrape_join,               # join.com (best-effort, no confirmed public endpoint)
        scrape_company_pages,      # Generic German company pages (restored, noisy but attempted)
        scrape_brave_search,       # Brave web search API
        scrape_claude_web_search,  # web search through the Claude API, until 2026-12-13 (web_search.py)
        # scrape_web_search OFF since 2026-11-19 (owner's word): the
        # duckduckgo_search library sends these searches to bing.com/search,
        # which robots.txt disallows for every user agent, and its requests
        # bypass _guarded_get, so the robots rule was never applied to them.
        # The Brave API source above runs the same 24 queries (24 of 24
        # answered in every run that week). Name in main._RETIRED_SOURCES.
        # scrape_web_search,       # DuckDuckGo / Bing web search
    ]

    # LinkedIn is asked by ONE lane. With the paced lane on, python-jobspy
    # runs for Indeed alone and the guest lane stays off; with
    # JOBHUNTER_LINKEDIN_LANE=legacy it is the other way round.
    if linkedin_lane_on():
        scrapers_in_order = [scrape_indeed if s is scrape_jobspy else s
                             for s in scrapers_in_order if s is not scrape_linkedin_guest]
    else:
        scrapers_in_order = [s for s in scrapers_in_order if s is not scrape_linkedin]
    # Sources left out on purpose (2026-12-04, source_cadence.py): Brave while it
    # is switched off, and the slow sources until their hours have passed. They
    # are not called at all, and the run says why.
    import source_cadence
    try:
        source_cadence.begin()
        skip = source_cadence.plan([s.__name__ for s in scrapers_in_order], brave_max_queries=_BRAVE_MAX_QUERIES)
    except Exception as e:                   # a refinement: on any fault every source is asked
        print(f"  [Plan] could not work out which sources to leave out ({type(e).__name__}): all are asked")
        skip = {}
        source_cadence.SKIPPED.clear()
    scrapers_in_order = [s for s in scrapers_in_order if s.__name__ not in skip]
    _ABANDONED.clear()
    with _BOARDS_LOCK:
        _BOARDS_READ.clear()

    # Start the deliberately-slow, self-throttling sources first so their wait
    # overlaps the sequential ATS scraping instead of adding to it.
    background = []
    for scraper in scrapers_in_order:
        if scraper.__name__ in _BACKGROUND_SCRAPERS:
            background.append(_start_scraper(scraper))
            print(f"  [{scraper.__name__}] started in background")

    for scraper in [s for s in scrapers_in_order if s.__name__ not in _BACKGROUND_SCRAPERS]:
        t0 = time.time()
        jobs, timed_out = _run_scraper_guarded(scraper)
        if not timed_out:
            _boards_done(scraper.__name__)       # its result is taken: its boards were read
            try:
                source_cadence.done(scraper.__name__)   # a slow source read in time waits its hours again
            except Exception:
                pass
        if timed_out:
            print(f"  [{scraper.__name__}] TIMED OUT after {SCRAPER_TIMEOUT_SECONDS}s "
                  f"\u2014 abandoned, continuing with the other sources")
        all_jobs.extend(jobs)
        SCRAPER_TIMINGS[scraper.__name__] = round(time.time() - t0, 1)

    # Collect the background sources. They have had the whole sequential scrape
    # to run in, so most of the time they are already finished.
    for name, box, t in background:
        t0 = time.time()
        grace = BACKGROUND_JOIN_SECONDS
        if name == "scrape_linkedin":
            # The lane ends by itself after _LI_SECONDS. It is given that time
            # from ITS start plus five minutes for its last description
            # fetches, however short the other sources were: a lane cut off
            # here records nothing as read.
            grace = max(60.0, box["t0"] + _LI_SECONDS + 300 - t0)
        t.join(grace)
        SCRAPER_TIMINGS[name] = round(time.time() - t0, 1)
        if t.is_alive():
            # Salvage what the scraper accumulated instead of discarding it.
            # This exact gap produced three consecutive zero-LinkedIn runs:
            # the partial-results fix had been applied to the guarded path,
            # but scrape_jobspy runs on THIS path, which still threw away
            # everything on grace expiry. JobSpy enriches per query, so the
            # salvaged jobs already carry descriptions and filter normally.
            partial = _salvage_background(name)
            if partial:
                print(f"  [{name}] still running \u2014 salvaging {len(partial)} jobs "
                      f"collected so far instead of skipping the source"
                      + (f" (queries done: {jobspy_progress_line()})"
                         if name in ("scrape_jobspy", "scrape_indeed") else ""))
                all_jobs.extend(partial)
            else:
                print(f"  [{name}] still running after the grace period \u2014 skipped this run")
        elif box.get("failed") and not box["jobs"]:
            # It raised. What it had handed over before that is still real
            # jobs, and a lane that raised has recorded nothing as read.
            partial = list(_PARTIAL_BUFFERS.get(name, []))
            print(f"  [{name}] ended with an error: keeping the {len(partial)} jobs it had handed over")
            all_jobs.extend(partial)
        else:
            print(f"  [{name}] collected {len(box['jobs'])} jobs from background")
            all_jobs.extend(box["jobs"])

    # A non-background source that blew its timeout may also have finished.
    all_jobs.extend(_recover_late_scrapers())

    # Deduplicate by job id
    seen_ids: set[str] = set()
    unique: list[dict] = []
    for j in all_jobs:
        if j["id"] not in seen_ids:
            seen_ids.add(j["id"])
            unique.append(j)

    # Slowest scrapers first - this is what tells us where a long run actually
    # goes, and whether a scraper has started hanging rather than failing.
    slowest = sorted(SCRAPER_TIMINGS.items(), key=lambda x: -x[1])[:8]
    total = sum(SCRAPER_TIMINGS.values())
    print(f"Scrape timing: {total/60:.1f} min total | slowest: "
          + ", ".join(f"{n.replace('scrape_', '')} {s:.0f}s" for n, s in slowest))
    print(f"Total unique jobs from all sources: {len(unique)}")
    line = _robots.summary_line()
    if line:
        print(f"  [robots] {line}")
    return unique
