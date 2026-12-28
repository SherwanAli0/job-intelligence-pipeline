"""The LinkedIn lane, 11 December 2026.

1. The two NRW lists are read only when due. With the runs back to back each list read asked
   for three hours, two thirds of them read the run before, and found 0.03 new cards a page
   against 3.29 for the keyword searches. A list is now asked only when its last read is at
   least JOBHUNTER_LINKEDIN_LIST_GAP_MIN minutes old (100); a list never read, a catch-up run
   and a list with hours owed or given up are asked as before. A list that is not due keeps
   its marks and owes nothing, and its next read covers the hours since its last read.
   0 (or off) asks the lists in every read, as before.
2. No job page for a card whose title main drops whatever its ad says: the Employment-form
   filter (a thesis, an Ausbildung, a PhD, freelance work). Such a card counts as skipped on
   title and goes on without text; main drops it under the same filter name. Every title
   whose form can come from the ad text is asked; since later on 11 December also a title
   with no student, internship, part-time or tech word that names a non-tech, lead,
   manager or consultant role, which the gate skipped at first ("IT Support (m/w/d)" whose
   ad says Werkstudent was dropped on its title). JOBHUNTER_LINKEDIN_TEXT_GATE=off asks
   every page the title screen lets through, as before.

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
    for name in (GAP, GATE, "JOBHUNTER_LINKEDIN_SHARE", "JOBHUNTER_LINKEDIN_HANDOVER",
                 "JOBHUNTER_FORM_WAITS_FOR_TEXT"):
        monkeypatch.delenv(name, raising=False)
    # main sets the hook for a run; each test gets it back as it was (the second hook, for
    # the Full-time title filter, has been gone since later on 11 December)
    monkeypatch.setattr(scrapers, "TITLE_FORM_OK", None)
    # The order and the gap of before 28 December 2026: tests/test_fixes_1228_linkedin_turns.py has the new ones.
    monkeypatch.setenv("JOBHUNTER_LINKEDIN_TURNS", "off")
    monkeypatch.setattr(scrapers, "_LI_LIST_GAP_MIN", 100)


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
    # later that day: it had kept the gap at 100).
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


# -- 2. no job page for a card main drops on its title whatever its ad says ------------------------------
# The Employment-form filter drops these on their title, whatever their ad says: no page.
GATED = ("Freelance Go Developer", "PhD Candidate (m/f/d)", "Ausbildung zum Elektroniker")
# The gate skipped this one as well at first (a head title with no student, part-time or tech
# word). It still gets no page: the title screen of before skips it.
HEAD = "Head of Finance / FP&A (m/w/d)"
ASKED = ("IT-Service-Mitarbeiter (m/w/d)", "Research assistant with a bachelor's degree", "Werkstudent Controlling")
# The title screen of before (filters.title_is_worth_fetching) skipped these two already.
SCREENED = ("Ausbildung zum Elektroniker", HEAD)
CARDS = GATED + (HEAD,) + ASKED
# No student, internship, part-time or tech word, and a non-tech, lead, manager or consultant
# one: the gate skipped these at first, and main dropped such a card on its title when its ad
# said Werkstudent (until later on 11 December). main takes their form from the ad text, so
# their page is asked. The title screen of before lets each through.
FORM_IN_THE_AD = ("IT Support (m/w/d)", "IT-Support-Mitarbeiter (m/w/d)", "Junior IT Consultant (m/w/d)",
                  "IT-Berater (m/w/d)", "Technical Support Engineer", "Application Support (all genders)",
                  "Junior SAP Berater (m/w/d)", "Vertriebsmitarbeiter Innendienst (m/w/d)", "Controller (m/w/d)")
# Ad lines that state the form, invented: a working student, an internship, part-time work.
FORM_LINES = ("We are looking for a working student to support our IT team with Python and SQL.",
              "Wir suchen dich als Werkstudent (m/w/d) im IT-Team in Bonn.",
              "We offer an internship of 6 months in our data team.",
              "Die Stelle ist in Teilzeit zu besetzen, in unserem IT- und Datenteam.",
              "This is a part-time position in our software team, 20 hours per week.")


def _main_keeps(title, text=""):
    """Do main's two title filters (Employment-form, Full-time title) keep a LinkedIn row
    with this title and this ad text?"""
    j = {"title": title, "source": "linkedin", "description": text, "url": _li(1)}
    if not main._is_eligible_form(j):
        return False
    j["_form"] = main._job_form(j)
    return main._fulltime_title_ok(j)


@pytest.fixture
def main_hooks(monkeypatch, tmp_path, marks):
    """The text gate's hook as main sets it: read from main.read_linkedin_only, just before
    it starts the lane."""
    got = {}

    def lane_starts(with_inbox=True):
        got["hook"] = scrapers.TITLE_FORM_OK
        return []
    with monkeypatch.context() as m:
        m.setattr(main, "_LINKEDIN_READS_FILE", str(tmp_path / "linkedin_reads.jsonl"))
        m.setattr(main, "load_seen", lambda: {})
        m.setattr(scrapers, "scrape_linkedin", lane_starts)
        main.read_linkedin_only(dry_run=True)
    assert got["hook"] is not None
    return got["hook"]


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
    # Changed later on 11 December: this test expected a second hook, for the
    # Full-time title filter, to skip the head title, "Vertriebsmitarbeiter Innendienst (m/w/d)",
    # "Controller (m/w/d)" and "Sales Manager (m/w/d)". That filter drops a row only as a
    # full-time one, and main takes the form from the ad text too, so such a card whose ad says
    # Werkstudent was lost. The hook is gone; only the Employment-form filter's verdict counts.
    def test_the_hook_says_what_main_drops_on_the_title_whatever_its_ad_says(self, main_hooks):
        form_ok = main_hooks
        assert [form_ok(t) for t in GATED] == [False, False, False]
        assert [scrapers._li_title_skips(t) for t in GATED] == [True, True, True]
        for title in ASKED + FORM_IN_THE_AD + (HEAD, "Sales Manager (m/w/d)", "Werkstudent Vertrieb",
                                               "Praktikum Sales", "Teilzeit Buchhalter (m/w/d)", "Data Engineer Lead",
                                               "Software Sales Executive", "Projektmanager Bau (m/w/d)",
                                               "Halbleiter Ingenieur (m/w/d)", "Trainee IT Consultant"):
            assert form_ok(title) and not scrapers._li_title_skips(title), title

    def test_no_card_it_skips_could_be_kept_by_its_ad_text(self, main_hooks):
        titles = CARDS + FORM_IN_THE_AD + (
            "Sales Manager (m/w/d)", "IT Consultant (m/w/d)", "Product Manager (m/f/d)", "Junior Project Manager IT",
            "Teilzeit Buchhalter (m/w/d)", "Masterarbeit Data Science (m/w/d)", "Duales Studium Informatik",
            "Bachelorarbeit Machine Learning", "Freelancer Python", "Sales Manager (Vollzeit)")
        skipped = [t for t in titles if scrapers._li_title_skips(t)]
        assert skipped == list(GATED) + ["Masterarbeit Data Science (m/w/d)", "Duales Studium Informatik",
                                         "Bachelorarbeit Machine Learning", "Freelancer Python"]
        for title in skipped:
            assert not any(_main_keeps(title, line) for line in ("",) + FORM_LINES), title
        # ...while each line gives a title of the first version its form, so this test has teeth
        for line in FORM_LINES:
            assert _main_keeps("IT Support (m/w/d)", line) and not _main_keeps("IT Support (m/w/d)"), line

    def test_cards_main_drops_on_their_title_send_no_page_request(self, lane, monkeypatch, tmp_path, main_hooks,
                                                                   capsys):
        p, timed = _cards(lane, monkeypatch, tmp_path, CARDS)
        jobs = p.l.run()
        assert _pages(timed) == 3
        assert {j["title"] for j in jobs if j["description"]} == set(ASKED)
        assert sorted(j["title"] for j in jobs if not j["description"]) == sorted(GATED + (HEAD,))   # no text
        # 3, not 4, since later on 11 December: the head title is skipped by the title
        # screen of before, no longer by the gate
        assert scrapers.LINKEDIN_REPORT["title_gate"] == 3
        assert "descriptions: 3/3 fetched, 4 skipped on title" in capsys.readouterr().out

    def test_a_card_whose_form_the_ad_can_give_has_its_page_asked(self, lane, monkeypatch, tmp_path, main_hooks):
        p, timed = _cards(lane, monkeypatch, tmp_path, FORM_IN_THE_AD)
        jobs = p.l.run()
        assert _pages(timed) == len(FORM_IN_THE_AD)
        assert scrapers.LINKEDIN_REPORT["title_gate"] == 0
        assert sorted(j["title"] for j in jobs) == sorted(FORM_IN_THE_AD)
        for j in jobs:
            # the fake ad says "We are looking for a working student": main keeps the card with
            # its text and would drop it on its title without
            assert j["description"] and _main_keeps(j["title"], j["description"]), j["title"]
            assert not _main_keeps(j["title"]), j["title"]

    def test_the_lanes_pace_is_kept_for_the_pages_it_asks(self, lane, monkeypatch, tmp_path, main_hooks):
        p, timed = _cards(lane, monkeypatch, tmp_path, CARDS + FORM_IN_THE_AD)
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
        p, timed = _cards(lane, monkeypatch, tmp_path, CARDS)
        jobs = p.l.run()
        assert _pages(timed) == 5
        assert {j["title"] for j in jobs if j["description"]} == set(CARDS) - set(SCREENED)
        assert "descriptions: 5/5 fetched, 2 skipped on title" in capsys.readouterr().out
        assert scrapers.LINKEDIN_REPORT.get("title_gate", 0) == 0

    def test_a_hook_that_fails_asks_the_page(self, lane, monkeypatch, tmp_path):
        def broken(title):
            raise ValueError("no verdict")
        monkeypatch.setattr(scrapers, "TITLE_FORM_OK", broken)
        p, timed = _cards(lane, monkeypatch, tmp_path, ("Freelance Go Developer", "PhD Candidate (m/f/d)"))
        p.l.run()
        assert _pages(timed) == 2

    def test_the_lane_of_before_1_december_has_no_gate(self, lane, monkeypatch, tmp_path, main_hooks):
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", "off")
        p, timed = _cards(lane, monkeypatch, tmp_path, CARDS)
        p.l.run()
        assert _pages(timed) == 5 and "title_gate" not in scrapers.LINKEDIN_REPORT


# An ad of a working student in IT support, invented.
SUPPORT_AD = ("We are looking for a working student (16 to 20 hours per week) for our IT support team in Bonn. "
              "You help colleagues with laptops, user accounts and our ticket system, write small Python "
              "scripts and keep our SQL inventory database up to date. You study computer science or a similar "
              "subject at a university. Our team works in English. ") * 2


class TestMainDropsTheSkippedRows:
    def test_under_the_same_filter_names_and_never_asks_their_pages(self, world, monkeypatch):
        rows = [_row(f"g{i}", _li(900 + i), title=t) for i, t in enumerate(GATED + (HEAD,))]
        assert world(rows) is None
        # Changed on 2026-12-17: this line expected the page of "Head of Finance" to be asked. Since 11
        # December a LinkedIn card whose title names no form waits for its text before the Full-time title
        # filter (main._form_waits_for_text), and the text fetch asked this page although the lane's own
        # title screen never asks it, in every run while LinkedIn refused. Such a card now waits only when
        # that screen lets its page be asked, so this one is dropped on its title at once, as on 10 December.
        assert world.sites.asked == []
        filters = {a["title"]: a.get("filter") for a in main._RUN_AUDIT if a.get("stage") == "filter"}
        assert filters == {"Freelance Go Developer": "Employment-form filter",
                           "PhD Candidate (m/f/d)": "Employment-form filter",
                           "Ausbildung zum Elektroniker": "Employment-form filter",
                           HEAD: "Full-time title filter"}
        # node_scrape set the hook for the lane: it gives the same verdicts. Changed later on
        # 11 December: a second hook skipped the head title too; the title screen of before
        # skips it, so it still reaches main without its text.
        assert [scrapers.TITLE_FORM_OK(t) for t in GATED + (HEAD,)] == [False, False, False, True]
        assert [scrapers._li_title_skips(t) for t in GATED + (HEAD,)] == [True, True, True, False]

    def test_a_card_whose_ad_says_werkstudent_gets_its_page_and_is_emailed(self, world):
        # The lane gives a card its ad text when the gate, with the hook node_scrape sets, lets its
        # page be asked. At first, on 11 December, the gate skipped "IT Support (m/w/d)": the card
        # reached main without text and was dropped on its title, and marked seen.
        row = _row("li-support", _li(950), title="IT Support (m/w/d)")

        def lane_reads_it():
            row["description"] = "" if scrapers._li_title_skips(row["title"]) else SUPPORT_AD
        email = world([row], before_scrape=lane_reads_it)
        assert email is not None and email["jobs"] == ["li-support"]
        assert world.model.asked_for("IT Support (m/w/d)") == 1
