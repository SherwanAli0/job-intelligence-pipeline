"""Two open job APIs, the job agency's student jobs for all of Germany, the nearby Workday employers first
(28 December 2026).

1. open_index.read_index: every search is read newest first, back to its last read by a delivered run, and its mark
   is kept only when it was read to that point. A page can hold fewer ads than asked for.
2. open_index.read_student_board: only the ads for which English is enough, with a summary of the API's own fields.
3. A row that only these two hold must be about tech work (main._index_row_is_tech).
4. The job agency is asked for student jobs and internships in all of Germany.
5. Debeka, CompuGroup Medical and Covestro are asked before the 43 other Workday employers.

No test asks a site; employers are invented.
"""
import inspect
import json
from datetime import datetime, timedelta, timezone

import pytest

import main
import open_index
import scrapers
import sweep

NOW = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)


def _iso(hours_ago):
    return (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Answer:
    def __init__(self, status, data=None, headers=None):
        self.status_code, self._data, self.headers = status, data, headers or {}

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


class Site:
    """Answers scrapers._guarded_get from a function of (url, params)."""

    def __init__(self, monkeypatch, answer):
        self.asked, self.waits, self.clock = [], [], [0.0]

        def get(url, params=None, headers=None, timeout=None):
            self.asked.append((url, dict(params or {}), dict(headers or {})))
            got = answer(len(self.asked), url, dict(params or {}))
            if isinstance(got, Exception):
                raise got
            return got
        monkeypatch.setattr(scrapers, "_guarded_get", get)
        monkeypatch.setattr(open_index.time, "sleep", self._sleep)
        monkeypatch.setattr(open_index.time, "monotonic", lambda: self.clock[0])

    def _sleep(self, seconds):
        self.waits.append(seconds)
        self.clock[0] += seconds


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(sweep, "MARKS_FILE", str(tmp_path / "search_marks.json"))
    for name in ("JOBHUNTER_OPEN_INDEX", "JOBHUNTER_STUDENT_BOARD", "JOBHUNTER_BA_STUDENT"):
        monkeypatch.delenv(name, raising=False)
    sweep.begin(NOW)
    scrapers._BOARDS_READ.clear()
    open_index.REPORT.clear()
    yield
    scrapers._BOARDS_READ.clear()
    sweep.begin(NOW)


def _ad(n, recorded=5, **more):
    return {"public_slug": f"werkstudent-data-{n}", "title": f"Werkstudent Data {n} (m/w/d)", "company": "Beispielwerk GmbH",
            "location": "Hamburg", "countries": ["de"], "source": "softgarden", "description": "Python and SQL. " * 30,
            "posted_at": _iso(recorded + 2), "created_at": _iso(recorded), "closed_at": None, "is_tech": "tech",
            "apply_url": f"https://freehire.me/api/v1/go/werkstudent-data-{n}", **more}


def _page(ads, total):
    return _Answer(200, {"data": ads, "meta": {"total": total}})


# -- the open index ----------------------------------------------------------------------------------------------
class TestTheOpenIndex:
    def _one_search(self, monkeypatch):
        monkeypatch.setattr(open_index, "SEARCHES", (("student", {"countries": "DE", "seniority": "intern"}),))

    def test_a_row_carries_the_ad_the_place_and_the_links(self, monkeypatch):
        self._one_search(monkeypatch)
        Site(monkeypatch, lambda n, url, q: _page([_ad(1)], 1))
        row, = open_index.read_index()
        assert row["url"] == "https://freehire.me/jobs/werkstudent-data-1"
        assert row["apply_url"].startswith("https://freehire.me/api/v1/go/")
        assert (row["source"], row["_origin"], row["_tech"]) == ("FreeHire", "softgarden", True)
        assert row["location"] == "Hamburg, Germany" and "Python and SQL" in row["description"]
        assert "_new_on_board" not in row                    # it prints a fresh date

    def test_it_is_read_to_the_total_though_a_page_is_short(self, monkeypatch):
        self._one_search(monkeypatch)
        pages = {0: [_ad(n) for n in range(88)], 100: [_ad(n) for n in range(100, 193)], 200: [_ad(300)]}
        site = Site(monkeypatch, lambda n, url, q: _page(pages[q["offset"]], 201))
        assert len(open_index.read_index()) == 88 + 93 + 1
        assert [q["offset"] for _, q, _ in site.asked] == [0, 100, 200]
        assert "board|freehire|student" in scrapers._BOARDS_READ["scrape_open_index"]

    def test_the_first_read_takes_three_days_and_later_ones_the_time_since(self, monkeypatch):
        self._one_search(monkeypatch)
        site = Site(monkeypatch, lambda n, url, q: _page([_ad(1), _ad(2, 80), _ad(3, 200)], 5000))
        assert len(open_index.read_index()) == 1              # the page reaches past 72 hours: no second page
        assert (len(site.asked), site.asked[0][1]["open_within_days"]) == (1, 3)
        scrapers._boards_done("scrape_open_index")            # a delivered run keeps the mark
        sweep.save()
        sweep.begin(NOW + timedelta(hours=7))
        open_index.read_index()
        assert site.asked[-1][1]["open_within_days"] == 1
        assert open_index._since("board|freehire|student", NOW + timedelta(hours=7)) == NOW - timedelta(hours=3)

    def test_it_never_goes_back_further_than_two_weeks(self, monkeypatch, tmp_path):
        (tmp_path / "search_marks.json").write_text(json.dumps({"board|freehire|student": {
            "covered": (NOW - timedelta(days=40)).isoformat(), "asked": NOW.isoformat()}}), encoding="utf-8")
        sweep.begin(NOW)
        assert open_index._since("board|freehire|student", NOW) == NOW - timedelta(days=14)

    @pytest.mark.parametrize("days,marked", [(1, False), (3, True), (13, True), (15, False), (400, False)])
    def test_an_ad_with_an_older_date_that_was_recorded_now_is_new(self, days, marked):
        row = open_index.index_row(_ad(1, posted_at=_iso(24 * days)), NOW)
        assert bool(row.get("_new_on_board")) is marked
        assert main._is_fresh_enough(dict(row, title="Data Engineer")) is (marked or days == 1) or days >= 15

    def test_a_search_cut_short_keeps_no_mark(self, monkeypatch):
        self._one_search(monkeypatch)
        Site(monkeypatch, lambda n, url, q: _page([_ad(n * 1000 + i) for i in range(100)], 900) if n < 3 else _Answer(500))
        assert len(open_index.read_index()) == 200
        assert "scrape_open_index" not in scrapers._BOARDS_READ
        assert open_index.REPORT["FreeHire"]["searches_read"] == 0

    @pytest.mark.parametrize("status", [429, 403, 451])
    def test_a_refusal_ends_the_source_for_the_run(self, monkeypatch, status):
        site = Site(monkeypatch, lambda n, url, q: _Answer(status, headers={"Retry-After": "7"}))
        assert open_index.read_index() == []
        assert len(site.asked) == (2 if status == 429 else 1)  # a 429 is waited out once
        assert open_index.REPORT["FreeHire"]["stopped"] == status

    def test_a_wait_longer_than_a_minute_is_not_begun(self, monkeypatch):
        site = Site(monkeypatch, lambda n, url, q: _Answer(429, headers={"Retry-After": "600"}))
        assert open_index.read_index() == [] and len(site.asked) == 1

    def test_the_requests_name_the_client_and_nothing_about_the_owner(self, monkeypatch):
        site = Site(monkeypatch, lambda n, url, q: _page([], 0))
        open_index.read_index()
        assert len(site.asked) == len(open_index.SEARCHES)
        for url, params, headers in site.asked:
            assert headers["User-Agent"] == "personal-job-digest/1.0"
            assert url == "https://freehire.me/api/v1/agent/jobs/search" and "/go/" not in url
        assert "scrape_open_index" not in scrapers._BOARDS_READ      # nothing at all does not show that it was read

    def test_an_ad_of_two_searches_is_one_row(self, monkeypatch):
        Site(monkeypatch, lambda n, url, q: _page([_ad(1), _ad(2, closed_at=_iso(1)), _ad(3, title="")], 3))
        assert [r["title"] for r in open_index.read_index()] == ["Werkstudent Data 1 (m/w/d)"]

    def test_an_odd_ad_never_costs_the_others(self, monkeypatch):
        self._one_search(monkeypatch)
        odd = [_ad(1, countries=5), _ad(2, description=None), _ad(3, posted_at=7), _ad(4, enrichment="x"), "text", None, _ad(5)]
        Site(monkeypatch, lambda n, url, q: _Answer(200, {"data": odd, "meta": ["no total"]}) if n == 1 else _page([], 0))
        assert {"Werkstudent Data 1 (m/w/d)", "Werkstudent Data 5 (m/w/d)"} <= {r["title"] for r in open_index.read_index()}

    def test_answers_that_cannot_be_read_at_all_keep_no_mark(self, monkeypatch, capsys):
        self._one_search(monkeypatch)
        monkeypatch.setattr(open_index, "SEARCHES", open_index.SEARCHES + (("junior", {"countries": "DE", "seniority": "junior"}),))
        Site(monkeypatch, lambda n, url, q: _page([_ad(1)] if q["seniority"] == "junior" else [_ad(2, title={"a": 1}, skills=3)], 1))
        monkeypatch.setattr(open_index, "_place", lambda r: 1 / 0 if isinstance(r["title"], dict) else "Bonn, Germany")
        assert len(open_index.read_index()) == 1
        assert set(scrapers._BOARDS_READ["scrape_open_index"]) == {"board|freehire|junior"}
        assert "1 of 1 ads could not be read" in capsys.readouterr().out

    def test_the_marks_of_a_row_survive_a_retry(self):
        assert {"_tech", "_origin"} <= set(main._RETRY_ROW_FIELDS)

    def test_an_ad_without_a_text_is_listed_by_hand_and_its_page_never_asked(self, monkeypatch):
        row = open_index.index_row(_ad(1, description="Python."), NOW)
        assert row["_by_hand"] and "no text" in row["_hand_note"]
        assert "_by_hand" not in open_index.index_row(_ad(2), NOW)

    def test_no_search_for_all_of_europe(self):
        assert all(q.get("countries") == "DE" for _, q in open_index.SEARCHES)
        assert all(str(q.get("q", "")).count(" OR ") <= 4 for _, q in open_index.SEARCHES)      # the API's limit

    @pytest.mark.parametrize("given,name", [
        ("Beispielwerk GmbH", "Beispielwerk GmbH"), ("karriere.beispielwerk.de", "Beispielwerk"),
        ("careers.muster-fabrik.com", "Muster Fabrik"), ("recruitingapp-5537.de.umantis.com", "Employer not named (recruitingapp-5537)"),
        ("Beispielwerk GmbH - Inaktiv", "Beispielwerk GmbH"), (None, "")])
    def test_the_name_of_the_employer(self, given, name):
        assert open_index._employer(given) == name

    @pytest.mark.parametrize("ad,place", [
        ({"location": "Köln"}, "Köln, Germany"), ({"location": "München, Deutschland"}, "München, Deutschland"),
        ({"location": "", "cities": ["Bonn"]}, "Bonn, Germany"), ({"location": "", "work_mode": "remote"}, "Remote, Germany"),
        ({"location": "", "countries": ["at", "de"], "cities": ["Wien"]}, "Wien"),
        ({"location": "Warsaw"}, "Warsaw"), ({"location": "Bregenz"}, "Bregenz")])
    def test_the_place(self, ad, place):
        assert open_index._place({"countries": ["de"], **ad}) == place

    def test_the_pay(self):
        assert open_index._pay({"enrichment": {"salary_min": 17, "salary_max": 19, "salary_currency": "EUR",
                                               "salary_period": "hour"}}) == "17-19 EUR an hour"
        assert open_index._pay({"enrichment": {"salary_min": 48000, "salary_period": "year"}}) == "48,000 a year"
        assert open_index._pay({"enrichment": {"salary_min": 0}}) == open_index._pay({}) == ""

    def test_the_switch(self, monkeypatch):
        site = Site(monkeypatch, lambda n, url, q: _page([_ad(1)], 1))
        monkeypatch.setenv("JOBHUNTER_OPEN_INDEX", "off")
        assert open_index.read_index() == [] and site.asked == []


# -- the student board ---------------------------------------------------------------------------------------------
def _student_ad(**more):
    return {"title": "Working Student Data (f/m/x)", "url": "https://www.workingstudentjobs.de/jobs/x-1",
            "apply_url": "https://www.workingstudentjobs.de/apply/x-1", "types": ["working_student"],
            "company": {"name": "Beispielwerk"}, "location": {"city": "Berlin", "state": "Berlin", "country_code": "DE"},
            "working_mode": "hybrid", "field": "tech", "sub_field": "data-science", "skills": ["Python", "SQL"],
            "languages": {"german": "optional"}, "posted_at": _iso(4), "first_seen_at": _iso(3),
            "details": {"hours_per_week": {"min": 15, "max": 20}, "enrolment": "required"}, **more}


class TestTheStudentBoard:
    def test_it_asks_for_english_ads_since_the_last_read_and_follows_the_links(self, monkeypatch):
        following = open_index.BOARD_API + "?language=en&cursor=2"

        def answer(n, url, q):
            return _Answer(200, {"data": [_student_ad(url=f"https://www.workingstudentjobs.de/jobs/x-{n}")],
                                 "links": {"next": following if n == 1 else None}})
        site = Site(monkeypatch, answer)
        assert len(open_index.read_student_board()) == 2
        assert site.asked[0][1] == {"ref": "personal-job-digest", "language": "en", "limit": 300, "since": _iso(72)}
        assert site.asked[1][:2] == (following, {})
        assert "board|workingstudentjobs|english" in scrapers._BOARDS_READ["scrape_student_board"]

    def test_the_row_says_what_it_rests_on_and_passes_as_english(self):
        row = open_index.board_row(_student_ad(), NOW)
        text = row["description"]
        assert text.startswith("Working student job in Berlin, Berlin, Germany (hybrid, partly from home).")
        assert "Skills named in the ad: Python, SQL." in text and "Hours: 15 to 20 a week." in text
        assert "German is a plus." in text and "not the ad itself" in text
        assert main._ad_language(row) == "en" and row["_student"] and row["_tech"]
        assert len(main.re.findall(r"[a-zäöüß]+", text.lower())) >= main._BODY_MIN_WORDS     # its page is never asked

    def test_an_internship_is_named_as_one(self):
        row = open_index.board_row(_student_ad(types=["internship"], title="AI Research"), NOW)
        assert row["title"] == "AI Research (Internship)" and main._job_form(row) == "internship"

    def test_an_ad_outside_germany_or_without_a_link_is_left_out(self):
        assert open_index.board_row(_student_ad(location={"city": "Wien", "country_code": "AT"}), NOW) is None
        assert open_index.board_row(_student_ad(url=""), NOW) is None

    @pytest.mark.parametrize("link", ["https://example.org/api", open_index.BOARD_API + "?cursor=1"])
    def test_a_link_that_leads_elsewhere_or_in_a_circle_ends_the_read_without_a_mark(self, monkeypatch, link):
        site = Site(monkeypatch, lambda n, url, q: _Answer(200, {"data": [_student_ad()], "links": {"next": link}}))
        assert len(open_index.read_student_board()) >= 1 and len(site.asked) <= 2
        assert not scrapers._BOARDS_READ

    def test_a_relative_link_is_followed(self, monkeypatch):
        site = Site(monkeypatch, lambda n, url, q: _Answer(200, {
            "data": [_student_ad()], "links": {"next": "/api/v1/jobs?cursor=2"} if n == 1 else None}))
        open_index.read_student_board()
        assert site.asked[1][0] == open_index.BOARD_API + "?cursor=2" and scrapers._BOARDS_READ

    def test_an_odd_ad_never_costs_the_others(self, monkeypatch):
        odd = [_student_ad(languages="de"), _student_ad(skills=3), _student_ad(details=[]), "text", _student_ad(types=None),
               _student_ad(url="https://www.workingstudentjobs.de/jobs/fine")]
        Site(monkeypatch, lambda n, url, q: _Answer(200, {"data": odd, "links": []}))
        assert open_index.read_student_board()[-1]["url"].endswith("/fine")

    def test_a_failed_read_keeps_no_mark(self, monkeypatch):
        Site(monkeypatch, lambda n, url, q: ConnectionError("down"))
        assert open_index.read_student_board() == [] and not scrapers._BOARDS_READ


# -- tech work ------------------------------------------------------------------------------------------------------
class TestTheTechCheck:
    @pytest.mark.parametrize("row,kept", [
        ({"title": "Werkstudent Data Science"}, True),
        ({"title": "Praktikum Pflege", "description": "Wir suchen dich."}, False),
        ({"title": "Praktikant (m/w/d)", "_tech": True}, True),
        ({"title": "Werkstudent Web"}, True), ({"title": "Werkstudent Digital Solutions"}, True), ({"title": "Praktikum SAP"}, True),
        ({"title": "Intern Enterprise Risk", "description": "You know Python and Power BI."}, True),
        ({"title": "Praktikum Pflege", "source": "linkedin"}, True),                  # the other sources as before
        ({"title": "Praktikum Pflege", "_seen_on": ["FreeHire", "indeed"]}, True),     # a copy of another source
        ({"title": "Praktikum Pflege", "_seen_on": ["FreeHire", "WorkingStudentJobs"]}, False)])
    def test_a_row_only_the_open_apis_hold_must_be_about_it(self, row, kept):
        assert main._index_row_is_tech({"source": "FreeHire", "description": "", **row}) is kept

    def test_it_stands_before_the_limit_of_older_ads(self):
        source = inspect.getsource(main.node_filter)
        assert source.index("_index_row_is_tech") < source.index("_mark_new_on_read_boards(new_jobs")

    @pytest.mark.parametrize("title,kept", [
        ("Schülerpraktikum in der IT", False), ("Technisches Schülerpraktikum 08.03. - 12.03.2027", False),
        ("Ausbildung 2027 - Fachinformatiker (m/w/d) - Praktikum möglich", False), ("FOS-Praktikant (m/w/d) IT", False),
        ("Schnupperpraktikum Fachinformatiker", False), ("Vorpraktikum Ingenieurwesen", False), ("Schulpraktikum (m/w/d)", False),
        ("Praktikum für Schüler und Studierende", True), ("Pflichtpraktikum Data Science", True),
        ("Hochschulpraktikum Informatik", True), ("Schülerhilfe: Werkstudent IT", True), ("Praktikum Data Science", True),
        ("Werkstudent Ausbildungsmarketing", True), ("Junior Developer Schülerportal", True),
        ("Software Engineer - Schüler-App", True), ("HiWi Schülerforschungszentrum IT", True),
        ("Praktikum für Schülerinnen und Schüler (IT)", False), ("Schüler*innenpraktikum Informatik", False)])
    def test_school_placements_and_apprenticeships_are_no_internships(self, title, kept):
        assert main._is_eligible_form({"title": title}) is kept


# -- the other sources ------------------------------------------------------------------------------------------------
class TestTheJobAgency:
    ITEMS = [("Werkstudent (w/m/d) KI", "HAMBURG", True), ("Werkstudent IT", "BAYERN", False),
             ("Praktikum Data Science", "BAYERN", False), ("Werkstudent Software", "NORDRHEIN_WESTFALEN", False),
             ("Werkstudent Data", "HESSEN", None), ("Praktikum Pflege", "HESSEN", None)]

    def _run(self, monkeypatch):
        asked = []

        def get(url, params=None, headers=None, timeout=None):
            if "jobdetails" in url:
                return _Answer(200, {"stellenangebotsBeschreibung": "Text"})
            asked.append(dict(params))
            if params.get("angebotsart") != 34 or params["was"] != "Werkstudent":
                return _Answer(200, {"ergebnisliste": []})
            return _Answer(200, {"ergebnisliste": [
                {"referenznummer": str(n), "stellenangebotsTitel": t, "firma": "Beispielwerk", "homeofficemoeglich": home,
                 "stellenlokationen": [{"adresse": {"ort": "Ort", "region": region, "land": "DEUTSCHLAND"}}]}
                for n, (t, region, home) in enumerate(self.ITEMS)]})
        monkeypatch.setattr(scrapers, "_guarded_get", get)
        monkeypatch.setattr(scrapers.time, "sleep", lambda s: None)
        return [r["title"] for r in scrapers.scrape_arbeitsagentur()], asked

    def test_student_jobs_and_internships_of_all_germany(self, monkeypatch):
        titles, asked = self._run(monkeypatch)
        assert titles == ["Werkstudent (w/m/d) KI", "Praktikum Data Science", "Werkstudent Software", "Werkstudent Data"]
        assert [q["was"] for q in asked if q.get("angebotsart") == 34] == scrapers.ARBEITSAGENTUR_STUDENT_QUERIES
        assert all("wo" not in q for q in asked if q.get("angebotsart") == 34)

    def test_an_ad_it_leaves_out_is_free_for_a_later_pass(self, monkeypatch):
        monkeypatch.setattr(scrapers, "ARBEITSAGENTUR_FULLTIME_QUERIES", ["Werkstudent"])
        monkeypatch.setattr(scrapers, "ARBEITSAGENTUR_STUDENT_QUERIES", ["Werkstudent"])
        for name in ("NATIONWIDE", "REMOTE", "PARTTIME"):
            monkeypatch.setattr(scrapers, f"ARBEITSAGENTUR_{name}_QUERIES", [])
        monkeypatch.setattr(scrapers, "ARBEITSAGENTUR_QUERIES", [])
        item = {"referenznummer": "1", "stellenangebotsTitel": "Werkstudent IT", "firma": "Beispielwerk", "homeofficemoeglich": False,
                "stellenlokationen": [{"adresse": {"ort": "Remagen", "region": "RHEINLAND_PFALZ", "land": "DEUTSCHLAND"}}]}
        monkeypatch.setattr(scrapers, "_guarded_get", lambda url, params=None, **k: _Answer(200, (
            {"stellenangebotsBeschreibung": "Text"} if "jobdetails" in url else {"ergebnisliste": [item]})))
        monkeypatch.setattr(scrapers.time, "sleep", lambda s: None)
        assert [r["title"] for r in scrapers.scrape_arbeitsagentur()] == ["Werkstudent IT"]

    def test_the_switch(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_BA_STUDENT", "off")
        titles, asked = self._run(monkeypatch)
        assert titles == [] and not any(q.get("angebotsart") for q in asked)


class TestTheNearbyWorkdayEmployersFirst:
    def test_they_are_asked_before_the_others(self):
        source = inspect.getsource(scrapers.scrape_all)
        assert source.index("        scrape_workday,") < source.index("        scrape_workday_cxs,")
        assert source.count("        scrape_workday,") == 1

    def test_a_refusal_they_met_is_kept_for_the_later_text_fetch(self, monkeypatch):
        monkeypatch.setattr(scrapers, "WORKDAY_CXS_TENANTS", [])
        monkeypatch.setattr(scrapers, "WORKDAY_TENANTS", [("beispielwerk", "Karriere", "Beispielwerk")])
        scrapers._wd_run_reset()
        scrapers._wd_refuse("beispielwerk.wd3.myworkdayjobs.com")
        scrapers._wd_refuse("musterfabrik.wd3.myworkdayjobs.com")        # of the reader itself: it begins afresh
        scrapers.scrape_workday_cxs()
        assert scrapers._wd_refused_run("beispielwerk.wd3.myworkdayjobs.com")
        assert not scrapers._wd_refused_run("musterfabrik.wd3.myworkdayjobs.com")
        scrapers._wd_run_reset()


def test_both_open_apis_are_read_in_every_run():
    source = inspect.getsource(scrapers.scrape_all)
    assert "        scrape_open_index," in source and "        scrape_student_board," in source
    assert {"FreeHire", "WorkingStudentJobs"} <= set(main._SOURCE_PRIORITY)
