"""Web search through the Claude API until 13 December 2026, Brave switched off
until then, and the sources that cannot take a request every two hours read at
most every ten hours (2026-12-04).

Every test uses fakes: no request reaches the paid API, and no page fetch or
job-site request leaves the machine.
"""
import copy
import json
import threading
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

import main
import scrapers
import source_cadence
import storage
import web_search

UTC = timezone.utc
PAGE_TEXT = ("We are an international team and our working language is English. As a working student "
             "you build data pipelines in Python and SQL, train machine learning models and present your "
             "results to the analytics team. You are enrolled at a university in Germany. ") * 3
URL_A = "https://careers.acme.de/jobs/123-working-student-data"
URL_B = "https://jobs.beta-gmbh.com/de/job/456"


def _utc(day, hour=12, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def _posting(url, title="Working Student Data Science (m/w/d)", company="Acme GmbH",
             location="Bonn, Germany", posted="", summary="Working student role in data science; Python; English."):
    return {"title": title, "company": company, "location": location, "url": url,
            "posted": posted, "summary": summary}


def _answer(postings=None, results=(URL_A, URL_B), stop="tool_use", usage=None, nested=False,
            model="claude-sonnet-5-5", extra=None):
    """A Messages API answer as the SDK's to_dict() gives it."""
    result_block = {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1",
                    "content": [{"type": "web_search_result", "url": u, "title": "result",
                                 "encrypted_content": "enc", "page_age": None} for u in results]}
    if nested:
        # dynamic filtering: the search ran inside code execution
        result_block["caller"] = {"type": "code_execution_20260120", "tool_id": "srvtoolu_0"}
    content = [{"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search",
                "input": {"query": "werkstudent data bonn"}}, result_block]
    if postings is not None:
        content.append({"type": "tool_use", "id": "toolu_1", "name": "report_postings",
                        "input": {"postings": postings}})
    answer = {"id": "msg_1", "type": "message", "role": "assistant", "model": model,
              "content": content, "stop_reason": stop, "stop_details": None,
              "usage": usage or {"input_tokens": 20000, "output_tokens": 5000,
                                 "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                                 "server_tool_use": {"web_search_requests": 1}}}
    answer.update(extra or {})
    return answer


COST_OF_ONE = 20000 * 2 / 1e6 + 5000 * 10 / 1e6 + 0.01      # $0.10 for the default answer (Sonnet 5.5)
USAGE_040 = {"input_tokens": 50000, "output_tokens": 29000, "server_tool_use": {"web_search_requests": 1}}
RESERVE_SONNET = (150000 * 2 + 20000 * 10) / 1e6 + 8 * 0.01   # $0.58 reserved before each request


class FakeMessage:
    def __init__(self, data):
        self._data = data
        self.content = copy.deepcopy(data.get("content"))

    def to_dict(self):
        return copy.deepcopy(self._data)


class FakeClient:
    """Stands in for anthropic.Anthropic(); records every request."""

    def __init__(self, *answers, default=None):
        self.answers = list(answers)
        self.default = default
        self.calls = []
        self.beta = types.SimpleNamespace(messages=types.SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs))
        answer = self.answers.pop(0) if self.answers else (self.default or _answer([]))
        if isinstance(answer, BaseException):
            raise answer
        return FakeMessage(answer)


def _groups(n):
    return tuple({"id": f"g{i}", "employers": [f"Employer {i}"], "place": "Bonn"} for i in range(n))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(web_search, "BUDGET_FILE", str(tmp_path / "web_search_budget.json"))
    monkeypatch.setattr(source_cadence, "MARKS_FILE", str(tmp_path / "source_reads.json"))
    for name in ("JOBHUNTER_WEB_SEARCH_UNTIL", "JOBHUNTER_WEB_SEARCH_DAILY_USD", "JOBHUNTER_WEB_SEARCH_EFFORT",
                 "JOBHUNTER_WEB_SEARCH_MAX_USES", "JOBHUNTER_WEB_SEARCH_RUN_HOURS", "JOBHUNTER_WEB_SEARCH_MODEL",
                 "JOBHUNTER_WEB_SEARCH_SEARCHERS", "JOBHUNTER_BRAVE_OFF_UNTIL", "JOBHUNTER_SLOW_SOURCE_HOURS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-dummy")

    def page(url, once=None, facts=None):
        # 2026-12-11: the page check (ad_page.verdict) takes this text for the
        # ad, as it takes an applicant system's own answer; the check itself is
        # tested in tests/test_fixes_1211_web_page_check.py.
        if facts is not None:
            facts["kind"] = "api"
        return PAGE_TEXT
    monkeypatch.setattr(scrapers, "_fetch_full_description", page)

    def no_real_client():
        raise AssertionError("a test reached the real API client")
    monkeypatch.setattr(web_search, "_client", no_real_client)
    web_search.REPORT.clear()
    source_cadence.SKIPPED.clear()
    source_cadence.begin(_utc(5))
    yield
    web_search.REPORT.clear()
    source_cadence.SKIPPED.clear()
    source_cadence.begin(_utc(5))


def _run(monkeypatch, client, now=None, groups=1, searchers=1):
    """One run with a fake client; one searcher unless a test asks for more, so
    the order of the requests is fixed."""
    monkeypatch.setattr(web_search, "_client", lambda: client)
    if searchers is not None:
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_SEARCHERS", str(searchers))
    if groups is not None:
        monkeypatch.setattr(web_search, "GROUPS", _groups(groups))
    return web_search.run(now or _utc(5, 13, 10))


def _ledger(tmp_path):
    return json.loads((tmp_path / "web_search_budget.json").read_text(encoding="utf-8"))


def _write_ledger(tmp_path, days):
    (tmp_path / "web_search_budget.json").write_text(
        json.dumps({"version": 1, "days": days}), encoding="utf-8")


# -- the request ------------------------------------------------------------------------
class TestTheRequest:
    def test_model_tool_domains_place_effort_and_fallback(self, monkeypatch):
        client = FakeClient(_answer([_posting(URL_A)]))
        _run(monkeypatch, client)
        (kw,) = client.calls
        assert kw["model"] == "claude-sonnet-5-5"
        assert "thinking" not in kw                       # adaptive; "disabled" is a 400 on this model
        assert "tool_choice" not in kw                    # forced tool use returns 400 on this model
        assert kw["output_config"] == {"effort": "medium"}
        assert kw["fallbacks"] == "default"
        assert kw["betas"] == ["server-side-fallback-2026-07-01"]
        (search,) = [t for t in kw["tools"] if t.get("name") == "web_search"]
        assert search["type"] == "web_search_20260209"
        assert search["max_uses"] == web_search.MAX_USES_DEFAULT
        assert {"linkedin.com", "indeed.com", "de.indeed.com", "xing.com", "stepstone.de",
                "glassdoor.com", "glassdoor.de"} <= set(search["blocked_domains"])
        assert "allowed_domains" not in search            # the API takes one list or the other
        assert search["user_location"]["city"] == "Bonn"
        assert search["user_location"]["country"] == "DE"
        assert search["user_location"]["type"] == "approximate"
        assert not [t for t in kw["tools"] if str(t.get("type", "")).startswith("web_fetch")]

    def test_the_answer_comes_back_through_a_strict_tool(self, monkeypatch):
        client = FakeClient(_answer([_posting(URL_A)]))
        _run(monkeypatch, client)
        (report,) = [t for t in client.calls[0]["tools"] if t.get("name") == "report_postings"]
        assert report["strict"] is True
        item = report["input_schema"]["properties"]["postings"]["items"]
        assert item["additionalProperties"] is False
        assert set(item["required"]) == {"title", "company", "location", "url", "posted", "summary"}
        assert report["input_schema"]["additionalProperties"] is False
        assert "output_config" not in client.calls[0] or "format" not in client.calls[0]["output_config"]

    @pytest.mark.parametrize("value,effort", [("high", "high"), (" LOW ", "low"), ("max", "max"),
                                              ("turbo", "medium"), ("", "medium")])
    def test_effort_comes_from_its_switch(self, monkeypatch, value, effort):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_EFFORT", value)
        client = FakeClient(_answer([]))
        _run(monkeypatch, client)
        assert client.calls[0]["output_config"] == {"effort": effort}

    def test_the_switch_back_to_opus(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_MODEL", " Claude-Opus-5-5 ")
        client = FakeClient(_answer([_posting(URL_A)], model="claude-opus-5-5"))
        _run(monkeypatch, client, now=_utc(5, 21, 10))     # the last run of the day has the whole $7
        (kw,) = client.calls
        assert kw["model"] == "claude-opus-5-5"
        assert "thinking" not in kw and kw["fallbacks"] == "default"
        assert [t["type"] for t in kw["tools"] if t.get("name") == "web_search"] == ["web_search_20260209"]
        assert web_search.REPORT["model"] == "claude-opus-5-5"
        assert web_search.REPORT["reserve_usd"] == pytest.approx((150000 * 5 + 20000 * 25) / 1e6 + 0.08)
        assert web_search.REPORT["cost_run_usd"] == pytest.approx(20000 * 4 / 1e6 + 5000 * 20 / 1e6 + 0.01)

    def test_a_model_the_switch_does_not_know_falls_back_to_sonnet(self, monkeypatch, capsys):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_MODEL", "claude-unknown-9")
        client = FakeClient(_answer([]))
        _run(monkeypatch, client)
        assert client.calls[0]["model"] == "claude-sonnet-5-5"
        assert "is not one of" in capsys.readouterr().out

    @pytest.mark.parametrize("value,count", [("", 5), ("3", 3), ("0", 1), ("50", 10), ("many", 5)])
    def test_the_searchers_switch(self, monkeypatch, value, count):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_SEARCHERS", value)
        assert web_search.searchers() == count

    def test_max_uses_comes_from_its_switch_within_limits(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_MAX_USES", "3")
        assert web_search.max_uses() == 3
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_MAX_USES", "500")
        assert web_search.max_uses() == web_search.MAX_USES_LIMIT
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_MAX_USES", "many")
        assert web_search.max_uses() == web_search.MAX_USES_DEFAULT

    def test_the_groups_name_the_employers_of_the_region_and_the_old_queries(self):
        names = " ".join(" ".join(g.get("employers", [])) for g in web_search.GROUPS)
        for employer in ("DHL Group", "Deutsche Telekom", "Deutsche Welle", "GIZ", "DAAD", "REWE", "Bayer",
                         "Henkel", "Siemens", "SAP", "Celonis", "DeepL", "Aleph Alpha", "Airbus", "Allianz"):
            assert employer in names
        queries = [q for g in web_search.GROUPS for q in g.get("queries", [])]
        assert sorted(queries) == sorted(scrapers._WEB_QUERIES)

    def test_each_group_names_the_wanted_roles_and_the_day(self, monkeypatch):
        client = FakeClient(_answer([]))
        _run(monkeypatch, client)
        text = client.calls[0]["messages"][0]["content"]
        assert "Employer 0" in text and "2026-12-05" in text
        system = client.calls[0]["system"]
        for word in ("Werkstudent", "internship", "part-time", "junior", "machine learning",
                     "North Rhine-Westphalia"):
            assert word in system

    def test_the_german_level_comes_from_the_private_facts(self, monkeypatch):
        import config
        monkeypatch.setitem(config.CANDIDATE_FACTS, "german_level", "Z9")
        assert "German ads that do not ask for German above Z9" in web_search.system_prompt()
        monkeypatch.setitem(config.CANDIDATE_FACTS, "german_level", " ")
        assert "German ads that do not ask for fluent German" in web_search.system_prompt()
        assert "<LANGUAGE_RULE>" not in web_search.system_prompt()


# -- what is kept -----------------------------------------------------------------------------
class TestLinksAndRows:
    def test_an_invented_link_is_dropped(self, monkeypatch, capsys):
        client = FakeClient(_answer([_posting(URL_A), _posting("https://careers.acme.de/jobs/999-made-up")]))
        rows = _run(monkeypatch, client)
        assert [r["url"] for r in rows] == [URL_A]
        assert web_search.REPORT["rows_dropped"] == {"link not among the search results": 1}
        assert web_search.REPORT["rows_kept"] == 1

    def test_the_link_is_kept_as_the_search_returned_it(self, monkeypatch):
        result = "https://www.acme-group.de/karriere/stelle/77/"
        client = FakeClient(_answer([_posting("http://acme-group.de/karriere/stelle/77#apply")], results=(result,)))
        (row,) = _run(monkeypatch, client)
        assert row["url"] == result

    def test_a_link_with_another_query_is_not_the_same_link(self, monkeypatch):
        client = FakeClient(_answer([_posting("https://jobs.beta-gmbh.com/de/job/456?id=9")]))
        assert _run(monkeypatch, client) == []

    def test_links_found_by_the_filtering_code_count_too(self, monkeypatch):
        client = FakeClient(_answer([_posting(URL_B)], nested=True))
        (row,) = _run(monkeypatch, client)
        assert row["url"] == URL_B

    @pytest.mark.parametrize("url", [
        "https://de.indeed.com/viewjob?jk=1", "https://www.linkedin.com/jobs/view/1",
        "https://www.xing.com/jobs/bonn-data-1", "https://www.stepstone.de/stellenangebote--1",
        "https://www.glassdoor.de/job-listing/1", "https://www.glassdoor.com/job-listing/2",
        "https://www.kimeta.de/job/1"])
    def test_blocked_sites_and_job_boards_are_dropped(self, monkeypatch, url):
        client = FakeClient(_answer([_posting(url)], results=(url,)))
        assert _run(monkeypatch, client) == []
        assert web_search.REPORT["rows_dropped"] == {"blocked site or job board": 1}

    def test_an_employer_applicant_system_is_kept(self, monkeypatch):
        url = "https://boards.greenhouse.io/celonis/jobs/7001"
        client = FakeClient(_answer([_posting(url, company="Celonis")], results=(url,)))
        (row,) = _run(monkeypatch, client)
        assert row["company"] == "Celonis"

    def test_a_list_page_is_dropped_by_the_scraper_rule(self, monkeypatch):
        client = FakeClient(_answer([_posting(URL_A, title="127 Werkstudent Jobs in Köln")]))
        assert _run(monkeypatch, client) == []
        assert web_search.REPORT["rows_dropped"] == {"a list of jobs, not one ad": 1}

    def test_the_pipeline_page_rules_read_these_rows_too(self, job):
        assert "ClaudeWebSearch" in main._WEB_SEARCH_SOURCES
        row = job(title="Jobs in Teilzeit in Bonn | Jobsuche", source="ClaudeWebSearch",
                  url="https://www.example.org/jobs/teilzeit-bonn")
        assert main._web_row_is_one_ad(row) is False
        assert main._web_text_too_short(job(source="ClaudeWebSearch", description="short"))

    def test_a_row_carries_what_the_answer_says_and_the_page_text(self, monkeypatch):
        posting = _posting(URL_A, posted="2026-12-04", location="Köln (hybrid)")
        client = FakeClient(_answer([posting]))
        (row,) = _run(monkeypatch, client)
        assert row["source"] == "ClaudeWebSearch"
        assert row["title"] == posting["title"] and row["company"] == "Acme GmbH"
        assert row["location"] == "Köln (hybrid)"
        assert row["posted_at"] == "2026-12-04"
        assert row["description"].startswith("We are an international team")
        assert not row.get("_by_hand")
        assert row["id"] == scrapers.make_id(URL_A, posting["title"], "Acme GmbH")

    def test_a_page_that_cannot_be_read_goes_to_the_list_by_hand(self, monkeypatch):
        monkeypatch.setattr(scrapers, "_fetch_full_description", lambda url: "")
        client = FakeClient(_answer([_posting(URL_A, summary="Working student, data science, Bonn.")]))
        (row,) = _run(monkeypatch, client)
        # 2026-12-11 (follow-up): with the page check on, such a row carries the reason (_page_not_ad) instead of
        # _by_hand, and main lists it by hand after the checks on its summary (test_fixes_1211_rows_not_ad.py).
        assert row["_page_not_ad"] == "too little text" and "_by_hand" not in row
        assert row["description"] == "Working student, data science, Bonn."
        assert web_search.REPORT["rows_by_hand"] == 1

    @pytest.mark.parametrize("posted,kept", [("2026-12-04", "2026-12-04"), ("4 Dec 2026", ""),
                                             ("2027-01-01", ""), ("", ""), ("2026-02-30", "")])
    def test_only_a_real_past_date_is_kept_as_the_posting_date(self, monkeypatch, posted, kept):
        client = FakeClient(_answer([_posting(URL_A, posted=posted)]))
        (row,) = _run(monkeypatch, client)
        assert row["posted_at"] == kept

    def test_the_same_link_twice_in_a_run_is_one_row(self, monkeypatch):
        client = FakeClient(_answer([_posting(URL_A)]), _answer([_posting(URL_A)]))
        rows = _run(monkeypatch, client, groups=2)
        assert len(rows) == 1
        assert web_search.REPORT["rows_dropped"] == {"the same link again": 1}

    def test_an_answer_without_a_report_gives_no_rows(self, monkeypatch, capsys):
        client = FakeClient(_answer(None, stop="end_turn"))
        assert _run(monkeypatch, client) == []
        assert web_search.REPORT["no_report"] == 1
        assert "no report" in capsys.readouterr().out

    def test_rows_are_handed_over_as_they_come(self, monkeypatch):
        client = FakeClient(_answer([_posting(URL_A)]))
        rows = _run(monkeypatch, client)
        assert scrapers._WEB_SEARCH_PARTIAL == rows


# -- money ---------------------------------------------------------------------------------------
class TestTheBudget:
    @pytest.mark.parametrize("model,p", [
        ("claude-sonnet-5-5", {"in": 2, "out": 10, "read": 0.10, "w5m": 2.50, "w1h": 4}),
        ("claude-opus-5-5", {"in": 4, "out": 20, "read": 0.20, "w5m": 5, "w1h": 8})])
    def test_cost_of_one_answer(self, model, p):
        usage = {"input_tokens": 10000, "output_tokens": 2000, "cache_read_input_tokens": 50000,
                 "cache_creation_input_tokens": 3000,
                 "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 2000},
                 "server_tool_use": {"web_search_requests": 4}}
        cost = web_search.request_cost(_answer([], results=(URL_A,), usage=usage, model=model))
        expected = (10000 * p["in"] + 2000 * p["out"] + 50000 * p["read"] + 1000 * p["w5m"]
                    + 2000 * p["w1h"]) / 1e6 + 4 * 0.01
        assert cost["usd"] == pytest.approx(expected)
        assert cost["searches"] == 4

    def test_an_answer_without_a_model_is_priced_at_the_model_asked_for(self):
        answer = _answer([], results=(URL_A,), usage={"input_tokens": 1000, "output_tokens": 1000})
        del answer["model"]
        assert web_search.request_cost(answer, "claude-opus-5-5")["usd"] == pytest.approx(0.024 + 0.01)
        assert web_search.request_cost(answer)["usd"] == pytest.approx(0.012 + 0.01)

    def test_a_fallback_hop_is_priced_at_its_own_model(self):
        usage = {"input_tokens": 1000, "output_tokens": 500, "cache_creation_input_tokens": 0,
                 "cache_read_input_tokens": 0, "server_tool_use": {"web_search_requests": 1},
                 "iterations": [
                     {"type": "message", "model": "claude-opus-5-5", "input_tokens": 3000, "output_tokens": 100,
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
                     {"type": "fallback_message", "model": "claude-opus-5", "input_tokens": 1000,
                      "output_tokens": 500, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}]}
        cost = web_search.request_cost(_answer([], results=(URL_A,), usage=usage, model="claude-opus-5"))
        expected = (3000 * 4 + 100 * 20) / 1e6 + (1000 * 5 + 500 * 25) / 1e6 + 0.01
        assert cost["usd"] == pytest.approx(expected)

    def test_an_unknown_model_is_priced_high_and_searches_are_counted_from_the_blocks_too(self):
        usage = {"input_tokens": 1000, "output_tokens": 1000, "server_tool_use": {"web_search_requests": 0}}
        cost = web_search.request_cost(_answer([], results=(URL_A,), usage=usage, model="claude-new-9"))
        assert cost["usd"] == pytest.approx((1000 * 10 + 1000 * 50) / 1e6 + 0.01)
        assert cost["searches"] == 1

    def test_a_failed_search_is_not_billed(self):
        answer = _answer([], results=(), usage={"input_tokens": 0, "output_tokens": 0})
        answer["content"][1]["content"] = {"type": "web_search_tool_result_error", "error_code": "unavailable"}
        assert web_search.request_cost(answer)["searches"] == 0

    def test_the_days_cap_is_spread_over_the_remaining_runs(self, monkeypatch, tmp_path):
        # 14:10 in Berlin: runs at 14, 16, 18, 20 and 22 remain, so this run may spend $9 / 5
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", "9")         # the arithmetic of a $9 day
        client = FakeClient(default=_answer([], usage=USAGE_040))
        _run(monkeypatch, client, now=_utc(5, 13, 10), groups=10)
        assert web_search.REPORT["run_share_usd"] == pytest.approx(1.80)
        assert web_search.REPORT["reserve_usd"] == pytest.approx(RESERVE_SONNET)
        # each request reserves $0.58 and costs $0.40: a fifth would reserve past $1.80
        assert len(client.calls) == 4
        assert web_search.REPORT["cost_run_usd"] == pytest.approx(1.60)
        assert web_search.REPORT["stopped"] == "this run's share of the daily cap is used"
        day = _ledger(tmp_path)["days"]["2026-12-05"]
        assert day["usd"] == pytest.approx(1.60) and day["requests"] == 4 and day["searches"] == 4

    def test_the_default_cap_of_7_usd_is_spread_the_same_way(self, monkeypatch, tmp_path):
        # The owner's cap of 4 December 2026: at 14:10 in Berlin five runs remain, $7 / 5.
        client = FakeClient(default=_answer([], usage=USAGE_040))
        _run(monkeypatch, client, now=_utc(5, 13, 10), groups=10)
        assert web_search.REPORT["run_share_usd"] == pytest.approx(1.40)
        # three answers at $0.40: a fourth $0.58 reservation would pass $1.40
        assert len(client.calls) == 3
        assert web_search.REPORT["cost_run_usd"] == pytest.approx(1.20)
        assert web_search.email_line(web_search.REPORT) == \
            "Web search: 3 searches, $1.20 this run, $1.20 today of the $7.00 daily cap (1 searcher)."

    def test_the_run_every_switch_changes_the_share(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", "9")         # the arithmetic of a $9 day
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_RUN_HOURS", "5")
        _run(monkeypatch, FakeClient(default=_answer([])), now=_utc(5, 13, 10), groups=1)
        assert web_search.REPORT["run_share_usd"] == pytest.approx(4.50)      # 14:10 and 19:10 remain

    def test_the_cap_reached_sends_nothing(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", "9")         # the arithmetic of a $9 day
        _write_ledger(tmp_path, {"2026-12-05": {"usd": 8.60, "requests": 30, "searches": 90}})
        client = FakeClient(default=_answer([]))
        assert _run(monkeypatch, client, groups=3) == []
        assert client.calls == []
        assert "cap" in web_search.REPORT["stopped"]
        assert source_cadence.SKIPPED["ClaudeWebSearch"]
        assert "$8.60 of the $9.00" in capsys.readouterr().out

    def test_a_request_starts_only_when_its_reservation_fits(self, monkeypatch, tmp_path):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", "9")         # the arithmetic of a $9 day
        # 22:10 in Berlin, the last run: $8.30 spent leaves $0.70. One $0.58 reservation fits;
        # after it cost $0.40 a second does not
        _write_ledger(tmp_path, {"2026-12-05": {"usd": 8.30, "requests": 30, "searches": 90}})
        client = FakeClient(default=_answer([], usage=USAGE_040))
        _run(monkeypatch, client, now=_utc(5, 21, 10), groups=5)
        assert len(client.calls) == 1
        assert _ledger(tmp_path)["days"]["2026-12-05"]["usd"] == pytest.approx(8.70)

    def test_the_cap_switch(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", "0")
        client = FakeClient(default=_answer([]))
        assert _run(monkeypatch, client) == [] and client.calls == []
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", "lots")
        assert web_search.daily_cap() == 7.0          # the default since the owner's decision of 4 December
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", "-3")
        assert web_search.daily_cap() == 0.0

    def test_the_day_is_the_berlin_day(self, monkeypatch, tmp_path):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", "9")         # the arithmetic of a $9 day
        _write_ledger(tmp_path, {"2026-12-05": {"usd": 9.0, "requests": 30, "searches": 90}})
        late = FakeClient(default=_answer([]))
        _run(monkeypatch, late, now=_utc(5, 22, 30), groups=3)        # 23:30 on the 5th in Berlin
        assert late.calls == []
        after_midnight = FakeClient(default=_answer([]))
        _run(monkeypatch, after_midnight, now=_utc(5, 23, 30), groups=3)   # 00:30 on the 6th in Berlin
        # $9 / 12 runs = $0.75: two $0.58 reservations one after the other, a third would pass it
        assert len(after_midnight.calls) == 2
        days = _ledger(tmp_path)["days"]
        assert days["2026-12-05"]["usd"] == pytest.approx(9.0)
        assert days["2026-12-06"]["usd"] == pytest.approx(2 * COST_OF_ONE)

    def test_spending_is_written_after_every_request(self, monkeypatch, tmp_path):
        class Overloaded(Exception):
            status_code = 529
        client = FakeClient(_answer([_posting(URL_A)]), Overloaded("overloaded"))
        rows = _run(monkeypatch, client, groups=3)
        assert len(rows) == 1 and len(client.calls) == 2
        day = _ledger(tmp_path)["days"]["2026-12-05"]
        assert day["usd"] == pytest.approx(COST_OF_ONE) and day["requests"] == 1

    def test_a_missing_budget_file_starts_the_day_at_zero(self, monkeypatch, tmp_path):
        assert not (tmp_path / "web_search_budget.json").exists()
        client = FakeClient(default=_answer([]))
        _run(monkeypatch, client, groups=1)
        assert len(client.calls) == 1
        assert _ledger(tmp_path)["days"]["2026-12-05"]["requests"] == 1

    @pytest.mark.parametrize("text", ["{not json", "[1, 2]", json.dumps({"days": [1]}),
                                      json.dumps({"days": {"2026-12-05": {"usd": "a lot"}}})])
    def test_a_broken_budget_file_counts_the_day_as_spent(self, monkeypatch, tmp_path, capsys, text):
        (tmp_path / "web_search_budget.json").write_text(text, encoding="utf-8")
        client = FakeClient(default=_answer([]))
        assert _run(monkeypatch, client, groups=2) == [] and client.calls == []
        assert "could not be read" in capsys.readouterr().out
        day = _ledger(tmp_path)["days"]["2026-12-05"]
        assert day["usd"] == pytest.approx(7.0) and day.get("note")      # the default cap, $7
        # the next Berlin day starts afresh
        nxt = FakeClient(default=_answer([]))
        _run(monkeypatch, nxt, now=_utc(6, 9, 10), groups=1)
        assert len(nxt.calls) == 1

    def test_an_unreadable_budget_file_sends_nothing_and_writes_nothing(self, monkeypatch, tmp_path, capsys):
        real_read, writes = storage.read_text, []

        def read_text(name):
            if str(name).endswith("web_search_budget.json"):
                raise storage.StorageUnavailable("access denied")
            return real_read(name)
        monkeypatch.setattr(storage, "read_text", read_text)
        monkeypatch.setattr(storage, "write_text", lambda name, text: writes.append(name))
        client = FakeClient(default=_answer([]))
        assert _run(monkeypatch, client, groups=2) == []
        assert client.calls == [] and writes == []
        assert "budget" in web_search.REPORT["stopped"]

    def test_a_failed_write_stops_the_run_before_the_next_request(self, monkeypatch):
        def write_text(name, text):
            raise OSError("disk full")
        monkeypatch.setattr(storage, "write_text", write_text)
        client = FakeClient(default=_answer([]))
        _run(monkeypatch, client, groups=4)
        assert len(client.calls) == 1
        assert "could not be written" in web_search.REPORT["stopped"]

    def test_an_answer_whose_cost_cannot_be_read_is_booked_at_its_reservation(self, monkeypatch, tmp_path):
        def broken(answer, model=None):
            raise KeyError("usage")
        monkeypatch.setattr(web_search, "request_cost", broken)
        rows = _run(monkeypatch, FakeClient(_answer([_posting(URL_A)])), groups=1)
        assert len(rows) == 1
        assert _ledger(tmp_path)["days"]["2026-12-05"]["usd"] == pytest.approx(RESERVE_SONNET)
        assert web_search.REPORT["cost_assumed_usd"] == pytest.approx(RESERVE_SONNET)

    def test_a_request_is_reserved_at_its_highest_likely_cost(self, monkeypatch):
        assert web_search.max_request_usd("claude-sonnet-5-5") == pytest.approx(RESERVE_SONNET)
        # Opus 5.5 at the prices of its fallback models, $5 / $25
        assert web_search.max_request_usd("claude-opus-5-5") == pytest.approx(
            (150000 * 5 + 20000 * 25) / 1e6 + 0.08)
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_MAX_USES", "3")
        assert web_search.max_request_usd("claude-sonnet-5-5") == pytest.approx(RESERVE_SONNET - 0.05)

    def test_each_group_is_searched_at_least_once_a_day_at_the_default_cap(self, monkeypatch, tmp_path):
        """Twelve runs of one Berlin day with the defaults (five searchers, $7), each request
        costing $0.40, the marks saved after each delivered run."""
        monkeypatch.setattr(web_search, "_client", lambda: FakeClient(default=_answer([], usage=USAGE_040)))
        searched = []
        for hour in range(0, 24, 2):
            now = datetime(2026, 12, 7, hour, 5, tzinfo=UTC) - timedelta(hours=1)    # hh:05 in Berlin
            source_cadence.begin(now)
            web_search.run(now)
            searched += web_search.REPORT["groups"]
            source_cadence.save(source_cadence.run_marks())
        assert set(searched) == {g["id"] for g in web_search.GROUPS}
        assert _ledger(tmp_path)["days"]["2026-12-07"]["usd"] <= 7.0


# -- searchers at once ------------------------------------------------------------------------------
class Overloaded(Exception):
    status_code = 529


class GateClient(FakeClient):
    """Counts how many requests are open at once. With `together` it holds each
    request until that many are open (a barrier): fewer at once fails the test."""

    def __init__(self, *answers, default=None, hold=0.05, together=0, fail_on=""):
        super().__init__(*answers, default=default)
        self.lock = threading.Lock()
        self.open = self.most_open = 0
        self.hold = hold
        self.barrier = threading.Barrier(together, timeout=5) if together else None
        self.fail_on = fail_on

    def _create(self, **kwargs):
        with self.lock:
            self.open += 1
            self.most_open = max(self.most_open, self.open)
        try:
            if self.barrier:
                self.barrier.wait()
            time.sleep(self.hold)
            if self.fail_on and self.fail_on in kwargs["messages"][0]["content"]:
                self.calls.append(copy.deepcopy(kwargs))
                raise Overloaded("Error code: 529 - overloaded")
            return super()._create(**kwargs)
        finally:
            with self.lock:
                self.open -= 1


class TestSearchersAtOnce:
    def test_five_searchers_take_five_groups_at_once(self, monkeypatch, tmp_path):
        client = GateClient(default=_answer([]), together=5)
        _run(monkeypatch, client, now=_utc(5, 21, 10), groups=5, searchers=5)   # the last run: $7 to spend
        assert client.most_open == 5
        assert sorted(web_search.REPORT["groups"]) == ["g0", "g1", "g2", "g3", "g4"]
        assert web_search.REPORT["searchers_started"] == 5
        assert web_search.REPORT["requests"] == 5
        assert _ledger(tmp_path)["days"]["2026-12-05"]["usd"] == pytest.approx(5 * COST_OF_ONE)
        assert sorted(s["searcher"] for s in web_search.REPORT["searchers"]) == [1, 2, 3, 4, 5]
        assert "(5 searchers)" in web_search.email_line(web_search.REPORT)

    def test_searchers_at_once_never_reserve_past_the_share(self, monkeypatch, tmp_path):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", "9")         # the arithmetic of a $9 day
        # The last run with $7.80 spent: a share of $1.20 holds two $0.58 reservations, not three.
        _write_ledger(tmp_path, {"2026-12-05": {"usd": 7.80, "requests": 30, "searches": 90}})
        client = GateClient(default=_answer([], usage=USAGE_040), hold=0.2)
        _run(monkeypatch, client, now=_utc(5, 21, 10), groups=6, searchers=5)
        assert client.most_open == 2
        # after the two cost $0.80, $0.40 is left, less than one more reservation
        assert len(client.calls) == 2
        assert web_search.REPORT["cost_run_usd"] == pytest.approx(0.80)
        assert _ledger(tmp_path)["days"]["2026-12-05"]["usd"] == pytest.approx(8.60)
        assert web_search.REPORT["stopped"] == "this run's share of the daily cap is used"

    def test_a_searcher_waits_for_the_money_another_frees(self, monkeypatch, tmp_path):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", "9")         # the arithmetic of a $9 day
        # A share of $1.00 holds one reservation at a time; each answer costs $0.10 and frees
        # the rest, so the two searchers take turns until $0.50 is spent.
        _write_ledger(tmp_path, {"2026-12-05": {"usd": 8.00, "requests": 30, "searches": 90}})
        client = GateClient(default=_answer([]), hold=0.05)
        _run(monkeypatch, client, now=_utc(5, 21, 10), groups=10, searchers=2)
        assert client.most_open == 1
        assert len(client.calls) == 5
        assert web_search.REPORT["cost_run_usd"] == pytest.approx(5 * COST_OF_ONE)

    def test_one_searcher_failing_does_not_stop_the_others(self, monkeypatch, capsys):
        client = GateClient(default=_answer([_posting(URL_A)]), fail_on="Employer 1")
        rows = _run(monkeypatch, client, now=_utc(5, 21, 10), groups=6, searchers=3)
        assert len(client.calls) == 6
        assert sorted(web_search.REPORT["groups"]) == ["g0", "g2", "g3", "g4", "g5"]
        (failed,) = [s for s in web_search.REPORT["searchers"] if s["stopped"]]
        assert "HTTP 529" in failed["stopped"] and failed["asked"] >= 1
        assert "HTTP 529" in web_search.REPORT["stopped"]
        assert [r["url"] for r in rows] == [URL_A]           # one row: the same link from every group
        assert web_search.email_line(web_search.REPORT).endswith(
            "(3 searchers; stopped: the API is overloaded or failing (HTTP 529)).")
        assert "this searcher stops, the others go on" in capsys.readouterr().out

    def test_more_searchers_than_groups_give_their_reservations_back(self, monkeypatch, tmp_path):
        client = GateClient(default=_answer([]))
        _run(monkeypatch, client, now=_utc(5, 21, 10), groups=2, searchers=5)
        assert len(client.calls) == 2
        assert web_search.REPORT["stopped"] == ""
        assert _ledger(tmp_path)["days"]["2026-12-05"]["usd"] == pytest.approx(2 * COST_OF_ONE)


# -- dates --------------------------------------------------------------------------------------------
class TestDates:
    @pytest.mark.parametrize("now,active", [
        (_utc(12, 12), True),
        (_utc(13, 22, 30), True),          # 23:30 on the 13th in Berlin: the last day still counts
        (_utc(13, 23, 30), False),         # 00:30 on the 14th in Berlin
        (_utc(20, 9), False)])
    def test_active_until_the_13th_in_berlin(self, monkeypatch, capsys, now, active):
        client = FakeClient(default=_answer([]))
        _run(monkeypatch, client, now=now)
        assert bool(client.calls) is active
        assert web_search.REPORT["active"] is active
        out = capsys.readouterr().out
        if not active:
            assert out.count("[ClaudeWebSearch]") == 1 and "2026-12-13" in out
            assert source_cadence.SKIPPED["ClaudeWebSearch"]
            assert web_search.email_line(web_search.REPORT) == ""

    @pytest.mark.parametrize("value,now,active", [
        ("2026-12-20", _utc(15), True), ("off", _utc(5), False), ("someday", _utc(12), True),
        ("someday", _utc(14), False), ("2026-12-01", _utc(5), False)])
    def test_the_until_switch(self, monkeypatch, value, now, active):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_UNTIL", value)
        assert web_search.active(now)[0] is active

    def test_no_key_no_request(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY")
        client = FakeClient(default=_answer([]))
        assert _run(monkeypatch, client) == [] and client.calls == []
        assert "ANTHROPIC_API_KEY" in web_search.REPORT["stopped"]


# -- errors, refusals, paused turns -----------------------------------------------------------------
class RateLimitError(Exception):
    status_code = 429


class BadRequestError(Exception):
    status_code = 400


class AuthenticationError(Exception):
    status_code = 401


class APITimeoutError(Exception):
    pass


class TestErrors:
    @pytest.mark.parametrize("error,words", [
        (RateLimitError("Error code: 429 - rate_limit_error"), "rate limit"),
        (BadRequestError("Error code: 400 - Web search is not enabled for this organization."),
         "web search is not enabled"),
        (BadRequestError("Error code: 400 - invalid tool type"), "HTTP 400"),
        (AuthenticationError("invalid x-api-key"), "key"),
        (RuntimeError("something unexpected"), "RuntimeError")])
    def test_an_api_error_is_logged_and_the_run_goes_on(self, monkeypatch, capsys, error, words):
        client = FakeClient(error)
        assert _run(monkeypatch, client, groups=3) == []
        assert len(client.calls) == 1                     # no second try in the same run
        assert words in web_search.REPORT["stopped"]
        assert words in capsys.readouterr().out
        assert web_search.email_line(web_search.REPORT).startswith("Web search: 0 searches")

    def test_a_timeout_is_booked_at_its_reservation(self, monkeypatch, tmp_path):
        client = FakeClient(APITimeoutError("Request timed out."))
        _run(monkeypatch, client, groups=2)
        assert "timed out" in web_search.REPORT["stopped"]
        day = _ledger(tmp_path)["days"]["2026-12-05"]
        assert day["usd"] == pytest.approx(RESERVE_SONNET)
        assert web_search.REPORT["cost_assumed_usd"] == pytest.approx(RESERVE_SONNET)

    def test_a_refusal_never_crashes_the_run(self, monkeypatch, capsys):
        refusal = _answer(None, results=(), stop="refusal",
                          extra={"stop_details": {"type": "refusal", "category": "cyber", "explanation": None}})
        client = FakeClient(refusal, _answer([_posting(URL_A)]))
        rows = _run(monkeypatch, client, groups=2)
        assert [r["url"] for r in rows] == [URL_A]
        assert web_search.REPORT["refusals"] == 1
        assert "refused" in capsys.readouterr().out
        assert web_search.REPORT["requests"] == 2

    def test_two_refusals_stop_the_run(self, monkeypatch):
        refusal = _answer(None, results=(), stop="refusal")
        client = FakeClient(refusal, refusal, _answer([_posting(URL_A)]))
        assert _run(monkeypatch, client, groups=3) == []
        assert len(client.calls) == 2 and "refus" in web_search.REPORT["stopped"]

    def test_a_paused_turn_is_continued_once(self, monkeypatch):
        paused = _answer(None, results=(URL_A,), stop="pause_turn", extra={"container": {"id": "cont_1"}})
        final = _answer([_posting(URL_A), _posting(URL_B)], results=(URL_B,))
        client = FakeClient(paused, final)
        rows = _run(monkeypatch, client)
        assert sorted(r["url"] for r in rows) == sorted([URL_A, URL_B])   # links of both answers count
        first, second = client.calls
        assert second["messages"][:1] == first["messages"]
        assert second["messages"][1]["role"] == "assistant"
        assert second["messages"][1]["content"] == paused["content"]
        assert second["container"] == "cont_1" and second["tools"] == first["tools"]
        assert web_search.REPORT["requests"] == 2

    def test_a_turn_paused_twice_is_left(self, monkeypatch):
        paused = _answer(None, results=(URL_A,), stop="pause_turn")
        client = FakeClient(paused, paused, _answer([_posting(URL_A)]))
        assert _run(monkeypatch, client) == []
        assert len(client.calls) == 2

    def test_a_cut_off_report_keeps_its_complete_postings(self, monkeypatch):
        answer = _answer([_posting(URL_A), {"title": "Data Intern", "url": URL_B}], stop="max_tokens")
        (row,) = _run(monkeypatch, FakeClient(answer))
        assert row["url"] == URL_A


# -- the email line and the run statistics ----------------------------------------------------------
class TestReporting:
    def test_the_email_line(self):
        report = {"active": True, "searches": 3, "cost_run_usd": 0.5712, "cost_today_usd": 2.1,
                  "daily_cap_usd": 7.0, "stopped": ""}
        assert web_search.email_line(report) == \
            "Web search: 3 searches, $0.57 this run, $2.10 today of the $7.00 daily cap."
        report.update(searches=1, stopped="the day's cap is reached")
        assert web_search.email_line(report) == ("Web search: 1 search, $0.57 this run, $2.10 today of the "
                                                 "$7.00 daily cap (stopped: the day's cap is reached).")
        assert web_search.email_line({}) == ""

    def test_the_usual_end_of_a_run_is_not_called_a_stop_in_the_email(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_DAILY_USD", "9")         # the arithmetic of a $9 day
        _run(monkeypatch, FakeClient(default=_answer([], usage=USAGE_040)), now=_utc(5, 13, 10), groups=10)
        assert web_search.REPORT["stopped"] == "this run's share of the daily cap is used"
        assert web_search.email_line(web_search.REPORT) == \
            "Web search: 4 searches, $1.60 this run, $1.60 today of the $9.00 daily cap (1 searcher)."

    def _scrape(self, monkeypatch, fake_scrape_all, history=()):
        monkeypatch.setattr(main, "load_seen", lambda: {})
        monkeypatch.setattr(main, "_load_run_history", lambda: list(history))
        monkeypatch.setattr(main, "_load_source_registry", lambda: {})
        monkeypatch.setattr(main, "scrape_all", fake_scrape_all)
        monkeypatch.setattr(main, "_SKIPPED_SOURCES", frozenset())
        return main.node_scrape({})

    def test_the_line_reaches_the_email_notes(self, monkeypatch):
        def fake_scrape_all():
            web_search.REPORT.update({"active": True, "searches": 4, "cost_run_usd": 0.8,
                                      "cost_today_usd": 1.6, "daily_cap_usd": 7.0, "stopped": ""})
            return []
        out = self._scrape(monkeypatch, fake_scrape_all)
        assert "Web search: 4 searches, $0.80 this run, $1.60 today of the $7.00 daily cap." in out["run_notes"]
        assert out["web_search"]["searches"] == 4

    def test_a_report_from_an_earlier_run_is_not_repeated(self, monkeypatch):
        web_search.REPORT.update({"active": True, "searches": 9})
        out = self._scrape(monkeypatch, lambda: [])
        assert not [n for n in out["run_notes"] if n.startswith("Web search:")]
        assert out["web_search"] == {}

    def test_the_email_shows_eight_notes(self):
        import notifier
        html = notifier._build_html([], notes=[f"note {i}" for i in range(9)])
        assert "note 7" in html and "note 8" not in html

    def _persist(self, monkeypatch, tmp_path, **state_kw):
        import metrics
        import scorer
        import sweep
        recorded = []
        monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
        monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
        monkeypatch.setattr(main, "save_seen", lambda s: None)
        monkeypatch.setattr(main, "load_digested", lambda: {})
        monkeypatch.setattr(main, "save_digested", lambda d: None)
        monkeypatch.setattr(main, "_record_shown", lambda top, near: None)
        monkeypatch.setattr(main, "_archive_postings", lambda top, near: None)
        monkeypatch.setattr(main, "_archive_scored", lambda scored, skip_ids=(): None)
        monkeypatch.setattr(main, "_write_audit", lambda: None)
        monkeypatch.setattr(main, "_update_source_registry", lambda c: None)
        monkeypatch.setattr(main, "_record_run_stats", lambda s: recorded.append(s))
        monkeypatch.setattr(sweep, "save", lambda: None)
        monkeypatch.setattr(metrics, "publish", lambda **kw: None)
        monkeypatch.setattr(scorer, "estimated_cost_usd", lambda: 0.10)
        state = {"dry_run": False, "seen": {}, "email_ok": True, "all_jobs": [], "scored": [],
                 "web_search": {"active": True, "requests": 2, "searches": 7, "cost_run_usd": 0.45,
                                "cost_today_usd": 1.2, "daily_cap_usd": 7.0},
                 "sources_skipped": {"Adzuna": "read every 10 h", "BraveSearch": "off until 2026-12-13"},
                 "source_marks": {"slow|Remotive": "2026-12-05T13:10:00+00:00"}}
        state.update(state_kw)
        main.node_persist(state)
        return recorded

    def test_the_cost_goes_into_llm_cost_and_the_run_statistics(self, monkeypatch, tmp_path):
        (stats,) = self._persist(monkeypatch, tmp_path)
        assert stats["llm_cost_usd"] == pytest.approx(0.55)
        assert stats["web_search"]["searches"] == 7 and stats["web_search"]["cost_run_usd"] == 0.45
        assert stats["sources_skipped"] == {"Adzuna": "read every 10 h", "BraveSearch": "off until 2026-12-13"}
        assert "Adzuna" not in stats["sources"]           # skipped, not counted as zero

    def test_the_marks_are_saved_by_a_delivered_run_only(self, monkeypatch, tmp_path):
        marks = tmp_path / "source_reads.json"
        self._persist(monkeypatch, tmp_path, email_ok=False)
        assert not marks.exists()
        self._persist(monkeypatch, tmp_path, dry_run=True)
        assert not marks.exists()
        self._persist(monkeypatch, tmp_path)
        assert json.loads(marks.read_text(encoding="utf-8")) == {"slow|Remotive": "2026-12-05T13:10:00+00:00"}

    def test_the_new_keys_are_in_the_graph_state(self):
        import graph
        assert {"web_search", "sources_skipped", "source_marks"} <= set(graph.RunState.__annotations__)


# -- which sources a run leaves out on purpose -----------------------------------------------------
def _stub_every_scraper(monkeypatch):
    ran = []
    for name in dir(scrapers):
        if not name.startswith("scrape_") or name in ("scrape_all", "scrape_company_page"):
            continue
        if not callable(getattr(scrapers, name)):
            continue

        def stub(_name=name):
            ran.append(_name)
            return []
        stub.__name__ = name
        monkeypatch.setattr(scrapers, name, stub)
    return ran


def _marks(tmp_path, now, **hours_ago):
    data = {f"slow|{k.replace('_', '-')}": (now - timedelta(hours=h)).isoformat() for k, h in hours_ago.items()}
    (tmp_path / "source_reads.json").write_text(json.dumps(data), encoding="utf-8")


class TestBrave:
    def _scrape_all(self, monkeypatch, now):
        monkeypatch.setattr(source_cadence, "_utcnow", lambda: now)
        ran = _stub_every_scraper(monkeypatch)
        scrapers.scrape_all()
        return ran

    @pytest.mark.parametrize("now,runs", [(_utc(4, 13), False), (_utc(13, 22, 30), False),
                                          (_utc(13, 23, 30), True), (_utc(14, 9), True)])
    def test_brave_sends_no_request_until_the_13th(self, monkeypatch, now, runs):
        ran = self._scrape_all(monkeypatch, now)
        assert ("scrape_brave_search" in ran) is runs
        assert ("BraveSearch" in source_cadence.SKIPPED) is not runs

    def test_the_switch_brings_brave_back_early(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_BRAVE_OFF_UNTIL", "2026-12-01")
        assert "scrape_brave_search" in self._scrape_all(monkeypatch, _utc(5))

    def test_negative_max_queries_send_no_request(self, monkeypatch):
        monkeypatch.setattr(scrapers, "_BRAVE_MAX_QUERIES", -1)
        assert scrapers._brave_query_slice() == []
        calls = []
        monkeypatch.setattr(scrapers.requests, "get", lambda *a, **k: calls.append(a) or None)
        monkeypatch.setenv("BRAVE_API_KEY", "test-key")
        monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)
        assert scrapers.scrape_brave_search() == [] and calls == []
        assert "scrape_brave_search" not in self._scrape_all(monkeypatch, _utc(20))
        assert "BRAVE_MAX_QUERIES" in source_cadence.SKIPPED["BraveSearch"]

    def test_the_web_search_runs_in_the_background(self, monkeypatch):
        assert "scrape_claude_web_search" in self._scrape_all(monkeypatch, _utc(5))
        assert "scrape_claude_web_search" in scrapers._BACKGROUND_SCRAPERS
        assert scrapers._PARTIAL_BUFFERS["scrape_claude_web_search"] is scrapers._WEB_SEARCH_PARTIAL


class TestSlowSources:
    def test_read_at_most_every_ten_hours(self, monkeypatch, tmp_path):
        now = _utc(5, 13)
        _marks(tmp_path, now, Adzuna=4, Remotive=11, Jobicy=9.4, Workday_CXS=9.6)
        monkeypatch.setattr(source_cadence, "_utcnow", lambda: now)
        ran = _stub_every_scraper(monkeypatch)
        scrapers.scrape_all()
        assert "scrape_adzuna" not in ran and "scrape_jobicy" not in ran
        assert {"scrape_remotive", "scrape_workday_cxs", "scrape_workday_cxs_fulltime"} <= set(ran)
        assert set(source_cadence.SKIPPED) >= {"Adzuna", "Jobicy"}
        assert source_cadence.SKIPPED["Adzuna"] == "read every 10 h"
        marks = source_cadence.run_marks()
        assert {"slow|Remotive", "slow|Workday-CXS"} <= set(marks)
        assert "slow|Adzuna" not in marks and "slow|Jobicy" not in marks

    def test_never_read_means_read_now(self, monkeypatch):
        monkeypatch.setattr(source_cadence, "_utcnow", lambda: _utc(5))
        ran = _stub_every_scraper(monkeypatch)
        scrapers.scrape_all()
        assert {"scrape_adzuna", "scrape_remotive", "scrape_jobicy", "scrape_workday_cxs"} <= set(ran)

    def test_a_fault_in_the_plan_asks_every_source(self, monkeypatch, capsys):
        monkeypatch.setattr(source_cadence, "_utcnow", lambda: _utc(5))

        def broken(*args, **kwargs):
            raise RuntimeError("a bug")
        monkeypatch.setattr(source_cadence, "plan", broken)
        ran = _stub_every_scraper(monkeypatch)
        scrapers.scrape_all()
        assert {"scrape_brave_search", "scrape_adzuna", "scrape_workday_cxs"} <= set(ran)
        assert "all are asked" in capsys.readouterr().out

    @pytest.mark.parametrize("value,hours", [("0", 0.0), ("6", 6.0), ("soon", 10.0), ("-2", 0.0), ("", 10.0)])
    def test_the_switch(self, monkeypatch, value, hours):
        monkeypatch.setenv("JOBHUNTER_SLOW_SOURCE_HOURS", value)
        assert source_cadence.slow_hours() == hours

    def test_zero_hours_read_them_every_run(self, monkeypatch, tmp_path):
        now = _utc(5, 13)
        _marks(tmp_path, now, Adzuna=1, Remotive=1, Jobicy=1, Workday_CXS=1)
        monkeypatch.setenv("JOBHUNTER_SLOW_SOURCE_HOURS", "0")
        source_cadence.begin(now)
        assert source_cadence.plan(["scrape_adzuna", "scrape_remotive", "scrape_jobicy"], now=now) == {}

    def test_a_timed_out_source_is_not_marked_read(self, monkeypatch):
        monkeypatch.setattr(source_cadence, "_utcnow", lambda: _utc(5))
        _stub_every_scraper(monkeypatch)
        real = scrapers._run_scraper_guarded
        monkeypatch.setattr(scrapers, "_run_scraper_guarded",
                            lambda s: ([], True) if s.__name__ == "scrape_workday_cxs_fulltime" else real(s))
        monkeypatch.setattr(scrapers, "_PENDING_SCRAPERS", [])
        scrapers.scrape_all()
        marks = source_cadence.run_marks()
        assert "slow|Workday-CXS" not in marks and "slow|Remotive" in marks

    @pytest.mark.parametrize("text", ["{oops", "[1]", json.dumps({"slow|Adzuna": "yesterday"})])
    def test_a_broken_marks_file_reads_every_source(self, tmp_path, text):
        (tmp_path / "source_reads.json").write_text(text, encoding="utf-8")
        now = _utc(5)
        source_cadence.begin(now)
        assert source_cadence.plan(["scrape_adzuna"], now=now) == {}

    def test_saving_keeps_the_later_time_and_other_keys(self, tmp_path):
        path = tmp_path / "source_reads.json"
        path.write_text(json.dumps({"slow|Adzuna": "2026-12-05T10:00:00+00:00",
                                    "group|g1": "2026-12-05T08:00:00+00:00"}), encoding="utf-8")
        assert source_cadence.save({"slow|Adzuna": "2026-12-05T09:00:00+00:00",
                                    "slow|Remotive": "2026-12-05T11:00:00+00:00"})
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "slow|Adzuna": "2026-12-05T10:00:00+00:00", "group|g1": "2026-12-05T08:00:00+00:00",
            "slow|Remotive": "2026-12-05T11:00:00+00:00"}
        assert source_cadence.save({}) is False

    def test_an_unreadable_marks_file_is_not_overwritten(self, monkeypatch):
        writes = []

        def read_text(name):
            raise storage.StorageUnavailable("timeout")
        monkeypatch.setattr(storage, "read_text", read_text)
        monkeypatch.setattr(storage, "write_text", lambda name, text: writes.append(name))
        assert source_cadence.save({"slow|Adzuna": "2026-12-05T10:00:00+00:00"}) is False
        assert writes == []


# -- the warnings ---------------------------------------------------------------------------------
class TestNoWarningForSourcesLeftOut:
    HISTORY = [{"sources": {"Adzuna": 40, "BraveSearch": 15, "Remotive": 12}}] * 5 + [{"sources": {}}] * 2

    def _scrape(self, monkeypatch, skipped):
        def fake_scrape_all():
            source_cadence.SKIPPED.update(skipped)
            return []
        monkeypatch.setattr(main, "load_seen", lambda: {})
        monkeypatch.setattr(main, "_load_run_history", lambda: list(self.HISTORY))
        monkeypatch.setattr(main, "_load_source_registry", lambda: {})
        monkeypatch.setattr(main, "scrape_all", fake_scrape_all)
        monkeypatch.setattr(main, "_SKIPPED_SOURCES", frozenset())
        return main.node_scrape({})

    def test_without_the_skip_the_alarm_rings(self, monkeypatch):
        warnings = self._scrape(monkeypatch, {})["health_warnings"]
        assert [w for w in warnings if "'Adzuna'" in w] and [w for w in warnings if "'BraveSearch'" in w]

    def test_sources_left_out_on_purpose_raise_no_warning(self, monkeypatch):
        out = self._scrape(monkeypatch, {"Adzuna": "read every 10 h", "BraveSearch": "off until 2026-12-13"})
        assert not [w for w in out["health_warnings"] if "'Adzuna'" in w or "'BraveSearch'" in w]
        assert [w for w in out["health_warnings"] if "'Remotive'" in w]        # the others still count
        assert out["sources_skipped"] == {"Adzuna": "read every 10 h", "BraveSearch": "off until 2026-12-13"}
        (sources,) = [n for n in out["run_notes"] if n.startswith("Sources that delivered today")]
        assert "Adzuna (read every 10 h)" in sources and "BraveSearch (off until 2026-12-13)" in sources

    def test_the_registry_and_the_quiet_list_leave_them_out(self, monkeypatch):
        monkeypatch.setattr(main, "_SKIPPED_SOURCES", frozenset({"BraveSearch"}))
        registry = {"BraveSearch": {"typical": 15, "last_nonzero": "2026-11-30T09:00:00+00:00"},
                    "Adzuna": {"typical": 40, "last_nonzero": "2026-11-30T09:00:00+00:00"}}
        warnings = main._absent_source_warnings_from(registry, {}, _utc(5))
        assert [w for w in warnings if "'Adzuna'" in w] and not [w for w in warnings if "'BraveSearch'" in w]
        assert main._quiet_today(registry, {}) == ["Adzuna"]

    def test_runs_that_left_a_source_out_do_not_count_as_zero(self, monkeypatch):
        skipped = {"sources": {}, "sources_skipped": {"Adzuna": "read every 10 h"}}
        read = {"sources": {"Adzuna": 40}}
        history = [read, skipped, skipped, skipped, skipped, read, skipped, skipped]
        assert main._dead_source_warnings(history, {}) == []
        # read and empty three times in a row: that is the alarm, skipped runs between them or not
        empty = {"sources": {}}
        history = [read] * 4 + [empty, skipped, empty]
        assert [w for w in main._dead_source_warnings(history, {}) if "'Adzuna'" in w]

    def test_a_list_of_skipped_names_in_old_lines_is_read_too(self):
        history = [{"sources": {"Adzuna": 40}}] * 4 + [{"sources": {}, "sources_skipped": ["Adzuna"]}] * 3
        assert main._dead_source_warnings(history, {}) == []
