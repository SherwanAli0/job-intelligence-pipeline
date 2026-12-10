"""Workday fixes of 9 December 2026, from the check of the runs of 4 to 9 December.

1. The link of a Workday posting carries the site: https://{host}/{site}/job/...
   Built without it, the link answered 404 in the email and in the later text
   fetch (681 times). The older Workday source had /job/ twice. The full-time
   pass still skips what the base pass returned.
2. After the first refusal (429, 451 or 503) from an employer in a run, none of
   its single ads is asked again in this run (10,459 refused single ads in 62
   runs), neither in the pass that met it nor in the full-time pass. The rows go
   on without text and with the right link. An employer the list stage left
   alone counts as refused; a first 429 that the list stage waited out does not.
3. A 451 at the list stage is a refusal like 429 and 503, without a wait: the
   robots guard answers it for the whole run.
4. The later text fetch asks no page again right after a refusal, asks a host
   that refused in this run nothing more, nor a Workday employer that refused the
   reader. A 500 still gets its one paced second ask. LinkedIn pages there follow
   the same rule; the LinkedIn lane's own handling is unchanged.
5. An ad without text keeps its count when its source was left out of the run,
   when its Workday employer's list did not answer or was cut short, and when its
   site refused in the run so that its page was not asked. Three failed asks
   still end it.

No test makes a connection: every answer comes from a script.
"""
import inspect
import json
import re
import socket
from datetime import date, timedelta
from urllib.parse import urlsplit

import pytest

import liveness
import main
import metrics
import scrapers
import source_cadence
import sweep

AD = ("You will build data pipelines and machine learning models with Python and SQL in an "
      "international team. We offer flexible hours, mentoring and the chance to work on real "
      "products with experienced colleagues who support you from the first day on. ") * 2
PAGE = ('<html><head><script type="application/ld+json">'
        + json.dumps({"@context": "https://schema.org", "@type": "JobPosting",
                      "title": "Working Student Data Science", "description": "<p>" + AD + "</p>"})
        + "</script></head><body></body></html>")
ACME = ("acme", "wd5", "AcmeCareers", "student")       # a search string: one search, one list request
GLOBEX = ("globex", "wd3", "GlobexJobs", "student")
INITECH = ("initech", "wd1", "External")                # no search string: student, plain and full-time searches
UMBRELLA = ("umbrella", "wd5", "Careers")
HOST = {e[0]: f"{e[0]}.{e[1]}.myworkdayjobs.com" for e in (ACME, GLOBEX, INITECH, UMBRELLA)}
LEFT_OUT = {"Workday-CXS": "read every 10 h"}


class _Resp:
    def __init__(self, status=200, data=None, text="", headers=None):
        self.status_code, self._data, self.text, self.headers = status, data, text, headers or {}
        self.content = text.encode("utf-8")

    def json(self):
        return self._data if self._data is not None else {}


def _posting(tenant, i, title="Working Student Data Science"):
    return {"title": f"{title} {tenant} {i} (m/f/d)", "locationsText": "Berlin, Germany",
            "externalPath": f"/job/Berlin/{title.replace(' ', '-')}_R{tenant}{i}", "postedOn": "Posted Today"}


class _Workday:
    """Workday employers and other sites answering from a script per host: list
    answers, single-ad answers and page answers, each a list of status codes
    taken in turn (200 when it runs out). A Workday page link without the site
    part answers 404, as production showed."""

    def __init__(self, monkeypatch, postings=None, lists=None, details=None, pages=None):
        self.postings = postings or {}          # host -> [postings] or {search text: [postings]}
        self.lists = {h: list(v) for h, v in (lists or {}).items()}
        self.details = {h: list(v) for h, v in (details or {}).items()}
        self.pages = {h: list(v) for h, v in (pages or {}).items()}
        self.asked, self.sleeps = [], []
        monkeypatch.setattr(scrapers, "_guarded_post", self.post)
        monkeypatch.setattr(scrapers, "_guarded_get", self.get)
        monkeypatch.setattr(scrapers.time, "sleep", self.sleeps.append)

    @staticmethod
    def _next(script):
        return script.pop(0) if script else 200

    def post(self, url, json=None, **kw):
        host = urlsplit(url).netloc
        self.asked.append(("list", host, url))
        status = self._next(self.lists.setdefault(host, []))
        found = self.postings.get(host, [])
        if isinstance(found, dict):
            found = found.get((json or {}).get("searchText", ""), [])
        return _Resp(status, {"jobPostings": list(found) if status == 200 else [], "facets": []})

    def get(self, url, **kw):
        parts = urlsplit(url)
        if "/wday/cxs/" in parts.path:
            self.asked.append(("detail", parts.netloc, url))
            status = self._next(self.details.setdefault(parts.netloc, []))
            return _Resp(status, {"jobPostingInfo": {"jobDescription": "<p>" + AD + "</p>"}})
        self.asked.append(("page", parts.netloc, url))
        if parts.netloc.endswith(".myworkdayjobs.com") and not re.match(r"^/[^/]+/job/", parts.path):
            return _Resp(404)
        status = self._next(self.pages.setdefault(parts.netloc, []))
        return _Resp(status, text=PAGE if status == 200 else "")

    def count(self, kind, who=None):
        host = HOST.get(who, who)
        return sum(1 for k, h, _u in self.asked if k == kind and (who is None or h == host))


def _new_run():
    """What scrape_all does when a run begins."""
    getattr(scrapers, "_wd_run_reset", lambda: None)()
    getattr(scrapers, "_TEXT_REFUSED", set()).clear()
    scrapers._wd_answers_reset()
    with scrapers._BODY_LOCK:
        scrapers._BODY_OUTCOMES.clear()


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """No connection out; every request goes through the guarded calls the fakes replace."""
    def refuse(*args, **kwargs):
        raise OSError("tests make no connections")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    direct = []
    monkeypatch.setattr(scrapers.requests, "get", lambda *a, **k: direct.append(a) or _Resp(599))
    monkeypatch.setattr(scrapers.requests, "post", lambda *a, **k: direct.append(a) or _Resp(599))
    monkeypatch.setattr(scrapers, "SCRAPE_WORKERS", 1)
    monkeypatch.setattr(scrapers, "_LINKEDIN_SLOW_LANE_WORKERS", 1)
    for name in ("JOBHUNTER_REFUSALS_LEFT_ALONE", "JOBHUNTER_WORKDAY_LINK_SITE", "JOBHUNTER_BODY_RETRY_KEEP_COUNT",
                 "JOBHUNTER_TEXT_FETCH_WAIT", "JOBHUNTER_REFUSED_PAGE_LATER", "JOBHUNTER_BODY_RETRY_ROWS"):
        monkeypatch.delenv(name, raising=False)
    _new_run()
    yield
    _new_run()
    assert direct == [], "a request went past the guarded calls"


def _read(monkeypatch, *tenants, fulltime=False):
    """The Workday reader of one run: the base pass, and the full-time pass when asked."""
    monkeypatch.setattr(scrapers, "WORKDAY_CXS_TENANTS", list(tenants))
    rows = scrapers.scrape_workday_cxs()
    if fulltime:
        rows += scrapers.scrape_workday_cxs_fulltime()
    return rows


def _row(id, url, source="Personio"):
    return {"id": id, "title": "Working Student Data Science (m/f/d)", "company": "Acme",
            "location": "Berlin, Germany", "url": url, "source": source,
            "description": f"View full job on Workday: {url}", "_stub": True}


def _persist(monkeypatch, tmp_path, state):
    """node_persist of a delivered run with every other side effect held. Returns the ids marked seen."""
    monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
    monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
    seen = {}
    monkeypatch.setattr(main, "save_seen", lambda s: seen.update(s))
    for name in ("save_digested", "_record_shown", "_archive_postings", "_write_audit",
                 "_update_source_registry", "_record_run_stats"):
        monkeypatch.setattr(main, name, lambda *a, **k: None)
    monkeypatch.setattr(main, "_archive_scored", lambda scored, skip_ids=(): None)
    monkeypatch.setattr(main, "load_digested", lambda: {})
    monkeypatch.setattr(metrics, "publish", lambda **kw: None)
    monkeypatch.setattr(sweep, "save", lambda: None)
    monkeypatch.setattr(source_cadence, "save", lambda marks: True)
    main.node_persist(dict({"dry_run": False, "seen": {}, "email_ok": True, "all_jobs": [], "scored": [],
                            "sources_skipped": {}}, **state))
    return set(seen)


def _run(monkeypatch, tmp_path, tenants=(), leave_out=False):
    """One delivered run of the Workday path: the reader (unless the run leaves Workday
    out), the later text fetch and node_persist. Returns (rows, ids marked seen)."""
    _new_run()
    rows = [] if leave_out else _read(monkeypatch, *tenants)
    unresolved = main._fill_missing_bodies(rows)
    seen = _persist(monkeypatch, tmp_path, {"all_jobs": rows, "body_unresolved": unresolved,
                                            "sources_skipped": LEFT_OUT if leave_out else {}})
    return rows, seen


def _counts(tmp_path):
    p = tmp_path / "body_retry.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _seed(tmp_path, counts, origins):
    (tmp_path / "body_retry.json").write_text(json.dumps(counts), encoding="utf-8")
    (tmp_path / "body_retry_from.json").write_text(json.dumps(origins), encoding="utf-8")


# -- 1. the link --------------------------------------------------------------------------------------
class TestTheLink:
    LINK = "https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/Berlin/Working-Student-Data-Science_Racme1"

    def test_the_link_carries_the_site(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", 1)]})
        (row,) = _read(monkeypatch, ACME)
        assert row["url"] == self.LINK
        assert row["description"].startswith("You will build") and not row.get("_stub")
        # the single ad itself is asked at the list's own address, as before
        assert wd.asked[-1] == ("detail", HOST["acme"], "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/"
                                "AcmeCareers/job/Berlin/Working-Student-Data-Science_Racme1")

    def test_a_row_without_text_names_the_working_link(self, monkeypatch):
        _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", 1)]}, details={HOST["acme"]: [500]})
        (row,) = _read(monkeypatch, ACME)
        assert row["url"] == self.LINK and row["_stub"] is True
        assert row["description"] == f"View full job on Workday: {self.LINK}"

    def test_a_posting_without_a_path_keeps_the_list_address(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={HOST["acme"]: [dict(_posting("acme", 1), externalPath="")]})
        (row,) = _read(monkeypatch, ACME)
        assert row["url"] == "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/AcmeCareers/jobs"
        assert wd.count("detail") == 0 and row["_stub"] is True

    def test_the_full_time_pass_still_skips_what_the_base_pass_returned(self, monkeypatch):
        both = _posting("initech", 1, "Junior Data Scientist")
        wd = _Workday(monkeypatch, postings={HOST["initech"]: {
            "intern": [both], "junior": [both, _posting("initech", 2, "Graduate Data Analyst")]}})
        rows = _read(monkeypatch, INITECH, fulltime=True)
        assert [r["url"].rsplit("_", 1)[1] for r in rows] == ["Rinitech1", "Rinitech2"]
        assert all("/External/job/" in r["url"] for r in rows)
        assert wd.count("detail") == 2                      # the posting both passes found is asked once

    def test_the_older_workday_source_has_job_once(self, monkeypatch):
        _Workday(monkeypatch, postings={HOST["globex"]: [_posting("globex", 1)]})
        monkeypatch.setattr(scrapers, "WORKDAY_KEYWORDS", ["data science"])
        (row,) = scrapers._scrape_workday_tenant("globex", "GlobexJobs", "Globex")
        assert row["url"] == ("https://globex.wd3.myworkdayjobs.com/GlobexJobs/job/Berlin/"
                              "Working-Student-Data-Science_Rglobex1")

    def test_the_liveness_check_reads_the_link_also_on_a_host_with_two_sites(self, monkeypatch):
        _Workday(monkeypatch, postings={"pwx.wd3.myworkdayjobs.com": [_posting("pwx", 1, "Intern Data")]})
        (row,) = _read(monkeypatch, ("pwx", "wd3", "Campus", "intern"))
        monkeypatch.setattr(scrapers, "WORKDAY_CXS_TENANTS", [("pwx", "wd3", "Experienced"), ("pwx", "wd3", "Campus")])
        api, _headers = liveness.probe(row["url"])
        assert api == "https://pwx.wd3.myworkdayjobs.com/wday/cxs/pwx/Campus/job/Berlin/Intern-Data_Rpwx1"

    def test_with_the_switch_off_both_sources_build_their_old_links(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WORKDAY_LINK_SITE", "off")
        _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", 1)], HOST["globex"]: [_posting("globex", 1)]})
        (row,) = _read(monkeypatch, ACME)
        assert row["url"] == "https://acme.wd5.myworkdayjobs.com/job/Berlin/Working-Student-Data-Science_Racme1"
        monkeypatch.setattr(scrapers, "WORKDAY_KEYWORDS", ["data science"])
        (old,) = scrapers._scrape_workday_tenant("globex", "GlobexJobs", "Globex")
        assert old["url"] == ("https://globex.wd3.myworkdayjobs.com/GlobexJobs/job//job/Berlin/"
                              "Working-Student-Data-Science_Rglobex1")


# -- 2. single ads after a refusal ----------------------------------------------------------------------
class TestSingleAdsAfterARefusal:
    @pytest.mark.parametrize("status", [429, 451, 503])
    def test_after_the_first_refusal_no_single_ad_of_that_employer_is_asked(self, monkeypatch, status):
        wd = _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", i) for i in range(1, 6)],
                                             HOST["globex"]: [_posting("globex", i) for i in range(1, 4)]},
                      details={HOST["acme"]: [200, status]})
        rows = _read(monkeypatch, ACME, GLOBEX)
        acme = [r for r in rows if r["company"] == "acme"]
        assert wd.count("detail", "acme") == 2              # one answered, one refused, then none
        assert wd.count("detail", "globex") == 3            # another employer is not touched
        assert [bool(r.get("_stub")) for r in acme] == [False, True, True, True, True]
        assert all(r["url"].startswith("https://acme.wd5.myworkdayjobs.com/AcmeCareers/job/") for r in acme)
        assert scrapers._WD_ANSWERS == {("detail", status): 1}
        assert wd.sleeps.count(0.15) == 2 + 3                # no pause, and no wait, for an ad not asked
        assert set(wd.sleeps) <= {0.15}

    def test_the_log_says_how_many_single_ads_were_not_asked(self, monkeypatch, capsys):
        _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", i) for i in range(1, 5)]},
                 details={HOST["acme"]: [429]})
        _read(monkeypatch, ACME)
        assert "[WD-CXS] 3 single ads not asked, their employer having refused in this run (1: acme)" \
            in capsys.readouterr().out

    def test_the_full_time_pass_asks_none_of_its_single_ads_either(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={
            HOST["initech"]: {"intern": [_posting("initech", 1)],
                              "junior": [_posting("initech", 2, "Junior Data Scientist")]},
            HOST["umbrella"]: {"intern": [_posting("umbrella", 1)],
                               "junior": [_posting("umbrella", 2, "Junior Data Scientist")]}},
            details={HOST["initech"]: [429]})
        rows = _read(monkeypatch, INITECH, UMBRELLA, fulltime=True)
        assert wd.count("detail", "initech") == 1           # refused in the base pass, nothing in the full-time pass
        assert wd.count("detail", "umbrella") == 2
        (junior,) = [r for r in rows if r["company"] == "initech" and "Junior" in r["title"]]
        assert junior["_stub"] is True and "/External/job/" in junior["url"]

    def test_an_employer_the_list_stage_left_alone_gets_no_single_ad_request(self, monkeypatch):
        # the first search answered; the next was refused, waited for once, and refused again
        wd = _Workday(monkeypatch, postings={HOST["initech"]: {"working student": [_posting("initech", 1),
                                                                                    _posting("initech", 2)]}},
                      lists={HOST["initech"]: [200, 429, 429]})
        rows = _read(monkeypatch, INITECH)
        assert wd.count("detail", "initech") == 0
        assert len(rows) == 2 and all(r["_stub"] for r in rows) and all("/External/job/" in r["url"] for r in rows)
        assert wd.sleeps.count(30.0) == 1                    # the list stage's own single wait, nothing more

    def test_a_first_list_refusal_that_was_waited_out_does_not_stop_the_single_ads(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", 1), _posting("acme", 2)]},
                      lists={HOST["acme"]: [429, 200]})
        rows = _read(monkeypatch, ACME)
        assert wd.count("detail", "acme") == 2 and not any(r.get("_stub") for r in rows)

    def test_with_the_switch_off_every_single_ad_is_asked_as_before(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_REFUSALS_LEFT_ALONE", "off")
        wd = _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", i) for i in range(1, 6)]},
                      details={HOST["acme"]: [429]})
        _read(monkeypatch, ACME)
        assert wd.count("detail", "acme") == 5


# -- 3. a 451 at the list stage -----------------------------------------------------------------------
class TestA451AtTheListStage:
    def test_a_451_leaves_the_employer_alone_at_once_without_a_wait(self, monkeypatch):
        wd = _Workday(monkeypatch, lists={HOST["initech"]: [451] * 10})
        assert _read(monkeypatch, INITECH) == []
        assert wd.count("list", "initech") == 1 and wd.sleeps == []
        assert scrapers._WD_ANSWERS == {("list", 451): 1}

    def test_the_robots_guard_answer_for_an_unreachable_robots_txt_is_asked_once(self, monkeypatch):
        import robots
        monkeypatch.setenv("JOBHUNTER_ROBOTS", "1")
        monkeypatch.setattr(robots, "_fetch_robots", lambda url: _Resp(503))
        monkeypatch.setattr(scrapers.time, "sleep", lambda s: None)
        robots.reset()
        try:
            assert _read(monkeypatch, INITECH) == []
            assert scrapers._WD_ANSWERS == {("list", 451): 1}     # one stand-in answer, not one per search
            assert robots.SKIPPED[HOST["initech"]] == 1
        finally:
            robots.reset()

    def test_with_the_switch_off_a_451_ends_only_that_search(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_REFUSALS_LEFT_ALONE", "off")
        wd = _Workday(monkeypatch, lists={HOST["initech"]: [451] * 10})
        _read(monkeypatch, INITECH)
        assert wd.count("list", "initech") == len(scrapers._WD_STUDENT_SEARCHES) + 1


# -- 4. the later text fetch --------------------------------------------------------------------------
class TestTheLaterTextFetch:
    def test_no_second_ask_right_after_a_429(self, monkeypatch):
        # 2026-12-09, follow-up: the rule of 9 December, which JOBHUNTER_TEXT_FETCH_WAIT=off keeps; the
        # text fetch now waits a refusing host out (tests/test_fixes_1209_text_fetch.py).
        monkeypatch.setenv("JOBHUNTER_TEXT_FETCH_WAIT", "off")
        wd = _Workday(monkeypatch, pages={"jobs.example.org": [429]})
        assert main._fill_missing_bodies([_row("a", "https://jobs.example.org/a")]) == ["a"]
        assert wd.count("page", "jobs.example.org") == 1 and 2.0 not in wd.sleeps

    def test_a_host_that_refused_is_asked_nothing_more_in_this_run(self, monkeypatch):
        # 2026-12-09, follow-up: the rule of 9 December, which JOBHUNTER_TEXT_FETCH_WAIT=off keeps; the
        # text fetch now waits a refusing host out (tests/test_fixes_1209_text_fetch.py).
        monkeypatch.setenv("JOBHUNTER_TEXT_FETCH_WAIT", "off")
        wd = _Workday(monkeypatch, pages={"jobs.example.org": [429]})
        rows = [_row(f"x{i}", f"https://jobs.example.org/{i}") for i in range(3)]
        rows.append(_row("y", "https://careers.example.net/1"))
        assert main._fill_missing_bodies(rows) == ["x0", "x1", "x2"]       # they stay for the retry
        assert wd.count("page", "jobs.example.org") == 1 and wd.count("page", "careers.example.net") == 1
        assert rows[3]["description"].startswith("You will build") and "_stub" not in rows[3]
        assert all(r.get("_body_unresolved") for r in rows[:3])
        assert "refused earlier in this run 2" in scrapers.body_fetch_report()

    @pytest.mark.parametrize("status", [451, 503])
    def test_a_451_or_a_503_is_a_refusal_too(self, monkeypatch, status):
        # 2026-12-09, follow-up: the rule of 9 December, which JOBHUNTER_TEXT_FETCH_WAIT=off keeps; the
        # text fetch now waits a refusing host out (tests/test_fixes_1209_text_fetch.py).
        monkeypatch.setenv("JOBHUNTER_TEXT_FETCH_WAIT", "off")
        wd = _Workday(monkeypatch, pages={"jobs.example.org": [status]})
        main._fill_missing_bodies([_row(f"x{i}", f"https://jobs.example.org/{i}") for i in range(2)])
        assert wd.count("page", "jobs.example.org") == 1

    def test_a_500_still_gets_its_one_paced_second_ask(self, monkeypatch):
        wd = _Workday(monkeypatch, pages={"jobs.example.org": [500, 200]})
        assert main._fill_missing_bodies([_row("a", "https://jobs.example.org/a")]) == []
        assert wd.count("page", "jobs.example.org") == 2 and 2.0 in wd.sleeps

    def test_a_workday_employer_that_refused_the_reader_is_not_asked(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", i) for i in range(1, 4)]},
                      details={HOST["acme"]: [429]})
        rows = _read(monkeypatch, ACME)
        assert main._fill_missing_bodies(rows) == [r["id"] for r in rows]
        assert wd.count("page", "acme") == 0

    def test_a_workday_ad_gets_its_text_from_its_page_through_the_link(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", 1)]}, details={HOST["acme"]: [500]})
        rows = _read(monkeypatch, ACME)
        assert rows[0]["_stub"] is True
        assert main._fill_missing_bodies(rows) == []
        assert rows[0]["description"].startswith("You will build") and wd.count("page", "acme") == 1

    @pytest.mark.parametrize("status", [429, 999])
    def test_linkedin_pages_there_are_not_asked_again_after_a_refusal(self, monkeypatch, status):
        # 2026-12-09, follow-up: the rule of 9 December, which JOBHUNTER_TEXT_FETCH_WAIT=off keeps; the
        # text fetch now waits a refusing host out (tests/test_fixes_1209_text_fetch.py).
        monkeypatch.setenv("JOBHUNTER_TEXT_FETCH_WAIT", "off")
        wd = _Workday(monkeypatch, pages={"www.linkedin.com": [status]})
        rows = [_row(f"li{i}", f"https://www.linkedin.com/jobs/view/{i}", source="linkedin") for i in range(3)]
        assert main._fill_missing_bodies(rows) == ["li0", "li1", "li2"]
        assert wd.count("page", "www.linkedin.com") == 1
        assert 1.0 not in wd.sleeps and 2.0 not in wd.sleeps

    def test_the_linkedin_lane_keeps_its_own_handling(self, monkeypatch):
        wd = _Workday(monkeypatch, pages={"www.linkedin.com": [429]})
        status = []
        assert scrapers._fetch_full_description("https://www.linkedin.com/jobs/view/1", once=status) == ""
        assert status == [429] and wd.count("page") == 1 and wd.sleeps == []
        assert scrapers.refused_hosts() == set()            # the lane waits a refusal out itself

    def test_other_callers_keep_their_paced_second_ask(self, monkeypatch):
        # 2026-12-09, follow-up: kept with JOBHUNTER_REFUSED_PAGE_LATER=off; by default no caller asks a
        # refused page again two seconds later (tests/test_fixes_1209_text_fetch.py).
        monkeypatch.setenv("JOBHUNTER_REFUSED_PAGE_LATER", "off")
        wd = _Workday(monkeypatch, pages={"jobs.example.org": [429, 200]})
        assert scrapers._fetch_full_description("https://jobs.example.org/a").startswith("You will build")
        assert wd.count("page") == 2 and scrapers.refused_hosts() == set()

    def test_with_the_switch_off_the_old_second_ask_comes_back(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_REFUSALS_LEFT_ALONE", "off")
        wd = _Workday(monkeypatch, pages={"jobs.example.org": [429, 429, 429, 429]})
        main._fill_missing_bodies([_row(f"x{i}", f"https://jobs.example.org/{i}") for i in range(2)])
        assert wd.count("page", "jobs.example.org") == 4 and wd.sleeps.count(2.0) == 2

    def test_a_run_begins_with_no_refusals(self, monkeypatch):
        _Workday(monkeypatch, pages={"jobs.example.org": [429]})
        main._fill_missing_bodies([_row("a", "https://jobs.example.org/a")])
        assert scrapers.refused_hosts() == {"jobs.example.org"}
        source = inspect.getsource(scrapers.scrape_all)
        assert source.index("_TEXT_REFUSED.clear()") < source.index("scrapers_in_order = [")
        assert source.index("_wd_run_reset()") < source.index("scrapers_in_order = [")
        _new_run()
        assert scrapers.refused_hosts() == set()


# -- 5. retry counts ----------------------------------------------------------------------------------
class TestRetryCounts:
    def test_workday_left_out_by_the_cadence_keeps_every_count_and_three_asks_still_end_it(self, monkeypatch, tmp_path):
        _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", 1)]},
                 lists={HOST["acme"]: [200, 429, 429, 200, 200]},
                 details={HOST["acme"]: [404, 404, 404]}, pages={HOST["acme"]: [404, 404, 404]})
        rows, seen = _run(monkeypatch, tmp_path, [ACME])
        (ad,) = [r["id"] for r in rows]
        assert _counts(tmp_path) == {ad: 1} and ad not in seen
        for _ in range(4):                                       # four runs leave Workday out
            _run(monkeypatch, tmp_path, leave_out=True)
            assert _counts(tmp_path) == {ad: 1}
        rows, seen = _run(monkeypatch, tmp_path, [ACME])         # its employer refused the list
        assert rows == [] and _counts(tmp_path) == {ad: 1}
        _run(monkeypatch, tmp_path, [ACME])
        assert _counts(tmp_path) == {ad: 2}
        rows, seen = _run(monkeypatch, tmp_path, [ACME])
        assert _counts(tmp_path) == {} and ad in seen            # the third failed ask ends it

    def test_an_error_on_the_list_keeps_the_count_too(self, monkeypatch, tmp_path):
        _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", 1)]}, lists={HOST["acme"]: [200, 500]},
                 details={HOST["acme"]: [404]}, pages={HOST["acme"]: [404]})
        rows, _seen = _run(monkeypatch, tmp_path, [ACME])
        (ad,) = [r["id"] for r in rows]
        rows, _seen = _run(monkeypatch, tmp_path, [ACME])
        assert rows == [] and _counts(tmp_path) == {ad: 1}

    def test_an_ad_gone_from_a_list_that_answered_lets_its_entry_go(self, monkeypatch, tmp_path):
        wd = _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", 1)]},
                      details={HOST["acme"]: [404]}, pages={HOST["acme"]: [404]})
        _run(monkeypatch, tmp_path, [ACME])
        assert len(_counts(tmp_path)) == 1
        wd.postings[HOST["acme"]] = []
        _run(monkeypatch, tmp_path, [ACME])
        assert _counts(tmp_path) == {}

    def test_an_ad_whose_site_refused_keeps_its_count_while_it_is_not_asked(self, monkeypatch, tmp_path):
        _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", 1), _posting("acme", 2)]},
                 details={HOST["acme"]: [429] * 10})
        for _ in range(4):
            rows, seen = _run(monkeypatch, tmp_path, [ACME])
        assert _counts(tmp_path) == {r["id"]: 0 for r in rows}   # never given up unasked
        assert not {r["id"] for r in rows} & seen

    def test_the_origin_of_each_entry_is_kept_beside_the_counts(self, monkeypatch, tmp_path):
        _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", 1)]},
                 details={HOST["acme"]: [404]}, pages={HOST["acme"]: [404]})
        rows, _seen = _run(monkeypatch, tmp_path, [ACME])
        origin = json.loads((tmp_path / "body_retry_from.json").read_text(encoding="utf-8"))
        assert origin == {rows[0]["id"]: {"source": "Workday-CXS", "host": HOST["acme"],
                                          "since": date.today().isoformat()}}

    def test_an_entry_of_a_source_read_in_this_run_and_not_met_drops_as_before(self, monkeypatch, tmp_path):
        _seed(tmp_path, {"p": 1}, {"p": {"source": "Personio", "host": "jobs.example.org",
                                          "since": date.today().isoformat()}})
        _persist(monkeypatch, tmp_path, {"sources_skipped": LEFT_OUT})
        assert _counts(tmp_path) == {}

    @pytest.mark.parametrize("days,kept", [(13, True), (15, False)])
    def test_an_entry_is_kept_this_way_for_two_weeks(self, monkeypatch, tmp_path, days, kept):
        since = (date.today() - timedelta(days=days)).isoformat()
        _seed(tmp_path, {"w": 1}, {"w": {"source": "Workday-CXS", "host": HOST["acme"], "since": since}})
        _persist(monkeypatch, tmp_path, {"sources_skipped": LEFT_OUT})
        assert _counts(tmp_path) == ({"w": 1} if kept else {})

    def test_an_old_entry_without_its_origin_counts_as_before(self, monkeypatch, tmp_path):
        (tmp_path / "body_retry.json").write_text(json.dumps({"w": 1}), encoding="utf-8")
        _persist(monkeypatch, tmp_path, {"sources_skipped": LEFT_OUT})
        assert _counts(tmp_path) == {}

    def test_with_the_switch_off_the_count_goes_as_before(self, monkeypatch, tmp_path):
        monkeypatch.setenv("JOBHUNTER_BODY_RETRY_KEEP_COUNT", "off")
        _seed(tmp_path, {"w": 1}, {"w": {"source": "Workday-CXS", "host": HOST["acme"],
                                          "since": date.today().isoformat()}})
        _persist(monkeypatch, tmp_path, {"sources_skipped": LEFT_OUT})
        assert _counts(tmp_path) == {}

    def test_nothing_to_record_creates_no_file(self, monkeypatch, tmp_path):
        _persist(monkeypatch, tmp_path, {"sources_skipped": LEFT_OUT})
        assert not (tmp_path / "body_retry.json").exists()
        assert not (tmp_path / "body_retry_from.json").exists()
