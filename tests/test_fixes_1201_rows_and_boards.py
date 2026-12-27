"""Fixes of 2026-12-01: web-search rows that are not one job ad, job boards
that are gone, and a line in the email when an email run left no record.

The web-search rows below are the ones from production: the Arbeitsagentur
search page emailed on 30 November (score 78), the JobLeads internship emailed
on 26 November (score 79 on 260 characters) and the JobLeads ad from
Switzerland emailed on 1 December (score 68 on 303 characters)."""
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import config
import health_check
import main

BERLIN = ZoneInfo("Europe/Berlin")


# =================================================================================
# Web-search rows: search pages, lists, and text too short to judge
# =================================================================================
def _web(id, title, url, description, location="", company="Example"):
    return {"id": id, "title": title, "company": company, "location": location, "url": url,
            "source": "BraveSearch", "posted_at": "", "description": description}


HERTEN = _web(
    "ba-herten", "Jobs in Teilzeit in Herten, Westfalen | Jobsuche der BA",
    "https://www.arbeitsagentur.de/jobsuche/suche?suchbereich=jobs&wo=Herten%2C+Westfalen&arbeitszeit=tz",
    # The start of the page text the scraper kept (3,000 characters in production).
    "Meine Vormerkungen Meine Stellensuchen\nJobsuche\nWas suchen Sie?\nWo suchen Sie?\nUmkreis\n25 km\n"
    "5.352 Jobs in Teilzeit in Herten, Westfalen | Jobsuche der BA\nSuche speichern | Jobs per E-Mail\n"
    "Ergebnisliste\n1: Werkstudent (m/w/d) - IT / Künstliche Intelligenz (KI) bei Hertener Stadtwerke GmbH\n"
    "Praktikum/Trainee/Werkstudent\nArbeitsort: Herten, Westfalen (2 km) Anstellungsart: Teilzeit\n"
    "2: Ausbildungsleitung (m/w/d) bei Stadt Herten\nArbeitsort: Herten, Westfalen (0 km) Anstellungsart: "
    "Teilzeit Befristung: Unbefristet\nVeröffentlichungsdatum: Vor 12 Tagen veröffentlicht",
    company="Arbeitsagentur")

# The short web-search rows the scorer judged from 24 November to 1 December, as
# the pipeline held them (title, link, place and text).
JOBLEADS_STUTTGART = _web(
    "jobleads-stuttgart",
    "Internship Machine Learning for Energy-Efficient Vehicle Control and Thermal Management (m/f/d) | Stuttgart"
    " | JobLeads.com",
    "https://www.jobleads.com/de/job/internship-machine-learning-for-energy-efficient-vehicle-control-and-"
    "thermal-management-m-f-d--stuttgart--ed1c0efd1676986b9e995175ce50f8e1b",
    "<strong>Grundkenntnisse im Bereich maschinelles Lernen oder Data Science</strong>. Gute Python-Kenntnisse "
    "(NumPy, Pandas, Scikit-Learn, PyTorch) und agiles Software-Development-Verständnis. Interesse an "
    "Reinforcement Learning, KI und datengetriebenen Modellen.", company="Jobleads")
JOBLEADS_SANKT_GALLEN = _web(
    "jobleads-ch", "Business Intelligence Analyst | Sankt Gallen | JobLeads.com",
    "https://www.jobleads.com/ch/job/business-intelligence-analyst--sankt-gallen--ee03e7bb93cef1f1b32a5463e0b44da7e",
    "You will maintain and improve BI data products, enable stakeholders to interpret KPIs, and drive data-driven "
    "process improvements across a global team. <strong>The role requires strong SQL, Python, and Power BI "
    "skills, plus experience with large datasets and ERP/MRP awareness in manufacturing</strong>.",
    company="Jobleads")
JOBLEADS_DUSSELDORF = _web(
    "jobleads-dus", "Werkstudent Gesundheitsmanagement (m/w/d) | Düsseldorf | JobLeads.com",
    "https://www.jobleads.com/de/job/werkstudent-gesundheitsmanagement-m-w-d--dusseldorf--e7440aacf1241425f7d857425ea24c317",
    "Werkstudent Sustainability &amp; Supply Chain im Einkauf (m/w/d) Speichere diesen Job. Jedes Speichern macht "
    "deine Matches präziser. Rheinmetall • Bonn · Vor Ort · <strong>EUR 12.000 - 17.000</strong> · Flexible "
    "Arbeitszeitmodelle · Attraktive Vergütung · Corporate Benefits Plattform ·", location="Bonn",
    company="Jobleads")
EJOBS = _web(
    "ejobs", "Decision AI & Reinforcement Learning Intern - Aplica pe eJobs",
    "https://www.ejobs.ro/user/locuri-de-munca/decision-ai-reinforcement-learning-intern/99278608",
    "Familiarity with offline or model-based reinforcement learning, world models, multi-agent systems or "
    "operations research is a plus · Professional working proficiency in English At Nestlé, we place people and "
    "innovation at the heart of everything we do.", company="Ejobs")
REMOTE_GIG = _web(
    "remote-gig", "Junior Machine Learning Engineer - Remote Job Leads",
    "https://www.remotejobleads.com/junior-machine-learning-engineer/",
    "<strong>The position is fully remote and flexible, with an expected commitment of roughly 15 hours per week "
    "and a pay range of $60–$120 per hour</strong>. micro1 is described as a data lab that supports AI labs and "
    "enterprises in training foundational models ...", location="Remote", company="Remotejobleads")
SHORT_ROWS = [JOBLEADS_STUTTGART, JOBLEADS_SANKT_GALLEN, JOBLEADS_DUSSELDORF, EJOBS, REMOTE_GIG]

# Real single ads found by the web search, with the whole ad: these reach the scorer.
ENGLISH_STUDENT = (
    "We are looking for a working student to join our data and AI team in Cologne. You will build data "
    "pipelines in Python and SQL, prepare dashboards in Power BI and help with machine learning projects "
    "for our energy customers. You study computer science, data science, mathematics or a similar subject "
    "and enjoy working with data. Our team language is English. Hybrid work: two days per week in the "
    "office in Cologne, the rest from home. 16 to 20 hours per week, flexible around your lectures. "
    "We offer a modern office, mentoring by experienced data scientists and the chance to stay after "
    "your studies.")
GERMAN_STUDENT = (
    "Wir suchen ab sofort eine Werkstudentin oder einen Werkstudenten für unser Team Datenanalyse in "
    "Bonn. Deine Aufgaben: Auswertung von Verbrauchsdaten mit Python und SQL, Aufbau von Dashboards in "
    "Power BI und Mitarbeit an Projekten zum maschinellen Lernen. Dein Profil: Studium der Informatik, "
    "Data Science oder Mathematik, erste Erfahrung mit Python und Freude an Zahlen. Wir bieten flexible "
    "Arbeitszeiten von 15 bis 20 Stunden pro Woche, Homeoffice an zwei Tagen und ein kollegiales Team "
    "mitten in Bonn. Bewirb dich mit Lebenslauf und aktueller Studienbescheinigung über unser Portal.")
ENGLISH_INTERN = (
    "Join our machine learning team in Düsseldorf for a six-month internship. You will train and "
    "evaluate models for demand forecasting in Python, write clean code with tests and present your "
    "results to the product team. You are enrolled at a university in computer science, statistics or "
    "a related field and know the basics of scikit-learn and pandas. Our working language is English. "
    "Hybrid: three days in our Düsseldorf office, two days remote. The internship is paid and can be "
    "the practical part of your studies. Send us your CV and a short note on a project you liked.")
GOOD_ROWS = [
    _web("ba-detail", "Working Student - Data & AI (all genders) | Jobsuche der BA",
         "https://www.arbeitsagentur.de/jobsuche/jobdetail/12649-1655918-1-S", ENGLISH_STUDENT, "Köln",
         "Arbeitsagentur"),
    _web("career-page", "Werkstudent Data Analytics (m/w/d)",
         "https://www.stadtwerke-beispiel.de/karriere/stellenangebote/werkstudent-data-analytics-4711",
         GERMAN_STUDENT, "Bonn", "Stadtwerke-Beispiel"),
    _web("aggregator-ad", "Internship Machine Learning (m/f/d) at Beispiel Retail in Düsseldorf | Dreamwork",
         "https://www.dreamworkhq.com/job/6db26e3c-b22e-44be-8573-8da68678da97", ENGLISH_INTERN, "Düsseldorf",
         "Dreamworkhq"),
]


def _row(**kw):
    base = _web("w", "Werkstudent Data Science (m/w/d)", "https://www.example.de/karriere/werkstudent-data-science-123",
                ENGLISH_STUDENT, "Bonn")
    base.update(kw)
    return base


def _run_filter(monkeypatch, jobs):
    monkeypatch.setattr(main, "load_digested", lambda: {})
    monkeypatch.setattr(main, "_ever_shown_keys", lambda: set())
    monkeypatch.setattr(main, "_ever_shown_url_hashes", lambda: set())
    monkeypatch.setattr(main, "_fill_missing_bodies", lambda js: [])
    monkeypatch.setattr(main, "_skill_radar", lambda js: None)
    monkeypatch.setattr(main, "_body_retry_ids", lambda reads=None: set())
    out = main.node_filter({"seen": {}, "all_jobs": [dict(j) for j in jobs]})
    return out, {r["id"]: r for r in main._RUN_AUDIT}


def _ids(rows):
    return {j["id"] for j in rows}


class TestSearchAndListPages:
    def test_the_arbeitsagentur_search_page_is_not_one_ad(self):
        j = dict(HERTEN)
        assert not main._web_row_is_one_ad(j)
        assert j["_drop_note"] == "search or list page, not one ad (title: Jobs in)"

    @pytest.mark.parametrize("title", [
        # from the week to 1 December
        "Jobs für Data Analyst/in in Nürnberg, Mittelfranken | Jobsuche der BA",
        "Jobs für KI in Vollzeit mit Homeoffice | Jobsuche der BA",
        "Jobs in Ulm, Donau | Jobsuche der BA",
        "Junior Data Scientist Jobs - 50 Open Positions (Nov 2026) | Haystack",
        "Remote Jobs for Students: 310 open positions | Nomado24",
        "Remote Jobs Cologne: 145 open positions | Nomado24",
        "English-speaking jobs in Hamburg? 177 adverts in English",
        "English-Speaking Jobs in Hamburg: 557 Open Roles - MySeera",
        "Werkstudent Jobs in München – Arbeitsagentur Job List · Apify",
        "Startup Jobs in Munich — Hiring Startups | StartupMap",
        "Tech Werkstudentenjobs & Praktika in Dortmund (November 2026) | workingstudentjobs.de",
        "Minijobs Bielefeld - job.nw.de - Neue Westfälische",
        "Jupiter IT Service UG Careers & Jobs in Germany (2026) | Jupiter IT Service UG karriere",
        "Data Scientist Jobs with Visa Sponsorship | JobMetasearch",
        "Remote Reinforcement Learning Jobs (RL, RLHF, Robotics) | RemoteAI",
        "Umwelt, Politik | Jobs",
        "Psychologie, Psychotherapie, Kultur Jobs - academics",
        "Top Jobs der Woche: Remote- & Hybrid-Jobs mit Gehalt in Sales, IT und Steuer",
        # other forms of the same thing
        "Data Science: 1.234 Jobs gefunden",
        "Werkstudent Data Analytics: 57 Stellenangebote in Köln",
        "Stellenangebote für Werkstudenten in Köln",
        "127 Werkstudent Jobs in Köln",
        "Internships in Berlin for Data Science Students",
        "Open positions at Example GmbH",
        "Studentenjobs in Bonn",
    ])
    def test_list_and_search_titles(self, title):
        j = _row(title=title)
        assert not main._web_row_is_one_ad(j), title
        assert j["_drop_note"].startswith("search or list page, not one ad (title: ")

    @pytest.mark.parametrize("title,url", [
        # single ads the web search found in the week to 1 December
        ("Working Student - Data & AI (all genders) | Jobsuche der BA",
         "https://www.arbeitsagentur.de/jobsuche/jobdetail/12649-1655918-1-S"),
        (JOBLEADS_STUTTGART["title"], JOBLEADS_STUTTGART["url"]),
        ("IT-Experte als AI Engineer (m/w/d) | Job in Frankfurt am Main",
         "https://www.jobvector.de/job/it-experte-692c2c7e9e7d7308/"),
        ("Internship Special Aircraft Services Division - Start date: by arrangement, duration: 3 - 6 months "
         "- Hamburg | hamburger.jobs",
         "https://www.hamburger.jobs/job/internship-special-aircraft-services-division-start-date-arrangement"),
        ("Working Student – Data Engineering & MLOps – TYTAN Technologies GmbH – Munich | Arbeitnow",
         "https://www.arbeitnow.com/jobs/companies/tytan-technologies-gmbh/working-student-data-engineering-264532"),
        ("Stellenausschreibung: Studentische Hilfskraft für das Projekt Q_munity - Queeres Netzwerk NRW",
         "https://queeres-netzwerk.nrw/stellenausschreibung-studentische-hilfskraft-fuer-das-projekt-q_munity/"),
        ("Werkstudent:in (m/w/d) Personalabteilung / HR (KHS-44617) » Krankenhaus-Stellen",
         "https://www.krankenhaus-stellen.de/stellenangebote/werkstudent-in-m-w-d-personalabteilung-hr-khs-44617/"),
        ("Werkstudent:in – HR-Digitalisierung & KI Job in Jena oder full remote - zollsoft Stellenmarkt",
         "https://zollsoft.de/jobs/studentenjobs-praktika/werkstudentin-hr-digitalisierung-ki/"),
        ("Working Student Data Protection - Myworkdayjobs.com",
         "https://iberdrola.wd3.myworkdayjobs.com/en-US/Iberdrola/job/Germany-Berlin/Working-Student_R-35636"),
        (EJOBS["title"], EJOBS["url"]),
        ("Junior Data Scientist | Alfragide | Landing.Jobs", "https://landing.jobs/at/we-are-meta/junior-data-scientist"),
        ("WerkstudentIn internationale Entwicklungszusammenarbeit (m/w/d) in Köln gesucht",
         "https://www.unistellenmarkt.de/anzeige/234061-werkstudentin-internationale-entwicklungszusammenarbeit"),
        # a gender marker names one role, whatever list word stands next to it
        ("Data Engineer (2 Stellen) (m/w/d)", "https://karriere.example.de/stelle/data-engineer-2-stellen-881"),
        ("Data Engineer (m/w/d) – Spark Jobs in der Cloud", "https://karriere.example.de/stelle/data-engineer-882"),
        ("Werkstudent (m/w/d) Batch Jobs mit Python", "https://karriere.example.de/stelle/werkstudent-883"),
        # a site's name, a year, a reference number
        ("Werkstudent Data Science | Werkstudentenjobs.de", "https://www.werkstudentenjobs.de/job/data-science-884"),
        ("Praktikum Data Analytics ab März 2026 - Stellenausschreibung", "https://www.example.de/praktikum-885"),
        ("Data Analyst - Ref. 4711 Stellenanzeige", "https://www.example.de/stelle/data-analyst-4711"),
        # Greenhouse boards and db.jobs serve single ads under search paths
        ("Machine Learning Engineer, Payments", "https://stripe.com/jobs/search?gh_jid=7930343"),
        ("Werkstudent Wirtschaftsprüfung (all genders)",
         "https://karriere-de.forvismazars.com/stellensuche?gh_jid=5047788101"),
        ("Werkstudent:in Geoinformatik – Multikopterbefliegungen",
         "https://db.jobs/de-de/Suche/Werkstudent-in-Geoinformatik-Multikopterbefliegungen-14104036"),
        ("Data Scientist", "https://jobs.example.com/job/12345-data-scientist?q=data+scientist"),
    ])
    def test_single_ads_are_kept(self, title, url):
        j = _row(title=title, url=url)
        assert main._web_row_is_one_ad(j), title
        assert "_drop_note" not in j

    @pytest.mark.parametrize("url", [
        HERTEN["url"],
        "https://www.arbeitsagentur.de/jobsuche/suche?suchbereich=jobs&was=Data+Science&wo=K%C3%B6ln",
        "https://careers.example.com/jobs?q=data+scientist&location=Bonn",
        "https://www.example.de/karriere/stellenangebote?search=werkstudent",
        "https://www.example.de/?s=werkstudent+data",
        "https://jobs.example.com/de-de/suche?keywords=machine+learning",
    ])
    def test_a_search_link_is_a_search_page_whatever_the_title(self, url):
        j = _row(title="Werkstudent Data Science (m/w/d)", url=url)
        assert not main._web_row_is_one_ad(j), url
        assert j["_drop_note"] == "search or list page, not one ad (the link is a search)"

    def test_the_rule_is_for_web_search_rows_only(self):
        for source in ("Greenhouse", "Arbeitsagentur", "linkedin", "indeed"):
            assert main._web_row_is_one_ad(dict(HERTEN, source=source)), source
        assert not main._web_row_is_one_ad(dict(HERTEN, source="WebSearch"))

    def test_the_switch_turns_the_step_off(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_PAGE_FILTER", "off")
        assert main._web_row_is_one_ad(dict(HERTEN))
        stuttgart = dict(JOBLEADS_STUTTGART)
        assert main._web_row_is_one_ad(stuttgart) and stuttgart["location"] == ""


class TestJobLeadsPlace:
    def test_the_city_of_the_title_is_the_place(self):
        for row, city in ((JOBLEADS_STUTTGART, "Stuttgart"), (JOBLEADS_SANKT_GALLEN, "Sankt Gallen"),
                          (JOBLEADS_DUSSELDORF, "Düsseldorf")):         # the scraper had Bonn, from another job
            j = dict(row)
            assert main._web_row_is_one_ad(j)
            assert j["location"] == city

    def test_other_sites_and_other_sources_keep_their_place(self):
        other_site = _row(title="Data Analyst | Köln | Example.com", url="https://www.example.com/job/1", location="")
        assert main._web_row_is_one_ad(other_site) and other_site["location"] == ""
        ats = dict(JOBLEADS_STUTTGART, source="Greenhouse")
        assert main._web_row_is_one_ad(ats) and ats["location"] == ""
        no_city = dict(JOBLEADS_STUTTGART, title="Internship Machine Learning (m/f/d) - JobLeads", location="Ulm")
        assert main._web_row_is_one_ad(no_city) and no_city["location"] == "Ulm"


class TestWebRowsThroughTheFilterStep:
    def test_the_herten_page_is_dropped_with_its_reason_in_the_audit(self, monkeypatch):
        out, audit = _run_filter(monkeypatch, [HERTEN])
        assert "ba-herten" not in _ids(out["new_jobs"]) | _ids(out["by_hand"])
        assert audit["ba-herten"]["filter"] == "Web-search page filter"
        assert audit["ba-herten"]["why"] == "search or list page, not one ad (title: Jobs in)"

    def test_real_single_ads_from_the_web_search_still_reach_the_scorer(self, monkeypatch):
        out, audit = _run_filter(monkeypatch, GOOD_ROWS)
        assert _ids(out["new_jobs"]) == {"ba-detail", "career-page", "aggregator-ad"}, audit
        assert not out["by_hand"]

    def test_rows_with_too_little_text_are_listed_by_hand_not_scored(self, monkeypatch):
        out, audit = _run_filter(monkeypatch, SHORT_ROWS + GOOD_ROWS)
        assert _ids(out["new_jobs"]) == {"ba-detail", "career-page", "aggregator-ad"}
        listed = {j["id"]: j for j in out["by_hand"]}
        # since 28 December 2026 not the one on a Romanian job board, which names no place
        assert set(listed) == {"jobleads-stuttgart", "jobleads-dus", "remote-gig"}
        assert audit["ejobs"]["filter"] == "By-hand check"
        assert listed["jobleads-stuttgart"]["location"] == "Stuttgart"
        assert listed["jobleads-dus"]["location"] == "Düsseldorf"
        # The job in Switzerland stops at the place rules, with its reason.
        assert audit["jobleads-ch"]["filter"] == "Focus-area filter"
        assert audit["jobleads-ch"]["location"] == "Sankt Gallen"
        assert not set(listed) & set(audit)
        assert out["held_over"] == []

    def test_every_check_still_applies_to_a_short_row(self, monkeypatch):
        # Modelled on "Junior Experte / Referent ... | Bonn | JobLeads.com", a full-time
        # ad with a German teaser that the English filter dropped on 28 Nov.
        bonn = dict(JOBLEADS_STUTTGART, id="jobleads-bonn",
                    title='Junior Experte / Referent "Data Analyst & AI" (m/w/d) | Bonn | JobLeads.com',
                    url="https://www.jobleads.com/de/job/junior-experte-referent-data-analyst-ai-m-w-d--bonn--e9b11f3",
                    description="Sie analysieren Daten mit Python und SQL, entwickeln Anwendungen der künstlichen "
                                "Intelligenz für die öffentliche Verwaltung und beraten die Fachreferate bei der "
                                "Auswahl geeigneter Verfahren und Werkzeuge.")
        years = _web("web-years", "Machine Learning Engineer (m/f/d)",
                     "https://careers.example-ai.de/jobs/machine-learning-engineer-77",
                     description="Python, PyTorch and MLOps for our forecasting platform in a remote-first team. "
                                 "You bring 5+ years of professional experience as a machine learning engineer. "
                                 "Professional working proficiency in English.")
        out, audit = _run_filter(monkeypatch, [bonn, years])
        assert not out["new_jobs"] and not out["by_hand"]
        assert audit["jobleads-bonn"]["filter"] == "English filter"
        assert audit["jobleads-bonn"]["location"] == "Bonn"
        assert audit["web-years"]["filter"] == "ExperienceFilter"

    def test_long_rows_and_other_sources_are_not_touched(self, monkeypatch):
        adzuna = dict(GOOD_ROWS[0], id="adzuna", source="Adzuna", url="https://www.adzuna.de/details/1",
                      description=ENGLISH_STUDENT[:450])
        just_long_enough = dict(GOOD_ROWS[2], id="web-500", description=ENGLISH_INTERN[:500])
        out, _ = _run_filter(monkeypatch, [adzuna, just_long_enough])
        assert _ids(out["new_jobs"]) == {"adzuna", "web-500"}
        assert not out["by_hand"]

    def test_the_limit_can_be_changed_or_switched_off(self, monkeypatch):
        assert main._WEB_MIN_CHARS == 500 and main._web_min_chars() == 500
        monkeypatch.setenv("JOBHUNTER_WEB_MIN_CHARS", "0")
        out, _ = _run_filter(monkeypatch, [JOBLEADS_STUTTGART, REMOTE_GIG])
        assert _ids(out["new_jobs"]) == {"jobleads-stuttgart", "remote-gig"} and not out["by_hand"]
        monkeypatch.setenv("JOBHUNTER_WEB_MIN_CHARS", "262")
        out, _ = _run_filter(monkeypatch, [JOBLEADS_STUTTGART, REMOTE_GIG])
        assert _ids(out["new_jobs"]) == {"remote-gig"} and _ids(out["by_hand"]) == {"jobleads-stuttgart"}
        for unreadable in ("a lot", "-5", ""):
            monkeypatch.setenv("JOBHUNTER_WEB_MIN_CHARS", unreadable)
            assert main._web_min_chars() == (0 if unreadable == "-5" else 500), unreadable

    def test_more_rows_than_one_email_lists_wait_for_the_next_one(self, monkeypatch):
        import notifier
        rows = [dict(REMOTE_GIG, id=f"gig-{i}", title=f"Junior Machine Learning Engineer {i} - Remote Job Leads",
                     url=f"https://www.remotejobleads.com/junior-machine-learning-engineer-{i}/")
                for i in range(notifier._BY_HAND_MAX + 2)]
        out, _ = _run_filter(monkeypatch, rows)
        assert len(out["by_hand"]) == notifier._BY_HAND_MAX + 2 and not out["new_jobs"]
        assert out["held_over"] == [f"gig-{i}" for i in (notifier._BY_HAND_MAX, notifier._BY_HAND_MAX + 1)]


# =================================================================================
# A missed email run
# =================================================================================
def _berlin(*args):
    return datetime(*args, tzinfo=BERLIN)


def _record(end_berlin, **kw):
    rec = {"ts": end_berlin.astimezone(timezone.utc).isoformat(timespec="seconds"), "email_ok": True,
           "digest": 3, "near": 0, "by_hand": 0, "phases": {"scrape": 2400, "filter": 60, "score": 60},
           "warnings": []}
    rec.update(kw)
    return rec


class TestMissedRunLine:
    def test_no_line_on_the_first_run_or_an_empty_history(self):
        assert main._missed_run_warnings([], now=_berlin(2026, 12, 1, 10, 1)) == []
        assert main._missed_run_warnings(None, now=_berlin(2026, 12, 1, 10, 1)) == []

    def test_no_line_after_a_normal_night_or_a_normal_day(self):
        day = [_record(_berlin(2026, 11, 30, 10, 45)), _record(_berlin(2026, 11, 30, 17, 46))]
        assert main._missed_run_warnings(day, now=_berlin(2026, 12, 1, 10, 1)) == []
        assert main._missed_run_warnings(day[:1], now=_berlin(2026, 11, 30, 17, 1)) == []

    def test_a_missed_afternoon_run_is_named_with_the_time_of_the_last_record(self):
        history = [_record(_berlin(2026, 11, 30, 10, 45))]          # the 17:00 run left nothing
        (line,) = main._missed_run_warnings(history, now=_berlin(2026, 12, 1, 10, 1))
        assert line.startswith("Missed run? ")
        assert "Mon 30 Nov 10:45 Berlin time" in line
        assert "Tue 1 Dec 10:01 Berlin time" in line
        assert "23 hours" in line and "10:00 and 17:00" in line
        assert "'" not in line            # node_scrape reads source names between quotes

    def test_a_missed_morning_run_and_the_weekend(self):
        saturday = [_record(_berlin(2026, 11, 28, 17, 43))]
        assert main._missed_run_warnings(saturday, now=_berlin(2026, 11, 29, 10, 0)) == []
        friday = [_record(_berlin(2026, 11, 27, 17, 45))]           # Saturday 10:00 left nothing
        (line,) = main._missed_run_warnings(friday, now=_berlin(2026, 11, 28, 17, 1))
        assert "Fri 27 Nov 17:45" in line and "Sat 28 Nov 17:01" in line

    def test_the_night_the_clocks_go_back_is_no_missed_run(self):
        history = [_record(_berlin(2026, 10, 24, 17, 45))]          # summer time; the next morning is winter time
        assert main._missed_run_warnings(history, now=_berlin(2026, 10, 25, 10, 0)) == []

    def test_a_late_start_is_named_only_beyond_the_limit(self):
        history = [_record(_berlin(2026, 11, 30, 17, 46))]
        assert main._missed_run_warnings(history, now=_berlin(2026, 12, 1, 11, 30)) == []
        (line,) = main._missed_run_warnings(history, now=_berlin(2026, 12, 1, 12, 30))
        assert "Tue 1 Dec 12:30 Berlin time" in line and "started very late" in line

    def test_the_limit_is_a_setting_with_an_environment_override(self, monkeypatch):
        history = [_record(_berlin(2026, 11, 30, 10, 45))]
        now = _berlin(2026, 12, 1, 10, 1)
        assert main._MISSED_RUN_HOURS == 18
        monkeypatch.setenv("JOBHUNTER_MISSED_RUN_HOURS", "26")
        assert main._missed_run_warnings(history, now=now) == []
        monkeypatch.setenv("JOBHUNTER_MISSED_RUN_HOURS", "12")
        assert len(main._missed_run_warnings([_record(_berlin(2026, 11, 30, 17, 46))], now=now)) == 1
        for off in ("0", "off", "OFF", "-3"):
            monkeypatch.setenv("JOBHUNTER_MISSED_RUN_HOURS", off)
            assert main._missed_run_warnings(history, now=now) == [], off
        for unreadable in ("soon", "nan", "inf", ""):
            monkeypatch.setenv("JOBHUNTER_MISSED_RUN_HOURS", unreadable)
            assert len(main._missed_run_warnings(history, now=now)) == 1, unreadable

    def test_a_run_whose_email_failed_still_counts_as_a_run(self):
        history = [_record(_berlin(2026, 11, 30, 10, 45)),
                   _record(_berlin(2026, 11, 30, 17, 46), email_ok=False)]
        assert main._missed_run_warnings(history, now=_berlin(2026, 12, 1, 10, 1)) == []

    def test_unreadable_and_future_times_raise_no_line(self):
        assert main._missed_run_warnings([{"ts": "yesterday"}, {"ts": None}, "junk", 7],
                                         now=_berlin(2026, 12, 1, 10, 1)) == []
        future = [_record(_berlin(2026, 12, 1, 12, 0))]
        assert main._missed_run_warnings(future, now=_berlin(2026, 12, 1, 10, 1)) == []

    def test_a_record_without_a_time_zone_is_read_as_utc(self):
        naive = {"ts": "2026-11-30T09:45:00", "email_ok": True, "digest": 1}    # 10:45 Berlin time
        (line,) = main._missed_run_warnings([naive], now=_berlin(2026, 12, 1, 10, 1))
        assert "Mon 30 Nov 10:45 Berlin time" in line

    def test_the_newest_record_counts_whatever_its_place_in_the_file(self):
        history = [_record(_berlin(2026, 11, 30, 17, 46)), _record(_berlin(2026, 11, 30, 10, 45))]
        assert main._missed_run_warnings(history, now=_berlin(2026, 12, 1, 10, 1)) == []

    def test_a_line_that_no_email_carried_is_repeated_in_the_next_run(self):
        old_line = ("Missed run? The last run record was written on Sat 28 Nov 10:44 Berlin time, and this "
                    "run started on Sun 29 Nov 10:00 Berlin time, 23 hours later.")
        quiet = _record(_berlin(2026, 11, 29, 10, 42), digest=0, near=0, by_hand=0,
                        warnings=[old_line, "Source 'Adzuna' has returned 0 jobs"])
        assert main._missed_run_warnings([quiet], now=_berlin(2026, 11, 29, 17, 1)) == [old_line]
        sent = dict(quiet, digest=2)
        assert main._missed_run_warnings([sent], now=_berlin(2026, 11, 29, 17, 1)) == []
        by_hand_only = dict(quiet, by_hand=1)
        assert main._missed_run_warnings([by_hand_only], now=_berlin(2026, 11, 29, 17, 1)) == []
        failed = dict(quiet, digest=2, email_ok=False)
        assert main._missed_run_warnings([failed], now=_berlin(2026, 11, 29, 17, 1)) == [old_line]
        # Late again: both lines, the old one first, each once.
        both = main._missed_run_warnings([quiet], now=_berlin(2026, 11, 30, 10, 0))
        assert both[0] == old_line and len(both) == 2 and both[1].startswith("Missed run? ")

    def test_the_time_falls_back_to_utc_without_time_zone_data(self, monkeypatch):
        import zoneinfo

        def missing(key):
            raise zoneinfo.ZoneInfoNotFoundError(key)
        monkeypatch.setattr(zoneinfo, "ZoneInfo", missing)
        assert main._berlin_clock(datetime(2026, 11, 30, 9, 45, tzinfo=timezone.utc)) == "Mon 30 Nov 09:45 UTC"


class TestMissedRunInTheBanner:
    @staticmethod
    def _scrape(monkeypatch, history, **fakes):
        import scrapers
        monkeypatch.setattr(main, "load_seen", lambda: {})
        monkeypatch.setattr(main, "_load_run_history", lambda: history)
        monkeypatch.setattr(main, "_load_source_registry", lambda: {})
        monkeypatch.setattr(main, "_absent_source_warnings_from", lambda registry, counts: [])
        monkeypatch.setattr(main, "_quiet_today", lambda registry, counts: [])
        monkeypatch.setattr(main, "scrape_all", lambda: [])
        monkeypatch.setattr(scrapers, "jobspy_lane_warnings", lambda: ["lane 1", "lane 2", "lane 3", "lane 4"])
        for name, fake in fakes.items():
            monkeypatch.setattr(main, name, fake)
        return main.node_scrape({})["health_warnings"]

    def test_the_line_comes_first_in_the_banner(self, monkeypatch):
        last = datetime.now(timezone.utc) - timedelta(hours=30)
        history = [{"ts": last.isoformat(timespec="seconds"), "email_ok": True, "digest": 1,
                    "sources": {"Adzuna": 40}, "phases": {}}] * 3
        warnings = self._scrape(monkeypatch, history,
                                _dead_source_warnings=lambda h, c: ["Source 'Adzuna' has returned 0 jobs"])
        assert warnings[0].startswith("Missed run? ") and "30 hours" in warnings[0]
        assert warnings[1] == "Source 'Adzuna' has returned 0 jobs"
        assert warnings[2:6] == ["lane 1", "lane 2", "lane 3", "lane 4"]

    def test_no_line_after_a_normal_gap(self, monkeypatch):
        recent = datetime.now(timezone.utc) - timedelta(hours=2)
        warnings = self._scrape(monkeypatch, [{"ts": recent.isoformat(timespec="seconds"), "email_ok": True}])
        assert not [w for w in warnings if w.startswith("Missed run?")]

    def test_a_broken_check_does_not_stop_the_run(self, monkeypatch, capsys):
        def broken(history, now=None):
            raise OverflowError("date value out of range")
        warnings = self._scrape(monkeypatch, [{"ts": "2026-11-30T09:45:00+00:00"}], _missed_run_warnings=broken)
        assert warnings[:4] == ["lane 1", "lane 2", "lane 3", "lane 4"]
        assert not [w for w in warnings if w.startswith("Missed run?")]
        assert "[Missed run] could not read the run history (OverflowError)" in capsys.readouterr().out


# =================================================================================
# Job boards that are gone, and the monthly board health check
# =================================================================================
# Each answered HTTP 404 on its own public endpoint whenever it was asked on 1
# and 2 December 2026.
GONE = {
    "GREENHOUSE_SLUGS": ("amplitude", "blackforestlabs", "carbonfuture", "clarityai", "clickhouse", "doctolib",
                         "kayak", "parloa", "postman", "razor-group", "skyscanner", "thoughtworks", "truelayer",
                         "xai"),
    "LEVER_SLUGS": ("mistral", "trustly", "trustyou"),
    "ASHBY_SLUGS": ("browserbase", "cursor", "real"),
    "PERSONIO_SLUGS": ("appsfactory-gmbh", "audibene", "bbg", "cabify", "candis", "celonis", "crypto-finance",
                       "deepset", "dermanostic", "hypofriend", "iqm", "limehome", "momox", "payhawk", "pitch",
                       "selfmade", "sevdesk", "smava", "tangany", "urbansportsclub"),
    "RECRUITEE_SLUGS": ("constellr",),
}


class TestGoneBoards:
    @pytest.mark.parametrize("name", sorted(GONE))
    def test_boards_that_are_gone_are_no_longer_read(self, name):
        left = set(GONE[name]) & set(getattr(config, name))
        assert not left, (name, left)

    def test_forty_one_boards_and_one_dated_comment_that_lists_them(self):
        assert sum(len(v) for v in GONE.values()) == 41
        src = Path(config.__file__).read_text(encoding="utf-8")
        start = src.index("# -- Boards removed on 2026-12-02")
        block = src[start:src.index("GREENHOUSE_SLUGS = [")]
        for slugs in GONE.values():
            for s in slugs:
                assert f" {s}," in block or f" {s}\n" in block, s
        assert src.count("Boards removed on 2026-12-02") == 1

    def test_the_same_names_on_another_board_stay_where_they_answer(self):
        assert "celonis" in config.GREENHOUSE_SLUGS and "cabify" in config.GREENHOUSE_SLUGS
        assert "limehome" in config.RECRUITEE_SLUGS

    @pytest.mark.parametrize("name,slug", [
        ("ASHBY_SLUGS", "langfuse"), ("GREENHOUSE_SLUGS", "traderepublic"), ("LEVER_SLUGS", "qonto"),
        ("PERSONIO_SLUGS", "sipgate"), ("RECRUITEE_SLUGS", "flower"), ("SMARTRECRUITERS_SLUGS", "Visa"),
        ("GREENHOUSE_SLUGS", "valtech"),     # 404 once on 1 November, back since
    ])
    def test_boards_with_no_open_jobs_or_a_single_404_stay(self, name, slug):
        assert slug in getattr(config, name)


class TestBoardHealthCheck:
    def test_a_404_is_asked_again_before_the_board_counts_as_gone(self):
        answers = iter([(404, 0), (200, 4)])
        pauses = []
        verdict = health_check._probe("ashby", "x", lambda slug: next(answers), pause=pauses.append)
        assert verdict[2] == "OK" and verdict[5] == [404, 200]
        assert pauses == [health_check.CONFIRM_PAUSE_SECONDS]

    def test_gone_only_when_both_answers_say_so(self):
        never = lambda s: None                                      # noqa: E731
        gone = health_check._probe("ashby", "x", lambda slug: (404, 0), pause=never)
        assert gone[2] == "DEAD" and gone[5] == [404, 404]
        answers = iter([(410, 0), (404, 0)])
        assert health_check._probe("lever", "x", lambda slug: next(answers), pause=never)[2] == "DEAD"
        for second in ((503, 0), (403, 0), (200, 0)):
            answers = iter([(404, 0), second])
            verdict = health_check._probe("ashby", "x", lambda slug: next(answers), pause=never)
            assert verdict[2] == ("EMPTY" if second[0] == 200 else "UNREACHABLE"), second
        answers = iter([(403, 0), (404, 0)])                        # the first answer was no 404
        assert health_check._probe("ashby", "x", lambda slug: next(answers), pause=never)[2] == "UNREACHABLE"

    def test_an_error_is_retried_after_the_short_pause(self):
        calls, pauses = [], []

        def checker(slug):
            calls.append(slug)
            if len(calls) == 1:
                raise TimeoutError("read timed out")
            return 200, 7
        verdict = health_check._probe("greenhouse", "n26", checker, pause=pauses.append)
        assert verdict[2] == "OK" and verdict[5] == ["TimeoutError", 200]
        assert pauses == [health_check.RETRY_PAUSE_SECONDS]

    def test_each_platform_is_asked_one_board_at_a_time(self):
        lock = threading.Lock()
        active, peak = defaultdict(int), defaultdict(int)

        def checker_for(platform):
            def checker(slug):
                with lock:
                    active[platform] += 1
                    peak[platform] = max(peak[platform], active[platform])
                time.sleep(0.005)
                with lock:
                    active[platform] -= 1
                return 200, 3
            return checker

        targets = [(p, [f"{p}-{i}" for i in range(6)], checker_for(p)) for p in ("greenhouse", "lever", "ashby")]
        assert health_check.main(targets=targets, pause=lambda s: None) == 0
        assert dict(peak) == {"greenhouse": 1, "lever": 1, "ashby": 1}

    def test_a_gone_board_is_printed_with_its_address_and_both_answers(self, capsys):
        targets = [("ashby", ["real"], lambda slug: (404, 0)), ("lever", ["neon"], lambda slug: (200, 2))]
        assert health_check.main(targets=targets, pause=lambda s: None) == 1
        out = capsys.readouterr().out
        assert "https://api.ashbyhq.com/posting-api/job-board/real" in out
        assert "404, 404" in out
        assert "1 dead board(s)" in out

    def test_a_single_404_does_not_fail_the_build(self, capsys):
        answers = iter([(404, 0), (200, 5)])
        targets = [("greenhouse", ["valtech"], lambda slug: next(answers))]
        assert health_check.main(targets=targets, pause=lambda s: None) == 0
        assert "All boards healthy" in capsys.readouterr().out

    def test_the_addresses_are_the_ones_the_scrapers_read(self):
        assert health_check.address("greenhouse", "n26") == "https://boards-api.greenhouse.io/v1/boards/n26/jobs"
        assert health_check.address("lever", "neon") == "https://api.lever.co/v0/postings/neon?mode=json"
        assert health_check.address("ashby", "deepl") == "https://api.ashbyhq.com/posting-api/job-board/deepl"
        assert health_check.address("personio", "gesis") == "https://gesis.jobs.personio.de/xml"
        assert health_check.address("recruitee", "inovex") == "https://inovex.recruitee.com/api/offers"
        assert health_check.address("smartrecruiters", "Visa") == (
            "https://api.smartrecruiters.com/v1/companies/Visa/postings?limit=1")

    def test_every_configured_board_is_checked(self):
        checked = {(p, s) for p, slugs, _ in health_check._TARGETS for s in slugs}
        assert len(checked) == len({("greenhouse", s) for s in config.GREENHOUSE_SLUGS}
                                   | {("lever", s) for s in config.LEVER_SLUGS}
                                   | {("ashby", s) for s in config.ASHBY_SLUGS}
                                   | {("personio", s) for s in config.PERSONIO_SLUGS}
                                   | {("recruitee", s) for s in config.RECRUITEE_SLUGS}
                                   | {("smartrecruiters", s) for s in config.SMARTRECRUITERS_SLUGS})
