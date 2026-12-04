"""
web_search.py - web search through the Claude API (source "ClaudeWebSearch"),
in place of Brave until 13 December 2026.

The owner's decision of 4 December 2026: until 13 December no Brave, only the
free sources and the Claude API, and a full run with web search every two
hours over all the job boards, the open web and the large employers. This
module is the web search of that decision.

One request per group of searches: the model claude-opus-5-5 runs the web
search server tool (its current version, with dynamic filtering) and hands
back what it found through a strict client tool, report_postings. Structured
output (output_config.format) is not used: the API refuses it together with
citations, and web search always returns citations. A refusal comes back as a
normal answer with stop_reason "refusal"; `fallbacks: "default"` lets the API
retry it on the model it recommends for the refusal's category. Neither, nor
any API error, stops the run: it is logged with its reason, and the run goes
on without web search.

What is kept: a posting whose link is one of the links the searches of that
answer returned (the link is kept as the search returned it), not on a blocked
site or job board, and not a list of jobs by its title. Each page is then read
through the robots guard (scrapers._fetch_full_description); a page that
gives no ad text puts the row on the list to check by hand, because the
model's summary of a search result is never scored as if it were the ad. The
rows then take the pipeline's own web-search checks (main._WEB_SEARCH_SOURCES).

Money: a daily cap in US dollars (JOBHUNTER_WEB_SEARCH_DAILY_USD, default 7),
kept per Berlin date in web_search_budget.json in the state bucket and spread
over the day's remaining runs. The cost of every answer is worked out from its
usage at the prices below and written to that file at once, also in a dry run
(the money is spent all the same). A request is sent only when it fits both
the run's share and the day's cap, reckoned at what requests have cost so far.

Dates: active up to and including JOBHUNTER_WEB_SEARCH_UNTIL (a Berlin date,
default 2026-12-13; "off" switches it off at once); afterwards it sends
nothing and says so once in the run's log.
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import time
import urllib.parse
from datetime import date, datetime, timedelta

import scrapers
import source_cadence
import storage

SOURCE = "ClaudeWebSearch"
MODEL = "claude-opus-5-5"
TOOL_TYPE = "web_search_20260318"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
BUDGET_FILE = "web_search_budget.json"
UNTIL_DEFAULT = date(2026, 12, 13)
DAILY_USD_DEFAULT = 7.0
EFFORTS = ("low", "medium", "high", "xhigh", "max")
EFFORT_DEFAULT = "medium"
MAX_USES_DEFAULT = 8
MAX_USES_LIMIT = 20
RUN_HOURS_DEFAULT = 2.0
# Room for the model's thinking (always on for this model), the code it writes
# to filter search results, and a report of up to 20 postings.
MAX_TOKENS = 20000
# No automatic retries: a request that timed out may still have been carried
# out, and a second one would be paid twice. The next run tries again. The
# timeout is the SDK's own default, ten minutes: a slow answer that is cut off
# is paid for all the same.
REQUEST_TIMEOUT_SECONDS = 600.0
# No new request after this long, and no page read either, so the source ends
# within the time the run waits for its background sources (the scrape of the
# other sources plus BACKGROUND_JOIN_SECONDS, 30 minutes).
TIME_LIMIT_SECONDS = 25 * 60
# What a request is reckoned at until three have been paid for (an estimate;
# see the notes on the cost model), and the limits on the reckoning.
EST_REQUEST_USD_DEFAULT = 0.50
EST_REQUEST_USD_MIN, EST_REQUEST_USD_MAX = 0.05, 5.0
SEARCH_USD = 10.0 / 1000            # $10 per 1,000 searches; a failed search is not billed
MAX_POSTINGS = 25                   # read from one answer at most (the prompt asks for 20)
MIN_PAGE_CHARS = 500                # less page text than this: listed by hand (main._WEB_MIN_CHARS)
REFUSALS_PER_RUN = 2
KEEP_DAYS = 14
# The usual end of a run that sent requests: not a fault, so not in the email line.
_SHARE_USED = "this run's share of the daily cap is used"

# US dollars per million tokens (platform.claude.com pricing, 4 December 2026).
# A refused request can be finished by a fallback model at its own prices; a
# model not in this list is priced at the highest current list price, so the
# cap is never undercounted.
PRICES = {
    "claude-opus-5-5": {"in": 4.00, "out": 20.00, "w5m": 5.00, "w1h": 8.00, "read": 0.20},
    "claude-opus-5": {"in": 5.00, "out": 25.00, "w5m": 6.25, "w1h": 10.00, "read": 0.50},
    "claude-opus-4-8": {"in": 5.00, "out": 25.00, "w5m": 6.25, "w1h": 10.00, "read": 0.50},
}
UNKNOWN_PRICE = {"in": 10.00, "out": 50.00, "w5m": 12.50, "w1h": 20.00, "read": 1.00}

# Sites the pipeline reads itself or must not use, and listing portals whose
# hits are lists, not ads. Subdomains are included by the API.
BLOCKED_DOMAINS = (
    "linkedin.com", "indeed.com", "de.indeed.com", "xing.com", "stepstone.de",
    "glassdoor.com", "glassdoor.de",
    "monster.de", "stellenanzeigen.de", "jobware.de", "kimeta.de", "jooble.org",
    "talent.com", "jobgether.com", "meinestadt.de",
)
# Applicant systems in scrapers._SKIP_DOMAINS: Brave skips them because the
# pipeline reads its configured boards there itself, but a large employer found
# here may not be among those boards. Copies of one job are merged later.
_APPLICANT_SYSTEMS = frozenset({"greenhouse.io", "lever.co", "workday.com", "smartrecruiters.com",
                                "recruitee.com", "bamboohr.com", "join.com"})
_DROP_DOMAINS = frozenset(BLOCKED_DOMAINS) | frozenset(
    d for d in scrapers._SKIP_DOMAINS if d not in _APPLICANT_SYSTEMS)

USER_LOCATION = {"type": "approximate", "city": "Bonn", "region": "North Rhine-Westphalia",
                 "country": "DE", "timezone": "Europe/Berlin"}

# Rotated across runs, the group searched longest ago first. Twelve groups:
# at the default cap a day pays for about 13 requests at $0.50 each and about
# 20 at $0.35, so every group is searched at least once a day.
GROUPS = (
    {"id": "bonn-post-telekom", "place": "Bonn",
     "employers": ["DHL Group", "Deutsche Post", "Deutsche Telekom", "T-Systems", "Postbank"]},
    {"id": "bonn-public", "place": "Bonn",
     "employers": ["Deutsche Welle", "GIZ", "DAAD", "the UN organisations in Bonn (UNFCCC, UNV, UNU and others)"]},
    {"id": "cologne", "place": "Cologne",
     "employers": ["REWE Group", "Ford", "Lufthansa", "AXA", "Zurich", "Lanxess"]},
    {"id": "rhineland", "place": "Leverkusen, Aachen and Düsseldorf",
     "employers": ["Bayer", "Covestro", "Generali", "Grünenthal", "Henkel", "Vodafone"]},
    {"id": "ruhr-westphalia", "place": "the Ruhr and the rest of North Rhine-Westphalia",
     "employers": ["E.ON", "RWE", "Evonik", "thyssenkrupp", "Bertelsmann", "ERGO"]},
    {"id": "consulting", "place": "North Rhine-Westphalia, or remote or hybrid in Germany",
     "employers": ["Deloitte", "PwC", "KPMG", "EY", "Accenture", "IBM"]},
    {"id": "tech", "place": "Germany",
     "employers": ["SAP", "Microsoft", "Amazon", "Google", "Zalando"]},
    {"id": "ai-and-industry", "place": "Germany",
     "employers": ["Celonis", "DeepL", "Aleph Alpha", "Siemens", "Bosch", "Infineon"]},
    {"id": "mobility-and-finance", "place": "Germany",
     "employers": ["BMW", "Mercedes-Benz", "Volkswagen", "Airbus", "Allianz"]},
) + tuple({"id": f"queries-{n + 1}", "queries": list(scrapers._WEB_QUERIES[i:i + 8])}
          for n, i in enumerate(range(0, len(scrapers._WEB_QUERIES), 8)))

# The instructions hold search policy only (roles, places, the language rule);
# the German level comes from the private candidate facts when the request is
# built (system_prompt), as in the scorer: the source holds no candidate facts.
_LANGUAGE_RULE = "<LANGUAGE_RULE>"
_SYSTEM_PROMPT = "\n".join([
    "You find job postings on the web and report them with the report_postings tool.",
    "",
    "Wanted: working-student (Werkstudent), internship (Praktikum), student-assistant (studentische "
    "Hilfskraft, HiWi), part-time and junior or entry-level roles in AI, machine learning, data science, "
    "data analysis or data engineering, for a student who lives near Bonn, Germany. Place: North "
    "Rhine-Westphalia (for example Bonn, Cologne, Düsseldorf, Aachen, Essen, Dortmund), or remote or hybrid "
    "within Germany; internships anywhere in Germany. Language: ads in English, or " + _LANGUAGE_RULE + ". "
    "Leave out roles that ask for several years of experience, senior and lead roles, theses, PhD "
    "positions, apprenticeships (Ausbildung) and dual study places.",
    "",
    "How to work:",
    "- Search with the web_search tool. Prefer the employers' own career pages and their applicant "
    "tracking systems.",
    "- Report single job postings that are open now and were published in the last few days. Do not "
    "report search pages, lists of jobs, job alerts, news articles or salary pages.",
    "- The url of a posting must be a link that appeared in your search results, copied exactly. Never "
    "build, shorten or guess a link.",
    "- Do not report postings on linkedin.com, indeed.com, xing.com, stepstone.de or glassdoor.",
    "- For each posting give the job title as the ad gives it; the employer; the place as stated, or "
    "remote or hybrid with the country; the link; the date the posting was published as YYYY-MM-DD when "
    "the search result states it, otherwise an empty string (not the date a page was updated); and a "
    "short, neutral summary of what the search result says about the role: tasks, requirements, "
    "languages, hours and place, at most 1,000 characters.",
    "- Report at most 20 postings.",
    "- When you have finished searching, call report_postings once with every posting you found, or "
    "with an empty list if you found none.",
])


def system_prompt() -> str:
    """The instructions with the language rule filled in from config.CANDIDATE_FACTS."""
    try:
        import config
        level = str(config.CANDIDATE_FACTS.get("german_level") or "").strip()
    except Exception:
        level = ""
    rule = (f"German ads that do not ask for German above {level}" if level
            else "German ads that do not ask for fluent German")
    return _SYSTEM_PROMPT.replace(_LANGUAGE_RULE, rule)


REPORT_TOOL = {
    "name": "report_postings",
    "description": ("Report the job postings the searches found. Call it once, after the last search, "
                    "with every posting found, or with an empty list when none was found."),
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "postings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "The job title as the ad gives it."},
                        "company": {"type": "string", "description": "The employer."},
                        "location": {"type": "string",
                                     "description": "The place as stated, or remote or hybrid with the country."},
                        "url": {"type": "string",
                                "description": "The link to the posting, copied exactly from the search results."},
                        "posted": {"type": "string",
                                   "description": ("The date the posting was published, YYYY-MM-DD, when the "
                                                   "search result states it; otherwise an empty string.")},
                        "summary": {"type": "string",
                                    "description": ("A short neutral summary of what the search result says "
                                                    "about the role: tasks, requirements, languages, hours, "
                                                    "place. At most 1,000 characters.")},
                    },
                    "required": ["title", "company", "location", "url", "posted", "summary"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["postings"],
        "additionalProperties": False,
    },
}

# This run's figures: requests, searches, rows kept and dropped, cost. Read by
# main.node_scrape for the email line and the run statistics.
REPORT: dict = {}


# -- switches -------------------------------------------------------------------------
def active(now: datetime | None = None) -> tuple[bool, str]:
    """(True, "") while web search may send requests, else (False, a short why)."""
    if os.environ.get("JOBHUNTER_WEB_SEARCH_UNTIL", "").strip().lower() == "off":
        return False, "switched off"
    until = source_cadence.env_day("JOBHUNTER_WEB_SEARCH_UNTIL", UNTIL_DEFAULT)
    if source_cadence.berlin_today(now) > until:
        return False, f"only until {until.isoformat()}"
    return True, ""


def _float_env(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "").strip())
    except ValueError:
        return default
    return value if math.isfinite(value) else default


def daily_cap() -> float:
    """JOBHUNTER_WEB_SEARCH_DAILY_USD, at least 0."""
    return max(0.0, _float_env("JOBHUNTER_WEB_SEARCH_DAILY_USD", DAILY_USD_DEFAULT))


def effort() -> str:
    value = os.environ.get("JOBHUNTER_WEB_SEARCH_EFFORT", "").strip().lower()
    return value if value in EFFORTS else EFFORT_DEFAULT


def max_uses() -> int:
    try:
        value = int(os.environ.get("JOBHUNTER_WEB_SEARCH_MAX_USES", "").strip())
    except ValueError:
        return MAX_USES_DEFAULT
    return max(1, min(MAX_USES_LIMIT, value))


def run_every_hours() -> float:
    """JOBHUNTER_WEB_SEARCH_RUN_HOURS: the hours between two runs, for the spread."""
    return max(0.5, _float_env("JOBHUNTER_WEB_SEARCH_RUN_HOURS", RUN_HOURS_DEFAULT))


def remaining_runs(now: datetime | None = None) -> int:
    """Runs left in this Berlin day, this one included."""
    local = source_cadence.berlin(now)
    midnight = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=local.tzinfo)
    hours_left = max(0.0, (midnight - local).total_seconds() / 3600.0)
    return int(hours_left // run_every_hours()) + 1


# -- the request -----------------------------------------------------------------------
def _search_tool() -> dict:
    return {"type": TOOL_TYPE, "name": "web_search", "max_uses": max_uses(),
            "blocked_domains": list(BLOCKED_DOMAINS), "user_location": dict(USER_LOCATION)}


def _user_prompt(group: dict, today: date) -> str:
    head = f"Today is {today.isoformat()} in Germany. "
    if group.get("queries"):
        lines = "\n".join(f"- {q}" for q in group["queries"])
        return (head + "Run these web searches, one search each, as written or close to it:\n"
                + lines + "\nReport the single job postings among the results that fit the description.")
    names = ", ".join(group.get("employers") or [])
    return (head + f"Search for open roles of the kinds described at these employers "
            f"({group.get('place') or 'Germany'}): {names}. Use at most {max_uses()} searches.")


def build_request(group: dict, today: date) -> dict:
    """The keyword arguments of client.beta.messages.create for one group."""
    return {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "system": system_prompt(),
        "messages": [{"role": "user", "content": _user_prompt(group, today)}],
        "tools": [_search_tool(), copy.deepcopy(REPORT_TOOL)],
        "output_config": {"effort": effort()},
        "fallbacks": "default",
        "betas": [FALLBACK_BETA],
    }


def _client():
    """The API client: no automatic retries (see REQUEST_TIMEOUT_SECONDS)."""
    import anthropic
    return anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"), max_retries=0,
                               timeout=REQUEST_TIMEOUT_SECONDS)


# -- reading an answer ---------------------------------------------------------------
def _as_dict(answer) -> dict:
    """The answer as plain data (the SDK's to_dict())."""
    if isinstance(answer, dict):
        return answer
    for name in ("to_dict", "model_dump"):
        fn = getattr(answer, name, None)
        if callable(fn):
            try:
                data = fn()
            except Exception:
                continue
            if isinstance(data, dict):
                return data
    return {}


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _price(model: str) -> dict:
    for key in sorted(PRICES, key=len, reverse=True):
        if model == key or model.startswith(key + "-"):
            return PRICES[key]
    return UNKNOWN_PRICE


def _tokens_usd(model: str, usage: dict) -> float:
    p = _price(model)
    written = _int(usage.get("cache_creation_input_tokens"))
    split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    w1h = min(written, _int(split.get("ephemeral_1h_input_tokens")))
    w5m = min(written - w1h, _int(split.get("ephemeral_5m_input_tokens")))
    unsplit = written - w1h - w5m           # no breakdown: the dearer 1-hour price
    return (_int(usage.get("input_tokens")) * p["in"] + _int(usage.get("output_tokens")) * p["out"]
            + _int(usage.get("cache_read_input_tokens")) * p["read"]
            + w5m * p["w5m"] + (w1h + unsplit) * p["w1h"]) / 1e6


def _searches_in(answer: dict) -> int:
    """Searches that returned results (an error result is not billed)."""
    return sum(1 for d in _walk(answer.get("content"))
               if d.get("type") == "web_search_tool_result" and isinstance(d.get("content"), list))


def request_cost(answer: dict) -> dict:
    """US dollars of one answer: tokens at the prices above plus the searches.
    usage.iterations has one entry per attempt (a refused attempt and the
    fallback model that finished it, or the turns of the server-side loop),
    each with its model; the top-level usage covers the last attempt only.
    The larger of the two sums counts."""
    usage = answer.get("usage") if isinstance(answer.get("usage"), dict) else {}
    model = str(answer.get("model") or MODEL)
    tokens = _tokens_usd(model, usage)
    hops = [i for i in (usage.get("iterations") or []) if isinstance(i, dict)]
    if hops:
        tokens = max(tokens, sum(_tokens_usd(str(i.get("model") or model), i) for i in hops))
    if usage.get("inference_geo") == "us":
        tokens *= 1.1                       # US-only inference costs 1.1 times as much
    tools = usage.get("server_tool_use") if isinstance(usage.get("server_tool_use"), dict) else {}
    searches = max(_int(tools.get("web_search_requests")), _searches_in(answer))
    return {"usd": tokens + searches * SEARCH_USD, "searches": searches, "tokens_usd": tokens}


def _norm_url(url) -> str:
    """A link for comparison: no scheme, no "www.", no fragment, no trailing
    slash, no utm_ parameters. The rest of the query stays: it can be the ad's id."""
    try:
        parts = urllib.parse.urlsplit(str(url or "").strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not host:
        return ""
    if host.startswith("www."):
        host = host[4:]
    query = "&".join(q for q in parts.query.split("&") if q and not q.lower().startswith("utm_"))
    return host + parts.path.rstrip("/") + (f"?{query}" if query else "")


def result_links(answers) -> dict:
    """Every link the searches of these answers returned: compared form -> the
    link as returned. Searches run by the filtering code count too."""
    links: dict[str, str] = {}
    for answer in answers:
        for d in _walk(answer.get("content")):
            if d.get("type") == "web_search_result" and isinstance(d.get("url"), str):
                key = _norm_url(d["url"])
                if key:
                    links.setdefault(key, d["url"])
    return links


def reported_postings(answer: dict):
    """The postings of the report_postings calls in an answer, or None when it
    has no such call."""
    calls = [d for d in (answer.get("content") or [])
             if isinstance(d, dict) and d.get("type") == "tool_use" and d.get("name") == "report_postings"]
    if not calls:
        return None
    postings = []
    for call in calls:
        data = call.get("input")
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                data = {}
        items = data.get("postings") if isinstance(data, dict) else None
        if isinstance(items, list):
            postings.extend(items)
    return postings[:MAX_POSTINGS]


_FIELDS = ("title", "company", "location", "url", "posted", "summary")


def _blocked(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in _DROP_DOMAINS)


def _posted(raw, now: datetime) -> str:
    """A publication date as YYYY-MM-DD, not in the future, or ""."""
    raw = str(raw or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return ""
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return ""
    return raw if day <= source_cadence.berlin_today(now) else ""


def _clip(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _company_from_host(url: str) -> str:
    parts = (urllib.parse.urlsplit(url).hostname or "").lower().removeprefix("www.").split(".")
    return parts[-2].title() if len(parts) >= 2 else ""


# -- the budget file -------------------------------------------------------------------
def _new_state() -> dict:
    return {"version": 1, "days": {}}


def load_budget():
    """(state, problem): problem is None, "unreadable: ..." (the store could not be
    read) or "broken" (the file is not a budget)."""
    try:
        raw = storage.read_text(BUDGET_FILE)
    except Exception as e:
        return None, f"unreadable: {type(e).__name__}"
    if not raw:
        return _new_state(), None
    try:
        data = json.loads(raw)
        days = data.get("days") if isinstance(data, dict) else None
        if not isinstance(days, dict):
            raise ValueError("no days")
        clean = {}
        for day, entry in days.items():
            date.fromisoformat(str(day))
            if not isinstance(entry, dict):
                raise ValueError("an entry is not an object")
            usd = entry.get("usd", 0)
            if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd) or usd < 0:
                raise ValueError("usd is not a sum")
            clean[str(day)] = dict(entry, usd=float(usd), requests=_int(entry.get("requests")),
                                   searches=_int(entry.get("searches")))
        return {"version": 1, "days": clean}, None
    except Exception:
        return None, "broken"


def save_budget(state: dict) -> None:
    """Write the budget file; raises when it cannot be written."""
    days = state.get("days") or {}
    if days:
        newest = max(date.fromisoformat(d) for d in days)
        state["days"] = {d: e for d, e in days.items()
                         if date.fromisoformat(d) > newest - timedelta(days=KEEP_DAYS)}
    storage.write_text(BUDGET_FILE, json.dumps(state, indent=1, sort_keys=True))


def estimate_request_usd(state: dict) -> float:
    """What the next request is reckoned at: the average cost of the requests
    recorded, once there are three, else the default."""
    usd = requests = 0
    for entry in (state.get("days") or {}).values():
        n = _int(entry.get("requests"))
        if n:
            usd += float(entry.get("usd") or 0)
            requests += n
    if requests < 3:
        return EST_REQUEST_USD_DEFAULT
    return min(EST_REQUEST_USD_MAX, max(EST_REQUEST_USD_MIN, usd / requests))


# -- errors --------------------------------------------------------------------------------
def _error_reason(e: BaseException) -> tuple[str, bool]:
    """(reason, may have been carried out). Read from the exception's class
    names and status code, which every version of the SDK carries."""
    names = {k.__name__ for k in type(e).__mro__}
    status = getattr(e, "status_code", None)
    text = " ".join(str(e).split())[:200]
    if "APITimeoutError" in names:
        return "the request timed out", True
    if "APIConnectionError" in names:
        return f"no connection to the API ({text[:80]})", True
    if status == 429:
        return "rate limit (HTTP 429)", False
    if status in (401, 403):
        return f"the API key was refused (HTTP {status})", False
    if status == 400 and "web search" in text.lower() and "enabled" in text.lower():
        return "web search is not enabled for the organisation (HTTP 400)", False
    if isinstance(status, int) and status >= 500:
        return f"the API is overloaded or failing (HTTP {status})", False
    if isinstance(status, int):
        return f"the request was refused (HTTP {status}): {text}", False
    return f"{type(e).__name__}: {text}", False


# -- one run ----------------------------------------------------------------------------------
def _groups_in_turn() -> list:
    """Every group, the one searched longest ago (or never) first."""
    oldest = datetime.min.replace(tzinfo=source_cadence.now_utc().tzinfo)
    order = {id(g): n for n, g in enumerate(GROUPS)}
    return sorted(GROUPS, key=lambda g: (source_cadence.last(f"group|{g['id']}") or oldest, order[id(g)]))


def _fresh_report() -> dict:
    return {"active": False, "requests": 0, "searches": 0, "rows_kept": 0, "rows_by_hand": 0,
            "rows_dropped": {}, "cost_run_usd": 0.0, "cost_assumed_usd": 0.0, "cost_today_usd": 0.0,
            "daily_cap_usd": 0.0, "run_share_usd": 0.0, "groups": [], "stopped": "",
            "refusals": 0, "no_report": 0}


def run(now: datetime | None = None) -> list[dict]:
    """Web search for this run. Returns job rows; fills REPORT. Never raises
    for an API error, a refusal or a budget problem."""
    now = source_cadence.now_utc(now)
    started = time.monotonic()
    REPORT.clear()
    REPORT.update(_fresh_report())
    scrapers._WEB_SEARCH_PARTIAL.clear()
    tag = f"  [{SOURCE}]"

    on, why = active(now)
    if not on:
        print(f"{tag} sends nothing: {why} (JOBHUNTER_WEB_SEARCH_UNTIL, a Berlin date)")
        source_cadence.SKIPPED[SOURCE] = why
        return []
    REPORT["active"] = True
    cap = daily_cap()
    REPORT["daily_cap_usd"] = cap
    if cap <= 0:
        print(f"{tag} sends nothing: the daily cap JOBHUNTER_WEB_SEARCH_DAILY_USD is $0")
        REPORT["stopped"] = "the daily cap is $0"
        source_cadence.SKIPPED[SOURCE] = "the daily cap is $0"
        return []
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print(f"{tag} sends nothing: ANTHROPIC_API_KEY is not set")
        REPORT["stopped"] = "ANTHROPIC_API_KEY is not set"
        return []

    today = source_cadence.berlin_today(now)
    day_key = today.isoformat()
    state, problem = load_budget()
    if problem and problem.startswith("unreadable"):
        print(f"{tag} sends nothing: the budget file {BUDGET_FILE} could not be read ({problem}), "
              "so today's spending is not known")
        REPORT["stopped"] = "the budget file could not be read"
        return []
    if problem == "broken":
        # Today's spending is unknown, so the day counts as spent; the file
        # starts afresh, and the next Berlin day has its full cap.
        state = _new_state()
        state["days"][day_key] = {"usd": cap, "requests": 0, "searches": 0,
                                  "note": f"{BUDGET_FILE} could not be read at "
                                          f"{now.isoformat(timespec='seconds')}: the cap counts as spent"}
        print(f"{tag} sends nothing: {BUDGET_FILE} could not be read as a budget, so today's spending "
              "is not known and the day's cap counts as spent; the file starts afresh")
        try:
            save_budget(state)
        except Exception as e:
            print(f"{tag} the fresh budget file could not be written ({type(e).__name__})")
        REPORT["stopped"] = "the budget file could not be read; the day's cap counts as spent"
        REPORT["cost_today_usd"] = cap
        source_cadence.SKIPPED[SOURCE] = "the day's cap counts as spent"
        return []

    est = estimate_request_usd(state)
    day = state["days"].setdefault(day_key, {"usd": 0.0, "requests": 0, "searches": 0})
    runs_left = remaining_runs(now)
    share = max(0.0, cap - day["usd"]) / runs_left
    REPORT.update(cost_today_usd=round(day["usd"], 4), run_share_usd=round(share, 4))
    if day["usd"] + est > cap:
        print(f"{tag} no request: ${day['usd']:.2f} of the ${cap:.2f} daily cap is spent today "
              f"(a request is reckoned at ${est:.2f})")
        REPORT["stopped"] = "the day's cap is reached"
        source_cadence.SKIPPED[SOURCE] = "the day's cap is reached"
        return []
    if est > share:
        print(f"{tag} no request: this run's share of the daily cap is ${share:.2f} ({runs_left} runs "
              f"left today, ${day['usd']:.2f} of ${cap:.2f} spent), a request is reckoned at ${est:.2f}")
        REPORT["stopped"] = "this run's share of the daily cap is less than one request"
        source_cadence.SKIPPED[SOURCE] = "its share of the daily cap is less than one request"
        return []
    print(f"{tag} up to ${share:.2f} this run ({runs_left} runs left today, ${day['usd']:.2f} of "
          f"${cap:.2f} spent, a request reckoned at ${est:.2f})")

    spent = {"run": 0.0, "write_failed": False}

    def book(cost_usd: float, searches: int, assumed: bool = False) -> None:
        day["usd"] = round(day["usd"] + cost_usd, 6)
        day["requests"] += 1
        day["searches"] += searches
        spent["run"] += cost_usd
        REPORT["requests"] += 1
        REPORT["searches"] += searches
        REPORT["cost_run_usd"] = round(REPORT["cost_run_usd"] + cost_usd, 4)
        if assumed:
            REPORT["cost_assumed_usd"] = round(REPORT["cost_assumed_usd"] + cost_usd, 4)
        REPORT["cost_today_usd"] = round(day["usd"], 4)
        try:
            save_budget(state)
        except Exception as e:
            spent["write_failed"] = True
            REPORT["stopped"] = REPORT["stopped"] or "the budget file could not be written"
            print(f"{tag} the budget file could not be written ({type(e).__name__}): no further request this run")

    def affordable() -> str:
        """Why the next request may not be sent, or ""."""
        if time.monotonic() - started > TIME_LIMIT_SECONDS:
            return "the time for web search in this run is up"
        if day["usd"] + est > cap:
            return "the day's cap is reached"
        if spent["run"] + est > share:
            return _SHARE_USED
        return ""

    def send(client, request):
        """(answer as data, raw answer) or raises after booking what it may have cost."""
        try:
            raw = client.beta.messages.create(**request)
        except Exception as e:
            reason, maybe_carried_out = _error_reason(e)
            if maybe_carried_out:
                book(est, 0, assumed=True)       # it may have been carried out and billed
            raise _Stop(reason) from e
        answer = _as_dict(raw)
        try:
            cost = request_cost(answer)
        except Exception:                        # never leave a paid answer unbooked
            book(est, 0, assumed=True)
        else:
            book(cost["usd"], cost["searches"])
        return answer, raw

    rows: list[dict] = []
    kept_links: set = set()
    dropped = REPORT["rows_dropped"]
    client = None
    for group in _groups_in_turn():
        if spent["write_failed"]:
            REPORT["stopped"] = "the budget file could not be written"
            break
        reason = affordable()
        if reason:
            REPORT["stopped"] = reason
            break
        request = build_request(group, today)
        try:
            if client is None:
                client = _client()
            answer, raw = send(client, request)
            answers = [answer]
            if answer.get("stop_reason") == "pause_turn":
                # A long server-side turn was paused: sent back once, as the
                # docs say, with the same tools and container.
                reason = affordable() or ("the budget file could not be written" if spent["write_failed"] else "")
                if reason:
                    print(f"{tag} {group['id']}: the paused turn is left ({reason})")
                else:
                    again = dict(request, messages=request["messages"] + [
                        {"role": "assistant", "content": getattr(raw, "content", None) or answer.get("content")}])
                    container = answer.get("container")
                    if isinstance(container, dict) and container.get("id"):
                        again["container"] = container["id"]
                    answer, raw = send(client, again)
                    answers.append(answer)
        except _Stop as stop:
            print(f"{tag} {group['id']}: request failed, {stop}; the run goes on without web search")
            REPORT["stopped"] = str(stop)
            break
        except Exception as e:                   # anything unforeseen: never stop the run
            reason, _ = _error_reason(e)
            print(f"{tag} {group['id']}: {reason}; the run goes on without web search")
            REPORT["stopped"] = reason
            break

        source_cadence.mark(f"group|{group['id']}")
        REPORT["groups"].append(group["id"])
        stop_reason = answer.get("stop_reason")
        if stop_reason == "refusal":
            details = answer.get("stop_details") if isinstance(answer.get("stop_details"), dict) else {}
            REPORT["refusals"] += 1
            print(f"{tag} {group['id']}: the answer was refused (category: {details.get('category') or 'none'}); "
                  "no rows from it")
            if REPORT["refusals"] >= REFUSALS_PER_RUN:
                REPORT["stopped"] = f"{REFUSALS_PER_RUN} answers were refused"
                break
            continue
        if stop_reason == "pause_turn":
            print(f"{tag} {group['id']}: the turn is still paused; no rows from it")
            continue
        postings = reported_postings(answer)
        if postings is None:
            REPORT["no_report"] += 1
            print(f"{tag} {group['id']}: no report in the answer (stop reason {stop_reason}); no rows from it")
            continue
        if stop_reason == "max_tokens":
            print(f"{tag} {group['id']}: the answer was cut off at max_tokens; its complete postings are kept")
        links = result_links(answers)
        for posting in postings:
            row = _row(posting, links, kept_links, dropped, now, started)
            if row is not None:
                rows.append(row)
                scrapers._WEB_SEARCH_PARTIAL.append(row)
        print(f"{tag} {group['id']}: {len(postings)} postings reported; {len(rows)} rows kept so far")

    REPORT["rows_kept"] = len(rows)
    REPORT["rows_by_hand"] = sum(1 for r in rows if r.get("_by_hand"))
    print(f"{tag} {REPORT['requests']} requests, {REPORT['searches']} searches, {len(rows)} rows kept "
          f"({REPORT['rows_by_hand']} by hand), dropped: {dict(dropped) or 'none'}; "
          f"${REPORT['cost_run_usd']:.2f} this run, ${REPORT['cost_today_usd']:.2f} today of ${cap:.2f}"
          + (f"; stopped: {REPORT['stopped']}" if REPORT["stopped"] else ""))
    return rows


class _Stop(Exception):
    """A request failed; the reason ends web search for this run."""


def _drop(dropped: dict, why: str) -> None:
    dropped[why] = dropped.get(why, 0) + 1


def _row(posting, links: dict, kept_links: set, dropped: dict, now: datetime, started: float):
    """A job row for one reported posting, or None (counted in `dropped`)."""
    if not isinstance(posting, dict) or not all(isinstance(posting.get(f), str) for f in _FIELDS) \
            or not posting["title"].strip():
        _drop(dropped, "incomplete posting")
        return None
    key = _norm_url(posting["url"])
    if not key:
        _drop(dropped, "no usable link")
        return None
    if key not in links:
        _drop(dropped, "link not among the search results")
        return None
    url = links[key]                            # the link as the search returned it
    if _blocked(url):
        _drop(dropped, "blocked site or job board")
        return None
    if key in kept_links:
        _drop(dropped, "the same link again")
        return None
    title = _clip(posting["title"], 200)
    if scrapers._WEB_LISTING_TITLE_RE.search(title):
        _drop(dropped, "a list of jobs, not one ad")
        return None
    kept_links.add(key)
    summary = _clip(posting["summary"], 1200)
    # The ad itself, read through the robots guard. Past the time limit, or
    # when the page gives no ad text, the row is listed by hand.
    page = ""
    if time.monotonic() - started <= TIME_LIMIT_SECONDS:
        try:
            page = scrapers._fetch_full_description(url) or ""
        except Exception:
            page = ""
    by_hand = len(page.strip()) < MIN_PAGE_CHARS
    text = summary if by_hand else page
    location = _clip(posting["location"], 120) or scrapers._extract_location_hint(text)
    row = scrapers.job(title=title, company=_clip(posting["company"], 120) or _company_from_host(url),
                       location=location, url=url, source=SOURCE, description=text,
                       posted_at=_posted(posting["posted"], now))
    if by_hand:
        row["_by_hand"] = True
    return row


def email_line(report: dict) -> str:
    """"Web search: N searches, $X this run, $Y today of the $Z daily cap." ("" when not
    active), with what stopped it unless that was the usual end of the run's share."""
    if not report or not report.get("active"):
        return ""
    n = _int(report.get("searches"))
    line = (f"Web search: {n} search{'' if n == 1 else 'es'}, ${float(report.get('cost_run_usd') or 0):.2f} "
            f"this run, ${float(report.get('cost_today_usd') or 0):.2f} today of the "
            f"${float(report.get('daily_cap_usd') or 0):.2f} daily cap")
    stopped = report.get("stopped")
    return line + (f" (stopped: {stopped})." if stopped and stopped != _SHARE_USED else ".")
