"""
web_search.py - web search through the Claude API (source "ClaudeWebSearch"),
in place of Brave until 13 December 2026.

The owner's decision of 4 December 2026: until 13 December no Brave, only the
free sources and the Claude API, and a full run with web search every two
hours over all the job boards, the open web and the large employers. This
module is the web search of that decision.

One request per group of searches: the model (claude-sonnet-5-5 by default,
the owner's choice of 4 December; JOBHUNTER_WEB_SEARCH_MODEL=claude-opus-5-5
switches back) runs the web search server tool with dynamic filtering and
hands back what it found through a strict client tool, report_postings.
Several searchers run at once (JOBHUNTER_WEB_SEARCH_SEARCHERS, default 5),
each taking the next group in turn. Structured output (output_config.format)
is not used: the API refuses it together with citations, and web search
always returns citations. A refusal comes back as a normal answer with
stop_reason "refusal"; `fallbacks: "default"` lets the API retry it on the
model it recommends for the refusal's category. Neither, nor any API error,
stops the run: an error ends that searcher only, with its reason in the log.

What is kept: a posting whose link is one of the links the searches of that
answer returned (the link is kept as the search returned it), not on a blocked
site or job board, and not a list of jobs by its title. Each page is then read
through the robots guard (scrapers._fetch_full_description); a page that
gives no ad text puts the row on the list to check by hand, because the
model's summary of a search result is never scored as if it were the ad.
Since 11 December a page gives ad text only when it is the ad (ad_page.verdict:
not a list of jobs, a search page, a home page or a site's header, and the
reported title on it); a row listed by hand says why in one sentence
(_hand_note), and the run counts the reasons (REPORT["by_hand_why"]). Such a
row carries its reason (_page_not_ad) and the text read from its page
(_page_text, for the place checks), not the mark of a row known by title only:
it takes every check on its summary and goes to the list at the end
(main._web_rows_by_hand). The rows then take the pipeline's own web-search
checks (main._WEB_SEARCH_SOURCES).

Money: a daily cap in US dollars (JOBHUNTER_WEB_SEARCH_DAILY_USD, default 7),
kept per Berlin date in web_search_budget.json in the state bucket and spread
over the day's remaining runs. Before a request starts, its highest likely
cost is reserved (max_request_usd); it starts only when the run's share and
the day's cap both hold with every open reservation counted, so searchers
running at once can never pass them together, and a run may start fewer
searchers than it has. When the answer arrives, the reservation gives way to
the cost worked out from its usage at the prices below, written to that file
at once, also in a dry run (the money is spent all the same).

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
import threading
import time
import urllib.parse
from datetime import date, datetime, timedelta

import ad_page
import scrapers
import source_cadence
import storage

SOURCE = "ClaudeWebSearch"
# The two models this source may use; both run adaptive thinking (the request
# leaves `thinking` out), reject forced tool use and take fallbacks "default".
MODELS = ("claude-sonnet-5-5", "claude-opus-5-5")
MODEL = MODELS[0]
# The version the documentation names for dynamic filtering on both models;
# web_search_20260318 adds only a response-inclusion option this code leaves
# at its default, and the tool reference lists both versions as current.
TOOL_TYPE = "web_search_20260209"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
BUDGET_FILE = "web_search_budget.json"
UNTIL_DEFAULT = date(2026, 12, 13)
DAILY_USD_DEFAULT = 7.0           # the owner's cap of 4 December 2026 (9.0 until then)
SEARCHERS_DEFAULT = 5
SEARCHERS_LIMIT = 10
EFFORTS = ("low", "medium", "high", "xhigh", "max")
EFFORT_DEFAULT = "medium"           # the documented starting point for multistep tool use
MAX_USES_DEFAULT = 8
MAX_USES_LIMIT = 20
RUN_HOURS_DEFAULT = 2.0
# Room for the model's thinking, the code it writes to filter search results,
# and a report of up to 20 postings.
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
# The input a request is reserved for. The server-side loop reads its whole
# context again on every turn; with dynamic filtering a request is expected
# to use some 30,000 to 50,000 input tokens in all, so this is about three
# times that.
INPUT_ALLOWANCE_TOKENS = 150_000
SEARCH_USD = 10.0 / 1000            # $10 per 1,000 searches; a failed search is not billed
MAX_POSTINGS = 25                   # read from one answer at most (the prompt asks for 20)
MIN_PAGE_CHARS = 500                # less page text than this: listed by hand (main._WEB_MIN_CHARS)
# A page not read because the time for web search in this run was up (2026-12-11).
NOT_READ = "not read in this run's time"
NOT_READ_NOTE = "Its page was not read in this run's time, so it has no score."
# The text kept from a page that is not the ad, for the place checks (2026-12-11, _row).
PAGE_TEXT_CHARS = 5000
REFUSALS_PER_SEARCHER = 2
KEEP_DAYS = 14
# The usual end of a run that sent requests: not a fault, so not in the email line.
_SHARE_USED = "this run's share of the daily cap is used"

# US dollars per million tokens (platform.claude.com pricing, 4 December 2026).
# A refused request can be finished by a fallback model at its own prices; a
# model not in this list is priced at the highest current list price, so the
# cap is never undercounted.
PRICES = {
    "claude-sonnet-5-5": {"in": 2.00, "out": 10.00, "w5m": 2.50, "w1h": 4.00, "read": 0.10},
    "claude-sonnet-5": {"in": 2.00, "out": 10.00, "w5m": 2.50, "w1h": 4.00, "read": 0.20},
    "claude-opus-5-5": {"in": 4.00, "out": 20.00, "w5m": 5.00, "w1h": 8.00, "read": 0.20},
    "claude-opus-5": {"in": 5.00, "out": 25.00, "w5m": 6.25, "w1h": 10.00, "read": 0.50},
    "claude-opus-4-8": {"in": 5.00, "out": 25.00, "w5m": 6.25, "w1h": 10.00, "read": 0.50},
}
UNKNOWN_PRICE = {"in": 10.00, "out": 50.00, "w5m": 12.50, "w1h": 20.00, "read": 1.00}
# Where fallbacks "default" can send a refused request (documentation): Claude
# Sonnet 5.5 to Claude Sonnet 5, Claude Opus 5.5 to Claude Opus 5 or 4.8. A
# reservation is priced at the dearest of the model and these.
FALLBACK_MODELS = {"claude-sonnet-5-5": ("claude-sonnet-5",),
                   "claude-opus-5-5": ("claude-opus-5", "claude-opus-4-8")}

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
# at the default $7 a day a simulated day of twelve runs pays for 22 requests
# at $0.30 each and 12 at $0.58 (a whole reservation), so every group is
# searched at least once a day.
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


def model_name() -> tuple[str, str]:
    """(model, note): JOBHUNTER_WEB_SEARCH_MODEL when it names one of MODELS,
    else the default with a note for the log (a typo must not reach a model
    whose prices this module does not know)."""
    raw = os.environ.get("JOBHUNTER_WEB_SEARCH_MODEL", "").strip().lower()
    if not raw or raw in MODELS:
        return (raw or MODEL), ""
    return MODEL, f"JOBHUNTER_WEB_SEARCH_MODEL '{raw[:40]}' is not one of {', '.join(MODELS)}: {MODEL} is used"


def searchers() -> int:
    """JOBHUNTER_WEB_SEARCH_SEARCHERS: searchers at once, held to 1 to SEARCHERS_LIMIT."""
    try:
        value = int(os.environ.get("JOBHUNTER_WEB_SEARCH_SEARCHERS", "").strip())
    except ValueError:
        return SEARCHERS_DEFAULT
    return max(1, min(SEARCHERS_LIMIT, value))


def max_request_usd(model: str = MODEL) -> float:
    """What one request is reserved at before it starts: the input allowance
    and a full max_tokens of output at the dearest price of the model and its
    fallback models, and every search max_uses allows."""
    prices = [_price(m) for m in (model, *FALLBACK_MODELS.get(model, ()))]
    tokens = (INPUT_ALLOWANCE_TOKENS * max(p["in"] for p in prices)
              + MAX_TOKENS * max(p["out"] for p in prices)) / 1e6
    return round(tokens + max_uses() * SEARCH_USD, 4)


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


def build_request(group: dict, today: date, model: str = MODEL) -> dict:
    """The keyword arguments of client.beta.messages.create for one group."""
    return {
        "model": model,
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


def request_cost(answer: dict, model: str = MODEL) -> dict:
    """US dollars of one answer: tokens at the prices above plus the searches.
    usage.iterations has one entry per attempt (a refused attempt and the
    fallback model that finished it, or the turns of the server-side loop),
    each with its model; the top-level usage covers the last attempt only.
    The larger of the two sums counts. `model` is the one asked for, used when
    the answer names none."""
    usage = answer.get("usage") if isinstance(answer.get("usage"), dict) else {}
    model = str(answer.get("model") or model)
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
    return {"active": False, "model": "", "requests": 0, "searches": 0, "rows_kept": 0, "rows_by_hand": 0,
            "rows_dropped": {}, "by_hand_why": {}, "cost_run_usd": 0.0, "cost_assumed_usd": 0.0,
            "cost_today_usd": 0.0, "daily_cap_usd": 0.0, "run_share_usd": 0.0, "reserve_usd": 0.0,
            "searchers_started": 0, "searchers": [], "groups": [], "stopped": "", "refusals": 0, "no_report": 0}


class _Stop(Exception):
    """A request failed; the reason ends that searcher's work for this run."""


class _Budget:
    """The money of one run, shared by its searchers. A request may start only
    when its reservation fits the run's share and the day's cap together with
    every reservation still open, so requests running at once can never pass
    either. Booking an answer replaces its reservation with the cost worked
    out from the usage and writes the budget file at once."""

    def __init__(self, state: dict, day: dict, cap: float, share: float, reserve: float, started: float):
        self.state, self.day, self.cap, self.share, self.reserve = state, day, cap, share, reserve
        self.started = started
        self.cond = threading.Condition()
        self.spent = 0.0                # booked in this run
        self.reserved = 0.0             # reservations still open
        self.open = 0
        self.write_failed = False

    def _why_not(self) -> str:
        if self.write_failed:
            return "the budget file could not be written"
        if time.monotonic() - self.started > TIME_LIMIT_SECONDS:
            return "the time for web search in this run is up"
        # The share is the usual limit; the day's cap is checked as well, so
        # nothing can pass it even if an answer cost more than its reservation.
        if self.spent + self.reserved + self.reserve > self.share + 1e-9:
            return _SHARE_USED
        if self.day["usd"] + self.reserved + self.reserve > self.cap + 1e-9:
            return "the day's cap is reached"
        return ""

    def take(self) -> str:
        """Reserve one request: "" when granted, else why not. While other
        requests are open it waits, because their answers may free money."""
        with self.cond:
            while True:
                why = self._why_not()
                if not why:
                    self.reserved += self.reserve
                    self.open += 1
                    return ""
                if self.open == 0 or why.startswith(("the budget file", "the time")):
                    return why
                self.cond.wait(timeout=5.0)

    def give_back(self) -> None:
        """A reservation that was not used: no request reached the API."""
        with self.cond:
            self.reserved = max(0.0, self.reserved - self.reserve)
            self.open = max(0, self.open - 1)
            self.cond.notify_all()

    def book(self, cost_usd: float, searches: int, assumed: bool, stats: dict) -> None:
        """One answer (or a request that may have been carried out): its cost
        replaces its reservation, and the budget file is written."""
        with self.cond:
            self.reserved = max(0.0, self.reserved - self.reserve)
            self.open = max(0, self.open - 1)
            self.day["usd"] = round(self.day["usd"] + cost_usd, 6)
            self.day["requests"] += 1
            self.day["searches"] += searches
            self.spent += cost_usd
            for figures in (REPORT, stats):
                figures["requests"] += 1
                figures["searches"] += searches
            stats["cost_usd"] = round(stats["cost_usd"] + cost_usd, 4)
            REPORT["cost_run_usd"] = round(REPORT["cost_run_usd"] + cost_usd, 4)
            if assumed:
                REPORT["cost_assumed_usd"] = round(REPORT["cost_assumed_usd"] + cost_usd, 4)
            REPORT["cost_today_usd"] = round(self.day["usd"], 4)
            try:
                save_budget(self.state)
            except Exception as e:
                self.write_failed = True
                print(f"  [{SOURCE}] the budget file could not be written ({type(e).__name__}): "
                      "no further request this run")
            self.cond.notify_all()


class _Shared:
    """What the searchers of one run build together: rows, links kept, drops."""

    def __init__(self, groups):
        self.lock = threading.Lock()
        self.left = list(groups)
        self.rows: list = []
        self.kept_links: set = set()
        self.dropped: dict = {}
        self.hand_why: dict = {}

    def next_group(self):
        with self.lock:
            return self.left.pop(0) if self.left else None

    def drop(self, why: str) -> None:
        with self.lock:
            self.dropped[why] = self.dropped.get(why, 0) + 1

    def by_hand(self, why: str) -> None:
        """A row listed by hand because its page is not the ad (2026-12-11)."""
        with self.lock:
            self.hand_why[why] = self.hand_why.get(why, 0) + 1

    def claim(self, key: str) -> bool:
        """True the first time a link is kept in this run."""
        with self.lock:
            if key in self.kept_links:
                return False
            self.kept_links.add(key)
            return True

    def add(self, row: dict) -> None:
        with self.lock:
            self.rows.append(row)
            scrapers._WEB_SEARCH_PARTIAL.append(row)

    def count(self, key: str) -> None:
        with self.lock:
            REPORT[key] += 1


def _searcher(n: int, client, budget: _Budget, shared: _Shared, model: str, today: date,
              now: datetime, started: float) -> dict:
    """One searcher: reserve, take the next group, ask, book, keep rows, until
    the money, the time or the groups run out, or an error ends this searcher
    (the others go on). Every reservation is booked or given back."""
    tag = f"  [{SOURCE}] searcher {n}"
    stats = {"searcher": n, "asked": 0, "requests": 0, "searches": 0, "cost_usd": 0.0, "groups": [],
             "refusals": 0, "stopped": ""}

    def send(request):
        stats["asked"] += 1
        try:
            raw = client.beta.messages.create(**request)
        except Exception as e:
            reason, maybe_carried_out = _error_reason(e)
            if maybe_carried_out:
                budget.book(budget.reserve, 0, True, stats)     # it may have been carried out and billed
            else:
                budget.give_back()                              # refused before any work: not billed
            raise _Stop(reason) from e
        answer = _as_dict(raw)
        try:
            cost = request_cost(answer, model)
        except Exception:                                       # never leave a paid answer unbooked
            budget.book(budget.reserve, 0, True, stats)
        else:
            budget.book(cost["usd"], cost["searches"], False, stats)
        return answer, raw

    while True:
        why = budget.take()
        if why:
            stats["stopped"] = why
            break
        try:
            group = shared.next_group()
            request = build_request(group, today, model) if group else None
        except Exception as e:
            budget.give_back()
            stats["stopped"] = _error_reason(e)[0]
            break
        if group is None:
            budget.give_back()                                  # every group has been taken
            break
        try:
            answer, raw = send(request)
            answers = [answer]
            if answer.get("stop_reason") == "pause_turn":
                # A long server-side turn was paused: sent back once, as the
                # docs say, with the same tools and container.
                why = budget.take()
                if why:
                    print(f"{tag} {group['id']}: the paused turn is left ({why})")
                else:
                    try:
                        again = dict(request, messages=request["messages"] + [
                            {"role": "assistant", "content": getattr(raw, "content", None) or answer.get("content")}])
                        container = answer.get("container")
                        if isinstance(container, dict) and container.get("id"):
                            again["container"] = container["id"]
                    except Exception:
                        budget.give_back()
                        raise
                    answer, raw = send(again)
                    answers.append(answer)
        except _Stop as stop:
            print(f"{tag} {group['id']}: request failed, {stop}; this searcher stops, the others go on")
            stats["stopped"] = str(stop)
            break
        except Exception as e:                                  # anything unforeseen
            reason, _ = _error_reason(e)
            print(f"{tag} {group['id']}: {reason}; this searcher stops, the others go on")
            stats["stopped"] = reason
            break

        source_cadence.mark(f"group|{group['id']}")
        stats["groups"].append(group["id"])
        stop_reason = answer.get("stop_reason")
        if stop_reason == "refusal":
            details = answer.get("stop_details") if isinstance(answer.get("stop_details"), dict) else {}
            stats["refusals"] += 1
            shared.count("refusals")
            print(f"{tag} {group['id']}: the answer was refused (category: {details.get('category') or 'none'}); "
                  "no rows from it")
            if stats["refusals"] >= REFUSALS_PER_SEARCHER:
                stats["stopped"] = f"{REFUSALS_PER_SEARCHER} answers were refused"
                break
            continue
        if stop_reason == "pause_turn":
            print(f"{tag} {group['id']}: the turn is still paused; no rows from it")
            continue
        postings = reported_postings(answer)
        if postings is None:
            shared.count("no_report")
            print(f"{tag} {group['id']}: no report in the answer (stop reason {stop_reason}); no rows from it")
            continue
        if stop_reason == "max_tokens":
            print(f"{tag} {group['id']}: the answer was cut off at max_tokens; its complete postings are kept")
        links = result_links(answers)
        kept = 0
        for posting in postings:
            row = _row(posting, links, shared, now, started)
            if row is not None:
                shared.add(row)
                kept += 1
        print(f"{tag} {group['id']}: {len(postings)} postings reported, {kept} kept")
    return stats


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
    model, note = model_name()
    if note:
        print(f"{tag} {note}")
    REPORT["model"] = model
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

    reserve = max_request_usd(model)
    day = state["days"].setdefault(day_key, {"usd": 0.0, "requests": 0, "searches": 0})
    runs_left = remaining_runs(now)
    share = max(0.0, cap - day["usd"]) / runs_left
    REPORT.update(cost_today_usd=round(day["usd"], 4), run_share_usd=round(share, 4), reserve_usd=reserve)
    if day["usd"] + reserve > cap:
        print(f"{tag} no request: ${day['usd']:.2f} of the ${cap:.2f} daily cap is spent today "
              f"(a request is reserved at ${reserve:.2f})")
        REPORT["stopped"] = "the day's cap is reached"
        source_cadence.SKIPPED[SOURCE] = "the day's cap is reached"
        return []
    if reserve > share:
        print(f"{tag} no request: this run's share of the daily cap is ${share:.2f} ({runs_left} runs "
              f"left today, ${day['usd']:.2f} of ${cap:.2f} spent), a request is reserved at ${reserve:.2f}")
        REPORT["stopped"] = "this run's share of the daily cap is less than one request"
        source_cadence.SKIPPED[SOURCE] = "its share of the daily cap is less than one request"
        return []
    count = min(searchers(), len(GROUPS))
    print(f"{tag} {model}: up to ${share:.2f} this run ({runs_left} runs left today, ${day['usd']:.2f} of "
          f"${cap:.2f} spent), up to {count} searchers, a request reserved at ${reserve:.2f}")
    try:
        client = _client()
    except Exception as e:
        reason, _ = _error_reason(e)
        print(f"{tag} no client: {reason}; the run goes on without web search")
        REPORT["stopped"] = reason
        return []

    budget = _Budget(state, day, cap, share, reserve, started)
    shared = _Shared(_groups_in_turn())
    results: list = [None] * count

    def work(i: int) -> None:
        try:
            results[i] = _searcher(i + 1, client, budget, shared, model, today, now, started)
        except Exception as e:                                  # a fault of the searcher itself
            results[i] = {"searcher": i + 1, "asked": 0, "requests": 0, "searches": 0, "cost_usd": 0.0,
                          "groups": [], "refusals": 0, "stopped": _error_reason(e)[0]}

    threads = [threading.Thread(target=work, args=(i,), daemon=True, name=f"web-search-{i + 1}")
               for i in range(count)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + TIME_LIMIT_SECONDS + REQUEST_TIMEOUT_SECONDS + 300
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))

    stats = [s for s in results if s]
    reasons = [s["stopped"] for s in stats if s.get("stopped")]
    odd = list(dict.fromkeys(r for r in reasons if r != _SHARE_USED))
    with shared.lock:
        rows = list(shared.rows)
        REPORT["rows_dropped"] = dict(shared.dropped)
        REPORT["by_hand_why"] = dict(shared.hand_why)
    # Rows without ad text: a page that is not the ad (_page_not_ad, 2026-12-11) or,
    # with JOBHUNTER_WEB_AD_CHECK=off, a page under MIN_PAGE_CHARS (_by_hand).
    REPORT.update(searchers=[dict(s) for s in stats], searchers_started=sum(1 for s in stats if s["asked"]),
                  groups=[g for s in stats for g in s["groups"]],
                  stopped="; ".join(odd) if odd else (_SHARE_USED if reasons else ""),
                  rows_kept=len(rows),
                  rows_by_hand=sum(1 for r in rows if r.get("_by_hand") or r.get("_page_not_ad")))
    print(f"{tag} {REPORT['searchers_started']} searchers, {REPORT['requests']} requests, {REPORT['searches']} "
          f"searches, {len(rows)} rows kept ({REPORT['rows_by_hand']} by hand{_why_counts(REPORT['by_hand_why'])}), "
          f"dropped: {REPORT['rows_dropped'] or 'none'}; ${REPORT['cost_run_usd']:.2f} this run, "
          f"${REPORT['cost_today_usd']:.2f} today of ${cap:.2f}"
          + (f"; stopped: {REPORT['stopped']}" if REPORT["stopped"] else ""))
    return rows


def _why_counts(whys: dict) -> str:
    """": 2 a list of jobs, 1 too little text" for the run's summary line ("" when none)."""
    if not whys:
        return ""
    return ": " + ", ".join(f"{n} {why}" for why, n in sorted(whys.items(), key=lambda kv: (-kv[1], kv[0])))


def _row(posting, links: dict, shared: _Shared, now: datetime, started: float):
    """A job row for one reported posting, or None (the reason counted)."""
    if not isinstance(posting, dict) or not all(isinstance(posting.get(f), str) for f in _FIELDS) \
            or not posting["title"].strip():
        shared.drop("incomplete posting")
        return None
    key = _norm_url(posting["url"])
    if not key:
        shared.drop("no usable link")
        return None
    if key not in links:
        shared.drop("link not among the search results")
        return None
    url = links[key]                            # the link as the search returned it
    if _blocked(url):
        shared.drop("blocked site or job board")
        return None
    title = _clip(posting["title"], 200)
    if scrapers._WEB_LISTING_TITLE_RE.search(title):
        shared.drop("a list of jobs, not one ad")
        return None
    if not shared.claim(key):
        shared.drop("the same link again")
        return None
    summary = _clip(posting["summary"], 1200)
    # The ad itself, read through the robots guard. Past the time limit, or
    # when the page gives no ad text, the row is listed by hand.
    # 2026-12-11: a page gives ad text only when it is the ad (ad_page.verdict
    # on what the same answer says about itself): on 10 and 11 December a home
    # page, two job lists, two search pages and two career-page headers of 500
    # characters or more were scored. A row listed by hand says why
    # (_hand_note), and the reason is counted. JOBHUNTER_WEB_AD_CHECK=off keeps
    # the 500-character rule.
    check = ad_page.check_on()
    page, facts, read = "", {}, False
    if time.monotonic() - started <= TIME_LIMIT_SECONDS:
        read = True
        try:
            if check:
                page = scrapers._fetch_full_description(url, facts=facts) or ""
            else:
                page = scrapers._fetch_full_description(url) or ""
        except Exception:
            page = ""
    why = ""
    if check:
        text, why = ad_page.verdict(title, page, facts, MIN_PAGE_CHARS) if read else ("", NOT_READ)
        by_hand = not text
    else:
        by_hand = len(page.strip()) < MIN_PAGE_CHARS
        text = page
    if by_hand:
        text = summary
    location = _clip(posting["location"], 120) or scrapers._extract_location_hint(text)
    row = scrapers.job(title=title, company=_clip(posting["company"], 120) or _company_from_host(url),
                       location=location, url=url, source=SOURCE, description=text,
                       posted_at=_posted(posting["posted"], now))
    if by_hand and why:
        # 2026-12-11 (follow-up): a row whose page is not the ad is no row
        # known by title only. It carries the reason (_page_not_ad) and its
        # note, takes the pipeline's checks on its summary, and goes to the
        # list to check by hand after all of them (main._web_rows_by_hand); its
        # page is not asked again. The text read from the page is kept beside
        # it (_page_text, PAGE_TEXT_CHARS at most) for the place checks only:
        # a real ad read as a list of jobs said "100% remote within Germany"
        # there, and its snippet named Berlin alone.
        row["_page_not_ad"] = why
        row["_hand_note"] = NOT_READ_NOTE if why == NOT_READ else ad_page.hand_note(why)
        if page.strip():
            row["_page_text"] = page.strip()[:PAGE_TEXT_CHARS]
        shared.by_hand(why)
    elif by_hand:
        row["_by_hand"] = True                  # JOBHUNTER_WEB_AD_CHECK=off: the 500-character rule
    return row


def email_line(report: dict) -> str:
    """"Web search: N searches, $X this run, $Y today of the $Z daily cap." ("" when not
    active), with how many searchers asked, and what stopped it unless that was the
    usual end of the run's share."""
    if not report or not report.get("active"):
        return ""
    n = _int(report.get("searches"))
    line = (f"Web search: {n} search{'' if n == 1 else 'es'}, ${float(report.get('cost_run_usd') or 0):.2f} "
            f"this run, ${float(report.get('cost_today_usd') or 0):.2f} today of the "
            f"${float(report.get('daily_cap_usd') or 0):.2f} daily cap")
    started = _int(report.get("searchers_started"))
    stopped = report.get("stopped") if report.get("stopped") != _SHARE_USED else ""
    extra = [f"{started} searcher{'' if started == 1 else 's'}"] if started else []
    extra += [f"stopped: {stopped}"] if stopped else []
    return line + (f" ({'; '.join(extra)})." if extra else ".")
