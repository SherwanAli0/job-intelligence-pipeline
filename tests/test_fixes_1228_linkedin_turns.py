"""LinkedIn's few pages, shared between the lists and the keyword searches (28 December 2026).

From 16 to 18 December the two NRW lists took every answered search page of fifteen reads, and none of the 112
keyword searches was asked; in twelve days 23 of them got a turn.

1. The pages take turns: one for the lists (then for the hours they gave up), two for the keyword searches. Whoever
   has nothing left to read gives its turns to the other.
2. The hours a search for student jobs, internships or trainee posts has waited count three times.
3. A list is due 300 minutes after its last read, a keyword search takes 60 results at most in one read.
4. The lane asks no page of a card whose title names neither tech work nor a student form.

JOBHUNTER_LINKEDIN_TURNS=off: the order as before. No test asks LinkedIn.
"""
import pytest

import main
import scrapers
import sweep
from test_full_daily_sweep import NOW, NRW, FakeLinkedIn, _marks, _saved
from test_full_daily_sweep import _clean_state as _marks_in_a_temp_folder
from test_full_daily_sweep import lane  # noqa: F401  (the lane with a small plan and a fake LinkedIn)

TURNS = "JOBHUNTER_LINKEDIN_TURNS"
clean = _marks_in_a_temp_folder          # autouse there: marks and inbox in a temp folder


@pytest.fixture(autouse=True)
def _new_order(clean, monkeypatch):
    monkeypatch.delenv(TURNS, raising=False)
    monkeypatch.setattr(scrapers, "_LI_LIST_GAP_MIN", 300)
    for name, value in (("TITLE_FORM_OK", None), ("TEXT_RANK", None), ("WAITING_TEXTS", [])):
        monkeypatch.setattr(scrapers, name, value)


def _kinds(fake):
    """L for a page of an NRW list, w for one of a keyword search."""
    return "".join("L" if c[1] == NRW else "w" for c in fake.calls)


class TestThePagesTakeTurns:
    def test_one_page_for_the_lists_then_two_for_the_keyword_searches(self, lane):
        made = lane(fake=FakeLinkedIn(default=300), pools=(), nrw_only=("Werkstudent", "Praktikum"),
                    queries=("Werkstudent Data", "Werkstudent KI", "Junior Data Analyst"))
        made.run()
        assert _kinds(made.fake)[:15] == "LwwLwwLwwLwwLww"
        # the two lists stay level, and one keyword search is read as far as planned before the next
        assert [c[0] for c in made.fake.calls if c[1] == NRW][:4] == ["Werkstudent", "Praktikum"] * 2
        assert [c[2] for c in made.fake.calls if c[0] == "Werkstudent Data"] == [0, 10, 20, 30, 40]

    def test_the_keyword_searches_get_every_turn_the_lists_leave(self, lane):
        made = lane(fake=FakeLinkedIn(default=60, Werkstudent__nrw=12), pools=(), nrw_only=("Werkstudent",),
                    queries=("Werkstudent Data", "Werkstudent KI"))
        made.run()
        assert _kinds(made.fake) == "LwwL" + "w" * 8

    def test_the_lists_get_every_turn_the_keyword_searches_leave(self, lane):
        made = lane(fake=FakeLinkedIn(Werkstudent__nrw=95, Werkstudent_Data=5), pools=(), nrw_only=("Werkstudent",),
                    queries=("Werkstudent Data",))
        made.run()
        assert _kinds(made.fake) == "Lw" + "L" * 9
        assert scrapers.LINKEDIN_REPORT["done"] == 2

    def test_nothing_is_asked_twice_and_nothing_is_left_out(self, lane, monkeypatch):
        sizes = dict(Werkstudent__nrw=47, Praktikum__nrw=33, Werkstudent_Data=26, Junior_Data_Analyst=41)
        both = []
        for switch in ("on", "off"):
            monkeypatch.setenv(TURNS, switch)
            made = lane(fake=FakeLinkedIn(**sizes), pools=(), nrw_only=("Werkstudent", "Praktikum"),
                        queries=("Werkstudent Data", "Junior Data Analyst"))
            jobs = made.run()
            both.append((sorted(made.fake.calls), sorted(j["url"] for j in jobs)))
            assert len(set(made.fake.calls)) == len(made.fake.calls)
        assert both[0] == both[1]                     # the same requests in another order

    def test_a_refusal_is_waited_out_and_the_turns_go_on(self, lane):
        fake = FakeLinkedIn(default=200)
        fake.answers[4] = (429, "")
        made = lane(fake=fake, pools=(), nrw_only=("Werkstudent",), queries=("Werkstudent Data", "Werkstudent KI"))
        made.run()
        assert _kinds(fake)[:9] == "LwwLwwLww"
        assert 60 in made.sleeps
        assert fake.starts("Werkstudent", NRW)[:3] == [0, 10, 10]      # the refused page is asked again

    def test_a_working_day_in_january(self, lane):
        """Lists longer than a read can take: before, no keyword search was asked."""
        sizes = dict(Werkstudent__nrw=900, Praktikum__nrw=900)
        made = lane(fake=FakeLinkedIn(default=150, **sizes), pools=(), nrw_only=("Werkstudent", "Praktikum"),
                    queries=tuple(f"Werkstudent Data {n}" for n in range(40)))
        made.run()
        first = made.fake.calls[:45]                  # about what LinkedIn answers in one read
        assert _kinds(made.fake)[:45] == "Lww" * 15
        assert len({c[0] for c in first if c[1] != NRW}) == 6

    def test_that_day_before(self, lane, monkeypatch):
        monkeypatch.setenv(TURNS, "off")
        sizes = dict(Werkstudent__nrw=900, Praktikum__nrw=900)
        made = lane(fake=FakeLinkedIn(default=150, **sizes), pools=(), nrw_only=("Werkstudent", "Praktikum"),
                    queries=tuple(f"Werkstudent Data {n}" for n in range(40)))
        made.run()
        assert _kinds(made.fake)[:45] == "L" * 45

    def test_the_marks_are_kept_as_before(self, lane, tmp_path):
        made = lane(fake=FakeLinkedIn(default=12), pools=(), nrw_only=("Werkstudent",), queries=("Werkstudent Data",))
        made.run(save=True)
        saved = _saved(tmp_path)
        for key in ("linkedin|nrw|werkstudent", "linkedin|q|werkstudent data"):
            assert saved[key]["covered"] == NOW.isoformat(timespec="seconds")


class TestWhoGoesFirst:
    def test_the_hours_of_a_student_search_count_three_times(self, lane, tmp_path):
        _marks(tmp_path, **{"linkedin__q__data scientist köln": 47, "linkedin__q__werkstudent data": 20,
                            "linkedin__q__junior data analyst": 70})
        made = lane(fake=FakeLinkedIn(default=3), pools=(),
                    queries=("Data Scientist Köln", "Werkstudent Data", "Junior Data Analyst"))
        made.run()
        assert [c[0] for c in made.fake.calls] == ["Junior Data Analyst", "Werkstudent Data", "Data Scientist Köln"]

    def test_between_equal_searches_the_longest_wait_goes_first(self, lane, tmp_path):
        _marks(tmp_path, **{"linkedin__q__werkstudent data": 9, "linkedin__q__praktikum ki": 30})
        made = lane(fake=FakeLinkedIn(default=3), pools=(), queries=("Werkstudent Data", "Praktikum KI"))
        made.run()
        assert [c[0] for c in made.fake.calls] == ["Praktikum KI", "Werkstudent Data"]

    @pytest.mark.parametrize("words,student", [
        ("Werkstudent Data Science", True), ("Working Student AI", True), ("Praktikant Data Science", True),
        ("Pflichtpraktikum Informatik", True), ("Internship Data Science", True), ("AI Research Intern", True),
        ("Studentische Hilfskraft KI", True), ("Hiwi Data Science", True), ("Trainee AI", True),
        ("Student Researcher", True), ("Praxissemester Data Science", True),
        ("Junior Data Scientist Germany", False), ("Data Analyst NRW English", False), ("Teilzeit Informatik", False),
        ("Remote International Data Analyst", False)])
    def test_which_searches_count_as_student_searches(self, words, student):
        assert bool(scrapers._LI_STUDENT_SEARCH.search(words)) is student

    def test_a_third_of_the_real_searches_are_not_student_searches(self):
        plan = [s for s in scrapers._linkedin_plan() if not s["pool"]]
        share = sum(1 for s in plan if scrapers._LI_STUDENT_SEARCH.search(s["words"])) / len(plan)
        assert 0.4 < share < 0.8


class TestWhenAListIsDue:
    @pytest.mark.parametrize("hours,asked", [(3.5, False), (4.9, False), (5.1, True), (8.5, True)])
    def test_the_email_runs_leave_the_lists_to_the_reads_in_between(self, lane, tmp_path, hours, asked):
        _marks(tmp_path, **{"linkedin__nrw__werkstudent": hours})
        made = lane(fake=FakeLinkedIn(default=12), pools=(), nrw_only=("Werkstudent",), queries=("Werkstudent Data",))
        made.run()
        assert ("L" in _kinds(made.fake)) is asked

    def test_the_settings(self):
        assert (scrapers._LI_DEPTH, scrapers._LI_WORD_PAGES, scrapers._LI_STUDENT_WEIGHT) == (60, 2, 3)


class TestPagesNotAskedInTheLane:
    TITLES = ("Werkstudent Data Science", "Praktikum Bauleitung", "Data Engineer", "Sachbearbeiter Einkauf")

    def _run(self, lane, monkeypatch):
        monkeypatch.setattr(scrapers, "TEXT_RANK", main._text_rank)
        fake = FakeLinkedIn()
        fake.set("Werkstudent Data", "Germany", [(910000000 + n, t) for n, t in enumerate(self.TITLES)])
        made = lane(fake=fake, pools=(), queries=("Werkstudent Data",))
        monkeypatch.setattr(scrapers, "_enrich_jobspy_descriptions", made._describe)
        jobs = made.run()
        return jobs, [u.rsplit("/", 1)[-1][-1] for u in made.described]

    def test_a_card_without_tech_work_or_a_student_form_waits_for_the_later_text_fetch(self, lane, monkeypatch):
        jobs, asked = self._run(lane, monkeypatch)
        assert asked == ["0", "2", "1"]                              # the wanted titles first
        assert len(jobs) == 4                                        # its row is handed over all the same
        assert scrapers.LINKEDIN_REPORT["texts_left"] == 1

    def test_with_the_switch_off_its_page_is_asked_last(self, lane, monkeypatch):
        monkeypatch.setenv(TURNS, "off")
        _, asked = self._run(lane, monkeypatch)
        assert asked == ["0", "2", "1", "3"]
