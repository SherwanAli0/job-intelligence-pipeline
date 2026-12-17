"""LinkedIn cards that wait for their form: whose pages are asked, and how many are kept (17 December 2026).

Since 11 December a LinkedIn card without its ad text whose title names no form ("IT Support (m/w/d)") waits for
the text before the Full-time title filter, because its ad can say Werkstudent. That waiting had no bound:

1. The text fetch asked pages the LinkedIn lane's own title screen never asks ("Head of ...", "Office
   Manager*in (m/w/d)"), and again in every run while LinkedIn refused. A card now waits only when that screen
   (filters.title_is_worth_fetching) lets its page be asked; the others are dropped on their title, as on 10
   December.
2. The cards stood in one queue with the rows whose title passes every filter, so a refused page of such a row
   had its second ask behind every card, or not at all. They are now asked after the other rows, one at a time
   at the lane's pace, at most 20 in a run, the oldest first, and never while LinkedIn refuses: not when a page
   of the rows before them was refused and gave no text, and not after LinkedIn's first refusal of a card.
3. Held at their count while LinkedIn refused, the cards filled the 300 rows of body_retry_jobs.json and pushed
   out rows whose title passes every filter. They have a share of 100 of their own and stand at the end of the
   file, the oldest first, so they are the first rows cut.

With JOBHUNTER_FORM_WAITS_FOR_TEXT=off no card waits, as on 10 December.

No test asks the model or a site: the real graph runs over storage in memory (the world of
test_fixes_1209_text_fetch), the model is a fake, and every page answers from a script. Employers and titles are
invented.
"""
import json

import pytest

import filters
import main
import scrapers
from test_fixes_1209_text_fetch import BONN, LI, _board, _li, _row
from test_fixes_1209_text_fetch import _offline  # noqa: F401  (autouse: no connection out, a fresh run)
from test_fixes_1209_text_fetch import world  # noqa: F401  (the whole run over storage in memory)

SWITCH = "JOBHUNTER_FORM_WAITS_FOR_TEXT"
# Titles that name no form and no tech work, and that the lane's title screen lets through.
CARD_TITLES = ("IT Support (m/w/d)", "Sachbearbeiter Einkauf (m/w/d)", "Projektassistenz (m/w/d)",
               "Mitarbeiter Kundenservice (m/w/d)", "IT-Service-Mitarbeiter (m/w/d)")
# Titles in the shapes of the six that were asked on 11 December and that the lane's title screen never asks.
NEVER_ASKED = ("Head of Facility Services", "Director IT Operations (w/m/d)", "R&D Lead Engineer",
               "Office Manager*in (m/w/d)", "Global Category Manager Packaging (f/m/d)",
               "Cloud Architect / Engineer (Intermediate, Senior) (m/w/d)")


@pytest.fixture(autouse=True)
def _defaults(monkeypatch, tmp_path):
    for name in (SWITCH, "JOBHUNTER_LINKEDIN_HANDOVER", "JOBHUNTER_BY_HAND_MEMORY", "JOBHUNTER_WEB_AD_CHECK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
    monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")


def _card(n, title=None):
    """A LinkedIn card that waits for its form: no text, no form in its title."""
    return _row(f"card{n}", _li(n), title=title or CARD_TITLES[n % len(CARD_TITLES)], company=f"Zeta{n}werk GmbH")


def _wanted(n):
    """A LinkedIn card without its text whose title passes every filter."""
    return _row(f"want{n}", _li(n), company=f"Kappa{n}daten GmbH")


class _Refusing(dict):
    """LinkedIn answers 429 to everything; every other site answers with its page."""

    def get(self, url, default=None):
        return [429] if LI in url else default


def _asked(world, since=0):
    """The LinkedIn pages asked since the `since`-th request of the test, as numbers."""
    return [int(u.rsplit("/", 1)[1]) for _t, u, _s in world.sites.asked[since:] if LI in u]


def _dropped(world) -> dict:
    return {r["id"]: r for name, text in sorted(world.store.items()) if name.startswith("audit_")
            for r in map(json.loads, text.splitlines()) if r.get("stage") == "filter"}


# -- 1. a title the lane never asks ------------------------------------------------------------------------
class TestATitleTheLaneNeverAsks:
    def _rows(self):
        return [_row(f"never{i}", _li(i), title=t, company=f"Firma {i} GmbH") for i, t in enumerate(NEVER_ASKED)]

    def test_it_is_dropped_on_its_title_and_its_page_is_not_asked(self, world):
        assert [filters.title_is_worth_fetching(t) for t in NEVER_ASKED] == [False] * len(NEVER_ASKED)
        rows = self._rows()
        assert world(rows) is None
        assert world.sites.asked == []
        dropped = _dropped(world)
        assert {dropped[r["id"]]["filter"] for r in rows} == {"Full-time title filter"}
        assert {r["id"] for r in rows} <= set(world.seen())
        assert world.file("body_retry.json") == {} and world.file("body_retry_jobs.json") == {}

    def test_a_refusing_linkedin_is_asked_nothing_for_it_in_any_run(self, world):
        world.sites.scripts = _Refusing()
        for run in range(8):
            world(self._rows() if run == 0 else [])
        assert world.sites.asked == [] and world.file("body_retry_jobs.json") == {}

    @pytest.mark.parametrize("title", CARD_TITLES + ("Research assistant with a bachelor's degree",
                                                     "Junior SAP Berater (m/w/d)", "Junior Office Manager (m/w/d)"))
    def test_a_title_the_screen_lets_through_still_waits(self, title):
        row = _card(1, title)
        row["_form"] = main._job_form(row)
        assert filters.title_is_worth_fetching(title) and not main._fulltime_title_ok(row)
        assert main._form_waits_for_text(row) and row["_form_waits"]


# -- 2. the pages asked in a run ------------------------------------------------------------------------------
class TestTheOtherRowsComeFirst:
    @pytest.mark.parametrize("scripts", [
        {}, {1: [429]}, {1: [429], 2: [429]}, {1: [429, 429]}, {1: [429, 429], 2: [429, 429]}, {2: [500]},
        {1: [404], 3: [429]}, {1: [429] * 3, 2: [429] * 3, 3: [429] * 3},
    ])
    def test_they_are_asked_exactly_as_without_any_card(self, world, monkeypatch, scripts):
        wanted = [_wanted(n) for n in (1, 2, 3)] + [_row("board1", _board(1), "Personio")]
        cards = [_card(n) for n in range(10, 40)]

        def run(rows):
            world.store.clear()
            world.sites.scripts = {_li(n): list(s) for n, s in scripts.items()}
            world.sites.asked.clear()
            world.sites.clock.t = 0.0
            world(rows)
            return list(world.sites.asked)
        alone = run(wanted)
        together = run(cards + wanted)
        assert together[:len(alone)] == alone                      # the same pages at the same times
        assert all(int(u.rsplit("/", 1)[1]) >= 10 for _t, u, _s in together[len(alone):])

    def test_a_refused_page_has_its_second_ask_before_any_card(self, world):
        world.sites.scripts = {_li(1): [429]}
        mail = world([_card(10), _card(11), _wanted(1), _wanted(2)])
        assert _asked(world) == [1, 2, 1, 10, 11] and sorted(mail["jobs"]) == ["want1", "want2"]
        times = world.sites.times(LI)
        assert times[3] - times[2] == times[4] - times[3] == scrapers._LI_PACE_MAX     # LinkedIn has refused: slowest

    @pytest.mark.parametrize("script", [[429, 429], [429] * 9])
    def test_no_card_is_asked_while_linkedin_refuses_the_others(self, world, script):
        world.sites.scripts = {_li(1): list(script)}
        world([_card(10), _card(11), _wanted(1)])
        assert set(_asked(world)) == {1}
        assert world.file("body_retry.json") == {"want1": 0, "card10": 0, "card11": 0}      # their counts are held
        assert set(world.file("body_retry_jobs.json")) == {"want1", "card10", "card11"}

    def test_under_constant_refusals_no_run_sends_a_request_more(self, world, monkeypatch):
        def per_run(rows):
            world.store.clear()
            out = []
            for run in range(6):
                before = len(world.sites.asked)
                world(rows if run == 0 else [])
                out.append(_asked(world, before))
            return out
        world.sites.scripts = _Refusing()
        rows = [_wanted(1), _wanted(2)] + [_card(n) for n in range(10, 50)]
        with_cards = per_run(rows)
        monkeypatch.setenv(SWITCH, "off")
        assert with_cards == per_run(rows) == [[1, 2, 1, 2]] * 6


class TestThePagesOfARun:
    def test_twenty_at_most_the_oldest_first_and_the_others_keep_their_count(self, world):
        world.sites.scripts = _Refusing()
        assert world([_card(n) for n in range(25)]) is None
        assert _asked(world) == [0]                                 # LinkedIn's first refusal ends them
        assert world.file("body_retry.json") == {f"card{n}": 0 for n in range(25)}
        world.sites.scripts = {}
        before = len(world.sites.asked)
        world([_card(n) for n in range(100, 110)])                   # new cards come behind those that wait
        assert _asked(world, before) == list(range(20))
        left = [f"card{n}" for n in list(range(20, 25)) + list(range(100, 110))]
        assert world.file("body_retry.json") == dict.fromkeys(left, 0)
        assert list(world.file("body_retry_jobs.json")) == left
        before = len(world.sites.asked)
        world([])
        assert _asked(world, before) == list(range(20, 25)) + list(range(100, 110))
        assert world.file("body_retry_jobs.json") == {}

    def test_linkedins_first_refusal_ends_them_and_the_next_run_goes_on(self, world):
        world.sites.scripts = {_li(2): [429]}
        world([_card(n) for n in range(1, 6)])
        assert _asked(world) == [1, 2]
        assert world.file("body_retry.json") == {f"card{n}": 0 for n in range(2, 6)}
        assert LI in scrapers.refused_hosts()                       # and no later step asks LinkedIn in this run
        world([])
        assert _asked(world) == [1, 2, 2, 3, 4, 5] and world.file("body_retry.json") == {}

    def test_a_refusing_linkedin_is_asked_one_page_a_run_for_them_alone(self, world):
        world.sites.scripts = _Refusing()
        for run in range(6):
            world([_card(n) for n in range(30)] if run == 0 else [])
        assert _asked(world) == [0] * 6

    def test_an_answered_page_without_a_text_counts_as_an_attempt(self, world):
        world.sites.scripts = {_li(1): [404] * 9, _li(2): ["empty"] * 9}
        world([_card(1), _card(2)])
        assert _asked(world) == [1, 2] and world.file("body_retry.json") == {"card1": 1, "card2": 1}

    def test_they_keep_the_lanes_pace(self, world):
        world([_card(n) for n in range(4)], before_scrape=lambda: scrapers.LINKEDIN_REPORT.update(pace_end=6.0))
        assert world.sites.times(LI) == [6.0, 12.0, 18.0, 24.0]

    def test_they_stay_inside_the_time_of_the_text_fetch(self, world, monkeypatch, capsys):
        monkeypatch.setenv("JOBHUNTER_TEXT_FETCH_SECONDS", "30")
        monkeypatch.setattr(scrapers, "LINKEDIN_REPORT", {"pace_end": 12.0})
        rows = [_card(n) for n in range(10, 15)] + [_wanted(1)]
        unresolved = main._fill_missing_bodies([dict(r, _form_waits=r["id"].startswith("card")) for r in rows])
        assert world.sites.times(LI) == [12.0, 24.0]                # one for the other row, one for the cards
        assert unresolved == ["card11", "card12", "card13", "card14"]
        assert "1 pages asked after the other rows (the time of the text fetch was up)" in capsys.readouterr().out

    @pytest.mark.parametrize("other", [[], [_wanted(1)], [_row("board1", _board(1), "Personio")]])
    def test_after_a_lane_that_gave_up_none_is_asked(self, world, monkeypatch, other):
        monkeypatch.setattr(scrapers, "_li_clock", lambda: 1000.0)
        world([_card(10), _card(11)] + other, before_scrape=lambda: scrapers.LINKEDIN_REPORT.update(
            pace_end=12.0, wait_owed={"wait_s": 240, "ladder": 4, "gave_up": True, "until_mono": 1000.0}))
        assert _asked(world) == [] and set(world.file("body_retry.json")) >= {"card10", "card11"}

    @pytest.mark.parametrize("other,times", [
        ([], [200.0, 203.0]),                                       # the first card waits the lane's wait out
        ([_wanted(1)], [200.0, 203.0, 206.0]),                      # the row before it has waited it out
        ([_row("board1", _board(1), "Personio")], [200.0, 203.0]),    # a board's page has not
    ])
    def test_the_wait_the_lane_owed_comes_before_the_first_page(self, world, monkeypatch, other, times):
        clock = world.sites.clock
        monkeypatch.setattr(scrapers, "_li_clock", lambda: 1000.0 + clock.t)
        world([_card(10), _card(11)] + other, before_scrape=lambda: scrapers.LINKEDIN_REPORT.update(
            pace_end=3.0, wait_owed={"wait_s": 240, "ladder": 2, "gave_up": False, "until_mono": 1200.0}))
        assert world.sites.times(LI) == times

    def test_the_run_statistics_count_them(self, world):
        world([_card(n) for n in range(23)])
        assert world.stats()[-1]["text_retry"]["text_fetch"]["form_cards"] == {"waiting": 23, "asked": 20}

    def test_a_fault_in_this_step_loses_no_run_and_no_card(self, world, monkeypatch, capsys):
        def broken():
            raise RuntimeError("no pace")
        monkeypatch.setattr(scrapers, "_text_linkedin_pace", broken)
        assert world([_card(1)]) is None
        assert world.file("body_retry.json") == {"card1": 0} and "card1" not in world.seen()
        assert "0 pages asked after the other rows (stopped early, RuntimeError)" in capsys.readouterr().out

    def test_with_the_switch_off_the_kept_cards_are_judged_on_their_title(self, world, monkeypatch):
        world.sites.scripts = _Refusing()
        world([_card(1), _card(2)])
        assert list(world.file("body_retry_jobs.json")) == ["card1", "card2"]
        before = len(world.sites.asked)
        monkeypatch.setenv(SWITCH, "off")
        assert world([]) is None and _asked(world, before) == []
        assert {_dropped(world)[i]["filter"] for i in ("card1", "card2")} == {"Full-time title filter"}
        assert {"card1", "card2"} <= set(world.seen()) and world.file("body_retry_jobs.json") == {}


# -- 3. their share of the kept rows ---------------------------------------------------------------------------
@pytest.fixture
def store(monkeypatch):
    files = {}
    monkeypatch.setattr(main.storage, "read_text", lambda name: files.get(str(name).replace("\\", "/").split("/")[-1]))
    monkeypatch.setattr(main.storage, "write_text",
                        lambda name, text: files.__setitem__(str(name).replace("\\", "/").split("/")[-1], text))
    return files


def _plain(i, **kw):
    return dict({"id": i, "title": f"Role {i}", "company": "Beispiel GmbH", "url": f"https://jobs.example.org/{i}",
                 "location": BONN, "source": "S", "description": ""}, **kw)


def _kept(store, waiting=(), by_hand=(), old=None, unread=False):
    """_body_retry_rows_update for one run: the ids of the kept file in its order."""
    raw = json.dumps(old or {})
    store.clear()
    store["body_retry_jobs.json"] = raw
    rows = list(waiting) + list(by_hand)
    state = {"text_retry": {"waiting": [j["id"] for j in waiting]}, "seen": {}, "all_jobs": rows, "by_hand": list(by_hand),
             "held_over": [j["id"] for j in by_hand], "body_rows_unread": unread}
    main._body_retry_rows_update(state, {j["id"] for j in waiting})
    return list(json.loads(store["body_retry_jobs.json"]))


class TestTheirShareOfTheKeptRows:
    def test_over_refused_runs_every_row_whose_title_passes_stays_kept_and_is_emailed(self, world):
        world.sites.scripts = _Refusing()
        wanted, n = [], 1000
        for run in range(9):
            cards = [_card(n + k) for k in range(310 if run == 0 else 40)]
            rows = [_wanted(10 * run + k) for k in range(4)]
            n += len(cards)
            wanted += [r["id"] for r in rows]
            before = len(world.sites.asked)
            assert world(cards + rows) is None
            assert len(_asked(world, before)) == 4                  # LinkedIn's fourth refusal ends every run
            kept = list(world.file("body_retry_jobs.json"))
            assert set(wanted) <= set(kept) and len(kept) == len(wanted) + main._FORM_ROWS_MAX
            assert kept[-main._FORM_ROWS_MAX:] == [f"card{1000 + k}" for k in range(main._FORM_ROWS_MAX)]   # oldest first
            assert not set(kept) & set(world.seen())
        world.sites.scripts = {}
        before = len(world.sites.asked)
        mail = world([])                                           # LinkedIn answers
        assert sorted(mail["jobs"]) == sorted(wanted)
        asked = _asked(world, before)
        assert len(asked) == len(wanted) + main._FORM_PAGES_MAX and min(asked[len(wanted):]) >= 1000

    def test_a_card_past_the_share_stays_unseen(self, world, capsys):
        world.sites.scripts = _Refusing()
        world([_card(n) for n in range(130)])
        assert list(world.file("body_retry_jobs.json")) == [f"card{n}" for n in range(100)]
        assert not world.seen()                                     # LinkedIn can list the other 30 again
        assert "30 of 130 LinkedIn cards whose title names no form are past the 100 kept" in capsys.readouterr().out

    def test_they_come_after_every_other_row_and_are_the_first_cut(self, store):
        cards = [_plain(f"c{i}", _form_waits=True) for i in range(60)]
        wanted = [_plain(f"w{i}") for i in range(200)]
        by_hand = [_plain(f"p{i}", _by_hand=True, _hand_note="Its site refuses the page.") for i in range(50)]
        kept = _kept(store, cards + wanted, by_hand)
        assert kept == [f"w{i}" for i in range(200)] + [f"p{i}" for i in range(50)] + [f"c{i}" for i in range(50)]
        kept = _kept(store, cards + wanted + [_plain(f"x{i}") for i in range(100)], by_hand)
        assert len(kept) == 300 and not [i for i in kept if i[0] in "cp"]

    def test_a_run_that_could_not_read_the_file_keeps_their_order(self, store):
        old = {"c1": _plain("c1", _form_waits=True), "o1": _plain("o1"), "c2": _plain("c2", _form_waits=True),
               "h1": _plain("h1", _text_by_hand=True, _text_note="n")}
        kept = _kept(store, [_plain("c3", _form_waits=True), _plain("w1")], old=old, unread=True)
        assert kept == ["w1", "o1", "h1", "c1", "c2", "c3"]
        rows = json.loads(store["body_retry_jobs.json"])
        assert rows["c1"] == old["c1"] and rows["c3"]["_form_waits"] and "_form_waits" not in rows["w1"]
