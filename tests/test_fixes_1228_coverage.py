"""28 December 2026: LinkedIn and Indeed read as complete lists.

LinkedIn (scrapers.py): every search begins with the result page, which gives 60 ads and
LinkedIn's own count; seven lists for Germany come before everything else.
Indeed (indeed_lists.py): one search for each word a student, internship or beginner ad
carries, split by state when it is too long, instead of 84 keyword searches.
Bundesagentur (ba_lists.py): its own class for internships and student posts, and the same
words, read to their end. Adzuna: the same words in the title with tech words in the text.
Texts (text_lookup.py): another copy of an ad gives its text before LinkedIn is asked.
Coverage (coverage_check.py): once a week the pipeline is held against a list made by others.

No test asks a site. JOBHUNTER_LINKEDIN_WIDE, JOBHUNTER_INDEED_LISTS, JOBHUNTER_BA_LISTS,
JOBHUNTER_ADZUNA_LISTS and JOBHUNTER_TEXT_LOOKUP set to off bring back the reading as it was."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import ad_texts
import ba_lists
import config
import coverage_check
import indeed_lists
import main
import open_index
import scrapers
import sweep
import text_lookup

TEXT = "You analyse data with Python and SQL and build reports for the team. " * 12
WORDS = {name: (words, place) for name, words, place, _hours, _kind in scrapers._LI_WIDE}


# -- A stand-in for LinkedIn --------------------------------------------------------------
class LinkedIn:
    """Answers the result page and the address that loads more. `lists`: (words, place) ->
    titles, or (id, title) pairs; every other search has no results."""

    def __init__(self):
        self.lists, self.asked, self.refuse, self.answers = {}, [], [], {}
        self.count = True

    def fill(self, name, titles, first_id=1000):
        words, place = WORDS.get(name, (name, "Germany"))
        self.lists[(words, place)] = [(first_id + n, t) for n, t in enumerate(titles)]

    @staticmethod
    def card(number, title):
        return (f'<li><div class="base-card" data-entity-urn="urn:li:jobPosting:{number}">'
                f'<a class="base-card__full-link" href="https://de.linkedin.com/jobs/view/x-{4400000000 + number}?p=1"></a>'
                f'<h3 class="base-search-card__title"> {title} </h3>'
                f'<h4 class="base-search-card__subtitle">Firma {number}</h4>'
                '<span class="job-search-card__location">Berlin, Germany</span>'
                '<time datetime="2026-12-28"></time></div></li>')

    def get(self, url, params=None, headers=None, timeout=None):
        whole = url == scrapers._LI_PAGE_URL
        assert whole or url == scrapers._LI_GUEST_URL, url
        start = 0 if whole else params["start"]
        self.asked.append((params["keywords"], params["location"], start, int(params["f_TPR"][1:]) // 3600))
        number = len(self.asked)
        if number in self.refuse:
            return SimpleNamespace(status_code=429, text="")
        if number in self.answers:
            return SimpleNamespace(status_code=200, text=self.answers[number])
        rows = self.lists.get((params["keywords"], params["location"]), [])
        if not whole:
            return SimpleNamespace(status_code=200, text="".join(self.card(*r) for r in rows[start:start + 10]))
        head = '<html><head><meta name="pageKey" content="d_jobs_guest_search"></head><body><ul><li>Menu</li></ul>'
        if not rows:
            return SimpleNamespace(status_code=200, text=head + '<section class="no-results">No match</section>' + "x" * 900)
        count = f'<span class="results-context-header__job-count">{len(rows):,}</span>' if self.count else ""
        return SimpleNamespace(status_code=200, text=head + count + '<ul class="jobs-search__results-list">'
                               + "".join(self.card(*r) for r in rows[:60]) + "</ul><ul><li>Footer</li></ul></body>")

    def of(self, name):
        words, place = WORDS.get(name, (name, "Germany"))
        return [start for w, p, start, _h in self.asked if (w, p) == (words, place)]


@pytest.fixture
def linkedin(monkeypatch):
    """The lane with the lists on, main's title checks, and no waiting."""
    site, slept, clock = LinkedIn(), [], [0.0]
    monkeypatch.setenv("JOBHUNTER_LINKEDIN_WIDE", "on")
    monkeypatch.setattr(scrapers, "_guarded_get", site.get)
    monkeypatch.setattr(scrapers, "TITLE_IS_TECH", lambda t: main._is_tech_relevant({"title": t, "description": ""}))
    monkeypatch.setattr(scrapers, "TITLE_FORM_OK", lambda t: main._is_eligible_form({"title": t, "source": "linkedin"}))
    monkeypatch.setattr(scrapers, "TEXT_RANK", main._text_rank)
    monkeypatch.setattr(scrapers, "WAITING_TEXTS", [])
    monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", set())
    monkeypatch.setattr(scrapers, "_ABANDONED", set())
    monkeypatch.setattr(scrapers, "_li_clock", lambda: clock[0])

    def sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds
    monkeypatch.setattr(scrapers.time, "sleep", sleep)
    site.slept, site.clock, site.pages = slept, clock, []

    def page(url, once=None, **_kw):
        site.pages.append(url)
        site.asked.append(("page", url, 0, 0))
        if once is not None:
            once.append(200)
        return TEXT
    monkeypatch.setattr(scrapers, "_fetch_full_description", page)
    monkeypatch.setattr(sweep.storage, "read_text", lambda name: None)
    sweep.begin()
    yield site
    scrapers.LINKEDIN_REPORT.clear()


def student(n, word="Data"):
    return [f"Werkstudent {word} {i}" for i in range(n)]


class TestSixtyAdsAnAnswer:
    def test_the_first_answer_is_the_result_page_and_the_next_goes_on_from_60(self, linkedin):
        linkedin.fill("werkstudent", student(84))
        found = scrapers.scrape_linkedin(with_inbox=False)
        assert linkedin.of("werkstudent") == [0, 60, 70, 80]
        assert len(found) == 84 and len({j["id"] for j in found}) == 84
        assert scrapers.LINKEDIN_REPORT["pools"]["all|werkstudent"] == {
            "read": 84, "hours": 48, "status": "end", "total": 84}

    def test_no_page_is_asked_past_linkedins_own_count(self, linkedin):
        linkedin.fill("werkstudent", student(80))
        scrapers.scrape_linkedin(with_inbox=False)
        assert linkedin.of("werkstudent") == [0, 60, 70]

    def test_a_list_of_60_or_fewer_takes_one_request(self, linkedin):
        linkedin.fill("werkstudent", student(60))
        scrapers.scrape_linkedin(with_inbox=False)
        assert linkedin.of("werkstudent") == [0]

    def test_a_keyword_search_takes_one_request_and_counts_as_read(self, linkedin):
        linkedin.fill("Applied AI Engineer Germany", [f"AI Engineer {i}" for i in range(200)])
        scrapers.scrape_linkedin(with_inbox=False)
        assert linkedin.of("Applied AI Engineer Germany") == [0]
        assert sweep.outcomes("linkedin|q|applied ai engineer germany")["linkedin|q|applied ai engineer germany"]["complete"]

    def test_a_page_without_a_count_is_read_on_by_its_length(self, linkedin):
        linkedin.count = False
        linkedin.fill("werkstudent", student(75))
        linkedin.fill("praktikum", ["Praktikum Data Science"] * 3, first_id=5000)
        scrapers.scrape_linkedin(with_inbox=False)
        assert linkedin.of("werkstudent") == [0, 60, 70]
        assert linkedin.of("praktikum") == [0]

    def test_menu_and_footer_are_no_cards(self, linkedin):
        linkedin.fill("trainee", ["Trainee Data Science"])
        scrapers.scrape_linkedin(with_inbox=False)
        assert scrapers.LINKEDIN_REPORT["cards"] == 1 and scrapers.LINKEDIN_REPORT["cards_unread"] == 0

    def test_a_search_without_results_is_an_answer_and_a_wall_is_a_refusal(self, linkedin):
        linkedin.answers[2] = "<html><body>Sign in to continue" + "x" * 2000
        scrapers.scrape_linkedin(with_inbox=False)
        report = scrapers.LINKEDIN_REPORT
        assert report["refusals"] == 1 and 60 in linkedin.slept
        assert linkedin.asked[1] == linkedin.asked[2]            # the same page again after the wait
        assert report["pools"]["all|werkstudent"]["status"] == "end"


class TestTheLists:
    def test_the_first_page_of_every_list_comes_before_any_second_page(self, linkedin):
        for n, name in enumerate(WORDS):
            linkedin.fill(name, student(80, name.title()), first_id=1000 * (n + 1))
        scrapers.scrape_linkedin(with_inbox=False)
        first = [(w, p) for w, p, start, _h in linkedin.asked[:len(WORDS)] if start == 0]
        assert first == list(WORDS.values())
        assert linkedin.asked[len(WORDS)][2] == 60

    def test_the_lists_come_before_the_texts_and_the_texts_before_the_keyword_searches(self, linkedin):
        linkedin.fill("werkstudent", student(3))
        scrapers.scrape_linkedin(with_inbox=False)
        kinds = ["page" if w == "page" else "list" if (w, p) in WORDS.values() else "word" for w, p, _s, _h in linkedin.asked]
        assert kinds == sorted(kinds, key=["list", "page", "word"].index)
        assert kinds.count("page") == 3 and kinds.count("word") > 20

    def test_a_list_stops_after_two_pages_without_a_new_ad_of_its_kind(self, linkedin):
        linkedin.fill("werkstudent", student(65) + ["Werkstudent Verkauf"] * 200)
        scrapers.scrape_linkedin(with_inbox=False)
        assert linkedin.of("werkstudent") == [0, 60, 70, 80]     # 60 holds five more, 70 and 80 nothing
        assert scrapers.LINKEDIN_REPORT["pools"]["all|werkstudent"]["status"] == "dry"
        assert sweep.outcomes("linkedin|all|werkstudent")["linkedin|all|werkstudent"]["complete"]

    def test_an_ad_seen_before_is_no_new_find(self, linkedin, monkeypatch):
        linkedin.fill("werkstudent", student(200))
        ids = {j["id"] for j in scrapers.scrape_linkedin(with_inbox=False)}
        assert len(ids) == 200
        linkedin.asked.clear()
        monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", ids)
        scrapers.scrape_linkedin(with_inbox=False)
        assert linkedin.of("werkstudent") == [0, 60, 70]

    def test_regular_data_jobs_keep_the_title_list_going_and_not_the_student_list(self, linkedin):
        titles = [f"Data Engineer {i}" for i in range(100)]
        linkedin.fill("data and ai titles", titles, first_id=3000)
        linkedin.fill("werkstudent", titles, first_id=6000)
        scrapers.scrape_linkedin(with_inbox=False)
        assert linkedin.of("data and ai titles") == [0, 60, 70, 80, 90]
        assert linkedin.of("werkstudent") == [0, 60, 70]

    def test_a_card_without_tech_work_in_its_title_is_left_out(self, linkedin):
        linkedin.fill("werkstudent", ["Werkstudent Data Science", "Werkstudent Verkauf"])
        assert [j["title"] for j in scrapers.scrape_linkedin(with_inbox=False)] == ["Werkstudent Data Science"]

    def test_searches_that_are_part_of_a_list_are_not_asked(self, linkedin):
        plan = scrapers._linkedin_plan()
        words = [s["words"] for s in plan if not s["pool"]]
        assert not [w for w in words if scrapers._LI_IN_A_LIST.search(w)]
        assert {"Applied AI Engineer Germany", "Teilzeit Data", "Remote Data Scientist Germany"} <= set(words)
        assert [s["key"] for s in plan if s["pool"]] == [f"linkedin|all|{name}" for name in WORDS]

    def test_the_first_read_asks_for_two_days_and_internships_for_a_week(self, linkedin):
        scrapers.scrape_linkedin(with_inbox=False)
        hours = {(w, p): h for w, p, _s, h in linkedin.asked}
        assert hours[WORDS["werkstudent nrw"]] == 48 and hours[WORDS["praktikum"]] == 168

    def test_the_next_read_asks_for_the_time_since_and_is_always_due(self, linkedin, monkeypatch):
        covered = (sweep.run_start() - timedelta(hours=3)).isoformat()
        marks = {f"linkedin|all|{name}": {"covered": covered, "asked": covered} for name in WORDS}
        monkeypatch.setattr(sweep, "_marks", marks)
        scrapers.scrape_linkedin(with_inbox=False)
        assert {h for w, p, _s, h in linkedin.asked if (w, p) in WORDS.values()} == {5}      # and two hours of slack

    def test_rows_are_handed_over_before_their_texts(self, linkedin, monkeypatch):
        linkedin.fill("werkstudent", student(2))
        held = []
        page = scrapers._fetch_full_description
        monkeypatch.setattr(scrapers, "_fetch_full_description",
                            lambda url, once=None, **kw: held.append(len(scrapers._LI_SWEEP_PARTIAL)) or page(url, once=once))
        found = scrapers.scrape_linkedin(with_inbox=False)
        assert held == [2, 2] and all(len(j["description"]) > 400 for j in found)

    def test_a_card_of_a_list_names_it_so_a_new_ad_passes_the_age_rule(self, linkedin):
        linkedin.fill("werkstudent", student(1))
        assert scrapers.scrape_linkedin(with_inbox=False)[0]["_board"] == "linkedin|all|werkstudent"

    def test_a_refusal_in_the_lists_is_waited_out_as_before(self, linkedin):
        linkedin.refuse = [3, 4]
        scrapers.scrape_linkedin(with_inbox=False)
        assert [s for s in linkedin.slept if s >= 60][:2] == [60, 120]
        assert linkedin.asked[2] == linkedin.asked[3] == linkedin.asked[4]

    def test_a_read_refused_for_good_keeps_what_it_found_and_asks_no_page(self, linkedin):
        linkedin.fill("werkstudent nrw", student(2))
        linkedin.refuse = list(range(2, 40))
        found = scrapers.scrape_linkedin(with_inbox=False)
        assert len(found) == 2 and not linkedin.pages
        done = {k: v["complete"] for k, v in sweep.outcomes("linkedin|all|").items()}
        assert done["linkedin|all|werkstudent nrw"] and not done["linkedin|all|werkstudent"]

    def test_the_rest_of_a_list_cut_short_is_read_in_the_next_read(self, linkedin, monkeypatch):
        since = (sweep.run_start() - timedelta(hours=9)).isoformat()
        until = (sweep.run_start() - timedelta(hours=4)).isoformat()
        monkeypatch.setattr(sweep, "_marks", {"linkedin|all|werkstudent": {
            "covered": since, "asked": until, "from": until,
            "owed": [{"since": since, "until": until, "read": 60, "at": until, "state": "open", "said": ""}]}})
        linkedin.fill("werkstudent", student(75))
        scrapers.scrape_linkedin(with_inbox=False)
        assert linkedin.of("werkstudent") == [0, 60, 70, 50, 60, 70]        # its new hours, then the rest of the old ones

    def test_the_switch_brings_back_the_reading_as_it_was(self, linkedin, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_WIDE", "off")
        plan = scrapers._linkedin_plan()
        assert [s["key"] for s in plan if s["pool"]] == ["linkedin|nrw|werkstudent", "linkedin|nrw|praktikum"]
        assert len(plan) == 114 and scrapers.linkedin_first_list() == "linkedin|nrw|werkstudent"
        monkeypatch.setattr(scrapers, "_guarded_get", lambda url, **kw: linkedin.asked.append(url) or SimpleNamespace(
            status_code=200, text=""))
        scrapers.scrape_linkedin(with_inbox=False)
        assert set(linkedin.asked) == {scrapers._LI_GUEST_URL}


class TestAResultPageThatCannotBeRead:
    def test_after_two_the_read_goes_on_with_ten_ads_an_answer(self, linkedin):
        linkedin.fill("werkstudent nrw", student(13))
        linkedin.fill("trainee", ["Trainee Data Science"], first_id=7000)
        linkedin.answers = {1: "<html>something else" + "x" * 2000, 2: "<html>something else" + "x" * 2000}
        found = scrapers.scrape_linkedin(with_inbox=False)
        assert len(found) == 14 and linkedin.of("werkstudent nrw") == [0, 0, 0, 10]
        assert scrapers.LINKEDIN_REPORT["result_page_unread"]
        assert "10 ads an answer instead of 60" in scrapers.linkedin_lane_warnings()[0]

    def test_one_alone_is_waited_out(self, linkedin):
        linkedin.fill("werkstudent nrw", student(80))
        linkedin.answers = {1: "<html>something else" + "x" * 2000}
        scrapers.scrape_linkedin(with_inbox=False)
        assert linkedin.of("werkstudent nrw") == [0, 0, 60, 70] and not scrapers.LINKEDIN_REPORT["result_page_unread"]


class TestWhatTheEmailSays:
    def test_linkedins_own_count_stands_beside_what_was_read(self, linkedin):
        linkedin.fill("werkstudent", student(60) + ["Werkstudent Verkauf"] * 140)
        scrapers.scrape_linkedin(with_inbox=False)
        note = scrapers.linkedin_lane_note()
        assert note == ("LinkedIn: 80 of 200 matching ads read, the most likely ones first. 7 of 7 lists and 30 of 30 "
                        "other searches were finished.")
        scrapers.LINKEDIN_REPORT.update(cut_short=4, reasons={"refused": 3, "time": 1}, done=33, waiting=12)
        assert scrapers.linkedin_lane_note().endswith("26 of 30 other searches were finished (LinkedIn refused further "
                                                      "requests); the rest follows. 12 ads came from the LinkedIn reads in between.")
        assert not scrapers.linkedin_lane_warnings()

    def test_a_list_whose_first_page_was_read_is_no_warning(self, linkedin):
        owed = {"all|werkstudent": [{"since": "2026-12-28T06:00:00+00:00", "until": "2026-12-28T10:00:00+00:00",
                                     "read": 60, "state": "open", "said": ""}]}
        assert scrapers._li_owed_sentences(owed) == []
        owed["all|werkstudent"][0]["state"] = "lost"
        assert "lost hours" in scrapers._li_owed_sentences(owed)[0]

    def test_the_email_shows_eight_notes_and_the_weekly_check_first(self, entry, monkeypatch):
        import notifier
        notes = [f"note {n}" for n in range(10)]
        for html in (notifier._build_html([], [], notes, []),):
            assert "note 7" in html and "note 8" not in html
        rows = entry([role("Werkstudent Data Science")])
        monkeypatch.setenv("JOBHUNTER_COVERAGE_CHECK", "now")
        monkeypatch.setattr(main, "scrape_all", lambda: [dict(r) for r in rows])
        for name in ("read_text", "write_text", "append_line"):
            monkeypatch.setattr(main.storage, name, lambda *a, **k: None)
        monkeypatch.setattr(main, "_load_run_history", lambda: [])
        assert main.node_scrape({})["run_notes"][0].startswith("Weekly check from outside")

    def test_the_new_page_stands_in_the_list_of_addresses_checked_against_robots(self):
        import robots_audit
        assert "LinkedIn results" in open(robots_audit.__file__, encoding="utf-8").read()


# -- Texts from another copy ----------------------------------------------------------------
def ad(title, company, text=TEXT, **more):
    return {"id": more.pop("id", title + company), "title": title, "company": company, "location": "Berlin, Germany",
            "url": "https://www.linkedin.com/jobs/view/1", "source": "linkedin", "description": text, **more}


@pytest.fixture
def lookup(monkeypatch):
    monkeypatch.setenv("JOBHUNTER_TEXT_LOOKUP", "on")
    monkeypatch.setenv("JOBHUNTER_OPEN_INDEX", "on")
    monkeypatch.setattr(scrapers, "_JOBSPY_PARTIAL", [])
    monkeypatch.setattr(text_lookup.time, "sleep", lambda s: None)
    calls = []
    answer = {"data": {"data": []}, "status": 200}

    def ask(url, params, until):
        calls.append(params["q"])
        return answer["data"], answer["status"]
    monkeypatch.setattr(open_index, "_ask", ask)
    text_lookup.begin()
    return SimpleNamespace(calls=calls, answer=answer)


class TestAnotherCopy:
    def test_indeeds_row_of_this_run_gives_the_text_without_a_request(self, lookup):
        scrapers._JOBSPY_PARTIAL.append(ad("Werkstudent (m/w/d) Data Science", "Acme GmbH", source="indeed"))
        row = ad("Werkstudent Data Science (all genders)", "ACME", text="", _stub=True)
        assert text_lookup.fill(row) and row["description"] == TEXT[:5000] and not lookup.calls
        assert row["_text_from"] == "Indeed" and "_stub" not in row

    def test_rows_that_indeed_adds_later_are_found_too(self, lookup):
        row = ad("Werkstudent Data Science", "Acme", text="")
        assert not text_lookup.fill(row)
        scrapers._JOBSPY_PARTIAL.append(ad("Werkstudent Data Science", "Acme SE", source="indeed"))
        assert text_lookup.fill(row) and len(lookup.calls) == 1      # the index is asked once for one ad

    def test_the_index_is_asked_with_the_employer_and_the_title(self, lookup):
        lookup.answer["data"] = {"data": [ad("Data Science Intern", "Other AG"), ad("Data Science Intern", "Acme AG")]}
        row = ad("Data Science Intern (m/f/d)", "Acme AG", text="")
        assert text_lookup.fill(row) and lookup.calls == ["acme Data Science Intern"]
        assert row["_text_from"] == "FreeHire"
        assert "1 of 1 LinkedIn ads got their text" in text_lookup.line()

    @pytest.mark.parametrize("title,company", [
        ("Werkstudent Data Engineering", "Acme"),            # another job
        ("Praktikum Data Science", "Acme"),                  # another form
        ("Senior Data Science Lead", "Acme"),
        ("Werkstudent Data Science", "Umbrella"),            # another employer
        ("Werkstudent Data Science Berlin Team", "Acme Energy")])   # a sister company, the titles differ
    def test_another_job_or_employer_is_no_copy(self, lookup, title, company):
        scrapers._JOBSPY_PARTIAL.append(ad(title, company, source="indeed"))
        assert not text_lookup.fill(ad("Werkstudent Data Science", "Acme", text=""))

    @pytest.mark.parametrize("title,place,found", [
        ("Werkstudent IT (m/w/d)", "Berlin, BE, DE", True),            # a short title in the same town
        ("Werkstudent IT (m/w/d)", "Hamburg, HH, DE", False),          # ... and in another: it can be another job
        ("Werkstudent (m/w/d)", "Berlin, BE, DE", False),              # names no work at all
        ("Werkstudent IT (m/f/d)", "Berlin, BE, DE", False)])          # the English version of a German ad
    def test_a_short_title_needs_the_same_town(self, lookup, title, place, found):
        scrapers._JOBSPY_PARTIAL.append({**ad(title, "Acme", source="indeed"), "location": place})
        row = ad("Werkstudent (m/w/d)" if title == "Werkstudent (m/w/d)" else "Werkstudent (m/w/d) IT", "Acme", text="")
        assert text_lookup.fill(row) is found

    @pytest.mark.parametrize("towns,found", [
        (("Erlangen, BY, DE",), False),                               # one ad for another town: it can be another team
        (("Erlangen, BY, DE", "Hamburg, HH, DE"), True),              # one text for several towns
        (("Erlangen, BY, DE", "München, BY, DE"), True), (("Deutschland",), True), (("DE",), True)])
    def test_another_towns_ad_counts_only_when_the_text_is_the_same_everywhere(self, lookup, towns, found):
        for n, town in enumerate(towns):
            scrapers._JOBSPY_PARTIAL.append({**ad("Werkstudent Data Science", "Siemens", source="indeed", id=str(n)), "location": town})
        assert text_lookup.fill({**ad("Werkstudent Data Science", "Siemens", text=""), "location": "Munich, Bavaria, Germany"}) is found

    def test_munich_is_muenchen(self, lookup):
        scrapers._JOBSPY_PARTIAL.append({**ad("Werkstudent IT", "Acme", source="indeed"), "location": "München, BY, DE"})
        assert text_lookup.fill({**ad("Werkstudent IT", "Acme", text=""), "location": "Greater Munich Metropolitan Area"})

    def test_copies_with_different_texts_give_none_unless_one_has_exactly_this_title(self, lookup):
        other = "Du berätst Kunden im Vertrieb und erstellst Angebote für unsere Produkte im ganzen Land. " * 9
        scrapers._JOBSPY_PARTIAL.extend([ad("Data Operator Intern Robotics", "Acme", source="indeed", id="1"),
                                         ad("Data Operator Intern: Robotics", "Acme", other, source="indeed", id="2")])
        assert not text_lookup.fill(ad("Data Operator Intern, Robotics", "Acme", text="", id="a"))
        row = ad("Data Operator  Intern: Robotics", "Acme", text="", id="b")
        assert text_lookup.fill(row) and row["description"].startswith("Du berätst")

    @pytest.mark.parametrize("ours,theirs", [
        (("Werkstudent Softwareentwicklung", "Siemens", "München"), ("Werkstudent Softwareentwicklung", "Siemens Energy", "Erlangen")),
        (("Werkstudent IT", "Müller", "Ulm"), ("Werkstudent IT", "Müller Milch", "Aretsried")),
        (("Software Engineer Backend", "Acme", "Berlin"), ("Senior Software Engineer Backend", "Acme", "Berlin")),
        (("Data Analyst Sales", "Acme", "Berlin"), ("Junior Data Analyst Sales", "Acme", "Berlin")),
        (("Werkstudent Data Science", "Acme", "Berlin"), ("Werkstudent Data Science Marketing", "Acme", "Berlin")),
        (("Werkstudent (m/w/d)", "Bosch", "Stuttgart"), ("Werkstudent (w/m/d)", "Bosch", "Hildesheim"))])
    def test_near_misses_are_other_jobs(self, ours, theirs):
        def row(title, company, place):
            return {"title": title, "company": company, "location": place}
        assert not text_lookup._same(row(*ours), row(*theirs)) and not text_lookup._same(row(*theirs), row(*ours))

    def test_a_refusal_ends_the_lookups_of_the_run(self, lookup):
        lookup.answer.update(data=None, status=429)
        assert not text_lookup.fill(ad("Data Intern", "Acme", text="")) and not text_lookup.fill(ad("AI Intern", "Acme", text=""))
        assert len(lookup.calls) == 1 and "left alone" in text_lookup.line()

    def test_a_run_asks_for_a_limited_number_of_ads(self, lookup, monkeypatch):
        monkeypatch.setattr(text_lookup, "_MOST", 3)
        for n in range(6):
            text_lookup.fill(ad(f"Data Intern {'abcdef'[n]}xyz", "Acme", text=""))
        assert len(lookup.calls) == 3

    def test_an_ad_with_its_text_is_left_as_it_is(self, lookup):
        row = ad("Data Intern", "Acme", text="x" * 500)
        assert text_lookup.fill(row) and row["description"] == "x" * 500 and not lookup.calls

    def test_switched_off_nothing_is_looked_up(self, lookup, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_TEXT_LOOKUP", "off")
        assert not text_lookup.fill(ad("Data Intern", "Acme", text="")) and not lookup.calls

    def test_a_failure_leaves_the_ad_to_its_page(self, lookup, monkeypatch):
        monkeypatch.setattr(ad_texts, "title_words", lambda *a: 1 / 0)
        scrapers._JOBSPY_PARTIAL.append(ad("Data Intern", "Acme", source="indeed"))
        assert not text_lookup.fill(ad("Data Intern", "Acme", text=""))


class TestTheLaneLooksThereFirst:
    def test_no_page_is_asked_for_an_ad_with_another_copy(self, linkedin, lookup):
        linkedin.fill("werkstudent", ["Werkstudent Data Science", "Werkstudent Machine Learning"])
        scrapers._JOBSPY_PARTIAL.append(ad("Werkstudent Data Science", "Firma 1000", source="indeed"))
        found = scrapers.scrape_linkedin(with_inbox=False)
        assert len(linkedin.pages) == 1 and all(j["description"] for j in found)
        assert scrapers.LINKEDIN_REPORT["texts_elsewhere"] == 1

    def test_wanted_ads_of_earlier_runs_are_looked_up_before_six_pages_are_asked(self, linkedin, lookup, monkeypatch):
        names = "alpha bravo charlie delta echo foxtrot golf hotel india juliett".split()
        rows = [ad("Werkstudent Data Science", f"{w} Labs", text="", id=w, url=f"https://www.linkedin.com/jobs/view/{n}")
                for n, w in enumerate(names)]
        scrapers._JOBSPY_PARTIAL.extend(ad(r["title"], r["company"], source="indeed") for r in rows[:3])
        monkeypatch.setattr(scrapers, "WAITING_TEXTS", rows)
        found = scrapers.scrape_linkedin(with_inbox=False)
        report = scrapers.LINKEDIN_REPORT["waiting_texts"]
        assert (report["elsewhere"], report["asked"], report["got"]) == (3, 6, 6)
        assert len(found) == 9

    def test_a_waiting_ad_found_again_in_this_read_is_not_handed_over_twice(self, linkedin, lookup, monkeypatch):
        linkedin.fill("werkstudent", ["Werkstudent Data Science"])
        monkeypatch.setattr(scrapers, "WAITING_TEXTS", [ad("Werkstudent Data Science", "Firma 1000", text="", id="old",
                                                           url="https://www.linkedin.com/jobs/view/4400001000")])
        assert len(scrapers.scrape_linkedin(with_inbox=False)) == 1 and len(linkedin.pages) == 1

    def test_a_title_that_gets_no_text_is_not_looked_up(self, linkedin, lookup):
        linkedin.fill("data and ai titles", ["Head of Data Engineering", "Senior Director Data Science"])
        scrapers.scrape_linkedin(with_inbox=False)
        assert not lookup.calls and not linkedin.pages

    def test_the_later_text_fetch_looks_there_too(self, lookup, monkeypatch):
        scrapers._JOBSPY_PARTIAL.append(ad("Werkstudent Data Science", "Acme", source="indeed"))
        asked = []
        monkeypatch.setattr(scrapers, "_enrich_jobspy_descriptions",
                            lambda jobs, **kw: asked.extend(j["id"] for j in jobs if len(j["description"]) < 400))
        rows = [ad("Werkstudent Data Science", "Acme", text="", id="a"), ad("Werkstudent Statistik", "Beta", text="", id="b")]
        assert main._fill_missing_bodies(rows) == ["b"]
        assert asked == ["b"] and rows[0]["_text_fetched"]


# -- Indeed's lists -----------------------------------------------------------------------------
class Indeed:
    def __init__(self):
        self.lists, self.asked, self.fail, self.reports = {}, [], {}, {}

    def search(self, **kw):
        word, place = kw["search_term"], kw["location"]
        self.asked.append((word, place, kw["hours_old"], kw.get("distance")))
        assert kw["site_name"] == ["indeed"] and kw["results_wanted"] == 1000
        key = (word, place)
        if self.fail.get(key, 0) > 0:
            self.fail[key] -= 1
            raise RuntimeError("no answer")
        rows = self.lists.get(key, [])
        table = pd.DataFrame([{"site": "indeed", "job_url": f"https://de.indeed.com/viewjob?jk={i}", "title": t,
                               "company": "Acme", "location": "Berlin, BE, DE", "description": TEXT,
                               "date_posted": "2026-12-28", "job_url_direct": ""} for i, t in rows])
        if key in self.reports:
            table.attrs["errors"] = {"indeed": self.reports[key]}
        return table


@pytest.fixture
def indeed(monkeypatch):
    import sys
    site = Indeed()
    monkeypatch.setenv("JOBHUNTER_INDEED_LISTS", "on")

    def scrape_jobs(site_name=None, search_term=None, location=None, distance=50, results_wanted=15, hours_old=None,
                    country_indeed="usa", fetch_description=False, verbose=0):
        given = dict(site_name=site_name, search_term=search_term, location=location, results_wanted=results_wanted,
                     hours_old=hours_old)
        return site.search(**given, **({"distance": distance} if distance != 50 else {}))
    monkeypatch.setitem(sys.modules, "jobspy", SimpleNamespace(scrape_jobs=scrape_jobs))
    monkeypatch.setattr(indeed_lists.time, "sleep", lambda s: None)
    monkeypatch.setattr(scrapers, "_JOBSPY_PARTIAL", [])
    monkeypatch.setattr(scrapers, "_ABANDONED", set())
    monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", set())
    monkeypatch.setattr(sweep.storage, "read_text", lambda name: None)
    sweep.begin()
    yield site
    indeed_lists.REPORT.clear()


class TestIndeedsLists:
    def test_every_word_is_asked_once_for_all_of_germany_and_a_week_the_first_time(self, indeed):
        indeed.lists[("werkstudent", "Germany")] = [(1, "Werkstudent Data"), (2, "Werkstudent Lager")]
        indeed.lists[("student", "Germany")] = [(1, "Werkstudent Data")]
        found = scrapers.scrape_indeed()
        assert [(w, p) for w, p, _h, _d in indeed.asked] == [(w, "Germany") for w in indeed_lists.WORDS]
        assert {h for _w, _p, h, _d in indeed.asked} == {168}
        assert [j["title"] for j in found] == ["Werkstudent Data", "Werkstudent Lager"]      # each ad once
        assert len(set(indeed_lists.WORDS)) == len(indeed_lists.WORDS) < 84

    def test_later_a_list_asks_for_two_days_or_for_the_time_since_it_was_read(self, indeed, monkeypatch):
        def mark(hours):
            when = (sweep.run_start() - timedelta(hours=hours)).isoformat()
            return {"covered": when, "asked": when}
        monkeypatch.setattr(sweep, "_marks", {f"board|indeed|{w}".lower(): mark(7) for w in indeed_lists.WORDS})
        sweep._marks["board|indeed|praktikum"] = mark(90)
        scrapers.scrape_indeed()
        hours = {w: h for w, _p, h, _d in indeed.asked}
        assert hours["werkstudent"] == 48 and hours["praktikum"] == 92

    def test_a_list_near_indeeds_limit_is_asked_by_state_too(self, indeed, monkeypatch):
        monkeypatch.setattr(indeed_lists, "_FULL", 3)
        indeed.lists[("werkstudent", "Germany")] = [(n, "Werkstudent Data") for n in range(3)]
        indeed.lists[("werkstudent", "Bayern")] = [(2, "Werkstudent Data"), (9, "Werkstudent KI")]
        found = scrapers.scrape_indeed()
        states = [(p, d) for w, p, _h, d in indeed.asked if w == "werkstudent" and p != "Germany"]
        assert states == [(s, 5) for s in indeed_lists.STATES] and len(states) == 16
        assert len(found) == 4 and indeed_lists.REPORT["by_state"] == ["werkstudent"]

    def test_a_search_that_fails_is_asked_once_more(self, indeed):
        indeed.lists[("praktikum", "Germany")] = [(5, "Praktikum KI")]
        indeed.fail[("praktikum", "Germany")] = 1
        assert len(scrapers.scrape_indeed()) == 1 and not indeed_lists.warnings()

    def test_a_list_that_could_not_be_read_is_not_marked_and_the_email_says_so(self, indeed):
        indeed.lists[("werkstudent", "Germany")] = [(1, "Werkstudent Data")]
        indeed.fail[("praktikum", "Germany")] = 9
        indeed.reports[("junior", "Germany")] = "blocked"
        scrapers.scrape_indeed()
        marks = sweep.outcomes("board|indeed|")
        assert marks["board|indeed|werkstudent"]["complete"]
        assert not marks["board|indeed|praktikum"]["complete"] and not marks["board|indeed|junior"]["complete"]
        (warning,) = indeed_lists.warnings()
        assert "2 of" in warning and "praktikum, junior" in warning and "asks for these hours again" in warning

    def test_the_pages_read_before_an_error_are_kept_and_the_list_is_asked_again(self, indeed):
        indeed.lists[("junior", "Germany")] = [(1, "Junior Data Analyst")]
        indeed.reports[("junior", "Germany")] = "page 2 failed"
        assert [j["title"] for j in scrapers.scrape_indeed()] == ["Junior Data Analyst"]
        assert not sweep.outcomes("board|indeed|junior")["board|indeed|junior"]["complete"]
        assert [w for w, *_ in indeed.asked].count("junior") == 2 and "junior" in indeed_lists.warnings()[0]

    def test_no_ads_at_all_is_a_warning(self, indeed):
        scrapers.scrape_indeed()
        assert indeed_lists.warnings()[0].startswith("Indeed gave no ads at all") and indeed_lists.note() == ""

    def test_a_reading_the_run_did_not_wait_for_marks_nothing(self, indeed):
        scrapers._ABANDONED.add("scrape_indeed")
        scrapers.scrape_indeed()
        assert sweep.outcomes("board|indeed|") == {}

    def test_past_its_time_the_rest_waits_for_the_next_run(self, indeed):
        ticks = iter(range(0, 100000, 100))
        indeed_lists.read(clock=lambda: next(ticks))
        assert 0 < len(indeed.asked) < 10 and indeed_lists.REPORT["unread"]

    def test_the_switch_brings_back_the_keyword_searches(self, indeed, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_INDEED_LISTS", "off")
        called = []
        monkeypatch.setattr(scrapers, "scrape_jobspy", lambda sites: called.append(sites) or [])
        assert scrapers.scrape_indeed() == [] and called == [("indeed",)] and not indeed.asked

    def test_the_note_counts_lists_and_ads(self, indeed):
        indeed.lists[("werkstudent", "Germany")] = [(1, "Werkstudent Data")]
        scrapers.scrape_indeed()
        assert indeed_lists.note() == (f"Indeed: {len(indeed_lists.WORDS)} of {len(indeed_lists.WORDS)} lists read to the "
                                       "end (1 student, internship, beginner and data ads).")


class TestWhatPassesTheFilters:
    @pytest.mark.parametrize("title,text,kept", [
        ("Werkstudent Restaurant (Systemgastronomie)", "Du servierst Burger.", False),
        ("Praktikum Redaktion", "Du schreibst Nachrichten.", False),
        ("Praktikum Controlling", "Du arbeitest mit SQL und Excel.", True),
        ("Werkstudent (m/w/d)", "You write Java and React code.", True),
        ("Student Assistant", "C++ and machine vision for our robots.", True),
        ("Praktikum Prozessmanagement", "Dashboards, Reporting, Power Platform.", True),
        ("Werkstudent Controlling", "Reporting, dashboards, database.", True),
        ("Werkstudent Personal", "Bewirb dich auf www.acme.net.", False),
        ("Werkstudent Data Science", "", True),
        ("Werkstudent Digitalisierung", "", True)])
    def test_an_ad_only_indeed_holds_must_be_about_tech_work(self, monkeypatch, title, text, kept):
        monkeypatch.setenv("JOBHUNTER_INDEED_LISTS", "on")
        row = {"source": "indeed", "title": title, "description": text}
        assert main._index_row_is_tech(row) is kept
        assert main._index_row_is_tech({**row, "_seen_on": ["indeed", "linkedin"]})
        monkeypatch.setenv("JOBHUNTER_INDEED_LISTS", "off")
        assert main._index_row_is_tech(row)

    def rows(self, n, word="werkstudent", title="Werkstudent Data Science"):
        old = (sweep.run_start() - timedelta(days=5)).strftime("%Y-%m-%d")
        return [{"id": str(i), "title": title, "company": "Acme", "location": "Köln", "source": "indeed",
                 "posted_at": old, "_board": f"board|indeed|{word}", "url": f"https://de.indeed.com/viewjob?jk={i}"}
                for i in range(n)]

    def test_the_backlog_of_the_first_reading_has_a_limit_of_its_own(self, monkeypatch):
        monkeypatch.setattr(main, "_TIMED_FIRST_CAP", 5)
        monkeypatch.setattr(main, "_NEW_ON_BOARD_CAP", 2)
        monkeypatch.setattr(sweep, "_marks", {})
        rows = self.rows(4, title="Buchhalter") + self.rows(3)
        board = [{**r, "id": f"b{r['id']}", "_board": "board|greenhouse|acme"} for r in self.rows(3)]
        assert main._mark_new_on_read_boards(rows + board) == (2, 1)
        assert [bool(r.get("_new_on_board")) for r in rows] == [True, True, False, False, True, True, True]
        assert all(main._is_fresh_enough(r) is bool(r.get("_new_on_board")) for r in rows)

    @pytest.mark.parametrize("hours", [7, 90])
    def test_later_an_ad_new_on_a_list_passes_with_an_old_date(self, monkeypatch, hours):
        """Also after a gap of days: the list was asked for all of it. Not on an employer's board."""
        when = (sweep.run_start() - timedelta(hours=hours)).isoformat()
        monkeypatch.setattr(sweep, "_marks", {"board|indeed|werkstudent": {"covered": when},
                                              "board|greenhouse|acme": {"covered": when}})
        monkeypatch.setattr(main, "_NEW_ON_BOARD_CAP", 1)
        rows = self.rows(3)
        board = {**self.rows(1)[0], "id": "b", "_board": "board|greenhouse|acme"}
        main._mark_new_on_read_boards(rows + [board])
        assert all(main._is_fresh_enough(r) for r in rows) and main._is_fresh_enough(board) is (hours == 7)

    def test_the_statistics_line_holds_the_reading(self, monkeypatch):
        monkeypatch.setitem(indeed_lists.REPORT, "lists", 3)
        assert main._lists_stats("indeed_lists")["lists"] == 3
        indeed_lists.REPORT.clear()


def test_the_lists_ask_for_what_the_configured_searches_asked():
    """Every configured search for a student, internship or beginner job names a word that has a list."""
    names = " ".join(indeed_lists.WORDS).lower().replace('"', "")
    form = [q for q in config.SEARCH_QUERIES if scrapers._LI_IN_A_LIST.search(q)]
    assert len(form) > 50
    for query in form:
        assert any(w.strip('"').lower() in query.lower() for w in indeed_lists.STUDENT + indeed_lists.INTERN
                   + indeed_lists.ENTRY) or "hilfskraft" in names, query


# -- The Bundesagentur's lists --------------------------------------------------------------------
class Agency:
    """Answers the search and the ad pages of the Bundesagentur."""

    def __init__(self):
        self.lists, self.asked, self.texts, self.refuse = {}, [], [], set()

    @staticmethod
    def item(ref, title, home=None, region="BAYERN", town="München"):
        out = {"referenznummer": ref, "stellenangebotsTitel": title, "firma": "Acme GmbH",
               "stellenlokationen": [{"adresse": {"ort": town, "region": region, "land": "DEUTSCHLAND"}}],
               "veroeffentlichungszeitraum": {"von": "2026-12-28"}}
        return out if home is None else {**out, "homeofficemoeglich": home}

    def get(self, url, params=None, headers=None, timeout=None):
        assert url == scrapers._BA_SEARCH_URL and headers["X-API-Key"]
        name = params.get("was") or params["angebotsart"]
        if "wo" in params or "arbeitszeit" in params:
            name = f"old {name}"
        self.asked.append((name, params["page"], params["veroeffentlichtseit"]))
        if name in self.refuse:
            return SimpleNamespace(status_code=403)
        rows = self.lists.get(name, [])
        page = rows[(params["page"] - 1) * 100:params["page"] * 100]
        return SimpleNamespace(status_code=200, json=lambda: {"ergebnisliste": page, "maxErgebnisse": len(rows)})


@pytest.fixture
def agency(monkeypatch):
    site = Agency()
    monkeypatch.setenv("JOBHUNTER_BA_LISTS", "on")
    monkeypatch.setattr(scrapers, "_guarded_get", site.get)
    monkeypatch.setattr(scrapers, "_ba_enrich", lambda ref: site.texts.append(ref) or {"description": TEXT, "apply_url": "https://acme.de"})
    monkeypatch.setattr(scrapers.time, "sleep", lambda s: None)
    monkeypatch.setattr(ba_lists.time, "sleep", lambda s: None)
    monkeypatch.setattr(scrapers, "TEXT_RANK", main._text_rank)
    monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", set())
    monkeypatch.setattr(scrapers, "_ABANDONED", set())
    monkeypatch.setattr(sweep.storage, "read_text", lambda name: None)
    sweep.begin()
    yield site
    ba_lists.REPORT.clear()


class TestTheAgencysLists:
    def test_the_agencys_own_class_is_read_to_its_end_and_each_ad_once(self, agency):
        agency.lists[34] = [agency.item(f"a{n}", f"Praktikum Data {n}") for n in range(205)]
        agency.lists["Praktikum"] = agency.lists[34][:3]
        rows = ba_lists.read()
        assert [a for a in agency.asked if a[0] == 34] == [(34, 1, 7), (34, 2, 7), (34, 3, 7)]
        assert len(rows) == 205 and len({r["url"] for r in rows}) == 205
        assert rows[0]["description"] == TEXT[:5000] and rows[0]["apply_url"] == "https://acme.de"
        assert rows[0]["_board"] == "board|arbeitsagentur|internships, trainees, students"

    def test_the_owners_rule_on_places_stays(self, agency):
        agency.lists[34] = [
            agency.item("1", "Praktikum Data", home=False), agency.item("2", "Werkstudent Data", home=False),
            agency.item("3", "Werkstudent Data", home=True), agency.item("4", "Werkstudent Data"),
            agency.item("5", "Werkstudent IT", home=False, region="NORDRHEIN_WESTFALEN", town="Essen"),
            agency.item("6", "Koch (m/w/d)")]
        rows = {r["url"].rsplit("/", 1)[-1]: r for r in ba_lists.read()}
        assert set(rows) == {"1", "3", "4", "5"} and ba_lists.REPORT["other_places"] == 1
        assert rows["3"]["description"].startswith("[Homeoffice möglich]\n")

    def test_texts_go_to_new_ads_and_tech_titles_first(self, agency, monkeypatch):
        monkeypatch.setattr(ba_lists, "_TEXTS", 2)
        agency.lists[34] = [agency.item("1", "Praktikum Marketing"), agency.item("2", "Junior Data Analyst"),
                            agency.item("3", "Praktikum Data Science")]
        assert [r["title"] for r in ba_lists.read()] == ["Junior Data Analyst", "Praktikum Data Science"]
        assert agency.texts == ["3", "2"] and ba_lists.REPORT["waiting"] == 1
        # What waits for its text is not handed on, and its list is asked for the week again.
        key = "board|arbeitsagentur|internships, trainees, students"
        assert not sweep.outcomes(key)[key]["complete"] and not ba_lists.warnings()
        assert sweep.outcomes("board|arbeitsagentur|junior")["board|arbeitsagentur|junior"]["complete"]
        agency.texts.clear()
        known = {scrapers.make_id(f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{ref}", title, "Acme GmbH")
                 for ref, title in (("3", "Praktikum Data Science"), ("2", "Junior Data Analyst"))}
        monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", known)
        ba_lists.read()
        assert agency.texts == ["1"] and sweep.outcomes(key)[key]["complete"]

    def test_after_a_refusal_nothing_more_is_asked(self, agency):
        agency.refuse = {"Werkstudent"}
        agency.lists[34] = [agency.item("1", "Praktikum Data")]
        assert scrapers.scrape_arbeitsagentur() == [] and len(agency.asked) == 2 and not agency.texts
        assert "it refused" in ba_lists.warnings()[0] and ba_lists.REPORT["waiting"] == 1

    def test_a_first_reading_over_several_runs_loses_nothing(self, agency, monkeypatch):
        """500 new ads five days old, 300 texts a run: the 200 held back pass the age rule seven hours later."""
        store = {}
        monkeypatch.setattr(sweep.storage, "write_text", lambda name, text: store.__setitem__(name, text))
        monkeypatch.setattr(sweep.storage, "read_text", lambda name: store.get(name))
        monkeypatch.setattr(scrapers, "_ba_posted_at", lambda item: "2026-12-23")
        agency.lists[34] = [agency.item(f"r{n}", f"Werkstudent Data {n}") for n in range(500)]
        start, handed, kept = datetime(2026, 12, 29, 9, tzinfo=timezone.utc), [], 0
        for hours in (0, 7, 24):
            sweep.begin(start + timedelta(hours=hours))
            new = [r for r in ba_lists.read() if r["id"] not in scrapers.KNOWN_JOB_IDS]
            main._mark_new_on_read_boards(new)
            assert not any(main._fresh_by_date(r) for r in new)
            kept += sum(main._is_fresh_enough(r) for r in new)
            handed.append(len(new))
            scrapers.KNOWN_JOB_IDS |= {r["id"] for r in new}
            sweep.save()
        assert handed == [300, 200, 0] and kept == 500
        assert {d for name, _p, d in agency.asked if name == 34} == {7, 1}      # the week again, then one day

    def test_a_refusal_on_an_ad_page_ends_the_run_as_well(self, agency, monkeypatch):
        def refused(ref):
            agency.texts.append(ref)
            scrapers._PAGE_STATUS.code = 429
            return {}
        monkeypatch.setattr(scrapers, "_ba_enrich", refused)
        agency.lists[34] = [agency.item(str(n), f"Praktikum Data {n}") for n in range(20)]
        assert scrapers.scrape_arbeitsagentur() == [] and len(agency.texts) == 1
        assert ba_lists.REPORT["waiting"] == 20 and len(agency.asked) == len(ba_lists.LISTS)

    def test_ad_pages_that_do_not_answer_are_left_for_the_next_run(self, agency, monkeypatch):
        monkeypatch.setattr(scrapers, "_ba_enrich", lambda ref: agency.texts.append(ref) or {})
        agency.lists[34] = [agency.item(str(n), f"Praktikum Data {n}") for n in range(20)]
        assert len(ba_lists.read()) == 5 == len(agency.texts) and ba_lists.REPORT["waiting"] == 15

    @pytest.mark.parametrize("hours,days", [(7, 1), (17, 1), (30, 7), (150, 7), (190, 14)])
    def test_the_window_covers_the_time_since_the_last_read(self, agency, monkeypatch, hours, days):
        when = (sweep.run_start() - timedelta(hours=hours)).isoformat()
        monkeypatch.setattr(sweep, "_marks", {"board|arbeitsagentur|werkstudent": {"covered": when}})
        ba_lists.read()
        assert ("Werkstudent", 1, days) in agency.asked and ("Trainee", 1, 7) in agency.asked

    def test_a_list_that_fails_is_said_and_not_marked(self, agency, monkeypatch):
        agency.lists["Junior"] = [agency.item("1", "Junior Data Analyst")]
        get = agency.get
        monkeypatch.setattr(scrapers, "_guarded_get", lambda url, params=None, **kw: (
            SimpleNamespace(status_code=500) if params.get("angebotsart") else get(url, params=params, **kw)))
        assert len(ba_lists.read()) == 1
        key = "board|arbeitsagentur|internships, trainees, students"
        assert not sweep.outcomes(key)[key]["complete"]
        assert sweep.outcomes("board|arbeitsagentur|junior")["board|arbeitsagentur|junior"]["complete"]
        assert "1 of 18 lists could not be read" in ba_lists.warnings()[0] and "17 of 18" in ba_lists.note()

    def test_the_searches_for_regular_and_part_time_work_stay(self, agency):
        agency.lists[34] = [agency.item("1", "Praktikum Data", region="NORDRHEIN_WESTFALEN")]
        agency.lists["old Data"] = [agency.item("1", "Praktikum Data"), agency.item("9", "Data Analyst")]
        rows = {r["url"].rsplit("/", 1)[-1]: r for r in scrapers.scrape_arbeitsagentur()}
        assert rows["1"]["_part_time"] and rows["9"]["_part_time"]           # the agency's word on part-time work
        asked = {name for name, _p, _d in agency.asked}
        assert {f"old {q}" for q in scrapers.ARBEITSAGENTUR_PARTTIME_QUERIES} <= asked
        assert set(scrapers.ARBEITSAGENTUR_FULLTIME_QUERIES) <= asked
        assert not asked & {"Werkstudent Data Science", "old Werkstudent Data Science", "Working Student Data"}

    def test_the_switch_brings_back_the_keyword_searches(self, agency, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_BA_LISTS", "off")
        scrapers.scrape_arbeitsagentur()
        asked = {name for name, _p, _d in agency.asked}
        assert "old Werkstudent Data Science" in asked and "Studentische Aushilfe" not in asked


# -- Adzuna's lists -------------------------------------------------------------------------------------
@pytest.fixture
def adzuna(monkeypatch):
    site = SimpleNamespace(lists={}, asked=[], answer=200)

    def get(url, params=None, headers=None, timeout=None):
        page = int(url.rsplit("/", 1)[-1])
        name = params.get("title_only") or params.get("what_phrase") or params["what"]
        site.asked.append((name, page, params["max_days_old"]))
        assert params["sort_by"] == "date"
        rows = site.lists.get(name, [])[(page - 1) * 50:page * 50]
        return SimpleNamespace(status_code=site.answer, json=lambda: {"results": rows})
    monkeypatch.setenv("ADZUNA_APP_ID", "x")
    monkeypatch.setenv("ADZUNA_APP_KEY", "y")
    monkeypatch.setenv("JOBHUNTER_ADZUNA_LISTS", "on")
    monkeypatch.setattr(scrapers, "_guarded_get", get)
    monkeypatch.setattr(scrapers.time, "sleep", lambda s: None)
    monkeypatch.setattr(sweep.storage, "read_text", lambda name: None)
    sweep.begin()
    return site


def posting(n, title="Werkstudent Data", hours=1.0):
    return {"redirect_url": f"https://www.adzuna.de/details/{n}", "title": title, "company": {"display_name": "Acme"},
            "location": {"area": ["Deutschland", "Köln"]}, "description": "Python",
            "created": (sweep.run_start() - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")}


class TestAdzunasLists:
    def test_the_lists_take_turns_and_end_with_a_page_that_is_not_full(self, adzuna):
        adzuna.lists = {"werkstudent": [posting(n) for n in range(120)], "junior": [posting(900 + n) for n in range(50)]}
        assert len(scrapers.scrape_adzuna()) == 170
        names = [n for n, _p, _d in adzuna.asked]
        assert names[:8] == list(scrapers._ADZUNA_LISTS) and [a[:2] for a in adzuna.asked[8:]] == [
            ("werkstudent", 2), ("junior", 2), ("werkstudent", 3)]
        assert all(o["complete"] for o in sweep.outcomes("board|adzuna|").values())

    def test_a_list_is_read_back_to_its_last_read(self, adzuna, monkeypatch):
        when = (sweep.run_start() - timedelta(hours=24)).isoformat()
        monkeypatch.setattr(sweep, "_marks", {"board|adzuna|werkstudent": {"covered": when}})
        adzuna.lists = {"werkstudent": [posting(n, hours=n / 2) for n in range(500)]}
        scrapers.scrape_adzuna()
        assert [a for a in adzuna.asked if a[0] == "werkstudent"] == [("werkstudent", 1, 2), ("werkstudent", 2, 2)]
        assert sweep.outcomes("board|adzuna|werkstudent")["board|adzuna|werkstudent"]["complete"]

    def test_a_run_sends_no_more_than_its_share_of_the_month(self, adzuna, capsys):
        adzuna.lists = {name: [posting(k * 10000 + n) for n in range(2000)] for k, name in enumerate(scrapers._ADZUNA_LISTS)}
        scrapers.scrape_adzuna()
        assert len(adzuna.asked) == scrapers._ADZUNA_CALLS == 30
        assert "not read to the end: werkstudent" in capsys.readouterr().out
        assert not any(o["complete"] for o in sweep.outcomes("board|adzuna|").values())

    @pytest.mark.parametrize("status", [401, 429])
    def test_a_refusal_ends_it(self, adzuna, status):
        adzuna.answer = status
        assert scrapers.scrape_adzuna() == [] and len(adzuna.asked) == 1

    def test_the_switch_brings_back_the_searches(self, adzuna, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_ADZUNA_LISTS", "off")
        scrapers.scrape_adzuna()
        assert [n for n, _p, _d in adzuna.asked] == list(scrapers._ADZUNA_QUERIES)


# -- The open list of entry jobs, and the check from outside ----------------------------------------
def role(title, company="Acme GmbH", days=5, location="Köln, NRW, Germany", **more):
    posted = (sweep.run_start() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {"company": company, "title": title, "type": "Werkstudent", "city": "Köln", "location": location, "posted": posted,
            "raw_url": f"https://jobs.smartrecruiters.com/{company[:4]}/{abs(hash(title))}", "source": "smartrecruiters", **more}


@pytest.fixture
def entry(monkeypatch):
    monkeypatch.setenv("JOBHUNTER_ENTRY_LIST", "on")
    monkeypatch.setattr(scrapers, "_BOARDS_READ", {})
    monkeypatch.setattr(sweep.storage, "read_text", lambda name: None)
    sweep.begin()
    answer = {"data": None, "status": 200}
    monkeypatch.setattr(open_index, "_ask", lambda url, params, until: (answer["data"], answer["status"]))

    def read(roles):
        answer["data"] = {"roles": roles}
        return open_index.read_entry_list()
    read.answer = answer
    yield read
    coverage_check.REPORT.clear()


class TestNoGoodJobIsCutFromTheEmail:
    def scored(self, n):
        return [{"id": str(i), "title": f"Data Analyst {'abcdefghijklmnopqrstuvwxyz'[i % 26]}{i}", "company": f"Firma {i}",
                 "location": "Köln", "score": 60, "url": f"https://x.de/{i}", "source": "Board"} for i in range(n)]

    def test_a_long_day_is_sent_whole(self, monkeypatch):
        import application_kit
        monkeypatch.setattr(application_kit, "enrich_with_kits", lambda top, persist=True: None)
        monkeypatch.setattr(main, "_one_row_per_job", lambda jobs: jobs)
        out = main.node_rank({"scored": self.scored(120)})
        assert len(out["top"]) == 120 and "health_warnings" not in out
        out = main.node_rank({"scored": self.scored(153), "health_warnings": ["first"]})
        assert len(out["top"]) == 150 and out["health_warnings"][0] == "first"
        assert out["health_warnings"][1].startswith("3 more jobs reached 45 points than one email holds (150)")


class TestTheOpenListOfEntryJobs:
    def test_german_roles_of_the_last_weeks_with_a_link_to_the_employer(self, entry):
        rows = entry([role("Werkstudent Data"), role("Werkstudent KI", location="Wien, Austria"), role("Praktikum IT", days=40),
                      role("Junior Analyst", source="adzuna"), role("Trainee SAP", raw_url=""), role("Intern AI", posted="odd")])
        assert [r["title"] for r in rows] == ["Werkstudent Data", "Intern AI"]
        assert rows[0]["_stub"] and rows[0]["_board"] == "board|entryjobsdach|all" and rows[0]["source"] == "EntryJobsDACH"

    def test_an_answer_that_is_no_list_brings_nothing_and_marks_nothing(self, entry):
        entry.answer.update(status=503)
        assert open_index.read_entry_list() == [] and not scrapers._BOARDS_READ

    def test_the_switch(self, entry, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_ENTRY_LIST", "off")
        assert entry([role("Werkstudent Data")]) == []

    def test_it_runs_with_the_other_sources(self):
        source = open(scrapers.__file__, encoding="utf-8").read()
        assert "        scrape_entry_list," in source


class TestTheWeeklyCheckFromOutside:
    WANTED = staticmethod(lambda title: main._text_rank(title) <= 1)

    def test_what_another_source_brought_counts_as_found(self, entry, monkeypatch):
        rows = entry([role("Werkstudent Data Science"), role("Praktikum Machine Learning"), role("Junior Data Analyst"),
                      role("Werkstudent KI", days=1), role("Werkstudent Verkauf"), role("Intern Data Engineering", days=15)])
        audit = '{"title": "Werkstudent (m/w/d) Data Science", "company": "ACME", "source": "indeed", "seen_on": "indeed"}\n' \
                '{"title": "Praktikum Machine Learning", "company": "Acme", "source": "EntryJobsDACH", "seen_on": "EntryJobsDACH"}\nodd\n'
        day = f"audit_{(sweep.run_start() - timedelta(days=3)).date().isoformat()}.jsonl"
        monkeypatch.setattr(coverage_check.storage, "read_text", lambda name: audit if name == day else None)
        here = [{"title": "Junior Data Analyst", "company": "Acme GmbH", "source": "linkedin"}]
        assert coverage_check.check(rows + here, self.WANTED, sweep.run_start())["roles"] == 3
        assert coverage_check.REPORT["found"] == 2
        assert coverage_check.note().startswith("Weekly check from outside: 240 employers listed 3 student, internship and "
                                                "beginner tech jobs in Germany 2 to 10 days ago, and the pipeline had found 2")
        assert "(67%). Not found: Praktikum Machine Learning (Acme GmbH, Köln, NRW, Germany)." in coverage_check.note()

    @pytest.mark.parametrize("title,company,known", [
        ("Werkstudent (m/w/d) GenAI & Agentic AI", "SopraSteria1", True),
        ("Werkstudent GenAI & Agentic AI Consulting", "Sopra Steria SE", True),
        ("Werkstudent Buchhaltung", "Sopra Steria", False), ("Werkstudent GenAI & Agentic AI", "Sopra Bank", False)])
    def test_employers_and_titles_are_compared_loosely(self, title, company, known):
        role = {"title": "Werkstudent GenAI & Agentic AI (m/w/d)", "company": "Sopra Steria", "location": "Köln"}
        assert coverage_check._alike(role, {"title": title, "company": company, "location": ""}) is known

    def test_without_the_list_nothing_is_said(self, entry):
        assert coverage_check.check([], self.WANTED) == {} and coverage_check.note() == ""

    def test_once_a_week_in_the_first_email_run_of_monday(self, monkeypatch):
        monday, tuesday = datetime(2026, 12, 28, 9, tzinfo=timezone.utc), datetime(2026, 12, 29, 9, tzinfo=timezone.utc)
        assert coverage_check.due(True, monday) and not coverage_check.due(False, monday) and not coverage_check.due(True, tuesday)
        monkeypatch.setenv("JOBHUNTER_COVERAGE_CHECK", "off")
        assert not coverage_check.due(True, monday)
        monkeypatch.setenv("JOBHUNTER_COVERAGE_CHECK", "now")
        assert coverage_check.due(False, tuesday)

    def test_the_email_run_makes_it_with_its_own_rows(self, entry, monkeypatch):
        """The whole first step of an email run, with these rows as the sources' answer."""
        rows = entry([role("Werkstudent Data Science"), role("Praktikum Machine Learning")])
        here = {"id": "x", "title": "Werkstudent Data Science", "company": "Acme", "location": "Köln", "source": "linkedin",
                "description": TEXT, "url": "https://www.linkedin.com/jobs/view/1", "posted_at": ""}
        monkeypatch.setenv("JOBHUNTER_COVERAGE_CHECK", "now")
        monkeypatch.setattr(main, "scrape_all", lambda: [here] + [dict(r) for r in rows])
        for name in ("read_text", "write_text", "append_line"):
            monkeypatch.setattr(main.storage, name, lambda *a, **k: None)
        monkeypatch.setattr(main, "_load_run_history", lambda: [])
        monkeypatch.setattr(scrapers, "WATCHLIST_STATUS", {})
        state = main.node_scrape({})
        (line,) = [n for n in state["run_notes"] if n.startswith("Weekly check from outside")]
        assert "had found 1 of them by itself (50%)" in line and "Praktikum Machine Learning" in line


# -- Boards whose ads are pages of their own -----------------------------------------------------------
@pytest.fixture
def pages(monkeypatch):
    for name in ("PAGES_BEFORE", "PAGES_EMPTY", "PAGE_OF_ROW"):
        monkeypatch.setattr(scrapers, name, {})
    monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", set())
    state = SimpleNamespace(empty=set(), opened=[], code=200)

    def fetch(url):
        state.opened.append(url)
        scrapers._PAGE_STATUS.code = state.code
        return [] if url in state.empty else [scrapers.job(f"Ad {url}", "Acme", "Köln", url, "Board")]

    def run(urls, cap=3):
        """One run and what node_persist keeps of it."""
        for d in (scrapers.PAGES_BEFORE, scrapers.PAGES_EMPTY, scrapers.PAGE_OF_ROW):
            d.clear()
        state.opened.clear()
        rows = scrapers._read_pages("Board", scrapers._pages_to_read("Board", urls, cap), fetch)
        scrapers.KNOWN_JOB_IDS |= set(scrapers.PAGE_OF_ROW.values())
        for ids in (*scrapers.PAGES_BEFORE.values(), *scrapers.PAGES_EMPTY.values()):
            scrapers.KNOWN_JOB_IDS |= ids
        return list(state.opened), rows
    run.state = state
    return run


class TestPagesReadBefore:
    LIST = ["a", "b", "c", "d", "e", "f", "g"]

    def test_the_next_runs_go_on_where_this_one_stopped(self, pages):
        assert pages(self.LIST)[0] == ["a", "b", "c"]
        assert pages(self.LIST)[0] == ["d", "e", "f"]
        assert pages(["new"] + self.LIST)[0] == ["new", "g"]
        assert pages(["new"] + self.LIST)[0] == [] and len(scrapers.PAGES_BEFORE["Board"]) == 8

    def test_an_expired_page_is_asked_once_more_and_after_the_new_ones(self, pages):
        pages.state.empty = {"a"}
        assert pages(self.LIST)[0] == ["a", "b", "c"]
        assert pages(self.LIST)[0] == ["d", "e", "f"]
        assert pages(self.LIST)[0] == ["g", "a"]
        assert pages(self.LIST)[0] == []

    def test_a_site_that_gives_no_ad_at_all_is_noted_nowhere_and_counts_as_silent(self, pages):
        pages(self.LIST[:3])
        pages.state.empty = set(self.LIST + ["h", "i"])
        first = pages(self.LIST + ["h", "i"], cap=10)[0]
        assert len(first) == 6 and not scrapers.PAGES_EMPTY and not scrapers.PAGES_BEFORE
        assert pages(self.LIST + ["h", "i"], cap=10)[0] == first

    def test_a_page_that_was_refused_or_did_not_answer_stays_new(self, pages):
        pages.state.empty, pages.state.code = {"a"}, 503
        for _ in range(4):
            pages(self.LIST, cap=10)
        assert pages(self.LIST, cap=10)[0] == ["a"]

    def test_pages_that_always_fail_do_not_keep_the_others_from_being_read(self, pages):
        pages.state.empty, pages.state.code = {"a", "b", "c"}, 500
        assert pages(self.LIST)[0] == ["a", "b", "c"]
        assert pages(self.LIST)[0] == ["d", "e", "f"]
        assert pages(self.LIST)[0] == ["g", "a", "b"]

    def test_a_few_expired_pages_raise_no_alarm(self, pages):
        pages(self.LIST[:3])
        pages.state.empty = {"x"}
        pages(self.LIST[:3] + ["x"])
        assert len(scrapers.PAGES_BEFORE["Board"]) == 3

    def test_the_switch_opens_the_first_ones_every_time(self, pages, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_PAGE_MEMORY", "off")
        assert pages(self.LIST)[0] == pages(self.LIST)[0] == ["a", "b", "c"]

    def test_a_delivered_run_keeps_the_pages_and_leaves_out_those_that_wait(self, monkeypatch):
        store = {}
        for name in ("_body_retry_rows_update", "save_digested", "_record_shown", "_archive_postings", "_archive_scored",
                     "_write_audit", "_update_source_registry", "_record_run_stats"):
            monkeypatch.setattr(main, name, lambda *a, **k: None)
        monkeypatch.setattr(main, "_body_retry_update", lambda ids, state: {"waits"})
        monkeypatch.setattr(main, "_score_retry_update", lambda jobs, state: set())
        monkeypatch.setattr(main, "load_digested", lambda: {})
        monkeypatch.setattr(main, "save_seen", store.update)
        monkeypatch.setattr(main, "_by_hand_memory_on", lambda: False)
        monkeypatch.setattr(sweep, "save", lambda: None)
        import source_cadence
        monkeypatch.setattr(source_cadence, "save", lambda marks: None)
        monkeypatch.setattr(scrapers, "PAGE_OF_ROW", {"1": "page-1", "waits": "page-2", "copy": "page-3", "gone": "page-4"})
        monkeypatch.setattr(scrapers, "PAGES_BEFORE", {"Board": {"page-5"}})
        monkeypatch.setattr(scrapers, "PAGES_EMPTY", {"Board": {"void-6"}})
        main.node_persist({"seen": {}, "email_ok": True, "all_jobs": [{"id": "1", "_merged_ids": ["copy"]}, {"id": "waits"}]})
        assert set(store) == {"1", "copy", "page-1", "page-3", "page-5", "void-6"}

    def test_the_count_of_a_source_holds_the_ads_read_before(self, monkeypatch):
        """Otherwise a board without a new ad would look like a dead source."""
        monkeypatch.setattr(main, "scrape_all", lambda: [scrapers.job("Ad", "Acme", "Köln", "u", "Board")])
        for name in ("read_text", "write_text", "append_line"):
            monkeypatch.setattr(main.storage, name, lambda *a, **k: None)
        monkeypatch.setattr(main, "_load_run_history", lambda: [])
        monkeypatch.setattr(scrapers, "WATCHLIST_STATUS", {})
        monkeypatch.setattr(scrapers, "PAGES_BEFORE", {"Board": {"page-1", "page-2"}, "Quiet": {"page-3"}})
        assert main.node_scrape({})["src_counts"] == {"Board": 3, "Quiet": 1}


PLACES = [
    ('<span class="jobGeoLocation">Köln, NW, DE, 51149</span>', "Köln, NW, Germany"),
    ('<span class="jobGeoLocation">Austin, TX, US, 78702</span>', "Austin, TX, US"),
    ('<meta itemprop="streetAddress" content="Aachen, DE, 52062">', "Aachen, Germany"),
    ('<meta itemprop="addressLocality" content="Katowice"><meta itemprop="postalCode" content="40-202">'
     '<meta itemprop="addressCountry" content="PL">', "Katowice, PL"),
    ('<meta itemprop="streetAddress" content="SG, 048583">', "Office, SG"),
    ('<meta itemprop="streetAddress" content="DE, 10117">', "Germany"),
    ('<span class="jobGeoLocation">Germany</span>', ""), ("", "")]


class TestThePlaceOnThePage:
    @pytest.mark.parametrize("html,place", PLACES)
    def test_it_is_read_from_the_page(self, html, place):
        assert scrapers._rmk_place(scrapers.BeautifulSoup(html, "html.parser")) == place

    def test_an_ad_abroad_is_no_ad_in_germany(self, monkeypatch):
        page = '<meta property="og:title" content="Summer Intern AI"><span class="jobGeoLocation">Mumbai, IN, 400028</span>'
        monkeypatch.setattr(scrapers, "_guarded_get", lambda url, **kw: SimpleNamespace(status_code=200, text=page))
        monkeypatch.setattr(scrapers, "_RMK_REFUSED", {})
        monkeypatch.setattr(scrapers, "_RMK_ANSWERS", {})
        (row,) = scrapers._rmk_page("https://careers.ey.com/ey/job/Mumbai-Summer-Intern-AI/1/", "EY")
        from filters import is_foreign_location
        assert row["location"] == "Mumbai, IN" and is_foreign_location(row["location"])


# -- One test of titles for every reader ------------------------------------------------------------------
class TestOneTestOfTitles:
    @pytest.fixture(autouse=True)
    def _hook(self, monkeypatch):
        monkeypatch.setattr(scrapers, "TEXT_RANK", main._text_rank)

    @pytest.mark.parametrize("url,taken", [
        ("https://www.xing.com/jobs/hilden-werkstudent-cyber-security-awareness-154001", True),
        ("https://www.xing.com/jobs/muenchen-werkstudent-digitalisierung-energiebordnetz-154002", True),
        ("https://www.xing.com/jobs/koeln-werkstudent-verkauf-154003", False),
        ("https://www.xing.com/jobs/koeln-software-architekt-154004", False)])
    def test_xing(self, url, taken, monkeypatch):
        assert scrapers._xing_slug_wanted(url) is taken
        monkeypatch.setenv("JOBHUNTER_TITLE_TEST", "off")
        assert not scrapers._xing_slug_wanted(url)

    def test_arbeitnow(self, monkeypatch):
        items = [{"title": t, "slug": t, "url": t, "company_name": "Acme", "location": "Köln", "tags": [], "created_at": 0}
                 for t in ("Werkstudent - AI Manager Support", "Data Analyst", "Koch", "Senior Accountant")]
        monkeypatch.setattr(scrapers, "_guarded_get", lambda url, params=None, **kw: SimpleNamespace(
            status_code=200, json=lambda: {"data": items if params["page"] == 1 else []}))
        monkeypatch.setattr(scrapers.time, "sleep", lambda s: None)
        assert [r["title"] for r in scrapers.scrape_arbeitnow()] == ["Werkstudent - AI Manager Support", "Data Analyst"]

    def test_without_mains_test_the_readers_own_words_decide(self, monkeypatch):
        monkeypatch.setattr(scrapers, "TEXT_RANK", None)
        assert not scrapers._wanted_title("Werkstudent Data Science")

    @pytest.mark.parametrize("url,words", [
        ("https://x.de/jobs/werkstudent-it_support-123.html", "werkstudent it support 123"),
        ("https://x.de/jobs/praktikum-f%C3%BCr-data/", "praktikum für data")])
    def test_an_address_as_words(self, url, words):
        assert scrapers._slug_words(url) == words


class TestFeedsReadToTheirEnd:
    def feed(self, *items):
        rows = "".join(f"<item><title>{t} @ Acme [40.000 €]</title><link>https://g.de/{n}</link><pubDate>{d}</pubDate>"
                       f"<description>{TEXT}</description></item>" for n, (t, d) in enumerate(items))
        return SimpleNamespace(status_code=200, content=f"<rss><channel>{rows}</channel></rss>".encode())

    def test_germantechjobs_past_the_three_hundredth_and_back_two_weeks(self, monkeypatch):
        from email.utils import format_datetime
        now = datetime.now(timezone.utc)
        fresh, old = format_datetime(now - timedelta(days=3)), format_datetime(now - timedelta(days=20))
        items = [("Engineer", fresh)] * 400 + [("Werkstudent IT", fresh), ("Junior Analyst", old), ("Intern AI", "no date")]
        monkeypatch.setattr(scrapers, "_guarded_get", lambda url, **kw: self.feed(*items))
        known = scrapers.make_id("https://g.de/400", "Werkstudent IT", "Acme")
        monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", {known})
        monkeypatch.setattr(scrapers, "_BOARDS_READ", {})
        rows = {r["title"]: r for r in scrapers.scrape_germantechjobs()}
        assert set(rows) == {"Engineer", "Werkstudent IT", "Intern AI"}
        assert rows["Intern AI"]["description"] and not rows["Werkstudent IT"]["description"]
        assert rows["Intern AI"]["_board"] == "board|germantechjobs|all"

    def test_rewe_page_by_page(self, monkeypatch):
        asked = []

        def get(url, params=None, **kw):
            asked.append((params["term"], params["page"]))
            n = {("Werkstudent", 1): 100, ("Werkstudent", 2): 29}.get(asked[-1], 0)
            return SimpleNamespace(status_code=200, json=lambda: [
                {"id": f"{params['page']}-{i}", "title": "Werkstudent IT", "url": "u"} for i in range(n)])
        monkeypatch.setattr(scrapers, "_guarded_get", get)
        monkeypatch.setattr(scrapers.time, "sleep", lambda s: None)
        assert len(scrapers.scrape_rewe()) == 129
        assert asked == [("Werkstudent", 1), ("Werkstudent", 2), ("Praktikum", 1)]
