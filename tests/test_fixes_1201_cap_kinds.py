"""Caps and rules that hit ads in scope (check of 1 December 2026).

Every ad from 25 November to 1 December 2026 was read again. Wanted jobs were
lost because the model applied a cap, or a rule dropped an ad, that should not
have hit it:

1. The model held a German city against ads in scope: Villeroy & Boch
   "Praktikant Data & AI / Full Stack Development", Mettlach, 28 ("not
   commutable"); Mondelez "Project & Data Management Intern", Bremen, 42;
   GRIMME "Praktikum Informatik - Computer Vision", Damme, 25 and 15; DLR
   working student, Sankt Augustin, 25 ("not in the NRW commutable belt").
   The answer now names the KIND of cap and the score without it, and a place
   cap is never applied: the filters decide the place before the model.
2. Porsche Financial Services "Praktikum Quantitatives Risikomanagement" got
   20 for German C1 because "Sehr gute Englischkenntnisse" was read as a
   German demand. A German cap now needs the German check to find a demand
   above the candidate's level in the ad. Five false positives of that check
   in the same week are fixed.
3. "Intern Agentic AI for Embedded System SW Integration" was dropped for the
   word "Embedded" in its title, and the domain cap hit AI work in a domain.
4. "Erste Erfahrungen in der Bildverarbeitung" was read as two or more years.

All offline: fake model answers only, no request to the model or a job site.
"""
import pytest

import evidence
import scorer


@pytest.fixture
def b1(monkeypatch):
    """The owner's German level (the example profile of the tests says A2)."""
    monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1 (B2 in progress)")


@pytest.fixture(autouse=True)
def _switches_at_their_defaults(monkeypatch):
    for name in ("JOBHUNTER_GERMAN_PHRASES", "JOBHUNTER_DOMAIN_TITLE", "JOBHUNTER_SCORE_CAP_REFUSE",
                 "JOBHUNTER_SCORE_CAP", "JOBHUNTER_SCORE_REASK", "DISABLE_BATCH_API"):
        monkeypatch.delenv(name, raising=False)


def _ad_text(line: str) -> str:
    """An English ad with `line` among the requirements, as a page text keeps it."""
    return ("About the role\nYou build data pipelines and dashboards with Python and SQL.\n"
            "Your profile\n- Enrolled student of computer science or data science\n"
            f"- {line}\n- Team player with a hands-on mindset\n")


def _one_line(line: str) -> str:
    """The same requirements flattened into one line, as LinkedIn delivers them."""
    return ("Your profile Enrolled student of computer science or data science "
            f"{line} Team player with a hands-on mindset")


# -- 2. the German check: five false positives of the week --------------------------
FALSE_POSITIVES = [
    "Fluency in German desirable",                                                       # Compass Lexecon
    "German native-level skills are highly welcome",                                     # E.CA Economics
    "Very good German skills (minimum B1)",                                              # BMW, Dealer Network
    "Fluent English required (minimum C1 level). German language skills are a plus",     # WMF, Groupe SEB
]
TRUE_DEMANDS = ["sehr gute Deutschkenntnisse", "Very good German", "Proficient in German", "Fluent German",
                "verhandlungssicheres Deutsch", "Strong German"]


class TestTheGermanCheck:
    @pytest.mark.parametrize("line", FALSE_POSITIVES)
    def test_the_false_positives_of_the_week_demand_nothing_above_b1(self, line, b1):
        # The pre-screen passes the original spelling; the five ads kept their line breaks.
        for text in (line, _ad_text(line), _one_line(line)):
            assert not scorer._requires_fluent_german(text.lower(), text), text

    @pytest.mark.parametrize("line", [FALSE_POSITIVES[0], FALSE_POSITIVES[2], FALSE_POSITIVES[3]])
    def test_lower_case_text_alone_is_read_the_same_way(self, line, b1):
        # The English filter passes the lower-cased text only (ads written in German).
        for text in (line, _ad_text(line)):
            assert not scorer._requires_fluent_german(text.lower()), text

    def test_known_limits_of_lower_case_text_alone(self, b1):
        # Without capital letters nothing shows where an item of a one-line list
        # ends, so a "plus" may belong to the next item: the hit stands, as before.
        assert scorer._requires_fluent_german(_one_line("Fluency in German desirable").lower())
        assert scorer._requires_fluent_german(_ad_text("German native-level skills are highly welcome").lower())

    @pytest.mark.parametrize("text", [
        "Requirements Fluent German Preferred Qualifications Experience with SAP",   # a heading, one line
        "Fluent German, desirable: SAP",
        "Fluent German; nice to have: SAP",
        "Fluent German\nNice to have: SAP",
    ])
    def test_a_softener_that_opens_the_next_item_softens_nothing(self, text, b1):
        assert scorer._requires_fluent_german(text.lower(), text)

    @pytest.mark.parametrize("line", FALSE_POSITIVES)
    def test_such_an_ad_reaches_the_model(self, line, b1, job):
        dq, why, category = scorer._hard_disqualify(job(
            title="Working Student Data Analytics", location="Köln, Germany", description=_ad_text(line)))
        assert category != "german_required", why

    @pytest.mark.parametrize("line", TRUE_DEMANDS)
    def test_true_demands_stay_demands(self, line, b1, job):
        for text in (line, _ad_text(line), _ad_text(line + " is required"), line + ". Python is a plus."):
            assert scorer._requires_fluent_german(text.lower(), text), text
            assert scorer._requires_fluent_german(text.lower()), text
        dq, _why, category = scorer._hard_disqualify(job(
            title="Working Student Data Analytics", location="Köln, Germany", description=_ad_text(line)))
        assert dq and category == "german_required"

    @pytest.mark.parametrize("text", [
        # A one-line list: the "(preferred)" that ends the item before does not soften German (9 ads).
        "Experience in event management and/or a relevant degree (preferred) Native German and fluent "
        "English. Other languages are a plus",
        # A level given to no named language: the local language of a Cologne office is German.
        "You will also need to be fluent in English and have C2 level-proficiency (or equivalent) in the "
        "local language of the office.",
    ])
    def test_true_demands_of_the_same_week_stay_demands(self, text, b1):
        assert scorer._requires_fluent_german(text.lower(), text)

    def test_a_level_without_a_language_still_counts_when_it_is_the_level_of_german(self, b1):
        for text in ("Languages: German: C1 level", "Deutschkenntnisse auf C1-Level", "C1 level German required",
                     "Fluent English and German at C1 level", "German skills required at a C1 level",
                     "Deutsch\nC1 level"):
            assert scorer._requires_fluent_german(text.lower(), text), text

    def test_english_at_c1_level_is_no_german_demand(self, b1):
        for text in ("Fluent English (C1 level) required. Python and SQL.",
                     "English: C1 level. German: B1.",
                     "C1 level in English, German is a plus",
                     "Languages: English Level C1, German is a plus"):
            assert not scorer._requires_fluent_german(text.lower(), text), text

    def test_minimum_b1_is_a_demand_for_a_candidate_below_b1(self, monkeypatch):
        line = "Very good German skills (minimum B1)"
        monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "A2")
        assert scorer._requires_fluent_german(line.lower(), line)

    @pytest.mark.parametrize("text", [
        "Fluent German required. Experience with SAP desirable.",
        "Fluent German required\nPython is a plus",
        "Mandatory: English and German. Python is a plus.",
        "Sehr gute Deutschkenntnisse, Englischkenntnisse sind von Vorteil",
        "You need fluent German to serve German or English-speaking customers.",
    ])
    def test_a_plus_for_something_else_does_not_soften_german(self, text, b1):
        assert scorer._requires_fluent_german(text.lower(), text)
        assert scorer._requires_fluent_german(text.lower())

    def test_the_old_check_can_be_switched_back(self, monkeypatch, b1):
        monkeypatch.setenv("JOBHUNTER_GERMAN_PHRASES", "old")
        assert all(scorer._requires_fluent_german(line.lower(), line) for line in FALSE_POSITIVES)

    def test_a_hit_with_several_mentions_of_german_around_it_keeps_its_old_reading(self, b1):
        text = "Fluent German for our German customers is desirable"
        assert evidence.mentions_of(text) == 2
        assert scorer._requires_fluent_german(text.lower(), text) == scorer._requires_fluent_german(text.lower())

    def test_mentions_of_german_are_counted_as_a_language_only(self):
        assert evidence.mentions_of("Fluent German, German-speaking clients, Deutschkenntnisse") == 3
        assert evidence.mentions_of("Offices in Germany and Deutschland, a German company") == 1
        assert evidence.mentions_of("Fluent English") == 0


# -- 3. a domain word in a title that names AI, data or agent work --------------------
MERCEDES = "Intern Agentic AI for Embedded System SW Integration"


class TestDomainWordsInATitleThatNamesAIWork:
    AGENTIC = ("Your tasks: you develop agentic AI workflows with LLMs that automate the integration of "
               "embedded system software. Your profile: student of data science, computer science or AI, "
               "Python, very good English, German beneficial.")
    PLAIN = ("You join our development team for twelve months. Enrolled student, "
             "English-speaking team, flexible hours.")

    def test_the_agentic_ai_internship_reaches_the_model(self, job):
        dq, why, category = scorer._hard_disqualify(job(
            title=MERCEDES, location="Sindelfingen, Baden-Württemberg, Germany", description=self.AGENTIC))
        assert not dq, why

    @pytest.mark.parametrize("title", [
        "Embedded Firmware Engineer (m/w/d)", "Werkstudent Embedded Firmware Entwicklung",
        "Intern Embedded Systems Firmware", "Praktikum Embedded Software", "FPGA Developer Intern",
    ])
    def test_a_plain_embedded_or_firmware_title_is_still_dropped(self, title, job):
        dq, _why, category = scorer._hard_disqualify(job(title=title, location="Stuttgart, Germany",
                                                         description=self.PLAIN))
        assert dq and category == "wrong_domain"

    @pytest.mark.parametrize("title", [
        "Business Analyst (m/w/d) RWE Analytics & Clinical Trial Simulation",     # dropped the same week
        "Working Student Machine Learning for Embedded Systems",
        "Data Scientist Medical Devices (m/w/d)",
        "Werkstudent KI-Agenten für Embedded Software",
        "Intern Agentic Workflows for Embedded Systems",
        "ML Engineer (FPGA)",
    ])
    def test_other_titles_that_name_ai_data_or_agent_work_reach_the_model(self, title, job):
        _dq, why, category = scorer._hard_disqualify(job(title=title, location="Stuttgart, Germany",
                                                          description=self.PLAIN))
        assert category != "wrong_domain", why

    def test_an_agency_is_no_agent_work(self, job):
        _dq, _why, category = scorer._hard_disqualify(job(title="Werkstudent Agentur Embedded Systeme",
                                                          location="Stuttgart, Germany", description=self.PLAIN))
        assert category == "wrong_domain"

    def test_the_old_title_rule_can_be_switched_back(self, monkeypatch, job):
        monkeypatch.setenv("JOBHUNTER_DOMAIN_TITLE", "old")
        dq, _why, category = scorer._hard_disqualify(job(
            title=MERCEDES, location="Sindelfingen, Baden-Württemberg, Germany", description=self.AGENTIC))
        assert dq and category == "wrong_domain"
        dq, _why, category = scorer._hard_disqualify(job(title="ML Engineer (FPGA)", location="Stuttgart, Germany",
                                                         description=self.PLAIN))
        assert dq and category == "wrong_domain"
