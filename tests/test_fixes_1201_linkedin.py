"""LinkedIn read share (2026-12-01).

From 28 November LinkedIn refused 147 of 395 requests in the email runs (37%), and
a read got 40 to 60 answered requests. The two NRW lists were read first and no
longer finished: their window grew with every read (6, 10, 15, 23, 26 hours), each
read took the same top cards again (1 December 10:00: 400 cards, 25 kept, all 25
already seen), and five reads in a row finished none of the 114 searches.

Now the keyword searches keep half of the answered requests of every read, and a
list that a read could only read in part is asked in the next read for the hours
since that read, not for a stretch that grows. JOBHUNTER_LINKEDIN_SHARE=off
restores the order and the windows of before.
"""
import json
from datetime import timedelta

import pytest
from hypothesis import given, settings, strategies as st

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

    def test_the_old_order_gives_the_keyword_searches_nothing_and_the_new_one_several(self, lane, monkeypatch):
        old_lane, old = self._read(lane, monkeypatch, on=False)
        old_clock, old_requests = old_lane.clock[0], len(old.calls)
        new_lane, new = self._read(lane, monkeypatch, on=True)
        refused = sum(1 for n in range(1, len(new.calls) + 1) if n % 8 in (2, 5, 7))
        assert 0.33 < refused / len(new.calls) < 0.42
        # the same simulated time and the same number of requests
        assert (new_lane.clock[0], len(new.calls)) == (old_clock, old_requests)
        assert self._keyword_calls(old) == []                   # two lists of 300 eat the whole read
        finished = [q for q in QUERIES if 30 in new.starts(q)]  # the page with the last five cards
        assert len(finished) >= 3
        assert len({c[0] for c in self._keyword_calls(new)}) >= len(finished)

    def test_the_lists_keep_half_of_the_answered_requests(self, lane, monkeypatch):
        self._read(lane, monkeypatch, on=True)
        parts = scrapers.LINKEDIN_REPORT["parts"]
        answered = parts["lists"]["answered"] + parts["keyword"]["answered"]
        assert parts["lists"]["answered"] >= answered // 2
        assert parts["keyword"]["answered"] >= answered // 2
        assert parts["keyword"]["done"] >= 3 and parts["keyword"]["turns"] >= parts["keyword"]["done"]

    def test_the_share_is_a_named_setting(self):
        assert scrapers._LI_SEARCH_SHARE == 0.5
        assert scrapers._LI_LIST_RESTART_CARDS == 50


# -- the order of the requests --------------------------------------------------------
class TestTheOrder:
    def test_a_list_and_the_keyword_searches_take_turns(self, lane):
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 25)
        fake.set("Search A", "Germany", 25)
        fake.set("Search B", "Germany", 5)
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A", "Search B"))
        l.run()
        assert [c[:3] for c in fake.calls] == [
            ("Werkstudent", NRW, 0), ("Search A", "Germany", 0),
            ("Werkstudent", NRW, 10), ("Search A", "Germany", 10),
            ("Werkstudent", NRW, 20), ("Search A", "Germany", 20),
            ("Search B", "Germany", 0)]                         # the list is done: the rest is theirs

    def test_the_plan_of_the_old_order_test_now_takes_turns(self, lane):
        # The same plan as test_full_daily_sweep's order test, which now runs
        # with the switch off: NRW lists, then the list for all of Germany, in
        # the lists' turns; the keyword searches one at a time in theirs.
        l = lane(fake=FakeLinkedIn(default=12), nrw_only=("Junior",),
                 queries=("Werkstudent Data Science", "Junior Data Scientist Germany"))
        jobs = l.run()
        assert [c[:3] for c in l.fake.calls] == [
            ("Werkstudent", NRW, 0), ("Werkstudent Data Science", "Germany", 0),
            ("Junior", NRW, 0), ("Werkstudent Data Science", "Germany", 10),
            ("Werkstudent", NRW, 10), ("Junior Data Scientist Germany", "Germany", 0),
            ("Junior", NRW, 10), ("Junior Data Scientist Germany", "Germany", 10),
            ("Werkstudent", "Germany", 0), ("Werkstudent", "Germany", 10),
        ]
        assert len(jobs) == 5 * 12

    def test_two_lists_go_on_page_by_page_across_each_other_in_their_turns(self, lane):
        fake = FakeLinkedIn()
        for words in LISTS:
            fake.set(words, NRW, 15)
        fake.set("Search A", "Germany", 25)
        l = lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",))
        l.run()
        assert [c[:3] for c in fake.calls] == [
            ("Werkstudent", NRW, 0), ("Search A", "Germany", 0), ("Praktikum", NRW, 0),
            ("Search A", "Germany", 10), ("Werkstudent", NRW, 10), ("Search A", "Germany", 20),
            ("Praktikum", NRW, 10)]

    def test_a_refused_request_is_asked_again_by_the_same_part(self, lane):
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 25)
        fake.set("Search A", "Germany", 25)
        fake.answers[2] = (429, "")
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A",))
        l.run()
        assert [c[:3] for c in fake.calls[:4]] == [
            ("Werkstudent", NRW, 0), ("Search A", "Germany", 0), ("Search A", "Germany", 0),
            ("Werkstudent", NRW, 10)]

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
        assert scrapers.LINKEDIN_REPORT["search_share"] == 0

    @pytest.mark.parametrize("value,on", [("", True), ("on", True), ("off", False), (" Off ", False),
                                          ("legacy", True)])
    def test_only_the_word_off_switches_it_off(self, monkeypatch, value, on):
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", value)
        assert scrapers.linkedin_share_on() is on

    def test_a_posting_a_keyword_search_meets_first_still_names_the_list(self, lane, monkeypatch):
        # Lists first, such a posting came from the list and carried its name
        # (main._board_standing: new on a read board). It must not lose it.
        fake = FakeLinkedIn()
        shared, other = (880000001, "Werkstudent Data Science"), (880000002, "Werkstudent Marketing")
        fake.set("Werkstudent", NRW, [(880000100 + i, f"Werkstudent Data {i}") for i in range(10)]
                 + [shared, other] + [(880000200 + i, f"Werkstudent IT {i}") for i in range(3)])
        fake.set("Search A", "Germany", [shared, other] + [(880000300 + i, f"Data job {i}") for i in range(8)])
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A",))
        monkeypatch.setattr(scrapers, "TITLE_IS_TECH", lambda title: "marketing" not in title.lower())
        jobs = {j["url"].rsplit("/", 1)[1]: j for j in l.run()}
        assert [c[:3] for c in fake.calls][:3] == [("Werkstudent", NRW, 0), ("Search A", "Germany", 0),
                                                   ("Werkstudent", NRW, 10)]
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

    def test_a_list_cut_short_does_not_ask_for_a_longer_window_in_the_next_read(self, lane, monkeypatch):
        l, fake = self._lane(lane, monkeypatch)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 200)       # 4 s a request: 51 requests
        l.run(now=NOW, save=True)
        pool = scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]
        assert pool["status"] == "time" and pool["read"] >= scrapers._LI_LIST_RESTART_CARDS
        assert pool["hours"] == 24
        l.run(now=NOW + timedelta(hours=3, minutes=30), save=True)
        # the hours since the read before, as if it had been read to its end
        assert _list_hours(fake) == {4 + sweep.SLACK_HOURS}
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {"nrw|werkstudent": 30 - 6}

    def test_with_the_switch_off_the_window_grows_as_before(self, lane, monkeypatch):
        l, fake = self._lane(lane, monkeypatch)
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", "off")
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 200)
        l.run(now=NOW, save=True)
        l.run(now=NOW + timedelta(hours=3, minutes=30), save=True)
        assert _list_hours(fake) == {28 + sweep.SLACK_HOURS}    # 24 h unread before, 3.5 h since
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {}

    @pytest.mark.parametrize("how", ["time", "refused"])
    def test_a_read_that_ends_by_time_or_by_refusals_starts_the_list_afresh(self, lane, monkeypatch, tmp_path, how):
        l, fake = self._lane(lane, monkeypatch)
        if how == "time":
            monkeypatch.setattr(scrapers, "_LI_SECONDS", 200)
        else:
            fake.refuse_from = 41
        l.run(now=NOW, save=True)
        assert scrapers.LINKEDIN_REPORT["halt"] == how
        assert scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]["status"] == how
        mark = _saved(tmp_path)["linkedin|nrw|werkstudent"]
        assert mark["from"] == _iso(NOW)
        assert mark["covered"] == _iso(NOW - timedelta(hours=24))     # never read to its end
        fake.refuse_from = None
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 1200)
        l.run(now=NOW + timedelta(hours=5), save=True)
        assert _list_hours(fake) == {5 + sweep.SLACK_HOURS}

    def test_a_list_refused_before_its_first_page_keeps_its_stretch(self, lane, monkeypatch, tmp_path):
        # Nothing of it was read, so nothing would be read twice.
        l, fake = self._lane(lane, monkeypatch)
        fake.refuse_from = 1
        l.run(now=NOW, save=True)
        assert scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]["read"] == 0
        fake.refuse_from = None
        l.run(now=NOW + timedelta(hours=3, minutes=30), save=True)
        assert _list_hours(fake) == {28 + sweep.SLACK_HOURS}
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {}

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
        assert _list_hours(fake) == {(4 if starts_afresh else 28) + sweep.SLACK_HOURS}

    def test_a_read_that_reads_nothing_in_between_keeps_the_point_to_start_from(self, lane, monkeypatch):
        l, fake = self._lane(lane, monkeypatch)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 200)
        l.run(now=NOW, save=True)                       # read in part: start afresh from NOW
        fake.refuse_from = 1
        l.run(now=NOW + timedelta(hours=3, minutes=30), save=True)   # refused throughout
        fake.refuse_from = None
        l.run(now=NOW + timedelta(hours=7), save=True)
        assert _list_hours(fake) == {7 + sweep.SLACK_HOURS}     # since NOW: the refused read read nothing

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
        assert _list_hours(fake) == {8 + sweep.SLACK_HOURS}

    def test_a_keyword_search_keeps_its_stretch_as_before(self, lane, monkeypatch, tmp_path):
        # Its deepest pages find the most, so a keyword search cut short is
        # asked again for everything since it was last read to its end.
        fake = FakeLinkedIn()
        fake.set("Search A", "Germany", 400)
        l = lane(fake=fake, pools=(), queries=("Search A",))
        monkeypatch.setattr(scrapers, "_LI_DEPTH", 200)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 40)
        l.run(now=NOW, save=True)
        assert "from" not in _saved(tmp_path)["linkedin|q|search a"]
        l.run(now=NOW + timedelta(hours=5))
        assert {c[3] for c in fake.calls} == {24 + 5 + sweep.SLACK_HOURS}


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
        hours = {c[0]: c[3] for c in fake.calls}
        assert hours["Werkstudent"] == hours["Praktikum"] == 4 + sweep.SLACK_HOURS
        assert hours["Junior Data Scientist Germany"] == 48                  # unchanged
        assert hours["Praktikum Data Science"] == 168                        # unchanged (an internship)
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {"nrw|werkstudent": 29 - 6,
                                                                "nrw|praktikum": 29 - 6}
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
        assert new_sleeps == old_sleeps
        assert {60, 120, 240} <= set(new_sleeps) and min(new_sleeps) == 3.0
        # the job texts still wait as long as the pages at that moment
        assert new_texts and set(new_texts) <= set(new_sleeps) and set(old_texts) <= set(old_sleeps)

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
        lists, keyword = r["parts"]["lists"], r["parts"]["keyword"]
        assert lists["requests"] + keyword["requests"] == r["requests"] == len(fake.calls)
        assert lists["refused"] + keyword["refused"] == r["refusals"]
        assert lists["answered"] + keyword["answered"] == r["requests"] - r["refusals"]
        assert lists["cards"] + keyword["cards"] == r["cards"]
        assert (lists["searches"], keyword["searches"]) == (2, len(QUERIES))
        read = [k for k, v in r["per_search"].items() if k.startswith("q|") and v[0]]
        assert keyword["turns"] == len(read)
        assert keyword["done"] == sum(1 for q in QUERIES if 30 in fake.starts(q))
        assert lists["done"] == 0 and lists["turns"] == 2
        assert r["search_share"] == 0.5 and r["lists_given_up_h"] == {}

    def test_the_run_statistics_carry_them(self, lane, monkeypatch):
        self._refused_read(lane, monkeypatch)
        stats = main._linkedin_lane_stats()
        assert {"parts", "search_share", "lists_given_up_h"} <= set(stats)

    def test_the_log_says_what_each_part_got(self, lane, monkeypatch, capsys):
        self._refused_read(lane, monkeypatch)
        out = capsys.readouterr().out
        keyword = scrapers.LINKEDIN_REPORT["parts"]["keyword"]
        assert f"{keyword['turns']} of {len(QUERIES)} got a turn, {keyword['done']} read to their end" in out


# -- the warning ------------------------------------------------------------------------------
class TestTheWarning:
    def test_lists_cut_short_say_that_what_they_did_not_reach_is_not_asked_again(self, lane, monkeypatch):
        fake = FakeLinkedIn()
        fake.set("Werkstudent", NRW, 600)
        l = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A",))
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 100)       # 26 requests, under the fixture's 400 cards
        l.run()
        (warning,) = [w for w in scrapers.linkedin_lane_warnings() if "full lists" in w]
        read = scrapers.LINKEDIN_REPORT["pools"]["nrw|werkstudent"]["read"]
        assert f"'nrw|werkstudent' {read} postings of 24 hours" in warning
        assert "the time for LinkedIn was up" in warning
        assert "is not asked again" in warning and "only for the hours since this run" in warning
        note = scrapers.linkedin_lane_note()
        assert "only for the hours since this run" in note

    def test_keyword_searches_unread_for_long_keep_the_freshness_sentence_and_say_the_share(self, lane, tmp_path):
        _marks(tmp_path, **{"linkedin__q__search a": 60, "linkedin__q__search b": 70})
        fake = FakeLinkedIn(default=3)
        fake.refuse_from = 2
        lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A", "Search B")).run()
        (warning,) = scrapers.linkedin_lane_warnings()
        assert "2 searches (0 of them full lists)" in warning and "(longest: 70 h)" in warning
        assert "too old for the freshness rule" in warning
        assert "keyword searches 0 of 1 answered requests: 0 of 2 got a turn, 0 were read to their end" in warning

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
        assert "1 searches (0 of them full lists)" in warning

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
        assert stats["search_share"] == 0.5
        assert stats["parts"]["keyword"]["done"] >= 3
        assert stats["pools"]["nrw|werkstudent"]["status"] == "time"
        assert _saved(tmp_path)["linkedin|nrw|werkstudent"]["from"] == _iso(NOW)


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
