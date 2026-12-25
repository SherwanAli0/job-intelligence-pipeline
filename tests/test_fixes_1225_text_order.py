"""Whose LinkedIn page is asked first (25 December 2026).

From 18 to 25 December the rows kept without their ad text grew from 97 to 230, 198 of them from LinkedIn.
LinkedIn answers few job pages, and they went to ads in the order found, senior roles included.

1. A row without its text whose title the Senior-title filter drops whatever the ad says is dropped before
   the text fetch asks its page.
2. The wanted titles are asked first: student and internship titles with tech work, then junior ones.
3. The lane begins with up to six pages of wanted ads that wait from earlier reads and runs, at its own pace
   and inside its own time.
4. A page answered without a text is offered to the lane twice at most.

JOBHUNTER_TEXT_ORDER=off: as before. No test asks LinkedIn; employers are invented.
"""
import json
from datetime import timedelta

import pytest

import main
import scrapers
import storage
from test_fixes_1204_linkedin import Pipeline, Timed
from test_fixes_1209_text_fetch import LI, Sites, _li, _row
from test_fixes_1209_text_fetch import _offline  # noqa: F401  (autouse: no connection out, a fresh run)
from test_fixes_1209_text_fetch import world  # noqa: F401  (the whole run over storage in memory)
from test_fixes_1211_linkedin_lane import marks  # noqa: F401  (search marks in a temp folder)
from test_full_daily_sweep import NOW, NRW
from test_full_daily_sweep import lane  # noqa: F401  (the lane with a small plan)

ORDER, NUMBER = "JOBHUNTER_TEXT_ORDER", "JOBHUNTER_LINKEDIN_WAITING_TEXTS"
SENIOR = "Senior Data Scientist (m/w/d)"
TECH = "Data Engineer (m/w/d)"
JUNIOR = "Junior Data Engineer (m/w/d)"
STUDENT = "Werkstudent Data Science (m/w/d)"
OTHER = "Praktikum Bauleitung (m/w/d)"


@pytest.fixture(autouse=True)
def _defaults(monkeypatch, tmp_path):
    for name in (ORDER, NUMBER, "JOBHUNTER_LINKEDIN_TEXT_GATE", "JOBHUNTER_LINKEDIN_SHARE",
                 "JOBHUNTER_LINKEDIN_HANDOVER", "JOBHUNTER_FORM_WAITS_FOR_TEXT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
    monkeypatch.setattr(main, "_LANE_MISSES_FILE", str(tmp_path / "linkedin_text_misses.json"))
    for name, value in (("TITLE_FORM_OK", None), ("TEXT_RANK", None), ("WAITING_TEXTS", [])):
        monkeypatch.setattr(scrapers, name, value)


def _kept(tmp_path, *rows):
    (tmp_path / "body_retry_jobs.json").write_text(json.dumps({r["id"]: r for r in rows}), encoding="utf-8")


# -- titles ------------------------------------------------------------------------------------------------
def test_the_rank_of_a_title():
    assert [main._text_rank(t) for t in (STUDENT, "Internship AI (f/m/x)", JUNIOR, TECH, OTHER, "Sachbearbeiter")
            ] == [0, 0, 1, 2, 3, 4]


@pytest.mark.parametrize("title,senior", [
    (SENIOR, True), ("Lead Data Scientist", True), ("(Senior) Data Scientist", False), (STUDENT, False),
    ("Working Student AI, Office of the Chief Data Officer", False), (JUNIOR, False)])
def test_senior_by_title_agrees_with_the_filter_whatever_the_ad_says(title, senior):
    assert main._senior_by_title({"title": title}) is senior
    if senior:
        for text in ("", "Werkstudent (m/w/d), entry level, junior, internship. " * 20):
            assert main._not_fulltime_senior({"title": title, "description": text}) is False


# -- the text fetch ------------------------------------------------------------------------------------------
def test_the_text_fetch_asks_the_wanted_titles_first(monkeypatch):
    sites = Sites(monkeypatch)
    main._fill_missing_bodies([_row(str(n), _li(n), title=t) for n, t in enumerate((TECH, OTHER, JUNIOR, STUDENT))])
    assert sites.links() == [_li(3), _li(2), _li(0), _li(1)]


def test_order_off_asks_in_the_order_found(monkeypatch):
    monkeypatch.setenv(ORDER, "off")
    sites = Sites(monkeypatch)
    main._fill_missing_bodies([_row(str(n), _li(n), title=t) for n, t in enumerate((TECH, OTHER, STUDENT))])
    assert sites.links() == [_li(0), _li(1), _li(2)]


@pytest.mark.parametrize("switch,asked", [("on", False), ("off", True)])
def test_a_senior_title_is_dropped_before_its_page_is_asked(world, monkeypatch, switch, asked):
    monkeypatch.setenv(ORDER, switch)
    world([_row("sen", _li(1), title=SENIOR), _row("stu", _li(2))])
    assert (_li(1) in world.sites.links()) is asked
    assert _li(2) in world.sites.links()
    assert "sen" not in json.loads(world.store.get("body_retry_jobs.json") or "{}")
    if not asked:
        rows = [json.loads(x) for n, t in world.store.items() if n.startswith("audit_") for x in t.splitlines()]
        assert [r["filter"] for r in rows if r.get("id") == "sen"] == ["Senior-title filter"]


# -- what the lane is offered ---------------------------------------------------------------------------------
class TestWhatTheLaneIsOffered:
    def test_only_wanted_linkedin_rows_without_text_the_newest_first(self, tmp_path):
        old = dict(_row("old", _li(1), title=STUDENT), posted_at="2026-12-18")
        new = dict(_row("new", _li(2), title=STUDENT), posted_at="2026-12-23")
        _kept(tmp_path, dict(_row("jun", _li(3), title=JUNIOR), posted_at="2026-12-24"), old, new,
              _row("sen", _li(4), title=SENIOR), _row("tech", _li(5), title=TECH), _row("oth", _li(6), title=OTHER),
              _row("seen", _li(7), title=STUDENT), dict(_row("hand", _li(8), title=STUDENT), _text_by_hand=True),
              _row("wd", "https://x.wd3.myworkdayjobs.com/1", source="Workday-CXS", title=STUDENT))
        main._offer_waiting_texts({"seen": 1}, [])
        assert [r["id"] for r in scrapers.WAITING_TEXTS] == ["new", "old", "jun"]
        assert scrapers.TEXT_RANK is main._text_rank

    def test_a_posting_of_the_reads_in_between_counts_too_and_one_with_its_text_does_not(self, tmp_path):
        _kept(tmp_path, _row("a", _li(1), title=STUDENT))
        main._offer_waiting_texts({}, [_row("a", _li(1), title=STUDENT, description="text " * 100),
                                       _row("b", _li(2), title=STUDENT)])
        assert [r["id"] for r in scrapers.WAITING_TEXTS] == ["b"]

    def test_a_page_without_a_text_is_offered_twice_at_most(self, tmp_path, monkeypatch):
        _kept(tmp_path, _row("a", _li(1), title=STUDENT))
        for offered in (1, 1, 0):
            main._offer_waiting_texts({}, [])
            assert len(scrapers.WAITING_TEXTS) == offered
            monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", {"waiting_texts": {"failed": ["a"]}})
            main._note_lane_misses(dry_run=False)

    def test_a_dry_run_counts_nothing(self, monkeypatch):
        monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", {"waiting_texts": {"failed": ["a"]}})
        main._note_lane_misses(dry_run=True)
        assert main._lane_misses() == {}

    @pytest.mark.parametrize("content", ["not json", "[]", '{"a": 5}'])
    def test_a_broken_file_offers_nothing_and_stops_nothing(self, tmp_path, content):
        (tmp_path / "body_retry_jobs.json").write_text(content, encoding="utf-8")
        main._offer_waiting_texts({}, [])
        assert scrapers.WAITING_TEXTS == []

    def test_off_offers_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv(ORDER, "off")
        _kept(tmp_path, _row("a", _li(1), title=STUDENT))
        main._offer_waiting_texts({}, [])
        assert scrapers.WAITING_TEXTS == [] and scrapers.TEXT_RANK is None


# -- the lane -------------------------------------------------------------------------------------------------
@pytest.mark.usefixtures("marks")
class TestTheLane:
    @pytest.fixture
    def pipe(self, lane, monkeypatch, tmp_path):
        timed = Timed()
        timed.add("Werkstudent", NRW, 3, NOW - timedelta(hours=5), NOW - timedelta(hours=1))
        return Pipeline(lane, monkeypatch, tmp_path, timed, pools=(), nrw_only=("Werkstudent",))

    @staticmethod
    def _wait(n):
        scrapers.WAITING_TEXTS = [_row(f"w{i}", _li(i), title=STUDENT) for i in range(1, n + 1)]

    @staticmethod
    def _log(pipe):
        return [(kind, what if kind == "page" else "") for _t, kind, what, *_ in pipe.timed.log]

    def test_it_begins_with_six_waiting_pages_and_hands_their_texts_over(self, pipe):
        self._wait(8)
        jobs, _, _ = pipe.email(NOW)
        assert self._log(pipe)[:7] == [("page", str(i)) for i in range(1, 7)] + [("search", "")]
        got = {j["id"]: j for j in jobs if j["id"].startswith("w")}
        assert sorted(got) == [f"w{i}" for i in range(1, 7)]
        assert all(len(j["description"]) >= 400 for j in got.values())
        assert scrapers.LINKEDIN_REPORT["waiting_texts"] == {"offered": 8, "asked": 6, "got": 6, "failed": []}

    def test_its_requests_keep_the_lanes_pace(self, pipe):
        self._wait(6)
        pipe.email(NOW)
        times = [t for t, *_ in pipe.timed.log]
        assert min(b - a for a, b in zip(times, times[1:])) >= scrapers._LI_PACE

    @pytest.mark.parametrize("name,value,pages", [(NUMBER, "0", 0), (NUMBER, "off", 0), (NUMBER, "2", 2),
                                                  (NUMBER, "x", 6), (ORDER, "off", 0)])
    def test_the_switches(self, pipe, monkeypatch, name, value, pages):
        monkeypatch.setenv(name, value)
        self._wait(8)
        pipe.email(NOW)
        assert [w for _k, w in self._log(pipe)].index("") == pages

    def test_a_refused_page_is_waited_out_and_left_and_the_searches_go_on(self, pipe):
        self._wait(3)
        pipe.timed.refuse_page = lambda n: n == 1
        jobs, _, _ = pipe.email(NOW)
        log = pipe.timed.log
        assert [e[1] for e in log[:2]] == ["page", "search"]
        assert log[1][0] - log[0][0] >= 60
        assert not any(j["id"].startswith("w") for j in jobs) and len(jobs) == 3
        assert scrapers.LINKEDIN_REPORT["waiting_texts"] == {"offered": 3, "asked": 1, "got": 0, "failed": []}

    @pytest.mark.parametrize("waiting", [0, 1, 6])
    def test_job_pages_refused_all_the_time_never_cost_a_read_its_searches(self, pipe, waiting):
        self._wait(waiting)
        pipe.timed.refuse_page = lambda n: True
        jobs, _, _ = pipe.email(NOW)
        assert len(pipe.timed.calls) == 1 and len(jobs) == 3

    @pytest.mark.parametrize("refused", [False, True])
    def test_an_ad_a_search_lists_too_is_asked_once_and_handed_over_once(self, pipe, refused):
        number = pipe.timed.posts[("Werkstudent", NRW)][0][0]
        pipe.email(NOW, delivered=False)
        listed = next(j for j in scrapers._LI_SWEEP_PARTIAL if str(number) in j["url"])
        scrapers.WAITING_TEXTS = [dict(listed, title=STUDENT, description="")]
        pipe.timed.refuse_page = lambda n: refused and n == 1
        jobs, _, _ = pipe.email(NOW)
        assert sum(str(number) in w for _k, w in self._log(pipe)) == 1
        assert [j["id"] for j in jobs].count(listed["id"]) == (0 if refused else 1)    # refused: still a kept row

    def test_when_linkedin_refuses_everything_one_page_is_asked_and_nothing_counts_as_read(self, pipe):
        self._wait(3)
        pipe.timed.refuse_any = lambda n: True
        jobs, _, _ = pipe.email(NOW)
        assert jobs == [] and [k for k, _w in self._log(pipe)].count("page") == 1
        assert len(pipe.timed.log) == 5          # the waits after a refusal go on from the page to the searches
        assert scrapers.LINKEDIN_REPORT["halt"] == "refused" and scrapers.LINKEDIN_REPORT["done"] == 0
        assert scrapers.LINKEDIN_REPORT["waiting_texts"]["failed"] == []

    def test_a_page_without_a_text_is_named_and_brings_no_row(self, pipe):
        self._wait(2)
        pipe.timed.page_status = {1: 404}
        jobs, _, _ = pipe.email(NOW)
        assert {j["id"] for j in jobs if j["id"].startswith("w")} == {"w2"}
        assert scrapers.LINKEDIN_REPORT["waiting_texts"] == {"offered": 2, "asked": 2, "got": 1, "failed": ["w1"]}

    def test_a_linkedin_only_read_keeps_the_text_for_the_next_email_run(self, pipe, tmp_path):
        _kept(tmp_path, _row("w1", _li(1), title=STUDENT))
        rows = {r["id"]: r for r in pipe.li_only(NOW)}
        assert len(rows["w1"]["description"]) >= 400
        # ...and it is not asked again by the next read
        pipe.li_only(NOW + timedelta(hours=1))
        assert ("page", "1") not in self._log(pipe)

    def test_new_cards_with_wanted_titles_are_asked_first(self, pipe):
        names = [TECH, STUDENT, JUNIOR]
        pipe.timed.posts.clear()
        rows = pipe.timed.add("Werkstudent", NRW, 3, NOW - timedelta(hours=5), NOW - timedelta(hours=1),
                              rank=lambda i: -i, title=lambda rng, i: names[i])
        scrapers.TEXT_RANK = main._text_rank
        pipe.email(NOW)
        pages = [w.rsplit("-", 1)[-1] for k, w in self._log(pipe) if k == "page"]
        assert pages == [str(rows[i][0]) for i in (1, 2, 0)]
