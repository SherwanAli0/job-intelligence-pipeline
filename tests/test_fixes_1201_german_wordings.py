"""German demands in wordings the German check did not know (2 December 2026).

In the week to 1 December 2026 nine judged ads demanded German above B1 in
words that neither the phrase list nor the level reader read; three of them
were emailed (scored 45, 68 and 72). Since 2 December a German cap of the
model is refused when the check finds no demand, so such an ad would be scored
as if German were not asked for. The wordings below are those ads' own. Each
one is read like a phrase-list hit, so its soft forms stay soft, and so do the
five wordings the check learned on 2 December to read as no demand.
"""
import pytest

import main
import scorer


@pytest.fixture(autouse=True)
def b1(monkeypatch):
    """A German level of B1, as the other German-check tests use (the example
    profile of the tests says A2)."""
    monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1 (B2 in progress)")
    for name in ("JOBHUNTER_GERMAN_PHRASES", "JOBHUNTER_GERMAN_WORDINGS", "JOBHUNTER_SCORE_CAP_REFUSE",
                 "JOBHUNTER_GERMAN_ADS"):
        monkeypatch.delenv(name, raising=False)


def _demands(text: str) -> tuple[bool, bool]:
    """The check with the original spelling (pre-screen, cap refusal) and in
    lower case only (the English filter)."""
    return scorer._requires_fluent_german(text.lower(), text), scorer._requires_fluent_german(text.lower())


DEMANDS = [
    # Junior Supply Chain Specialist: a bullet of its own
    "Your profile:\n* Proficiency in German\n* Experience with SAP and Excel",
    "Your profile:\n* Proficiency in English and German\n* Experience with SAP and Excel",
    # Werkstudent Customer Centricity
    "Dein Profil:\n- Sehr gute Ausdrucksfähigkeit in Wort und Schrift (Deutsch und Englisch)\n- SQL",
    # Werkstudent Dokumentenmanagement, emailed with 68
    "Du verfügst über ein sehr gutes sprachliches und schriftliches Ausdrucksvermögen in Deutsch und Englisch.",
    # Praktikum Forschung & Entwicklung
    "Du verfügst über eine sehr gute und sichere Ausdrucksweise in Wort und Schrift (Deutsch und Englisch).",
    # Werkstudent betriebliche Altersvorsorge
    "Du besitzt eine sehr gute verbale, wie schriftliche Ausdrucksweise in deutscher Sprache.",
    # Praktikum Steuern
    "Du hast ein sehr gutes sprachliches Ausdrucks- und Darstellungsvermögen (Deutsch/Englisch).",
    # Student Retail Media
    "Du kommunizierst sicher und überzeugend auf Deutsch und Englisch (jeweils fließend).",
    # Werkstudent Software-Entwicklung, emailed with 72: a list that arrived as one line
    "Du arbeitest selbstständig, auch remoteDu sprichst und schreibst sehr gut Deutsch (mindestens C1)"
    "Wünschenswert:Erfahrung mit Python",
    "Sprachen: Deutsch, in Wort und Schrift (mindestens C1)",
    # Internship Structured Solutions
    "Exceptional written and spoken German and English (additional language skills are a plus)",
]


class TestTheWeeksWordingsAreDemands:
    @pytest.mark.parametrize("text", DEMANDS)
    def test_read_as_a_demand(self, text):
        assert _demands(text) == (True, True)

    def test_none_of_them_was_read_before(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_GERMAN_WORDINGS", "off")
        assert [_demands(t) for t in DEMANDS] == [(False, False)] * len(DEMANDS)


NOT_DEMANDS = [
    "Proficiency in German is a plus.",
    "English is a must; proficiency in German is a plus for clear communication with the team.",
    "Proficiency in German would be an advantage.",
    "Proficiency in German preferred.",
    "Proficiency in German or English.",
    "Proficiency in German (B1).",
    "Basic proficiency in German.",
    "Limited working proficiency in German.",
    "Conversational proficiency in German.",
    "Some proficiency in German.",
    "No proficiency in German required.",
    "Proficiency in German is not required.",
    "Sehr gute Ausdrucksfähigkeit in Wort und Schrift (Deutsch von Vorteil).",
    "Eine sehr gute Ausdrucksfähigkeit in Wort und Schrift rundet dein Profil ab.",
    "Sehr gute Ausdrucksfähigkeit in Englisch, Deutschkenntnisse von Vorteil.",
    "Gute Deutsch- und/oder Englischkenntnisse (min. C1 in einer der beiden Sprachen).",
    "Deutsch (C1) wünschenswert.",
    "Deutsch (C1) oder Englisch (C1).",
    "Wir arbeiten sicher und zuverlässig auf Deutsch und Englisch.",
    "Du kommunizierst sicher und überzeugend auf Englisch, Deutsch ist ein Plus.",
    "Exceptional written and spoken English, German is a plus.",
]


class TestTheirSoftAndWeakerFormsAreNoDemand:
    @pytest.mark.parametrize("text", NOT_DEMANDS)
    def test_no_demand(self, text):
        assert _demands(text) == (False, False)

    def test_a_weaker_word_on_the_line_before_does_not_count(self):
        text = "Python: basic\nProficiency in German\nSQL"
        assert _demands(text) == (True, True)

    def test_a_denial_in_the_item_before_does_not_count(self):
        text = "* A driving licence is not required\n* Proficiency in German"
        assert _demands(text) == (True, True)


class TestTheFiveWordingsReadAsNoDemandStaySo:
    """The wordings of the five wrong German pre-screens of the week (Compass
    Lexecon, E.CA Economics, BMW, WMF, Groupe SEB)."""

    @pytest.mark.parametrize("text", [
        "Requirements:\n- Fluency in German desirable\n- SQL",
        "German native-level skills are highly welcome",
        "Very good German skills (minimum B1)",
        "Fluent English required (minimum C1 level). German language skills are a plus",
    ])
    def test_still_no_demand(self, text):
        assert scorer._requires_fluent_german(text.lower(), text) is False


class TestTheSwitches:
    def test_off_leaves_the_wordings_out(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_GERMAN_WORDINGS", "off")
        assert _demands(DEMANDS[0]) == (False, False)

    def test_the_old_phrase_reading_leaves_them_out_too(self, monkeypatch):
        """Their soft forms rest on the reading of the line, which the old
        setting switches off: "Proficiency in German (B1)" would drop."""
        monkeypatch.setenv("JOBHUNTER_GERMAN_PHRASES", "old")
        assert _demands(DEMANDS[0]) == (False, False)
        assert _demands("Proficiency in German (B1).") == (False, False)


class TestWhereTheCheckIsUsed:
    def test_the_pre_screen_drops_an_english_ad_with_such_a_demand(self):
        j = {"title": "Junior Supply Chain Specialist", "company": "Acme", "location": "Köln",
             "description": "We are a robotics company in Köln. " + DEMANDS[0]}
        dropped, reason, category = scorer._hard_disqualify(j)
        assert dropped and category == "german_required"

    def test_the_english_filter_drops_a_german_student_ad_and_says_why(self):
        j = {"title": "Werkstudent Digitalisierung (m/w/d)", "_form": "student",
             "description": ("Wir suchen Verstärkung für unser Team in Köln. Du unterstützt die Kolleginnen und "
                             "Kollegen bei der Auswertung von Daten und der Erstellung von Berichten mit Python. "
                             "Du bist an einer Hochschule eingeschrieben. ") + DEMANDS[2].split("\n")[1]}
        assert main._is_english_friendly(j) is False
        assert j["_drop_note"].startswith('German C1 demanded: "')
        assert "sehr gute ausdrucksfähigkeit in wort und schrift (deutsch" in j["_drop_note"]

    def test_a_german_cap_of_the_model_is_held_for_such_an_ad(self):
        """The German cap is refused only when the check finds no demand."""
        j = {"title": "Junior Supply Chain Specialist", "description": DEMANDS[0]}
        assert scorer._cap_refused_why(j, "german") == ""
        j = {"title": "Junior Supply Chain Specialist", "description": NOT_DEMANDS[0]}
        assert scorer._cap_refused_why(j, "german") != ""
