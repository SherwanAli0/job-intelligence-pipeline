"""A garbled feed, two filters and the audit (fixes of 1 December 2026).

Found in the analysis of every ad from 25 November to 1 December 2026:

- The Personio feed answers "text/xml" without a charset, so requests read its
  UTF-8 bytes as ISO-8859-1 and places arrived as "KÃ¶ln". Four GESIS
  internships in Köln were dropped as on-site outside North Rhine-Westphalia;
  41 Personio rows had broken umlauts that week.
- The experience filter dropped "Werkstudent:in KI-Projektmanagement und
  Digitalstrategie" for "viele langjährige Kolleg:innen", a sentence about
  colleagues, not a requirement.
- A job whose scoring failed is tried again in the next run, and the freshness
  filter could then drop it as too old.
- Drops by the English filter and the Master's filter left no words in the
  audit, so nobody could judge them afterwards.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest
import requests
from bs4 import BeautifulSoup
from requests.structures import CaseInsensitiveDict

import config
import main
import scrapers


# -- 1. the Personio feed ---------------------------------------------------------
FEED = """<?xml version="1.0" encoding="UTF-8"?>
<workzag-jobs>
<position>
<id>2840863</id>
<office>Köln</office>
<name>Pflichtpraktikum Survey Data Curation</name>
<jobDescriptions><jobDescription><name>Deine Aufgaben</name><value><![CDATA[<p>Du unterstützt unser Team in Köln bei der Aufbereitung von Umfragedaten.</p>]]></value></jobDescription></jobDescriptions>
<createdAt>2026-12-01T10:00:00+00:00</createdAt>
</position>
<position>
<id>2840157</id>
<office>München</office>
<name>Werkstudent (m/w/d) für Data Science</name>
<createdAt>2026-12-01T10:00:00+00:00</createdAt>
</position>
</workzag-jobs>
"""

ASCII_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<workzag-jobs><position><id>7</id><office>Bonn</office><name>Working Student Data Engineering</name>
<createdAt>2026-12-01T10:00:00+00:00</createdAt></position></workzag-jobs>
"""


def _feed_response(xml: str, content_type: str = "text/xml"):
    """A response built the way requests builds one. Personio answers with
    "text/xml" and no charset (checked on all 75 live feeds, 2 December 2026),
    and requests then reads the body as ISO-8859-1."""
    r = requests.models.Response()
    r.status_code = 200
    r._content = xml.encode("utf-8")
    r.headers = CaseInsensitiveDict({"Content-Type": content_type})
    r.encoding = requests.utils.get_encoding_from_headers(r.headers)
    r.url = "https://gesis.jobs.personio.de/xml"
    return r


@pytest.fixture
def personio(monkeypatch):
    """scrape_personio over one board whose answer is the given response."""
    monkeypatch.setattr(scrapers, "PERSONIO_SLUGS", ["gesis"])
    monkeypatch.setattr(scrapers.time, "sleep", lambda s: None)
    monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", set())

    def run(response):
        monkeypatch.setattr(scrapers.requests, "get", lambda url, **kw: response)
        return {row["url"].rsplit("/", 1)[-1]: row for row in scrapers.scrape_personio()}

    yield run
    scrapers._BOARDS_READ.clear()


def _old_reading(xml: str, pid: str) -> dict:
    """The row the reader built before 2 December 2026: requests' text, parsed."""
    soup = BeautifulSoup(_feed_response(xml).text, "xml")
    pos = next(p for p in soup.find_all("position") if scrapers._personio_text(p, "id") == pid)
    return scrapers.job(title=scrapers._personio_text(pos, "name"), company="Gesis",
                        location=scrapers._personio_text(pos, "office"),
                        url=f"https://gesis.jobs.personio.de/job/{pid}", source="Personio")


class TestThePersonioFeedIsReadAsUtf8:
    def test_requests_alone_garbles_this_feed(self):
        # the cause, as it happens in production: no charset, so ISO-8859-1
        r = _feed_response(FEED)
        assert r.encoding == "ISO-8859-1"
        assert "KÃ¶ln" in r.text and "MÃ¼nchen" in r.text
        assert _old_reading(FEED, "2840863")["location"] == "KÃ¶ln"

    def test_koeln_and_muenchen_arrive_intact(self, personio):
        rows = personio(_feed_response(FEED))
        assert rows["2840863"]["location"] == "Köln"
        assert rows["2840157"]["location"] == "München"
        assert rows["2840157"]["title"] == "Werkstudent (m/w/d) für Data Science"
        assert "Du unterstützt unser Team in Köln" in rows["2840863"]["description"]
        for row in rows.values():
            assert "Ã" not in row["title"] + row["location"] + row["description"]

    def test_the_gesis_internship_in_koeln_is_in_the_focus_area(self, personio):
        # https://gesis.jobs.personio.de/job/2840863 was dropped on 1 December
        row = personio(_feed_response(FEED))["2840863"]
        row["_form"] = main._job_form(row)
        main._tag_where(row)
        assert row["_nrw"] and main._is_in_focus_area(row)

    def test_a_feed_that_names_its_charset_is_read_as_named(self, personio):
        rows = personio(_feed_response(FEED, "text/xml; charset=UTF-8"))
        assert rows["2840863"]["location"] == "Köln"
        assert rows["2840157"]["location"] == "München"

    def test_correct_plain_text_stays_unchanged(self, personio):
        (row,) = personio(_feed_response(ASCII_FEED)).values()
        old = _old_reading(ASCII_FEED, "7")
        assert (row["title"], row["location"], row["id"]) == (old["title"], old["location"], old["id"])
        assert row["title"] == "Working Student Data Engineering" and row["location"] == "Bonn"

    def test_a_fake_answer_with_text_only_still_works(self, personio):
        class _Text:
            status_code = 200
            text = ASCII_FEED
        (row,) = personio(_Text()).values()
        assert row["location"] == "Bonn"


class TestIdsOfAdsSeenBeforeTheFix:
    URL = "https://gesis.jobs.personio.de/job/2840157"

    def test_an_ad_seen_under_its_garbled_title_keeps_that_id(self, personio, monkeypatch):
        # Without this, every Personio ad with an umlaut in its title (392 of
        # 870 on 2 December 2026) would look new once and go through the
        # filters again.
        old = _old_reading(FEED, "2840157")
        assert old["title"] == "Werkstudent (m/w/d) fÃ¼r Data Science"
        monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", {old["id"]})
        row = personio(_feed_response(FEED))["2840157"]
        assert row["id"] == old["id"]
        assert row["title"] == "Werkstudent (m/w/d) für Data Science"
        assert row["location"] == "München"

    def test_a_new_ad_gets_the_id_of_its_real_title(self, personio):
        row = personio(_feed_response(FEED))["2840157"]
        assert row["id"] == scrapers.make_id(self.URL, "Werkstudent (m/w/d) für Data Science", "Gesis")
        assert row["id"] != _old_reading(FEED, "2840157")["id"]

    def test_a_title_without_umlauts_keeps_its_id_anyway(self, personio, monkeypatch):
        old = _old_reading(FEED, "2840863")
        monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", {old["id"]})
        assert personio(_feed_response(FEED))["2840863"]["id"] == old["id"]


# -- 2. the experience filter -----------------------------------------------------
GERMAN = ("Du unterstützt unser Team bei der Planung von Projekten und der Digitalstrategie. "
          "Du arbeitest mit Python und modernen Werkzeugen und bist an einer Hochschule eingeschrieben. ")
ENGLISH = ("We are an international team and our working language is English. "
           "In this role the student works with data, builds dashboards and supports the analytics team. ")
COLLEAGUES = ("Nach dem Studium hast du bei uns beste Übernahmechancen. "
              "Viele langjährige Kolleg:innen sind schon im Studium bei uns eingestiegen.")


def _student(sentence: str, filler: str = GERMAN) -> dict:
    return {"id": "x", "title": "Werkstudent:in KI-Projektmanagement und Digitalstrategie (M/W/D)",
            "company": "Karl Gemünden", "location": "Ingelheim am Rhein", "source": "indeed",
            "url": "https://de.indeed.com/viewjob?jk=e4b5a079e2d06bde",
            "description": f"{filler}{sentence} {filler}"}


class TestExperienceWordsAboutOthers:
    def test_the_sentence_about_colleagues_is_no_requirement(self):
        j = _student(COLLEAGUES)
        assert main._no_experience_overload(j)
        assert "_drop_note" not in j

    @pytest.mark.parametrize("sentence", [
        # the company, its staff, its customers, its partners (seen in the
        # week of 25 November 2026, or the same kind of sentence)
        "Profitiere von einem langjährigen Netzwerk – Zusammenarbeit mit Mittelständlern aus der Region.",
        "Acme Deutschland ist ein mittelständisches Unternehmen bei Bonn mit langjähriger Erfahrung "
        "im Bereich Systemintegration.",
        "Wir pflegen langjährige Partnerschaften mit Hochschulen.",
        "Ein Team aus langjährigen Mitarbeitenden freut sich auf dich.",
        "Unser Team besteht aus erfahrenen und langjährigen Mitarbeiter:innen.",
        "Langjährige Kunden wie Siemens und Bosch vertrauen uns.",
        "Unsere langjährigen Kunden schätzen unsere Arbeit.",
        "Wir sind ein langjähriges Familienunternehmen.",
        "Wir bieten dir eine langjährige Perspektive in unserem Team.",
        "Du arbeitest in mehrjährigen Projekten mit unseren Kunden.",
        "Unsere Kolleg:innen mit langjähriger Erfahrung unterstützen dich beim Einstieg.",
        "Unsere Kunden und unsere Kolleg:innen mit langjähriger Erfahrung begleiten dich.",
        "Unser Kunde ist ein Unternehmen mit langjähriger Erfahrung im Maschinenbau.",
        "Our customers have trusted us for several years.",
        "Our team members have several years of experience in machine learning.",
        "Acme is a company with several years of experience in AI.",
    ])
    def test_words_about_the_company_its_staff_or_its_customers_drop_nothing(self, sentence):
        j = _student(sentence)
        assert main._no_experience_overload(j), sentence
        assert "_drop_note" not in j

    @pytest.mark.parametrize("sentence", [
        # the requirements of the same week, as they stood in the ads
        "Du verfügst über langjährige Berufserfahrung in einer Unternehmensberatung.",
        "Du hast eine Bankausbildung mit mehrjähriger Berufserfahrung im Finanzbereich.",
        "Langjährige Führungserfahrung (mindestens 4 Jahre).",
        "Mehrjährige Berufserfahrung in IT-Service- oder Industrieprojekten.",
        "Ausbildung mit mehrjähriger qualifizierter Berufserfahrung.",
        "You have several years of experience as a data engineer.",
        "Several years of professional software engineering.",
        "Multiple years of hands-on offensive security experience.",
        # and other ways of asking for it
        "Du bringst mehrjährige Berufserfahrung mit.",
        "Mehrjährige einschlägige und praktische Berufserfahrung.",
        "Sie haben mehrjährige, einschlägige Berufserfahrung.",
        "Du hast mehrjährige Praxis in der Datenanalyse.",
        "Mehrjährige Tätigkeit als Data Scientist.",
        "Du verfügst über langjährige Expertise im Bereich Cloud.",
        "Du hast mehrjähriges Know-how in SAP.",
        "Berufserfahrung: mehrjährig.",
        "Erfahrung (mehrjährig) in Python.",
        "Mehrere Jahre Berufserfahrung im Bereich Data Science.",
        "Wir suchen Verstärkung mit langjähriger Erfahrung.",
        "Unser Team sucht Verstärkung mit langjähriger Erfahrung.",
        "Unsere Kolleg:innen erwarten von dir mehrjährige Erfahrung.",
        "Unsere Kunden setzen mehrjährige Erfahrung voraus.",
        "Der ideale Kandidat ist ein Data Scientist mit mehrjähriger Erfahrung.",
        "Der/die Kandidat:in ist ein Profi mit mehrjähriger Erfahrung.",
        "Für unser Team suchen wir eine Persönlichkeit mit mehrjähriger Erfahrung.",
        "Unsere Kunden profitieren von deiner mehrjährigen Erfahrung.",
        "Our team members should bring several years of experience.",
        "Our customers expect several years of experience.",
        "The ideal candidate is a person with several years of experience.",
    ])
    def test_a_requirement_still_drops(self, sentence):
        j = _student(sentence)
        assert not main._no_experience_overload(j), sentence
        assert j["_drop_note"]

    def test_the_old_reading_can_be_switched_back(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_EXP_CONTEXT", "off")
        j = _student(COLLEAGUES)
        assert not main._no_experience_overload(j)
        assert "langjährige kolleg:innen" in j["_drop_note"]


# -- 3. a score retry passes the age rule -----------------------------------------
def _days_ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def _wanted(id_, **kw):
    j = {"id": id_, "title": "Working Student Data Science", "company": f"Acme {id_}",
         "location": "Bonn, North Rhine-Westphalia, Germany", "source": "linkedin",
         "url": f"https://www.linkedin.com/jobs/view/{id_}", "posted_at": _days_ago(10),
         "description": ENGLISH * 3}
    j.update(kw)
    return j


@pytest.fixture
def run_filter(monkeypatch, tmp_path):
    """node_filter with the retry files in a temporary folder."""
    monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
    monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
    monkeypatch.setattr(main, "load_digested", lambda: {})
    monkeypatch.setattr(main, "_ever_shown_keys", lambda: set())
    monkeypatch.setattr(main, "_fill_missing_bodies", lambda js: [])
    monkeypatch.setattr(main, "_skill_radar", lambda js: None)
    monkeypatch.setattr(config, "is_catchup", lambda today=None: False)

    def run(jobs, score_retry=None, body_retry=None):
        if score_retry is not None:
            (tmp_path / "score_retry.json").write_text(json.dumps(score_retry), encoding="utf-8")
        if body_retry is not None:
            (tmp_path / "body_retry.json").write_text(json.dumps(body_retry), encoding="utf-8")
        out = main.node_filter({"seen": {}, "all_jobs": jobs})
        return {j["id"] for j in out["new_jobs"]}, {r["id"]: r for r in main._RUN_AUDIT}

    return run


class TestScoreRetriesPassTheAgeRule:
    def test_the_reader_returns_the_ids_of_the_retry_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
        assert main._score_retry_ids() == set()                       # no file yet
        (tmp_path / "score_retry.json").write_text('{"a": 1, "b": 2}', encoding="utf-8")
        assert main._score_retry_ids() == {"a", "b"}
        (tmp_path / "score_retry.json").write_text("{not json", encoding="utf-8")
        assert main._score_retry_ids() == set()

    def test_a_job_whose_scoring_failed_is_not_dropped_as_too_old(self, run_filter):
        kept, audit = run_filter([_wanted("retried"), _wanted("stale")], score_retry={"retried": 1})
        assert audit["stale"]["filter"] == "Freshness filter"
        assert "retried" in kept and "retried" not in audit

    def test_a_body_retry_still_passes_as_before(self, run_filter):
        kept, audit = run_filter([_wanted("body")], score_retry={}, body_retry={"body": 1})
        assert "body" in kept

    def test_the_old_rule_can_be_switched_back(self, run_filter, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SCORE_RETRY_EXEMPT", "off")
        kept, audit = run_filter([_wanted("retried")], score_retry={"retried": 1})
        assert audit["retried"]["filter"] == "Freshness filter"
