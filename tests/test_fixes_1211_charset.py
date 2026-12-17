"""Fetched pages are decoded by their real character set (11 December 2026).

Found in the runs of 10 and 11 December: the page reader took r.text, and
requests reads a "text/html" answer that names no charset as ISO-8859-1. 41 of
the 91 ads judged carried text decoded that way (every Workday page among
them), and the German check read no demand above B1 in ads that had one.
scrapers._response_text decodes the bytes received once: a byte order mark, the
charset of the header (a Latin-1 name over UTF-8 bytes is read as UTF-8), a
meta charset, strict UTF-8, then windows-1252. JOBHUNTER_PAGE_CHARSET=off reads
r.text as before.

Every response is built the way requests builds one (its encoding from
requests.utils.get_encoding_from_headers); no test leaves the machine. The
employers and ad lines are invented.
"""
import pytest
import requests
from requests.structures import CaseInsensitiveDict

import evidence
import scorer
import scrapers

URL = "https://karriere.beispiel-daten.de/stellen/werkstudent-datenanalyse-4711"


def _response(body: bytes, content_type: str | None = "text/html"):
    """A response as requests builds it: the encoding comes from the header,
    so "text/html" without a charset is ISO-8859-1."""
    r = requests.models.Response()
    r.status_code = 200
    r._content = body
    r.headers = CaseInsensitiveDict({"Content-Type": content_type} if content_type else {})
    r.encoding = requests.utils.get_encoding_from_headers(r.headers)
    r.url = URL
    return r


def _page(*lines: str, head: str = "") -> str:
    items = "".join(f"<li>{line}</li>" for line in lines)
    return (f"<html><head>{head}<title>Werkstudent Datenanalyse (m/w/d)</title></head><body>"
            "<main><h1>Werkstudent Datenanalyse (m/w/d)</h1>"
            "<p>Die Beispiel Daten GmbH in Köln baut Werkzeuge für die Auswertung von Messdaten. "
            "Für unser Team suchen wir ab sofort eine Werkstudentin oder einen Werkstudenten.</p>"
            "<h2>Deine Aufgaben</h2><ul><li>Du wertest Messreihen in Python und SQL aus</li>"
            "<li>Du baust Berichte für unsere Kundinnen und Kunden</li></ul>"
            f"<h2>Dein Profil</h2><ul>{items}</ul></main></body></html>")


AD = _page("Laufendes Studium der Informatik, Statistik oder eines ähnlichen Fachs",
           "Du sprichst fließend Englisch",
           "Gute Deutschkenntnisse in Wort und Schrift")


@pytest.fixture(autouse=True)
def _switch(monkeypatch):
    """The default for every test here, whatever the environment says (2026-12-17: one test failed
    where JOBHUNTER_PAGE_CHARSET=off was set)."""
    monkeypatch.delenv("JOBHUNTER_PAGE_CHARSET", raising=False)


@pytest.fixture
def fetch(monkeypatch):
    """_fetch_full_description over one answer; robots are off in the tests (conftest)."""
    def run(response, url=URL):
        monkeypatch.setattr(scrapers, "_guarded_get", lambda u, **kw: response)
        return scrapers._fetch_full_description(url)
    return run


class TestAUtf8PageWithoutACharset:
    def test_requests_alone_garbles_it(self):
        r = _response(AD.encode("utf-8"))
        assert r.encoding == "ISO-8859-1"
        assert "fließend" not in r.text and "flieÃ\u009fend" in r.text
        assert "KÃ¶ln" in r.text

    def test_the_page_reader_reads_it_right(self, fetch):
        text = fetch(_response(AD.encode("utf-8")))
        assert "Du sprichst fließend Englisch" in text
        assert "Gute Deutschkenntnisse in Wort und Schrift" in text
        assert "Köln" in text and "Ã" not in text

    def test_the_audit_phrase_of_10_december_reads_right_and_the_german_check_finds_b2(self, fetch, monkeypatch):
        page = _page("Laufendes Studium der Informatik", "Sprache: du verfügst über gute Deutschkenntnisse")
        r = _response(page.encode("utf-8"))
        assert "du verfügst über gute Deutschkenntnisse" not in r.text      # as stored on 10 December
        text = fetch(r)
        assert "du verfügst über gute Deutschkenntnisse" in text
        rank, quote = evidence.required_level(text, "german")
        assert rank == 4                                                    # B2
        assert "du verfugst uber gute deutschkenntnisse" in quote
        monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1")
        assert scorer._requires_fluent_german(text.lower(), text)

    def test_json_ld_with_raw_utf8(self, fetch, monkeypatch):
        description = ("<p>Du unterstützt unser Team bei der Auswertung von Sensordaten und baust Modelle "
                       "in Python. Du arbeitest eng mit den Ingenieurinnen und Ingenieuren zusammen.</p>"
                       "<ul><li>Studium der Informatik oder Mathematik</li>"
                       "<li>Fließende Deutschkenntnisse</li><li>Sehr gute Englischkenntnisse</li></ul>")
        page = ('<html><head><script type="application/ld+json">{"@context": "https://schema.org", '
                '"@type": "JobPosting", "title": "Werkstudent Sensordaten (m/w/d)", "description": "'
                + description.replace('"', '\\"') + '"}</script></head><body><div id="app"></div></body></html>')
        monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1")
        r = _response(page.encode("utf-8"))
        old = scrapers._block_text(scrapers.BeautifulSoup(scrapers._parse_jsonld_jobposting(r.text)["description"],
                                                          "html.parser"))
        assert not scorer._requires_fluent_german(old.lower(), old)          # garbled: no demand read
        text = fetch(r)
        assert "Fließende Deutschkenntnisse" in text
        assert evidence.required_level(text, "german")[0] == 5
        assert scorer._requires_fluent_german(text.lower(), text)


class TestTheOrderOfTheSteps:
    def test_a_charset_in_the_header_wins(self):
        # The header names Latin-9, where byte A4 is the euro sign; the meta
        # tag's Latin-1 would read it as a currency sign.
        body = ('<html><head><meta charset="iso-8859-1"></head><body>'
                "Vergütung: 15 € pro Stunde</body></html>").encode("iso-8859-15")
        text = scrapers._response_text(_response(body, "text/html; charset=ISO-8859-15"))
        assert "Vergütung: 15 € pro Stunde" in text

    def test_a_meta_charset_on_a_real_latin1_page(self):
        body = ('<html><head><meta charset="iso-8859-1"><title>Praktikum</title></head><body>'
                "Du sprichst fließend Deutsch und arbeitest in Köln.</body></html>").encode("latin-1")
        text = scrapers._response_text(_response(body))
        assert "Du sprichst fließend Deutsch und arbeitest in Köln." in text
        assert "�" not in text

    def test_a_meta_charset_decides_where_the_last_step_would_not(self):
        body = ('<html><head><meta charset="ISO-8859-15"></head><body>'
                "Zuschuss: 30 € im Monat</body></html>").encode("iso-8859-15")
        assert "Zuschuss: 30 € im Monat" in scrapers._response_text(_response(body))

    def test_an_http_equiv_meta_charset(self):
        body = ('<html><head><meta http-equiv="Content-Type" content="text/html; charset=iso-8859-2">'
                "</head><body>Praktikum in Łódź, Data Science</body></html>").encode("iso-8859-2")
        text = scrapers._response_text(_response(body))
        assert "Praktikum in Łódź, Data Science" in text

    def test_a_byte_order_mark_decides(self):
        page = "<html><body>Werkstudent Datenanalyse in Düsseldorf</body></html>"
        utf16 = scrapers._response_text(_response(page.encode("utf-16"), "text/html; charset=iso-8859-1"))
        assert utf16 == page
        utf8 = scrapers._response_text(_response(b"\xef\xbb\xbf" + page.encode("utf-8")))
        assert utf8 == page                                                 # the mark itself is gone

    def test_a_latin1_name_over_valid_utf8_bytes_is_read_as_utf8(self):
        for name in ("ISO-8859-1", "latin-1", "us-ascii", "windows-1252"):
            r = _response(AD.encode("utf-8"), f"text/html; charset={name}")
            assert "Du sprichst fließend Englisch" in scrapers._response_text(r), name

    def test_a_latin1_name_over_latin1_bytes_stays_latin1(self):
        body = "<p>Gute Deutschkenntnisse, Einsatzort Köln</p>".encode("latin-1")
        text = scrapers._response_text(_response(body, "text/html; charset=ISO-8859-1"))
        assert text == "<p>Gute Deutschkenntnisse, Einsatzort Köln</p>"

    def test_bytes_that_are_not_utf8_fall_back_to_windows_1252(self):
        body = "<p>„Werkstudent“ – 450 € im Monat, Köln</p>".encode("cp1252")
        assert scrapers._response_text(_response(body)) == "<p>„Werkstudent“ – 450 € im Monat, Köln</p>"

    def test_a_name_python_does_not_know_moves_on(self):
        r = _response(AD.encode("utf-8"), "text/html; charset=x-no-such-charset")
        assert "Du sprichst fließend Englisch" in scrapers._response_text(r)
        r = _response(AD.encode("utf-8"), "text/html; charset=base64")
        assert "Du sprichst fließend Englisch" in scrapers._response_text(r)

    def test_a_utf8_page_with_one_broken_byte_keeps_its_umlauts(self):
        body = AD.encode("utf-8").replace(b"Englisch", b"Engl\xffisch")
        text = scrapers._response_text(_response(body, "text/html; charset=utf-8"))
        assert "Du sprichst fließend Engl�isch" in text and "Köln" in text

    def test_an_answer_without_bytes_gives_its_text(self):
        class _Text:
            status_code = 200
            text = "<p>Köln</p>"
        assert scrapers._response_text(_Text()) == "<p>Köln</p>"


class TestTheEdgesOfTheSteps:
    """Found on 11 December in answers built the way requests builds them: the last step read every page
    that was not clean UTF-8 as windows-1252, an XML feed's own declaration was not read, and a wrong
    <meta charset="utf-16"> turned a UTF-8 page into CJK characters."""

    def test_a_utf8_page_with_one_broken_byte_and_no_charset_keeps_its_umlauts(self):
        body = AD.encode("utf-8").replace(b"Englisch", b"Engl\xffisch")
        text = scrapers._response_text(_response(body))
        assert "Du sprichst fließend Engl�isch" in text and "Köln" in text and "Ã" not in text
        assert "Köln" in scrapers._utf8_text(_response(body))                # XING, E.ON and Personio read it so
        with_mark = scrapers._response_text(_response(b"\xef\xbb\xbf" + body))
        assert with_mark.startswith("<html>") and "fließend" in with_mark

    def test_a_long_utf8_page_may_have_a_few_more_broken_bytes(self):
        body = (AD.replace("</main>", "<p>" + "Wir freuen uns auf deine Bewerbung. " * 120 + "</p></main>")
                .encode("utf-8").replace(b"Wir freuen", b"Wir \xfffreuen", 4))
        assert len(body) > 4000
        text = scrapers._response_text(_response(body))
        assert text.count("�") == 4 and "fließend" in text

    def test_a_real_latin1_page_with_few_umlauts_still_reads_as_windows_1252(self):
        body = ("<html><body><p>" + "We are a small software company with a friendly team. " * 20
                + "Office in Köln, two days a week from home.</p></body></html>").encode("latin-1")
        assert "Office in Köln, two days a week from home." in scrapers._response_text(_response(body))

    def test_a_windows_1252_page_with_many_umlauts_and_one_utf8_letter_stays_windows_1252(self):
        body = ("<p>Größe, Länge, Höhe und Breite: Prüfung im Labor in Köln.</p>".encode("cp1252")
                + "<p>Grüße</p>".encode("utf-8"))
        text = scrapers._response_text(_response(body))
        assert "Größe, Länge, Höhe und Breite: Prüfung im Labor in Köln." in text

    def test_an_xml_declaration_names_the_charset_of_a_feed(self):
        body = ('<?xml version="1.0" encoding="ISO-8859-2"?><rss><item><title>Praktikum in Łódź</title>'
                "<description>Werkstudent Data Science, Gdańsk oder Łódź</description></item></rss>").encode("iso-8859-2")
        text = scrapers._response_text(_response(body, "application/xml"))
        assert "Praktikum in Łódź" in text and "Gdańsk oder Łódź" in text
        broken = ('<?xml version="1.0" encoding="UTF-8"?><feed><entry>Fließend führend</entry></feed>'
                  .encode("utf-8").replace(b"<entry>", b"<entry>\xc3"))
        assert "Fließend führend" in scrapers._response_text(_response(broken, "text/xml"))

    def test_a_meta_charset_beats_an_xml_declaration(self):
        body = ('<?xml version="1.0" encoding="ISO-8859-1"?><html><head><meta charset="ISO-8859-15"></head>'
                "<body>Zuschuss: 30 € im Monat</body></html>").encode("iso-8859-15")
        assert "Zuschuss: 30 € im Monat" in scrapers._response_text(_response(body))

    def test_a_meta_charset_naming_utf16_is_read_as_utf8(self):
        body = AD.replace("<head>", '<head><meta charset="utf-16">').encode("utf-8")
        body += b" " * (len(body) % 2)                                      # UTF-16 decodes any even length
        assert "Du sprichst fließend Englisch" in scrapers._response_text(_response(body))
        assert "Du sprichst fließend Englisch" in scrapers._utf8_text(_response(body))
        wide = AD.encode("utf-16")                                          # a real UTF-16 page has its mark
        assert "Du sprichst fließend Englisch" in scrapers._response_text(_response(wide))


class TestTheOtherReadersAndTheSwitch:
    def test_xing_eon_and_personio_read_the_same(self):
        # _utf8_text (XING pages, E.ON, the Personio feeds) now also reads a
        # Latin-1 header over UTF-8 bytes right; before, it trusted the header.
        r = _response(AD.encode("utf-8"), "text/html; charset=ISO-8859-1")
        assert "Du sprichst fließend Englisch" in scrapers._utf8_text(r)
        assert "Du sprichst fließend Englisch" in scrapers._utf8_text(_response(AD.encode("utf-8")))

    def test_switched_off_the_page_reader_takes_r_text(self, fetch, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_PAGE_CHARSET", "off")
        r = _response(AD.encode("utf-8"))
        text = fetch(r)
        assert "Du sprichst fließend Englisch" not in text
        assert "KÃ¶ln" in text

    def test_switched_off_utf8_text_reads_as_before(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_PAGE_CHARSET", "off")
        latin_header = _response(AD.encode("utf-8"), "text/html; charset=ISO-8859-1")
        assert scrapers._utf8_text(latin_header) == latin_header.text        # the header trusted
        assert "Du sprichst fließend Englisch" in scrapers._utf8_text(_response(AD.encode("utf-8")))

    def test_no_request_is_added(self, monkeypatch):
        calls = []

        def get(url, **kw):
            calls.append(url)
            return _response(AD.encode("utf-8"))
        monkeypatch.setattr(scrapers, "_guarded_get", get)
        scrapers._fetch_full_description(URL)
        assert calls == [URL]
