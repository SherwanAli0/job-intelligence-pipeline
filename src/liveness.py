"""
liveness.py - is a posting still open? Checked just before the digest goes out.

The freshness filter reads DATES; a date says nothing about whether the employer
has taken the ad down since. For employer career sites with a public JSON API, a
closed posting answers HTTP 404 / 410, which is definitive (verified live
2026-10-15 for Greenhouse, Lever, SmartRecruiters, Workday and the Bundesagentur
detail API). Everything else - LinkedIn, Indeed, XING, Adzuna and every URL we
cannot map to such an API - is never requested and counts as open: a job is
dropped only on a definitive "gone", never on a timeout, a 5xx or a surprise.

At most one small GET per ranked job (about 55 a day), six at a time.
JOBHUNTER_LIVENESS=0 switches the check off.

Since 2026-12-11 every probe goes through the scrapers' robots guard with the
scrapers' user agent, a host that refused in this run is not asked, and six
hosts are asked at a time, one address per host ("Every probe through the
robots guard" below). JOBHUNTER_GUARD_ALL_REQUESTS=off asks as before.
"""
import base64
import os
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests

# Sent only with JOBHUNTER_GUARD_ALL_REQUESTS=off; otherwise the scrapers' user agent (2026-12-11).
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126"}
TIMEOUT = 8
WORKERS = 6

_GH = re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/([^/?#]+)/jobs/(\d+)", re.IGNORECASE)
_LEVER = re.compile(r"jobs(\.eu)?\.lever\.co/([^/?#]+)/([0-9a-f]{8}-[0-9a-f-]{27})", re.IGNORECASE)
_SR = re.compile(r"jobs\.smartrecruiters\.com/([^/?#]+)/(\d+)", re.IGNORECASE)
_WD = re.compile(r"^https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com(/[^?#]*)", re.IGNORECASE)
_BA = re.compile(r"arbeitsagentur\.de/jobsuche/jobdetail/([^/?#]+)", re.IGNORECASE)
_BA_DETAIL = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v4/jobdetails"


def enabled() -> bool:
    return os.environ.get("JOBHUNTER_LIVENESS", "1").strip() != "0"


def _workday_site(tenant: str, region: str) -> str | None:
    """The site name of a Workday tenant from the scraper's own list, or None
    when it is not listed or ambiguous (a wrong site would answer 404 for a job
    that is perfectly open)."""
    try:
        import scrapers
        sites = {e[2] for e in scrapers.WORKDAY_CXS_TENANTS
                 if isinstance(e, (tuple, list)) and len(e) >= 3
                 and str(e[0]).lower() == tenant.lower() and str(e[1]).lower() == region.lower()}
    except Exception:
        return None
    return next(iter(sites)) if len(sites) == 1 else None


def probe(url: str) -> tuple[str, dict] | None:
    """(API url, headers) whose 404/410 means 'this posting is gone', or None."""
    url = url or ""
    m = _GH.search(url)
    if m:
        return f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}", HEADERS
    m = _LEVER.search(url)
    if m:
        host = "api.eu.lever.co" if m.group(1) else "api.lever.co"
        return f"https://{host}/v0/postings/{m.group(2)}/{m.group(3)}", HEADERS
    m = _SR.search(url)
    if m:
        return f"https://api.smartrecruiters.com/v1/companies/{m.group(1)}/postings/{m.group(2)}", HEADERS
    m = _BA.search(url)
    if m:
        enc = base64.b64encode(m.group(1).encode()).decode()
        return f"{_BA_DETAIL}/{enc}", {**HEADERS, "X-API-Key": "jobboerse-jobsuche"}
    m = _WD.search(url)
    if m:
        tenant, region, path = m.group(1), m.group(2), m.group(3)
        segs = [s for s in path.split("/") if s]
        if "job" not in segs:
            return None
        i = segs.index("job")
        site = segs[i - 1] if i > 0 else _workday_site(tenant, region)
        if not site:
            return None
        ext = "/" + "/".join(segs[i:])
        return (f"https://{tenant}.{region}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{ext}",
                {**HEADERS, "Accept": "application/json"})
    return None


# -- Every probe through the robots guard (2026-12-11) ------------------------
# The owner's rules: robots.txt is checked on every request, and a site that
# refuses is left alone. The probes skipped both: requests.get with their own
# user agent, six at a time, also to two Workday employers that had refused
# the text fetch four times in the same run (by the code, three probes for
# the emails of 00:24 and 01:17 on 11 December). Now a probe goes through
# scrapers._guarded_get with the scrapers' user agent (the Accept and API key
# headers above stay). robots.txt is checked for it: the documented job APIs
# stay exempt there, so their answers do not change, and a Workday address
# that robots.txt disallows is not asked (the guard's 451) and counts as
# open. A host that refused in this run (scrapers.refused_hosts: the later
# text fetch or the Workday reader) is not asked, and its jobs count as open,
# as every 'unknown' does. drop_closed asks one address per host at a time,
# six hosts at once, and a host that refuses a probe (429, 451 or 503 as the
# scrapers count them, a Workday host also 403 as the Workday reader does; a
# 451 is also the guard's answer for a disallowed address) is asked nothing
# more in that check. The hosts left alone are named in one log line and kept
# in LAST_LEFT_ALONE, which the application kit, asked next, reads as well.
# JOBHUNTER_GUARD_ALL_REQUESTS=off (or 0, as JOBHUNTER_LIVENESS) asks with
# requests.get as before.
_REFUSALS = (429, 451, 503)


def guard_all_requests() -> bool:
    return os.environ.get("JOBHUNTER_GUARD_ALL_REQUESTS", "on").strip().lower() not in ("off", "0")


def _host(api: str) -> str:
    return urlparse(api).netloc.lower()


def _refused_in_run(host: str) -> bool:
    import scrapers
    return host in scrapers.refused_hosts()


def _refusal(host: str, status) -> bool:
    return status in _REFUSALS or (status == 403 and host.endswith(".myworkdayjobs.com"))


def _guarded_status(url: str) -> int | None:
    """The status of the probe of `url` through the robots guard, or None when
    nothing was asked (no API for it, its host refused in this run) or the
    request failed."""
    p = probe(url)
    if not p:
        return None
    api, headers = p
    try:
        if _refused_in_run(_host(api)):
            return None
        import scrapers
        own = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
        return scrapers._guarded_get(api, headers={**scrapers.HEADERS, **own}, timeout=TIMEOUT).status_code
    except Exception:
        return None


def _verdict(status) -> str:
    if status in (404, 410):
        return "closed"
    return "open" if status == 200 else "unknown"


def check(url: str) -> str:
    """'closed' (definitive), 'open' (the API answered 200) or 'unknown'."""
    if guard_all_requests():
        return _verdict(_guarded_status(url))       # through the robots guard (2026-12-11)
    p = probe(url)
    if not p:
        return "unknown"
    api, headers = p
    try:
        r = requests.get(api, headers=headers, timeout=TIMEOUT)
    except Exception:
        return "unknown"
    if r.status_code in (404, 410):
        return "closed"
    return "open" if r.status_code == 200 else "unknown"


def _check_host(item: tuple[str, list[str]]) -> tuple[dict[str, str], str]:
    """Verdicts for the addresses of one host, asked one at a time, and a note
    when the host was left alone (2026-12-11). A host that refused in this run
    is not asked; after a refusal here the rest of its addresses are not asked.
    Either way their jobs count as open."""
    host, urls = item
    try:
        before = _refused_in_run(host)
    except Exception:
        return {u: "unknown" for u in urls}, ""        # no record to check against: nothing is asked
    if before:
        return {u: "unknown" for u in urls}, f"{host} (refused in this run, {len(urls)} not asked)"
    out: dict[str, str] = {}
    for i, u in enumerate(urls):
        status = _guarded_status(u)
        out[u] = _verdict(status)
        if _refusal(host, status):
            rest = urls[i + 1:]
            out.update({r: "unknown" for r in rest})
            return out, f"{host} (HTTP {status}" + (f", {len(rest)} more not asked)" if rest else ")")
    return out, ""


# Circuit breaker: if an employer API route starts answering 404 for (nearly)
# every posting - a changed URL scheme, a WAF page - the answers are worthless.
# A family (same API host) with at least this many probes of which this share
# is "closed" is treated as unknown: its jobs stay in the digest and a warning
# is raised instead of the whole source silently vanishing.
BREAKER_MIN_PROBES = 5
BREAKER_SHARE = 0.6
LAST_WARNINGS: list[str] = []
LAST_LEFT_ALONE: set[str] = set()    # hosts the last call left alone (2026-12-11); the application kit too


def drop_closed(jobs: list[dict]) -> tuple[list[dict], list[dict]]:
    """(still-open-or-unknown jobs in the original order, closed jobs).
    Warnings of the last call are in LAST_WARNINGS, the hosts it left alone
    in LAST_LEFT_ALONE."""
    LAST_WARNINGS.clear()
    LAST_LEFT_ALONE.clear()
    if not jobs or not enabled():
        return list(jobs), []
    todo = sorted({j.get("url") or "" for j in jobs if probe(j.get("url") or "")})
    verdict: dict[str, str] = {}
    if todo:
        if guard_all_requests():
            # One address per host at a time, six hosts at once (2026-12-11).
            hosts: dict[str, list[str]] = {}
            for u in todo:
                hosts.setdefault(_host(probe(u)[0]), []).append(u)
            items, notes = list(hosts.items()), []
            with ThreadPoolExecutor(max_workers=min(WORKERS, len(items))) as pool:
                for (host, _urls), (part, note) in zip(items, pool.map(_check_host, items)):
                    verdict.update(part)
                    if note:
                        notes.append(note)
                        LAST_LEFT_ALONE.add(host)
            if notes:
                print("  [Liveness] left alone, their jobs count as open: " + "; ".join(notes[:8])
                      + (f" and {len(notes) - 8} more hosts" if len(notes) > 8 else ""))
        else:
            with ThreadPoolExecutor(max_workers=min(WORKERS, len(todo))) as pool:
                verdict = dict(zip(todo, pool.map(check, todo)))
        families: dict[str, list[str]] = {}
        for u in todo:
            families.setdefault(urlparse(probe(u)[0]).netloc, []).append(u)
        for host, urls in families.items():
            n_closed = sum(1 for u in urls if verdict[u] == "closed")
            if len(urls) >= BREAKER_MIN_PROBES and n_closed / len(urls) >= BREAKER_SHARE:
                for u in urls:
                    verdict[u] = "unknown"
                LAST_WARNINGS.append(
                    f"Liveness check ignored for {host}: {n_closed} of {len(urls)} postings answered "
                    f"'closed' - the API route has probably changed, so none of them was dropped.")
    kept, closed = [], []
    for j in jobs:
        (closed if verdict.get(j.get("url") or "") == "closed" else kept).append(j)
    return kept, closed
