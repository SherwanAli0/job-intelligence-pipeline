"""The follow-up of 9 December 2026 together, where its parts meet.

Two parts were built on the combined changes of 4 December: the scoring part (a
key for every job of a request, German demands in more wordings, a refused German
cap that no longer raises a score the ad's own level stands behind) and the
Workday part (links with the site, refusals left alone for the run, retry counts
kept for ads that were not asked). These tests hold where the two meet, through
the real graph and nodes.

1. A Workday row in a request whose answer is shifted: no verdict of another job
   lands on it, it is emailed with the link that carries the site, and a Workday
   job still without a verdict keeps that link in its kept row.
2. A Workday ad read from its page (the link with the site, the later text fetch)
   meets the German check like an ad the Workday reader read: a German demand
   followed by a plus heading that the page's text puts on the same line is
   still a demand, and German as a plus is still no demand.
3. A job kept without a score whose source lists it again without the ad's text
   (its Workday employer refused the single ad in this run) takes the text kept
   for it and is judged. Before, the job went to the retry of ads without text,
   which waits for the employer to answer, and its kept text was dropped
   (JOBHUNTER_SCORE_RETRY_TEXT=off).
4. The kept rows of jobs without a score, the counts of ads without text and the
   slow-source cadence over three runs: a run that leaves Workday out judges the
   kept Workday row, keeps the count of the Workday ad without text and does not
   count Workday as a source that delivered; the next Workday read resolves it.
5. The run statistics: the key check is counted under scoring, and a run's line
   has the keys of 4 December and the rows without their ad text of the
   follow-up, no more and no fewer.
6. The warnings in the email: a job without a score is said first, Workday ads
   that wait for their text are no warning, and the run statistics keep the same
   lines.
7. A Workday job emailed before under the link without the site comes back with
   the working link, and so with a new id: the emailed memory still blocks it,
   whether the emailed record names its place (since 1 December) or not.

No test asks the model or a job site: storage is held in memory, the model is a
fake, every request goes to a script through the guarded calls, and connections
are refused.
"""
import copy
import json
import os
import re
import socket
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest

import application_kit
import config
import liveness
import main
import metrics
import notifier
import scorer
import scrapers
import source_cadence
import sweep

H45 = "claude-haiku-4-5-20251001"
UTC = timezone.utc
BONN = "Bonn, North Rhine-Westphalia, Germany"
AD = ("You will build data pipelines and machine learning models with Python and SQL in an "
      "international team. We offer flexible hours, mentoring and the chance to work on real "
      "products with experienced colleagues who support you from the first day on. ")
ACME = ("acme", "wd5", "AcmeCareers", "student")      # one Workday employer with one search string
HOST = "acme.wd5.myworkdayjobs.com"
SITE_LINK = f"https://{HOST}/AcmeCareers/job/"         # the start of every link with the site
NO_KEY = "q000"                                         # never a key: 0 is no sign of a key
SWITCHES = ("JOBHUNTER_REFUSALS_LEFT_ALONE", "JOBHUNTER_WORKDAY_LINK_SITE", "JOBHUNTER_BODY_RETRY_KEEP_COUNT",
            "JOBHUNTER_SCORE_RETRY_ROWS", "JOBHUNTER_SCORE_RETRY_EXEMPT", "JOBHUNTER_SCORE_RETRY_TEXT",
            "JOBHUNTER_SCORE_REASK", "JOBHUNTER_SAME_JOB", "JOBHUNTER_OTHER_SITE", "DISABLE_BATCH_API",
            "JOBHUNTER_GERMAN_SENTENCES", "JOBHUNTER_GERMAN_PHRASES", "JOBHUNTER_GERMAN_WORDINGS",
            "JOBHUNTER_GERMAN_ADS", "JOBHUNTER_SCORE_CAP_RAISE", "JOBHUNTER_SCORE_CAP_REFUSE",
            "JOBHUNTER_SCORE_CAP", "JOBHUNTER_SLOW_SOURCE_HOURS", "JOBHUNTER_WEB_MIN_CHARS",
            "JOBHUNTER_TEXT_FETCH_WAIT", "JOBHUNTER_REFUSED_PAGE_LATER", "JOBHUNTER_BODY_RETRY_ROWS")


def _ago(**delta):
    return (datetime.now(UTC) - timedelta(**delta)).isoformat(timespec="seconds")


def _job(title, company, id, source="indeed", description=AD * 3):
    return {"id": id, "title": title, "company": company, "location": BONN, "source": source,
            "url": f"https://jobs.example.org/{id}", "description": description, "posted_at": _ago(hours=5),
            "score": 0, "reason": ""}


def _wd_title(word):
    return f"Working Student Data Science {word} (m/f/d)"


def _posting(word):
    """One posting in the Workday list answer."""
    return {"title": _wd_title(word), "locationsText": "Bonn, Germany",
            "externalPath": f"/job/Bonn/Working-Student-Data-Science-{word}_R{len(word)}{word[:2]}",
            "postedOn": "Posted Today"}


def _new_run():
    """What scrape_all does when a run begins: no employer has refused or been read yet."""
    scrapers._wd_run_reset()
    with scrapers._BODY_LOCK:
        scrapers._TEXT_REFUSED.clear()
        scrapers._BODY_OUTCOMES.clear()
    scrapers._wd_answers_reset()


class _Resp:
    def __init__(self, status=200, data=None, text=""):
        self.status_code, self._data, self.text, self.headers = status, data, text, {}
        self.content = text.encode("utf-8")

    def json(self):
        return self._data if self._data is not None else {}


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """Every test: its own run audit and records, the candidate's German at B1, no connection out."""
    monkeypatch.setattr(main, "_RUN_AUDIT", [])

    def refuse(*args, **kwargs):
        raise OSError("tests make no connections")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    direct = []
    monkeypatch.setattr(scrapers.requests, "get", lambda *a, **k: direct.append(a) or _Resp(599))
    monkeypatch.setattr(scrapers.requests, "post", lambda *a, **k: direct.append(a) or _Resp(599))
    monkeypatch.setattr(scrapers, "SCRAPE_WORKERS", 1)
    monkeypatch.setattr(scrapers, "_LINKEDIN_SLOW_LANE_WORKERS", 1)
    monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", set())
    monkeypatch.setattr(scrapers, "_WD_BASE_URLS", set())      # the base pass's links stay this test's
    monkeypatch.setattr(scrapers, "TITLE_IS_TECH", getattr(scrapers, "TITLE_IS_TECH", None))
    monkeypatch.setattr(scorer.time, "sleep", lambda *_: None)
    monkeypatch.setattr(scorer, "SCORE_KEYS", True)
    monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1 (B2 in progress)")
    for key in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)
    monkeypatch.setattr(source_cadence, "SKIPPED", {})
    monkeypatch.setattr(main, "_SKIPPED_SOURCES", frozenset())
    monkeypatch.setattr(liveness, "LAST_WARNINGS", [])
    for name in SWITCHES:
        monkeypatch.delenv(name, raising=False)
    _new_run()
    yield
    _new_run()
    assert direct == [], "a request went past the guarded calls"


# -- fakes --------------------------------------------------------------------------------------------
class Sites:
    """The Workday employer acme and the job pages, answering from scripts: the list
    answers and the single-ad answers are status codes taken in turn (200 when a
    script runs out). The single ad and the public page of a posting carry the same
    ad (`html`); a Workday page link without the site answers 404, as production showed."""

    def __init__(self, monkeypatch):
        self.postings, self.lists, self.details, self.pages = [], [], [], []
        self.html = "<p>" + AD * 2 + "</p>"
        self.asked = []
        monkeypatch.setattr(scrapers, "_guarded_post", self.post)
        monkeypatch.setattr(scrapers, "_guarded_get", self.get)
        monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)

    def post(self, url, **kw):
        self.asked.append(("list", url))
        status = self.lists.pop(0) if self.lists else 200
        return _Resp(status, {"jobPostings": list(self.postings) if status == 200 else [], "facets": []})

    def get(self, url, **kw):
        parts = urlsplit(url)
        if "/wday/cxs/" in parts.path:
            self.asked.append(("detail", url))
            status = self.details.pop(0) if self.details else 200
            return _Resp(status, {"jobPostingInfo": {"jobDescription": self.html}})
        self.asked.append(("page", url))
        if parts.netloc.endswith(".myworkdayjobs.com") and not re.match(r"^/[^/]+/job/", parts.path):
            return _Resp(404)
        status = self.pages.pop(0) if self.pages else 200
        page = ('<html><head><script type="application/ld+json">'
                + json.dumps({"@context": "https://schema.org", "@type": "JobPosting",
                              "title": "Working Student Data Science", "description": self.html})
                + "</script></head><body></body></html>")
        return _Resp(status, text=page if status == 200 else "")

    def count(self, kind):
        return sum(1 for k, _u in self.asked if k == kind)

    def urls(self, kind):
        return [u for k, u in self.asked if k == kind]


def _titles(kw) -> list:
    return re.findall(r"^\[\d+\] Title: (.*)$", kw["messages"][0]["content"], re.M)


def _keys(kw) -> list:
    return re.findall(r"^    Key: (\S+)$", kw["messages"][0]["content"], re.M)


def _own(kw, score_of, wrong=()):
    """Every job's own verdict with its key (score None: left out); a title in `wrong`
    gets a key that is no job's."""
    titles, keys = _titles(kw), _keys(kw)
    return [{"key": NO_KEY if t in wrong else keys[i], "index": i, "score": score_of(t), "reason": "Tier 1 match"}
            for i, t in enumerate(titles) if score_of(t) is not None]


def _shifted(kw, score_of):
    """The answer of 7 December: at each index the verdict, and the key, of the next
    job; the last job gets its own."""
    titles, keys = _titles(kw), _keys(kw)
    last = len(titles) - 1
    return [{"key": keys[min(i + 1, last)], "index": i, "score": score_of(titles[min(i + 1, last)]),
             "reason": "Tier 1 match"} for i in range(len(titles))]


class Model:
    """messages.create for the scorer: `reply(request, n)` gives the verdicts of call n."""

    def __init__(self, reply):
        self.calls = []
        outer = self

        class _Messages:
            @staticmethod
            def create(**kw):
                outer.calls.append(kw)
                text = json.dumps({"scores": reply(kw, len(outer.calls))})
                return NS(content=[NS(type="text", text=text)], stop_reason="end_turn", usage=None)
        self.messages = _Messages()

    def asked_for(self, title) -> int:
        return sum(1 for kw in self.calls if title in _titles(kw))

    def text_shown(self, title) -> str:
        """The ad text the last request that named `title` showed for it."""
        for kw in reversed(self.calls):
            content = kw["messages"][0]["content"]
            for block in content.split("\n\n["):
                if f"Title: {title}\n" in block:
                    return block
        return ""


def _scores(table, default=70):
    return lambda title: table.get(title, default)


@pytest.fixture
def world(monkeypatch):
    """The real graph and nodes over storage in memory: the Workday reader, the other
    sources' rows, the filters, the later text fetch, the scorer with the fake model,
    the email and node_persist. The model is the default scoring model, Claude Haiku 4.5."""
    import graph
    store = {}

    def key(name):
        return os.path.basename(str(name))

    monkeypatch.setattr(main.storage, "read_text", lambda name: store.get(key(name)))
    monkeypatch.setattr(main.storage, "write_text", lambda name, text: store.__setitem__(key(name), text))
    monkeypatch.setattr(main.storage, "append_line",
                        lambda name, line: store.__setitem__(key(name), store.get(key(name), "") + line + "\n"))
    monkeypatch.setattr(main, "_skill_radar", lambda jobs: None)
    monkeypatch.setattr(main, "add_to_notion", lambda top: None)
    monkeypatch.setattr(config, "is_catchup", lambda today=None: False)
    monkeypatch.setattr(application_kit, "enrich_with_kits", lambda top, persist=True: None)
    monkeypatch.setattr(liveness, "drop_closed", lambda jobs: (list(jobs), []))
    monkeypatch.setattr(metrics, "publish", lambda **kw: None)
    monkeypatch.setattr(sweep, "save", lambda: None)
    monkeypatch.setattr(sweep, "begin", lambda: None)
    monkeypatch.setattr(sweep, "overdue", lambda *a, **k: [])
    monkeypatch.setattr(source_cadence, "save", lambda marks: True)
    monkeypatch.setattr(scrapers, "jobspy_lane_warnings", lambda: [])
    monkeypatch.setattr(scrapers, "WATCHLIST_STATUS", {})
    monkeypatch.setattr(scrapers, "WORKDAY_CXS_TENANTS", [ACME])
    monkeypatch.setattr(scorer, "HAIKU_MODEL", H45)
    sites = Sites(monkeypatch)
    emails = []

    def send(jobs, warnings=None, notes=None, by_hand=None):
        emails.append({"jobs": [j["id"] for j in jobs], "urls": [j.get("url") for j in jobs],
                       "titles": [j.get("title") for j in jobs], "warnings": list(warnings or []),
                       "html": notifier._build_html(jobs, warnings, notes, by_hand)})
        return True
    monkeypatch.setattr(main, "send_email", send)

    def run(rows=(), reply=None, workday=True):
        """One delivered email run. `workday=False` is a run that leaves Workday out, as the
        cadence does on four of five two-hourly runs. Returns the email, or None."""
        def scrape_all():
            _new_run()
            found = scrapers.scrape_workday_cxs() if workday else []
            if not workday:
                source_cadence.SKIPPED["Workday-CXS"] = "read every 10 h"
            return found + copy.deepcopy(list(rows))
        monkeypatch.setattr(main, "scrape_all", scrape_all)
        model = Model(reply or (lambda kw, n: _own(kw, _scores({}))))
        monkeypatch.setattr(scorer, "client", model)
        before = len(emails)
        graph.build_graph({"scrape": main.node_scrape, "filter": main.node_filter, "score": main.node_score,
                           "rank": main.node_rank, "notify": main.node_notify,
                           "persist": main.node_persist}).invoke({"dry_run": False}, {"recursion_limit": 25})
        run.model = model
        return emails[-1] if len(emails) > before else None

    run.sites = sites
    run.store = store
    run.seen = lambda: json.loads(store.get("seen_jobs.json") or "{}")
    run.file = lambda name: json.loads(store.get(name) or "{}")
    run.stats = lambda: [json.loads(line) for line in (store.get("run_stats.jsonl") or "").splitlines() if line]
    return run


def _wd_id(word):
    """The id the Workday reader gives the posting: its link carries the site."""
    p = _posting(word)
    return scrapers.make_id(f"https://{HOST}/AcmeCareers{p['externalPath']}", p["title"], "acme")


PLATFORM, FORECAST = _wd_title("Platform"), _wd_title("Forecasting")
PRICING = _job("Working Student Data Science Pricing (m/f/d)", "Beta Analytics GmbH", "beta-1")
TOOLING = _job("Working Student Data Science Tooling (m/f/d)", "Gamma Data GmbH", "gamma-1")


# -- 1. Workday rows and the score keys ----------------------------------------------------------------
class TestWorkdayRowsAndTheScoreKeys:
    def test_a_shifted_answer_gives_a_workday_row_its_own_verdict_and_the_email_its_working_link(self, world):
        world.sites.postings = [_posting("Platform"), _posting("Forecasting")]
        table = {PLATFORM: 74, FORECAST: 30, PRICING["title"]: 66, TOOLING["title"]: 20}
        mail = world([PRICING, TOOLING],
                     lambda kw, n: _shifted(kw, _scores(table)) if n == 1 else _own(kw, _scores(table)))
        assert len(world.model.calls) == 2 and len(_titles(world.model.calls[0])) == 4
        assert world.model.asked_for(PLATFORM) == (2 if _titles(world.model.calls[0])[-1] != PLATFORM else 1)
        assert sorted(mail["titles"]) == sorted([PLATFORM, PRICING["title"]])
        (link,) = [u for u, t in zip(mail["urls"], mail["titles"]) if t == PLATFORM]
        assert link.startswith(SITE_LINK) and link in mail["html"]
        (line,) = world.stats()
        assert line["scoring"]["key_mismatch"] == 3 and line["scoring"]["unscored"] == 0
        scored = {r["title"]: r["score"] for r in main._RUN_AUDIT if r.get("stage") == "score"}
        assert scored == table                               # no verdict landed on another job

    def test_a_workday_job_still_without_a_verdict_keeps_its_working_link_for_the_next_run(self, world):
        world.sites.postings = [_posting("Platform")]
        mail = world([PRICING], lambda kw, n: _own(kw, _scores({}), wrong=(PLATFORM,)))
        assert mail["jobs"] == ["beta-1"] and mail["warnings"][0].startswith("1 job got no score")
        (kept,) = world.file("score_retry_jobs.json").values()
        assert kept["url"].startswith(SITE_LINK) and kept["source"] == "Workday-CXS"
        assert kept["description"].startswith("You will build")
        assert _wd_id("Platform") not in world.seen() and world.file("score_retry.json") == {_wd_id("Platform"): 1}
        assert world.stats()[-1]["scoring"]["key_mismatch"] >= 1


# -- 2. a Workday ad read from its page meets the German check ------------------------------------------
GLUED_DEMAND = ("<p>" + AD + "</p><p>Very good English and German skills (both min. C1) "
                "<strong>Nice-to-haves</strong> First experience with process automation tools</p>")
GERMAN_PLUS = "<p>" + AD + "</p><p>German is a plus. Our working language is English.</p>"


class TestAWorkdayAdFromItsPageMeetsTheGermanCheck:
    @pytest.mark.parametrize("detail", [200, 500], ids=["read-by-the-reader", "read-from-its-page"])
    def test_a_german_demand_before_a_plus_heading_stops_the_ad_on_either_path(self, world, detail):
        world.sites.postings = [_posting("Platform")]
        world.sites.details = [detail]
        world.sites.html = GLUED_DEMAND
        mail = world([PRICING])
        assert world.sites.count("page") == (1 if detail == 500 else 0)
        assert all(u.startswith(SITE_LINK) for u in world.sites.urls("page"))
        assert mail["jobs"] == ["beta-1"] and world.model.asked_for(PLATFORM) == 0
        (row,) = [r for r in main._RUN_AUDIT if r.get("stage") == "score" and r["title"] == PLATFORM]
        assert row["category"] == "german_required" and "min c1" in row["reason"].lower()
        assert _wd_id("Platform") in world.seen()            # judged: it is not asked again

    def test_the_page_puts_the_plus_heading_on_the_line_of_the_demand(self, world):
        world.sites.postings = [_posting("Platform")]
        world.sites.details = [500]
        world.sites.html = GLUED_DEMAND
        rows = scrapers.scrape_workday_cxs()
        assert main._fill_missing_bodies(rows) == []
        assert "(both min. C1) Nice-to-haves First experience" in rows[0]["description"]

    @pytest.mark.parametrize("detail", [200, 500], ids=["read-by-the-reader", "read-from-its-page"])
    def test_german_as_a_plus_lets_the_ad_through_on_either_path(self, world, detail):
        world.sites.postings = [_posting("Platform")]
        world.sites.details = [detail]
        world.sites.html = GERMAN_PLUS
        mail = world([PRICING])
        assert sorted(mail["titles"]) == sorted([PLATFORM, PRICING["title"]])
        assert world.model.asked_for(PLATFORM) == 1


# -- 3. a job kept without a score, listed again without its text ---------------------------------------
class TestAKeptJobListedAgainWithoutItsText:
    def _first_run(self, world):
        """Run 1: the Workday ad has its text and the model gives it no verdict."""
        world.sites.postings = [_posting("Platform")]
        mail = world([PRICING], lambda kw, n: _own(kw, _scores({PLATFORM: None})))
        assert mail["jobs"] == ["beta-1"] and _wd_id("Platform") in world.file("score_retry_jobs.json")

    def test_it_takes_its_kept_text_when_its_employer_refuses_the_single_ad(self, world):
        self._first_run(world)
        world.sites.details = [429]                          # run 2: the single ad is refused
        mail = world([TOOLING], lambda kw, n: _own(kw, _scores({PLATFORM: 72, TOOLING["title"]: 20})))
        assert world.sites.urls("detail")[-1].startswith(f"https://{HOST}/wday/cxs/")
        assert world.sites.count("page") == 0                # its text is there: no page is asked
        assert mail["jobs"] == [_wd_id("Platform")] and mail["urls"][0].startswith(SITE_LINK)
        assert world.model.text_shown(PLATFORM).count("You will build") >= 1
        assert _wd_id("Platform") in world.seen()
        assert world.file("score_retry.json") == {} and world.file("score_retry_jobs.json") == {}
        assert world.file("body_retry.json") == {}

    def test_with_the_switch_off_it_waits_for_its_text_and_its_kept_text_is_dropped(self, world, monkeypatch):
        self._first_run(world)
        monkeypatch.setenv("JOBHUNTER_SCORE_RETRY_TEXT", "off")
        world.sites.details = [429]
        mail = world([_job("Working Student Data Science Billing (m/f/d)", "Beta Analytics GmbH", "beta-2")])
        assert world.model.asked_for(PLATFORM) == 0 and _wd_id("Platform") not in mail["jobs"]
        assert world.file("body_retry.json") == {_wd_id("Platform"): 0}   # held: its site refused
        assert world.file("score_retry_jobs.json") == {}
        assert _wd_id("Platform") not in world.seen()

    def test_a_row_listed_again_with_its_text_is_read_as_it_comes(self, world):
        self._first_run(world)
        world.sites.html = "<p>" + AD * 2 + "Updated in December: the team now works on forecasting.</p>"
        mail = world([TOOLING], lambda kw, n: _own(kw, _scores({PLATFORM: 72, TOOLING["title"]: 20})))
        assert mail["jobs"] == [_wd_id("Platform")]
        assert "Updated in December" in world.model.text_shown(PLATFORM)

    def test_only_a_row_without_text_takes_the_kept_text(self, monkeypatch):
        store = {}
        monkeypatch.setattr(main.storage, "read_text", lambda name: store.get(os.path.basename(str(name))))
        kept = {i: main._retry_row(_job(f"Working Student Data Science {i} (m/f/d)", "Delta GmbH", i))
                for i in ("stub", "short", "text", "hand", "seen")}
        kept["empty"] = main._retry_row(_job("Working Student Data Science empty (m/f/d)", "Delta GmbH", "empty",
                                             description="N/A"))
        store["score_retry_jobs.json"] = json.dumps(kept)
        store["score_retry.json"] = json.dumps({i: 1 for i in kept})
        listed = [dict(kept["stub"], description="View full job on Workday: https://x", _stub=True),
                  dict(kept["short"], description="Data science role in Bonn."),
                  dict(kept["text"], description=AD + "A newer text."),
                  dict(kept["hand"], description="Known by title only.", _by_hand=True),
                  dict(kept["seen"], description="", _stub=True),
                  dict(kept["empty"], description="", _stub=True)]
        assert main._score_retry_rows({"seen": "2026-12-09"}, listed) == []
        stub, short, text, hand, seen, empty = listed
        assert stub["description"] == kept["stub"]["description"] and "_stub" not in stub
        assert short["description"] == kept["short"]["description"]
        assert text["description"] == AD + "A newer text."
        assert hand["description"] == "Known by title only." and hand["_by_hand"] is True
        assert seen["_stub"] is True and empty["_stub"] is True


# -- 4. kept rows, counts of ads without text and the cadence -------------------------------------------
class TestKeptRowsCountsAndTheCadence:
    def test_three_runs_the_middle_one_without_workday(self, world, monkeypatch):
        # 2026-12-09, follow-up: the ids-only retry of 9 December, which JOBHUNTER_BODY_RETRY_ROWS=off
        # keeps; by default the kept row of the ad without text is asked in run 2 already
        # (tests/test_fixes_1209_text_fetch.py).
        monkeypatch.setenv("JOBHUNTER_BODY_RETRY_ROWS", "off")
        platform, forecast = _wd_id("Platform"), _wd_id("Forecasting")
        world.sites.postings = [_posting("Platform"), _posting("Forecasting")]
        world.sites.details = [200, 429]                     # Platform answered, Forecasting refused
        first = world([PRICING], lambda kw, n: _own(kw, _scores({PLATFORM: None})))
        assert first["jobs"] == ["beta-1"]
        assert world.file("score_retry.json") == {platform: 1}
        assert world.file("body_retry.json") == {forecast: 0}           # not asked: its site refused
        assert world.file("body_retry_from.json")[forecast]["source"] == "Workday-CXS"

        second = world([TOOLING], lambda kw, n: _own(kw, _scores({PLATFORM: 72, TOOLING["title"]: 20})),
                       workday=False)
        assert second["jobs"] == [platform] and second["urls"][0].startswith(SITE_LINK)
        assert world.file("body_retry.json") == {forecast: 0}           # kept: Workday was not read
        assert world.file("score_retry.json") == {} and world.file("score_retry_jobs.json") == {}
        assert platform in world.seen() and forecast not in world.seen()
        line = world.stats()[-1]
        assert "Workday-CXS" not in line["sources"] and line["sources_skipped"] == {"Workday-CXS": "read every 10 h"}
        assert not [w for w in second["warnings"] if "Workday" in w]

        world.sites.details = [200, 200]                     # run 3: the employer answers
        third = world([], lambda kw, n: _own(kw, _scores({FORECAST: 68})))
        assert third["jobs"] == [forecast]
        assert world.file("body_retry.json") == {} and forecast in world.seen()
        assert world.model.asked_for(PLATFORM) == 0          # seen in run 2: not judged again


# -- 5. the run statistics -----------------------------------------------------------------------------
RUN_KEYS = {"ts", "sources", "scraped", "deduped", "new", "drops", "dq", "digest", "near", "by_hand", "held_over",
            "closed", "track_mix", "email_ok", "warnings", "phases", "source_hours", "linkedin_lane", "web_search",
            "sources_skipped", "scrapers", "llm_cost_usd", "batch_means", "scoring", "tokens", "platform",
            "text_retry",      # 2026-12-09, follow-up: the rows without their ad text
            "workday_legacy",  # 2026-12-11: what the older Workday source's employers answered
            "indeed_lists", "ba_lists", "coverage"}   # 2026-12-28
SCORING_KEYS = {"unscored", "left_out", "cut_off", "asked_again", "capped", "cap_mismatch", "cap_ignored",
                "cap_refused", "cap_refused_kept", "cap_no_kind", "cap_unconfirmed", "key_mismatch",
                "cap_quote_kept", "refused", "fallback"}


class TestTheRunStatistics:
    def test_a_runs_line_keeps_its_keys_and_counts_the_key_check(self, world):
        world.sites.postings = [_posting("Platform"), _posting("Forecasting")]
        world.sites.details = [200, 429]
        world([PRICING, TOOLING], lambda kw, n: _shifted(kw, _scores({})) if n == 1 else _own(kw, _scores({})))
        (line,) = world.stats()
        assert set(line) == RUN_KEYS and set(line["scoring"]) == SCORING_KEYS
        assert line["scoring"]["key_mismatch"] == 2          # three jobs in the request, two shifted
        assert line["sources"] == {"Workday-CXS": 2, "indeed": 2}       # the row without text is a row read


# -- 6. the warnings in the email ----------------------------------------------------------------------
class TestTheWarningsInTheEmail:
    def test_a_job_without_a_score_is_said_first_and_ads_waiting_for_their_text_are_no_warning(self, world):
        world.sites.postings = [_posting("Platform"), _posting("Forecasting")]
        world.sites.details = [429]                          # no Workday text in this run
        mail = world([PRICING, TOOLING], lambda kw, n: _own(kw, _scores({}), wrong=(TOOLING["title"],)))
        assert mail["jobs"] == ["beta-1"]
        assert mail["warnings"][0].startswith("1 job got no score from the model in this run.")
        assert not [w for w in mail["warnings"] if "acme" in w or "Workday" in w or "refused" in w]
        assert world.stats()[-1]["warnings"] == mail["warnings"]
        assert world.file("body_retry.json") == {_wd_id("Platform"): 0, _wd_id("Forecasting"): 0}
        assert not {_wd_id("Platform"), _wd_id("Forecasting"), "gamma-1"} & set(world.seen())

    def test_verdicts_set_right_by_the_second_question_leave_no_warning(self, world):
        world.sites.postings = [_posting("Platform")]
        mail = world([PRICING, TOOLING],
                     lambda kw, n: _shifted(kw, _scores({})) if n == 1 else _own(kw, _scores({})))
        assert len(mail["jobs"]) == 3 and mail["warnings"] == []
        assert world.stats()[-1]["scoring"]["key_mismatch"] == 2


# -- 7. a Workday job emailed before under the link without the site ------------------------------------
class TestAWorkdayJobEmailedUnderItsOldLink:
    @pytest.mark.parametrize("with_place", [True, False], ids=["record-with-its-place", "record-before-1-december"])
    def test_it_is_not_emailed_again_under_its_working_link(self, world, with_place):
        p = _posting("Platform")
        old = {"id": "old-id", "title": PLATFORM, "company": "acme", "location": "Bonn, Germany",
               "url": f"https://{HOST}{p['externalPath']}", "source": "Workday-CXS", "posted_at": "", "score": 74}
        rec = main._shown_record(old, "top", "2026-12-02T10:05:00+00:00")
        if not with_place:                                   # records written before 1 December
            rec.pop("location")
            rec.pop("posted_at")
        world.store["shown_jobs.jsonl"] = json.dumps(rec) + "\n"
        world.sites.postings = [p]
        mail = world([PRICING])
        assert _wd_id("Platform") != scrapers.make_id(old["url"], PLATFORM, "acme")    # a new id
        assert mail["jobs"] == ["beta-1"] and world.model.asked_for(PLATFORM) == 0
        (row,) = [r for r in main._RUN_AUDIT if r.get("title") == PLATFORM]
        assert row["stage"] == "filter" and row["filter"].startswith("Already-digested")
        assert row["url"].startswith(SITE_LINK) and _wd_id("Platform") in world.seen()
