"""The later text fetch and the rows without their ad text (follow-up of 9 December 2026).

1. The later text fetch waits a refusing host out instead of leaving it alone after its
   first refusal: after a host's first, second and third refusal (429, 451, 503; LinkedIn
   also 403 and 999) it is asked nothing for 60, 120 and 240 seconds (a longer
   Retry-After counts, up to 240), the refused page goes to the end of its host's queue,
   and other hosts go on meanwhile. The fourth refusal, the waiting budget, the time
   limit or a Retry-After longer than 240 seconds or the time left leaves the host alone
   for the run; a Workday employer that refused the reader is not asked. LinkedIn pages
   go one at a time at the lane's pace.
2. No page is asked more often than the fetch of before asked it, and a refused page is
   never asked again at once.
3. Every other caller of the page fetch asks a refused page no second time at once.
4. A row without its ad text that passed every check before the English filter is kept
   whole (body_retry_jobs.json): the next runs ask its page again, it is judged once it
   has its text, and when its attempts end it is listed by hand with its link and a note.
   A row is never scored without its text, never kept twice, and a kept row is no row
   its source delivered.
5. The files of rows without text are read and written through storage, like
   body_retry.json and score_retry_jobs.json.

No test asks the model or a job site: storage is held in memory, the model is a fake,
every page answers from a script through the guarded calls, connections are refused,
and time passes only by the fake clock.
"""
import copy
import json
import os
import random
import re
import socket
import threading
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest

import application_kit
import config
import graph
import liveness
import main
import metrics
import notifier
import scorer
import scrapers
import source_cadence
import storage
import sweep

UTC = timezone.utc
H45 = "claude-haiku-4-5-20251001"
LI = "www.linkedin.com"
BOARD = "jobs.example.org"
OTHER = "careers.example.net"
WD_HOST = "acme.wd5.myworkdayjobs.com"
BONN = "Bonn, North Rhine-Westphalia, Germany"
AD = ("You will build data pipelines and machine learning models with Python and SQL in an "
      "international team. We offer flexible hours, mentoring and the chance to work on real "
      "products with experienced colleagues who support you from the first day on. ")
PAGE = ('<html><head><script type="application/ld+json">'
        + json.dumps({"@context": "https://schema.org", "@type": "JobPosting",
                      "title": "Working Student Data Science", "description": "<p>" + AD * 2 + "</p>"})
        + "</script></head><body></body></html>")
NOTE = "Its ad text could not be fetched, so it has no score."
SWITCHES = ("JOBHUNTER_TEXT_FETCH_WAIT", "JOBHUNTER_TEXT_WAIT_SECONDS", "JOBHUNTER_TEXT_FETCH_SECONDS",
            "JOBHUNTER_REFUSED_PAGE_LATER", "JOBHUNTER_BODY_RETRY_ROWS", "JOBHUNTER_REFUSALS_LEFT_ALONE",
            "JOBHUNTER_BODY_RETRY_KEEP_COUNT", "JOBHUNTER_WORKDAY_LINK_SITE", "JOBHUNTER_SCORE_RETRY_ROWS",
            "JOBHUNTER_SCORE_RETRY_TEXT", "JOBHUNTER_SCORE_RETRY_EXEMPT", "JOBHUNTER_SAME_JOB",
            "JOBHUNTER_OTHER_SITE", "JOBHUNTER_GERMAN_ADS", "JOBHUNTER_SLOW_SOURCE_HOURS", "DISABLE_BATCH_API",
            "JOBHUNTER_ROWS_WAIT_FOR_TEXT")


def _ago(**delta):
    return (datetime.now(UTC) - timedelta(**delta)).isoformat(timespec="seconds")


def _row(i, url, source="linkedin", title=None, company=None, description=""):
    """A row as a source gives it without the ad's text."""
    return {"id": i, "title": title or f"Working Student Data Science {i} (m/f/d)",
            "company": company or f"Example Data {i} GmbH", "location": BONN, "url": url, "source": source,
            "description": description, "posted_at": _ago(hours=3), "score": 0, "reason": ""}


def _li(n):
    return f"https://{LI}/jobs/view/{n}"


def _board(n, host=BOARD):
    return f"https://{host}/job/{n}"


def _new_run():
    """What scrape_all does when a run begins."""
    scrapers._wd_run_reset()
    with scrapers._BODY_LOCK:
        scrapers._TEXT_REFUSED.clear()
        scrapers._BODY_OUTCOMES.clear()
    getattr(scrapers, "TEXT_FETCH_REPORT", {}).clear()


class _Resp:
    def __init__(self, status=200, text="", headers=None, data=None):
        self.status_code, self.text, self.headers, self._data = status, text, headers or {}, data
        self.content = text.encode("utf-8")

    def json(self):
        return self._data if self._data is not None else {}


class Clock:
    """The text fetch's clock in a test: time passes only by sleeping."""

    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += max(0.0, float(seconds))


class Sites:
    """Every page answers from a script per link: status codes taken in turn, then 200
    with the ad. "empty" is a 200 without any text. A refused answer carries the
    Retry-After set for its link, if any."""

    def __init__(self, monkeypatch, scripts=None, retry_after=None):
        self.scripts = {u: list(s) for u, s in (scripts or {}).items()}
        self.retry_after = dict(retry_after or {})
        self.clock = Clock()
        self.asked = []                                  # (time, link, status)
        monkeypatch.setattr(scrapers, "_guarded_get", self.get)
        monkeypatch.setattr(scrapers, "_guarded_post", self.post)
        monkeypatch.setattr(scrapers, "_TextClock", lambda: self.clock, raising=False)
        monkeypatch.setattr(scrapers.time, "sleep", self.clock.sleep)

    def get(self, url, **kw):
        script = self.scripts.get(url)
        status = script.pop(0) if script else 200
        self.asked.append((self.clock.t, url, status))
        if status == "empty":
            return _Resp(200, "")
        if status != 200:
            after = self.retry_after.get(url)
            return _Resp(status, "", {"Retry-After": after} if after is not None else None)
        if "api.smartrecruiters.com" in url:
            return _Resp(200, data={"jobAd": {"sections": {"jobDescription": {"text": "<p>" + AD * 2 + "</p>"}}}})
        return _Resp(200, PAGE)

    def post(self, url, **kw):
        raise AssertionError("no list is asked in these tests")

    def count(self, url):
        return sum(1 for _t, u, _s in self.asked if u == url)

    def links(self):
        return [u for _t, u, _s in self.asked]

    def times(self, host=None):
        return [t for t, u, _s in self.asked if host is None or urlsplit(u).netloc == host]


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """No connection out, one worker, the lane's pace 3 s, every switch at its default."""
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
    monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", {"pace_end": 3.0})
    monkeypatch.setattr(scrapers, "_LI_PACE", 3.0)
    for name in SWITCHES:
        monkeypatch.delenv(name, raising=False)
    _new_run()
    yield
    _new_run()
    assert direct == [], "a request went past the guarded calls"


# -- 1. a refusing host is waited out ------------------------------------------------------------------
class TestARefusingHostIsWaitedOut:
    def test_a_linkedin_page_refused_is_asked_again_after_the_wait_and_gets_its_text(self, monkeypatch):
        sites = Sites(monkeypatch, {_li(1): [429]})
        rows = [_row("li1", _li(1)), _row("li2", _li(2))]
        assert main._fill_missing_bodies(rows) == []                     # both have their text
        assert sites.links() == [_li(1), _li(2), _li(1)]                  # the refused page went to the end
        refused, nxt, again = sites.times()
        assert refused == 3.0                                             # one pace before the first page
        assert nxt == refused + 60 and again == nxt + 4.5                 # 60 s, then at its pace, half slower
        assert all(r["description"].startswith("You will build") and not r["_text_unasked"] for r in rows)

    def test_other_hosts_go_on_while_a_host_waits(self, monkeypatch):
        sites = Sites(monkeypatch, {_board(0): [429]})
        rows = ([_row(f"b{i}", _board(i), "Personio") for i in range(3)]
                + [_row(f"o{i}", _board(i, OTHER), "Personio") for i in range(3)])
        assert main._fill_missing_bodies(rows) == []
        refused = sites.times(BOARD)[0]
        assert all(t < refused + 60 for t in sites.times(OTHER))         # the other host was not held up
        assert all(t >= refused + 60 for t in sites.times(BOARD)[1:])    # the refusing host was asked nothing
        assert sites.clock.sleeps == [60.0]                               # one real pause, for that host only

    def test_the_pauses_grow_and_the_fourth_refusal_leaves_the_host_alone(self, monkeypatch, capsys):
        sites = Sites(monkeypatch, {_board(i): [429, 429] for i in range(6)})
        rows = [_row(f"b{i}", _board(i), "Personio") for i in range(6)]
        assert main._fill_missing_bodies(rows) == [r["id"] for r in rows]   # every row stays for the retry
        assert sites.times() == [0.0, 60.0, 180.0, 420.0]                 # 60, 120 and 240 s between refusals
        assert sites.links() == [_board(0), _board(1), _board(2), _board(3)]
        assert all(r["_text_unasked"] for r in rows)                      # no page got an answer but a refusal
        assert scrapers.TEXT_FETCH_REPORT["left_alone"] == {BOARD: "it refused 4 times"}
        assert scrapers.TEXT_FETCH_REPORT["waits"] == 3 and scrapers.TEXT_FETCH_REPORT["waited_s"] == 420
        assert BOARD in scrapers.refused_hosts()
        assert f"{BOARD}: nothing more asked of it in this run (it refused 4 times)" in capsys.readouterr().out

    # 2026-12-10: "1000" no longer gives a pause of 240 s; a host that asks for longer than 240 s is left
    # alone for the run (the test below). The cap itself is now pinned with "240".
    @pytest.mark.parametrize("asked,pause", [("90", 90.0), ("240", 240.0), ("30", 60.0), ("soon", 60.0)])
    def test_a_longer_retry_after_counts_up_to_240_seconds(self, monkeypatch, asked, pause):
        sites = Sites(monkeypatch, {_board(0): [503]}, retry_after={_board(0): asked})
        main._fill_missing_bodies([_row("b0", _board(0), "Personio"), _row("b1", _board(1), "Personio")])
        assert sites.times() == [0.0, pause, pause]

    @pytest.mark.parametrize("asked", ["241", "1000", "3600"])
    def test_a_retry_after_longer_than_240_seconds_leaves_the_host_alone_for_the_run(self, monkeypatch, asked):
        sites = Sites(monkeypatch, {_board(0): [503]}, retry_after={_board(0): asked})
        rows = [_row("b0", _board(0), "Personio"), _row("b1", _board(1), "Personio"),
                _row("o0", _board(0, OTHER), "Personio")]
        assert main._fill_missing_bodies(rows) == ["b0", "b1"]
        assert sites.links() == [_board(0), _board(0, OTHER)]             # never asked again in this run
        assert sites.clock.sleeps == []                                   # nothing waited for
        assert rows[0]["_text_unasked"] and rows[1]["_text_unasked"]      # their counts are kept
        assert scrapers.TEXT_FETCH_REPORT["left_alone"] == {
            BOARD: f"it asked to be left alone for {float(asked):.0f}s, longer than this run waits"}
        assert BOARD in scrapers.refused_hosts()

    def test_a_retry_after_longer_than_the_time_left_leaves_the_host_alone(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_TEXT_FETCH_SECONDS", "100")
        sites = Sites(monkeypatch, {_board(0): [429]}, retry_after={_board(0): "150"})
        rows = [_row("b0", _board(0), "Personio"), _row("b1", _board(1), "Personio")]
        assert main._fill_missing_bodies(rows) == ["b0", "b1"]
        assert sites.links() == [_board(0)] and sites.clock.sleeps == []
        assert "longer than this run waits" in scrapers.TEXT_FETCH_REPORT["left_alone"][BOARD]

    def test_a_retry_after_given_as_a_date_counts_too(self, monkeypatch):
        when = format_datetime(datetime.now(UTC) + timedelta(seconds=150), usegmt=True)
        sites = Sites(monkeypatch, {_board(0): [429]}, retry_after={_board(0): when})
        main._fill_missing_bodies([_row("b0", _board(0), "Personio"), _row("b1", _board(1), "Personio")])
        assert 140.0 <= sites.times()[1] <= 150.0

    @pytest.mark.parametrize("host,status", [(BOARD, 451), (BOARD, 503), (LI, 403), (LI, 999)])
    def test_these_answers_are_refusals(self, monkeypatch, host, status):
        first, second = (_li(1), _li(2)) if host == LI else (_board(1), _board(2))
        sites = Sites(monkeypatch, {first: [status]})
        main._fill_missing_bodies([_row("r1", first), _row("r2", second)])
        # A 451 elsewhere was never asked again by the fetch of before: it waits for the next run.
        assert sites.links() == ([first, second] if status == 451 else [first, second, first])
        assert sites.times()[1] - sites.times()[0] >= 60

    def test_a_403_from_another_site_is_no_refusal(self, monkeypatch):
        sites = Sites(monkeypatch, {_board(1): [403]})
        rows = [_row("r1", _board(1), "Personio"), _row("r2", _board(2), "Personio")]
        assert main._fill_missing_bodies(rows) == ["r1"]
        assert sites.links() == [_board(1), _board(2)] and sites.times() == [0.0, 0.0]
        assert rows[0]["_text_unasked"] is False                         # answered: a failed ask that counts

    def test_a_500_keeps_its_one_paced_second_ask(self, monkeypatch):
        sites = Sites(monkeypatch, {_board(1): [500, 200]})
        assert main._fill_missing_bodies([_row("r1", _board(1), "Personio")]) == []
        assert sites.count(_board(1)) == 2 and sites.clock.sleeps == [2.0]

    def test_a_linkedin_page_that_answered_500_is_asked_again_at_the_pace(self, monkeypatch):
        sites = Sites(monkeypatch, {_li(1): [500, 200]})
        assert main._fill_missing_bodies([_row("li1", _li(1))]) == []
        assert sites.times() == [3.0, 6.0] and 2.0 not in sites.clock.sleeps

    def test_a_500s_second_ask_is_not_made_once_its_host_has_refused(self, monkeypatch):
        sites = Sites(monkeypatch, {_board(1): [500, 200]})
        text, info = scrapers._text_ask(_board(1), 2, quiet=lambda: False)   # another page of the host refused meanwhile
        assert text == "" and info["statuses"] == [500] and sites.count(_board(1)) == 1
        text, info = scrapers._text_ask(_board(1), 2, quiet=lambda: True)
        assert text.startswith("You will build") and sites.count(_board(1)) == 2

    def test_the_employers_page_waits_when_the_board_was_not_asked_as_often_as_before(self, monkeypatch):
        # Its board is left alone after the page's first refusal; the fetch of before would have
        # asked the page again two seconds later before going to the employer's own page.
        sites = Sites(monkeypatch, {_board(i): [429, 429] for i in range(4)})
        rows = [_row(f"b{i}", _board(i), "Personio") for i in range(3)]
        row = dict(_row("d", _board(3), "indeed"), apply_url=_board(9, OTHER))
        assert main._fill_missing_bodies(rows + [row]) == ["b0", "b1", "b2", "d"]
        assert sites.links() == [_board(0), _board(1), _board(2), _board(3)]   # not the employer's page
        assert row["_text_unasked"] is True                                    # kept: the next run asks again

    def test_a_second_ask_sends_one_request(self, monkeypatch):
        sites = Sites(monkeypatch, {XING: [429, "empty", 200]})
        assert main._fill_missing_bodies([_row("x1", XING)]) == ["x1"]
        assert sites.links() == [XING, XING]                                   # not the page read as well

    def test_the_waiting_budget_used_up_leaves_the_host_alone(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_TEXT_WAIT_SECONDS", "150")
        sites = Sites(monkeypatch, {_board(i): [429, 429] for i in range(4)})
        rows = [_row(f"b{i}", _board(i), "Personio") for i in range(4)]
        assert main._fill_missing_bodies(rows) == [r["id"] for r in rows]
        assert sites.times() == [0.0, 60.0]                               # a pause of 120 s more would pass 150
        assert scrapers.TEXT_FETCH_REPORT["left_alone"] == {BOARD: "the waiting budget of the text fetch was used up"}

    def test_the_time_limit_leaves_the_other_pages_for_the_next_run(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_TEXT_FETCH_SECONDS", "40")
        monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", {"pace_end": 12.0})
        sites = Sites(monkeypatch)
        rows = [_row(f"li{i}", _li(i)) for i in range(6)]
        assert main._fill_missing_bodies(rows) == ["li3", "li4", "li5"]
        assert sites.times() == [12.0, 24.0, 36.0]
        assert [r["_text_unasked"] for r in rows] == [False] * 3 + [True] * 3
        assert scrapers.TEXT_FETCH_REPORT["time_left"] == 3

    def test_a_workday_employer_that_refused_the_reader_is_not_asked(self, monkeypatch):
        sites = Sites(monkeypatch)
        scrapers._wd_refuse(WD_HOST)
        wd = _row("w1", f"https://{WD_HOST}/AcmeCareers/job/Bonn/Data_R1", "Workday-CXS")
        assert main._fill_missing_bodies([wd, _row("b1", _board(1), "Personio")]) == ["w1"]
        assert sites.links() == [_board(1)] and wd["_text_unasked"] is True
        assert scrapers.TEXT_FETCH_REPORT["left_alone"] == {WD_HOST: "it refused the Workday reader in this run"}

    def test_the_employers_own_page_is_asked_when_the_board_gives_nothing(self, monkeypatch):
        sites = Sites(monkeypatch, {_board(1): [404]})
        row = dict(_row("b1", _board(1), "indeed"), apply_url=_board(1, OTHER))
        assert main._fill_missing_bodies([row]) == []
        assert sites.links() == [_board(1), _board(1, OTHER)]

    def test_with_the_switch_off_a_host_is_left_alone_after_its_first_refusal(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_TEXT_FETCH_WAIT", "off")
        sites = Sites(monkeypatch, {_board(0): [429]})
        rows = [_row(f"b{i}", _board(i), "Personio") for i in range(3)]
        assert main._fill_missing_bodies(rows) == ["b0", "b1", "b2"]
        assert sites.links() == [_board(0)] and sites.clock.sleeps == []


# -- LinkedIn pages at the lane's pace ------------------------------------------------------------------
class TestLinkedInPagesAtTheLanesPace:
    def test_one_at_a_time_at_the_pace_the_lane_ended_with(self, monkeypatch):
        monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", {"pace_end": 7.5})
        sites = Sites(monkeypatch)
        main._fill_missing_bodies([_row(f"li{i}", _li(i)) for i in range(4)])
        assert sites.times() == [7.5, 15.0, 22.5, 30.0]

    @pytest.mark.parametrize("report,pace", [({}, 12.0), ({"pace_end": 1.0}, 3.0), ({"pace_end": 30.0}, 12.0)])
    def test_the_slowest_pace_without_a_word_from_the_lane_and_never_under_its_own(self, monkeypatch, report, pace):
        monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", report)
        sites = Sites(monkeypatch)
        main._fill_missing_bodies([_row(f"li{i}", _li(i)) for i in range(2)])
        assert sites.times() == [pace, 2 * pace]

    def test_slower_after_a_refusal_as_in_the_lane(self, monkeypatch):
        sites = Sites(monkeypatch, {_li(0): [429]})
        main._fill_missing_bodies([_row(f"li{i}", _li(i)) for i in range(3)])
        t = sites.times()
        assert t[0] == 3.0 and t[1] == 63.0 and t[2] == 63.0 + 4.5       # the pace grew by half after the refusal

    def test_with_six_workers_still_one_linkedin_page_at_a_time_while_other_hosts_go_on(self, monkeypatch):
        monkeypatch.setattr(scrapers, "SCRAPE_WORKERS", 6)
        monkeypatch.setattr(scrapers, "_LINKEDIN_SLOW_LANE_WORKERS", 2)      # as in production
        clock = Clock()
        monkeypatch.setattr(scrapers, "_TextClock", lambda: clock, raising=False)
        monkeypatch.setattr(scrapers.time, "sleep", clock.sleep)
        lock, now, peak = threading.Lock(), Counter(), Counter()
        # The first two pages of the other host wait for each other, so that two are in flight
        # at once also on a slow machine (a page held for 20 ms did not make that certain).
        both, entered = threading.Barrier(2, timeout=5), Counter()

        def fetch(url):
            host = urlsplit(url).netloc
            with lock:
                now[host] += 1
                peak[host] = max(peak[host], now[host])
                entered[host] += 1
                meet = host == OTHER and entered[host] <= 2
            if meet:
                try:
                    both.wait()
                except threading.BrokenBarrierError:
                    pass
            threading.Event().wait(0.02)
            with lock:
                now[host] -= 1
            return AD * 2
        monkeypatch.setattr(scrapers, "_fetch_full_description", fetch)
        rows = [_row(f"li{i}", _li(i)) for i in range(4)] + [_row(f"o{i}", _board(i, OTHER), "Personio") for i in range(8)]
        assert main._fill_missing_bodies(rows) == []
        assert peak[LI] == 1 and peak[OTHER] >= 2


# -- 2. never asked more often, never asked again at once -----------------------------------------------
SR_PAGE = "https://jobs.smartrecruiters.com/exampledata/743999912345678-working-student-data"
SR_API = scrapers._SR_API.format(slug="exampledata") + "/743999912345678"
XING = "https://www.xing.com/jobs/bonn-working-student-data-science-123456789"
SCRIPTS = {
    _board(1): [429] * 6, _board(2): [500, 429, 200, 200], _board(3): [429, 500, 200, 200],
    _board(4): [503, 503, 503, 503], _board(5, OTHER): [404] * 4, _board(6, OTHER): [429, 200, 200],
    _li(1): [429] * 6, _li(2): ["empty"] * 6, _li(3): [999, 200, 200], _li(4): [429, 404, 404, 404],
    XING: [429] * 6, SR_API: [429] * 6, SR_PAGE: [429] * 6,
}


def _scenario():
    rows = [_row(f"s{i}", url, "Personio") for i, url in enumerate(
        [_board(1), _board(2), _board(3), _board(4), _board(5, OTHER), _board(6, OTHER),
         _li(1), _li(2), _li(3), _li(4), XING, SR_PAGE])]
    rows.append(dict(_row("s-direct", _board(7), "indeed"), apply_url=_board(8, OTHER)))
    return rows


class TestNeverAskedMoreOftenThanBefore:
    def _asked(self, monkeypatch, old, scripts=None, rows=None):
        if old:
            monkeypatch.setenv("JOBHUNTER_REFUSALS_LEFT_ALONE", "off")      # the fetch of before (7b552fe)
        else:
            monkeypatch.delenv("JOBHUNTER_REFUSALS_LEFT_ALONE", raising=False)
        _new_run()
        if scripts is None:
            scripts = SCRIPTS | {_board(7): [404], _board(8, OTHER): [429, 429]}
        sites = Sites(monkeypatch, copy.deepcopy(scripts))
        main._fill_missing_bodies(copy.deepcopy(rows) if rows is not None else _scenario())
        return sites

    def test_no_page_is_asked_more_often_on_random_answers(self, monkeypatch):
        """Sixty seeded mixes of answers on boards, LinkedIn, XING and employers' own
        pages: for the same answers no link is asked more often than the old fetch
        asked it, and none after a refusal within 60 s."""
        rng = random.Random(1209)
        answers = [200, 200, 429, 503, 500, 404, "empty", 999, 403, 451]
        for case in range(60):
            scripts, rows = {}, []
            for h, host in enumerate((BOARD, OTHER, LI, "www.xing.com")):
                for i in range(rng.randint(0, 4)):
                    url = (_li(f"{case}{h}{i}") if host == LI else f"https://www.xing.com/jobs/data-{case}-{i}"
                           if host == "www.xing.com" else _board(f"{case}-{i}", host))
                    scripts[url] = [rng.choice(answers) for _ in range(6)]
                    row = _row(f"r{case}-{h}-{i}", url)
                    if rng.random() < 0.3:
                        row["apply_url"] = f"https://own.example.com/{case}-{h}-{i}"
                        scripts[row["apply_url"]] = [rng.choice(answers) for _ in range(6)]
                    rows.append(row)
            old = Counter(self._asked(monkeypatch, True, scripts, rows).links())
            sites = self._asked(monkeypatch, False, scripts, rows)
            new = Counter(sites.links())
            assert {u: (n, old[u]) for u, n in new.items() if n > old[u]} == {}, case
            last: dict = {}
            for t, url, status in sites.asked:
                if url in last:
                    assert not last[url][1] or t - last[url][0] >= 60, (case, url)
                last[url] = (t, scrapers._is_refusal(url, status))

    def test_no_page_is_asked_more_often_than_by_the_old_fetch(self, monkeypatch):
        old = Counter(self._asked(monkeypatch, True).links())
        new = Counter(self._asked(monkeypatch, False).links())
        assert {u: n for u, n in new.items() if n > old[u]} == {}
        assert sum(new.values()) < sum(old.values())
        assert old[_li(1)] == 4 and new[_li(1)] == 2                     # LinkedIn: 2 s, 1 s and 2 s after refusals
        assert new[SR_API] == old[SR_API] == 1
        assert old[XING] == 3 and new[XING] == 2                         # the page read no longer follows a refusal

    def test_a_refused_page_is_never_asked_again_at_once(self, monkeypatch):
        sites = self._asked(monkeypatch, False)
        last: dict = {}
        for t, url, status in sites.asked:
            if url in last:
                before, refused = last[url]
                assert not refused or t - before >= 60, url
            last[url] = (t, scrapers._is_refusal(url, status))

    def test_with_six_workers_too(self, monkeypatch):
        monkeypatch.setattr(scrapers, "SCRAPE_WORKERS", 6)
        monkeypatch.setattr(scrapers, "_LINKEDIN_SLOW_LANE_WORKERS", 2)
        old = Counter(self._asked(monkeypatch, True).links())
        sites = self._asked(monkeypatch, False)
        new = Counter(sites.links())
        assert {u: n for u, n in new.items() if n > old[u]} == {}
        last: dict = {}
        for t, url, status in sorted(sites.asked, key=lambda a: a[0]):
            if url in last:
                assert not last[url][1] or t - last[url][0] >= 60, url
            last[url] = (t, scrapers._is_refusal(url, status))

    def test_the_old_fetch_did_ask_refused_pages_again_two_seconds_later(self, monkeypatch):
        sites = self._asked(monkeypatch, True)
        assert sites.clock.sleeps.count(2.0) >= 5 and 1.0 in sites.clock.sleeps


# -- 3. other callers of the page fetch -----------------------------------------------------------------
class TestOtherCallersLeaveARefusedPageForLater:
    @pytest.mark.parametrize("status", [429, 503, 451])
    def test_a_refused_page_is_not_asked_again_two_seconds_later(self, monkeypatch, status):
        sites = Sites(monkeypatch, {_board(1): [status, 200]})
        assert scrapers._fetch_full_description(_board(1)) == ""
        assert sites.count(_board(1)) == 1 and sites.clock.sleeps == []
        assert scrapers.refused_hosts() == set()             # nothing is held for the run: asked again later

    def test_a_500_keeps_its_second_ask(self, monkeypatch):
        sites = Sites(monkeypatch, {_board(1): [500, 200]})
        assert scrapers._fetch_full_description(_board(1)).startswith("You will build")
        assert sites.count(_board(1)) == 2 and sites.clock.sleeps == [2.0]

    def test_a_linkedin_page_refused_in_a_search_lane_gets_no_quick_second_ask(self, monkeypatch):
        sites = Sites(monkeypatch, {_li(1): [429, 200, 200]})
        row = _row("li1", _li(1))
        scrapers._enrich_jobspy_descriptions([row], quiet=True, stats=[0, 0, 0])   # as JobSpy and the guest search do
        assert sites.count(_li(1)) == 1 and 2.0 not in sites.clock.sleeps and 1.0 not in sites.clock.sleeps
        assert row["description"] == ""

    def test_the_linkedin_lane_keeps_its_own_handling(self, monkeypatch):
        sites = Sites(monkeypatch, {_li(1): [429]})
        status = []
        assert scrapers._fetch_full_description(_li(1), once=status) == ""
        assert status == [429] and sites.count(_li(1)) == 1 and sites.clock.sleeps == []

    def test_with_the_switch_off_the_quick_second_ask_comes_back(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_REFUSED_PAGE_LATER", "off")
        sites = Sites(monkeypatch, {_board(1): [429, 200]})
        assert scrapers._fetch_full_description(_board(1)).startswith("You will build")
        assert sites.count(_board(1)) == 2 and sites.clock.sleeps == [2.0]


# -- 4. rows without their ad text over several runs ----------------------------------------------------
def _titles(kw) -> list:
    return re.findall(r"^\[\d+\] Title: (.*)$", kw["messages"][0]["content"], re.M)


def _keys(kw) -> list:
    return re.findall(r"^    Key: (\S+)$", kw["messages"][0]["content"], re.M)


class Model:
    """messages.create for the scorer: every job its own verdict, 70, with its key."""

    def __init__(self):
        self.calls = []
        outer = self

        class _Messages:
            @staticmethod
            def create(**kw):
                outer.calls.append(kw)
                titles, keys = _titles(kw), _keys(kw)
                scores = [{"key": keys[i], "index": i, "score": 70, "reason": "Tier 1 match"}
                          for i in range(len(titles))]
                return NS(content=[NS(type="text", text=json.dumps({"scores": scores}))],
                          stop_reason="end_turn", usage=None)
        self.messages = _Messages()

    def asked_for(self, title) -> int:
        return sum(1 for kw in self.calls if title in _titles(kw))


@pytest.fixture
def world(monkeypatch):
    """The real graph and nodes over storage in memory: the rows a scrape gives, the
    filters, the later text fetch against the scripted pages, the scorer with the fake
    model, the email and node_persist."""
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
    monkeypatch.setattr(liveness, "LAST_WARNINGS", [])
    monkeypatch.setattr(metrics, "publish", lambda **kw: None)
    monkeypatch.setattr(sweep, "save", lambda: None)
    monkeypatch.setattr(sweep, "begin", lambda: None)
    monkeypatch.setattr(sweep, "overdue", lambda *a, **k: [])
    monkeypatch.setattr(source_cadence, "save", lambda marks: True)
    monkeypatch.setattr(source_cadence, "SKIPPED", {})
    monkeypatch.setattr(main, "_SKIPPED_SOURCES", frozenset())
    monkeypatch.setattr(scrapers, "jobspy_lane_warnings", lambda: [])
    monkeypatch.setattr(scrapers, "WATCHLIST_STATUS", {})
    monkeypatch.setattr(scorer, "HAIKU_MODEL", H45)
    monkeypatch.setattr(scorer, "SCORE_KEYS", True)
    monkeypatch.setattr(scorer.time, "sleep", lambda *_: None)
    monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1 (B2 in progress)")
    for name in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, name, 0)
    sites = Sites(monkeypatch)
    emails = []

    def send(jobs, warnings=None, notes=None, by_hand=None):
        emails.append({"jobs": [j["id"] for j in jobs], "by_hand": [j["id"] for j in by_hand or []],
                       "warnings": list(warnings or []), "html": notifier._build_html(jobs, warnings, notes, by_hand)})
        return True
    monkeypatch.setattr(main, "send_email", send)

    def run(rows=(), before_scrape=None, skipped=None):
        """One delivered email run; returns its email, or None when none was sent."""
        def scrape_all():
            _new_run()
            if before_scrape:
                before_scrape()
            if skipped:
                source_cadence.SKIPPED.update(skipped)
            return copy.deepcopy(list(rows))
        monkeypatch.setattr(main, "scrape_all", scrape_all)
        source_cadence.SKIPPED.clear()
        run.model = Model()
        monkeypatch.setattr(scorer, "client", run.model)
        before = len(emails)
        graph.build_graph({"scrape": main.node_scrape, "filter": main.node_filter, "score": main.node_score,
                           "rank": main.node_rank, "notify": main.node_notify,
                           "persist": main.node_persist}).invoke({"dry_run": False}, {"recursion_limit": 25})
        return emails[-1] if len(emails) > before else None

    run.sites = sites
    run.store = store
    run.seen = lambda: json.loads(store.get("seen_jobs.json") or "{}")
    run.file = lambda name: json.loads(store.get(name) or "{}")
    run.stats = lambda: [json.loads(line) for line in (store.get("run_stats.jsonl") or "").splitlines() if line]
    return run


def _seed(world, rows, count, days=0):
    """Rows kept from earlier runs, each with `count` attempts, first kept `days` ago."""
    since = (date.today() - timedelta(days=days)).isoformat()
    world.store["body_retry.json"] = json.dumps({r["id"]: count for r in rows})
    world.store["body_retry_from.json"] = json.dumps({r["id"]: {"source": r["source"], "host": urlsplit(r["url"]).netloc,
                                                                "since": since} for r in rows})
    world.store["body_retry_jobs.json"] = json.dumps({r["id"]: main._body_row(r) for r in rows})


class TestRowsWithoutTheirText:
    def test_a_host_refusing_four_times_is_left_alone_and_its_rows_are_kept(self, world):
        rows = [_row(f"li{i}", _li(i)) for i in range(5)]
        world.sites.scripts = {_li(i): [429] * 3 for i in range(5)}
        assert world(rows) is None                                       # nothing to email
        assert world.sites.links() == [_li(0), _li(1), _li(2), _li(3)]     # the fourth refusal ends it
        assert world.file("body_retry.json") == {f"li{i}": 0 for i in range(5)}   # held: not answered
        kept = world.file("body_retry_jobs.json")
        assert sorted(kept) == [f"li{i}" for i in range(5)]
        assert kept["li4"]["url"] == _li(4) and kept["li4"]["title"] == rows[4]["title"]
        assert not set(kept) & set(world.seen())
        assert world.model.calls == []                                   # never scored without its text
        line = world.stats()[-1]
        assert line["text_retry"]["kept"] == 5 and line["text_retry"]["text_fetch"]["left_alone"] == {
            LI: "it refused 4 times"}

    def test_a_kept_row_gets_its_text_in_the_next_run_and_is_scored(self, world):
        rows = [_row(f"li{i}", _li(i)) for i in range(2)]
        world.sites.scripts = {_li(0): [429, 429], _li(1): [429, 429]}
        world(rows)
        assert sorted(world.file("body_retry_jobs.json")) == ["li0", "li1"]
        mail = world([])                                                 # LinkedIn does not list them again
        assert sorted(mail["jobs"]) == ["li0", "li1"]
        assert all(world.model.asked_for(r["title"]) == 1 for r in rows)
        assert {"li0", "li1"} <= set(world.seen())
        assert world.file("body_retry.json") == {} and world.file("body_retry_jobs.json") == {}
        line = world.stats()[-1]
        assert line["text_retry"]["back"] == 2 and line["text_retry"]["got_text"] == 2
        assert "linkedin" not in line["sources"]                         # a kept row is no row its source gave

    def test_a_kept_row_after_its_last_attempt_is_listed_by_hand_with_link_and_note(self, world):
        row = _row("b1", _board(1), "Personio")
        world.sites.scripts = {_board(1): [404] * 3}
        world([row])
        assert world.file("body_retry.json") == {"b1": 1}
        world([])
        assert world.file("body_retry.json") == {"b1": 2}
        mail = world([])
        assert mail["jobs"] == [] and mail["by_hand"] == ["b1"]
        assert f'href="{_board(1)}"' in mail["html"] and NOTE in mail["html"]
        assert "b1" in world.seen() and world.model.calls == []
        assert world.file("body_retry.json") == {} and world.file("body_retry_jobs.json") == {}
        assert world.stats()[-1]["text_retry"]["by_hand"] == 1
        assert not [w for w in mail["warnings"] if "check by hand" in w]  # one row is no warning

    def test_a_workday_row_is_held_while_its_employer_refuses_then_listed_by_hand_after_the_hold(self, world):
        wd = dict(_row("w1", f"https://{WD_HOST}/AcmeCareers/job/Bonn/Working-Student-Data_R1", "Workday-CXS"),
                  description=f"View full job on Workday: https://{WD_HOST}/AcmeCareers/job/Bonn/x", _stub=True)

        def refuse():
            scrapers._wd_refuse(WD_HOST)                                 # the reader met a refusal
        for _ in range(3):
            assert world([wd], before_scrape=refuse) is None
            assert world.file("body_retry.json") == {"w1": 0}            # not asked: its count is held
        assert world.sites.asked == []
        origin = world.file("body_retry_from.json")
        origin["w1"]["since"] = (date.today() - timedelta(days=15)).isoformat()
        world.store["body_retry_from.json"] = json.dumps(origin)
        world([wd], before_scrape=refuse)
        assert world.file("body_retry.json") == {"w1": 1}                # past the 14 days: it counts
        world([wd], before_scrape=refuse)
        mail = world([wd], before_scrape=refuse)
        assert mail["by_hand"] == ["w1"] and NOTE in mail["html"] and "w1" in world.seen()
        assert world.sites.asked == [] and world.model.calls == []

    def test_a_kept_row_listed_again_is_one_row(self, world):
        row = _row("li1", _li(1))
        world.sites.scripts = {_li(1): [429, 429]}
        world([row])
        assert list(world.file("body_retry_jobs.json")) == ["li1"]
        mail = world([row])                                              # listed again under the same link
        assert mail["jobs"] == ["li1"] and world.model.asked_for(row["title"]) == 1

    def test_a_kept_row_joins_its_copy_from_another_source(self, world):
        row = _row("li1", _li(1), title="Working Student Data Science (m/f/d)", company="Beta Analytics GmbH")
        world.sites.scripts = {_li(1): [429, 429]}
        world([row])
        copy_ = _row("ix1", "https://de.indeed.com/viewjob?jk=1", "indeed", title=row["title"],
                     company=row["company"], description=AD * 3)
        mail = world([copy_])
        assert mail["jobs"] == ["ix1"] and world.model.asked_for(row["title"]) == 1
        assert {"li1", "ix1"} <= set(world.seen())
        assert world.file("body_retry_jobs.json") == {} and world.file("body_retry.json") == {}

    def test_a_kept_row_of_a_source_left_out_of_the_run_stays_kept(self, world):
        wd = dict(_row("w1", f"https://{WD_HOST}/AcmeCareers/job/Bonn/Working-Student-Data_R1", "Workday-CXS"),
                  _stub=True, description="View full job on Workday")
        world([wd], before_scrape=lambda: scrapers._wd_refuse(WD_HOST))
        assert list(world.file("body_retry_jobs.json")) == ["w1"]
        world.sites.scripts = {wd["url"]: [429, 429]}
        world([], skipped={"Workday-CXS": "read every 10 h"})            # Workday left out, its page refused
        assert list(world.file("body_retry_jobs.json")) == ["w1"] and world.file("body_retry.json") == {"w1": 0}
        assert "w1" not in world.seen()

    def test_more_than_five_rows_by_hand_give_one_line_in_the_email(self, world):
        rows = [_row(f"b{i}", _board(i), "Personio") for i in range(6)]
        _seed(world, rows, 2)
        world.sites.scripts = {_board(i): [404] for i in range(6)}
        mail = world([])
        assert sorted(mail["by_hand"]) == sorted(r["id"] for r in rows)
        (line,) = [w for w in mail["warnings"] if "check by hand" in w]
        assert line.startswith("6 jobs are in the list to check by hand because their ad text could not be fetched")

    def test_five_rows_by_hand_give_no_line(self, world):
        rows = [_row(f"b{i}", _board(i), "Personio") for i in range(5)]
        _seed(world, rows, 2)
        world.sites.scripts = {_board(i): [404] for i in range(5)}
        mail = world([])
        assert len(mail["by_hand"]) == 5 and not [w for w in mail["warnings"] if "check by hand" in w]

    def test_rows_past_the_lists_place_in_one_email_wait_for_the_next(self, world):
        rows = [_row(f"b{i:02d}", _board(i), "Personio") for i in range(notifier._BY_HAND_MAX + 2)]
        _seed(world, rows, 2)
        world.sites.scripts = {_board(i): [404] for i in range(len(rows))}
        first = world([])
        assert len(first["by_hand"]) == len(rows)                        # the email shows 15 and says 2 follow
        waiting = world.file("body_retry_jobs.json")
        assert len(waiting) == 2 and all(r["_text_by_hand"] for r in waiting.values())
        assert not set(waiting) & set(world.seen())
        second = world([])
        assert sorted(second["by_hand"]) == sorted(waiting) and set(waiting) <= set(world.seen())
        assert world.file("body_retry_jobs.json") == {} and world.sites.count(_board(0)) == 1

    def test_a_row_dropped_for_its_title_is_kept_as_an_id_only(self, world, monkeypatch):
        # 2026-12-10: by default such a row now waits for its text and is kept whole
        # (test_fixes_1210_text_rows.py); with the switch off it is judged on its title, as here.
        monkeypatch.setenv("JOBHUNTER_ROWS_WAIT_FOR_TEXT", "off")
        row = _row("li1", _li(1), title="Working Student Sales (m/f/d)")  # no tech work in the title
        world.sites.scripts = {_li(1): [429, 429]}
        world([row])
        assert world.file("body_retry.json") == {"li1": 0} and world.file("body_retry_jobs.json") == {}

    def test_with_the_switch_off_rows_are_ids_only_and_dropped_when_their_attempts_end(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_BODY_RETRY_ROWS", "off")
        row = _row("li1", _li(1))
        world.sites.scripts = {_li(1): [429, 429]}
        world([row])
        assert world.file("body_retry.json") == {"li1": 0} and "body_retry_jobs.json" not in world.store
        assert world([]) is None and world.file("body_retry.json") == {}  # not listed again: gone, as before
        rows = [_row("b1", _board(1), "Personio")]
        _seed(world, rows, 2)
        world.sites.scripts = {_board(1): [404]}
        assert world(rows) is None and "b1" in world.seen()               # dropped, not listed by hand


# -- 5. the state files go through storage --------------------------------------------------------------
class _S3:
    """get_object and put_object of an S3 client, in memory."""

    class _Missing(Exception):
        response = {"Error": {"Code": "NoSuchKey"}}

    def __init__(self):
        self.objects = {}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self._Missing(Key)
        return {"Body": NS(read=lambda: self.objects[Key])}

    def put_object(self, Bucket, Key, Body, ContentType=None, **kw):
        self.objects[Key] = Body


class TestTheStateFiles:
    def test_the_files_of_rows_without_text_are_saved_and_loaded_like_the_other_retry_files(self, monkeypatch):
        s3 = _S3()
        monkeypatch.setattr(storage, "BUCKET", "state-bucket")
        monkeypatch.setattr(storage, "PREFIX", "state")
        monkeypatch.setattr(storage, "_client", s3)
        saved = {}
        monkeypatch.setattr(main, "save_seen", lambda s: saved.update(s))
        for name in ("save_digested", "_record_shown", "_archive_postings", "_write_audit",
                     "_update_source_registry", "_record_run_stats"):
            monkeypatch.setattr(main, name, lambda *a, **k: None)
        monkeypatch.setattr(main, "_archive_scored", lambda scored, skip_ids=(): None)
        monkeypatch.setattr(main, "load_digested", lambda: {})
        monkeypatch.setattr(metrics, "publish", lambda **kw: None)
        monkeypatch.setattr(sweep, "save", lambda: None)
        monkeypatch.setattr(source_cadence, "save", lambda marks: True)
        row = dict(_row("li1", _li(1)), _body_unresolved=True, _text_unasked=True)
        main.node_persist({"dry_run": False, "seen": {}, "email_ok": True, "all_jobs": [row], "scored": [],
                           "body_unresolved": ["li1"], "sources_skipped": {},
                           "text_retry": {"waiting": ["li1"], "by_hand": []}})
        assert {"state/body_retry.json", "state/body_retry_from.json", "state/body_retry_jobs.json"} <= set(s3.objects)
        assert "li1" not in saved
        back = main._body_retry_rows({}, [])                              # the next run reads them back from S3
        assert [r["id"] for r in back] == ["li1"] and back[0]["url"] == _li(1) and back[0]["_body_kept"]
        assert json.loads(s3.objects["state/body_retry.json"]) == {"li1": 0}

    def test_every_retry_file_is_ignored_by_git_for_a_local_run(self):
        from pathlib import Path
        ignored = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8").split()
        for name in ("body_retry.json", "body_retry_from.json", "body_retry_jobs.json", "score_retry.json",
                     "score_retry_jobs.json", "search_marks.json", "web_search_budget.json", "source_reads.json"):
            assert name in ignored

    def test_the_new_files_sit_beside_body_retry_json(self, monkeypatch, tmp_path):
        monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
        assert main._body_retry_rows_file() == tmp_path / "body_retry_jobs.json"
        assert main._body_retry_from_file() == tmp_path / "body_retry_from.json"
