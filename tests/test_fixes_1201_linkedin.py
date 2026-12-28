"""LinkedIn read share (2026-12-01).

From 28 November LinkedIn refused 147 of 395 requests in the email runs (37%), and
a read got 40 to 60 answered requests. The two NRW lists were read first and no
longer finished: their window grew with every read (6, 10, 15, 23, 26 hours), each
read took the same top cards again (1 December 10:00: 400 cards, 25 kept, all 25
already seen), and five reads in a row finished none of the 114 searches.

Now the keyword searches keep half of the answered requests of every read, a
keyword search that a read cuts short goes on in the next read where it stopped
instead of from its first page again, and a list that a read could only read in
part is asked in the next read for the hours since that read, not for a stretch
that grows. JOBHUNTER_LINKEDIN_SHARE=off restores the order and the windows of
before.

Changed on 4 December 2026 (test_fixes_1204_linkedin.py): the lists' new hours go
first again, then the hours they gave up, which are now kept, said in the email and
read again, then the keyword searches; a keyword search that goes on reads its
newest results first. The tests below that described the half share or the old
way of going on were changed to that, each with a note.
"""
import json
from collections import Counter
from datetime import timedelta

import pytest
from hypothesis import given, settings, strategies as st

import config
import li_inbox
import main
import scrapers
import sweep
from test_full_daily_sweep import (FakeLinkedIn, NOW, NRW, _clean_state, _marks, _saved,  # noqa: F401
                                   lane)

QUERIES = ("Werkstudent Data Science", "Werkstudent Data Analyst", "Junior Data Scientist Germany",
           "Teilzeit Data", "Working Student Data Engineering", "Werkstudent Machine Learning",
           "HiWi Data Science", "Junior Data Analyst Germany")
LISTS = ("Werkstudent", "Praktikum")


@pytest.fixture(autouse=True)
def _share_on(monkeypatch):
    monkeypatch.delenv("JOBHUNTER_LINKEDIN_SHARE", raising=False)
    # The order and the gap of before 28 December 2026: tests/test_fixes_1228_linkedin_turns.py has the new ones.
    monkeypatch.setenv("JOBHUNTER_LINKEDIN_TURNS", "off")
    monkeypatch.setattr(scrapers, "_LI_LIST_GAP_MIN", 100)


def _iso(when):
    return when.isoformat(timespec="seconds")


def _live_settings(monkeypatch):
    """The settings the lane runs with (the Lane fixture fixes others for its own tests)."""
    monkeypatch.setattr(scrapers, "_LI_PACE", 3.0)
    monkeypatch.setattr(scrapers, "_LI_SECONDS", 2400)
    monkeypatch.setattr(scrapers, "_LI_DEPTH", 200)
    monkeypatch.setattr(scrapers, "_LI_LIST_LIMIT", 800)


def _refuse_three_in_eight(fake, upto=3000):
    """37.5% of the requests refused, spread like the production reads since 28 November."""
    fake.answers.update({n: (429, "") for n in range(1, upto) if n % 8 in (2, 5, 7)})


def _switch(monkeypatch, on):
    if on:
        monkeypatch.delenv("JOBHUNTER_LINKEDIN_SHARE", raising=False)
    else:
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", "off")


def _write_marks(tmp_path, rows):
    (tmp_path / "search_marks.json").write_text(json.dumps(rows), encoding="utf-8")


def _list_hours(fake, words="Werkstudent"):
    return {c[3] for c in fake.calls if c[:2] == (words, NRW)}


# -- (a) a read with refusals on 37% of its requests ----------------------------------
class TestARefusedRead:
    def _read(self, lane, monkeypatch, on):
        fake = FakeLinkedIn()
        for words in LISTS:
            fake.set(words, NRW, 300)
        for words in QUERIES:
            fake.set(words, "Germany", 35)              # four requests each
        _refuse_three_in_eight(fake)
        l = lane(fake=fake, pools=(), nrw_only=LISTS, queries=QUERIES)
        _live_settings(monkeypatch)
        _switch(monkeypatch, on)
        l.run()
        return l, fake

    @staticmethod
    def _keyword_calls(fake):
        return [c for c in fake.calls if c[0] in QUERIES]

    # 2026-12-04: no half share any more. The lists go first as before 1 December,
    # and what they cannot read is kept and said instead of being dropped.
    def test_a_refused_read_reads_the_lists_first_and_keeps_what_they_could_not_read(self, lane, monkeypatch):
        old_lane, old = self._read(lane, monkeypatch, on=False)
        old_clock, old_requests = old_lane.clock[0], len(old.calls)
        new_lane, new = self._read(lane, monkeypatch, on=True)
        refused = sum(1 for n in range(1, len(new.calls) + 1) if n % 8 in (2, 5, 7))
        assert 0.33 < refused / len(new.calls) < 0.42
        assert len(new.calls) <= old_requests and new_lane.clock[0] <= old_clock
        assert self._keyword_calls(old) == self._keyword_calls(new) == []    # two lists of 300 eat the read
        r = scrapers.LINKEDIN_REPORT
        cut = {name for name, pool in r["pools"].items() if pool["status"] not in scrapers._LI_DONE}
        assert cut and set(r["lists_given_up_h"]) == cut                # every list cut short gave its rest up
        assert {e["state"] for name in cut for e in r["owed"][name]} == {"open"}    # ... to be read again

    def test_the_lists_take_what_they_need_and_the_keyword_searches_the_rest(self, lane, monkeypatch):
        self._read(lane, monkeypatch, on=True)
        r = scrapers.LINKEDIN_REPORT
        assert r["parts"]["keyword"]["answered"] == 0
        assert r["parts"]["lists"]["answered"] == r["requests"] - r["refusals"]

    def test_the_named_settings(self):
        assert scrapers._LI_LIST_RESTART_CARDS == 50 and scrapers._LI_TURNS_KEPT == 10
        assert not hasattr(scrapers, "_LI_SEARCH_SHARE")         # the half share is gone (2026-12-04)


# -- the order of the requests --------------------------------------------------------
class TestTheOrder:
    # 2026-12-04: the lists' new hours go first again (no turns with the keyword
    # searches), as with the switch off.
    def test_the_list_goes_first_then_the_keyword_searches(self, lane):
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 25)
        fake.set("Search A", "Germany", 25)
        fake.set("Search B", "Germany", 5)
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A", "Search B"))
        l.run()
        assert [c[:3] for c in fake.calls] == [
            ("Werkstudent", NRW, 0), ("Werkstudent", NRW, 10), ("Werkstudent", NRW, 20),
            ("Search A", "Germany", 0), ("Search A", "Germany", 10), ("Search A", "Germany", 20),
            ("Search B", "Germany", 0)]

    def test_the_plan_of_the_old_order_test_is_read_in_that_order(self, lane):
        # The same plan as test_full_daily_sweep's order test: NRW lists, then the
        # list for all of Germany, then the keyword searches one at a time.
        l = lane(fake=FakeLinkedIn(default=12), nrw_only=("Junior",),
                 queries=("Werkstudent Data Science", "Junior Data Scientist Germany"))
        jobs = l.run()
        assert [c[:3] for c in l.fake.calls] == [
            ("Werkstudent", NRW, 0), ("Junior", NRW, 0), ("Werkstudent", NRW, 10), ("Junior", NRW, 10),
            ("Werkstudent", "Germany", 0), ("Werkstudent", "Germany", 10),
            ("Werkstudent Data Science", "Germany", 0), ("Werkstudent Data Science", "Germany", 10),
            ("Junior Data Scientist Germany", "Germany", 0), ("Junior Data Scientist Germany", "Germany", 10),
        ]
        assert len(jobs) == 5 * 12

    def test_two_lists_go_on_page_by_page_across_each_other_first(self, lane):
        fake = FakeLinkedIn()
        for words in LISTS:
            fake.set(words, NRW, 15)
        fake.set("Search A", "Germany", 25)
        l = lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",))
        l.run()
        assert [c[:3] for c in fake.calls] == [
            ("Werkstudent", NRW, 0), ("Praktikum", NRW, 0), ("Werkstudent", NRW, 10), ("Praktikum", NRW, 10),
            ("Search A", "Germany", 0), ("Search A", "Germany", 10), ("Search A", "Germany", 20)]

    def test_a_refused_request_of_the_only_open_list_is_asked_again_after_the_wait(self, lane):
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 25)
        fake.set("Search A", "Germany", 25)
        fake.answers[2] = (429, "")
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A",))
        l.run()
        assert [c[:3] for c in fake.calls[:4]] == [
            ("Werkstudent", NRW, 0), ("Werkstudent", NRW, 10), ("Werkstudent", NRW, 10),
            ("Werkstudent", NRW, 20)]
        assert l.sleeps[1] == 60

    # 2026-12-04: after a refusal the other list goes first with the switch on too
    # (a check of 4 December: asked again for the same list, the refused request
    # came one pause sooner than before).
    @pytest.mark.parametrize("on,order", [
        (True, ["Werkstudent", "Praktikum", "Werkstudent", "Praktikum", "Werkstudent"]),
        (False, ["Werkstudent", "Praktikum", "Werkstudent", "Praktikum", "Werkstudent"]),   # as before
    ])
    def test_a_refused_request_of_a_list_lets_the_other_list_go_first(self, lane, monkeypatch, on, order):
        fake = FakeLinkedIn()
        for words in LISTS:
            fake.set(words, NRW, 50)
        fake.answers[1] = (429, "")
        l = lane(fake=fake, pools=(), nrw_only=LISTS)
        _switch(monkeypatch, on)
        l.run()
        assert [c[0] for c in fake.calls[:5]] == order
        assert [c[2] for c in fake.calls[:2]] == [0, 0]

    def test_the_switch_brings_back_lists_first(self, lane, monkeypatch):
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 25)
        fake.set("Search A", "Germany", 25)
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A",))
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", "off")
        l.run()
        assert [c[:3] for c in fake.calls] == [
            ("Werkstudent", NRW, 0), ("Werkstudent", NRW, 10), ("Werkstudent", NRW, 20),
            ("Search A", "Germany", 0), ("Search A", "Germany", 10), ("Search A", "Germany", 20)]
        assert scrapers.LINKEDIN_REPORT["switch"] == "off"

    @pytest.mark.parametrize("value,on", [("", True), ("on", True), ("off", False), (" Off ", False),
                                          ("legacy", True)])
    def test_only_the_word_off_switches_it_off(self, monkeypatch, value, on):
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", value)
        assert scrapers.linkedin_share_on() is on

    def test_a_posting_a_list_and_a_keyword_search_both_meet_keeps_the_lists_name(self, lane, monkeypatch):
        # A posting the list meets carries its name (main._board_standing: new on a
        # read board), also when a keyword search meets it too. Since 2026-12-04 the
        # list meets it first again.
        fake = FakeLinkedIn()
        shared, other = (880000001, "Werkstudent Data Science"), (880000002, "Werkstudent Marketing")
        fake.set("Werkstudent", NRW, [(880000100 + i, f"Werkstudent Data {i}") for i in range(10)]
                 + [shared, other] + [(880000200 + i, f"Werkstudent IT {i}") for i in range(3)])
        fake.set("Search A", "Germany", [shared, other] + [(880000300 + i, f"Data job {i}") for i in range(8)])
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A",))
        monkeypatch.setattr(scrapers, "TITLE_IS_TECH", lambda title: "marketing" not in title.lower())
        jobs = {j["url"].rsplit("/", 1)[1]: j for j in l.run()}
        assert [c[:3] for c in fake.calls][:3] == [("Werkstudent", NRW, 0), ("Werkstudent", NRW, 10),
                                                   ("Search A", "Germany", 0)]
        assert jobs["880000001"]["_board"] == "linkedin|nrw|werkstudent"
        assert "_board" not in jobs["880000002"]                 # the list would have left it out
        assert jobs["880000300"].get("_board") is None


# -- (b) a list that cannot be finished ----------------------------------------------
class TestAListThatCannotBeFinished:
    def _lane(self, lane, monkeypatch, size=600, **kw):
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, size)
        for words in QUERIES[:3]:
            fake.set(words, "Germany", 400)             # each stops at the depth (50 here): five requests
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=QUERIES[:3], **kw)
        return l, fake

    # 2026-12-04: the list goes first, so 100 s (26 requests) cut it short by time
    # before the fixture's limit of 400; "lists_given_up_h" says what a read gives
    # up itself (this fake answers 600 cards for any window, so every read does).
    def test_a_list_cut_short_does_not_ask_for_a_longer_window_in_the_next_read(self, lane, monkeypatch):
        l, fake = self._lane(lane, monkeypatch)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 100)       # 4 s a request: 26 requests
        l.run(now=NOW, save=True)
        pool = scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]
        assert pool["status"] == "time" and pool["read"] >= scrapers._LI_LIST_RESTART_CARDS
        assert pool["hours"] == 24
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {"nrw|werkstudent": 24}
        l.run(now=NOW + timedelta(hours=3, minutes=30), save=True)
        # the hours since the read before, as if it had been read to its end
        assert _list_hours(fake) == {4 + sweep.SLACK_HOURS}
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {"nrw|werkstudent": 6}

    def test_with_the_switch_off_the_window_grows_as_before(self, lane, monkeypatch):
        l, fake = self._lane(lane, monkeypatch)
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", "off")
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 200)
        l.run(now=NOW, save=True)
        l.run(now=NOW + timedelta(hours=3, minutes=30), save=True)
        assert _list_hours(fake) == {28 + sweep.SLACK_HOURS}    # 24 h unread before, 3.5 h since
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {}

    # 2026-12-04: 100 s and a refusal from request 21, so that the list read first
    # is cut short before the fixture's limit of 400; the next read reads its new
    # hours, then the 24 hours it gave up, from one page before where it stopped.
    @pytest.mark.parametrize("how", ["time", "refused"])
    def test_a_read_that_ends_by_time_or_by_refusals_starts_the_list_afresh(self, lane, monkeypatch, tmp_path, how):
        l, fake = self._lane(lane, monkeypatch)
        if how == "time":
            monkeypatch.setattr(scrapers, "_LI_SECONDS", 100)
        else:
            fake.refuse_from = 21
        l.run(now=NOW, save=True)
        assert scrapers.LINKEDIN_REPORT["halt"] == how
        assert scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]["status"] == how
        mark = _saved(tmp_path)["linkedin|nrw|werkstudent"]
        assert mark["from"] == _iso(NOW)
        assert mark["covered"] == _iso(NOW - timedelta(hours=24))     # never read to its end
        read = mark["owed"][0]["read"]
        fake.refuse_from = None
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 1200)
        l.run(now=NOW + timedelta(hours=5), save=True)
        assert _list_hours(fake) == {5 + sweep.SLACK_HOURS, 24 + 5 + sweep.SLACK_HOURS}
        assert [c[2] for c in fake.calls if c[3] == 24 + 5 + sweep.SLACK_HOURS][0] == read - 10

    def test_a_list_refused_before_its_first_page_keeps_its_stretch(self, lane, monkeypatch, tmp_path):
        # Nothing of it was read, so nothing would be read twice.
        l, fake = self._lane(lane, monkeypatch)
        fake.refuse_from = 1
        l.run(now=NOW, save=True)
        assert scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]["read"] == 0
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {}
        fake.refuse_from = None
        l.run(now=NOW + timedelta(hours=3, minutes=30), save=True)
        assert _list_hours(fake) == {28 + sweep.SLACK_HOURS}
        # 2026-12-04: what a read gives up itself; this one met the fixture's limit of 400
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {"nrw|werkstudent": 28 + sweep.SLACK_HOURS}

    @pytest.mark.parametrize("answered,starts_afresh", [(4, False), (5, True)])
    def test_a_list_read_only_a_little_keeps_its_stretch(self, lane, monkeypatch, answered, starts_afresh):
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 600)
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",))
        fake.refuse_from = answered + 1                 # pages of ten, then LinkedIn refuses
        l.run(now=NOW, save=True)
        assert scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]["read"] == answered * 10
        fake.refuse_from = None
        l.run(now=NOW + timedelta(hours=3, minutes=30), save=True)
        # 2026-12-04: started afresh, the 24 hours it gave up are read again as well
        assert _list_hours(fake) == ({4 + sweep.SLACK_HOURS, 28 + sweep.SLACK_HOURS} if starts_afresh
                                     else {28 + sweep.SLACK_HOURS})

    def test_a_read_that_reads_nothing_in_between_keeps_the_point_to_start_from(self, lane, monkeypatch):
        l, fake = self._lane(lane, monkeypatch)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 200)
        l.run(now=NOW, save=True)                       # read in part: start afresh from NOW
        fake.refuse_from = 1
        l.run(now=NOW + timedelta(hours=3, minutes=30), save=True)   # refused throughout
        fake.refuse_from = None
        l.run(now=NOW + timedelta(hours=7), save=True)
        # since NOW: the refused read read nothing; and since 2026-12-04 the 24 hours
        # given up at NOW are read again (from their start, slack included)
        assert _list_hours(fake) == {7 + sweep.SLACK_HOURS, 24 + 7 + sweep.SLACK_HOURS}

    def test_a_list_read_to_its_end_afterwards_counts_from_that_read(self, lane, monkeypatch, tmp_path):
        l, fake = self._lane(lane, monkeypatch)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 200)
        l.run(now=NOW, save=True)
        fake.set("Werkstudent", NRW, 30)
        l.run(now=NOW + timedelta(hours=3, minutes=30), save=True)
        assert scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]["status"] == "end"
        mark = _saved(tmp_path)["linkedin|nrw|werkstudent"]
        assert mark["covered"] == mark["from"] == _iso(NOW + timedelta(hours=3, minutes=30))
        l.run(now=NOW + timedelta(hours=7))
        assert _list_hours(fake) == {4 + sweep.SLACK_HOURS}

    def test_a_list_longer_than_planned_starts_afresh_too(self, lane, monkeypatch):
        l, fake = self._lane(lane, monkeypatch, size=1200)
        l.run(now=NOW, save=True)
        assert scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]["status"] == "long"
        l.run(now=NOW + timedelta(hours=8), save=True)
        assert _list_hours(fake) == {8 + sweep.SLACK_HOURS, 24 + 8 + sweep.SLACK_HOURS}   # and what it gave up

    def test_a_keyword_search_keeps_its_stretch_and_reads_its_newest_results_first(self, lane, monkeypatch,
                                                                                   tmp_path):
        # A keyword search cut short gives nothing up. Since 2026-12-04 the next read
        # first reads its newest results, for the hours since it was cut short; this
        # fake answers every result for any window, so they reach the depth and the
        # older part cannot be stitched on (test_fixes_1204_linkedin.py has a LinkedIn
        # whose windows count back from the moment of the request).
        fake = FakeLinkedIn()
        fake.set("Search A", "Germany", 400)
        l = lane(fake=fake, pools=(), queries=("Search A",))
        monkeypatch.setattr(scrapers, "_LI_DEPTH", 200)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 40)
        l.run(now=NOW, save=True)
        assert "from" not in _saved(tmp_path)["linkedin|q|search a"]
        assert _saved(tmp_path)["linkedin|q|search a"]["pass"]["read"] == 110
        l.run(now=NOW + timedelta(hours=5))
        assert {c[3] for c in fake.calls} == {5 + sweep.SLACK_HOURS}
        assert fake.starts("Search A")[0] == 0


# -- the first read after the change, with the marks file of before -------------------
class TestTheFirstReadAfterTheChange:
    def test_an_old_marks_file_asks_the_lists_only_since_their_last_read(self, lane, tmp_path):
        before = {"covered": _iso(NOW - timedelta(hours=27)), "asked": _iso(NOW - timedelta(hours=3, minutes=30))}
        long_ago = {"covered": _iso(NOW - timedelta(hours=300)), "asked": before["asked"]}
        _write_marks(tmp_path, {"linkedin|nrw|werkstudent": before, "linkedin|nrw|praktikum": before,
                                "linkedin|q|junior data scientist germany": long_ago,
                                "linkedin|q|praktikum data science": long_ago})
        fake = FakeLinkedIn(default=3)
        l = lane(fake=fake, pools=(), nrw_only=LISTS,
                 queries=("Junior Data Scientist Germany", "Praktikum Data Science"))
        l.run(now=NOW, save=True)
        hours = {}
        for c in fake.calls:
            hours.setdefault(c[0], c[3])                                     # the first request of each
        assert hours["Werkstudent"] == hours["Praktikum"] == 4 + sweep.SLACK_HOURS
        assert hours["Junior Data Scientist Germany"] == 48                  # unchanged
        assert hours["Praktikum Data Science"] == 168                        # unchanged (an internship)
        # 2026-12-04: what the old marks leave unread (from 29 hours before to the old
        # read 3.5 hours before) is kept, said and read again from its start
        assert {c[3] for c in fake.calls if c[0] in LISTS} == {4 + sweep.SLACK_HOURS, 29 + sweep.SLACK_HOURS}
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {"nrw|werkstudent": 26, "nrw|praktikum": 26}
        saved = _saved(tmp_path)
        assert saved["linkedin|nrw|werkstudent"]["covered"] == saved["linkedin|nrw|werkstudent"]["from"] == _iso(NOW)
        assert "from" not in saved["linkedin|q|junior data scientist germany"]

    def test_an_old_mark_whose_last_read_ended_the_list_is_read_as_before(self, lane, tmp_path):
        done = {"covered": _iso(NOW - timedelta(hours=5)), "asked": _iso(NOW - timedelta(hours=5))}
        _write_marks(tmp_path, {"linkedin|nrw|werkstudent": done})
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=("Werkstudent",)).run(now=NOW)
        assert _list_hours(fake) == {5 + sweep.SLACK_HOURS}
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {}

    def test_a_mark_asked_at_this_runs_start_is_no_read_before_it(self, lane, tmp_path):
        _marks(tmp_path, linkedin__nrw__werkstudent=17)                     # asked == NOW
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=("Werkstudent",)).run(now=NOW)
        assert _list_hours(fake) == {17 + sweep.SLACK_HOURS}


# -- (c) without refusals, as complete as before -----------------------------------------
class TestWithoutRefusals:
    def _read(self, lane, monkeypatch, on, seconds=2400, more=100):
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 250)               # an afternoon: 17:00 read, median 246 a list
        fake.set("Praktikum", NRW, 300)
        queries = QUERIES + tuple(f"Werkstudent Data {i}" for i in range(more))
        for i, words in enumerate(queries):
            fake.set(words, "Germany", 40 + (i * 37) % 200)
        l = lane(fake=fake, pools=(), nrw_only=LISTS, queries=queries)
        _live_settings(monkeypatch)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", seconds)
        _switch(monkeypatch, on)
        jobs = l.run()
        return {j["url"] for j in jobs}, dict(scrapers.LINKEDIN_REPORT), sweep.outcomes()

    def test_a_read_that_ends_by_time_finds_what_the_old_order_found(self, lane, monkeypatch):
        old_urls, old, old_rows = self._read(lane, monkeypatch, on=False)
        new_urls, new, new_rows = self._read(lane, monkeypatch, on=True)
        assert old["halt"] == new["halt"] == "time" and old["requests"] == new["requests"]
        assert new_urls >= old_urls
        assert new["done"] >= old["done"]
        assert {k: v["complete"] for k, v in new_rows.items()} == {k: v["complete"] for k, v in old_rows.items()}
        assert {p["status"] for p in new["pools"].values()} == {"end"}

    def test_two_reads_find_at_least_what_the_old_order_found_and_finish_at_least_as_much(self, lane,
                                                                                         monkeypatch, tmp_path):
        # The first read ends by time inside a keyword search; the second goes on
        # with it instead of reading its first pages again. Since 2026-12-04 it reads
        # that search's newest results first, which needs a LinkedIn whose windows
        # count back from the moment of the request (this file's fake answers every
        # result for any window).
        from test_fixes_1204_linkedin import Pipeline, Timed
        found, finished = {}, {}
        for on in (False, True):
            for name in ("search_marks.json", "linkedin_inbox.jsonl"):
                (tmp_path / name).unlink(missing_ok=True)
            timed = Timed()
            begin, end = NOW - timedelta(hours=24), NOW + timedelta(hours=4)
            timed.add("Werkstudent", NRW, 250, begin, end)
            timed.add("Praktikum", NRW, 300, begin, end)
            queries = QUERIES + tuple(f"Werkstudent Data {i}" for i in range(100))
            for i, words in enumerate(queries):
                timed.add(words, "Germany", 40 + (i * 37) % 200, begin, end)
            p = Pipeline(lane, monkeypatch, tmp_path, timed, real_texts=False, pools=(), nrw_only=LISTS,
                         queries=queries)
            _live_settings(monkeypatch)
            monkeypatch.setattr(scrapers, "_LI_SECONDS", 900)
            _switch(monkeypatch, on)
            found[on] = set()
            for n in range(2):
                found[on] |= {j["url"] for j in p.email(NOW + n * timedelta(hours=3, minutes=30))[0]}
                assert scrapers.LINKEDIN_REPORT["halt"] == "time" and scrapers.LINKEDIN_REPORT["refusals"] == 0
            # read to its end in one of the two reads: marked at the start of the first or later
            finished[on] = {k for k, v in _saved(tmp_path).items()
                            if k.startswith("linkedin|q|") and v["covered"] >= _iso(NOW)}
            if on:
                assert scrapers.LINKEDIN_REPORT["parts"]["keyword"]["continued"] == 1
        assert found[True] >= found[False]
        assert finished[True] >= finished[False]

    def test_a_read_with_time_to_spare_reads_everything(self, lane, monkeypatch):
        old_urls, old, _ = self._read(lane, monkeypatch, on=False, seconds=10 ** 6, more=12)
        new_urls, new, _ = self._read(lane, monkeypatch, on=True, seconds=10 ** 6, more=12)
        assert new_urls == old_urls and new["cut_short"] == old["cut_short"] == 0


# -- (d) the pace and the waits ------------------------------------------------------------
class TestThePaceAndTheWaits:
    def test_the_pauses_and_the_waits_are_the_same_as_before(self, lane, monkeypatch):
        runs = []
        for on in (False, True):
            fake = FakeLinkedIn()
            for words in LISTS:
                fake.set(words, NRW, 300)
            for words in QUERIES:
                fake.set(words, "Germany", 125)
            _refuse_three_in_eight(fake)
            fake.answers.update({30: (429, ""), 32: (429, "")})      # with 29 and 31: four waits in a row
            l = lane(fake=fake, pools=(), nrw_only=LISTS, queries=QUERIES)
            _live_settings(monkeypatch)
            _switch(monkeypatch, on)
            l.run()
            runs.append((list(l.sleeps), [kw["linkedin_pause"] for kw in l.describe_settings]))
        (old_sleeps, old_texts), (new_sleeps, new_texts) = runs
        # 2026-12-04: a job page waits at least as long as a search request of the
        # read took on average (test_fixes_1204_linkedin.py); this fixture does not
        # sleep the texts' pauses, so the read with the switch on can stop sooner,
        # when such a pause would end past its time. As far as it goes, its pauses and
        # waits are those of the switch off.
        assert new_sleeps == old_sleeps[:len(new_sleeps)]
        assert {60, 120, 240} <= set(new_sleeps) and min(new_sleeps) == 3.0
        # the job texts still wait at least as long as the pages
        assert new_texts and min(new_texts) >= 3.0 and set(old_texts) <= set(old_sleeps)

    def test_the_settings_are_unchanged(self):
        assert (scrapers._LI_PACE, scrapers._LI_WAITS, scrapers._LI_GIVE_UP_AFTER) == (3.0, (60, 120, 240), 4)
        assert (scrapers._LI_SLOWER, scrapers._LI_PACE_MAX, scrapers._LI_EASE_AFTER) == (1.5, 12.0, 20)
        assert scrapers._LI_SECONDS == 2400 and scrapers._LI_PAGE_SIZE == 10


# -- the report -----------------------------------------------------------------------------
OLD_KEYS = {"searches", "done", "cut_short", "halt", "per_search", "reasons", "requests", "refusals", "waited_s",
            "cards", "kept", "known", "pool_cards_left_out", "described", "unreadable_pages", "cards_unread",
            "seconds", "recorded", "pace_top", "pace_end", "eased", "waiting", "inbox_unreadable", "texts_left",
            "pools"}


class TestTheReport:
    def _refused_read(self, lane, monkeypatch):
        fake = FakeLinkedIn()
        for words in LISTS:
            fake.set(words, NRW, 300)
        for words in QUERIES:
            fake.set(words, "Germany", 35)
        _refuse_three_in_eight(fake)
        l = lane(fake=fake, pools=(), nrw_only=LISTS, queries=QUERIES)
        _live_settings(monkeypatch)
        l.run()
        return fake

    def test_every_key_stays_and_the_parts_add_up(self, lane, monkeypatch):
        fake = self._refused_read(lane, monkeypatch)
        r = scrapers.LINKEDIN_REPORT
        assert OLD_KEYS <= set(r)
        lists, again, keyword = r["parts"]["lists"], r["parts"]["again"], r["parts"]["keyword"]
        assert lists["requests"] + again["requests"] + keyword["requests"] == r["requests"] == len(fake.calls)
        assert lists["refused"] + again["refused"] + keyword["refused"] == r["refusals"]
        assert lists["answered"] + again["answered"] + keyword["answered"] == r["requests"] - r["refusals"]
        assert lists["cards"] + again["cards"] + keyword["cards"] == r["cards"]
        assert (lists["searches"], keyword["searches"]) == (2, len(QUERIES))
        read = [k for k, v in r["per_search"].items() if k.startswith("q|") and v[0]]
        assert keyword["turns"] == len(read)
        assert keyword["done"] == sum(1 for q in QUERIES if 30 in fake.starts(q))
        # 2026-12-04: the lists go first; the parts above add up whatever they got
        assert lists["turns"] == 2
        assert lists["done"] == sum(1 for p in r["pools"].values() if p["status"] in scrapers._LI_DONE)
        assert r["switch"] == "on" and again["searches"] == 0

    def test_the_run_statistics_carry_them(self, lane, monkeypatch):
        self._refused_read(lane, monkeypatch)
        stats = main._linkedin_lane_stats()
        assert {"parts", "switch", "lists_given_up_h", "owed", "texts", "only_here", "unread_h"} <= set(stats)

    def test_the_log_says_what_each_part_got(self, lane, monkeypatch, capsys):
        self._refused_read(lane, monkeypatch)
        out = capsys.readouterr().out
        keyword = scrapers.LINKEDIN_REPORT["parts"]["keyword"]
        assert f"{keyword['turns']} of {len(QUERIES)} got a turn, {keyword['done']} read as far as planned" in out


# -- the warning ------------------------------------------------------------------------------
class TestTheWarning:
    # 2026-12-04: what a list could not reach is kept and asked for again while it
    # is fresh; the email says the hours, the span and the postings read.
    def test_lists_cut_short_say_which_hours_they_could_not_read_and_that_they_are_asked_again(self, lane,
                                                                                              monkeypatch):
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 600)
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A",))
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 100)       # 26 requests, under the fixture's 400 cards
        l.run()
        (warning,) = [w for w in scrapers.linkedin_lane_warnings() if "full lists" in w]
        read = scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]["read"]
        assert "could not read all their hours: 'Werkstudent' 24 hours" in warning
        assert f"{read} postings of them read" in warning
        assert "asked for again while they are fresh" in warning
        assert "this run gave the full lists' new hours" in scrapers.linkedin_lane_note()

    # 2026-12-04: the sentence counts the keyword searches not read as far as planned
    # within the freshness rule's hours (no "longest" past those); the split of the
    # read is in the note.
    def test_keyword_searches_unread_for_long_are_counted_against_the_freshness_rule(self, lane, tmp_path):
        _marks(tmp_path, **{"linkedin__q__search a": 60, "linkedin__q__search b": 70})
        fake = FakeLinkedIn(default=3)
        fake.refuse_from = 2
        lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A", "Search B")).run()
        (warning,) = scrapers.linkedin_lane_warnings()
        assert "2 of 2 keyword searches were not read as far as planned in the last 48 hours" in warning
        assert "0 were read in the last day" in warning and "longest" not in warning
        assert ("the full lists' new hours 1 of 1 answered requests, the keyword searches 0: 0 of 2 got a turn"
                in scrapers.linkedin_lane_note())

    def test_the_nrw_keyword_searches_are_not_counted_as_full_lists(self, lane, monkeypatch, tmp_path):
        # The warning said "108 searches (7 of them full lists)" in every email run:
        # the seven were the part-time keyword searches with NRW as location.
        _marks(tmp_path, **{"linkedin__nrwq__teilzeit data": 60})
        fake = FakeLinkedIn(default=3)
        fake.refuse_from = 1
        l = lane(fake=fake, pools=())
        monkeypatch.setattr(scrapers, "_LI_NRW_QUERIES", ("Teilzeit Data",))
        l.run()
        (warning,) = scrapers.linkedin_lane_warnings()
        assert "1 of 1 keyword searches were not read" in warning           # 2026-12-04 wording

    def test_with_the_switch_off_a_list_cut_short_is_an_overdue_search_as_before(self, lane, monkeypatch, tmp_path):
        _marks(tmp_path, linkedin__nrw__werkstudent=60)
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 600)
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",))
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", "off")
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 40)
        l.run()
        (warning,) = scrapers.linkedin_lane_warnings()
        assert "1 searches (1 of them full lists)" in warning and "not asked again" not in warning
        assert "keyword searches" not in warning


# -- a LinkedIn-only read between the email runs --------------------------------------------
class TestALinkedInOnlyRead:
    def test_it_splits_the_same_way_and_keeps_where_the_list_starts_next(self, lane, monkeypatch, tmp_path):
        monkeypatch.setattr(sweep, "_now", lambda: NOW)
        monkeypatch.setattr(li_inbox, "_now", lambda: NOW)
        monkeypatch.setattr(main, "_LINKEDIN_READS_FILE", str(tmp_path / "linkedin_reads.jsonl"))
        monkeypatch.setattr(main, "load_seen", lambda: {})
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 600)
        for words in QUERIES:
            fake.set(words, "Germany", 35)
        lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=QUERIES)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 200)
        assert main.read_linkedin_only()["kept"] is not None
        (line,) = (tmp_path / "linkedin_reads.jsonl").read_text(encoding="utf-8").splitlines()
        stats = json.loads(line)["lane"]
        # 2026-12-04: the list goes first (it meets the fixture's limit of 400), the
        # keyword searches get the rest, and the hours the list gave up wait in its
        # mark until an email says them
        assert stats["switch"] == "on"
        assert stats["pools"]["nrw|werkstudent"]["status"] == "long"
        assert stats["parts"]["keyword"]["done"] >= 2
        mark = _saved(tmp_path)["linkedin|nrw|werkstudent"]
        assert mark["from"] == _iso(NOW) and mark["owed"][0]["said"] == ""


# -- the marks -------------------------------------------------------------------------------
class TestTheMarks:
    def test_only_a_search_that_says_so_gets_a_point_to_start_from(self, tmp_path):
        sweep.record("board|personio|acme", True, 24, "read")
        sweep.record("linkedin|q|search a", False, 24, "time", read=40)
        sweep.record("linkedin|nrw|werkstudent", False, 24, "time", read=200, restart=True)
        sweep.record("linkedin|nrw|praktikum", False, 24, "time", read=20, restart=False)
        sweep.save()
        saved = _saved(tmp_path)
        assert "from" not in saved["board|personio|acme"] and "from" not in saved["linkedin|q|search a"]
        assert saved["linkedin|nrw|werkstudent"]["from"] == _iso(NOW)
        assert saved["linkedin|nrw|praktikum"]["from"] == saved["linkedin|nrw|praktikum"]["covered"] \
            == _iso(NOW - timedelta(hours=24))

    def test_the_window_counts_from_the_later_of_the_two(self, tmp_path):
        _write_marks(tmp_path, {"a": {"covered": _iso(NOW - timedelta(hours=30)),
                                      "from": _iso(NOW - timedelta(hours=6)), "asked": _iso(NOW - timedelta(hours=6))},
                                "b": {"covered": _iso(NOW - timedelta(hours=6)),
                                      "from": _iso(NOW - timedelta(hours=30)), "asked": _iso(NOW - timedelta(hours=6))}})
        sweep.begin(NOW)
        assert sweep.window_hours_from("a", 24) == 6 + sweep.SLACK_HOURS
        assert sweep.window_hours_from("b", 24) == 6 + sweep.SLACK_HOURS
        assert sweep.window_hours("a", 24) == 30 + sweep.SLACK_HOURS            # unchanged
        assert sweep.window_hours_from("no mark", 9) == 9

    def test_a_point_that_cannot_be_read_falls_back_to_the_last_complete_read(self, tmp_path):
        _write_marks(tmp_path, {"a": {"covered": _iso(NOW - timedelta(hours=30)), "from": "soon",
                                      "asked": _iso(NOW - timedelta(hours=6))}})
        sweep.begin(NOW)
        assert sweep.window_hours_from("a", 24) == 30 + sweep.SLACK_HOURS

    def test_a_list_read_to_its_end_moves_both(self, tmp_path):
        sweep.record("linkedin|nrw|werkstudent", True, 7, "end", read=70, restart=True)
        sweep.save()
        mark = _saved(tmp_path)["linkedin|nrw|werkstudent"]
        assert mark["covered"] == mark["from"] == mark["asked"] == _iso(NOW)

    @settings(max_examples=200, deadline=None)
    @given(st.one_of(st.none(), st.text(max_size=30), st.integers(), st.datetimes().map(lambda d: d.isoformat())),
           st.one_of(st.none(), st.text(max_size=30), st.datetimes().map(lambda d: d.isoformat())),
           st.one_of(st.none(), st.datetimes().map(lambda d: d.isoformat())),
           st.integers(min_value=-5, max_value=400))
    def test_any_stored_value_gives_a_window_in_range(self, covered, start, asked, default):
        sweep._marks.clear()
        mark = {"covered": covered, "asked": asked}
        if start is not None:
            mark["from"] = start
        sweep._marks["k"] = mark
        hours = sweep.window_hours_from("k", default, now=NOW)
        assert isinstance(hours, int) and 1 <= hours <= sweep.MAX_HOURS


# -- every read moves the keyword searches on -------------------------------------------------
# Since 24 November every keyword search that got a turn needed its twenty pages, and
# half of a read with 37% of its requests refused is about fifteen of them.
LONG = 400                                      # at the depth of 200: twenty requests


def _reads(l, fake, count, gap=timedelta(hours=3, minutes=30)):
    """`count` reads `gap` apart, each with 37.5% of its requests refused and saved like
    a delivered run: (calls, report, pauses and waits) of each."""
    out = []
    for n in range(count):
        fake.answers.clear()
        _refuse_three_in_eight(fake)
        l.run(now=NOW + n * gap, save=True)
        out.append((list(fake.calls), dict(scrapers.LINKEDIN_REPORT), list(l.sleeps)))
    return out


class TestEveryReadMovesTheKeywordSearchesOn:
    @staticmethod
    def _lane(lane, monkeypatch, on=True):
        fake = FakeLinkedIn()
        for words in LISTS:
            fake.set(words, NRW, 300)
        for words in QUERIES:
            fake.set(words, "Germany", LONG)
        l = lane(fake=fake, pools=(), nrw_only=LISTS, queries=QUERIES)
        _live_settings(monkeypatch)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 1440)     # 50 requests, 31 answered
        _switch(monkeypatch, on)
        return l, fake

    # 2026-12-04: the half share is gone. Lists that need every read (this fake
    # answers 300 cards for any window) take it, as before 1 December, and every
    # hour they give up is kept to be read again and said in the email.
    def test_lists_that_need_every_read_take_it_and_keep_what_they_give_up(self, lane, monkeypatch, tmp_path):
        reads = _reads(*self._lane(lane, monkeypatch), 6)
        assert [r["parts"]["keyword"]["answered"] for _, r, _ in reads] == [0] * 6
        assert all(set(r["lists_given_up_h"]) == {"nrw|werkstudent", "nrw|praktikum"} for _, r, _ in reads)
        owed = _saved(tmp_path)["linkedin|nrw|werkstudent"]["owed"]
        assert len(owed) == 6 and {e["state"] for e in owed} == {"open"} and {e["said"] for e in owed} == {"open"}

    def test_the_hours_given_up_read_after_read_leave_no_hour_out(self, lane, monkeypatch, tmp_path):
        # each read gives up its window: from where the read before started, less the
        # slack, to its own start
        _reads(*self._lane(lane, monkeypatch), 6)
        owed = _saved(tmp_path)["linkedin|nrw|werkstudent"]["owed"]
        assert all(owed[i]["since"] <= owed[i - 1]["until"] for i in range(1, len(owed)))

    def test_the_lists_ask_for_the_hours_since_the_read_before_every_time(self, lane, monkeypatch):
        reads = _reads(*self._lane(lane, monkeypatch), 6)
        assert [{c[3] for c in calls if c[0] in LISTS} for calls, _, _ in reads] == \
            [{24}] + [{4 + sweep.SLACK_HOURS}] * 5
        assert all(r["pools"][name]["read"] >= 70 for _, r, _ in reads for name in r["pools"])

    def test_with_the_switch_off_the_lists_take_every_read_and_their_window_grows(self, lane, monkeypatch):
        reads = _reads(*self._lane(lane, monkeypatch, on=False), 4)
        assert not [c for calls, _, _ in reads for c in calls if c[0] in QUERIES]
        assert [{c[3] for c in calls if c[0] in LISTS} for calls, _, _ in reads] == [{24}, {30}, {33}, {37}]

    def test_the_pauses_and_the_waits_are_those_of_the_lists_first(self, lane, monkeypatch):
        reads = _reads(*self._lane(lane, monkeypatch), 3)
        l, fake = self._lane(lane, monkeypatch, on=False)
        _refuse_three_in_eight(fake)
        l.run(now=NOW)                                          # not saved: the marks stay as they are
        assert all(sleeps == l.sleeps for _, _, sleeps in reads)
        assert min(l.sleeps) == scrapers._LI_PACE == 3.0 and set(l.sleeps) & {60, 120, 240} == {60}


# -- how a keyword search goes on ---------------------------------------------------------------
class TestAKeywordSearchGoesOn:
    @staticmethod
    def _lane(lane, monkeypatch, queries=("Search A",)):
        fake = FakeLinkedIn()
        for words in queries:
            fake.set(words, "Germany", LONG)
        l = lane(fake=fake, pools=(), queries=queries)
        monkeypatch.setattr(scrapers, "_LI_DEPTH", 200)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 40)       # 4 s a request: eleven pages
        return l, fake

    # 2026-12-04: the read that goes on first reads the search's newest results, for
    # the hours since the reading began. This fake answers every result for any
    # window, so they reach the depth; then more postings than the depth may have
    # come in above the point, the older part is not stitched on and the search does
    # not count as read (test_fixes_1204_linkedin.py reads both parts with a
    # LinkedIn whose windows count back from the moment of the request).
    def test_its_newest_results_first_and_not_counted_when_they_reach_the_depth(self, lane, monkeypatch,
                                                                                tmp_path, capsys):
        l, fake = self._lane(lane, monkeypatch)
        l.run(now=NOW, save=True)
        assert fake.starts("Search A") == list(range(0, 110, 10))
        mark = _saved(tmp_path)["linkedin|q|search a"]
        assert mark["pass"] == {"read": 110, "began": _iso(NOW), "since": _iso(NOW - timedelta(hours=24))}
        assert mark["covered"] == _iso(NOW - timedelta(hours=24))   # not read to its end
        capsys.readouterr()
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 2400)
        l.run(now=NOW + timedelta(hours=5), save=True)
        assert fake.starts("Search A") == list(range(0, 200, 10))     # its newest results, to the depth
        assert {c[3] for c in fake.calls} == {5 + sweep.SLACK_HOURS}
        keyword = scrapers.LINKEDIN_REPORT["parts"]["keyword"]
        assert (keyword["continued"], keyword["done"]) == (1, 0)
        assert "1 went on where an earlier read stopped" in capsys.readouterr().out
        mark = _saved(tmp_path)["linkedin|q|search a"]
        assert mark["covered"] == _iso(NOW - timedelta(hours=24)) and "pass" not in mark
        assert mark["looked"] == _iso(NOW + timedelta(hours=5))
        l.run(now=NOW + timedelta(hours=9))
        assert fake.starts("Search A")[0] == 0 and {c[3] for c in fake.calls} == {33 + sweep.SLACK_HOURS}

    def test_a_reading_begun_too_long_ago_starts_again_from_the_first_page(self, lane, monkeypatch):
        l, fake = self._lane(lane, monkeypatch)
        l.run(now=NOW, save=True)
        l.run(now=NOW + timedelta(hours=scrapers._LI_RESUME_HOURS + 1))
        assert fake.starts("Search A")[0] == 0
        assert {c[3] for c in fake.calls} == {24 + 17 + sweep.SLACK_HOURS}
        assert scrapers.LINKEDIN_REPORT["parts"]["keyword"]["continued"] == 0

    def test_a_read_that_reads_none_of_it_leaves_the_point_where_it_was(self, lane, monkeypatch, tmp_path):
        l, fake = self._lane(lane, monkeypatch)
        l.run(now=NOW, save=True)
        before = _saved(tmp_path)["linkedin|q|search a"]["pass"]
        fake.refuse_from = 1
        l.run(now=NOW + timedelta(hours=3), save=True)
        assert _saved(tmp_path)["linkedin|q|search a"]["pass"] == before
        fake.refuse_from = None
        l.run(now=NOW + timedelta(hours=6))
        assert fake.starts("Search A")[0] == 0                  # its newest results first (2026-12-04)
        assert scrapers.LINKEDIN_REPORT["parts"]["keyword"]["continued"] == 1

    def test_a_search_that_goes_on_comes_first(self, lane, monkeypatch, tmp_path):
        _write_marks(tmp_path, {
            "linkedin|q|search a": {"covered": _iso(NOW - timedelta(hours=30)), "asked": _iso(NOW - timedelta(hours=4)),
                                    "pass": {"read": 60, "began": _iso(NOW - timedelta(hours=4)),
                                             "since": _iso(NOW - timedelta(hours=52))}},
            "linkedin|q|search b": {"covered": _iso(NOW - timedelta(hours=40)), "asked": _iso(NOW - timedelta(hours=4))}})
        l, fake = self._lane(lane, monkeypatch, queries=("Search B", "Search A"))
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 2400)
        l.run(now=NOW)
        # 2026-12-04: its newest results first (four hours, the slack), to the depth here
        assert fake.calls[0] == ("Search A", "Germany", 0, 4 + sweep.SLACK_HOURS)
        assert [c[0] for c in fake.calls].index("Search B") == 20
        assert {c[3] for c in fake.calls if c[0] == "Search B"} == {40 + sweep.SLACK_HOURS}

    def test_with_the_switch_off_it_starts_from_the_first_page_as_before(self, lane, monkeypatch, tmp_path):
        l, fake = self._lane(lane, monkeypatch)
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", "off")
        l.run(now=NOW, save=True)
        l.run(now=NOW + timedelta(hours=5), save=True)
        assert fake.starts("Search A")[0] == 0 and {c[3] for c in fake.calls} == {24 + 5 + sweep.SLACK_HOURS}
        # 2026-12-04: with the switch off the marks get main's fields only, so no point
        # is kept and a read with the switch on later starts from the first page
        assert "pass" not in _saved(tmp_path)["linkedin|q|search a"]
        monkeypatch.delenv("JOBHUNTER_LINKEDIN_SHARE")
        l.run(now=NOW + timedelta(hours=8))
        assert fake.starts("Search A")[0] == 0

    @pytest.mark.parametrize("read,since,depth", [
        (10, 24, 200),           # one page read: going on would start at the first page anyway
        (110, 170, 200),         # a window wider than a week
        (110, 24, 50),           # a depth lowered since
    ])
    def test_nothing_to_go_on_with_starts_from_the_first_page(self, lane, monkeypatch, tmp_path, read, since, depth):
        _write_marks(tmp_path, {"linkedin|q|search a": {
            "covered": _iso(NOW - timedelta(hours=since)), "asked": _iso(NOW - timedelta(hours=3)),
            "pass": {"read": read, "began": _iso(NOW - timedelta(hours=3)),
                     "since": _iso(NOW - timedelta(hours=since))}}})
        l, fake = self._lane(lane, monkeypatch)
        monkeypatch.setattr(scrapers, "_LI_DEPTH", depth)
        l.run(now=NOW)
        assert fake.starts("Search A")[0] == 0
        assert scrapers.LINKEDIN_REPORT["parts"]["keyword"]["continued"] == 0

    def test_not_on_a_catch_up_day(self, lane, monkeypatch):
        l, fake = self._lane(lane, monkeypatch)
        l.run(now=NOW, save=True)
        monkeypatch.setattr(config, "is_catchup", lambda today=None: True)
        l.run(now=NOW + timedelta(hours=3))
        assert fake.starts("Search A")[0] == 0 and {c[3] for c in fake.calls} == {168}

    def test_an_old_marks_file_has_nothing_to_go_on_with(self, lane, monkeypatch, tmp_path):
        _write_marks(tmp_path, {"linkedin|q|search a": {"covered": _iso(NOW - timedelta(hours=300)),
                                                        "asked": _iso(NOW - timedelta(hours=3, minutes=30))}})
        l, fake = self._lane(lane, monkeypatch)
        l.run(now=NOW)
        assert fake.starts("Search A")[0] == 0 and {c[3] for c in fake.calls} == {48}

    def test_a_linkedin_only_read_goes_on_with_what_an_email_run_began(self, lane, monkeypatch, tmp_path):
        later = NOW + timedelta(hours=3, minutes=30)
        monkeypatch.setattr(li_inbox, "_now", lambda: later)
        monkeypatch.setattr(main, "_LINKEDIN_READS_FILE", str(tmp_path / "linkedin_reads.jsonl"))
        monkeypatch.setattr(main, "load_seen", lambda: {})
        l, fake = self._lane(lane, monkeypatch)
        l.run(now=NOW, save=True)                               # the email run: eleven pages
        monkeypatch.setattr(sweep, "_now", lambda: later)
        fake.calls.clear()
        assert main.read_linkedin_only()["kept"] is not None
        # 2026-12-04: its newest results first; cut short again, the reading is closed
        assert fake.starts("Search A") == list(range(0, 110, 10))
        mark = _saved(tmp_path)["linkedin|q|search a"]
        assert mark["covered"] == _iso(NOW - timedelta(hours=24)) and mark["looked"] == _iso(later)
        (line,) = (tmp_path / "linkedin_reads.jsonl").read_text(encoding="utf-8").splitlines()
        assert json.loads(line)["lane"]["parts"]["keyword"]["continued"] == 1


class TestTheMarksOfAReadingThatGoesOn:
    @staticmethod
    def _begun(tmp_path):
        sweep.record("k", False, 24, "time", continued=False, pass_read=110, pass_hours=24)
        sweep.save()
        return _saved(tmp_path)["k"]

    def test_a_reading_begun_in_this_run(self, tmp_path):
        assert self._begun(tmp_path)["pass"] == {"read": 110, "began": _iso(NOW),
                                                 "since": _iso(NOW - timedelta(hours=24))}
        sweep.begin(NOW + timedelta(hours=5))
        assert sweep.open_pass("k") == (110, 5.0, 29)

    # 2026-12-04: a reading is gone on with once. A run that went on with it and read
    # some of it closes it ("looked"); it counts as read only with its newest results
    # read in the same run, and then up to that run's start.
    def test_going_on_with_it_without_finishing_closes_it(self, tmp_path):
        before = self._begun(tmp_path)
        sweep.begin(NOW + timedelta(hours=5))
        sweep.record("k", False, 29, "refused", continued=True, looked=True)
        sweep.save()
        mark = _saved(tmp_path)["k"]
        assert "pass" not in mark and mark["looked"] == _iso(NOW + timedelta(hours=5))
        assert mark["covered"] == before["covered"]

    def test_finished_with_its_newest_results_it_counts_as_read_up_to_this_run(self, tmp_path):
        self._begun(tmp_path)
        sweep.begin(NOW + timedelta(hours=5))
        sweep.record("k", True, 29, "depth", continued=True, looked=True)
        sweep.save()
        mark = _saved(tmp_path)["k"]
        assert (mark["covered"], mark["asked"]) == (_iso(NOW + timedelta(hours=5)), _iso(NOW + timedelta(hours=5)))
        assert "pass" not in mark

    def test_finished_from_the_first_page_it_counts_from_this_run(self, tmp_path):
        self._begun(tmp_path)
        sweep.begin(NOW + timedelta(hours=20))
        sweep.record("k", True, 46, "depth", continued=False)
        sweep.save()
        mark = _saved(tmp_path)["k"]
        assert mark["covered"] == _iso(NOW + timedelta(hours=20)) and "pass" not in mark

    def test_a_run_that_read_none_of_it_leaves_it(self, tmp_path):
        before = self._begun(tmp_path)["pass"]
        sweep.begin(NOW + timedelta(hours=5))
        sweep.record("k", False, 29, "refused", continued=True)
        sweep.save()
        assert _saved(tmp_path)["k"]["pass"] == before

    def test_a_reading_older_than_the_last_complete_read_is_not_open(self, tmp_path):
        _write_marks(tmp_path, {"k": {"covered": _iso(NOW - timedelta(hours=2)), "asked": _iso(NOW - timedelta(hours=2)),
                                      "pass": {"read": 50, "began": _iso(NOW - timedelta(hours=5)),
                                               "since": _iso(NOW - timedelta(hours=9))}}})
        sweep.begin(NOW)
        assert sweep.open_pass("k") is None

    def test_other_searches_keep_no_such_point(self, tmp_path):
        sweep.record("board|personio|acme", False, 24, "time", read=40)
        sweep.record("linkedin|nrw|werkstudent", False, 24, "time", read=120, restart=True)
        sweep.save()
        saved = _saved(tmp_path)
        assert "pass" not in saved["board|personio|acme"] and "pass" not in saved["linkedin|nrw|werkstudent"]

    @settings(max_examples=300, deadline=None)
    @given(st.one_of(st.none(), st.integers(), st.text(max_size=20), st.lists(st.integers(), max_size=3),
                     st.dictionaries(st.sampled_from(["read", "began", "since"]),
                                     st.one_of(st.none(), st.booleans(), st.integers(min_value=-5, max_value=10 ** 6),
                                               st.text(max_size=25), st.datetimes().map(lambda d: d.isoformat())))),
           st.one_of(st.none(), st.text(max_size=25), st.datetimes().map(lambda d: d.isoformat())))
    def test_any_stored_value_is_used_or_left_and_never_breaks_a_run(self, held, covered):
        sweep._marks.clear()
        sweep._marks["k"] = {"covered": covered, "pass": held}
        got = sweep.open_pass("k", now=NOW)
        assert got is None or (got[0] > 0 and got[1] >= 0 and got[2] >= 1)
        # 2026-12-04: a new reading begun in this run replaces whatever was stored
        sweep.record("k", False, 24, "time", continued=False, pass_read=30, pass_hours=24)
        sweep._save()                                           # the inner save: no exception either
        assert sweep._marks["k"]["pass"]["read"] == 30


# -- what the report and the warning say about it ------------------------------------------------
class TestWhatTheyAreTold:
    def test_the_warning_and_the_note_count_the_searches_that_went_on(self, lane, monkeypatch, tmp_path):
        _write_marks(tmp_path, {"linkedin|q|search a": {
            "covered": _iso(NOW - timedelta(hours=60)), "asked": _iso(NOW - timedelta(hours=3)),
            "pass": {"read": 60, "began": _iso(NOW - timedelta(hours=3)), "since": _iso(NOW - timedelta(hours=51))}}})
        fake = FakeLinkedIn()
        fake.set("Search A", "Germany", LONG)
        l = lane(fake=fake, pools=(), queries=("Search A",))
        monkeypatch.setattr(scrapers, "_LI_DEPTH", 200)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 12)       # four pages: not to its end
        l.run(now=NOW)
        # 2026-12-04: its newest results first (three hours, the slack); the wording
        assert fake.calls[0] == ("Search A", "Germany", 0, 3 + sweep.SLACK_HOURS)
        (warning,) = scrapers.linkedin_lane_warnings()
        assert "1 of 1 keyword searches were not read as far as planned in the last 48 hours" in warning
        assert ("the keyword searches 4: 1 of 1 got a turn (1 where an earlier read had stopped), 0 were read "
                "as far as planned") in scrapers.linkedin_lane_note()

    def test_a_list_cut_short_says_the_hours_it_could_not_read(self, lane, monkeypatch, tmp_path):
        # 2026-12-04: the email names the hours it could not read (from, to) and how
        # many postings of them it read; they are asked for again while fresh.
        _write_marks(tmp_path, {"linkedin|nrw|werkstudent": {
            "covered": _iso(NOW - timedelta(hours=30)), "from": _iso(NOW - timedelta(hours=4)),
            "asked": _iso(NOW - timedelta(hours=4))}})
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 600)
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",))
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 100)
        l.run(now=NOW)
        assert {c[3] for c in fake.calls} == {4 + sweep.SLACK_HOURS}
        (warning,) = scrapers.linkedin_lane_warnings()
        assert ("'Werkstudent' 6 hours (" + scrapers._li_span_text(_iso(NOW - timedelta(hours=6)), _iso(NOW))
                + "; 260 postings of them read)") in warning

    def test_a_lane_whose_result_was_taken_early_gives_nothing_up_and_does_not_say_so(self, lane, monkeypatch,
                                                                                       tmp_path):
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 600)
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A",))
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 100)
        scrapers._salvage_background("scrape_linkedin")         # the run takes what there is
        l.run(now=NOW)
        assert scrapers.LINKEDIN_REPORT["recorded"] is False
        assert scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]["read"] >= scrapers._LI_LIST_RESTART_CARDS
        assert not [w for w in scrapers.linkedin_lane_warnings() if "not asked again" in w]
        assert "only for the hours since this run" not in scrapers.linkedin_lane_note()
        assert sweep.outcomes() == {}

    def test_the_list_cards_left_out_are_counted_as_with_the_lists_first(self, lane, monkeypatch):
        left_out = []
        for on in (False, True):
            fake = FakeLinkedIn()
            shared = [(870000001 + i, f"Werkstudent Marketing {i}") for i in range(4)]
            fake.set("Werkstudent", NRW, [(870000100 + i, f"Werkstudent Data {i}") for i in range(12)] + shared)
            fake.set("Search A", "Germany", shared + [(870000200 + i, f"Data job {i}") for i in range(6)])
            l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A",))
            monkeypatch.setattr(scrapers, "TITLE_IS_TECH", lambda title: "marketing" not in title.lower())
            _switch(monkeypatch, on)
            jobs = l.run()
            left_out.append(scrapers.LINKEDIN_REPORT["pool_cards_left_out"])
            assert len(jobs) == 12 + 4 + 6
        assert left_out == [4, 4]
