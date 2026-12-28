"""
coverage_check.py - how much of the market the pipeline finds, measured from outside
(28 December 2026).

A source that is read badly looks like a quiet source. Until 28 December LinkedIn, Indeed
and the Bundesagentur were asked keyword pairs, every search came back without an error, and
a third to a half of the student and beginner ads in tech were never seen. Nothing in the
emails said so.

So once a week, in the first email run of Monday, the pipeline is held against a list it does
not make itself: the student, internship and junior jobs that 240 employers have on their own
recruiting systems (open_index.read_entry_list). Of the ones with tech work in the title,
posted two to ten days ago in Germany, it counts how many any other source had brought by
then, whatever became of them (audit_<date>.jsonl holds every ad a run judged or dropped). The
email gives the share and names the ones not found. They are in the run as rows of that list,
so they are not lost either.

The first count, made by hand on 28 December with the ads of two weeks: 33 of 66 with the
sources of that morning, 61 with the open index and the lists of that day.

JOBHUNTER_COVERAGE_CHECK=off leaves it out, =now makes it in every run.
"""
from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import open_index
import storage
import text_lookup

_FROM_DAYS, _TO_DAYS = 2, 10     # posted this long ago: the pipeline had its chance, the ad is still open
_NAMED = 6                       # of the ones not found, in the email
REPORT: dict = {}


def due(first_run_of_the_day: bool, now: datetime | None = None) -> bool:
    asked = os.environ.get("JOBHUNTER_COVERAGE_CHECK", "on").strip().lower()
    if asked in ("off", "now"):
        return asked == "now"
    return first_run_of_the_day and (now or datetime.now(timezone.utc)).weekday() == 0


def _known(now: datetime, rows: list[dict]) -> dict[str, list[dict]]:
    """Every ad another source brought, by the first word of its employer: the records of the
    past days and the rows of this run."""
    by_name: dict[str, list[dict]] = defaultdict(list)

    def add(row: dict) -> None:
        sources = set(row.get("_seen_on") or str(row.get("seen_on") or row.get("source") or "").split(","))
        employer = text_lookup._employer(row.get("company"))
        if employer and sources - {open_index.ENTRY}:
            by_name[employer[0]].append({k: row.get(k) or "" for k in ("title", "company", "location")})

    for back in range(_TO_DAYS + 2):
        day = (now - timedelta(days=back)).date().isoformat()
        for line in (storage.read_text(f"audit_{day}.jsonl") or "").splitlines():
            try:
                add(json.loads(line))
            except (ValueError, AttributeError):
                continue
    for row in rows:
        add(row)
    return by_name


def check(rows: list[dict], wanted, now: datetime | None = None) -> dict:
    """Count the wanted roles of the list among `rows` that another source had brought.
    `wanted`: title -> is it the kind of job the owner looks for?"""
    now = now or datetime.now(timezone.utc)
    roles = {}
    for r in rows:
        posted = open_index._when(r.get("posted_at"))
        if (r.get("source") == open_index.ENTRY and posted is not None
                and timedelta(days=_FROM_DAYS) <= now - posted <= timedelta(days=_TO_DAYS) and wanted(r.get("title") or "")):
            roles.setdefault((r["company"], r["title"]), r)
    REPORT.clear()
    if not roles:
        return REPORT
    known = _known(now, [r for r in rows if r.get("source") != open_index.ENTRY])
    missing = [r for r in roles.values() if not any(
        text_lookup._same(r, other) for other in known.get((text_lookup._employer(r["company"]) or ("",))[0], ()))]
    REPORT.update({"roles": len(roles), "found": len(roles) - len(missing),
                   "missing": [f"{r['title'][:90]} ({r['company']}, {r['location']})" for r in missing]})
    return REPORT


def note() -> str:
    """For the email; "" when no check was made."""
    if not REPORT.get("roles"):
        return ""
    n, found, missing = REPORT["roles"], REPORT["found"], REPORT["missing"]
    return (f"Weekly check from outside: 240 employers listed {n} student, internship and beginner tech jobs in Germany "
            f"{_FROM_DAYS} to {_TO_DAYS} days ago, and the pipeline had found {found} of them by itself "
            f"({round(100 * found / n)}%)."
            + (f" Not found: {'; '.join(missing[:_NAMED])}" + (f"; and {len(missing) - _NAMED} more" if len(missing) > _NAMED else "")
               + "." if missing else ""))
