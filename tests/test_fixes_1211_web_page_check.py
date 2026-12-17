"""A web-search or Brave row is scored only when its page is the ad (11 December 2026).

In the twelve runs of 10 and 11 December, 7 of the 11 web-search rows judged were scored on a page that is
not the ad: a home page that names none of the three title words, two job lists, two search pages and two
career pages whose header was read in place of the ad. The only test was a length of 500 characters. The
page reader now hands over what the same answer says about itself (scrapers._fetch_full_description with
`facts`: its headings, every JobPosting in it, where the text came from), ad_page.verdict decides whether
the text is the ad, and a row without ad text keeps its summary or snippet and goes to the list to check by
hand with one sentence (_hand_note). JOBHUNTER_WEB_AD_CHECK=off keeps the 500-character rule.

The pages copy the shapes of the pages stored on 10 and 11 December (how many short lines, what stands
where) with invented employers and lines. Every page answers from a script through the guarded call: no
test leaves the machine, and no request reaches the paid API.
"""
import json
import time

import pytest
import requests
from requests.structures import CaseInsensitiveDict

import ad_page
import scrapers
import source_cadence
import web_search
from test_fixes_1204_web_search import FakeClient, _answer, _posting, _utc


# -- pages ----------------------------------------------------------------------------------------
def _response(body: bytes, content_type: str = "text/html", status: int = 200):
    """A response as requests builds it ("text/html" without a charset reads as ISO-8859-1)."""
    r = requests.models.Response()
    r.status_code = status
    r._content = body
    r.headers = CaseInsensitiveDict({"Content-Type": content_type})
    r.encoding = requests.utils.get_encoding_from_headers(r.headers)
    return r


def _lines(*lines) -> str:
    return "".join(f"<div>{line}</div>" for line in lines)


def _html(title: str, body: str, head: str = "") -> str:
    return f"<!DOCTYPE html><html><head><title>{title}</title>{head}</head><body>{body}</body></html>"


def _ld(data) -> str:
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


AD_TASKS = ("<h2>Deine Aufgaben</h2><ul><li>Du baust Datenstrecken in Python und SQL</li>"
            "<li>Du pflegst Dashboards für das Produktteam</li><li>Du prüfst die Qualität eingehender Daten</li></ul>"
            "<h2>Dein Profil</h2><ul><li>Eingeschriebenes Studium der Informatik, Mathematik oder ähnlich</li>"
            "<li>Erste Erfahrung mit Python und SQL</li><li>Sehr gute Englischkenntnisse</li></ul>"
            "<h2>Wir bieten</h2><ul><li>Flexible Arbeitszeiten neben dem Studium</li>"
            "<li>Ein Team, das dich einarbeitet und unterstützt</li></ul>")

# A consulting firm's results list: search box, trends, facets with counts (twice), then one block per
# job, every title with (m/w/d). On 10 December 118 of its 130 lines were short. Its title, a section-like
# intro and the list are all there, and it still is a list.
_FACETS = ["6 Treffer", "Merkliste anzeigen", "Alle Filter entfernen", "Karrierestufe", "Student:innen (6)",
           "Art der Stelle", "Praktikum (5)", "Werkstudententätigkeit (1)", "Ort", "Hamburg (4)", "Leipzig (3)",
           "Köln (4)", "Frankfurt (5)", "Stuttgart (2)", "Fachbereich", "Audit (3)", "Beratung (2)", "Suchen"]
_RESULTS = [("Praktikant / Werkstudent IT-Revision - Datenanalyse (m/w/d)", "Hamburg , Köln + 5 weitere Orte"),
            ("Praktikant Strategie für KI-Projekte (m/w/d)", "Frankfurt , Leipzig , Köln"),
            ("Praktikant Cloud-Architektur (m/w/d)", "Hamburg , Stuttgart"),
            ("Praktikant Kreditrisiko in Banken (m/w/d)", "Frankfurt (Main) , Leipzig"),
            ("Praktikant Klimaberichte (m/w/d)", "Köln , Stuttgart"),
            ("Praktikum Personaldaten (m/w/d)", "Hamburg , Mannheim")]
CONSULTING_LIST = _html(
    "Data Science Werkstudent:in Jobs | Beispiel Beratung",
    "<main>" + _lines("Zusammen weiterkommen", "Suche nach Jobtitel, Ort oder Skills", "Suchen", "Gefragte Themen",
                      "Daten & KI", "Banken und Versicherungen", "ERP-Beratung", "Steuern", "Cloud", "IT-Sicherheit",
                      "Trainee", "Klima und Energie", "Probiere den Job-Abgleich")
    + "<h1>Data Science Werkstudent:in</h1><p>Als Werkstudent:in im Team Data Science wertest du Daten aus, baust "
      "erste Modelle und hilfst dabei, Abläufe in Projekten einfacher zu machen.</p>"
    + _lines(*_FACETS) + _lines(*_FACETS) + _lines("Ergebnisse werden geladen...", "Offene Stellen")
    + "".join(_lines(title, places, "Student:innen", "Beratung", "Daten & KI") for title, places in _RESULTS)
    + "</main>")

# A staffing agency's job list: places, levels and areas to filter by, then one block per job ending in
# "Mehr lesen". On 10 December 82 of its 85 lines were under 40 characters.
_STAFFING = [("Vollzeit", "Essen", "Verkaufsberater (m/w/d)", "Unbefristet"),
             ("Vollzeit", "Bonn", "Mitarbeiter (m/w/d) Kundenbetreuung", "Unbefristet"),
             ("Teilzeit", "Essen", "Werkstudent (m/w/d) Personalwesen mit Fokus KI", "Befristet"),
             ("Teilzeit", "Bonn", "Werkstudent (m/w/d) Personalwesen mit Fokus KI", "Befristet")] + [
             ("Voll- oder Teilzeit", city, "Initiativbewerbung", "Ohne Befristung")
             for city in ("Bremen", "Bonn", "Mainz")]
STAFFING_LIST = _html(
    "Stellenangebote | Muster Personal",
    "<main>" + _lines("Stellenangebote", "Standorte", "Bonn", "Leipzig", "Essen", "Mainz", "Bremen", "Homeoffice",
                      "Karrierestufe", "Quereinstieg", "Mit Erfahrung", "Leitung", "Trainee", "Werkstudent:in",
                      "Ausbildung", "Fachbereich", "Verkauf", "Finanzen und Personal", "Technik und IT",
                      "Kommunikation", "Rezeption", "Filter zurücksetzen")
    + "".join(_lines(form, place, title, place, form, term, "Mehr lesen") for form, place, title, term in _STAFFING)
    + _lines("Keine passende Stelle gefunden?", "Trag dich in unseren Talentpool ein. Wir melden uns bei dir, "
             "sobald eine Stelle frei wird, die zu dir passt.", "Zum Talentpool", "Dein Team Personal",
             "Telefon: 0000 000000")
    + "</main>")


# A large employer's search page: filters with counts, "Showing 1 - 10 of 330 jobs", then ten jobs from
# other countries, each with its place, its area and "Apply Now". On 10 December 55 of its 67 lines were short.
def _search_page(jobs) -> str:
    lines = ["Open Jobs at Example Life Sciences", "Find Your Next Role", "Search By Place", "Near Me", "Go",
             "Narrow Down", "Refine Results", "Area",
             "Communications 3 Engineering, Science & Technology 19 Finance 12 People 5 Marketing & Sales 97",
             "Contract", "Apprenticeship (Fixed Term) 31 Permanent 288 Students/Interns (Fixed Term) 14",
             "Work From Home", "No 301 Yes 29", "Site", "Ghent - Plant 3 Pune - Office 17 Valencia 6",
             "Market", "Austria 2 Chile 4 Denmark 1 India 8 Japan 3", "Reset Filter", "Selected:",
             "Reset All", "Showing 1 - 10 of 330 jobs", "Order By", "Newest", "Title"]
    for title, place, area in jobs:
        lines += [title, f"Job Location {place}", area, "Apply Now"]
    return _html("Open Jobs at Example Life Sciences", "<main>" + _lines(*lines, "Jobs per Page 10 25 50") + "</main>")


_JOBS = [("Seed Quality Technician", "Nantes, Pays de la Loire", "Production"),
         ("Field Sales Associate", "Seville, Andalusia", "Marketing & Sales"),
         ("Regulatory Affairs Specialist", "Zurich, Zurich", "Research & Development"),
         ("Principal Scientist - Plant Health Remote", "Manitoba, Canada", "Research & Development"),
         ("Regional Account Executive", "Omaha, Nebraska", "Marketing & Sales"),
         ("Plant Operations Director", "Dayton, Ohio", "Production"),
         ("Talent Acquisition Associate", "Lima, Peru", "Human Resources"),
         ("Packaging Line Manager", "Fresno, California", "Production"),
         ("Greenhouse Technician", "Murcia, Murcia", "Production"),
         ("Customer Service Assistant", "Riga, Latvia", "Marketing & Sales")]
SEARCH_PAGE_A = _search_page(_JOBS)
SEARCH_PAGE_B = _search_page(_JOBS[3:] + _JOBS[:3])
SEARCH_TITLE_A = "Werkstudent*in im Bereich Datenanalyse & Statistik (alle Geschlechter)"

# An agency's home page: what it does, why it, its figures. It names none of the title words; "Aufgaben"
# stands in a sentence, not over a section.
HOME_SENTENCE = "Nützliche KI-Werkzeuge für klare Aufgaben in Verwaltung, Handel und Handwerk."
HOME_PAGE = _html(
    "Netzwerkstatt Digital - Websites und lernende Werkzeuge",
    "<main><h1>Seit 2004</h1>" + _lines(
        "Websites, Web-Apps und lernende Werkzeuge, die viele Jahre halten.",
        "Wir bringen Planung, Design und Technik zusammen und bauen digitale Lösungen, die Menschen helfen und mit "
        "Firmen mitwachsen.", "Unsere Leistungen", "Termin vereinbaren", "Was wir gut können",
        "Websites und Inhaltspflege", "Schnelle, pflegeleichte Websites auf einer soliden technischen Grundlage.",
        "Automatisierte Prozesse", "Prozesse, die Teams Arbeit abnehmen und Wege kürzer machen.", "Zugänglichkeit",
        "Angebote im Netz, die möglichst alle Menschen gut bedienen können.", "Lernende Werkzeuge",
        HOME_SENTENCE, "Warum Netzwerkstatt?",
        "Wir bauen Lösungen, die den Alltag leichter machen, Halt geben und lange gut funktionieren.",
        "In Zahlen", "Kunden", "154", "Digitale Projekte", "362", "Eigene Produkte", "4") + "</main>")


# A chemical company's career page: the text read is the header of the site (a video's controls, why join,
# its regions), the ad itself is not in it. Its <title> names the job, as such pages do.
def _header_page(job_title: str) -> str:
    hero = _lines(
        "Turn Off Audio Description", "Turn On Audio Description", "Show Transcript",
        "Discover what you can build and find your place with us.", "Why join the Exempla team?",
        "Growing talent. Opening doors. Building tomorrow.",
        "At Exempla, many perspectives spark ideas and drive new products. Everyone should develop, apply their "
        "strengths and succeed in the right role at the right moment.", "Our Regions", "AMERICAS",
        "Exempla across North and South America",
        "Our plants in the Americas make products for nearly every part of daily life.",
        "EMEA", "Exempla in Europe, the Middle East and Africa",
        "We are a specialty chemicals group based in Cologne with plants across the region.",
        "APAC", "Exempla in Asia and the Pacific", "Find Our Sites",
        "Is this the right", "match?", "FIND JOBS", "Become part of our talent network!", "FOLLOW US",
        "BEWARE OF RECRUITMENT FRAUD. We never ask anyone for money or bank details when hiring.")
    return _html(f"{job_title} Job Details | Exempla Chemicals", f'<div class="hero-content">{hero}</div>',
                 head=f'<meta property="og:title" content="{job_title}">')


HEADER_TITLE_A = "Werkstudent (w/m/d) Sales Intelligence"
HEADER_TITLE_B = "Werkstudent (wmd) Data Governance"
HEADER_PAGE_A = _header_page(HEADER_TITLE_A)
HEADER_PAGE_B = _header_page(HEADER_TITLE_B)

# Four real ads.
INTERN_TITLE = "Intern (m/f/d) Artificial Intelligence (AI) for inclusive public services"
INTERN_AD = _html(
    f"{INTERN_TITLE} | Beispiel Netzwerk",
    f"<main><h1>{INTERN_TITLE}</h1><h2>Job Description</h2><h3>Job Posting Organization</h3>"
    "<p>The Beispiel Agentur für Zusammenarbeit (BAZ) has worked in international cooperation for more than forty "
    "years. It works with partner organisations in many countries and offers its staff meaningful tasks.</p>"
    "<h3>Job Overview</h3><p>The internship is part of the BAZ project 'AI Hub for Public Services', which helps "
    "partner countries adopt AI responsibly to make public services more inclusive and efficient.</p>"
    "<h3>Duties and Responsibilities</h3><ul><li>Support the project team in shaping the service portfolio</li>"
    "<li>Help set up the hub's website, newsletter and social media channels</li>"
    "<li>Prepare short videos, flyers and presentations</li><li>Organise virtual meetings with partners</li></ul>"
    "<h3>Qualifications</h3><ul><li>Enrolled in a degree in communication, data science or a related field</li>"
    "<li>Strong organisational skills</li><li>Excellent English is mandatory; German or French is a plus</li></ul>"
    "</main>")
LAB_TITLE = "Praktikum AI Use Case Delivery, AI Lab (m/w/d)"
LAB_AD = _html(
    f"{LAB_TITLE} | Beispiel Portal",
    f"<main><h1>{LAB_TITLE}</h1><h2>Über die Stelle</h2><p>Das AI Lab der Beispiel Versicherung bündelt die "
    "KI-Arbeit der ganzen Gruppe. Unser Team bringt neue KI-Anwendungen vom ersten Prototyp in den laufenden "
    "Betrieb. Im Praktikum (m/w/d) verbindest du die Fachbereiche mit der Technik.</p>"
    "<h2>Was du tust</h2><ul><li>Du stimmst Anwendungsfälle mit den Fachbereichen ab</li>"
    "<li>Du bereitest Vorlagen für Entscheidungen vor</li><li>Du hilfst beim Aufbau unserer Wissensdatenbank</li></ul>"
    "<h2>Was du mitbringst</h2><ul><li>Ein Studium in einem MINT-Fach ab dem dritten Semester, gern mit "
    "Schwerpunkt Informatik</li><li>Sehr gutes Englisch; Deutsch hilft, ist aber kein Muss</li></ul>"
    "<h2>Was wir bieten</h2><ul><li>Gleitzeit</li><li>Ein Team aus vielen Ländern</li></ul></main>")
PROGRAM_TITLE = "Digital Services and Research Internship Programme"
PROGRAM_AD = _html(
    "Careers | Beispiel University Computing Centre",
    "<main>" + _lines(
        "Programme Overview",
        "The Digital Services and Research Internship Programme of the Beispiel University Computing Centre (BUCC) "
        "gives students practical work on the digital services of the University.",
        "Interns join colleagues on projects in networks, applied machine learning, security, data analysis and "
        "software development.",
        "Each assignment is matched to the intern's skills, interests and learning goals.",
        "Time and Place",
        "Interns can work on site or from home, with flexible hours.",
        "An internship runs for two to six months.", "Team",
        "Interns gain hands-on experience in an international team with short decision paths.", "Areas of Work",
        "Networks, service operations and reliability",
        "Machine learning for the security of software systems",
        "Students interested in technology for sustainable development are welcome to apply.")
    + "</main>")
COOLING_TITLE = "Praktikum Machine Learning für die Ausfallvorhersage von Kühlanlagen – Kältetechnik (w/m/div.)"
COOLING_AD = _html(
    f"{COOLING_TITLE} | Beispiel Portal",
    "<main>" + _lines(
        "Wir suchen eine motivierte Praktikantin oder einen motivierten Praktikanten, die oder der unsere Modelle "
        "zur Ausfallvorhersage von Kühlanlagen in der Kältetechnik weiterentwickelt. Sie verfeinern vorhandene "
        "Modelle und prüfen, ob sich die Verfahren auf andere Anlagen übertragen lassen.",
        "Im Praktikum bereiten Sie Messdaten auf, entwickeln neue Merkmale und suchen in Felddaten nach frühen "
        "Hinweisen auf Ausfälle.",
        "Studium: Master in Data Science, Informatik, Künstlicher Intelligenz oder einem verwandten Fach",
        "Kenntnisse und Erfahrung: Erfahrung mit Machine Learning; gute Python-Kenntnisse",
        "Arbeitsort: hybrid, teils im Büro, teils von zu Hause",
        "Sprache: sehr gutes Englisch",
        "Beginn: ab März 2027 für sechs Monate. Ihre Bewerbung mit Lebenslauf senden Sie bitte über das Portal.")
    + "</main>")

LONG_AD = ("<p>Die Beispiel Mobilität GmbH entwickelt Software für Verkehrsbetriebe in ganz Deutschland. Für unser "
           "Datenteam in Bonn suchen wir Verstärkung, die mit uns Fahrgastdaten nutzbar macht.</p>" + AD_TASKS)


class Site:
    """The pages of one test, answered through scrapers._guarded_get. Every request is recorded."""

    def __init__(self, pages: dict):
        self.pages = dict(pages)
        self.asked = []

    def get(self, url, **kw):
        self.asked.append(url)
        body = self.pages.get(url)
        if body is None:
            return _response(b"", status=404)
        if isinstance(body, dict):
            return _response(json.dumps(body).encode("utf-8"), "application/json")
        return _response(body.encode("utf-8"))


URL_CONSULTING = "https://jobs.beispiel-beratung.de/data-science-werkstudent-jobs-_pr42"
URL_STAFFING = "https://www.muster-personal.de/stellenangebote/werkstudent-ai-engineering-koeln"
URL_SEARCH_A = "https://talent.example-life.com/careers/job/5629-werkstudent-in-im-bereich-datenanalyse-statistik"
URL_SEARCH_B = "http://talent.example-life.com/careers?location=Germany&pid=5629&job+type=student"
URL_HOME = "https://www.netzwerkstatt-digital.de/jobs/werkstudent-data-sciencestatistik-wmd/"
URL_HEADER_A = "https://career.exempla-chemie.com/job/Koeln-Werkstudent-wmd-Sales-Intelligence/1000000401/"
URL_HEADER_B = "https://career.exempla-chemie.com/job/Koeln-Werkstudent-wmd-Data-Governance/1000000802/"
URL_INTERN = "https://jobs.beispiel-netzwerk.org/jobs/900117"
URL_LAB = "https://jobs.beispiel-portal.me/jobs/praktikum-ai-use-case-delivery-ai-lab-m-w-d-ab12cd34"
URL_PROGRAM = "https://it.beispiel-uni.org/careers/digital-services-and-research-internship-programme"
URL_COOLING = "https://jobs.beispiel-portal.me/jobs/praktikum-machine-learning-kaltetechnik-ef56gh78"

PAGES = {URL_CONSULTING: CONSULTING_LIST, URL_STAFFING: STAFFING_LIST, URL_SEARCH_A: SEARCH_PAGE_A,
         URL_SEARCH_B: SEARCH_PAGE_B, URL_HOME: HOME_PAGE, URL_HEADER_A: HEADER_PAGE_A, URL_HEADER_B: HEADER_PAGE_B,
         URL_INTERN: INTERN_AD, URL_LAB: LAB_AD, URL_PROGRAM: PROGRAM_AD, URL_COOLING: COOLING_AD}


@pytest.fixture
def site(monkeypatch):
    """The pages above, read through the real page reader; both switches on."""
    for name in ("JOBHUNTER_WEB_AD_CHECK", "JOBHUNTER_PAGE_CHARSET"):
        monkeypatch.delenv(name, raising=False)
    s = Site(PAGES)
    monkeypatch.setattr(scrapers, "_guarded_get", s.get)
    return s


def _judge(url: str, title: str):
    facts = {}
    page = scrapers._fetch_full_description(url, facts=facts)
    return ad_page.verdict(title, page, facts, web_search.MIN_PAGE_CHARS), facts, page


# -- 1. The title ---------------------------------------------------------------------------------
class TestTheTitle:
    def test_title_words_in_any_order_with_gender_marks(self):
        assert ad_page.title_matches("Werkstudent (m/w/d) Data Engineering", "Data Engineering Werkstudent:in")
        assert ad_page.title_matches("Data Engineering - Werkstudent*in", "Werkstudent Engineering Data (w/m/d)")
        assert not ad_page.title_matches("Werkstudent Data Engineering", "Werkstudent Data Governance")

    def test_werkstudent_ki_matches_working_student_ai(self):
        assert ad_page.title_matches("Werkstudent KI", "Working Student AI")
        assert ad_page.title_matches("Working Student AI (m/f/d)", "Werkstudent KI (m/w/d)")
        assert ad_page.title_matches("Werkstudent Künstliche Intelligenz", "Working Student Artificial Intelligence")
        assert ad_page.title_matches("Werkstudent Maschinelles Lernen", "Working Student ML")
        assert ad_page.title_matches("Werkstudent Daten und Analyse", "Working Student Data Analytics")

    def test_every_form_of_the_gender_mark_is_dropped(self):
        expected = (["data", "governance"], {"student job"})
        for title in ("Werkstudent (m/w/div) Data Governance", "Werkstudent (wmd) Data Governance",
                      "Werkstudent (w/m/div.) Data Governance", "WerkstudentInnen Data Governance",
                      "Werkstudent*innen Data Governance", "Werkstudent:in Data Governance (alle Geschlechter)",
                      "Werkstudent/-in Data Governance", "Werkstudent(in) Data Governance (all genders)",
                      "Werkstudent Data Governance m/w/d", "Werkstudent_in Data Governance (gn)",
                      "Werkstudent [m/w/d] Data Governance"):
            assert ad_page.title_tokens(title) == expected, title

    def test_umlauts_meet_both_ways(self):
        assert ad_page.title_matches("Werkstudent Künstliche Intelligenz", "Werkstudent Kuenstliche Intelligenz")
        assert ad_page.title_matches("Praktikum Zuverlaessigkeit Waermepumpen", "Praktikum Zuverlässigkeit Wärmepumpen")

    def test_a_vacancy_code_in_brackets_is_ignored(self):
        assert ad_page.title_tokens("Data Analyst (Req 1234)")[0] == ["data", "analyst"]
        assert ad_page.title_tokens("Mitigation Data Intern (26/Intern")[0] == ["mitigation", "data"]
        assert ad_page.title_tokens("Werkstudent Data Science (DE/EN)")[0] == ["data", "science"]
        assert ad_page.title_matches("Data Analyst (Req 1234)", "Data Analyst (m/w/d)")
        assert ad_page.title_tokens("Werkstudent (Data/AI)")[0] == ["data", "ai"]     # words, not a code

    def test_titles_of_different_role_kinds_never_match(self):
        assert not ad_page.title_matches("Werkstudent Data Science", "Praktikum Data Science (m/w/d)")
        assert not ad_page.title_matches("Junior Data Analyst", "Werkstudent Data Analyst")
        assert ad_page.title_matches("Praktikum Data Science", "Data Science Intern (m/f/d)")
        assert ad_page.title_matches("Data Analyst", "Werkstudent Data Analyst")       # one side names no kind

    def test_one_or_two_words_all_more_words_two_thirds(self):
        assert not ad_page.title_matches("Werkstudent Data Science", "Werkstudent Data")
        assert ad_page.title_matches("Data Science Machine Learning Python", "Data Science und Python")
        assert not ad_page.title_matches("Data Science Machine Learning Python", "Data Science")

    def test_a_shared_prefix_of_five_letters_or_a_plural(self):
        assert ad_page.title_matches("Data Analyst", "Data Analytics")
        assert ad_page.title_matches("Data Scientist", "Data Science")
        assert ad_page.title_matches("Use Case Delivery", "Use Cases und Delivery")
        assert not ad_page.title_matches("Internal Audit", "Interface Audit")

    def test_running_text_is_not_asked_for_a_kind(self):
        text = "Als Praktikant unterstützt du unser Team bei Data Science Projekten."
        assert ad_page.title_matches("Werkstudent Data Science", text, text=True)

    # Edge cases found on 11 December.
    def test_a_title_of_role_words_only_needs_its_role_named(self):
        assert ad_page.title_matches("Werkstudent (m/w/d)", "Werkstudent Einkauf (m/w/d)")
        assert not ad_page.title_matches("Werkstudent (m/w/d)", "Karriere bei uns")
        assert not ad_page.title_matches("Werkstudent (m/w/d)", "Offene Stellen")
        assert not ad_page.title_matches("Praktikum", "Jobs & Karriere")
        assert not ad_page.title_matches("Intern", "Internal Audit Manager")
        assert not ad_page.title_matches("", "Irgendeine Überschrift")
        assert not ad_page.title_matches("Werkstudent (m/w/d)", "Startseite Kontakt Impressum", text=True)
        assert ad_page.title_matches("Werkstudent (m/w/d)", "Als Werkstudent unterstützt du das Team.", text=True)

    def test_a_senior_title_meets_only_a_senior_title(self):
        assert not ad_page.title_matches("Junior Data Analyst", "Senior Data Analyst")
        assert not ad_page.title_matches("Data Analyst", "Senior Data Analyst (m/w/d)")
        assert not ad_page.title_matches("Werkstudent Data Engineering", "Lead Data Engineer (m/w/d)")
        assert not ad_page.title_matches("Senior Data Engineer", "Werkstudent Data Engineering")
        assert ad_page.title_matches("Senior Data Engineer (m/w/d)", "Data Engineer - Senior")
        assert ad_page.title_matches("Junior Data Analyst", "Data Analyst (Junior)")
        assert ad_page.title_matches("Data Analyst", "Du arbeitest mit Senior Data Analysts zusammen.", text=True)

    # Found on 17 December: a senior word anywhere in a heading, also in the employer's name, stopped the
    # heading from naming its own job.
    @pytest.mark.parametrize("title,heading", [
        ("Junior/Senior Data Analyst (m/w/d)", "Data Analyst (m/w/d)"),
        ("Werkstudent Data Analytics (m/w/d)", "Werkstudent Data Analytics (m/w/d) | Lead Group GmbH"),
        ("Werkstudent Data Analytics (m/w/d)", "Werkstudent Data Analytics (m/w/d) - Head Office Bonn"),
        ("Working Student Data", "Working Student Data at Principal Financial"),
        ("Werkstudent IT", "Werkstudent IT (m/w/d) | Sr. Müller GmbH"),
        ("Junior Data Analyst", "(Junior) Data Analyst / Senior Data Analyst (m/w/d)"),
        ("Data Analyst (m/w/d)", "Lead Group GmbH – Data Analyst (m/w/d)"),              # the employer first
        ("Data Analyst", "Data Analyst (m | w | d) bei Head Office AG"),
        ("Data Analyst", "Data Analyst @ Senior Living"),
        ("Werkstudent (m/w/d)", "Werkstudent (m/w/d) | Lead Group GmbH"),                # role words only
        ("Data Analyst", "Junior/Senior Data Analyst (m/w/d)"),
        ("Junior/Senior Data Analyst", "Junior Data Analyst (m/w/d)"),
        ("Werkstudent Data Management", "Werkstudent Lead Data Management (m/w/d)")])
    def test_a_senior_word_counts_only_in_the_title_and_alone(self, title, heading):
        assert ad_page.title_matches(title, heading)

    @pytest.mark.parametrize("title,heading", [
        ("Data Analyst", "Senior Data Analyst (m/w/d) | Muster GmbH"),
        ("Data Analyst", "Muster GmbH | Senior Data Analyst (m/w/d)"),
        ("Werkstudent Data Engineering", "Lead Data Engineer (m/w/d) at Muster"),
        ("Consultant Data & AI", "Senior Consultant - Data & AI (m/w/d)"),
        ("Data Engineer", "Data Engineer - Senior (m/w/d)"),
        ("Senior Data Engineer", "Data Engineer | Lead Group GmbH")])                    # the employer is no senior job
    def test_a_senior_heading_with_a_site_behind_it_still_names_another_job(self, title, heading):
        assert not ad_page.title_matches(title, heading)

    def test_an_employers_name_with_a_senior_word_keeps_the_ad_an_ad(self, monkeypatch):
        title = f"{SIMILAR_TITLE} | Lead Group GmbH"
        page = _html(title, f"<main>{_SIMILAR_BODY}</main>")
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: page}).get)
        (text, why), facts, raw = _judge(URL_LAB, SIMILAR_TITLE)
        assert facts["heads"][0] == title and "Werkstudent Visual Design (m/w/d)" in raw
        assert why == "" and text == raw

    def test_abbreviations_compounds_and_their_translations(self):
        assert ad_page.title_matches("Werkstudent BI", "Werkstudent Business Intelligence (m/w/d)")
        assert ad_page.title_matches("Working Student Business Intelligence", "Werkstudent BI")
        assert ad_page.title_matches("Working Student QA", "Werkstudent Qualitätssicherung")
        assert ad_page.title_matches("Werkstudent Quality Assurance", "Working Student QA")
        assert ad_page.title_matches("Praktikant*in KI-Entwicklung", "Intern AI Development")
        assert ad_page.title_matches("Werkstudent Datenanalyse", "Working Student Data Analysis")
        assert ad_page.title_matches("Werkstudent Datenanalyse", "Working Student Data Analytics (f/m/d)")
        assert ad_page.title_matches("Werkstudent Softwareentwicklung", "Working Student Software Development")
        assert ad_page.title_matches("Working Student Software Engineering", "Werkstudent:in Softwareentwicklung")
        assert not ad_page.title_matches("Werkstudent Datenanalyse", "Werkstudent Datenschutz")
        assert not ad_page.title_matches("Werkstudent Softwareentwicklung", "Werkstudent Hardware Development")


class TestListsAndAds:
    def test_a_real_ad_in_gender_fair_language_is_no_list(self):
        text = "\n".join(["Du arbeitest mit Kolleg:innen aus vielen Ländern", "Feedback von erfahrenen Expert:innen",
                          "Austausch mit unseren Kund:innen", "Mitarbeiterrabatte und Jobticket",
                          "Unsere Entwicklerteams arbeiten agil", "Deine Aufgaben"])
        assert not ad_page.reads_as_list(text, "Werkstudent Data Science (m/w/d)")

    def test_the_stricter_titles_count_more_list_lines(self):
        # A title of role words only met every line before 11 December, and a plain title met senior ones.
        others = "\n".join(["Sachbearbeiter Einkauf (m/w/d)", "Lagerist (m/w/d)", "Fahrer im Nahverkehr (m/w/d)"])
        assert ad_page.reads_as_list(others, "Werkstudent (m/w/d)")
        seniors = "\n".join(["Senior Data Analyst (m/w/d)", "Lead Data Analyst (m/w/d)", "Head of Data Analytics (m/w/d)"])
        assert ad_page.reads_as_list(seniors, "Data Analyst")

    def test_a_section_word_inside_a_sentence_is_no_section(self):
        assert not ad_page.reads_as_ad(HOME_SENTENCE)
        assert ad_page.reads_as_ad("Einleitung\nDeine Aufgaben\nDu baust Modelle.")
        assert ad_page.reads_as_ad("Duties and Responsibilities\nSupport the team.")
        assert ad_page.reads_as_ad("Aufgaben: Du baust Modelle.")
        assert ad_page.reads_as_ad("Wir suchen dich. Erste Erfahrung mit Python.")              # two ad phrases


# Real ads that carry a list of titles (found on 11 December: 4 of 1,191 real ads saved from 30 November to
# 11 December were read as a list of jobs). The pages copy their shapes with invented employers and lines.
SIMILAR_TITLE = "Werkstudent IT-Beratung Logistik (m/w/d)"
_SIMILAR_BODY = (
    "<p>Das Beispiel Systemhaus betreut die IT von Kliniken und Verwaltungen in ganz Deutschland. Für unser Team "
    "in Bonn suchen wir Unterstützung bei der Beratung rund um Lager- und Transportsysteme.</p>"
    "<h2>Deine Aufgaben</h2><ul><li>Du bereitest Workshops mit unseren Kundinnen und Kunden vor</li>"
    "<li>Du pflegst Anforderungslisten und Auswertungen in Excel und SQL</li></ul>"
    "<h2>Dein Profil</h2><ul><li>Eingeschriebenes Studium der Wirtschaftsinformatik oder ähnlich</li>"
    "<li>Gute Englischkenntnisse, Deutsch auf B1 genügt</li></ul>"
    "<h2>Wir bieten</h2><ul><li>Bis zu 20 Stunden pro Woche, frei planbar</li><li>Mobiles Arbeiten</li></ul>"
    "<h3>Ähnliche Stellen</h3>"
    + "".join(f"<div><a href='/stellen/{n}'>Werkstudent {area} (m/w/d)</a></div><div>Bonn</div>"
              for n, area in enumerate(("Wissensdatenbank", "Social Media", "Eventplanung", "Einkauf",
                                         "Projektportfolio", "Kundenservice", "Visual Design"))))
SIMILAR_AD = _html(f"{SIMILAR_TITLE} | Beispiel Systemhaus", f"<main><h1>{SIMILAR_TITLE}</h1>{_SIMILAR_BODY}</main>")
TRADES_TITLE = "Praktikum Technik und Verwaltung (m/w/d)"
TRADES_AD = _html(
    f"{TRADES_TITLE} | Beispiel Anlagenbau",
    f"<main><h1>{TRADES_TITLE}</h1><p>Kennziffer: PR-2027</p><h3>Ein Praktikum ist in diesen Berufen möglich:</h3><ul>"
    + "".join(f"<li>{trade} (m/w/d)</li>" for trade in (
        "Fachinformatiker für Systemintegration", "Elektroniker für Geräte", "Mechatroniker",
        "Technischer Systemplaner", "Industriekaufmann", "Fachkraft für Lagerlogistik"))
    + "</ul><p>Wir bieten auch Vorpraktika für ein Studium der Elektrotechnik oder der Informatik an.</p>"
    "<h2>Ihre Qualifikationen</h2><p>Sie sind neugierig auf Technik, arbeiten gern im Team und haben Freude daran, "
    "Neues auszuprobieren. Ein Praktikum dauert bei uns zwei bis sechs Wochen.</p>"
    "<h2>Wir bieten</h2><ul><li>Betreuung durch erfahrene Kolleginnen und Kollegen</li>"
    "<li>Einblicke in alle Abteilungen eines mittelständischen Betriebs</li></ul></main>")


class TestAnAdThatCarriesAListOfTitles:
    def test_an_ad_with_a_block_of_similar_jobs_is_scored(self, monkeypatch):
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: SIMILAR_AD}).get)
        (text, why), facts, page = _judge(URL_LAB, SIMILAR_TITLE)
        assert "Werkstudent Visual Design (m/w/d)" in page                  # the block is in the text read
        assert why == "" and text == page

    def test_without_a_heading_that_names_the_job_the_block_still_reads_as_a_list(self, monkeypatch):
        page = _html("Stellen | Beispiel Systemhaus", "<main><h1>Karriere</h1><p>Werkstudent IT-Beratung Logistik "
                                                      "gesucht.</p>" + _SIMILAR_BODY + "</main>")
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: page}).get)
        (text, why), facts, raw = _judge(URL_LAB, SIMILAR_TITLE)
        assert ad_page.title_matches(SIMILAR_TITLE, raw[:ad_page.HEAD_CHARS], text=True)
        assert (text, why) == ("", ad_page.WHY_LIST)

    def test_an_internship_that_lists_the_trades_it_can_be_done_in_is_scored(self, monkeypatch):
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: TRADES_AD}).get)
        (text, why), facts, page = _judge(URL_LAB, TRADES_TITLE)
        assert "Mechatroniker (m/w/d)" in page
        assert why == "" and text == page

    def test_sentences_with_a_role_ending_are_no_title_lines(self):
        text = "\n".join([
            "Praktikant:in Personalanalytik (m/w/d)",
            "Als Praktikant:in bist du ab April für sechs Monate Teil unseres Teams.",
            "Du bist eingeschriebene:r Student:in der Informatik, Psychologie oder Wirtschaft.",
            "Unsere Praktikant:innen und Werkstudent:innen übernehmen wir gern nach dem Studium.",
            "Austausch im Netzwerk für Student:innen mit Vorträgen und Treffen in der ganzen Republik",
            "Du wertest Umfragen mit Python aus und bereitest die Ergebnisse für das Team auf.",
            "Wir freuen uns auf deine Bewerbung."])
        assert not ad_page.reads_as_list(text, "Praktikant:in Personalanalytik (m/w/d)")
        assert ad_page.verdict("Praktikant:in Personalanalytik (m/w/d)", text * 2, {})[1] == ""

    def test_a_role_ending_title_line_still_counts(self):
        assert ad_page.reads_as_list("Werkstudent:in Marketing\nPraktikant:in Vertrieb\nStudent:in Controlling",
                                     "Werkstudent:in Datenanalyse")

    def test_an_account_menu_or_benefits_alone_are_not_the_ads_own_sections(self, monkeypatch):
        assert ad_page.own_sections("Deine Aufgaben\nDu baust Modelle.\nDein Profil\nPython.")
        assert ad_page.own_sections("Ihre Qualifikationen\nNeugier.\nWir bieten\nBetreuung.")
        assert not ad_page.own_sections("Mein Profil\nMeine Bewerbungen\nBenefits\nFilter")
        assert not ad_page.own_sections("Company profile\nView profile\nBenefits\nOpen roles")
        assert not ad_page.own_sections("Was wir bieten\nObstkorb und Jobticket\nBenefits")
        board = _html("Werkstudent Datenanalyse Jobs | Beispiel Jobbörse", "<main><h1>Werkstudent Datenanalyse</h1>"
                      + "<p>Finde Jobs für Studierende in deiner Nähe. Wir zeigen dir jeden Tag neue Angebote aus der "
                        "Region, sortiert nach Datum, und schicken dir auf Wunsch eine Nachricht.</p><p>Alle "
                        "Angebote kommen direkt von den Arbeitgebern. Du bewirbst dich mit einem Klick und siehst "
                        "jederzeit, wie weit deine Bewerbungen sind.</p>"
                      + _lines("Mein Profil", "Meine Bewerbungen", "Benefits", "Filter", "Köln", "Bonn")
                      + "".join(_lines(f"Werkstudent {area} (m/w/d)", "Köln", "Teilzeit")
                                for area in ("Marketing", "Vertrieb", "Einkauf", "Personal", "Logistik", "Recht"))
                      + "</main>")
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: board}).get)
        (text, why), facts, page = _judge(URL_LAB, "Werkstudent Datenanalyse (m/w/d)")
        assert (text, why) == ("", ad_page.WHY_LIST)


# Lists of jobs whose snippets carry the headings of an ad ("Aufgaben", "Profil"): between 11 and 17 December
# the rule for an ad with a block of similar jobs took them for the ad. Two such pages are saved, a board for
# student jobs in one town and an English-language board; these copy their shapes with invented lines.
TOWN_TITLE = "Studentenjobs & Minijobs in Beispielstadt | Dein Studentenjob - 2027"
_KINDS_OF_JOB = ["Jobs", "Minijobs", "Nebenjobs", "Aushilfsjobs", "Teilzeitjobs", "Homeoffice-Jobs", "Studentenjobs"]
TOWN_LIST = _html(TOWN_TITLE, "<main>" + _lines(
    "nebenbei-beispiel.de", "Die Börse für kleine Jobs", *_KINDS_OF_JOB, "Für Firmen", "Anzeige aufgeben", "Preise",
    "Anmelden", "Hilfe", "Kontakt", "Impressum", "Studentenjobs in Beispielstadt: der passende Job um die Ecke",
    "12 Studentenjobs gefunden", "Suchwort", *[f"{kind} in Beispielstadt" for kind in _KINDS_OF_JOB[1:6]], "Ort",
    "Studentenjobs rund um Beispielstadt:", *[f"Studentenjobs in {town} ({n})" for town, n in (
        ("Musterhausen", 41), ("Neudorf (See)", 18), ("Altstadt", 63), ("Bergheim (Wald)", 27))],
    "Umkreis 5 km 10 km 25 km", "Suchen", "Job 1 - 12 von 12", "Campuskraft Studentenjob",
    "Studentenjob in Beispielstadt: Aushilfe an der Kasse (m/w/d) im Baumarkt (Job Id #40117)",
    "Studentenjob in Beispielstadt - Du suchst neben den Vorlesungen eine", "Arbeit, die in deinen Stundenplan passt?",
    "Dann komm an unsere Kasse. Wir zeigen dir alles,", "was du brauchst, auch ohne Vorwissen.",
    "Du arbeitest 12 bis 18 Stunden in der Woche.", "DAS BIETEN WIR DIR:", "* 15,40 Euro in der Stunde, Zuschläge am Abend",
    "* Anmeldung in wenigen Minuten am Handy, ...", "Studentenjobs in Beispielstadt", "07.12.2026",
    "Muster Zeitarbeit Studentenjob", "Studentenjob in Beispielstadt: Lohnbuchhalter (m/w/d) (Job Id #7-22-90455)",
    "Studentenjob in Beispielstadt - Lohnbuchhalter", "(m/w/d)", "Direkt bei unserem Kunden, Beginn: sofort", "Aufgaben",
    "* Vorbereitung der monatlichen Löhne", "* Pflege der Personalakten im System", "* Fragen der Belegschaft beantworten",
    "Profil", "* Kaufmännische Lehre oder Studium mit", "Schwerpunkt Personal", "* Sorgfalt im Umgang mit Zahlen") + "</main>")
BOARD_TITLE = "working student Germany English-speaking jobs in Cologne"
BOARD_LIST = _html(BOARD_TITLE, "<main>" + _lines(
    "search", "180 working student Germany English-speaking jobs in Cologne", "More languages [+] order: best match · latest",
    "Insurance Advisor (English) in Cologne", "Maxi Beispiel", "Köln", "December 7", "part-time", "no experience",
    "you hold a student visa or a work permit. ... steady support while you learn the trade from day one",
    "## What you bring", "* Interest in insurance and in talking to people ... open mind", "* 15 hours a week or more",
    "## What you will do", "* Talk to clients who are new in Germany about the cover they need", "More jobs at Maxi Beispiel",
    "Insurance Advisor Köln", "report a problem",
    *[line for title, firm, place in (
        ("Junior Cloud Consultant (m/f/d)", "Beispiel Cloud GmbH", "Köln"),
        ("Customer Support Manager (m/f/d)", "MUSTER AI LIMITED", "Köln, Bonn, Berlin"),
        ("Internship in Corporate Banking: Trade Finance (f/m/x)", "Beispielbank AG", "Köln"),
        ("Treasury Analyst - Cash and Funding (f/m/x)", "Muster Direktbank", "Köln"))
      for line in (title, firm, place, "December 4", "student",
                   "A friendly team with short paths, flexible hours and room for your own ideas ...", "report a problem")])
    + "</main>")

# Pages built on 11 December that are no ad and passed as one; every one has the lines of a section.
_FILL = ("Die Beispiel Gruppe arbeitet an vielen Orten in Deutschland und freut sich über neue Gesichter in allen "
         "Abteilungen, vom Lager bis zur Entwicklung.\n") * 4
_AREAS = ("Controlling", "Marketing", "Vertrieb", "Einkauf", "Logistik", "Personal", "Recht")
_CARDS = "\n".join(f"Werkstudent {area} (m/w/d)\nBeispiel {n} GmbH\nBonn\nAufgaben\nDu hilfst dem Team {area} bei der Arbeit ...\n"
                   "Profil\nEin passendes Studium ...\nmehr" for n, area in enumerate(_AREAS))
_OTHER_JOBS = ("Werkstudent (m/w/d) Einkauf\nPraktikant (m/w/d) Vertrieb\nTrainee (m/w/d) Finanzen\n"
               "Referent (m/w/d) Steuern\n")
GOVERNANCE = "Werkstudent (m/w/d) Data Governance"
LISTS_WITH_SECTIONS = [
    pytest.param("Werkstudent Jobs in Bonn", "Werkstudent Jobs in Bonn - 57 Treffer | Beispielbörse",
                 f"57 Treffer\n{_CARDS}\n{_FILL}", id="reported by the list's name"),
    pytest.param("Werkstudent Controlling (m/w/d)", "Werkstudent Controlling (m/w/d) und weitere Jobs in Bonn",
                 f"{_CARDS}\n{_FILL}", id="reported by its first job"),
    pytest.param("Werkstudent Controlling (m/w/d)", "Werkstudent Controlling (m/w/d)",
                 f"{_CARDS}\n{_FILL}", id="first job, and a heading that names only that job"),
    pytest.param("Data Analyst", "Data Analyst Jobs | Beispielportal",
                 "Was macht ein Data Analyst?\nAufgaben\nEin Data Analyst wertet Zahlen aus.\nAnforderungen\n"
                 f"Studium, SQL, Python.\n{_FILL}Aktuelle Anzeigen\n{_OTHER_JOBS}{_FILL}", id="a category page"),
    pytest.param("Werkstudent Marketing", "Werkstudent Marketing: Aufgaben, Gehalt, Jobs",
                 "Aufgaben\nEin Werkstudent im Marketing plant Beiträge und wertet sie aus.\nVoraussetzungen\n"
                 f"Ein Studium.\nBenefits\nNähe zur Praxis.\n{_FILL}{_OTHER_JOBS}{_FILL}", id="a guide to a job"),
    pytest.param(GOVERNANCE, f"{GOVERNANCE} | Karriere bei Beispiel",
                 f"Karriere\nBenefits\nProfil anlegen\nJobsuche\nStudierende\n{_FILL}Ähnliche Stellen\n{_OTHER_JOBS}{_FILL}",
                 id="a site's header: profil anlegen"),
    pytest.param(GOVERNANCE, GOVERNANCE, f"Start\nBenefits\nStandorte\nUnser Profil\n{_FILL}{_OTHER_JOBS}{_FILL}",
                 id="a site's header: unser profil"),
    pytest.param(GOVERNANCE, GOVERNANCE, f"Start\nBenefits\nKontakt\nAufgaben und Projekte\n{_FILL}{_OTHER_JOBS}{_FILL}",
                 id="a site's header: aufgaben und projekte"),
    pytest.param(GOVERNANCE, GOVERNANCE, f"Jobs\nUnsere Benefits\nIhr Profil bearbeiten\n{_FILL}{_OTHER_JOBS}{_FILL}",
                 id="a site's header: ihr profil bearbeiten"),
    pytest.param(GOVERNANCE, GOVERNANCE, f"Start\nBenefits\nProfil\nAnmelden\nMerkliste\n{_FILL}{_OTHER_JOBS}{_FILL}",
                 id="a site's header: an account link with the bare word"),
    pytest.param("Werkstudent KI (m/w/d)", "Werkstudent KI (m/w/d)",
                 "Jobs\nWerkstudent Einkauf (m/w/d)\nPraktikant Vertrieb (m/w/d)\nTrainee Finanzen (m/w/d)\n"
                 "Referent Steuern (m/w/d)\nWerkstudent Einkauf (m/w/d)\nBeispiel GmbH\nBonn\nDeine Aufgaben\n"
                 f"Du pflegst die Bestellungen unserer Werke.\nDein Profil\nEin Studium der BWL.\n{_FILL}",
                 id="the sections of another job"),
    pytest.param("Working Student Data (m/f/d)", "Working Student Data (m/f/d)", "\n".join(
        f"{job}\nExample {n} Ltd\nBerlin\n{tasks}\nSupport the team in its daily work ...\n"
        f"{profile}\nA degree in progress that fits ..." for n, (job, tasks, profile) in enumerate((
            ("Finance Intern", "Your tasks", "Your profile"), ("Marketing Assistant", "Responsibilities", "Requirements"),
            ("Sales Manager", "What you will do", "What you bring"), ("Legal Intern", "Tasks", "Qualifications"),
            ("Purchasing Specialist", "Your role", "Who you are"), ("Logistics Coordinator", "Key tasks", "About you"),
            ("Controlling Trainee", "Duties", "Profile")))), id="titles without a gender mark"),
    pytest.param("Werkstudent:in Datenanalyse", "Werkstudent:in Datenanalyse",
                 "Werkstudent:in Einkauf in Bonn.\nPraktikant:in Vertrieb in Köln.\nAbsolvent:in Finanzen in Bonn.\n"
                 f"{_FILL}Bewerbung und Studium\n", id="titles that end in a full stop"),
]

# Real ads beside them, each with a block of other titles: they stay ads.
_SIMILAR_BLOCK = "Ähnliche Stellen\n" + _OTHER_JOBS
_BODY = ("Deine Aufgaben\nDu baust Auswertungen für unsere Werke in Bonn und Köln.\nDein Profil\n"
         f"Ein laufendes Studium der Informatik.\nWir bieten\nFreie Tage vor jeder Prüfung.\n{_FILL}")
ADS_WITH_A_LIST = [
    pytest.param(GOVERNANCE, f"{GOVERNANCE} | Jobs bei Beispiel", _BODY, id="jobs stands in the site's name"),
    pytest.param(GOVERNANCE, f"Jobs - {GOVERNANCE} - Beispiel AG", _BODY, id="jobs stands before the title"),
    pytest.param("Studentische Hilfskraft Data Science (2 Stellen)", "Studentische Hilfskraft Data Science - 2 Stellen",
                 _BODY, id="an ad for two people"),
    pytest.param(GOVERNANCE, GOVERNANCE, f"Werkstudent Data Governance\n(m/w/d)\nBonn\n{_BODY}", id="the mark on a line of its own"),
    pytest.param("Werkstudent (m/w/d) Data Governance und Metadaten im Bereich Digitale Verwaltung",
                 "Werkstudent (m/w/d) Data Governance und Metadaten im Bereich Digitale Verwaltung",
                 f"Werkstudent Data Governance (m/w/d)\nBeispiel AG\nBonn\n{_BODY}", id="the short form of the title in the text"),
    pytest.param(GOVERNANCE, GOVERNANCE, "Zu deinen Aufgaben zählen\nAuswertungen für unsere Werke in Bonn und Köln\n"
                 f"Anforderungen und Qualifikationen\nEin laufendes Studium der Informatik\n{_FILL}", id="longer headings"),
    pytest.param("Working Student Data (m/f/d)", "Working Student Data (m/f/d)",
                 "Key tasks and responsibilities\nBuild reports for our plants in Bonn and Cologne\nSkills and qualifications\n"
                 f"An ongoing degree in computer science\nBenefits\nTime off before every exam\n{_FILL}", id="english headings"),
    pytest.param("Praktikum Technik (m/w/d)", "Praktikum Technik (m/w/d)",
                 "Möglich in diesen Berufen:\nMechatroniker (m/w/d)\nElektroniker für Geräte (m/w/d)\nIndustriekaufmann (m/w/d)\n"
                 "Technischer Systemplaner (m/w/d)\nDein Profil\nDu bist neugierig auf Technik und arbeitest gern mit den Händen.\n"
                 f"Wir bieten\nEinblicke in alle Werkstätten\n{_FILL}", id="the trades right above the profile"),
]


class TestAListWithSectionsInItsSnippets:
    @pytest.mark.parametrize("page,title", [(TOWN_LIST, TOWN_TITLE), (BOARD_LIST, BOARD_TITLE)], ids=["town", "board"])
    def test_the_two_saved_list_pages_go_by_hand_again(self, monkeypatch, page, title):
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: page}).get)
        (text, why), facts, raw = _judge(URL_LAB, title)
        assert ad_page.title_matches(title, facts["heads"][0]) and ad_page.reads_as_ad(raw)
        assert (text, why) == ("", ad_page.WHY_LIST)

    @pytest.mark.parametrize("title,heading,text", LISTS_WITH_SECTIONS)
    def test_a_list_or_header_with_the_words_of_a_section_is_no_ad(self, title, heading, text):
        facts = {"kind": "page", "heads": [heading], "postings": []}
        assert ad_page.title_matches(title, heading)                     # the page is headed by the job
        assert ad_page.verdict(title, text, facts) == ("", ad_page.WHY_LIST)

    @pytest.mark.parametrize("title,heading,text", ADS_WITH_A_LIST)
    def test_a_real_ad_with_a_block_of_other_jobs_stays_the_ad(self, title, heading, text):
        facts = {"kind": "page", "heads": [heading], "postings": []}
        text += _SIMILAR_BLOCK
        assert ad_page.reads_as_list(text, title)                        # the block alone reads as a list
        assert ad_page.verdict(title, text, facts) == (text, "")

    def test_the_pages_title_decides_before_its_h1(self):
        text = _BODY + _SIMILAR_BLOCK
        def why(*heads):
            return ad_page.verdict(GOVERNANCE, text, {"kind": "page", "heads": list(heads), "postings": []})[1]
        assert why("Karriere | Beispiel", GOVERNANCE) == ""              # a <title> that says nothing of the job
        assert why(f"Data Governance Jobs für Werkstudenten | Beispiel", GOVERNANCE) == ad_page.WHY_LIST
        assert why(GOVERNANCE, "Weitere Data Governance Jobs") == ""     # an h2 over the block of similar jobs

    def test_job_postings_of_this_job_only_name_the_page_too(self):
        text = _BODY + _SIMILAR_BLOCK
        own, other = {"title": GOVERNANCE, "text": "Kurz."}, {"title": "Werkstudent (m/w/d) Einkauf", "text": "Kurz."}
        def why(*postings):
            return ad_page.verdict(GOVERNANCE, text, {"kind": "page", "heads": ["Karriere"], "postings": list(postings)})[1]
        assert why(own) == ""
        assert why(own, other) == ad_page.WHY_LIST                       # the postings of a list

    def test_what_names_a_list(self):
        for title in ("Werkstudent Jobs in Bonn", "Studentenjobs & Minijobs in Beispielstadt", "Stellenangebote | Muster Personal",
                      "Offene Stellen Data Science", "Data Science Werkstudent:in Jobs | Beispiel Beratung",
                      "120 Stellen Werkstudent", "Data Science - 50 open positions"[:12] + " 50 Open Positions"):
            assert ad_page.names_a_list(title), title
        for title in (GOVERNANCE, f"{GOVERNANCE} | Jobs bei Beispiel", "Werkstudent IT - Stellenangebote Beispiel AG",
                      "Studentische Hilfskraft IT - 2 Stellen", "Praktikum 2027 Stellen und Wege", "Werkstudent Jobsuche-Technik",
                      "Working Student Data @ Example Jobs", ""):
            assert not ad_page.names_a_list(title), title

    def test_a_sentence_with_a_full_stop_is_no_title_line(self):
        sentences = ("Praktikant:innen arbeiten in allen Abteilungen mit.\nEin Platz für Student:innen aller Fächer.\n"
                     "Student:in der Informatik oder Mathematik.\nWerkstudent:innen bekommen 16 Euro in der Stunde.")
        assert not ad_page.reads_as_list(sentences, "Werkstudent:in Datenanalyse")


# Real ads that did not read as an ad (found on 11 December: 21 of the same 1,191 saved real ads).
INSTITUTE_TITLE = "Studentische Hilfskraft Messdatenauswertung (m/w/d)"
INSTITUTE_AD = _html(
    f"{INSTITUTE_TITLE} | Beispiel-Institut",
    f"<main><h1>{INSTITUTE_TITLE}</h1><p>Das Beispiel-Institut für Werkstoffe forscht an Schichten für Werkzeuge "
    "und Medizintechnik. In unserer Gruppe Prüftechnik verbinden wir Experimente mit Datenanalyse.</p>"
    "<h3>Hier sorgst Du für Veränderung</h3><ul><li>Auswertung von Messreihen in Python</li>"
    "<li>Pflege einer kleinen Datenbank für Versuchsergebnisse</li><li>Recherche zu Prüfverfahren</li></ul>"
    "<h3>Hiermit bringst Du Dich ein</h3><ul><li>Laufendes Studium der Informatik, Physik oder Werkstofftechnik</li>"
    "<li>Sorgfältige und selbstständige Arbeitsweise</li></ul><h3>Was wir für Dich bereithalten</h3>"
    "<ul><li>Flexible Arbeitszeiten von 10 bis 19 Stunden pro Woche</li><li>Ein offenes und kollegiales Team</li>"
    "</ul></main>")


# The ads of a consulting firm: short bold lines, the title three times in other words, and headings of its
# own. 15 saved ads of this shape went by hand until 17 December, 14 as a menu and one as a list of jobs.
AUDIT_TITLE = "Praktikant / Werkstudent IT-Prüfung - Banken und Fonds (m/w/d)"
AUDIT_AD = _html(f"{AUDIT_TITLE} | Beispiel Prüfung", "<main>" + _lines(
    "Du willst im Bereich", "Prüfung Banken", "die Finanzwelt von morgen mitgestalten?", "Dann komm zu uns als",
    "Praktikant / Werkstudent Prüfung Systeme (m/w/d).", "Orte:", "Frankfurt (Main)", ", Köln", "und Hamburg",
    "Dein Impact:", "Als", "Werkstudent / Praktikant Systeme (m/w/d)", "Systeme:",
    "Du siehst dir an, wie Banken ihre Programme und Zugänge absichern, und hältst fest, was fehlt.", "Team:",
    "Du arbeitest mit Menschen aus Technik und Wirtschaft und stellst Ergebnisse vor.", "Dein Skillset:", "Student:in",
    "der Wirtschaftsinformatik, Informatik oder eines ähnlichen Fachs", "Deutsch und Englisch", "sicher in Wort und Schrift",
    "Deine Chance:", "Verantwortung vom ersten Tag an", "Eine feste Ansprechperson (m/w/d)",
    "Zeit für Prüfungen und ein Netz von Ehemaligen", "Noch Fragen?") + "</main>")

# Pages that hold one of three words ("Arbeitsgebiet", "Tasks", "Voraussetzungen") and are no ad.
PAGES_WITH_ONE_WORD = [
    pytest.param("Werkstudent Informatik", "Angebote", "Angebote\nFilter\nArbeitsgebiet\nStandort\nVertragsart\n"
                 f"Werkstudent Informatik\n{_FILL * 2}", id="a filter"),
    pytest.param("Working Student Data", "Working Student Data - Example", f"Home\nProjects\nTasks\nTeam\nContact\n{_FILL * 2}",
                 id="a tab"),
    pytest.param("Praktikum Informatik", "Praktikum Informatik - Beispiel Hochschule",
                 f"Praktikum Informatik\nVoraussetzungen\nModulhandbuch\nArbeitsgebiet\nKontakt\n{_FILL * 2}", id="a course"),
    pytest.param("Werkstudent Informatik", "Werkstudent Informatik", f"Karriere\nDeine Chance\nStudierende\n{_FILL * 2}",
                 id="a slogan"),
]

# Ads that arrive as one line, their headings glued into it, and texts without lines that are no ad.
FLAT_ADS = [
    "Arbeitszeit: Vollzeit Bewerben Aufgaben Pflege der Messdaten im Prüfstand Abstimmung mit der Werkstatt "
    "Qualifikationen Laufendes Fach Maschinenbau oder Elektrotechnik Sicherer Umgang mit Tabellen",
    "Beginn sofort oder nach Absprache.AufgabenAuswertung von Verkäufen und BeständenQualifikationDu rechnest gern",
    "Start: 1 March. Responsibilities: keep our sensor data clean. Requirements: Python, curiosity and care.",
    "Student gesucht. Anforderungen: Python und SQL, sonst nichts.",
]
FLAT_TEXTS = [
    "Wir verwenden Cookies, um Ihre Erfahrung zu verbessern. Einige erfüllen technische Anforderungen, andere helfen uns, "
    "ein Profil der Nutzung zu bilden. Sie können die Auswahl jederzeit ändern.",
    "We use cookies to improve your experience and to meet legal requirements. You can change your choice at any time.",
    "Auf der Seite finden Sie abwechslungsreiche Aufgaben für die Schule, nach Fächern sortiert, mit Lösungen zur Bewerbung.",
    HOME_SENTENCE + " Mit Erfahrung aus zwanzig Jahren.",
]


class TestMoreShapesOfAnAd:
    # Changed on 17 December: "Tasks" alone stood in this list. It is a tab of project sites too, and such a page
    # read as an ad (TestAWordThatMenusShare), so the bare word needs a second sign now. "Welche Voraussetzungen
    # musst du erfüllen?" and "Ihr konkretes Arbeitsgebiet" have one, the word to the reader.
    @pytest.mark.parametrize("heading", [
        "Das erwartet Sie", "Was Sie bei uns tun", "**Das ist die Aufgabe**", "Main tasks", "What you’ll bring",
        "What you'll need", "Über die Rolle", "Welche Voraussetzungen musst du erfüllen?", "Ihr konkretes Arbeitsgebiet",
        "Hier sorgen Sie für Veränderung", "Hiermit bringst Du Dich ein", "Was wir für Sie bereithalten",
        "Dafür brauchen wir Sie", "Das zeichnet dich aus", "Das lernst du bei uns",
        "Dein Impact:", "**Dein Skillset**", "DAS IST DER JOB"])
    def test_a_heading_of_these_shapes_marks_an_ad(self, heading):
        assert ad_page.reads_as_ad(f"Ein Absatz über die Firma und ihre Kunden.\n{heading}\nEin Punkt der Liste.")

    def test_an_ad_with_impact_and_skillset_headings_is_scored(self, monkeypatch):
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: AUDIT_AD}).get)
        (text, why), facts, page = _judge(URL_LAB, AUDIT_TITLE)
        assert ad_page.reads_as_list(page, AUDIT_TITLE)                  # three lines with a mark name it in other words
        assert why == "" and text == page
        assert not ad_page.reads_as_ad("Dein Impact zählt bei uns jeden Tag\nWir freuen uns auf dich.")      # a slogan

    @pytest.mark.parametrize("text", FLAT_ADS)
    def test_headings_glued_into_one_line_are_signs_of_an_ad(self, text):
        assert ad_page.reads_as_ad(text)

    @pytest.mark.parametrize("text", FLAT_TEXTS)
    def test_the_same_words_inside_a_sentence_are_none(self, text):
        assert not ad_page.reads_as_ad(text)

    def test_one_glued_heading_is_not_enough(self):
        assert not ad_page.reads_as_ad("Die Beispiel GmbH aus Bonn sucht Hilfe im Lager. Anforderungen: pünktlich sein.")
        lined = "\n".join(["Beispiel GmbH", "Bonn", "Köln", "Essen", "Hamburg"])
        assert not ad_page.reads_as_ad(lined + "\nIm Text steht weit hinten in der Zeile noch Aufgaben Pflege und Profil Sorgfalt.")

    def test_only_on_a_heading_line(self):
        assert not ad_page.reads_as_ad("Das erwartet Sie bei unserem Sommerfest im Park: Musik, Essen und viele "
                                       "Gespräche mit den Nachbarn aus dem Viertel.")
        assert not ad_page.reads_as_ad("Why join the Exempla team?\nUnlocking potential. Shaping the future.")

    def test_you_ll_counts_as_you_will(self):
        assert ad_page.reads_as_ad("Interns join real projects here.\nYou’ll own one feature from the first week, "
                                   "with experience gained on the way.")
        assert not ad_page.reads_as_ad("You'll build pipelines. You will test them.")      # one phrase, twice

    def test_an_application_deadline_is_an_ad_phrase(self):
        assert ad_page.reads_as_ad("Die Rahmenbedingungen:\nBeginn im Januar, sechs Monate\n"
                                   "Bewerbungsfrist: 21. Januar 2027\nBitte schicke deine Bewerbung per Post.")

    def test_an_institute_ad_with_these_headings_is_scored(self, monkeypatch):
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: INSTITUTE_AD}).get)
        (text, why), facts, page = _judge(URL_LAB, INSTITUTE_TITLE)
        assert why == "" and text == page and "Hiermit bringst Du Dich ein" in text


class TestAWordThatMenusShare:
    @pytest.mark.parametrize("title,heading,text", PAGES_WITH_ONE_WORD)
    def test_one_of_these_words_alone_marks_no_ad(self, title, heading, text):
        facts = {"kind": "page", "heads": [heading], "postings": []}
        assert ad_page.verdict(title, text, facts) == ("", ad_page.WHY_MENU)

    @pytest.mark.parametrize("title,heading,text", PAGES_WITH_ONE_WORD)
    def test_with_an_ad_phrase_beside_it_it_does(self, title, heading, text):
        text += "Schicke uns deine Bewerbung bis Ende Januar.\n"
        facts = {"kind": "page", "heads": [heading], "postings": []}
        assert not ad_page.reads_as_ad("Schicke uns deine Bewerbung bis Ende Januar.")                   # one phrase
        assert ad_page.verdict(title, text, facts) == (text, "")


# -- 2. The pages of 10 and 11 December ------------------------------------------------------------
class TestThePagesOf10And11December:
    @pytest.mark.parametrize("url,title,why", [
        (URL_CONSULTING, "Data Science Werkstudent:in", ad_page.WHY_LIST),
        (URL_STAFFING, "Werkstudent (m/w/d) AI Engineering", ad_page.WHY_LIST),
        (URL_SEARCH_A, SEARCH_TITLE_A, ad_page.WHY_LIST),
        (URL_SEARCH_B, "Werkstudent:in KI & Data Engineering (m/w/d)", ad_page.WHY_LIST),
        (URL_HOME, "Werkstudent Data Science/Statistik (w/m/d)", ad_page.WHY_MENU),
        (URL_HEADER_A, HEADER_TITLE_A, ad_page.WHY_MENU),
        (URL_HEADER_B, HEADER_TITLE_B, ad_page.WHY_MENU),
    ])
    def test_a_page_that_is_not_the_ad_goes_by_hand_with_its_reason(self, site, url, title, why):
        (text, got), facts, page = _judge(url, title)
        assert len(page) >= web_search.MIN_PAGE_CHARS            # the 500-character rule let each of them through
        assert (text, got) == ("", why)

    @pytest.mark.parametrize("url,title,start", [
        (URL_INTERN, INTERN_TITLE, "Job Description"),
        (URL_LAB, LAB_TITLE, "Über die Stelle"),
        (URL_PROGRAM, PROGRAM_TITLE, "Programme Overview"),
        (URL_COOLING, COOLING_TITLE, "Wir suchen eine motivierte Praktikantin"),
    ])
    def test_a_real_ad_is_scored_on_its_text(self, site, url, title, start):
        (text, why), facts, page = _judge(url, title)
        assert why == "" and text == page
        assert start in text

    def test_the_header_page_names_the_job_in_its_title_and_still_goes_by_hand(self, site):
        (text, why), facts, page = _judge(URL_HEADER_A, HEADER_TITLE_A)
        assert any(ad_page.title_matches(HEADER_TITLE_A, h) for h in facts["heads"])
        assert facts["text_from"] == "selector" and page.startswith("Turn Off Audio Description")
        assert why == ad_page.WHY_MENU                            # its text must read as an ad as well

    def test_the_decoded_ad_passes_and_the_garbled_one_would_not(self, site, monkeypatch):
        assert _judge(URL_COOLING, COOLING_TITLE)[0][1] == ""
        monkeypatch.setenv("JOBHUNTER_PAGE_CHARSET", "off")
        (text, why), facts, page = _judge(URL_COOLING, COOLING_TITLE)
        assert "KÃ¤ltetechnik" in page
        assert why == ad_page.WHY_TITLE


# -- 3. JobPostings on the page ---------------------------------------------------------------------
def _posting_ld(title, description, extra=None):
    d = {"@type": "JobPosting", "title": title, "description": description}
    d.update(extra or {})
    return d


MENU = _lines(*[f"Bereich {n}: Produkte, Lösungen und Service für Kunden in ganz Europa" for n in range(8)])
WANTED = "Werkstudent Data Engineering (m/w/d)"


class TestJobPostingsOnThePage:
    def test_a_menu_page_with_a_matching_json_ld_posting_gives_the_postings_text(self, monkeypatch):
        page = _html("Karriere | Beispiel Mobilität",
                     _ld({"@context": "https://schema.org", "@graph": [
                         _posting_ld("Fahrer im Nahverkehr (m/w/d)", "<p>Kurz.</p>"), _posting_ld(WANTED, LONG_AD)]})
                     + f'<div class="content-menu">{MENU}</div>')
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: page}).get)
        (text, why), facts, raw = _judge(URL_LAB, WANTED)
        assert raw.startswith("Bereich 0")                       # the reader's own text is the menu
        assert why == "" and text.startswith("Die Beispiel Mobilität GmbH entwickelt Software")
        assert "Deine Aufgaben" in text

    def test_json_ld_naming_three_other_jobs_goes_by_hand(self, monkeypatch):
        others = [_posting_ld(t, LONG_AD.replace("Datenteam", "Team").replace("Datenstrecken", "Abläufe"))
                  for t in ("Lagerlogistiker (m/w/d)", "Fahrer im Nahverkehr (m/w/d)",
                            "Sachbearbeiter Buchhaltung (m/w/d)")]
        page = _html("Offene Stellen | Beispiel Logistik", _ld({"@graph": others}) + "<h1>Offene Stellen</h1>")
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: page}).get)
        (text, why), facts, raw = _judge(URL_LAB, "Werkstudent Controlling (m/w/d)")
        assert facts["text_from"] == "ld" and len(facts["postings"]) == 3
        assert (text, why) == ("", ad_page.WHY_POSTINGS)

    def test_the_matching_posting_is_picked_out_of_an_item_list(self, monkeypatch):
        items = [{"@type": "ListItem", "position": n + 1, "item": p} for n, p in enumerate([
            _posting_ld("Werkstudent Marketing (m/w/d)", LONG_AD.replace("Datenstrecken", "Kampagnen")),
            _posting_ld(WANTED, LONG_AD),
            _posting_ld("Werkstudent Vertrieb (m/w/d)", LONG_AD.replace("Datenstrecken", "Angebote"))])]
        page = _html("Werkstudentenjobs | Beispiel Mobilität",
                     _ld({"@context": "https://schema.org", "@type": "ItemList", "itemListElement": items})
                     + "<main>" + _lines(*[f"Werkstudent {area} (m/w/d)" for area in
                                           ("Marketing", "Data Engineering", "Vertrieb", "Einkauf")] * 3) + "</main>")
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: page}).get)
        assert scrapers._parse_jsonld_jobposting(page) is None    # the first-posting reader does not look in lists
        (text, why), facts, raw = _judge(URL_LAB, WANTED)
        assert [p["title"] for p in facts["postings"]] == ["Werkstudent Marketing (m/w/d)", WANTED,
                                                           "Werkstudent Vertrieb (m/w/d)"]
        assert why == "" and "Du baust Datenstrecken in Python und SQL" in text

    def test_a_microdata_posting_is_read(self, monkeypatch):
        page = _html("Karriere | Beispiel Mobilität",
                     f'<div class="content-nav">{MENU}</div>'
                     '<div itemscope itemtype="https://schema.org/JobPosting">'
                     f'<h2 itemprop="title">{WANTED}</h2><div itemprop="description">{LONG_AD}</div></div>')
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: page}).get)
        (text, why), facts, raw = _judge(URL_LAB, WANTED)
        assert raw.startswith("Bereich 0")
        assert facts["postings"][0]["title"] == WANTED
        assert why == "" and "Du baust Datenstrecken in Python und SQL" in text

    def test_a_title_found_only_in_the_h1_counts(self, monkeypatch):
        title = "Werkstudent Controlling und Fahrgastzahlen (m/w/d)"
        body = f"<main>{LONG_AD}</main>"
        monkeypatch.setattr(scrapers, "_guarded_get", Site({
            URL_LAB: _html("Karriere | Beispiel Mobilität", f"<header><h1>{title}</h1></header>{body}"),
            URL_INTERN: _html("Karriere | Beispiel Mobilität", body)}).get)
        (text, why), facts, raw = _judge(URL_LAB, title)
        assert title not in raw and "Controlling" not in raw      # the header is not in the text
        assert why == "" and text == raw
        assert _judge(URL_INTERN, title)[0] == ("", ad_page.WHY_TITLE)


# -- 4. What the page reader hands over -------------------------------------------------------------
class TestWhatThePageReaderHandsOver:
    def test_the_facts_of_a_page(self, site):
        facts = {"left over": 1}
        scrapers._fetch_full_description(URL_INTERN, facts=facts)
        assert facts["kind"] == "page" and facts["text_from"] == "selector" and facts["postings"] == []
        assert facts["heads"][0] == f"{INTERN_TITLE} | Beispiel Netzwerk"
        assert INTERN_TITLE in facts["heads"] and "Job Description" in facts["heads"]
        assert "left over" not in facts

    def test_where_the_text_came_from(self, monkeypatch):
        ld_page = _html("x", _ld(_posting_ld(WANTED, LONG_AD)))
        plain = "<html><body>" + "<p>Ein Absatz ohne Container, der lang genug ist. </p>" * 12 + "</body></html>"
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: ld_page, URL_INTERN: plain}).get)
        facts = {}
        scrapers._fetch_full_description(URL_LAB, facts=facts)
        assert facts["text_from"] == "ld" and facts["postings"][0]["title"] == WANTED
        scrapers._fetch_full_description(URL_INTERN, facts=facts)
        assert facts["text_from"] == "fallback" and facts["postings"] == []

    def test_an_applicant_systems_interface_and_xing_say_so(self, monkeypatch):
        def no_page(url, **kw):
            raise AssertionError(f"no page request expected: {url}")
        monkeypatch.setattr(scrapers, "_guarded_get", no_page)
        monkeypatch.setattr(scrapers, "_sr_posting_text", lambda company, pid: "Working student role. " * 30)
        facts = {}
        url = "https://jobs.smartrecruiters.com/BeispielAG/744000000000001"
        text = scrapers._fetch_full_description(url, facts=facts)
        assert facts["kind"] == "api" and ad_page.verdict("Anything", text, facts) == (text, "")
        monkeypatch.setattr(scrapers, "_xing_fetch_description", lambda url: "Die Anzeige selbst. " * 40)
        text = scrapers._fetch_full_description("https://www.xing.com/jobs/koeln-werkstudent-data-1", facts=facts)
        assert facts["kind"] == "xing" and ad_page.verdict("Anything", text, facts)[1] == ""
        assert ad_page.verdict("Anything", "Zu kurz.", facts) == ("", ad_page.WHY_SHORT)

    def test_without_facts_the_text_is_the_same_as_before(self, site):
        # The reader's answer does not depend on the facts: every page gives the same text with and without them.
        for url in PAGES:
            assert scrapers._fetch_full_description(url) == scrapers._fetch_full_description(url, facts={}), url
        page = ("<html><body><main><h1>Working Student Data</h1><p>" + ("We build data products. " * 150) + "</p>"
                "<ul><li>Python and SQL</li><li>Du sprichst und schreibst <b>fließend</b> Deutsch</li></ul>"
                "</main></body></html>")
        site.pages[URL_LAB] = page
        text = scrapers._fetch_full_description(URL_LAB)
        assert len(text) <= 3000 and text.endswith("Du sprichst und schreibst fließend Deutsch")
        assert scrapers._fetch_full_description(URL_LAB, facts={}) == text

    def test_a_long_list_of_postings_is_read_up_to_the_cap(self, monkeypatch):
        many = [_posting_ld(f"Werkstudent Bereich {n} (m/w/d)", LONG_AD) for n in range(40)]
        page = _html("Alle Stellen", _ld({"@type": "ItemList", "itemListElement": many}))
        monkeypatch.setattr(scrapers, "_guarded_get", Site({URL_LAB: page}).get)
        facts = {}
        scrapers._fetch_full_description(URL_LAB, facts=facts)
        assert len(facts["postings"]) == scrapers._FACT_POSTINGS
        assert facts["postings"][0]["title"] == "Werkstudent Bereich 0 (m/w/d)"

    def test_no_request_is_added(self, site):
        for url, title in ((URL_CONSULTING, "Data Science Werkstudent:in"), (URL_LAB, LAB_TITLE)):
            site.asked.clear()
            _judge(url, title)
            assert site.asked == [url]

    def test_too_little_text_and_a_page_that_fails(self, site):
        site.pages[URL_LAB] = _html(LAB_TITLE, f"<main><h1>{LAB_TITLE}</h1><p>Bitte JavaScript aktivieren.</p></main>")
        assert _judge(URL_LAB, LAB_TITLE)[0] == ("", ad_page.WHY_SHORT)
        assert _judge("https://jobs.beispiel-portal.me/gone", LAB_TITLE)[0] == ("", ad_page.WHY_SHORT)


# -- 5. Web-search rows -------------------------------------------------------------------------------
@pytest.fixture
def web(monkeypatch, tmp_path, site):
    """One run of the web search with a fake client; its pages come from `site`."""
    monkeypatch.setattr(web_search, "BUDGET_FILE", str(tmp_path / "web_search_budget.json"))
    monkeypatch.setattr(source_cadence, "MARKS_FILE", str(tmp_path / "source_reads.json"))
    for name in ("JOBHUNTER_WEB_SEARCH_UNTIL", "JOBHUNTER_WEB_SEARCH_DAILY_USD", "JOBHUNTER_WEB_SEARCH_EFFORT",
                 "JOBHUNTER_WEB_SEARCH_MAX_USES", "JOBHUNTER_WEB_SEARCH_RUN_HOURS", "JOBHUNTER_WEB_SEARCH_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-dummy")
    monkeypatch.setenv("JOBHUNTER_WEB_SEARCH_SEARCHERS", "1")
    monkeypatch.setattr(web_search, "GROUPS", ({"id": "g0", "employers": ["Employer 0"], "place": "Bonn"},))
    web_search.REPORT.clear()
    source_cadence.SKIPPED.clear()
    source_cadence.begin(_utc(5))

    def run(*postings):
        client = FakeClient(_answer(list(postings), results=[p["url"] for p in postings]))
        monkeypatch.setattr(web_search, "_client", lambda: client)
        return web_search.run(_utc(5, 13, 10))
    yield run
    web_search.REPORT.clear()
    source_cadence.SKIPPED.clear()
    source_cadence.begin(_utc(5))


LIST_POSTING = _posting(URL_STAFFING, title="Werkstudent (m/w/d) AI Engineering", company="Muster Personal",
                        location="Köln", summary="Werkstudent AI Engineering in Köln; Python; 20 Stunden.")
AD_POSTING = _posting(URL_LAB, title=LAB_TITLE, company="Beispiel Versicherung", location="München",
                      summary="Praktikum im AI Lab; Use Cases; Englisch.")


class TestWebSearchRows:
    # Follow-up of 11 December: a row whose page is not the ad carries its reason (_page_not_ad) and the text
    # its page gave (_page_text), not _by_hand, which took it past the English, experience, senior-title and
    # master's filters; main judges it on its summary and lists it by hand at the end
    # (tests/test_fixes_1211_rows_not_ad.py). These tests pinned _by_hand and now pin the new mark.
    def test_the_list_goes_by_hand_with_its_note_and_the_ad_is_scored(self, web, capsys):
        listed, scored = web(LIST_POSTING, AD_POSTING)
        assert listed["_page_not_ad"] == ad_page.WHY_LIST and "_by_hand" not in listed
        assert listed["_hand_note"] == "Its page is a list of jobs, not the ad, so it has no score."
        assert listed["description"] == LIST_POSTING["summary"]
        assert listed["_page_text"].startswith("Stellenangebote")            # for the place checks only
        assert not scored.get("_by_hand") and not {"_hand_note", "_page_not_ad", "_page_text"} & set(scored)
        assert "Was du mitbringst" in scored["description"]
        assert web_search.REPORT["rows_by_hand"] == 1
        assert web_search.REPORT["by_hand_why"] == {ad_page.WHY_LIST: 1}
        assert "2 rows kept (1 by hand: 1 a list of jobs)" in capsys.readouterr().out

    def test_every_reason_is_counted(self, web, capsys):
        postings = [_posting(URL_HOME, title="Werkstudent Data Science/Statistik (w/m/d)"),
                    _posting(URL_HEADER_A, title=HEADER_TITLE_A), _posting(URL_HEADER_B, title=HEADER_TITLE_B),
                    _posting(URL_CONSULTING, title="Data Science Werkstudent:in"),
                    _posting("https://jobs.beispiel-portal.me/gone", title=LAB_TITLE)]
        rows = web(*postings)
        assert all(r["_page_not_ad"] and "_by_hand" not in r for r in rows)
        assert web_search.REPORT["by_hand_why"] == {ad_page.WHY_MENU: 3, ad_page.WHY_LIST: 1, ad_page.WHY_SHORT: 1}
        assert ("(5 by hand: 3 a menu or home page, 1 a list of jobs, 1 too little text)"
                in capsys.readouterr().out)
        assert "_page_text" not in rows[-1]                                   # the page that failed gave none

    def test_a_page_past_the_time_limit_is_not_read_and_says_so(self, site):
        shared = web_search._Shared([])
        links = {web_search._norm_url(URL_LAB): URL_LAB}
        started = time.monotonic() - web_search.TIME_LIMIT_SECONDS - 5
        row = web_search._row(dict(AD_POSTING), links, shared, _utc(5, 13, 10), started)
        assert site.asked == []
        assert row["_page_not_ad"] == web_search.NOT_READ and row["_hand_note"] == web_search.NOT_READ_NOTE
        assert "_by_hand" not in row and "_page_text" not in row
        assert shared.hand_why == {web_search.NOT_READ: 1}

    def test_switched_off_the_500_character_rule_holds(self, web, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_AD_CHECK", "off")
        listed, scored = web(LIST_POSTING, AD_POSTING)
        assert not listed.get("_by_hand") and not {"_hand_note", "_page_not_ad", "_page_text"} & set(listed)
        assert listed["description"].startswith("Stellenangebote")       # the list was scored, as before
        assert web_search.REPORT["by_hand_why"] == {}

    def test_switched_off_a_short_page_is_known_by_title_only_as_before(self, web, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_AD_CHECK", "off")
        (row,) = web(_posting("https://jobs.beispiel-portal.me/gone", title=LAB_TITLE))
        assert row["_by_hand"] is True and "_page_not_ad" not in row       # the 500-character rule of 10 December
        assert web_search.REPORT["rows_by_hand"] == 1

    def test_switched_off_the_reader_is_asked_as_before(self, web, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_AD_CHECK", "off")
        monkeypatch.setattr(scrapers, "_fetch_full_description", lambda url: "Werkstudent. " * 60)
        (row,) = web(LIST_POSTING)
        assert not row.get("_by_hand") and row["description"].startswith("Werkstudent.")


# -- 6. Brave rows ----------------------------------------------------------------------------------------
BRAVE_API = "https://api.search.brave.com/res/v1/web/search"
BRAVE_RESULTS = {"web": {"results": [
    {"url": URL_STAFFING, "title": "Werkstudent (m/w/d) AI Engineering - Muster Personal",
     "description": "Werkstudent AI Engineering in Köln, 20 Stunden die Woche."},
    {"url": URL_LAB, "title": f"{LAB_TITLE} - Beispiel Versicherung",
     "description": "Praktikum im AI Lab der Beispiel Versicherung."}]}}


@pytest.fixture
def brave(monkeypatch, site):
    monkeypatch.setenv("BRAVE_API_KEY", "test-key")
    monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)
    monkeypatch.setattr(scrapers, "_brave_query_slice", lambda: ["werkstudent data"])
    site.pages[BRAVE_API] = BRAVE_RESULTS
    return lambda: {row["url"]: row for row in scrapers.scrape_brave_search()}


class TestBraveRows:
    # Follow-up of 11 December: the row whose page is not the ad carries _page_not_ad and _page_text, not
    # _by_hand (see TestWebSearchRows); this test pinned _by_hand and now pins the new mark.
    def test_brave_rows_get_the_same_check(self, brave, site):
        rows = brave()
        listed, scored = rows[URL_STAFFING], rows[URL_LAB]
        assert listed["_page_not_ad"] == ad_page.WHY_LIST and "_by_hand" not in listed
        assert listed["_hand_note"] == ad_page.hand_note(ad_page.WHY_LIST)
        assert listed["description"] == "Werkstudent AI Engineering in Köln, 20 Stunden die Woche."
        assert listed["_page_text"].startswith("Stellenangebote")
        assert not scored.get("_by_hand") and "Was du mitbringst" in scored["description"]
        assert not {"_page_not_ad", "_page_text", "_hand_note"} & set(scored)
        assert site.asked == [BRAVE_API, URL_STAFFING, URL_LAB]         # each page once, nothing more

    def test_switched_off_brave_keeps_the_longer_text(self, brave, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_AD_CHECK", "off")
        rows = brave()
        assert not any({"_by_hand", "_page_not_ad", "_page_text"} & set(r) for r in rows.values())
        assert rows[URL_STAFFING]["description"].startswith("Stellenangebote")
