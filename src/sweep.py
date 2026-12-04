"""What each search has been read to its end.

A job board hands a search out in pages. A run that stops early (a block, a
time limit, the board's own result cap) has not seen the rest, and the next
run, asking only for the newest hours, does not see it either: the ad turns
up days later through some wider search, by then too old for the freshness
rule. That is how an ad was lost although the pipeline ran every day.

This module keeps, for every search, the time up to which it has been read
completely. The next run asks that search for everything since then, plus
slack, so a search that could not be finished keeps its place instead of
losing its tail. The marks are saved only by a run that delivered its
digest, like seen_jobs: a run whose results were thrown away has read
nothing.
"""
from __future__ import annotations

import json
import math
import threading
from datetime import datetime, timedelta, timezone

import storage

MARKS_FILE = "search_marks.json"
SLACK_HOURS = 2      # a board lists an ad some time after the ad's own stamp
MAX_HOURS = 168      # the widest window a search is ever asked for
FORGET_DAYS = 30     # a search that is no longer asked leaves the file

_lock = threading.Lock()
_marks: dict[str, dict] = {}       # key -> {"covered": iso, "asked": iso}, LinkedIn: "from", "pass",
                                   # "looked", "owed", "again", "turns" (see record)
_outcomes: dict[str, dict] = {}    # this run only
_run_start: datetime | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _aware(when: datetime | None) -> datetime | None:
    """A time without a zone is taken as UTC."""
    if when is not None and when.tzinfo is None:
        return when.replace(tzinfo=timezone.utc)
    return when


def begin(now: datetime | None = None) -> None:
    """Start of a run: read the marks and forget the last run's outcomes.
    Never raises: without the file every search is asked for its normal
    window, which is what happened before this module existed."""
    global _run_start
    marks: dict[str, dict] = {}
    try:
        raw = storage.read_text(MARKS_FILE)
        data = json.loads(raw) if raw else {}
        if isinstance(data, dict):
            marks = {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}
    except Exception as e:
        print(f"  [Sweep] search marks unreadable ({type(e).__name__}): normal windows this run")
    with _lock:
        _marks.clear()
        _marks.update(marks)
        _outcomes.clear()
        _run_start = _aware(now) or _now()


def run_start() -> datetime:
    return _run_start or _now()


def covered_until(key: str) -> datetime | None:
    """The time up to which `key` has been read completely, if known."""
    with _lock:
        return _parse((_marks.get(key) or {}).get("covered"))


# Numbers a scraper keeps with a mark (XING: the newest posting id it saw).
KEPT_NUMBERS = ("top_id",)


def mark_value(key: str, name: str):
    """A number kept with the mark of `key` by an earlier delivered run, or None."""
    with _lock:
        return (_marks.get(key) or {}).get(name)


def hours_unread(key: str, now: datetime | None = None) -> float:
    """Hours since `key` was last read completely; 0 for a search without a
    mark. Searches read in the same run share one mark, so they compare equal
    and a search that was cut short stands out."""
    covered = covered_until(key)
    if covered is None:
        return 0.0
    hours = ((_aware(now) or run_start()) - covered).total_seconds() / 3600.0
    return round(hours, 2) if math.isfinite(hours) and hours > 0 else 0.0


def window_hours(key: str, default_hours: int, now: datetime | None = None) -> int:
    """Hours to ask `key` for: everything since it was last read to its end,
    plus slack. The normal window when the search has no mark yet."""
    return _window_since(covered_until(key), default_hours, now)


def _window_since(since: datetime | None, default_hours, now: datetime | None) -> int:
    if since is None:
        return _hours(default_hours)
    hours = ((_aware(now) or run_start()) - since).total_seconds() / 3600.0
    if not math.isfinite(hours) or hours <= 0:
        return max(1, SLACK_HOURS)
    return int(min(MAX_HOURS, max(1, math.ceil(hours) + SLACK_HOURS)))


# A search that may give up what a read could not reach (the LinkedIn lists,
# 2026-12-01) keeps a second time with its mark: "from", the time its next
# read starts from. A list that a read could read only in part is asked next
# time for the hours since that read, not since its last complete read: asked
# for the longer stretch, it brought back the same first cards every read
# (LinkedIn's order is not by date) and never got further. "covered" keeps its
# meaning, so the age in the warning and main._board_standing do not change.
def _resume_from(mark: dict, start: datetime) -> datetime | None:
    covered = _parse(mark.get("covered"))
    if "from" in mark:
        begun = _parse(mark.get("from"))
    else:
        # A mark written before 2026-12-01. "asked" after "covered" means its
        # last read cut it short, and the reads from 30 November 13:30 to
        # 1 December 10:00 cut the lists short after 180 to 360 cards each:
        # that read read it in part.
        asked = _parse(mark.get("asked"))
        begun = asked if covered is not None and asked is not None and covered < asked < start else None
    times = [t for t in (covered, begun) if t is not None]
    return max(times) if times else None


def resume_from(key: str) -> datetime | None:
    """The time the next read of `key` starts from: its last complete read, or
    the start of a later read that read it in part and gave up the rest."""
    with _lock:
        mark = dict(_marks.get(key) or {})
    return _resume_from(mark, run_start())


def window_hours_from(key: str, default_hours: int, now: datetime | None = None) -> int:
    """Like window_hours, counted from resume_from(key)."""
    return _window_since(resume_from(key), default_hours, now)


# A search that a read could not finish and that may go on where it stopped
# (the LinkedIn keyword searches, 2026-12-01) keeps that point with its mark,
# in "pass": how many results were read ("read"), the start of the run that
# began this reading ("began") and the oldest time its window reached
# ("since"). The next read goes on from there, for the same stretch plus the
# hours since, instead of from the first page again: started again, such a
# search took the same first pages in every read that was too short to finish
# it, and never got further. Since 2026-12-04 a reading is gone on with once:
# that read reads the search's newest results first and the rest after, and
# only then does the search count as read (scrapers._li_going_on). A read that
# cuts it short again closes it ("looked" without "covered").
def _open_pass(mark: dict) -> tuple[int, datetime, datetime] | None:
    held = mark.get("pass")
    if not isinstance(held, dict):
        return None
    read, began, since = held.get("read"), _parse(held.get("began")), _parse(held.get("since"))
    if not isinstance(read, int) or isinstance(read, bool) or read <= 0 or began is None or since is None:
        return None
    covered = _parse(mark.get("covered"))
    if since >= began or (covered is not None and began < covered):
        return None                     # no reading that is still open
    return read, began, since


def open_pass(key: str, now: datetime | None = None) -> tuple[int, float, int] | None:
    """The reading of `key` an earlier delivered run left unfinished: (results
    read, hours since it began, hours from the oldest time of its window to
    now, rounded up). None if there is none or what is stored cannot be used."""
    with _lock:
        mark = dict(_marks.get(key) or {})
    held = _open_pass(mark)
    if held is None:
        return None
    read, began, since = held
    now = _aware(now) or run_start()
    age = (now - began).total_seconds() / 3600.0
    back = (now - since).total_seconds() / 3600.0
    if not (math.isfinite(age) and math.isfinite(back)) or age < 0 or back <= 0:
        return None
    return read, round(age, 2), int(math.ceil(back))


def _hours(value, fallback: int = 24) -> int:
    """A number of hours as an int from 1 to MAX_HOURS, whatever came in."""
    try:
        hours = int(value)
    except (TypeError, ValueError, OverflowError):
        hours = fallback
    return int(min(MAX_HOURS, max(1, hours)))


def record(key: str, complete: bool, asked_hours: int, why: str = "", **numbers) -> None:
    """Outcome of one search in this run. `complete` means: read as far as planned.
    `restart` (True or False, given only for a search that keeps "from"): True
    when the read gave up what it could not reach, so the next read starts from
    this run's start.
    `continued` (given only for a search that keeps "pass"): True when this run
    went on with a reading an earlier run left unfinished. `pass_read` and
    `pass_hours`, given when this run began a reading it could not finish: the
    results read and the hours this run asked for. `looked` (2026-12-04): this
    run finished or closed a look at the search; an open reading ends with it.
    `owed`, `again` and `turns` (2026-12-04) are kept with the mark as given:
    the stretches a list gave up, how far reading them again got, and a
    keyword search's last turns (see scrapers.scrape_linkedin)."""
    with _lock:
        _outcomes[key] = {"complete": bool(complete), "hours": _hours(asked_hours),
                          "why": str(why)[:60], **numbers}


def outcomes(prefix: str = "") -> dict[str, dict]:
    with _lock:
        return {k: dict(v) for k, v in _outcomes.items() if k.startswith(prefix)}


def summary(prefix: str = "") -> dict:
    """Counts for the run log and the run statistics."""
    rows = outcomes(prefix)
    cut = [k for k, v in rows.items() if not v["complete"]]
    reasons: dict[str, int] = {}
    for k in cut:
        reasons[rows[k]["why"] or "?"] = reasons.get(rows[k]["why"] or "?", 0) + 1
    return {"searches": len(rows), "complete": len(rows) - len(cut), "cut_short": len(cut),
            "reasons": reasons}


def overdue(hours: float, prefix: str = "", now: datetime | None = None) -> list[tuple[str, float]]:
    """Searches of this run that were cut short and whose last complete read
    lies more than `hours` back: (key, hours since), longest first. From then
    on the freshness rule can drop what they find late."""
    now = _aware(now) or run_start()
    out = []
    for key, row in outcomes(prefix).items():
        if row["complete"]:
            continue
        covered = covered_until(key)
        since = ((now - covered).total_seconds() / 3600.0 if covered is not None
                 else float(row["hours"]))
        if since > hours:
            out.append((key, round(since, 1)))
    return sorted(out, key=lambda x: -x[1])


def save() -> None:
    """Move the mark of every search this run read to its end to the start of
    this run. Called only after a delivered run. Never raises: the marks are
    a refinement, and the run that calls this has already delivered."""
    try:
        _save()
    except Exception as e:
        print(f"  [Sweep] could not save the search marks ({type(e).__name__})")


def _save() -> None:
    start = run_start()
    stamp = start.isoformat(timespec="seconds")
    with _lock:
        if not _outcomes:
            return                      # no search reported: nothing has changed
        for key, row in _outcomes.items():
            mark = _marks.setdefault(key, {})
            begun = _resume_from(mark, start) if "restart" in row else None
            if row["complete"]:
                # Read as far as planned in this run: a reading an earlier run
                # began counts only together with its newest results, read in
                # this run as well (2026-12-04), so this run's start holds too.
                mark["covered"] = stamp
            elif _parse(mark.get("covered")) is None:
                # First try, not finished: the stretch it could not cover
                # starts where its window started.
                mark["covered"] = (start - timedelta(hours=row["hours"])).isoformat(timespec="seconds")
            if "restart" in row:
                if row["complete"] or row["restart"]:
                    mark["from"] = stamp
                else:
                    # Read too little to give anything up: it keeps its stretch.
                    begun = begun or _parse(mark.get("covered"))
                    if begun is not None:
                        mark["from"] = begun.isoformat(timespec="seconds")
            if "continued" in row:
                read = row.get("pass_read")
                if row["complete"] or row.get("looked"):
                    mark.pop("pass", None)
                elif not row["continued"] and isinstance(read, int) and not isinstance(read, bool) and read > 0:
                    # a new reading, begun in this run
                    since = start - timedelta(hours=_hours(row.get("pass_hours")))
                    mark["pass"] = {"read": read, "began": stamp, "since": since.isoformat(timespec="seconds")}
                # Nothing of it read in this run: an unfinished reading stays as it was.
            if row.get("looked"):
                mark["looked"] = stamp
            for name in ("owed", "again", "turns"):
                if name in row:
                    if row[name]:
                        mark[name] = row[name]
                    else:
                        mark.pop(name, None)
            mark["asked"] = stamp
            if row["complete"]:
                for name in KEPT_NUMBERS:
                    if isinstance(row.get(name), int) and not isinstance(row.get(name), bool):
                        mark[name] = row[name]
        limit = start - timedelta(days=FORGET_DAYS)
        kept = {k: v for k, v in _marks.items() if (_parse(v.get("asked")) or start) >= limit}
        text = json.dumps(dict(sorted(kept.items())), indent=1)
        _outcomes.clear()               # a run is saved once
    storage.write_text(MARKS_FILE, text)
