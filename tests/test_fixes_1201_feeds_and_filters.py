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
