"""The wait the LinkedIn lane still owes, taken over by the later text fetch (11 December 2026).

In 10 of the 12 runs of 10 to 11 December the lane ended on a refusal whose next wait no
longer fitted its time; the text fetch then began LinkedIn afresh after the lane's pace and
was refused again within two minutes. Now:

1. The lane keeps what it still owes at such an end (the wait, when it ends, the step of
   its waits, whether it gave up) and says in the log when LinkedIn may be asked again. It
   asks no job page inside that wait either. A lane that ends owing nothing keeps the step
   it ended on.
2. The text fetch asks LinkedIn nothing before that wait has passed while other hosts go
   on, carries on with the lane's steps (the fourth refusal in the run leaves LinkedIn
   alone), and leaves LinkedIn alone when the lane gave up or the wait ends after its own
   time; those rows keep their count for the next run.
JOBHUNTER_LINKEDIN_HANDOVER=off takes over only the lane's pace, as before.

No test asks a job site: LinkedIn and the other sites answer from scripts, connections are
refused, and time passes only by the fake clocks.
"""
import re
from datetime import timedelta

import pytest

import config
import li_inbox
import main
import scrapers
import sweep
from test_fixes_1204_linkedin import Pipeline, Timed
from test_fixes_1209_text_fetch import BOARD, LI, Sites, _board, _li, _row
from test_fixes_1209_text_fetch import _offline  # noqa: F401  (autouse: no connection out, a fresh run)
from test_fixes_1209_text_fetch import world  # noqa: F401  (the whole run over storage in memory)
from test_full_daily_sweep import NOW, NRW, FakeLinkedIn
from test_full_daily_sweep import lane  # noqa: F401  (the lane with a small plan and a fake LinkedIn)

SWITCH = "JOBHUNTER_LINKEDIN_HANDOVER"


@pytest.fixture(autouse=True)
def _switch_on(monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.delenv("JOBHUNTER_LINKEDIN_SHARE", raising=False)


@pytest.fixture
def marks(monkeypatch, tmp_path):
    """Search marks in a temp folder and nothing left over, as test_full_daily_sweep does
    for the lane (not autouse here: the whole-run test below replaces sweep.begin)."""
    monkeypatch.setattr(sweep, "MARKS_FILE", str(tmp_path / "search_marks.json"))
    monkeypatch.setattr(li_inbox, "INBOX_FILE", str(tmp_path / "linkedin_inbox.jsonl"))
    monkeypatch.setattr(config, "_SOURCE_HOURS_OVERRIDE", None)
    for name in ("JOBHUNTER_LINKEDIN_LANE", "JOBHUNTER_SOURCE_WINDOW"):
        monkeypatch.delenv(name, raising=False)
    sweep.begin(NOW)
    scrapers._ABANDONED.clear()
    yield
    sweep.begin(NOW)
    scrapers._ABANDONED.clear()


def _owed(monkeypatch, left, step=3, gave_up=False, wait=240):
    """The lane ended `wait - left` seconds ago owing a wait of `wait` seconds on step `step`."""
    monkeypatch.setattr(scrapers, "_li_clock", lambda: 1000.0)
    monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", {"pace_end": 3.0, "wait_owed": {
        "wait_s": wait, "ladder": step, "gave_up": gave_up, "until_mono": 1000.0 + left}})


# -- 1. the lane keeps what it still owes ----------------------------------------------------------------
@pytest.mark.usefixtures("marks")
class TestTheLaneKeepsWhatItOwes:
    def test_the_list_loop_records_the_wait_it_could_not_wait(self, lane, monkeypatch):
        fake = FakeLinkedIn(default=30)
        fake.refuse_from = 1
        l = lane(fake=fake)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 100)
        assert l.run() == []
        assert l.sleeps == [60]                                  # 60 + 120 would be past 100 s
        owed = scrapers.LINKEDIN_REPORT["wait_owed"]
        assert (owed["wait_s"], owed["ladder"], owed["gave_up"]) == (120, 2, False)
        assert owed["until_mono"] == 60 + 120                    # on the lane's clock
        assert "ladder_end" not in scrapers.LINKEDIN_REPORT

    def test_a_job_page_refusal_that_ends_the_lane_records_it_too(self, lane, monkeypatch, tmp_path):
        timed = Timed()
        timed.add("Werkstudent", NRW, 3, NOW - timedelta(hours=20), NOW - timedelta(hours=1))
        p = Pipeline(lane, monkeypatch, tmp_path, timed, pools=(), nrw_only=("Werkstudent",))
        timed.refuse_page = lambda n: True
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 100)
        p.l.run()
        pages = [e for e in timed.log if e[1] == "page"]
        assert [e[0] for e in pages] == [8.0, 74.0]              # the second refusal: 74 + 120 > 100
        owed = scrapers.LINKEDIN_REPORT["wait_owed"]
        assert (owed["wait_s"], owed["ladder"], owed["gave_up"], owed["until_mono"]) == (120, 2, False, 194.0)
        assert scrapers.LINKEDIN_REPORT["halt"] == "refused"
        assert scrapers.LINKEDIN_REPORT["texts_left"] == 2

    def test_a_lane_that_gives_up_records_that_it_did(self, lane):
        fake = FakeLinkedIn(default=30)
        fake.refuse_from = 1
        l = lane(fake=fake)
        l.run()
        assert l.sleeps == [60, 120, 240, 240]
        owed = scrapers.LINKEDIN_REPORT["wait_owed"]
        assert (owed["wait_s"], owed["ladder"], owed["gave_up"]) == (240, 5, True)

    def test_the_end_is_logged_with_the_time_linkedin_may_be_asked_again(self, lane, monkeypatch, capsys):
        fake = FakeLinkedIn(default=30)
        fake.refuse_from = 1
        l = lane(fake=fake)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 100)
        l.run()
        out = capsys.readouterr().out
        m = re.search(r"\[LinkedIn\] refused at request 2 \('Werkstudent'\): the 120s wait no longer fits the "
                      r"lane's time; LinkedIn is not asked again before (\d\d:\d\d:\d\d) UTC", out)
        assert m, out
        owed = scrapers.LINKEDIN_REPORT["wait_owed"]
        assert owed["until"][11:19] == m.group(1)
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", owed["at"])

    def test_a_lane_that_gives_up_says_so(self, lane, capsys):
        fake = FakeLinkedIn(default=30)
        fake.refuse_from = 1
        lane(fake=fake).run()
        assert ("[LinkedIn] refused at request 5 ('Werkstudent') after 4 waits without an answer: "
                "LinkedIn is asked nothing more in this run") in capsys.readouterr().out

    @staticmethod
    def _cut_short_by_a_refusal(lane, monkeypatch, tmp_path):
        timed = Timed()
        timed.add("Werkstudent", NRW, 25, NOW - timedelta(hours=20), NOW - timedelta(hours=1))
        p = Pipeline(lane, monkeypatch, tmp_path, timed, pools=(), nrw_only=("Werkstudent",))
        timed.refuse_search = lambda n: n == 3
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 50)        # the 60 s wait at 8 s does not fit
        return p, timed

    def test_no_job_page_is_asked_inside_the_wait_the_lane_owes(self, lane, monkeypatch, tmp_path):
        p, timed = self._cut_short_by_a_refusal(lane, monkeypatch, tmp_path)
        jobs = p.l.run()
        assert [e[1] for e in timed.log] == ["search", "search", "search"]
        assert len(jobs) == 20 and all(j["description"] == "" for j in jobs)   # handed over without text
        r = scrapers.LINKEDIN_REPORT
        assert r["texts_left"] == 20 and r["wait_owed"]["wait_s"] == 60

    def test_before_job_pages_were_asked_seconds_after_that_refusal(self, lane, monkeypatch, tmp_path):
        monkeypatch.setenv(SWITCH, "off")
        p, timed = self._cut_short_by_a_refusal(lane, monkeypatch, tmp_path)
        p.l.run()
        refused = [e[0] for e in timed.log if e[1] == "search" and e[3] == 429]
        pages = [e[0] for e in timed.log if e[1] == "page"]
        assert refused == [8.0] and pages and pages[0] < 8.0 + 60

    def test_a_lane_that_ends_owing_nothing_keeps_the_step_it_ended_on(self, lane, monkeypatch, tmp_path):
        timed = Timed()
        timed.add("Werkstudent", NRW, 3, NOW - timedelta(hours=20), NOW - timedelta(hours=1))
        p = Pipeline(lane, monkeypatch, tmp_path, timed, pools=(), nrw_only=("Werkstudent",))
        timed.refuse_page = lambda n: n == 1        # waited out; an answered job page keeps the step
        p.l.run()
        assert scrapers.LINKEDIN_REPORT["ladder_end"] == 1
        assert "wait_owed" not in scrapers.LINKEDIN_REPORT

    def test_a_lane_without_refusals_ends_on_step_0(self, lane):
        lane(fake=FakeLinkedIn(default=12)).run()
        assert scrapers.LINKEDIN_REPORT["ladder_end"] == 0

    def test_with_the_switch_off_nothing_is_kept_or_said(self, lane, monkeypatch, capsys):
        monkeypatch.setenv(SWITCH, "off")
        fake = FakeLinkedIn(default=30)
        fake.refuse_from = 1
        l = lane(fake=fake)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 100)
        l.run()
        assert l.sleeps == [60]
        assert not {"wait_owed", "ladder_end"} & set(scrapers.LINKEDIN_REPORT)
        assert "no longer fits" not in capsys.readouterr().out


# -- 2. the text fetch waits it out ----------------------------------------------------------------------
class TestTheTextFetchTakesItOver:
    def test_240s_owed_and_40s_gone_linkedin_waits_200s_while_other_hosts_go_on(self, monkeypatch):
        sites = Sites(monkeypatch)
        _owed(monkeypatch, 200)
        rows = [_row("li1", _li(1)), _row("li2", _li(2))] + [_row(f"b{i}", _board(i), "Personio") for i in range(3)]
        assert main._fill_missing_bodies(rows) == []
        assert sites.times(LI) == [200.0, 203.0]                  # the wait, then the lane's pace
        assert sites.times(BOARD) == [0.0, 0.0, 0.0]              # not held up
        report = scrapers.TEXT_FETCH_REPORT
        assert report["linkedin_owed_s"] == 200 and report["linkedin_first_ask_s"] == 200.0

    def test_with_six_workers_too(self, monkeypatch):
        monkeypatch.setattr(scrapers, "SCRAPE_WORKERS", 6)
        sites = Sites(monkeypatch)
        _owed(monkeypatch, 200)
        rows = [_row(f"li{i}", _li(i)) for i in range(3)] + [_row(f"b{i}", _board(i), "Personio") for i in range(4)]
        assert main._fill_missing_bodies(rows) == []
        assert min(sites.times(LI)) >= 200.0 and max(sites.times(BOARD)) < 200.0

    def test_at_step_2_the_first_refusal_waits_240s_not_60(self, monkeypatch):
        sites = Sites(monkeypatch, {_li(1): [429]})
        _owed(monkeypatch, 0, step=2, wait=120)
        main._fill_missing_bodies([_row("li1", _li(1)), _row("li2", _li(2))])
        assert sites.times() == [3.0, 243.0, 247.5]

    def test_a_step_kept_without_a_wait_is_carried_on_too(self, monkeypatch):
        sites = Sites(monkeypatch, {_li(1): [429]})
        monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", {"pace_end": 3.0, "ladder_end": 1})
        main._fill_missing_bodies([_row("li1", _li(1)), _row("li2", _li(2))])
        assert sites.times() == [3.0, 123.0, 127.5]               # the lane's next wait: 120 s

    def test_the_fourth_refusal_in_the_run_leaves_linkedin_alone(self, monkeypatch, capsys):
        sites = Sites(monkeypatch, {_li(1): [429, 429], _li(2): [429]})
        _owed(monkeypatch, 0, step=2, wait=120)
        rows = [_row("li1", _li(1)), _row("li2", _li(2))]
        assert main._fill_missing_bodies(rows) == ["li1", "li2"]
        assert sites.times() == [3.0, 243.0]                      # the third and the fourth refusal
        assert scrapers.TEXT_FETCH_REPORT["left_alone"] == {LI: "it refused 4 times, 2 of them in the LinkedIn lane"}
        assert all(r["_text_unasked"] for r in rows)

    def test_an_owed_wait_past_the_limit_sends_no_request_and_keeps_the_rows(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_TEXT_FETCH_SECONDS", "100")
        sites = Sites(monkeypatch)
        _owed(monkeypatch, 200)
        rows = [_row("li1", _li(1)), _row("li2", "https://de.linkedin.com/jobs/view/2"),
                _row("b1", _board(1), "Personio")]
        assert main._fill_missing_bodies(rows) == ["li1", "li2"]
        assert sites.links() == [_board(1)]
        assert rows[0]["_text_unasked"] and rows[1]["_text_unasked"] and not rows[2]["_text_unasked"]
        assert scrapers.TEXT_FETCH_REPORT["left_alone"] == {
            LI: "the wait LinkedIn was owed ends after the text fetch's time"}
        assert scrapers._text_refused(_li(9)) and scrapers._text_refused("https://de.linkedin.com/jobs/view/9")

    def test_a_lane_that_gave_up_leaves_linkedin_alone(self, monkeypatch, capsys):
        sites = Sites(monkeypatch)
        _owed(monkeypatch, 100, step=5, gave_up=True)
        rows = [_row("li1", _li(1)), _row("b1", _board(1), "Personio")]
        assert main._fill_missing_bodies(rows) == ["li1"]
        assert sites.links() == [_board(1)] and sites.clock.sleeps == []
        why = "LinkedIn refused the lane after 4 waits without an answer in this run"
        assert scrapers.TEXT_FETCH_REPORT["left_alone"] == {LI: why}
        assert f"[Body fetch] {LI}: nothing more asked of it in this run ({why})" in capsys.readouterr().out

    def test_a_lane_that_ended_on_time_starts_at_the_pace_as_before(self, monkeypatch):
        sites = Sites(monkeypatch)
        monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", {"pace_end": 3.0, "ladder_end": 0})
        main._fill_missing_bodies([_row("li1", _li(1)), _row("li2", _li(2))])
        assert sites.times() == [3.0, 6.0]
        assert scrapers.TEXT_FETCH_REPORT["linkedin_owed_s"] == 0

    def test_a_wait_already_over_starts_at_the_pace(self, monkeypatch):
        sites = Sites(monkeypatch)
        _owed(monkeypatch, -30, step=1, wait=60)
        main._fill_missing_bodies([_row("li1", _li(1))])
        assert sites.times() == [3.0]

    # LinkedIn's entry made late (2026-12-11, after the check of that day): no LinkedIn row
    # waits at the start, and a board row goes on to its apply link on LinkedIn only once its
    # board has refused once (a 60 s wait) and then given no text. The wait still owed at that
    # moment counts from that moment, not from the text fetch's start: counted from the start,
    # LinkedIn was asked at 140 s while the lane's wait ran to 200 s.
    @staticmethod
    def _late(monkeypatch):
        sites = Sites(monkeypatch, {_board(1): [429, "empty"]})
        # the lane's clock runs on with the text fetch's: the wait ends 200 s after its start
        monkeypatch.setattr(scrapers, "_li_clock", lambda: 1000.0 + sites.clock.t)
        monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", {"pace_end": 3.0, "wait_owed": {
            "wait_s": 240, "ladder": 3, "gave_up": False, "until_mono": 1200.0}})
        row = _row("b1", _board(1), "Indeed")
        row["apply_url"] = _li(7)
        return sites, row

    def test_linkedin_reached_late_through_an_apply_link_waits_out_the_whole_wait(self, monkeypatch, capsys):
        sites, row = self._late(monkeypatch)
        assert main._fill_missing_bodies([row]) == []
        assert sites.asked == [(0.0, _board(1), 429), (60.0, _board(1), "empty"), (200.0, _li(7), 200)]
        report = scrapers.TEXT_FETCH_REPORT
        assert report["linkedin_owed_s"] == 200 and report["linkedin_first_ask_s"] == 200.0
        # counted from the text fetch's start, as its first ask is
        assert ("[Body fetch] LinkedIn: 200s of the lane's wait were still to run, 3 refusals in a row taken over; "
                "its first page was asked 200s after the text fetch began") in capsys.readouterr().out

    def test_a_late_entry_whose_wait_ends_after_the_limit_sends_linkedin_nothing(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_TEXT_FETCH_SECONDS", "180")
        sites, row = self._late(monkeypatch)
        assert main._fill_missing_bodies([row]) == ["b1"]
        assert sites.links() == [_board(1), _board(1)]
        assert scrapers.TEXT_FETCH_REPORT["left_alone"] == {
            LI: "the wait LinkedIn was owed ends after the text fetch's time"}

    def test_a_late_entry_with_nothing_owed_keeps_the_lanes_pace_from_when_it_is_made(self, monkeypatch):
        sites, row = self._late(monkeypatch)
        monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", {"pace_end": 3.0, "ladder_end": 0})
        main._fill_missing_bodies([row])
        assert sites.times(LI) == [63.0]
        assert scrapers.TEXT_FETCH_REPORT["linkedin_owed_s"] == 0

    def test_with_the_switch_off_a_late_entry_is_asked_as_before(self, monkeypatch):
        monkeypatch.setenv(SWITCH, "off")
        sites, row = self._late(monkeypatch)
        main._fill_missing_bodies([row])
        assert sites.times(LI) == [60.0]                          # as on 10 December

    def test_the_log_says_what_was_taken_over(self, monkeypatch, capsys):
        Sites(monkeypatch)
        _owed(monkeypatch, 200)
        main._fill_missing_bodies([_row("li1", _li(1))])
        assert ("[Body fetch] LinkedIn: 200s of the lane's wait were still to run, 3 refusals in a row taken over; "
                "its first page was asked 200s after the text fetch began") in capsys.readouterr().out

    def test_with_the_switch_off_only_the_pace_is_taken_over(self, monkeypatch, capsys):
        monkeypatch.setenv(SWITCH, "off")
        sites = Sites(monkeypatch, {_li(1): [429]})
        _owed(monkeypatch, 200, step=3)
        main._fill_missing_bodies([_row("li1", _li(1)), _row("li2", _li(2))])
        assert sites.times() == [3.0, 63.0, 67.5]                 # as on 10 December
        assert "linkedin_owed_s" not in scrapers.TEXT_FETCH_REPORT
        assert "[Body fetch] LinkedIn:" not in capsys.readouterr().out


# -- the rows left alone wait for the next run -----------------------------------------------------------
class TestTheRowsLeftAloneAreKept:
    def test_their_count_is_held_and_their_rows_are_kept(self, world, monkeypatch):
        monkeypatch.setattr(scrapers, "_li_clock", lambda: 1000.0)
        rows = [_row(f"li{i}", _li(i)) for i in range(3)]

        def lane_gave_up():
            scrapers.LINKEDIN_REPORT.update(wait_owed={"wait_s": 240, "ladder": 5, "gave_up": True,
                                                       "until_mono": 1100.0})
        assert world(rows, before_scrape=lane_gave_up) is None
        assert world.sites.asked == []                            # no LinkedIn request
        assert world.file("body_retry.json") == {f"li{i}": 0 for i in range(3)}    # held: not asked
        assert sorted(world.file("body_retry_jobs.json")) == [f"li{i}" for i in range(3)]
        assert world.model.calls == []
