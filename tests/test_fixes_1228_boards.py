"""More employer boards, ESO, and caps that do not hold for student jobs (28 December 2026).

Every job scored since 20 November was read again. The model held 20 internships
and student jobs to a domain cap although its own score without it was 45 or more
(a quantitative internship in intraday trading in Düsseldorf: 65, held to 20), and
others to an experience or a degree cap that is meant for a finished professional.
Software internships were dropped before the model for the word "embedded" in the
description of the team. All offline: fake model answers, no request to a site.
"""
import json
from collections import Counter

import pytest

import config
import main
import scorer
import scrapers


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    for name in ("JOBHUNTER_STUDENT_CAPS", "JOBHUNTER_SCORE_CAP_REFUSE", "JOBHUNTER_SCORE_CAP",
                 "JOBHUNTER_DOMAIN_TITLE", "JOBHUNTER_SCORE_CAP_RAISE"):
        monkeypatch.delenv(name, raising=False)
    for key in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)


TRADING = ("You develop analytical tools and apply statistical and machine learning methods to trading problems. "
           "Very good programming skills in Python or R. Candidates from computer science are welcome, with "
           "demonstrated interest in and knowledge of energy or financial markets. Preferably pursuing a master's degree.")


def _job(title, desc=TRADING, form="internship"):
    j = scrapers.job(title=title, company="Example GmbH", location="Düsseldorf, Germany",
                     url="https://example.org/1", source="indeed", description=desc, posted_at="2026-12-09")
    j["_form"] = form
    return j


def _judge(j, **answer):
    entry = {"index": 0, "reason": "Capped at 20: power trading knowledge is a must-have", **answer}
    if scorer.SCORE_KEYS:
        entry["key"] = scorer._job_keys([j])[0]
    assert scorer._apply_scores([j], json.dumps({"scores": [entry]})) == {0}
    return j


class TestCapsOnStudentJobs:
    def test_the_quantitative_internship_gets_its_score(self):
        j = _judge(_job("Internship as Quantitative Analyst (m/f/d) in Intraday Trading"),
                   score=20, cap=20, cap_kind="domain", uncapped_score=65)
        assert j["score"] == 65 and j["cap_refused"] and j["_score_before_cap"] == 20
        assert "The domain cap was not applied" in j["reason"]

    @pytest.mark.parametrize("title, form", [
        ("Working Student – Data & AI Platform (f/m/d) in Renewable Energies", "student"),
        ("Werkstudent Business Intelligence (m/w/d)", "student"),
        ("Working Student Data Engineering & Analytics - Energy Operations (m/f/d)", "student"),
        ("Praktikum Qualitätskontrolle mit Schwerpunkt Generative AI & Digital Transformation (m/w/d)", "internship"),
        ("Praktika / Werkstudent KI trifft Energie", "internship"),
        ("Studentische Hilfskraft Softwareentwicklung (m/w/d)", "student"),
    ])
    def test_a_domain_cap_does_not_hold_data_ai_or_software_work(self, title, form):
        assert _judge(_job(title, form=form), score=20, cap=20, cap_kind="domain", uncapped_score=58)["score"] == 58

    @pytest.mark.parametrize("title", [
        "Electromagnetic Simulation Intern (f/m/d)",
        "Praktikant Energiemanagement und Energiesteuerung (w/m/x)",
        "Praktikum: Energietechnik und Energiesysteme in der Batteriezellproduktion",
        "Praktikant Prozessmanagement und Visualisierung (m/w/d)",
    ])
    def test_it_holds_work_in_the_domain_itself(self, title):
        assert _judge(_job(title), score=20, cap=20, cap_kind="domain", uncapped_score=65)["score"] == 20

    def test_it_holds_regular_jobs(self):
        j = _judge(_job("Robotics Software Engineer (m/f/d)", form="full-time"),
                   score=35, cap=35, cap_kind="domain", uncapped_score=72)
        assert j["score"] == 35 and "cap_refused" not in j

    def test_a_student_title_read_as_a_full_time_job_is_none(self):
        j = _judge(_job("Data Analyst (m/w/d) - auch als Werkstudent", form="full-time"),
                   score=20, cap=20, cap_kind="experience", uncapped_score=70)
        assert j["score"] == 20

    def test_years_of_programming_are_no_years_in_the_profession(self):
        j = _judge(_job("Internship – AI-Assisted Collaborative Workflows (f/m/div)",
                        "At least two years of demonstrated programming experience."),
                   score=35, cap=50, cap_kind="experience", uncapped_score=78, reason="2 years of experience")
        assert j["score"] == 78 and "asks for no years in the profession" in j["reason"]

    def test_the_experience_cap_needs_the_student_form_in_the_title(self):
        j = _judge(_job("Junior Consultant / Analyst (m/w/d) Berufseinstieg", form="student"),
                   score=40, cap=50, cap_kind="experience", uncapped_score=70, reason="Capped at 50: 2 years")
        assert j["score"] == 40

    def test_a_field_of_study_is_no_degree_cap(self):
        j = _judge(_job("Werkstudent (w/d/m) Konzern-Controlling - Systeme Datenanalyse",
                        "Du studierst BWL, Wirtschaftsinformatik oder etwas Vergleichbares.", "student"),
                   score=42, cap=20, cap_kind="degree", uncapped_score=68, reason="field mismatch")
        assert j["score"] == 68

    @pytest.mark.parametrize("title, desc", [
        ("Research Scientist Intern - Graphics, ML (m/f/d)", "Currently pursuing a PhD in computer graphics."),
        ("AI Research Intern (PhD) – 3D Computer Vision", "Research in our lab."),
        ("Praktikum Machine Learning", "Du bist Doktorandin oder Doktorand."),
        ("Data Science Intern", "A completed Master's degree in statistics."),
        ("Data Science Intern", "A Master's degree in Computer Science is required."),
        ("Data Science Intern", "You hold an M.Sc. in physics."),
        ("Praktikum Data Science", "Abgeschlossenes Studium (Master) der Informatik."),
        ("Data Science Intern", "You have a Master's degree in Computer Science."),
        ("Data Science Intern", "What you bring\nA Master's degree in statistics\nPython"),
        ("Data Science Intern", "MS degree in computer science required"),
        ("Praktikum Data Science", "Universitätsabschluss auf Masterniveau"),
    ])
    def test_a_doctorate_or_a_finished_master_keeps_it(self, title, desc):
        j = _judge(_job(title, desc), score=18, cap=20, cap_kind="degree", uncapped_score=45, reason="Capped at 20: PhD")
        assert j["score"] == 18

    @pytest.mark.parametrize("desc", [
        "You are pursuing a Master's degree in computer science.",
        "Enrolled in a Bachelor's or Master's degree programme. A certificate of enrolment is required.",
        "Abgeschlossenes Bachelor- oder Masterstudium.",
        "First experience with master data is required.",
        "Your Master's thesis must be written in English.",
        "Scrum Master certification required.",
        "Dein Masterabschluss steht noch bevor.",
        "Completed at least the first semester of your Master.",
        "You are looking for an internship as part of your Master's program.",
    ])
    def test_a_degree_still_running_is_no_finished_one(self, desc):
        j = _judge(_job("Data Science Intern", desc), score=18, cap=20, cap_kind="degree", uncapped_score=60, reason="field")
        assert j["score"] == 60

    @pytest.mark.parametrize("kind", ["domain", "experience", "degree"])
    def test_a_doctorate_in_the_title_keeps_every_cap(self, kind):
        j = _judge(_job("AI Research Intern (PhD) – 3D Computer Vision", "Research in our lab."),
                   score=20, cap=20, cap_kind=kind, uncapped_score=70)
        assert j["score"] == 20

    @pytest.mark.parametrize("title", [
        "Internship Program Manager Data", "Leiter Praktikantenprogramm Data & AI", "Senior Data Scientist - mentoring interns",
        "Data Engineer (m/w/d) - kein Praktikum", "Lead Data Scientist (supervising interns)", "Data Analyst (no internship)",
        "Head of Internships Data", "Data Engineer - Betreuung von Praktikanten",
    ])
    def test_a_job_with_interns_in_it_is_no_student_job(self, title):
        j = _judge(_job(title, "At least 5 years of experience required."), score=35, cap=35, cap_kind="experience",
                   uncapped_score=80, reason="Capped at 35: 5 years")
        assert j["score"] == 35

    @pytest.mark.parametrize("title", [
        "Lead Generation & Data Intern", "Praktikum Tech & KI - Leitung Markets (w/m/d)",
        "Summer Internship Program 2027 - Data Science", "Working Student AI Product Manager",
        "IT-Betreuung Werkstudent Data", "Business Coaching Werkstudent", "Werkstudent Recruiting & Praktikantenbetreuung",
        "HiWi Betreuung Praktikanten", "Student Assistant supervising students", "Director's Office Intern",
        "Senior Year Internship Data Science",
    ])
    def test_these_are(self, title):
        j = _judge(_job(title, "Interest in data."), score=35, cap=35, cap_kind="experience", uncapped_score=80)
        assert j["score"] == 80

    @pytest.mark.parametrize("kind", ["german", "seniority", "stack", "employment_form", "work_authorization", "off_target"])
    def test_every_other_cap_still_holds(self, kind, monkeypatch):
        monkeypatch.setattr(scorer, "_requires_fluent_german", lambda *a: True)
        j = _judge(_job("Data Science Internship"), score=20, cap=20, cap_kind=kind, uncapped_score=75)
        assert j["score"] == 20

    def test_a_job_is_never_lowered(self):
        j = _judge(_job("Data Science Internship"), score=60, cap=50, cap_kind="domain", uncapped_score=40)
        assert j["score"] == 60

    def test_the_switches_restore_the_caps(self, monkeypatch):
        answer = dict(score=20, cap=20, cap_kind="domain", uncapped_score=65)
        monkeypatch.setenv("JOBHUNTER_STUDENT_CAPS", "off")
        assert _judge(_job("Data Science Internship"), **answer)["score"] == 20
        monkeypatch.delenv("JOBHUNTER_STUDENT_CAPS")
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP_REFUSE", "off")
        assert _judge(_job("Data Science Internship"), **answer)["score"] == 20


EMBEDDED = ("Our team in Berlin builds the software of the car. You work on build systems and developer tools in "
            "Python and C++, close to our embedded software engineers. English is our working language. " * 3)


class TestTheDomainInTheTextOnly:
    @pytest.mark.parametrize("title", [
        "Software Engineering Intern – Build & Developer Infrastructure (April - September 2027)",
        "Werkstudent Softwareentwicklung (m/w/d)", "Praktikum Informatik (m/w/d)", "Python Developer Intern",
    ])
    def test_a_software_internship_goes_on_to_the_model(self, title, monkeypatch):
        j = _job(title, EMBEDDED, "student" if "Werk" in title else "internship")
        assert scorer._hard_disqualify(j)[2] != "wrong_domain"
        monkeypatch.setenv("JOBHUNTER_STUDENT_CAPS", "off")
        assert scorer._hard_disqualify(j)[2] == "wrong_domain"

    @pytest.mark.parametrize("title, form", [
        ("RF & Embedded Software Intern", "internship"),            # the title names the domain itself
        ("Internship - Embedded Software Engineer", "internship"),
        ("Intern Systems", "internship"),                           # no software work in the title
        ("Software Engineer (m/f/d)", "full-time"),                 # no student job
    ])
    def test_the_others_still_drop(self, title, form):
        assert scorer._hard_disqualify(_job(title, EMBEDDED, form))[2] == "wrong_domain"


ESO_PAGE = """<table class='tablesorter' id='jobs_table'><thead><tr><th>Position</th><th>Deadline</th></tr></thead><tbody>
<tr> <td> <strong> <a href="/jobs/2026_0073" class="jobs">Engineering &amp; Technology Internship</a> </strong> </td>
<td> 31/12/2026 </td> <td> Paid Associate </td> <td> Garching </td> </tr>
<tr> <td> <strong> <a href="/jobs/2026_0090" class="jobs">Site Characterization
 Student</a> </strong> </td> <td> 15/01/2027 </td> <td> Student </td> <td> Santiago </td> </tr>
<tr> <td> <strong> <a href="/jobs/2026_0094" class="jobs">Head of Library</a> </strong> </td> <td> 31/01/2027 </td> </tr>
</tbody></table>"""


class TestESO:
    def test_the_table(self):
        rows = scrapers._wl_eso_rows(ESO_PAGE)
        assert [(r["title"], r["url"], r["location"]) for r in rows] == [
            ("Engineering & Technology Internship", "https://recruitment.eso.org/jobs/2026_0073", "Garching, Germany"),
            ("Site Characterization Student", "https://recruitment.eso.org/jobs/2026_0090", "Santiago, Chile"),
            ("Head of Library", "https://recruitment.eso.org/jobs/2026_0094", "Garching, Germany")]

    def test_the_internship_reaches_the_watchlist_with_its_text(self, monkeypatch):
        monkeypatch.setattr(scrapers, "_WATCHLIST", [w for w in scrapers._WATCHLIST if w[0] == "ESO"])
        monkeypatch.setattr(scrapers, "_wl_get", lambda url: ESO_PAGE)
        monkeypatch.setattr(scrapers, "_page_text", lambda url: "Local Large Language Models for engineering workflows")
        monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", set())
        out = scrapers.scrape_internship_watchlist()
        assert [j["title"] for j in out] == ["Engineering & Technology Internship", "Site Characterization Student"]
        assert out[0]["company"] == "ESO" and "Language Models" in out[0]["description"]
        assert scrapers.WATCHLIST_STATUS["ESO"]["ok"] and scrapers.WATCHLIST_STATUS["ESO"]["listed"] == 3

    def test_the_one_in_chile_is_no_job_in_germany(self):
        rows = scrapers._wl_eso_rows(ESO_PAGE)
        there = {r["title"]: main._is_attendable_from_germany({**r, "description": "", "company": "ESO"}) for r in rows}
        assert there["Engineering & Technology Internship"] and not there["Site Characterization Student"]


def _rwth(number, title, about="", published="14/12/2026"):
    return (f'<tr> <td style="x"> <h3 class="h5"> <a href="/cms/root/?sortby=STELLENBEZ">Job Description</a> </h3>'
            f'<a href="/go/id/kbag/file/{number}/lidx/1/" target="_self" class="iconless">{title} [{number}]</a>'
            f'{"<br/>" + about if about else ""}<br />[published {published}]</td> <td>Chair of X [125710]</td> <td>11/01/2027</td> </tr>')


RWTH_PAGE = "<table><tbody>" + "".join([
    _rwth("V000011783", "Research Assistant with a bachelor&#39;s degree (f/m/d)",
          "Development of an LLM-based assistant for exam preparation"),
    _rwth("V000011806", "Studentische Hilfskraft (w/m/d) – Fokus Data Intelligence Management (in German only)"),
    _rwth("V000011801", "Research Assistant (f/m/d) - PhD Position on Driving Behavior"),
    _rwth("V000011775", "Research Assistant/Associate (f/m/d)"),
    _rwth("V000011827", "Wissenschaftliche Hilfskraft mit Bachelorabschluss (w/m/d) - Regelung (in German only)"),
]) + "</tbody></table>"


class TestRWTH:
    LLM = "Research Assistant with a bachelor's degree (f/m/d) (student job) - Development of an LLM-based assistant for exam preparation"

    def test_the_list(self):
        rows = scrapers._wl_rwth_rows(RWTH_PAGE)
        assert len(rows) == 5 and rows[0] == {
            "title": self.LLM, "location": "Aachen, Germany", "posted": "",
            "url": "https://www.rwth-aachen.de/go/id/kbag/file/V000011783/lidx/1/"}
        assert rows[1]["title"] == "Studentische Hilfskraft (w/m/d) – Fokus Data Intelligence Management"

    def test_only_student_jobs_are_opened(self, monkeypatch):
        opened = []
        monkeypatch.setattr(scrapers, "_WATCHLIST", [w for w in scrapers._WATCHLIST if w[0].startswith("RWTH")])
        monkeypatch.setattr(scrapers, "_wl_get", lambda url: RWTH_PAGE)
        monkeypatch.setattr(scrapers, "_page_text", lambda url: opened.append(url[-19:-8]) or "Python and large language models")
        monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", set())
        out = scrapers.scrape_internship_watchlist()
        assert [u.strip("/") for u in opened] == ["V000011783", "V000011806", "V000011827"] and len(out) == 3
        assert {j["company"] for j in out} == {"RWTH Aachen University"}

    def test_the_english_name_of_the_job_is_read_as_a_student_job(self):
        j = scrapers.job(title=self.LLM, company="RWTH Aachen University", location="Aachen, Germany", url="https://x.example/1",
                         source="Watchlist", posted_at="", description="Good programming skills in Python, machine learning. " * 5)
        assert main._job_form(j) == "student" and main._is_eligible_form(j) and main._is_attendable_from_germany(j)
        assert scorer._student_job({**j, "_form": "student"})


class TestWhoPassesFirstOnNewBoards:
    """What stands on a new board passes the age rule within a limit of 60 a run. On 28 December the
    52 new boards held 2,639 ads; in the order of the boards 30 student and junior jobs would have
    fallen behind the waiting list and been dropped as old."""
    ADS = [("Senior Data Engineer", "Berlin, Germany"), ("Software Engineer Intern", "New York, NY"),
           ("Data Engineer", "Berlin, Germany"), ("Account Executive", "Berlin, Germany"),
           ("Marketing Intern", "Berlin, Germany"), ("Junior Data Analyst", "Berlin, Germany"),
           ("Working Student Data Science", "Munich, Germany")]
    ORDER = ["Working Student Data Science", "Junior Data Analyst", "Marketing Intern", "Data Engineer",
             "Account Executive", "Software Engineer Intern", "Senior Data Engineer"]

    def _passed(self, monkeypatch, limit, known=()):
        monkeypatch.setattr(main, "_NEW_ON_BOARD_CAP", limit)
        monkeypatch.setattr(main, "_board_standing", lambda j: "new" if j["title"] in known else "first")
        jobs = [scrapers.job(title=t, company="Example", location=p, url=f"https://jobs.example.org/{n}",
                             source="Ashby", description="An ad.", posted_at="2026-10-01")
                for n, (t, p) in enumerate(self.ADS)]
        assert main._mark_new_on_read_boards(jobs) == (limit, len(jobs) - limit)
        return {j["title"] for j in jobs if j.get("_new_on_board")}

    @pytest.mark.parametrize("limit", [1, 2, 3, 4, 5])
    def test_student_and_junior_jobs_go_first(self, monkeypatch, limit):
        assert self._passed(monkeypatch, limit) == set(self.ORDER[:limit])

    def test_an_ad_new_on_a_known_board_never_waits_for_that_backlog(self, monkeypatch):
        assert self._passed(monkeypatch, 1, known=("Data Engineer",)) == {"Data Engineer"}
        assert self._passed(monkeypatch, 2, known=("Data Engineer",)) == {"Data Engineer", self.ORDER[0]}

    def test_a_flood_of_other_ads_on_a_known_board_does_not_hold_it_up(self, monkeypatch):
        """A board that changes every link at once makes all its old ads look new."""
        assert self._passed(monkeypatch, 4, known=("Account Executive", "Senior Data Engineer")) == set(self.ORDER[:4])

    def test_the_switch_restores_tech_titles_first(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_NEW_BOARD_ORDER", "old")
        assert self._passed(monkeypatch, 2) == {"Senior Data Engineer", "Software Engineer Intern"}

    def test_an_odd_row_never_stops_the_run(self):
        assert main._board_queue({"title": None, "location": None}) == (False, True, 4, False)
        assert main._board_queue({"title": 5, "location": ["x"]}, True) == (False, True, 4, True)


class TestTheNewBoards:
    LISTS = ("GREENHOUSE_SLUGS", "LEVER_SLUGS", "PERSONIO_SLUGS", "SMARTRECRUITERS_SLUGS", "ASHBY_SLUGS", "RECRUITEE_SLUGS")

    def test_no_board_stands_twice(self):
        for name in self.LISTS:
            twice = [s for s, n in Counter(x.lower() for x in getattr(config, name)).items() if n > 1]
            assert not twice, (name, twice)

    @pytest.mark.parametrize("name, slug", [
        ("LEVER_SLUGS", "quantco-"), ("PERSONIO_SLUGS", "scalefree"), ("PERSONIO_SLUGS", "accurids-gmbh"),
        ("ASHBY_SLUGS", "amber"), ("GREENHOUSE_SLUGS", "bitmovin"), ("RECRUITEE_SLUGS", "cbsconsulting"),
        ("SMARTRECRUITERS_SLUGS", "Statkraft1"), ("SMARTRECRUITERS_SLUGS", "MiltenyiBiotec1"),
    ])
    def test_the_names_are_kept_as_the_systems_spell_them(self, name, slug):
        assert slug in getattr(config, name)

    def test_tonies_is_read_where_it_is_now(self):
        assert "tonies" in config.ASHBY_SLUGS and "tonies" not in config.PERSONIO_SLUGS
