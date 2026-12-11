"""The liveness check and the application kit through the robots guard (11 December 2026).

From the check of the runs of 10 and 11 December: the liveness check sent requests.get for every
emailed job on a known career API, six at a time, with its own user agent; its Workday addresses are
not on the guard's exempt list, and by the code it asked Workday employers that had refused the text
fetch four times in the same run. The application kit asked the Greenhouse question API the same way.

1. A probe goes through the robots guard: an address robots.txt disallows is not asked and counts as
   open. The documented APIs (Greenhouse, Lever, SmartRecruiters, Arbeitsagentur) stay exempt.
2. A host that refused in this run (the text fetch or the Workday reader) is not asked; its jobs stay.
3. One probe per host at a time; a host that refuses a probe is asked nothing more in that check.
4. The application kit asks through the guard, and leaves the API alone when it refused in this run,
   in the liveness check just before, or earlier in the same kit.
5. Both send the scrapers' user agent.
6. JOBHUNTER_GUARD_ALL_REQUESTS=off (or 0) asks with requests.get as before.

No test makes a connection: every answer comes from a script.
"""
import socket
import sys
import threading
import types
from collections import Counter
from urllib.parse import urlsplit

import pytest

import application_kit
import liveness
import main
import robots
import scrapers

OLD_AGENT = liveness.HEADERS["User-Agent"]
UID = "0a1b2c3d-1111-2222-3333-444455556666"
GH = "https://boards.greenhouse.io/acme/jobs/{}"
LEVER = "https://jobs.lever.co/acme/" + UID[:-1] + "{}"
SR = "https://jobs.smartrecruiters.com/AcmeGroup/74400015291352{}-working-student-data"
BA = "https://www.arbeitsagentur.de/jobsuche/jobdetail/10001-123456789{}-S"
WD = "https://globex.wd3.myworkdayjobs.com/en-US/GlobexJobs/job/Berlin/Working-Student-Data-Science_R{}"
WD_HOST = "globex.wd3.myworkdayjobs.com"
GH_API = "boards-api.greenhouse.io"
QUESTIONS = {"questions": [{"label": "First Name"}, {"label": "When can you start?"},
                           {"label": "Why do you want to join Beispiel Events GmbH?"}]}


class _Resp:
    def __init__(self, status=200, data=None):
        self.status_code, self._data = status, data
        self.text, self.content, self.headers = "", b"", {}

    def json(self):
        return self._data if self._data is not None else {}


def _job(url, title="Working Student Data Science", **kw):
    d = {"id": kw.pop("id", url), "title": title, "company": "Beispiel Events GmbH", "source": "X",
         "location": "Köln", "url": url, "score": 80, "_track": "DS", "description": "Python and SQL.",
         "_form": "student"}
    d.update(kw)
    return d


class _Answers:
    """requests.get answering from a script: `status(url, n)` gives the status of the n-th request
    to that host (1 for the first). Records (url, headers, params) of every request."""

    def __init__(self, monkeypatch, status=lambda url, n: 200, data=None):
        self.calls, self.lock, self.per_host = [], threading.Lock(), Counter()
        self.status, self.data = status, data

        def get(url, *args, headers=None, params=None, timeout=None, **kw):
            host = urlsplit(url).netloc
            with self.lock:
                self.per_host[host] += 1
                n = self.per_host[host]
                self.calls.append((url, dict(headers or {}), params))
            return _Resp(self.status(url, n), self.data)
        monkeypatch.setattr(scrapers.requests, "get", get)

    @property
    def urls(self):
        return [c[0] for c in self.calls]


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """No connection out, the liveness check on (the conftest switches it off for every other test),
    the switch at its default and a fresh record of refusals for each test."""
    def refuse(*args, **kwargs):
        raise OSError("tests make no connections")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    stray = []
    monkeypatch.setattr(scrapers.requests, "get", lambda *a, **k: stray.append(a) or _Resp(599))
    monkeypatch.setenv("JOBHUNTER_LIVENESS", "1")
    for name in ("JOBHUNTER_GUARD_ALL_REQUESTS", "JOBHUNTER_REFUSALS_LEFT_ALONE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(scrapers, "_TEXT_REFUSED", set())
    monkeypatch.setattr(scrapers, "_WD_REFUSED_RUN", set())
    monkeypatch.setattr(liveness, "LAST_LEFT_ALONE", set())
    monkeypatch.setattr(liveness, "LAST_WARNINGS", [])
    monkeypatch.setattr(application_kit, "_KIT_REFUSED", set())
    yield
    assert stray == [], "a request was sent that no test scripted"


@pytest.fixture
def robots_on(monkeypatch):
    """robots.txt checks on, with fake robots.txt files per host; records the hosts looked up."""
    monkeypatch.setenv("JOBHUNTER_ROBOTS", "1")
    robots.reset()
    files: dict = {}
    looked_up: list = []

    def fake_fetch(url):
        host = url.split("/")[2]
        looked_up.append(host)
        code, text = files.get(host, (404, ""))
        r = _Resp(code)
        r.text, r.content = text, text.encode("utf-8")
        return r
    monkeypatch.setattr(robots, "_fetch_robots", fake_fetch)
    files["_looked_up"] = looked_up
    yield files
    robots.reset()


# -- 1. the robots guard ----------------------------------------------------------------------------
class TestRobotsGuard:
    def test_liveness_goes_through_the_robots_guard(self, monkeypatch, robots_on, capsys):
        robots_on[WD_HOST] = (200, "User-agent: *\nDisallow: /wday/cxs/\n")
        answers = _Answers(monkeypatch)
        assert liveness.check(WD.format(1)) == "unknown"
        kept, closed = liveness.drop_closed([_job(WD.format(1), id="a"), _job(WD.format(2), id="b")])
        assert [j["id"] for j in kept] == ["a", "b"] and closed == []
        assert answers.calls == [], "an address robots.txt disallows must not be asked"
        assert WD_HOST in robots_on["_looked_up"]
        assert f"{WD_HOST} (HTTP 451" in capsys.readouterr().out

    def test_an_allowed_workday_address_is_asked(self, monkeypatch, robots_on):
        robots_on[WD_HOST] = (200, "User-agent: *\nDisallow: /search/\n")
        answers = _Answers(monkeypatch, status=lambda url, n: 404)
        assert liveness.check(WD.format(1)) == "closed"
        assert answers.urls == ["https://globex.wd3.myworkdayjobs.com/wday/cxs/globex/GlobexJobs/job/Berlin/"
                                "Working-Student-Data-Science_R1"]

    def test_documented_apis_stay_exempt(self, monkeypatch, robots_on):
        for host in (GH_API, "api.lever.co", "api.smartrecruiters.com", "rest.arbeitsagentur.de"):
            robots_on[host] = (200, "User-agent: *\nDisallow: /\n")
        answers = _Answers(monkeypatch)
        for url in (GH.format(1), LEVER.format(1), SR.format(1), BA.format(1)):
            assert liveness.check(url) == "open", url
        assert [urlsplit(u).netloc for u in answers.urls] == [GH_API, "api.lever.co", "api.smartrecruiters.com",
                                                              "rest.arbeitsagentur.de"]
        assert robots_on["_looked_up"] == [], "an exempt API's robots.txt is not even read"


# -- 2. hosts that refused in this run --------------------------------------------------------------
class TestRefusedInThisRun:
    @pytest.mark.parametrize("record", ["_WD_REFUSED_RUN", "_TEXT_REFUSED"])
    def test_liveness_leaves_a_host_that_refused_in_this_run_alone(self, monkeypatch, capsys, record):
        getattr(scrapers, record).add(WD_HOST)
        answers = _Answers(monkeypatch, status=lambda url, n: 404)
        jobs = [_job(WD.format(1), id="a"), _job(WD.format(2), id="b"), _job(GH.format(7), id="c")]
        kept, closed = liveness.drop_closed(jobs)
        assert [j["id"] for j in kept] == ["a", "b"] and [j["id"] for j in closed] == ["c"]
        assert answers.urls == [f"https://{GH_API}/v1/boards/acme/jobs/7"], "the refusing host is not asked"
        assert liveness.LAST_LEFT_ALONE == {WD_HOST}
        assert f"{WD_HOST} (refused in this run, 2 not asked)" in capsys.readouterr().out
        assert liveness.check(WD.format(3)) == "unknown" and len(answers.calls) == 1

    def test_the_host_is_compared_without_case(self, monkeypatch):
        scrapers._WD_REFUSED_RUN.add(WD_HOST)
        answers = _Answers(monkeypatch)
        assert liveness.check(WD.format(1).replace("globex.wd3", "Globex.WD3")) == "unknown"
        assert answers.calls == []


# -- 3. one probe per host at a time ----------------------------------------------------------------
class TestOneProbePerHost:
    def test_one_probe_per_host_at_a_time(self, monkeypatch):
        """The first two probes of a host wait for each other: if the code let two of one host fly at
        once, they would meet and both be in flight."""
        lock, busy, peak, asked = threading.Lock(), Counter(), Counter(), Counter()
        meets = {h: threading.Barrier(2, timeout=0.5) for h in (GH_API, "api.lever.co", WD_HOST)}

        def get(url, *args, headers=None, timeout=None, **kw):
            host = urlsplit(url).netloc
            with lock:
                busy[host] += 1
                peak[host] = max(peak[host], busy[host])
                asked[host] += 1
                meet = meets[host] if asked[host] <= 2 else None
            if meet is not None:
                try:
                    meet.wait()
                except threading.BrokenBarrierError:
                    pass
            with lock:
                busy[host] -= 1
            return _Resp(200)
        monkeypatch.setattr(scrapers.requests, "get", get)
        jobs = [_job(f.format(n), id=f"{i}{n}") for i, f in enumerate((GH, LEVER, WD)) for n in range(4)]
        kept, closed = liveness.drop_closed(jobs)
        assert len(kept) == 12 and closed == []
        assert asked == Counter({GH_API: 4, "api.lever.co": 4, WD_HOST: 4})
        assert max(peak.values()) == 1, dict(peak)

    @pytest.mark.parametrize("status", [429, 503, 451, 403])
    def test_a_host_that_refuses_a_probe_is_asked_nothing_more_in_that_check(self, monkeypatch, capsys, status):
        answers = _Answers(monkeypatch, status=lambda url, n: (status if WD_HOST in url and n == 1
                                                              else 404 if url.endswith("/jobs/2") else 200))
        jobs = [_job(WD.format(n), id=f"w{n}") for n in range(3)] + [_job(GH.format(n), id=f"g{n}") for n in (1, 2)]
        kept, closed = liveness.drop_closed(jobs)
        assert [j["id"] for j in kept] == ["w0", "w1", "w2", "g1"] and [j["id"] for j in closed] == ["g2"]
        assert answers.per_host[WD_HOST] == 1 and answers.per_host[GH_API] == 2
        assert liveness.LAST_LEFT_ALONE == {WD_HOST}
        assert f"{WD_HOST} (HTTP {status}, 2 more not asked)" in capsys.readouterr().out

    @pytest.mark.parametrize("status", [500, 403])
    def test_other_answers_end_nothing(self, monkeypatch, status):
        """A 500 is no refusal; a 403 is one only on a Workday host, as for the Workday reader."""
        answers = _Answers(monkeypatch, status=lambda url, n: status if n == 1 else 200)
        kept, closed = liveness.drop_closed([_job(GH.format(n), id=f"g{n}") for n in range(3)])
        assert len(kept) == 3 and closed == [] and answers.per_host[GH_API] == 3
        assert liveness.LAST_LEFT_ALONE == set()


# -- 4. the application kit -------------------------------------------------------------------------
BANK = {"when can you start": "In August 2030.",
        "why do you want to join beispiel events gmbh": "The events and the data work."}
KIT = [{"q": "When can you start?", "a": "In August 2030."},
       {"q": "Why do you want to join Beispiel Events GmbH?", "a": "The events and the data work."}]


def _kit_setup(monkeypatch):
    """Both questions are banked, so nothing is drafted; a drafting attempt would meet a stand-in."""
    monkeypatch.setattr(application_kit, "_load_facts", lambda: "Available from August 2030.")
    monkeypatch.setattr(application_kit, "load_bank", lambda: dict(BANK))
    monkeypatch.setattr(application_kit, "save_bank", lambda bank: None)
    fake = types.ModuleType("anthropic")
    fake.Anthropic = lambda **kw: (_ for _ in ()).throw(AssertionError("nothing is drafted here"))
    monkeypatch.setitem(sys.modules, "anthropic", fake)


class TestApplicationKit:
    def test_application_kit_asks_through_the_guard(self, monkeypatch):
        seen = []

        def guarded(url, *args, **kwargs):
            seen.append((url, kwargs))
            return _Resp(200, QUESTIONS)
        monkeypatch.setattr(scrapers, "_guarded_get", guarded)
        qs = application_kit._greenhouse_questions(GH.format(111))
        assert qs == ["When can you start?", "Why do you want to join Beispiel Events GmbH?"]
        assert seen == [(f"https://{GH_API}/v1/boards/acme/jobs/111",
                         {"params": {"questions": "true"}, "headers": scrapers.HEADERS, "timeout": 12})]

    def test_the_guard_takes_over_if_the_api_left_the_exempt_list(self, monkeypatch, robots_on):
        robots_on[GH_API] = (200, "User-agent: *\nDisallow: /\n")
        monkeypatch.setattr(scrapers, "_ROBOTS_API_PREFIXES",
                            tuple(p for p in scrapers._ROBOTS_API_PREFIXES if GH_API not in p))
        answers = _Answers(monkeypatch, data=QUESTIONS)
        assert application_kit._greenhouse_questions(GH.format(111)) == []
        assert answers.calls == []

    def test_the_api_answers_as_before_while_it_is_exempt(self, monkeypatch, robots_on):
        robots_on[GH_API] = (200, "User-agent: *\nDisallow: /\n")
        answers = _Answers(monkeypatch, data=QUESTIONS)
        assert application_kit._greenhouse_questions(GH.format(111)) == [
            "When can you start?", "Why do you want to join Beispiel Events GmbH?"]
        assert answers.calls[0][2] == {"questions": "true"} and robots_on["_looked_up"] == []

    @pytest.mark.parametrize("where", ["text fetch", "liveness check"])
    def test_the_kit_leaves_the_api_alone_when_it_refused_in_this_run(self, monkeypatch, capsys, where):
        if where == "text fetch":
            scrapers._TEXT_REFUSED.add(GH_API)
        else:
            liveness.LAST_LEFT_ALONE.add(GH_API)
        _kit_setup(monkeypatch)
        answers = _Answers(monkeypatch, data=QUESTIONS)
        jobs = [_job(GH.format(n), id=f"g{n}") for n in range(3)]
        application_kit.enrich_with_kits(jobs)
        assert answers.calls == [] and not any("app_kit" in j for j in jobs)
        out = capsys.readouterr().out
        assert out.count(f"{GH_API} refused in this run") == 1

    def test_after_a_refusal_the_rest_of_the_kit_asks_nothing(self, monkeypatch, capsys):
        _kit_setup(monkeypatch)
        answers = _Answers(monkeypatch, status=lambda url, n: 429 if n == 1 else 200, data=QUESTIONS)
        jobs = [_job(GH.format(n), id=f"g{n}") for n in range(3)]
        application_kit.enrich_with_kits(jobs)
        assert len(answers.calls) == 1 and not any("app_kit" in j for j in jobs)
        assert f"{GH_API} answered 429" in capsys.readouterr().out
        # the record is the kit's own: the next kit (the next run) asks again
        application_kit.enrich_with_kits(jobs)
        assert len(answers.calls) == 4 and all(j["app_kit"] == KIT for j in jobs)

    def test_a_refusal_in_the_liveness_check_reaches_the_kit_in_node_rank(self, monkeypatch):
        _kit_setup(monkeypatch)
        answers = _Answers(monkeypatch, status=lambda url, n: 429, data=QUESTIONS)
        scored = [_job(GH.format(1), title="Working Student Data Science", id="a", score=90),
                  _job(GH.format(2), title="Working Student Data Engineering", id="b", score=85)]
        out = main.node_rank({"scored": scored})
        assert sorted(j["id"] for j in out["top"]) == ["a", "b"] and out["closed_dropped"] == 0
        assert len(answers.calls) == 1, "one probe was refused; neither the check nor the kit asked again"


# -- 5. one user agent ------------------------------------------------------------------------------
def test_both_send_the_scrapers_user_agent(monkeypatch):
    answers = _Answers(monkeypatch, data=QUESTIONS)
    for url in (GH.format(1), WD.format(1), BA.format(1)):
        liveness.check(url)
    application_kit._greenhouse_questions(GH.format(111))
    agents = {c[1]["User-Agent"] for c in answers.calls}
    assert agents == {scrapers.HEADERS["User-Agent"]} and OLD_AGENT not in agents
    gh, wd, ba, kit = (c[1] for c in answers.calls)
    assert gh == scrapers.HEADERS == kit
    assert wd == {**scrapers.HEADERS, "Accept": "application/json"}
    assert ba == {**scrapers.HEADERS, "X-API-Key": "jobboerse-jobsuche"}


# -- 6. the switch ----------------------------------------------------------------------------------
@pytest.mark.parametrize("value", ["off", "OFF", " off ", "0"])
def test_switch_off_uses_requests_get_as_before(monkeypatch, capsys, value):
    monkeypatch.setenv("JOBHUNTER_GUARD_ALL_REQUESTS", value)
    monkeypatch.setattr(scrapers, "_guarded_get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("guard")))
    scrapers._WD_REFUSED_RUN.add(WD_HOST)               # left alone with the switch on, asked with it off
    application_kit._KIT_REFUSED.add(GH_API)
    answers = _Answers(monkeypatch, status=lambda url, n: 429 if WD_HOST in url else 200, data=QUESTIONS)
    assert liveness.check(GH.format(1)) == "open"
    kept, closed = liveness.drop_closed([_job(WD.format(n), id=f"w{n}") for n in range(3)])
    assert len(kept) == 3 and answers.per_host[WD_HOST] == 3, "asked after a refusal, as before"
    assert application_kit._greenhouse_questions(GH.format(111)) == [
        "When can you start?", "Why do you want to join Beispiel Events GmbH?"]
    assert answers.calls[0][1] == liveness.HEADERS and answers.calls[-1][1] == application_kit.HEADERS
    assert liveness.LAST_LEFT_ALONE == set() and "[Liveness] left alone" not in capsys.readouterr().out


@pytest.mark.parametrize("value,on", [(None, True), ("on", True), ("1", True), ("off", False),
                                      ("Off", False), ("0", False)])
def test_both_read_the_switch_alike(monkeypatch, value, on):
    if value is None:
        monkeypatch.delenv("JOBHUNTER_GUARD_ALL_REQUESTS", raising=False)
    else:
        monkeypatch.setenv("JOBHUNTER_GUARD_ALL_REQUESTS", value)
    assert liveness.guard_all_requests() is on and application_kit._guard_all_requests() is on
