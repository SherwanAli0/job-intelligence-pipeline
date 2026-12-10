"""German as a plus under a heading or with a level in between, and the German cap a reason ties to a German
word that is no language (10 December 2026).

1. A plus heading above a line spares the German demand on it again ("Nice to have:" over "- Fluent German"):
   since 9 December the softener window ends at the hit's sentence, and a line break ends one, so English ads
   with German as a plus were dropped at the pre-screen. A softener in a sentence of its own still softens
   nothing, and a heading of another kind between ends the plus heading's reach.
2. German as a plus with its level in between is no demand: "Deutschkenntnisse auf C1-Niveau sind
   wünschenswert", "Bonus: German (at least B2)", "German skills of at least B2 level would be an advantage".
   A plus said of another item or another language behind German's level leaves the demand standing.
3. The quote rule keeps a German cap only for German as a language: "our German office", "the German market",
   "Deutschland" and "im deutschen Markt" are none, and in "fluent English" the level is English's.

All offline, no request to the model or to a job site.
"""
import pytest

import scorer
import scrapers

PAD = ("Working Student Data Science (m/f/d). We build data products. You will work with Python and SQL on "
       "machine learning pipelines every day. Our working language is English.\nRequirements:\n"
       "- Enrolled student in computer science or data science\n- Python, SQL, pandas\n- Fluent English\n")
END = "\nWe offer flexible hours and a great team."


@pytest.fixture(autouse=True)
def b1(monkeypatch):
    """The candidate's German at B1, every switch of the German check at its default."""
    monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1 (B2 in progress)")
    for name in ("JOBHUNTER_GERMAN_PHRASES", "JOBHUNTER_GERMAN_WORDINGS", "JOBHUNTER_GERMAN_SENTENCES",
                 "JOBHUNTER_SCORE_CAP_REFUSE", "JOBHUNTER_SCORE_CAP_RAISE", "JOBHUNTER_SCORE_CAP"):
        monkeypatch.delenv(name, raising=False)
    for key in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)


def _ad(lines: str) -> str:
    """An English working-student ad with these lines among its requirements."""
    return PAD + lines + END


def _demands(text: str) -> bool:
    """The check as the pre-screen and the cap refusal call it: with the original spelling."""
    return scorer._requires_fluent_german(text.lower(), text)


def _dropped(text: str) -> bool:
    """Does the pre-screen drop the ad as demanding German?"""
    job = scrapers.job("Working Student Data Science (m/f/d)", "Acme GmbH", "Köln, Germany",
                       "https://example.org/job/1", "Greenhouse", text)
    return scorer._hard_disqualify(job)[2] == "german_required"


# -- 1. a plus heading above the line -----------------------------------------------------------------------
UNDER_A_PLUS_HEADING = [
    "Nice to have:\n- Fluent German",
    "Nice to have:\n- Fluent German\n- Experience with Airflow",
    "Nice to have\n• Fluent German",
    "Nice to have:\n- Experience with dbt\n- Fluent German",
    "Nice to have:\n- Business fluent German",
    "Nice to have:\n- Very good German skills",
    "Das wäre von Vorteil:\n- Verhandlungssichere Deutschkenntnisse",
]
ALSO_UNDER_A_PLUS_HEADING = [
    "Nice to have:\nFluent German",                       # a page's list keeps its lines, not its bullets
    "Nice-to-have:\n- Fluent German",
    "NICE TO HAVE:\n- Fluent German",
    "Nice to have:\n1. Fluent German",
    "Von Vorteil:\n- Fließende Deutschkenntnisse",
    # further down a longer list than the 50 characters of the softener window
    "Nice to have:\n- Experience with Apache Airflow or similar orchestration tools\n"
    "- Knowledge of cloud platforms such as AWS or GCP\n- Fluent German",
    "Nice to have:\n- Experience with Apache Airflow or similar orchestration tools\n- German (at least B2)",
]
NOT_UNDER_A_PLUS_HEADING = [
    "Experience with dbt is nice to have.\nFluent German is required.",   # a softener in a sentence of its own
    "Experience with dbt is advantageous.\n- Fluent German",
    "Kubernetes is nice to have\n- Fluent German",
    "Erfahrung mit Docker von Vorteil\n- Verhandlungssichere Deutschkenntnisse",
    "Nice to have:\n- Docker\nRequirements:\n- Fluent German",            # another heading between
    "Nice to have:\n- Docker\nMust have:\n- Fluent German",
    "Nice to have:\n- Docker\nYour profile\n- Fluent German",
    "- Fluent German\nNice to have:\n- Docker",                          # the heading below the line
    "Erste Erfahrungen mit Python sind von Vorteil. Deutsch und Englisch nutzt du sicher.",
]


class TestAPlusHeadingAboveTheLine:
    @pytest.mark.parametrize("lines", UNDER_A_PLUS_HEADING + ALSO_UNDER_A_PLUS_HEADING)
    def test_the_line_under_a_plus_heading_is_no_demand_and_the_ad_goes_on(self, lines):
        text = _ad(lines)
        assert not _demands(text) and not _dropped(text)

    @pytest.mark.parametrize("lines", NOT_UNDER_A_PLUS_HEADING)
    def test_a_softener_elsewhere_softens_nothing(self, lines):
        text = _ad(lines)
        assert _demands(text) and _dropped(text)

    def test_the_heading_is_read_on_the_lines_above_not_below(self):
        assert scorer._under_plus_heading("nice to have:\n- docker\n- fluent german", 26)
        assert not scorer._under_plus_heading("- fluent german\nnice to have:\n- docker", 2)

    def test_with_the_sentence_reading_off_the_window_crosses_lines_as_on_4_december(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_GERMAN_SENTENCES", "off")
        assert not _demands(_ad("Nice to have:\n- Fluent German"))           # within the 50 characters
        assert _demands(_ad(ALSO_UNDER_A_PLUS_HEADING[5]))                   # further down: as on 4 December


# -- 2. German as a plus with a level in between -------------------------------------------------------------
PLUS_WITH_A_LEVEL = [
    "- Deutschkenntnisse auf C1-Niveau sind wünschenswert",
    "- German on a C1 level is desirable",
    "- Deutsch auf mindestens B2 Niveau ist wünschenswert.",
    "Bonus: German (at least B2)",
    "- German skills of at least B2 level would be an advantage.",
    "Optional: German at least B2.",
    "Not required but helpful: German (minimum B2).",
    "Good to have: German speaking - fluent.",
    "Pluspunkte: Du schreibst klar auf Deutsch.",
    "- Deutschkenntnisse auf C1-Niveau wären ein Plus",
    "Bonus: Deutschkenntnisse (mindestens B2)",
    "Bonus: Fluent German",
    "Pluspunkte: Verhandlungssichere Deutschkenntnisse",
]
STILL_DEMANDS = [
    "- Deutschkenntnisse (mindestens B2) erforderlich",
    "- Deutsch auf mindestens B2 Niveau",
    "- German (at least B2), English is a plus",
    "- German skills of at least B2 level; Spanish would be an advantage.",
    "- Deutschkenntnisse auf C1-Niveau, Englisch wünschenswert",
    "- Deutschkenntnisse auf mindestens C1-Niveau sind erforderlich, Englisch ist wünschenswert",
    "- German at least B2 - French is a plus",
    "- German (min. C1) and a driving licence is an advantage",
    "- Deutsch mindestens B2 (SAP knowledge is a plus)",
    "Requirements: German (at least B2)",
    "Preferred Qualifications: SAP - Fluent German",
    "Not optional: German at least B2",
]


class TestGermanAsAPlusWithALevelBetween:
    @pytest.mark.parametrize("lines", PLUS_WITH_A_LEVEL)
    def test_a_plus_said_of_german_with_its_level_is_no_demand(self, lines):
        text = _ad(lines)
        assert not _demands(text) and not _dropped(text)

    @pytest.mark.parametrize("lines", STILL_DEMANDS)
    def test_a_plus_of_another_item_or_language_leaves_the_demand(self, lines):
        text = _ad(lines)
        assert _demands(text) and _dropped(text)

    @pytest.mark.parametrize("lines", ["- Fluent German is a plus", "- German (C1) is a plus"])
    def test_the_plain_plus_forms_stay_silent(self, lines):
        assert not _demands(_ad(lines))

    def test_the_level_and_its_preposition_tie_the_plus_to_german(self):
        assert scorer._plus_is_germans("Deutschkenntnisse auf C1-Niveau sind wünschenswert")
        assert scorer._plus_is_germans("German on a C1 level is desirable")
        assert not scorer._plus_is_germans("Deutschkenntnisse auf C1-Niveau, Englischkenntnisse sind wünschenswert")

    def test_a_plus_right_after_a_minimum_level_and_not_after_another_item(self):
        low = "deutsch auf mindestens b2 niveau ist wünschenswert"
        assert scorer._plus_behind_level(low, low.index("b2") + 2)
        low = "german (min. c1) and a driving licence is an advantage"
        assert not scorer._plus_behind_level(low, low.index("c1") + 2)

    def test_a_plus_label_opens_its_clause_only(self):
        assert scorer._plus_label_before("bonus: german (at least b2)", 7)
        assert not scorer._plus_label_before("preferred qualifications: sap - fluent german", 32)
        assert not scorer._plus_label_before("requirements: german (at least b2)", 14)
        assert not scorer._plus_label_before("not optional: german at least b2", 14)


# -- 3. the quote rule reads German as a language ------------------------------------------------------------
def _judge(desc, reason="Capped at 20: requires fluent German", score=20, cap=20, uncapped=80):
    j = {"title": "Working Student Data Science", "description": desc + " You build pipelines in Python and SQL."}
    return j, scorer._check_cap(j, score, reason, cap, "german", uncapped)


class TestTheQuoteRuleReadsGermanAsALanguage:
    @pytest.mark.parametrize("desc", [
        "You will be based in our German office with fluent English as the working language.",
        "Experience with the German market and fluent English are required.",
        "Standort Deutschland, fließendes Englisch erforderlich.",
        "Du betreust Kunden im deutschen Markt, fließendes Englisch ist Pflicht.",
    ])
    def test_a_german_word_that_is_no_language_does_not_keep_the_cap(self, desc):
        j, score = _judge(desc)
        assert score == 80 and j["cap_refused"] is True
        assert scorer.SCORE_CHECKS["cap_quote_kept"] == 0

    def test_a_level_the_ad_states_for_german_still_keeps_the_cap(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_GERMAN_SENTENCES", "off")      # the check reads the glued line as a plus
        desc = "Team player Very good English and German skills (both min. C1) Nice-to-haves First experience"
        reason = ("Capped at 20: the role requires C1 German ('Very good English and German skills "
                  "(both min. C1)'); the candidate is B1")
        j, score = _judge(desc, reason)
        assert score == 20 and not j.get("cap_refused") and scorer.SCORE_CHECKS["cap_quote_kept"] == 1

    @pytest.mark.parametrize("text,said", [
        ("based in our German office with fluent English", {}),
        ("Standort Deutschland, fließendes Englisch", {}),
        ("Fluent German required", {"fluent": 5}),
        ("Kenntnisse der deutschen Sprache auf C1-Niveau", {"C1": 5}),
        ("Sehr gute Deutschkentnisse (C2)", {"C2": 6}),                  # misspelt, still the language
        ("German C1, English B2", {"C1": 5}),
    ])
    def test_which_levels_are_said_for_german(self, text, said):
        assert scorer._levels_said_for_german(text, 120) == said
