"""The LinkedIn lane, 11 December 2026.

1. The two NRW lists are read only when due. With the runs back to back each list read asked
   for three hours, two thirds of them read the run before, and found 0.03 new cards a page
   against 3.29 for the keyword searches. A list is now asked only when its last read is at
   least JOBHUNTER_LINKEDIN_LIST_GAP_MIN minutes old (100); a list never read, a catch-up run
   and a list with hours owed or given up are asked as before. A list that is not due keeps
   its marks and owes nothing, and its next read covers the hours since its last read.
   0 asks the lists in every read, as before.
2. No job page for a card whose title main drops anyway: the Employment-form filter (a
   thesis, an Ausbildung, a PhD, freelance work) and a title with no student, internship or
   part-time word and no tech work that names a non-tech role or a lead, head, manager or
   consultant one. Such a card counts as skipped on title and goes on without text; main
   drops it under the same filter name. Titles whose form can come from the ad text alone
   are asked. JOBHUNTER_LINKEDIN_TEXT_GATE=off asks every page the title screen lets
   through, as before.

No test asks LinkedIn: the lane reads a fake LinkedIn, connections are refused, and time
passes only by the fake clock.
"""
import json
from datetime import timedelta

import pytest

import config
import li_inbox
import main
import scrapers
import sweep
from test_fixes_1204_linkedin import Pipeline, Timed
from test_fixes_1209_text_fetch import _li, _row
from test_fixes_1209_text_fetch import _offline  # noqa: F401  (autouse: no connection out, a fresh run)
from test_fixes_1209_text_fetch import world  # noqa: F401  (the whole run over storage in memory)
from test_full_daily_sweep import NOW, NRW, FakeLinkedIn
from test_full_daily_sweep import lane  # noqa: F401  (the lane with a small plan and a fake LinkedIn)

LISTS = ("Werkstudent", "Praktikum")
GAP = "JOBHUNTER_LINKEDIN_LIST_GAP_MIN"
GATE = "JOBHUNTER_LINKEDIN_TEXT_GATE"


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    for name in (GAP, GATE, "JOBHUNTER_LINKEDIN_SHARE", "JOBHUNTER_LINKEDIN_HANDOVER"):
        monkeypatch.delenv(name, raising=False)
    # main sets the hooks for a run; each test gets them back as they were
    monkeypatch.setattr(scrapers, "TITLE_FORM_OK", None)
    monkeypatch.setattr(scrapers, "TITLE_FULLTIME_OUT", None)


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

    @pytest.mark.parametrize("minutes,asked", [(99.5, False), (100, True)])
    def test_a_list_is_due_once_its_last_read_is_100_minutes_old(self, lane, tmp_path, minutes, asked):
        _lists_read(tmp_path, minutes)
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",)).run()
        assert bool(_list_calls(fake)) is asked
        assert scrapers.LINKEDIN_REPORT["lists_not_due_min"] == ({} if asked else {"nrw|werkstudent": 99,
                                                                                    "nrw|praktikum": 99})

    # "off" reads as 0, as every other switch of this change goes off with "off" (2026-12-11,
    # after the check of that day: it kept the gap at 100).
    @pytest.mark.parametrize("value", ["0", "off", " OFF "])
    def test_gap_0_asks_the_lists_in_every_read_as_before(self, lane, tmp_path, monkeypatch, value):
        monkeypatch.setenv(GAP, value)
        _lists_read(tmp_path, 50)
        fake = FakeLinkedIn(default=3)
        lane(fake=fake, pools=(), nrw_only=LISTS, queries=("Search A",)).run()
        assert [c[0] for c in fake.calls] == ["Werkstudent", "Praktikum", "Search A"]
        assert {c[3] for c in _list_calls(fake)} == {1 + sweep.SLACK_HOURS}
        assert "lists_skipped" not in scrapers.LINKEDIN_REPORT

    @pytest.mark.parametrize("value,minutes", [("off", 0.0), ("Off", 0.0), ("0", 0.0), ("45", 45.0), ("", 100.0),
                                               ("abc", 100.0), ("inf", 100.0)])
    def test_how_the_gap_is_read(self, monkeypatch, value, minutes):
        monkeypatch.setenv(GAP, value)
        assert scrapers._li_list_gap_min() == minutes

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


# -- 2. no job page for a card main drops on its title ---------------------------------------------------
GATED = ("Freelance Go Developer", "PhD Candidate (m/f/d)", "Ausbildung zum Elektroniker",
         "Head of Finance / FP&A (m/w/d)")
ASKED = ("IT-Service-Mitarbeiter (m/w/d)", "Research assistant with a bachelor's degree", "Werkstudent Controlling")
# The title screen of before (filters.title_is_worth_fetching) skipped these two already.
SCREENED = ("Ausbildung zum Elektroniker", "Head of Finance / FP&A (m/w/d)")


@pytest.fixture
def main_hooks(monkeypatch, tmp_path, marks):
    """The text gate's hooks as main sets them: read from main.read_linkedin_only, just
    before it starts the lane."""
    got = {}

    def lane_starts(with_inbox=True):
        got["hooks"] = (scrapers.TITLE_FORM_OK, scrapers.TITLE_FULLTIME_OUT)
        return []
    with monkeypatch.context() as m:
        m.setattr(main, "_LINKEDIN_READS_FILE", str(tmp_path / "linkedin_reads.jsonl"))
        m.setattr(main, "load_seen", lambda: {})
        m.setattr(scrapers, "scrape_linkedin", lane_starts)
        main.read_linkedin_only(dry_run=True)
    form_ok, fulltime_out = got["hooks"]
    assert form_ok is not None and fulltime_out is not None
    return form_ok, fulltime_out


def _cards(lane, monkeypatch, tmp_path, titles, **plan):
    """A list in NRW whose cards carry `titles`, in that order; job pages answer with an ad."""
    timed = Timed()
    timed.add("Werkstudent", NRW, len(titles), NOW - timedelta(hours=20), NOW - timedelta(hours=1),
              rank=lambda i: -i, title=lambda rng, i: titles[i])
    p = Pipeline(lane, monkeypatch, tmp_path, timed, pools=(), nrw_only=("Werkstudent",), **plan)
    return p, timed


def _pages(timed):
    return sum(1 for e in timed.log if e[1] == "page")


@pytest.mark.usefixtures("marks")
class TestTheTextGate:
    def test_the_hooks_say_what_main_drops_on_the_title(self, main_hooks):
        form_ok, fulltime_out = main_hooks
        assert [form_ok(t) for t in GATED] == [False, False, False, True]
        assert fulltime_out("Head of Finance / FP&A (m/w/d)")
        assert not any(fulltime_out(t) for t in ASKED) and all(form_ok(t) for t in ASKED)
        for title in ("Vertriebsmitarbeiter Innendienst (m/w/d)", "Controller (m/w/d)", "Sales Manager (m/w/d)"):
            assert fulltime_out(title), title
        # kept narrow: a student, internship or part-time word, tech work, or no such role word
        for title in ("Werkstudent Vertrieb", "Praktikum Sales", "Teilzeit Buchhalter (m/w/d)", "Data Engineer Lead",
                      "Software Sales Executive", "Projektmanager Bau (m/w/d)", "Halbleiter Ingenieur (m/w/d)",
                      "Trainee IT Consultant"):
            assert not fulltime_out(title), title

    def test_cards_main_drops_on_their_title_send_no_page_request(self, lane, monkeypatch, tmp_path, main_hooks,
                                                                   capsys):
        p, timed = _cards(lane, monkeypatch, tmp_path, GATED + ASKED)
        jobs = p.l.run()
        assert _pages(timed) == 3
        assert {j["title"] for j in jobs if j["description"]} == set(ASKED)
        assert sorted(j["title"] for j in jobs if not j["description"]) == sorted(GATED)   # handed over, no text
        assert scrapers.LINKEDIN_REPORT["title_gate"] == 4
        assert "descriptions: 3/3 fetched, 4 skipped on title" in capsys.readouterr().out

    def test_the_lanes_pace_is_kept_for_the_pages_it_asks(self, lane, monkeypatch, tmp_path, main_hooks):
        p, timed = _cards(lane, monkeypatch, tmp_path, GATED + ASKED)
        p.l.run()
        times = [e[0] for e in timed.log if e[1] == "page"]
        assert all(b - a >= scrapers._LI_PACE for a, b in zip(times, times[1:]))

    @pytest.mark.parametrize("how", ["gate off", "no hooks"])
    def test_otherwise_every_card_the_title_screen_lets_through_is_asked(self, lane, monkeypatch, tmp_path,
                                                                        main_hooks, capsys, how):
        if how == "gate off":
            monkeypatch.setenv(GATE, "off")
        else:
            monkeypatch.setattr(scrapers, "TITLE_FORM_OK", None)
            monkeypatch.setattr(scrapers, "TITLE_FULLTIME_OUT", None)
        p, timed = _cards(lane, monkeypatch, tmp_path, GATED + ASKED)
        jobs = p.l.run()
        assert _pages(timed) == 5
        assert {j["title"] for j in jobs if j["description"]} == set(GATED + ASKED) - set(SCREENED)
        assert "descriptions: 5/5 fetched, 2 skipped on title" in capsys.readouterr().out
        assert scrapers.LINKEDIN_REPORT.get("title_gate", 0) == 0

    def test_a_hook_that_fails_asks_the_page(self, lane, monkeypatch, tmp_path):
        def broken(title):
            raise ValueError("no verdict")
        monkeypatch.setattr(scrapers, "TITLE_FORM_OK", broken)
        monkeypatch.setattr(scrapers, "TITLE_FULLTIME_OUT", broken)
        p, timed = _cards(lane, monkeypatch, tmp_path, ("Freelance Go Developer", "PhD Candidate (m/f/d)"))
        p.l.run()
        assert _pages(timed) == 2

    def test_the_lane_of_before_1_december_has_no_gate(self, lane, monkeypatch, tmp_path, main_hooks):
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", "off")
        p, timed = _cards(lane, monkeypatch, tmp_path, GATED + ASKED)
        p.l.run()
        assert _pages(timed) == 5 and "title_gate" not in scrapers.LINKEDIN_REPORT


class TestMainDropsTheSkippedRows:
    def test_under_the_same_filter_names_and_never_asks_their_pages(self, world, monkeypatch):
        rows = [_row(f"g{i}", _li(900 + i), title=t) for i, t in enumerate(GATED)]
        assert world(rows) is None
        assert world.sites.asked == []                            # dropped before the text fetch
        filters = {a["title"]: a.get("filter") for a in main._RUN_AUDIT if a.get("stage") == "filter"}
        assert filters == {"Freelance Go Developer": "Employment-form filter",
                           "PhD Candidate (m/f/d)": "Employment-form filter",
                           "Ausbildung zum Elektroniker": "Employment-form filter",
                           "Head of Finance / FP&A (m/w/d)": "Full-time title filter"}
        # node_scrape set the hooks for the lane: they give the same verdicts
        assert [scrapers.TITLE_FORM_OK(t) for t in GATED] == [False, False, False, True]
        assert scrapers.TITLE_FULLTIME_OUT("Head of Finance / FP&A (m/w/d)")
