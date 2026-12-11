"""The LinkedIn lane, 11 December 2026.

1. The two NRW lists are read only when due. With the runs back to back each list read asked
   for three hours, two thirds of them read the run before, and found 0.03 new cards a page
   against 3.29 for the keyword searches. A list is now asked only when its last read is at
   least JOBHUNTER_LINKEDIN_LIST_GAP_MIN minutes old (100); a list never read, a catch-up run
   and a list with hours owed or given up are asked as before. A list that is not due keeps
   its marks and owes nothing, and its next read covers the hours since its last read.
   0 asks the lists in every read, as before.

No test asks LinkedIn: the lane reads a fake LinkedIn, connections are refused, and time
passes only by the fake clock.
"""
import json
from datetime import timedelta

import pytest

import config
import li_inbox
import scrapers
import sweep
from test_fixes_1209_text_fetch import _offline  # noqa: F401  (autouse: no connection out, a fresh run)
from test_full_daily_sweep import NOW, NRW, FakeLinkedIn
from test_full_daily_sweep import lane  # noqa: F401  (the lane with a small plan and a fake LinkedIn)

LISTS = ("Werkstudent", "Praktikum")
GAP = "JOBHUNTER_LINKEDIN_LIST_GAP_MIN"


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    for name in (GAP, "JOBHUNTER_LINKEDIN_SHARE", "JOBHUNTER_LINKEDIN_HANDOVER", "JOBHUNTER_LINKEDIN_TEXT_GATE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def marks(monkeypatch, tmp_path):
    """Search marks in a temp folder and nothing left over, as test_full_daily_sweep does
    for the lane (not autouse: a whole-run test replaces sweep.begin)."""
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


def _iso(when):
    return when.isoformat(timespec="seconds")


def _write(tmp_path, rows):
    (tmp_path / "search_marks.json").write_text(json.dumps(rows), encoding="utf-8")


def _saved(tmp_path):
    return json.loads((tmp_path / "search_marks.json").read_text(encoding="utf-8"))


def _lists_read(tmp_path, minutes, lists=LISTS, **extra):
    """Marks: the lists were last read to their end `minutes` ago."""
    when = _iso(NOW - timedelta(minutes=minutes))
    rows = {f"linkedin|nrw|{w.lower()}": {"covered": when, "from": when, "asked": when} for w in lists}
    rows.update(extra)
    _write(tmp_path, rows)
    return rows


def _list_calls(fake):
    return [c for c in fake.calls if c[1] == NRW]


# -- 1. the lists, read when due ------------------------------------------------------------------------
@pytest.mark.usefixtures("marks")
class TestTheListsAreReadWhenDue:
    def test_a_list_read_50_minutes_ago_is_not_asked_and_the_first_request_is_a_keyword_page(
            self, lane, tmp_path, capsys):
        _lists_read(tmp_path, 50)
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",)).run()
        assert [c[0] for c in fake.calls] == ["Search A"]
        r = scrapers.LINKEDIN_REPORT
        assert r["lists_skipped"] == 2
        assert r["lists_not_due_min"] == {"nrw|werkstudent": 50, "nrw|praktikum": 50}
        assert r["pools"] == {} and r["searches"] == 1
        assert ("[LinkedIn] lists not due: nrw|werkstudent last read 50 min ago, nrw|praktikum last read "
                "50 min ago (a list is asked again 100 min after its last read)") in capsys.readouterr().out

    def test_a_list_read_110_minutes_ago_is_asked_with_a_4_hour_window(self, lane, tmp_path):
        _lists_read(tmp_path, 110)
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",)).run()
        assert [c[0] for c in fake.calls] == ["Werkstudent", "Praktikum", "Search A"]
        assert {c[3] for c in _list_calls(fake)} == {4}           # 110 min rounded up to 2 h, plus 2
        assert scrapers.LINKEDIN_REPORT["lists_skipped"] == 0

    def test_gap_0_asks_the_lists_in_every_read_as_before(self, lane, tmp_path, monkeypatch):
        monkeypatch.setenv(GAP, "0")
        _lists_read(tmp_path, 50)
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",)).run()
        assert [c[0] for c in fake.calls] == ["Werkstudent", "Praktikum", "Search A"]
        assert {c[3] for c in _list_calls(fake)} == {1 + sweep.SLACK_HOURS}
        assert "lists_skipped" not in scrapers.LINKEDIN_REPORT

    def test_a_shorter_gap_can_be_set(self, lane, tmp_path, monkeypatch):
        monkeypatch.setenv(GAP, "45")
        _lists_read(tmp_path, 50)
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",)).run()
        assert [c[0] for c in fake.calls][:2] == ["Werkstudent", "Praktikum"]

    def test_a_list_never_read_before_is_asked(self, lane):
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",)).run()
        assert [c[0] for c in fake.calls] == ["Werkstudent", "Praktikum", "Search A"]

    def test_a_catch_up_run_asks_the_lists(self, lane, tmp_path, monkeypatch):
        _lists_read(tmp_path, 50)
        fake = FakeLinkedIn(default=3)
        l = lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",))
        monkeypatch.setattr(config, "is_catchup", lambda today=None: True)
        l.run()
        assert [c[0] for c in fake.calls][:2] == ["Werkstudent", "Praktikum"]

    def test_a_list_with_hours_owed_is_asked(self, lane, tmp_path):
        open_ = {"since": _iso(NOW - timedelta(hours=20)), "until": _iso(NOW - timedelta(hours=5)), "read": 60,
                 "at": _iso(NOW - timedelta(hours=5)), "state": "open", "said": "open"}
        rows = _lists_read(tmp_path, 50)
        rows["linkedin|nrw|werkstudent"]["owed"] = [open_]
        _write(tmp_path, rows)
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",)).run()
        assert {c[0] for c in _list_calls(fake)} == {"Werkstudent"}   # its new hours and the hours it owes
        assert scrapers.LINKEDIN_REPORT["lists_not_due_min"] == {"nrw|praktikum": 50}

    def test_a_list_with_hours_given_up_is_asked(self, lane, tmp_path):
        # A mark of before 1 December, read in part 60 minutes ago: what that read did not
        # reach is given up in this read and said in the email.
        _write(tmp_path, {"linkedin|nrw|werkstudent": {"covered": _iso(NOW - timedelta(hours=27)),
                                                       "asked": _iso(NOW - timedelta(minutes=60))}})
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A",)).run()
        assert fake.calls[0][0] == "Werkstudent"
        # 27 hours unread plus the slack, up to the start of the read 60 minutes ago
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {"nrw|werkstudent": 27 + sweep.SLACK_HOURS - 1}

    def test_a_list_read_only_in_part_since_its_last_complete_read_is_due(self, lane, tmp_path):
        # A read 40 minutes ago that read too little to give anything up kept its stretch:
        # its last read to the end, 3 hours ago, counts.
        _write(tmp_path, {"linkedin|nrw|werkstudent": {"covered": _iso(NOW - timedelta(hours=3)),
                                                       "from": _iso(NOW - timedelta(hours=3)),
                                                       "asked": _iso(NOW - timedelta(minutes=40))}})
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Search A",)).run()
        assert fake.calls[0][0] == "Werkstudent"

    def test_skipping_writes_nothing_owed_and_leaves_the_marks_as_they_were(self, lane, tmp_path):
        before = _lists_read(tmp_path, 50)
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",)).run(save=True)
        saved = _saved(tmp_path)
        for key in ("linkedin|nrw|werkstudent", "linkedin|nrw|praktikum"):
            assert saved[key] == before[key]
        assert "linkedin|q|search a" in saved                     # the keyword search was recorded
        assert scrapers.LINKEDIN_REPORT["owed"] == {} and scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {}

    def test_its_next_read_covers_the_hours_since_its_last_read(self, lane, tmp_path):
        _lists_read(tmp_path, 50)
        fake = FakeLinkedIn(default=3)
        l = lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",))
        l.run(save=True)
        l.run(now=NOW + timedelta(minutes=60), save=True)         # 110 minutes after the last read
        assert {c[3] for c in _list_calls(fake)} == {4}

    def test_the_lanes_time_pace_and_waits_are_unchanged(self, lane, tmp_path):
        def read(**plan):
            fake = FakeLinkedIn(default=25)
            fake.answers[2] = (429, "")
            l = lane(fake=fake, queries=("Search A", "Search B"), **plan)
            l.run()
            return [c[:3] for c in fake.calls], list(l.sleeps), scrapers.LINKEDIN_REPORT["seconds"]

        without_lists = read(pools=())
        _lists_read(tmp_path, 50)
        skipped = read(pools=(), nrw_only=LISTS)
        assert skipped == without_lists
        assert skipped[1][:3] == [4.0, 60, 6.0]                   # the pace, the wait, the slower pace

    def test_with_the_share_switch_off_the_lists_are_asked_as_before(self, lane, tmp_path, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", "off")
        _lists_read(tmp_path, 50)
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",)).run()
        assert [c[0] for c in fake.calls] == ["Werkstudent", "Praktikum", "Search A"]
        assert "lists_skipped" not in scrapers.LINKEDIN_REPORT
