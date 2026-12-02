"""
health_check.py - monthly sweep that flags dead company boards.

Companies migrate ATS platforms every few months; when a slug 404s we silently
lose that company's jobs (Delivery Hero's 1,087 vanished this way). This script
HTTP-tests every board in config.py and reports:

  - DEAD  : HTTP 404/410 twice - the board is GONE (needs relocation)
  - EMPTY : HTTP 200 but 0 jobs - company just has no openings (fine, kept)
  - OK    : HTTP 200 with jobs

Run:   py -3.11 src/health_check.py
CI:    .github/workflows/health.yml (monthly). Exits 1 only when DEAD boards
       exist, so GitHub emails a failure - EMPTY never fails the build.
"""

import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

import config as C

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0.0.0"}
TIMEOUT = 10
# 2026-12-01: a 404 or 410 is asked once more after this pause before the board
# counts as gone, so one bad answer no longer fails the build, and a board is
# removed from config.py only when its own endpoint said twice that it is gone.
CONFIRM_PAUSE_SECONDS = 5.0
RETRY_PAUSE_SECONDS = 1.5

# The public endpoints the scrapers read, one per platform.
_ENDPOINTS = {
    "greenhouse":      "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
    "lever":           "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby":           "https://api.ashbyhq.com/posting-api/job-board/{slug}",
    "personio":        "https://{slug}.jobs.personio.de/xml",
    "recruitee":       "https://{slug}.recruitee.com/api/offers",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1",
}


def address(platform, slug):
    """The address asked for one board."""
    return _ENDPOINTS.get(platform, "{slug}").format(slug=slug)


def _greenhouse(slug):
    r = requests.get(address("greenhouse", slug), headers=HEADERS, timeout=TIMEOUT)
    return r.status_code, (len(r.json().get("jobs", [])) if r.status_code == 200 else 0)


def _lever(slug):
    r = requests.get(address("lever", slug), headers=HEADERS, timeout=TIMEOUT)
    return r.status_code, (len(r.json()) if r.status_code == 200 and isinstance(r.json(), list) else 0)


def _ashby(slug):
    r = requests.get(address("ashby", slug), headers=HEADERS, timeout=TIMEOUT)
    return r.status_code, (len(r.json().get("jobs", [])) if r.status_code == 200 else 0)


def _personio(slug):
    r = requests.get(address("personio", slug), headers=HEADERS, timeout=TIMEOUT)
    return r.status_code, (r.text.count("<position") if r.status_code == 200 else 0)


def _recruitee(slug):
    r = requests.get(address("recruitee", slug), headers=HEADERS, timeout=TIMEOUT)
    return r.status_code, (len(r.json().get("offers", [])) if r.status_code == 200 else 0)


def _smartrecruiters(slug):
    r = requests.get(address("smartrecruiters", slug), headers=HEADERS, timeout=TIMEOUT)
    return r.status_code, (r.json().get("totalFound", 0) if r.status_code == 200 else 0)


# (platform label, config list, checker) - extend here when a new ATS is added
_TARGETS = [
    ("greenhouse",      getattr(C, "GREENHOUSE_SLUGS", []),      _greenhouse),
    ("lever",           getattr(C, "LEVER_SLUGS", []),           _lever),
    ("ashby",           getattr(C, "ASHBY_SLUGS", []),           _ashby),
    ("personio",        getattr(C, "PERSONIO_SLUGS", []),        _personio),
    ("recruitee",       getattr(C, "RECRUITEE_SLUGS", []),       _recruitee),
    ("smartrecruiters", getattr(C, "SMARTRECRUITERS_SLUGS", []), _smartrecruiters),
]


def _probe(platform, slug, checker, pause=time.sleep):
    """
    Return (platform, slug, verdict, http_status, jobs, answers); `answers`
    holds every status the board gave, in order.

    Verdicts:
      OK          200 with jobs
      EMPTY       200/429 with 0 jobs - company just has no openings (kept)
      DEAD        404/410, and 404/410 again when asked a second time - board
                  genuinely removed (needs relocation → fails CI)
      UNREACHABLE network error or 403/5xx after a retry, or a 404 that the
                  second ask did not confirm - transient/blocked, NOT a
                  migration, so it does NOT fail the build

    Only DEAD fails the build, so a timeout, a Cloudflare 403 or a single
    404 never triggers a false alarm.
    """
    answers = []
    for attempt in range(2):
        try:
            status, n = checker(slug)
        except Exception as exc:
            status, n = type(exc).__name__, 0
        answers.append(status)
        if status == 200 and n > 0:
            return (platform, slug, "OK", status, n, answers)
        if status in (200, 429):
            return (platform, slug, "EMPTY", status, n, answers)
        if attempt == 1 and answers[0] in (404, 410) and status in (404, 410):
            return (platform, slug, "DEAD", status, 0, answers)
        if attempt == 0:
            pause(CONFIRM_PAUSE_SECONDS if status in (404, 410) else RETRY_PAUSE_SECONDS)
    return (platform, slug, "UNREACHABLE", answers[-1], 0, answers)


def _sweep(platform, slugs, checker, pause):
    """One platform's boards, one after the other."""
    return [_probe(platform, s, checker, pause) for s in slugs]


def main(targets=None, pause=time.sleep) -> int:
    targets = _TARGETS if targets is None else targets
    total = sum(len(slugs) for _, slugs, _ in targets)
    print(f"Health-checking {total} boards across {len(targets)} platforms...\n")

    # One worker per platform, so each host is asked for one board at a time.
    # Until 2026-12-01 thirty requests ran at once, up to thirty to one host,
    # where the scrapers ask Greenhouse and Lever six boards at a time and
    # Ashby and Recruitee one at a time.
    results = []
    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        for fut in [pool.submit(_sweep, p, slugs, fn, pause) for p, slugs, fn in targets]:
            results.extend(fut.result())

    def by_board(rows):
        return sorted(rows, key=lambda r: (r[0], r[1]))

    ok      = [r for r in results if r[2] == "OK"]
    empty   = [r for r in results if r[2] == "EMPTY"]
    unreach = [r for r in results if r[2] == "UNREACHABLE"]
    dead    = [r for r in results if r[2] == "DEAD"]

    total_jobs = sum(r[4] for r in ok)
    print(f"OK:          {len(ok):4d} boards  ({total_jobs:,} jobs live)")
    print(f"EMPTY:       {len(empty):4d} boards  (200 but 0 jobs \u2014 kept, will repopulate)")
    print(f"UNREACHABLE: {len(unreach):4d} boards  (timeout/403/5xx \u2014 transient, not failing build)")
    print(f"DEAD:        {len(dead):4d} boards  (404/410 twice \u2014 need relocation)\n")

    if empty:
        print("\u2500\u2500 EMPTY (informational) \u2500\u2500")
        for p, s, _, st, _, _ in by_board(empty):
            print(f"  {p:16s} {s:26s} HTTP {st}")
        print()

    if unreach:
        print("\u2500\u2500 UNREACHABLE (transient \u2014 re-check next run) \u2500\u2500")
        for p, s, _, _, _, answers in by_board(unreach):
            print(f"  {p:16s} {s:26s} {', '.join(map(str, answers))}")
        print()

    if dead:
        print("\u2500\u2500 DEAD \u2014 RELOCATE OR REMOVE \u2500\u2500")
        for p, s, _, _, _, answers in by_board(dead):
            print(f"  {p:16s} {s:26s} {', '.join(map(str, answers)):10s} {address(p, s)}")
        print(f"\n{len(dead)} dead board(s). Re-probe their new ATS with a relocation sweep, "
              f"then update config.py.")
        return 1  # fail the CI build so GitHub emails a notification

    print("All boards healthy (or temporarily empty). Nothing to do.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
