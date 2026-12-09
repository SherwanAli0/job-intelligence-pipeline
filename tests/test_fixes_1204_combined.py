"""The changes of 4 December 2026 together, where they meet.

1. Web-search rows (source ClaudeWebSearch) go through the same-job identity, the
   emailed filter and the list to check by hand like the rows of any other
   source. A row let through because the same role was emailed for another town
   says so in the list to check by hand as well.
2. A web-search row the model gave no score keeps its row and is judged again in
   the next run, also when the search does not find it again, and a row brought
   back that way does not count as the source delivering.
3. A refusal and its fallback model meet the rule for scores that are no whole
   number, the second question for left-out jobs and the halves; a job that both
   models leave without a score keeps its row for the next run.
4. The cost of a run: the scoring and the web search are added once, each at its
   own prices, and the web search never counts tokens in the scoring's figures.
5. Every warning and note in one email: the jobs without a score come first, five
   warnings are shown and the rest counted (all of them are in the run
   statistics), and all five grey notes are shown.
6. The slow sources and the LinkedIn lane: a LinkedIn-only read leaves the slow
   sources' marks alone, a run that leaves every slow source out still reads
   LinkedIn, and only a delivered run moves either kind of mark.
7. Scoring on Claude Sonnet 5.5 through the model switch, and its prices.
8. The owner's decision of 4 December: Claude Haiku 4.5 is the default scoring
   model again, the two-hourly schedule's inputs choose Claude Sonnet 5.5 at
   effort medium, the application kit asks the scoring model with that model's
   request rules, and the web search spends at most $7 a day by default.

No test asks the model, the web search or a job site: storage is held in memory
or in a temporary folder, the model is a fake, and connections are refused.
"""
import copy
import json
import os
import re
import socket
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

import application_kit
import config
import main
import notifier
import scorer
import scrapers
import source_cadence
import sweep
import web_search
from answer_keys import keyed_entries, keyed_response

H55 = "claude-haiku-5-5"
H45 = "claude-haiku-4-5-20251001"
S55 = "claude-sonnet-5-5"
UTC = timezone.utc
WEB = "ClaudeWebSearch"
BONN = "Bonn, North Rhine-Westphalia, Germany"
EN = ("You will build data pipelines and machine learning models with Python and SQL in an "
      "international team. We offer flexible hours, mentoring and the chance to work on real "
      "products with experienced colleagues who support you from the first day on. ")


def _ago(**delta):
    return (datetime.now(UTC) - timedelta(**delta)).isoformat(timespec="seconds")


def _job(title, company="Acme GmbH", location=BONN, source="Personio", id="x", description=EN * 3, **kw):
    j = {"id": id, "title": title, "company": company, "location": location, "source": source,
         "url": f"https://example.org/job/{id}", "description": description, "posted_at": _ago(hours=5),
         "score": 0, "reason": ""}
    j.update(kw)
    return j


def _web(title, company="Acme Analytics GmbH", location=BONN, id="w1", by_hand=False, **kw):
    """A row as web_search._row builds it: the page text, or the model's summary
    and the mark for the list to check by hand when the page gave no ad text."""
    url = f"https://careers.acme-analytics.de/jobs/{id}-werkstudent-data-science"
    row = _job(title, company, location, WEB, id, description=EN * 3, url=url, **kw)
    if by_hand:
        row.update(description="Working student role in data science; Python; English.", _by_hand=True)
    return row


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """Every test: its own run audit, no connection out, no pause."""
    monkeypatch.setattr(main, "_RUN_AUDIT", [])

    def refuse(*args, **kwargs):
        raise OSError("tests make no connections")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(scorer.time, "sleep", lambda *_: None)
    for key in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)
    for name in ("JOBHUNTER_SAME_JOB", "JOBHUNTER_OTHER_SITE", "JOBHUNTER_SCORE_RETRY_ROWS",
                 "JOBHUNTER_SCORE_RETRY_EXEMPT", "JOBHUNTER_SCORE_REASK", "DISABLE_BATCH_API",
                 "JOBHUNTER_WEB_PAGE_FILTER", "JOBHUNTER_WEB_MIN_CHARS", "JOBHUNTER_ROW_TAGS"):
        monkeypatch.delenv(name, raising=False)


# -- fakes --------------------------------------------------------------------------------------------
def _titles(kw) -> list[str]:
    return re.findall(r"^\[\d+\] Title: (.*)$", kw["messages"][0]["content"], re.M)


def _refusal(category="frontier_llm"):
    return NS(content=[], stop_reason="refusal", usage=None,
              stop_details=NS(type="refusal", category=category, explanation=None))


def _verdicts(entries):
    return NS(content=[NS(type="thinking", thinking="", signature="c2ln"),
                       NS(type="text", text=json.dumps({"scores": entries}))],
              stop_reason="end_turn", usage=None)


class Model:
    """messages.create for the scorer. `reply(model, titles, n)` gives a list of
    (title, score) pairs to answer with (score None: left out), "refusal", or a
    whole response. Each verdict carries the key of the job at its index
    (2026-12-09, answer_keys)."""

    def __init__(self, reply):
        self.calls = []
        outer = self

        class _Messages:
            @staticmethod
            def create(**kw):
                outer.calls.append(kw)
                titles = _titles(kw)
                got = reply(kw["model"], titles, len(outer.calls))
                if got == "refusal":
                    return _refusal()
                if isinstance(got, NS):
                    return keyed_response(got, kw)
                score_of = dict(got)
                return _verdicts(keyed_entries([{"index": i, "score": score_of[t], "reason": "Tier 1 match"}
                                                for i, t in enumerate(titles) if score_of.get(t) is not None], kw))
        self.messages = _Messages()

    def models(self):
        return [c["model"] for c in self.calls]


def _everyone(score=70, but=()):
    return lambda model, titles, n: [(t, None if t in but else score) for t in titles]


@pytest.fixture
def world(monkeypatch):
    """The real graph and nodes; every state file in memory, a fake model, no network.
    The scoring model is set by each test (scorer.HAIKU_MODEL), not taken from the default."""
    import graph
    import liveness
    import metrics
    store = {}

    def key(name):
        return os.path.basename(str(name))

    monkeypatch.setattr(main.storage, "read_text", lambda name: store.get(key(name)))
    monkeypatch.setattr(main.storage, "write_text", lambda name, text: store.__setitem__(key(name), text))
    monkeypatch.setattr(main.storage, "append_line",
                        lambda name, line: store.__setitem__(key(name), store.get(key(name), "") + line + "\n"))
    monkeypatch.setattr(main, "_fill_missing_bodies", lambda jobs: [])
    monkeypatch.setattr(main, "_skill_radar", lambda jobs: None)
    monkeypatch.setattr(main, "add_to_notion", lambda top: None)
    monkeypatch.setattr(config, "is_catchup", lambda today=None: False)
    monkeypatch.setattr(application_kit, "enrich_with_kits", lambda top, persist=True: None)
    monkeypatch.setattr(liveness, "drop_closed", lambda jobs: (list(jobs), []))
    monkeypatch.setattr(metrics, "publish", lambda **kw: None)
    monkeypatch.setattr(sweep, "save", lambda: None)
    monkeypatch.setattr(sweep, "begin", lambda: None)
    monkeypatch.setattr(sweep, "overdue", lambda *a, **k: [])
    monkeypatch.setattr(scrapers, "workday_warnings", lambda: [])
    monkeypatch.setattr(scrapers, "jobspy_lane_warnings", lambda: [])
    monkeypatch.setattr(scrapers, "WATCHLIST_STATUS", {})
    monkeypatch.setattr(scorer, "HAIKU_MODEL", H55)
    monkeypatch.setattr(scorer, "SCORER_FALLBACK_MODEL", H45)
    emails = []

    def send(jobs, warnings=None, notes=None, by_hand=None):
        emails.append({"jobs": [j["id"] for j in jobs], "warnings": list(warnings or []),
                       "notes": list(notes or []), "by_hand": [j["id"] for j in by_hand or []],
                       "html": notifier._build_html(jobs, warnings, notes, by_hand)})
        return True
    monkeypatch.setattr(main, "send_email", send)

    def run(rows, reply, during_scrape=None):
        def scrape_all():
            if during_scrape:
                during_scrape()
            return copy.deepcopy(rows)
        monkeypatch.setattr(main, "scrape_all", scrape_all)
        model = Model(reply)
        monkeypatch.setattr(scorer, "client", model)
        before = len(emails)
        graph.build_graph({"scrape": main.node_scrape, "filter": main.node_filter, "score": main.node_score,
                           "rank": main.node_rank, "notify": main.node_notify,
                           "persist": main.node_persist}).invoke({"dry_run": False}, {"recursion_limit": 25})
        run.model = model
        return emails[-1] if len(emails) > before else None

    run.store = store
    run.seen = lambda: json.loads(store.get("seen_jobs.json") or "{}")
    run.stats = lambda: [json.loads(line) for line in (store.get("run_stats.jsonl") or "").splitlines() if line]
    run.audit = lambda: [json.loads(line) for k, v in store.items() if k.startswith("audit_")
                         for line in v.splitlines() if line]
    return run


# -- 1. web-search rows like the rows of any other source -------------------------------------------
MUNICH_AD = _job("Werkstudent Data Science (m/w/d)", "Acme Analytics GmbH", "München, Germany", "Personio",
                 "muc", posted_at=_ago(days=20))
EMAILED_AT = "2026-11-20T10:00:00+00:00"


@pytest.fixture
def emailed_filter(monkeypatch):
    """node_filter offline over an emailed log. Returns (output, rows let through by id, drop notes by id)."""
    monkeypatch.setattr(main, "_fill_missing_bodies", lambda jobs: [])
    monkeypatch.setattr(main, "_skill_radar", lambda jobs: None)
    monkeypatch.setattr(config, "is_catchup", lambda today=None: False)

    def run(records, jobs):
        log = "".join(json.dumps(r) + "\n" for r in records)
        monkeypatch.setattr(main.storage, "read_text",
                            lambda name: log if str(name).endswith("shown_jobs.jsonl") else None)
        monkeypatch.setattr(main, "load_digested", lambda: {})
        jobs = [dict(j) for j in jobs]
        out = main.node_filter({"seen": {}, "all_jobs": jobs})
        drops = {r["id"]: r.get("why", "") for r in main._RUN_AUDIT if r.get("filter") == "Already-digested filter"}
        return out, {j["id"]: j for j in jobs if j["id"] not in drops}, drops
    return run


class TestWebSearchRowsLikeAnyOtherSource:
    def test_a_web_row_of_a_role_emailed_for_the_same_town_is_blocked(self, emailed_filter):
        row = _web("Werkstudent Data Science (m/w/d)", location="München, Germany", id="w-muc")
        out, through, drops = emailed_filter([main._shown_record(MUNICH_AD, "top", EMAILED_AT)], [row])
        assert "w-muc" in drops and "w-muc" not in through

    def test_a_web_row_for_another_town_goes_on_with_the_earlier_site(self, emailed_filter):
        row = _web("Werkstudent Data Science (m/w/d)", id="w-bonn")
        out, through, drops = emailed_filter([main._shown_record(MUNICH_AD, "top", EMAILED_AT)], [row])
        assert "w-bonn" in through and through["w-bonn"]["_other_site"][0]["towns"] == "München"
        assert [j["id"] for j in out["new_jobs"]] == ["w-bonn"]

    def test_a_row_to_check_by_hand_for_another_town_says_where_the_role_was_emailed(self, emailed_filter):
        row = _web("Werkstudent Data Science (m/w/d)", id="w-hand", by_hand=True)
        out, through, drops = emailed_filter([main._shown_record(MUNICH_AD, "top", EMAILED_AT)], [row])
        assert [j["id"] for j in out["by_hand"]] == ["w-hand"] and out["new_jobs"] == []
        html = notifier._build_html([], None, None, out["by_hand"])
        assert "To check by hand" in html
        assert "Same role emailed before for another site: München (20 Nov 2026)" in html

    def test_a_row_to_check_by_hand_without_an_earlier_site_has_no_such_note(self, emailed_filter):
        row = _web("Werkstudent Data Science (m/w/d)", id="w-new", by_hand=True)
        out, _, _ = emailed_filter([], [row])
        assert [j["id"] for j in out["by_hand"]] == ["w-new"]
        assert "Same role emailed before" not in notifier._build_html([], None, None, out["by_hand"])

    def test_a_web_copy_to_check_by_hand_gives_way_to_the_readable_copy_and_leaves_an_audit_row(self, world):
        board = _job("Working Student Data Engineering (m/f/d)", "Acme Analytics GmbH", BONN, "Greenhouse", "gh-1")
        copy_ = _web("Working Student Data Engineering (m/f/d)", id="w-copy", by_hand=True)
        mail = world([board, copy_], _everyone(72))
        assert mail["jobs"] == ["gh-1"] and mail["by_hand"] == []
        merged = [r for r in world.audit() if r.get("stage") == "merged"]
        assert [(r["id"], r["source"], r["into_id"]) for r in merged] == [("w-copy", WEB, "gh-1")]
        assert {"gh-1", "w-copy"} <= set(world.seen())


# -- 2. a web-search row without a score ----------------------------------------------------------
WEB_ROW = _web("Working Student Data Engineering (m/f/d)", "Delta Analytics GmbH", id="w-unscored")
OTHERS = [_job(f"Working Student Machine Learning {n} (m/f/d)", f"Other {n} GmbH", BONN, "indeed", f"o{n}")
          for n in range(3)]


class TestAWebSearchRowWithoutAScore:
    def test_it_keeps_its_row_and_is_judged_when_the_search_does_not_find_it_again(self, world):
        first = world([WEB_ROW, OTHERS[0]], _everyone(70, but=(WEB_ROW["title"],)))
        assert first["jobs"] == ["o0"] and "w-unscored" not in world.seen()
        (kept,) = json.loads(world.store["score_retry_jobs.json"]).values()
        assert kept["source"] == WEB and kept["url"] == WEB_ROW["url"] and "_by_hand" not in kept
        second = world([OTHERS[1]], _everyone(70))           # this run's searches found other ads
        assert sorted(second["jobs"]) == ["o1", "w-unscored"]
        assert "w-unscored" in world.seen()
        assert json.loads(world.store["score_retry.json"]) == {}

    def test_a_row_brought_back_does_not_count_as_the_source_delivering(self, world):
        world([WEB_ROW, OTHERS[0]], _everyone(70, but=(WEB_ROW["title"],)))
        world([OTHERS[1]], _everyone(70))
        first, second = world.stats()
        assert first["sources"] == {WEB: 1, "indeed": 1}
        assert second["sources"] == {"indeed": 1}            # the kept row is judged, not counted

    def test_a_row_to_check_by_hand_is_never_kept_for_a_score(self, world):
        row = _web("Working Student Data Engineering (m/f/d)", "Delta Analytics GmbH", id="w-hand", by_hand=True)
        mail = world([row, OTHERS[0]], _everyone(70))
        assert mail["by_hand"] == ["w-hand"] and "w-hand" in world.seen()
        assert json.loads(world.store.get("score_retry_jobs.json") or "{}") == {}


# -- 3. a refusal, the fallback model and the other answer rules -------------------------------------
def _ad(i, title=None):
    return scrapers.job(title or f"Werkstudent Data Science {i}", "Acme GmbH", "Bonn",
                        f"https://example.org/job/{i}", "Greenhouse",
                        "Python, SQL and pandas. Enrolled student, 15-20 hours a week, English-speaking team.")


class TestARefusalMeetsTheOtherAnswerRules:
    @pytest.fixture(autouse=True)
    def _fallback(self, monkeypatch):
        monkeypatch.setattr(scorer, "SCORER_FALLBACK_MODEL", H45)

    def test_a_fallback_answer_with_a_score_that_is_no_whole_number_goes_back_to_the_scoring_model(self, monkeypatch):
        jobs = [_ad(i) for i in range(3)]
        odd = jobs[2]["title"]

        def reply(model, titles, n):
            if model == H55:
                return "refusal"
            # the first answer of the fallback gives the third job 72.5
            return [(t, 72.5 if (t == odd and n == 2) else 66) for t in titles]
        model = Model(reply)
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_group(jobs, H55, "profile")
        assert model.models() == [H55, H45, H55, H45]
        assert [j["score"] for j in jobs] == [66, 66, 66]
        assert {j["_scored_by"] for j in jobs} == {H45}
        checks = scorer.SCORE_CHECKS
        assert (checks["refused"], checks["fallback"], checks["left_out"], checks["asked_again"]) == (2, 2, 1, 2)

    def test_the_fallback_requests_count_against_the_runs_limit_of_extra_requests(self, monkeypatch):
        monkeypatch.setattr(scorer, "_EXTRA_ASKS_MAX", 1)
        jobs = [_ad(i) for i in range(4)]
        model = Model(lambda model, titles, n: "refusal" if model == H55 else [(t, None) for t in titles])
        monkeypatch.setattr(scorer, "client", model)
        scored = scorer._score_batch(jobs, model=H55, cv_profile="profile")
        assert len(model.calls) == 3                     # two in the group, one more in the run's limit
        assert all(j["reason"].startswith(scorer.SCORER_FAILED_PREFIX) for j in scored)

    def test_a_job_both_models_leave_without_a_score_keeps_its_row_for_the_next_run(self, world):
        hard = _job("Working Student LLM Pretraining (m/f/d)", "Kappa AI GmbH", BONN, "indeed", "hard")

        def first(model, titles, n):
            if hard["title"] in titles:
                return "refusal" if model == H55 else [(t, None if t == hard["title"] else 70) for t in titles]
            return [(t, 70) for t in titles]
        mail = world([hard, OTHERS[0]], first)
        assert mail["jobs"] == ["o0"] and "hard" not in world.seen()
        assert any("got no score" in w for w in mail["warnings"])
        assert "hard" in json.loads(world.store["score_retry_jobs.json"])
        assert H45 in world.model.models()               # the fallback was asked before giving up
        second = world([OTHERS[1]], _everyone(70))
        assert sorted(second["jobs"]) == ["hard", "o1"]


# -- 4. the cost of a run ---------------------------------------------------------------------------
@pytest.fixture
def usage(monkeypatch):
    monkeypatch.setattr(scorer, "TOKEN_USAGE", {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
                                                "cache_write_1h": 0, "by_model": {}, "batched": False})
    return lambda **kw: NS(**dict({"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                                   "cache_creation_input_tokens": 0}, **kw))


def _persist(monkeypatch, tmp_path, state):
    """node_persist with every side effect held. Returns (run-stats line, metrics values)."""
    monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
    monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
    for name in ("save_seen", "save_digested", "_record_shown", "_archive_postings", "_write_audit",
                 "_update_source_registry"):
        monkeypatch.setattr(main, name, lambda *a, **k: None)
    monkeypatch.setattr(main, "_archive_scored", lambda scored, skip_ids=(): None)
    monkeypatch.setattr(main, "load_digested", lambda: {})
    lines, published = [], []
    monkeypatch.setattr(main, "_record_run_stats", lambda line: lines.append(line))
    import metrics
    monkeypatch.setattr(metrics, "publish", lambda **kw: published.append(kw))
    monkeypatch.setattr(sweep, "save", lambda: None)
    monkeypatch.setattr(source_cadence, "save", lambda marks: True)
    main.node_persist(dict({"dry_run": False, "seen": {}, "email_ok": True, "all_jobs": [], "scored": []},
                           **state))
    return lines[0], published[0]


class TestTheCostOfARun:
    def test_the_scoring_and_the_web_search_are_added_once(self, monkeypatch, tmp_path, usage):
        scorer._record_usage(H55, usage(input_tokens=40_000, output_tokens=6_000))
        assert scorer.estimated_cost_usd() == pytest.approx(0.007)
        line, published = _persist(monkeypatch, tmp_path, {"web_search": {"active": True, "cost_run_usd": 0.37}})
        assert line["llm_cost_usd"] == pytest.approx(0.377)
        assert published["llm_cost_usd"] == pytest.approx(0.377)
        assert line["web_search"]["cost_run_usd"] == 0.37
        assert line["tokens"]["input"] == 40_000 and line["tokens"]["output"] == 6_000

    def test_a_run_without_web_search_costs_the_scoring_alone(self, monkeypatch, tmp_path, usage):
        scorer._record_usage(H45, usage(input_tokens=10_000, output_tokens=2_000))
        line, _ = _persist(monkeypatch, tmp_path, {"web_search": {}})
        assert line["llm_cost_usd"] == pytest.approx(0.02)

    def test_the_web_search_counts_no_tokens_in_the_scorings_figures(self, monkeypatch, tmp_path, usage):
        now = datetime(2026, 12, 5, 13, 10, tzinfo=UTC)
        url = "https://careers.acme.de/jobs/123-working-student-data"
        answer = {"id": "msg_1", "type": "message", "role": "assistant", "model": S55, "stop_reason": "tool_use",
                  "stop_details": None,
                  "content": [{"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search",
                               "input": {"query": "werkstudent data bonn"}},
                              {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1",
                               "content": [{"type": "web_search_result", "url": url, "title": "result",
                                            "encrypted_content": "enc", "page_age": None}]},
                              {"type": "tool_use", "id": "toolu_1", "name": "report_postings",
                               "input": {"postings": [{"title": "Working Student Data Science (m/w/d)",
                                                       "company": "Acme GmbH", "location": "Bonn, Germany",
                                                       "url": url, "posted": "", "summary": "Data role."}]}}],
                  "usage": {"input_tokens": 20_000, "output_tokens": 5_000, "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0, "server_tool_use": {"web_search_requests": 1}}}

        class Client:
            calls = []

            def __init__(self):
                self.beta = NS(messages=NS(create=self.create))

            def create(self, **kw):
                Client.calls.append(kw)
                return NS(to_dict=lambda: copy.deepcopy(answer), content=copy.deepcopy(answer["content"]))
        monkeypatch.setattr(web_search, "BUDGET_FILE", str(tmp_path / "web_search_budget.json"))
        monkeypatch.setattr(source_cadence, "MARKS_FILE", str(tmp_path / "source_reads.json"))
        monkeypatch.setattr(web_search, "GROUPS", ({"id": "g0", "employers": ["Acme"], "place": "Bonn"},))
        monkeypatch.setattr(web_search, "_client", Client)
        monkeypatch.setattr(scrapers, "_fetch_full_description", lambda url: EN * 3)
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_SEARCHERS", "1")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-dummy")
        for name in ("JOBHUNTER_WEB_SEARCH_UNTIL", "JOBHUNTER_WEB_SEARCH_DAILY_USD", "JOBHUNTER_WEB_SEARCH_MODEL"):
            monkeypatch.delenv(name, raising=False)
        source_cadence.begin(now)
        web_search.REPORT.clear()
        before = copy.deepcopy(scorer.TOKEN_USAGE)
        try:
            rows = web_search.run(now)
            assert len(rows) == 1 and len(Client.calls) == 1
            assert web_search.REPORT["cost_run_usd"] == pytest.approx(20_000 * 2 / 1e6 + 5_000 * 10 / 1e6 + 0.01)
            assert scorer.TOKEN_USAGE == before and scorer.estimated_cost_usd() == 0
        finally:
            web_search.REPORT.clear()
            source_cadence.SKIPPED.clear()


# -- 5. every warning and note in one email ---------------------------------------------------------
def _stretch(state, since_h, until_h, read=0):
    now = datetime.now(UTC)
    at = lambda h: (now - timedelta(hours=h)).isoformat(timespec="seconds")   # noqa: E731
    return {"since": at(since_h), "until": at(until_h), "read": read, "at": at(until_h), "state": state, "said": ""}


class TestEveryWarningInOneEmail:
    def test_the_jobs_without_a_score_come_first_and_the_rest_is_counted(self, world, monkeypatch):
        new = _job("Working Student MLOps (m/f/d)", "Epsilon GmbH", BONN, "indeed", "new-1")
        last = _job("Working Student NLP (m/f/d)", "Smith & Jones GmbH", BONN, "indeed", "last-1")
        good = _job("Working Student Computer Vision (m/f/d)", "Theta GmbH", BONN, "indeed", "good-1")
        world.store["score_retry.json"] = json.dumps({"last-1": main._SCORE_RETRY_MAX - 1})
        monkeypatch.setattr(main, "_missed_run_warnings", lambda history, started: [
            "No email run since 05:00: a run was missed (the schedule may be off)."])
        monkeypatch.setattr(config, "source_window_narrowed", lambda: True)
        monkeypatch.setattr(scrapers, "WATCHLIST_STATUS", {"Acme": {"ok": True, "kept": 1, "listed": 4}})

        def during_scrape():
            scrapers.LINKEDIN_REPORT.update(done=40, searches=114, cut_short=0, switch="on", owed={
                "nrw|werkstudent": [_stretch("open", 14, 6, read=120), _stretch("read", 30, 20)],
                "nrw|praktikum": [_stretch("lost", 60, 50, read=40)]})
            source_cadence.SKIPPED.update({"Adzuna": "read every 10 h", "BraveSearch": "off until 2026-12-13"})
            web_search.REPORT.update(active=True, searches=12, cost_run_usd=0.61, cost_today_usd=3.2,
                                     daily_cap_usd=7.0, searchers_started=3, stopped="")
        mail = world([new, last, good], _everyone(70, but=(new["title"], last["title"])), during_scrape)
        warnings = mail["warnings"]
        assert len(warnings) == 6
        assert "the next runs try it again" in warnings[0]
        assert "not tried again" in warnings[1] and last["url"] in warnings[1]
        assert warnings[2].startswith("No email run since")
        assert [w.split(":")[1].strip()[:20] for w in warnings[3:]] == [
            "full lists that coul", "full lists that read", "full lists that lost"]
        html = mail["html"]
        assert html.count("⚠️") == 5 and "... and 1 more warning:" in html
        assert "Smith &amp; Jones GmbH" in html and "&amp;amp;" not in html
        assert "full lists that lost hours" not in html     # the sixth line: counted, and kept below
        assert "full lists that lost hours" in world.stats()[-1]["warnings"][5]
        notes = mail["notes"]
        assert len(notes) == 5
        for start in ("Internship watchlist", "Sources that delivered today", "Web search: 12 searches",
                      "Second run of the day", "LinkedIn: 40 of 114"):
            assert any(n.startswith(start) for n in notes) and start in html
        assert "Left out on purpose: " in html and "$7.00 daily cap (3 searchers)." in html


# -- 6. the slow sources and the LinkedIn lane --------------------------------------------------------
class TestSlowSourcesAndTheLinkedInLane:
    def _marks_saved(self, monkeypatch, tmp_path, **state):
        saved = []
        monkeypatch.setattr(sweep, "save", lambda: saved.append("search marks"))
        monkeypatch.setattr(source_cadence, "save", lambda marks: saved.append(("slow marks", dict(marks))) or True)
        monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
        monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
        for name in ("save_seen", "save_digested", "_record_shown", "_archive_postings", "_write_audit",
                     "_update_source_registry", "_record_run_stats"):
            monkeypatch.setattr(main, name, lambda *a, **k: None)
        monkeypatch.setattr(main, "_archive_scored", lambda scored, skip_ids=(): None)
        monkeypatch.setattr(main, "load_digested", lambda: {})
        import metrics
        monkeypatch.setattr(metrics, "publish", lambda **kw: None)
        main.node_persist(dict({"seen": {}, "all_jobs": [], "scored": [],
                                "source_marks": {"slow|Adzuna": "2026-12-05T12:00:00+00:00"}}, **state))
        return saved

    def test_only_a_delivered_run_moves_the_search_marks_and_the_slow_source_marks(self, monkeypatch, tmp_path):
        assert self._marks_saved(monkeypatch, tmp_path, dry_run=False, email_ok=True) == [
            "search marks", ("slow marks", {"slow|Adzuna": "2026-12-05T12:00:00+00:00"})]
        assert self._marks_saved(monkeypatch, tmp_path, dry_run=False, email_ok=False) == []
        assert self._marks_saved(monkeypatch, tmp_path, dry_run=True, email_ok=True) == []

    def test_a_linkedin_only_read_neither_reads_nor_moves_the_slow_source_marks(self, monkeypatch):
        import li_inbox
        store = {}
        monkeypatch.setattr(main.storage, "read_text", lambda name: store.get(os.path.basename(str(name))))
        monkeypatch.setattr(main.storage, "write_text",
                            lambda name, text: store.__setitem__(os.path.basename(str(name)), text))
        monkeypatch.setattr(main.storage, "append_line", lambda name, line: None)

        def untouched(*args, **kwargs):
            raise AssertionError("a LinkedIn-only read touched the slow sources' marks")
        for name in ("begin", "plan", "done", "mark", "save"):
            monkeypatch.setattr(source_cadence, name, untouched)
        monkeypatch.setattr(main, "load_seen", lambda: {})
        monkeypatch.setattr(li_inbox, "load", lambda skip_ids=(): [])
        monkeypatch.setattr(li_inbox, "save", lambda waiting, found, skip_ids=(): len(found))
        monkeypatch.setattr(sweep, "begin", lambda: None)
        monkeypatch.setattr(sweep, "save", lambda: None)
        monkeypatch.setattr(sweep, "hours_unread", lambda key, now=None: 6.0)
        monkeypatch.setattr(scrapers, "scrape_linkedin", lambda with_inbox=True: [
            _job("Working Student Data (m/f/d)", source="LinkedIn", id="li-1")])
        out = main.read_linkedin_only()
        assert out == {"found": 1, "kept": 1}
        assert "source_reads.json" not in store

    def test_a_run_that_leaves_every_slow_source_out_still_reads_linkedin(self, monkeypatch, tmp_path):
        now = datetime(2026, 12, 5, 13, 0, tzinfo=UTC)
        marks = {f"slow|{name}": (now - timedelta(hours=1)).isoformat() for name in source_cadence.SLOW_SOURCES}
        (tmp_path / "source_reads.json").write_text(json.dumps(marks), encoding="utf-8")
        monkeypatch.setattr(source_cadence, "MARKS_FILE", str(tmp_path / "source_reads.json"))
        monkeypatch.setattr(source_cadence, "_utcnow", lambda: now)
        monkeypatch.delenv("JOBHUNTER_SLOW_SOURCE_HOURS", raising=False)
        ran = []
        for name in dir(scrapers):
            if name.startswith("scrape_") and name not in ("scrape_all", "scrape_company_page") \
                    and callable(getattr(scrapers, name)):
                def stub(_name=name):
                    ran.append(_name)
                    return []
                stub.__name__ = name
                monkeypatch.setattr(scrapers, name, stub)
        try:
            scrapers.scrape_all()
            assert set(source_cadence.SKIPPED) >= set(source_cadence.SLOW_SOURCES)
            assert not {s for readers in source_cadence.SLOW_SOURCES.values() for s in readers} & set(ran)
            assert "scrape_linkedin" in ran and not any("LinkedIn" in s for s in source_cadence.SKIPPED)
        finally:
            source_cadence.SKIPPED.clear()
            source_cadence.begin(now)


# -- 7. scoring on Claude Sonnet 5.5 through the same switch ----------------------------------------
# The owner may choose Claude Sonnet 5.5 for scoring. Through JOBHUNTER_SCORER_MODEL it gets the
# request of Claude Haiku 5.5: adaptive thinking, the effort switch, no sampling field, the answer
# read from its text blocks, a declined group asked once on the fallback model with that model's own
# request. Its migration notes add two things: thinking switched off is "between_tools" ("disabled"
# is a 400 on this model, and only this model takes "between_tools"), and cache reads cost $0.10 per
# million, 0.05 of the input price.
import importlib
from pathlib import Path

SAMPLING = ("temperature", "top_p", "top_k")
ROOT = Path(__file__).resolve().parent.parent


def _schema_format():
    return {"type": "json_schema", "schema": scorer._SCORE_SCHEMA}


@pytest.fixture
def on_sonnet(monkeypatch):
    """The scorer as JOBHUNTER_SCORER_MODEL=claude-sonnet-5-5 sets it up (the first test below
    checks that the switch gives exactly these values)."""
    for name, value in (("HAIKU_MODEL", S55), ("SCORE_MAX_TOKENS", 16000), ("SCORER_THINKING", "adaptive"),
                        ("SCORER_EFFORT", "low"), ("SCORER_FALLBACK_MODEL", H45)):
        monkeypatch.setattr(scorer, name, value)


class BatchModel(Model):
    """Model plus messages.batches: `entry(params)` gives each entry's message."""

    def __init__(self, entry, reply):
        super().__init__(reply)
        outer = self
        self.requests = []

        class _Batches:
            def create(self, requests):
                outer.requests = requests
                return NS(id="batch_1", processing_status="in_progress")

            def retrieve(self, batch_id):
                return NS(id=batch_id, processing_status="ended")

            def results(self, batch_id):
                for r in outer.requests:
                    yield NS(custom_id=r["custom_id"],
                             result=NS(type="succeeded", message=keyed_response(entry(r["params"]), r["params"])))

            def cancel(self, batch_id):
                pass
        self.messages.batches = _Batches()


class TestScoringOnClaudeSonnet55:
    def test_the_switch_chooses_it_with_room_for_thinking(self, monkeypatch):
        for name in ("JOBHUNTER_SCORER_THINKING", "JOBHUNTER_SCORER_EFFORT", "JOBHUNTER_SCORER_FALLBACK_MODEL",
                     "JOBHUNTER_SCORE_MAX_TOKENS"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("JOBHUNTER_SCORER_MODEL", "Claude-Sonnet-5-5 ")
        try:
            importlib.reload(scorer)
            assert (scorer.HAIKU_MODEL, scorer.SCORE_MAX_TOKENS) == (S55, 16000)
            assert (scorer.SCORER_THINKING, scorer.SCORER_EFFORT, scorer.SCORER_FALLBACK_MODEL) == (
                "adaptive", "low", H45)
            assert scorer.scoring_settings() == (f"{S55} (thinking adaptive, effort low); "
                                                 f"a declined group is asked once on {H45}")
        finally:
            monkeypatch.delenv("JOBHUNTER_SCORER_MODEL")
            importlib.reload(scorer)

    def test_the_whole_direct_request(self, on_sonnet, monkeypatch):
        jobs = [_ad(0), _ad(1)]
        expected = {
            "model": S55, "max_tokens": 16000,
            "system": [{"type": "text", "text": scorer._system_prompt("profile"),
                        "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": scorer._build_prompt(jobs)}],
            "output_config": {"format": _schema_format(), "effort": "low"},
            "thinking": {"type": "adaptive"},
        }
        model = Model(_everyone(70))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=S55, cv_profile="profile")
        assert model.calls == [expected]
        assert [j["score"] for j in jobs] == [70, 70] and {j["_scored_by"] for j in jobs} == {S55}

    def test_the_whole_batch_request(self, on_sonnet, monkeypatch):
        jobs = [_ad(0), _ad(1)]
        expected = {
            "model": S55, "max_tokens": 16000,
            "system": [{"type": "text", "text": scorer._system_prompt("profile"),
                        "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            "messages": [{"role": "user", "content": scorer._build_prompt(jobs)}],
            "output_config": {"format": _schema_format(), "effort": "low"},
            "thinking": {"type": "adaptive"},
        }
        monkeypatch.setattr(scorer, "_BATCH_POLL_SECONDS", 0)
        fake = BatchModel(lambda params: _verdicts([{"index": i, "score": 74, "reason": "Tier 1 match"}
                                                    for i in range(len(_titles(params)))]), _everyone(70))
        monkeypatch.setattr(scorer, "client", fake)
        assert scorer._score_groups_via_batch_api([(jobs, S55, "profile")]) is True
        assert [r["params"] for r in fake.requests] == [expected]
        assert fake.calls == [] and [j["score"] for j in jobs] == [74, 74]

    @pytest.mark.parametrize("thinking,effort,sent_thinking,sent_effort", [
        ("adaptive", "low", "adaptive", "low"), ("adaptive", "medium", "adaptive", "medium"),
        ("adaptive", "high", "adaptive", "high"), ("adaptive", "xhigh", "adaptive", "xhigh"),
        ("adaptive", "max", "adaptive", "max"),
        ("disabled", "low", "between_tools", "low"), ("disabled", "medium", "between_tools", "medium"),
        ("disabled", "high", "between_tools", "high"), ("disabled", "xhigh", "between_tools", "high"),
        ("disabled", "max", "between_tools", "high")])
    def test_thinking_and_effort_as_the_switches_say(self, on_sonnet, monkeypatch, thinking, effort,
                                                      sent_thinking, sent_effort):
        monkeypatch.setattr(scorer, "SCORER_THINKING", thinking)
        monkeypatch.setattr(scorer, "SCORER_EFFORT", effort)
        model = Model(_everyone(70))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch([_ad(0)], model=S55, cv_profile="profile")
        (kw,) = model.calls
        assert kw["thinking"] == {"type": sent_thinking}             # never "disabled": a 400 on this model
        assert kw["output_config"] == {"format": _schema_format(), "effort": sent_effort}
        assert not set(SAMPLING) & set(kw) and "fallbacks" not in kw
        assert kw["messages"][-1]["role"] == "user"                  # no prefill
        assert scorer.scoring_settings(S55).startswith(f"{S55} (thinking {sent_thinking}, effort {sent_effort})")

    def test_the_answer_is_read_from_its_text_blocks_never_from_thinking(self, on_sonnet, monkeypatch):
        jobs = [_ad(0), _ad(1)]
        decoy = json.dumps({"scores": [{"index": 0, "score": 5, "reason": "decoy"},
                                       {"index": 1, "score": 5, "reason": "decoy"}]})
        real = json.dumps({"scores": [{"index": 0, "score": 81, "reason": "Tier 1 match"},
                                      {"index": 1, "score": 64, "reason": "Tier 2 match"}]})
        cut = len(real) // 2
        answer = NS(content=[NS(type="thinking", thinking=decoy, signature="c2ln"),
                             NS(type="text", text=real[:cut]), NS(type="text", text=real[cut:])],
                    stop_reason="end_turn", usage=None)
        monkeypatch.setattr(scorer, "client", Model(lambda m, titles, n: answer))
        scorer._score_batch(jobs, model=S55, cv_profile="profile")
        assert [j["score"] for j in jobs] == [81, 64]

    def test_a_refusal_goes_once_to_the_fallback_with_the_fallbacks_own_request(self, on_sonnet, monkeypatch,
                                                                              capsys):
        monkeypatch.setattr(scorer, "SCORER_THINKING", "disabled")      # between_tools on Sonnet 5.5
        monkeypatch.setattr(scorer, "SCORER_EFFORT", "medium")
        refused = NS(content=[], stop_reason="refusal", usage=None,
                     stop_details=NS(type="refusal", category="reasoning_extraction", explanation=None))
        jobs = [_ad(0), _ad(1)]
        model = Model(lambda m, titles, n: refused if m == S55 else [(t, 61) for t in titles])
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=S55, cv_profile="profile")
        first, second = model.calls
        assert first["model"] == S55 and first["thinking"] == {"type": "between_tools"}
        assert second["model"] == H45 and "thinking" not in second     # between_tools goes to Sonnet 5.5 only
        assert second["output_config"] == scorer._OUTPUT_CONFIG and "effort" not in second["output_config"]
        assert [j["score"] for j in jobs] == [61, 61] and {j["_scored_by"] for j in jobs} == {H45}
        assert (scorer.SCORE_CHECKS["refused"], scorer.SCORE_CHECKS["fallback"]) == (1, 1)
        assert "declined to answer (reasoning_extraction)" in capsys.readouterr().out

    def test_with_the_fallback_off_a_refusal_is_asked_again_on_sonnet(self, on_sonnet, monkeypatch):
        monkeypatch.setattr(scorer, "SCORER_FALLBACK_MODEL", "off")
        model = Model(lambda m, titles, n: "refusal" if n == 1 else [(t, 58) for t in titles])
        monkeypatch.setattr(scorer, "client", model)
        jobs = [_ad(0)]
        scorer._score_batch(jobs, model=S55, cv_profile="profile")
        assert model.models() == [S55, S55] and jobs[0]["score"] == 58

    def test_a_declined_batch_entry_is_scored_directly_then_on_the_fallback(self, on_sonnet, monkeypatch):
        monkeypatch.setattr(scorer, "_BATCH_POLL_SECONDS", 0)
        jobs = [_ad(0), _ad(1)]
        fake = BatchModel(lambda params: _refusal(),
                          lambda m, titles, n: "refusal" if m == S55 else [(t, 63) for t in titles])
        monkeypatch.setattr(scorer, "client", fake)
        assert scorer._score_groups_via_batch_api([(jobs, S55, "profile")]) is True
        assert fake.models() == [S55, H45]
        assert [j["score"] for j in jobs] == [63, 63] and scorer.SCORE_CHECKS["refused"] == 2

    def test_a_run_scores_every_group_on_sonnet_and_archives_its_name(self, world, monkeypatch):
        monkeypatch.setattr(scorer, "HAIKU_MODEL", S55)
        mail = world(OTHERS, _everyone(71))
        assert sorted(mail["jobs"]) == ["o0", "o1", "o2"]
        assert set(world.model.models()) == {S55}
        archived = [json.loads(line) for k, v in world.store.items() if k.startswith("scored_")
                    for line in v.splitlines() if line]
        assert archived and {r["model"] for r in archived} == {S55}


class TestThePriceOfClaudeSonnet55:
    def test_direct_requests_at_its_prices(self, usage):
        scorer._record_usage(S55, usage(input_tokens=100_000, output_tokens=20_000,
                                        cache_read_input_tokens=50_000, cache_creation_input_tokens=10_000))
        # $2 and $10 per million, a cache read $0.10, a 5-minute cache write $2.50
        assert scorer.estimated_cost_usd() == pytest.approx(0.2 + 0.2 + 0.005 + 0.025)

    def test_batch_requests_at_half_price_with_the_one_hour_write(self, usage):
        scorer._record_usage(S55, usage(input_tokens=100_000, output_tokens=20_000,
                                        cache_read_input_tokens=50_000, cache_creation_input_tokens=10_000),
                             batched=True)
        assert scorer.estimated_cost_usd() == pytest.approx((0.2 + 0.2 + 0.005 + 0.04) / 2)

    def test_one_card_however_long_the_prompt(self, usage):
        scorer._record_usage(S55, usage(input_tokens=150_000))
        assert scorer.estimated_cost_usd() == pytest.approx(0.30)
        assert list(scorer.TOKEN_USAGE["by_model"]) == [S55]

    def test_the_other_models_keep_their_cache_read_price(self, usage):
        scorer._record_usage(H45, usage(cache_read_input_tokens=1_000_000))
        scorer._record_usage(H55, usage(cache_read_input_tokens=90_000))     # under Haiku 5.5's long card
        assert scorer.estimated_cost_usd() == pytest.approx(0.10 + 0.0009)

    def test_the_web_search_and_the_scoring_price_it_alike(self):
        s, w = scorer._PRICES[S55], web_search.PRICES[S55]
        assert (s["in"], s["out"], s["cache_read"]) == (w["in"], w["out"], w["read"])
        assert (s["in"] * scorer._CACHE_WRITE_5M_MULT, s["in"] * scorer._CACHE_WRITE_1H_MULT) == (w["w5m"], w["w1h"])

    def test_the_calibration_workflow_offers_it(self):
        import yaml
        flow = yaml.safe_load((ROOT / ".github" / "workflows" / "calibrate.yml").read_text(encoding="utf-8"))
        inputs = (flow.get("on") or flow.get(True))["workflow_dispatch"]["inputs"]
        assert S55 in inputs["scorer_model"]["description"]
        assert "between_tools" in inputs["scorer_thinking"]["description"]


# -- 8. the owner's decision of 4 December 2026 ------------------------------------------------------
# "Sonnet everything until December 13th". The code default of the scoring model is Claude Haiku 4.5
# again (in the calibration runs Claude Haiku 5.5 scored a wanted junior job too low in some runs). The
# two-hourly schedule passes claude-sonnet-5-5 with effort medium and a web-search cap of $7 until 13
# December; the usual schedules after it pass no model and score with the default. The application kit
# asks the scoring model with that model's request rules, and its refusals never stop a run.
TWO_HOURLY = {"JOBHUNTER_SCORER_MODEL": S55, "JOBHUNTER_SCORER_EFFORT": "medium",
              "JOBHUNTER_WEB_SEARCH_DAILY_USD": "7"}
RUN_SWITCHES = ("JOBHUNTER_SCORER_MODEL", "JOBHUNTER_SCORER_THINKING", "JOBHUNTER_SCORER_EFFORT",
                "JOBHUNTER_SCORER_FALLBACK_MODEL", "JOBHUNTER_SCORE_MAX_TOKENS", "JOBHUNTER_WEB_SEARCH_DAILY_USD")
# The kit's answer format as main 7b552fe sent it, written out.
KIT_FORMAT = {"format": {"type": "json_schema", "schema": {
    "type": "object",
    "properties": {"answers": {"type": "array", "items": {
        "type": "object",
        "properties": {"index": {"type": "integer"}, "answer": {"type": "string"}},
        "required": ["index", "answer"],
        "additionalProperties": False,
    }}},
    "required": ["answers"],
    "additionalProperties": False,
}}}
KIT_JOB = {"id": "g1", "title": "Working Student Machine Learning", "company": "Acme GmbH",
           "location": "Bonn, Germany", "url": "https://boards.greenhouse.io/acme/jobs/111", "source": "Greenhouse",
           "description": "Python", "_form": "student", "_track": "ML", "score": 80, "reason": "r"}
DRAFT = "I can start in October 2026."


@pytest.fixture
def scorer_with(monkeypatch):
    """Read the scorer again with these switches set, as a run starts; afterwards without them."""
    def _set(**env):
        for name in RUN_SWITCHES:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        importlib.reload(scorer)
        return scorer
    yield _set
    for name in RUN_SWITCHES:
        monkeypatch.delenv(name, raising=False)
    importlib.reload(scorer)


def _kit_reply(blocks, stop="end_turn", usage=None):
    return NS(content=list(blocks), stop_reason=stop, usage=usage)


def _drafts(answer=DRAFT):
    return NS(type="text", text=json.dumps({"answers": [{"index": 0, "answer": answer}]}))


def _declined(usage=None):
    return NS(content=[], stop_reason="refusal", usage=usage,
              stop_details=NS(type="refusal", category="general_harms", explanation=None))


@pytest.fixture
def kit(monkeypatch):
    """enrich_with_kits for one Greenhouse job with a fake client: `kit(reply, questions, bank)`, where
    reply(kwargs, n) gives response n or an exception. Returns (requests, banks saved, the job)."""
    import anthropic

    def run(reply, questions=("When can you start?",), bank=None):
        sent, saved = [], []

        class _Messages:
            def create(self, **kw):
                sent.append(kw)
                got = reply(kw, len(sent))
                if isinstance(got, BaseException):
                    raise got
                return got
        # The kit builds its own client; the real class is replaced on the module for this test only.
        monkeypatch.setattr(anthropic, "Anthropic", lambda api_key=None: NS(messages=_Messages()))
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-dummy")
        monkeypatch.setattr(application_kit, "_load_facts", lambda: "Available from October 2026. Visa: EU citizen.")
        monkeypatch.setattr(application_kit, "_greenhouse_questions", lambda url: list(questions))
        monkeypatch.setattr(application_kit, "load_bank", lambda: dict(bank or {}))
        monkeypatch.setattr(application_kit, "save_bank", lambda b: saved.append(dict(b)))
        job = dict(KIT_JOB)
        application_kit.enrich_with_kits([job])
        return sent, saved, job
    return run


class TestTheOwnersDecisionOf4December:
    def test_the_code_default_is_claude_haiku_4_5_with_the_request_of_before(self, scorer_with, monkeypatch):
        sc = scorer_with()
        assert (sc.HAIKU_MODEL, sc.SCORE_MAX_TOKENS) == (H45, 4096)
        model = Model(_everyone(70))
        monkeypatch.setattr(sc, "client", model)
        jobs = [_ad(0)]
        sc._score_batch(jobs, cv_profile="profile")
        (kw,) = model.calls
        assert kw["model"] == H45 and kw["max_tokens"] == 4096 and "thinking" not in kw
        assert kw["output_config"] == {"format": _schema_format()}          # no effort: it errors on Haiku 4.5
        assert jobs[0]["score"] == 70

    def test_the_two_hourly_schedules_inputs_score_on_sonnet_at_medium_effort(self, scorer_with, monkeypatch):
        sc = scorer_with(**TWO_HOURLY)
        assert (sc.HAIKU_MODEL, sc.SCORER_THINKING, sc.SCORER_EFFORT, sc.SCORE_MAX_TOKENS) == (
            S55, "adaptive", "medium", 16000)
        assert web_search.daily_cap() == 7.0
        model = Model(_everyone(70))
        monkeypatch.setattr(sc, "client", model)
        sc._score_batch([_ad(0)], cv_profile="profile")
        (kw,) = model.calls
        assert (kw["model"], kw["thinking"], kw["output_config"]["effort"]) == (S55, {"type": "adaptive"}, "medium")
        assert not set(SAMPLING) & set(kw) and "tools" not in kw and "tool_choice" not in kw

    @pytest.mark.parametrize("env", [{}, {"JOBHUNTER_SCORER_MODEL": ""}])
    def test_after_13_december_the_usual_schedules_score_with_the_default(self, scorer_with, env):
        # They pass no model, or an empty one.
        sc = scorer_with(**env)
        assert sc.HAIKU_MODEL == H45
        assert sc.scoring_settings() == f"{H45} (no thinking field, no effort)"

    def test_the_web_search_cap_is_7_usd_by_default(self, monkeypatch):
        monkeypatch.delenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", raising=False)
        assert web_search.DAILY_USD_DEFAULT == 7.0 and web_search.daily_cap() == 7.0

    def test_the_calibration_workflow_names_the_default_model(self):
        import yaml
        flow = yaml.safe_load((ROOT / ".github" / "workflows" / "calibrate.yml").read_text(encoding="utf-8"))
        inputs = (flow.get("on") or flow.get(True))["workflow_dispatch"]["inputs"]
        assert f"empty for the default ({H45})" in inputs["scorer_model"]["description"]
        assert H55 in inputs["scorer_model"]["description"] and S55 in inputs["scorer_model"]["description"]

    @pytest.mark.parametrize("env,expected", [
        # the request of before on the default model, field for field
        ({}, {"model": H45, "max_tokens": 1500, "output_config": KIT_FORMAT}),
        (TWO_HOURLY, {"model": S55, "max_tokens": 16000, "thinking": {"type": "adaptive"},
                      "output_config": dict(KIT_FORMAT, effort="medium")}),
        # thinking switched off is between_tools on Sonnet 5.5, and effort is held at high then
        ({"JOBHUNTER_SCORER_MODEL": S55, "JOBHUNTER_SCORER_THINKING": "disabled", "JOBHUNTER_SCORER_EFFORT": "max"},
         {"model": S55, "max_tokens": 16000, "thinking": {"type": "between_tools"},
          "output_config": dict(KIT_FORMAT, effort="high")}),
        ({"JOBHUNTER_SCORER_MODEL": H55}, {"model": H55, "max_tokens": 16000, "thinking": {"type": "adaptive"},
                                           "output_config": dict(KIT_FORMAT, effort="low")}),
        ({"JOBHUNTER_SCORER_MODEL": H55, "JOBHUNTER_SCORER_THINKING": "disabled"},
         {"model": H55, "max_tokens": 16000, "thinking": {"type": "disabled"},
          "output_config": dict(KIT_FORMAT, effort="low")}),
    ])
    def test_the_kit_asks_the_scoring_model_with_that_models_request(self, scorer_with, kit, env, expected):
        scorer_with(**env)
        sent, saved, job = kit(lambda kw, n: _kit_reply([NS(type="thinking", thinking="", signature="c2ln"),
                                                         _drafts()]))
        (kw,) = sent
        assert kw == dict(expected, messages=kw["messages"])               # no other field: no sampling,
        assert [m["role"] for m in kw["messages"]] == ["user"]               # no tools, no prefill
        assert job["app_kit"] == [{"q": "When can you start?", "a": DRAFT}]
        assert saved and saved[-1] == {"when can you start": DRAFT}

    def test_the_kit_reads_the_answer_from_its_text_blocks_never_from_thinking(self, scorer_with, kit):
        scorer_with(**TWO_HOURLY)
        decoy = json.dumps({"answers": [{"index": 0, "answer": "decoy"}]})
        sent, saved, job = kit(lambda kw, n: _kit_reply([NS(type="thinking", thinking=decoy, text=decoy, signature="s"),
                                                         NS(type="redacted_thinking", data="ZW5j"), _drafts()]))
        assert job["app_kit"][0]["a"] == DRAFT

    def test_a_refusal_is_asked_once_on_the_fallback_with_that_models_own_request(self, scorer_with, kit, capsys):
        scorer_with(JOBHUNTER_SCORER_MODEL=S55, JOBHUNTER_SCORER_THINKING="disabled", JOBHUNTER_SCORER_EFFORT="medium")
        sent, saved, job = kit(lambda kw, n: _declined() if kw["model"] == S55 else _kit_reply([_drafts()]))
        first, second = sent
        assert first["thinking"] == {"type": "between_tools"}
        # between_tools and effort go to Sonnet 5.5 only: the fallback gets the request of Claude Haiku 4.5
        assert second == {"model": H45, "max_tokens": 1500, "messages": first["messages"], "output_config": KIT_FORMAT}
        assert job["app_kit"][0]["a"] == DRAFT and saved
        assert f"{S55} declined to answer (general_harms): asking {H45} once" in capsys.readouterr().out

    def test_when_both_models_decline_the_run_goes_on_with_the_banked_answers(self, scorer_with, kit, capsys):
        scorer_with(**TWO_HOURLY)
        sent, saved, job = kit(lambda kw, n: _declined(),
                               questions=("When can you start?", "Do you need a visa?"),
                               bank={"do you need a visa": "No, I am an EU citizen."})
        assert [k["model"] for k in sent] == [S55, H45]
        assert job["app_kit"] == [{"q": "Do you need a visa?", "a": "No, I am an EU citizen."}]
        assert saved == []                                                  # nothing new, nothing written
        assert "no drafts in this run" in capsys.readouterr().out

    def test_with_the_fallback_off_a_refusal_ends_the_drafting(self, scorer_with, kit):
        scorer_with(JOBHUNTER_SCORER_MODEL=S55, JOBHUNTER_SCORER_FALLBACK_MODEL="off")
        sent, saved, job = kit(lambda kw, n: _declined())
        assert [k["model"] for k in sent] == [S55] and "app_kit" not in job and saved == []

    def test_on_the_default_model_a_refusal_is_not_asked_again(self, scorer_with, kit):
        scorer_with()
        sent, saved, job = kit(lambda kw, n: _declined())
        assert [k["model"] for k in sent] == [H45] and "app_kit" not in job

    def test_an_answer_cut_off_at_its_limit_drafts_nothing(self, scorer_with, kit, capsys):
        scorer_with(**TWO_HOURLY)
        sent, saved, job = kit(lambda kw, n: _kit_reply([NS(type="thinking", thinking="", signature="s")],
                                                        stop="max_tokens"))
        assert len(sent) == 1 and "app_kit" not in job and saved == []
        assert "cut off" in capsys.readouterr().out

    def test_a_failing_request_never_stops_the_run(self, scorer_with, kit, capsys):
        scorer_with(**TWO_HOURLY)
        sent, saved, job = kit(lambda kw, n: RuntimeError("overloaded"))
        assert len(sent) == 1 and "app_kit" not in job
        assert "drafting failed" in capsys.readouterr().out

    def test_each_request_of_the_kit_counts_in_the_runs_model_cost(self, scorer_with, kit):
        sc = scorer_with(**TWO_HOURLY)

        def used(**kw):
            return NS(**dict({"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                              "cache_creation_input_tokens": 0}, **kw))

        def reply(kw, n):
            if kw["model"] == S55:
                return _declined(usage=used(input_tokens=2000))
            return _kit_reply([_drafts()], usage=used(input_tokens=1000, output_tokens=100))
        kit(reply)
        assert set(sc.TOKEN_USAGE["by_model"]) == {S55, H45}
        assert sc.estimated_cost_usd() == pytest.approx((2000 * 2 + 1000 * 1 + 100 * 5) / 1e6, abs=1e-6)
