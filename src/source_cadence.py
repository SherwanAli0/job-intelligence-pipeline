"""
source_cadence.py - the sources a run leaves out on purpose, and when the
slow sources were last read (2026-12-04).

From 4 to 13 December 2026 a full run with an email starts every two hours
(the owner's decision of 4 December). Four sources cannot take a request that
often: Adzuna (its free key has daily and weekly limits), Remotive and Jobicy
(their owners ask not to be polled often, and Remotive's data is a day old
anyway) and the Workday company pages (scrape_workday_cxs and its full-time
variant, which already answer HTTP 429 every run). Each is read at most every
JOBHUNTER_SLOW_SOURCE_HOURS hours (default 10; 0 reads them every run). Brave
sends no request until JOBHUNTER_BRAVE_OFF_UNTIL (a Berlin date, inclusive,
default 2026-12-13), nor while BRAVE_MAX_QUERIES is negative.

A source left out on purpose is not called at all. SKIPPED names it for this
run; main.node_scrape passes the names to the dead-source checks, which leave
them out, and the run statistics list them under sources_skipped, so a pause
is never reported, or counted, as a dead source.

When each slow source was last read, and when each web-search group was last
searched (web_search.py), is kept in source_reads.json in the state bucket.
Like the search marks of sweep.py, node_persist saves this run's marks only
when the run delivered its email: a run whose results were thrown away has
read nothing, so the next run reads those sources again.
"""
from __future__ import annotations

import json
import math
import os
import threading
from datetime import date, datetime, timedelta, timezone

import storage

MARKS_FILE = "source_reads.json"
BRAVE_OFF_UNTIL_DEFAULT = date(2026, 12, 13)
SLOW_HOURS_DEFAULT = 10.0
# A run starts a minute or two earlier or later than the one ten hours before
# it. Without some slack a source due after exactly ten hours would wait for
# the run after that, twelve hours.
SLACK_HOURS = 0.5
FORGET_DAYS = 30

# The source name the rows carry -> the scrapers that read it. A source counts
# as read when every one of its scrapers that ran this time finished in time.
SLOW_SOURCES = {
    "Adzuna": ("scrape_adzuna",),
    "Remotive": ("scrape_remotive",),
    "Jobicy": ("scrape_jobicy",),
    "Workday-CXS": ("scrape_workday_cxs", "scrape_workday_cxs_fulltime"),
}
BRAVE_SOURCE, BRAVE_SCRAPER = "BraveSearch", "scrape_brave_search"

SKIPPED: dict[str, str] = {}        # source -> short reason, this run only

_lock = threading.Lock()
_marks: dict[str, datetime] = {}    # key -> time, from the file
_run_marks: dict[str, str] = {}     # key -> ISO time, this run (saved by node_persist)
_planned: dict[str, set] = {}       # slow source -> its scrapers that run this time
_done: set = set()                  # scrapers that finished in time this run
_run_start: datetime | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(when: datetime | None) -> datetime | None:
    """A time without a zone is taken as UTC."""
    if when is not None and when.tzinfo is None:
        return when.replace(tzinfo=timezone.utc)
    return when


def now_utc(now: datetime | None = None) -> datetime:
    return aware(now) or _utcnow()


def berlin(now: datetime | None = None) -> datetime:
    """The time in Berlin. Without the time-zone data, UTC+1: December is winter time."""
    when = now_utc(now)
    try:
        from zoneinfo import ZoneInfo
        return when.astimezone(ZoneInfo("Europe/Berlin"))
    except Exception:
        return when.astimezone(timezone(timedelta(hours=1)))


def berlin_today(now: datetime | None = None) -> date:
    return berlin(now).date()


def env_day(name: str, default: date) -> date:
    """A date switch (YYYY-MM-DD). Empty or not a date: the default."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return date.fromisoformat(raw)
    except ValueError:
        print(f"  [{name}] '{raw[:20]}' is not a date (YYYY-MM-DD): {default.isoformat()} is used")
        return default


def slow_hours() -> float:
    """JOBHUNTER_SLOW_SOURCE_HOURS: at most one read in so many hours; 0 reads every run."""
    raw = os.environ.get("JOBHUNTER_SLOW_SOURCE_HOURS", "").strip()
    if not raw:
        return SLOW_HOURS_DEFAULT
    try:
        hours = float(raw)
    except ValueError:
        return SLOW_HOURS_DEFAULT
    if not math.isfinite(hours):
        return SLOW_HOURS_DEFAULT
    return max(0.0, hours)


def brave_off(now: datetime | None = None, brave_max_queries: int = 0) -> str:
    """Why Brave sends no request in this run, or "" when it may."""
    if brave_max_queries < 0:
        return "BRAVE_MAX_QUERIES is negative"
    until = env_day("JOBHUNTER_BRAVE_OFF_UNTIL", BRAVE_OFF_UNTIL_DEFAULT)
    if berlin_today(now) <= until:
        return f"off until {until.isoformat()}"
    return ""


def _parse(value) -> datetime | None:
    try:
        return aware(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None


def reset() -> None:
    """Forget the last run's notes and marks (main.node_scrape, before the scrape)."""
    with _lock:
        _run_marks.clear()
        _planned.clear()
        _done.clear()
        SKIPPED.clear()


def begin(now: datetime | None = None) -> None:
    """Start of a run: read the marks and forget the last run's. Never raises:
    without the file every slow source is read, as before this module existed,
    and the web-search groups start from the first."""
    global _run_start
    marks: dict[str, datetime] = {}
    try:
        raw = storage.read_text(MARKS_FILE)
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        for key, value in data.items():
            when = _parse(value)
            if when is not None:                # one bad entry costs that entry only
                marks[str(key)] = when
    except Exception as e:
        print(f"  [Cadence] {MARKS_FILE} unreadable ({type(e).__name__}): every slow source "
              "is read this run, and the web-search groups start from the first")
        marks = {}
    reset()
    with _lock:
        _marks.clear()
        _marks.update(marks)
        _run_start = now_utc(now)


def last(key: str) -> datetime | None:
    with _lock:
        return _marks.get(key)


def mark(key: str, when: datetime | None = None) -> None:
    stamp = (aware(when) or _run_start or _utcnow()).isoformat(timespec="seconds")
    with _lock:
        _run_marks[key] = stamp


def run_marks() -> dict:
    with _lock:
        return dict(_run_marks)


def _hours_text(hours: float) -> str:
    return f"{hours:g}"


def plan(names, now: datetime | None = None, brave_max_queries: int = 0) -> dict:
    """The scrapers among `names` that this run leaves out on purpose, each with
    its reason. Notes the sources in SKIPPED."""
    now = now_utc(now)
    names = list(names)
    skip: dict[str, str] = {}
    why = brave_off(now, brave_max_queries)
    if why and BRAVE_SCRAPER in names:
        skip[BRAVE_SCRAPER] = why
        SKIPPED[BRAVE_SOURCE] = why
    hours = slow_hours()
    details = []
    for source, scrapers in SLOW_SOURCES.items():
        present = [s for s in scrapers if s in names]
        if not present:
            continue
        read = last(f"slow|{source}")
        ago = None if read is None else (now - read).total_seconds() / 3600.0
        # Never read, read long enough ago, or a mark from the future: read now.
        if hours <= 0 or ago is None or ago < 0 or ago >= hours - SLACK_HOURS:
            with _lock:
                _planned[source] = set(present)
            continue
        label = f"read every {_hours_text(hours)} h"
        for s in present:
            skip[s] = label
        SKIPPED[source] = label
        details.append(f"{source} (last read {ago:.1f} h ago)")
    if skip:
        print("[Plan] left out on purpose this run: "
              + "; ".join(f"{s} ({r})" for s, r in skip.items())
              + (f". Slow sources: {', '.join(details)}" if details else ""))
    return skip


def done(scraper: str) -> None:
    """`scraper` finished in time in this run. A slow source is marked read
    when every one of its scrapers that ran this time has finished."""
    finished = []
    with _lock:
        _done.add(scraper)
        for source, planned in _planned.items():
            if scraper in planned and planned <= _done:
                finished.append(source)
    for source in finished:
        mark(f"slow|{source}")


def note(skipped: dict) -> str:
    """The sources left out on purpose, for the email: "A, B (reason); C (reason)"."""
    by_reason: dict[str, list] = {}
    for source, reason in skipped.items():
        by_reason.setdefault(str(reason), []).append(str(source))
    return "; ".join(f"{', '.join(sorted(sources))} ({reason})" for reason, sources in by_reason.items())


def save(marks: dict) -> bool:
    """Merge this run's marks into the file; the later time of a key wins.
    Called by node_persist for a run that delivered. Never raises; returns
    whether the file was written. A file that exists but cannot be read is
    left alone, so the marks of earlier runs are not overwritten."""
    if not marks:
        return False
    try:
        raw = storage.read_text(MARKS_FILE)
    except Exception as e:
        print(f"  [Cadence] {MARKS_FILE} could not be read ({type(e).__name__}): "
              "this run's marks are not saved")
        return False
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    merged: dict[str, datetime] = {}
    for key, value in (data.items() if isinstance(data, dict) else ()):
        when = _parse(value)
        if when is not None:
            merged[str(key)] = when
    for key, value in marks.items():
        when = _parse(value)
        if when is not None and (key not in merged or when > merged[key]):
            merged[str(key)] = when
    if merged:
        # Keys no longer marked for a month leave the file (a renamed group).
        cutoff = max(merged.values()) - timedelta(days=FORGET_DAYS)
        merged = {k: v for k, v in merged.items() if v >= cutoff}
    try:
        storage.write_text(MARKS_FILE, json.dumps(
            {k: v.isoformat(timespec="seconds") for k, v in sorted(merged.items())}, indent=1))
        return True
    except Exception as e:
        print(f"  [Cadence] could not save {MARKS_FILE} ({type(e).__name__})")
        return False
