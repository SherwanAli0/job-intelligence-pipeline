"""German check: a softener of the item before, or of another language, no longer spares a German demand
(11 December 2026).

A working-student ad emailed at 55 asked for "Gute Deutschkenntnisse" (B2) in a Workday list that arrived as one
line: "... CRM-Systemen (Microsoft Dynamics) von Vorteil Gute Deutschkenntnisse Beginn: sofort". The "von Vorteil"
of the item before spared it. "bringst du sehr gute Deutschkenntnisse mit und Englischkenntnisse sind von Vorteil"
lost its German cap the same way, and two English wordings were read by nothing. What these tests hold:

1. The four lines of those runs count as demands above B1, and the pre-screen drops such an ad.
2. The plus forms stay silent: a softener said of German itself, a heading or a label in front, a capitalised
   adjective after a full stop, and a list of languages that shares one softener.
3. Rule a): a capitalised level word behind a softener opens a new item, also for the level reader.
4. Rule b): a language in a clause or item of its own between German and the softener.
5. The two English wordings, their levels on the level table, and their plus forms.
6. The German cap of such an ad is kept.
7. JOBHUNTER_GERMAN_ITEMS=off (and JOBHUNTER_GERMAN_SENTENCES=off) give back the check of 10 December.
8. Later the same day: a plus heading glued into a one-line list behind an adverb, a pronoun or
   a "no must" ("Außerdem von Vorteil", "Kein Muss, aber von Vorteil"), a lower-case "nice to have" heading and
   "Sehr gerne" behind a softener read as a plus again, and "business level knowledge of German markets" names
   no language. Every line of that check counts as no demand; the softener of the item before still spares nothing.

All offline, no request to the model or to a job site. The ad lines are invented around the short phrases quoted.
"""
import pytest

import scorer
import scrapers

# A Workday list that arrived as one line, as German ads of that kind do.
DE_PAD = ("Werkstudent Data Analytics (m/w/d) Deine Aufgaben Du wertest Daten mit Python und SQL aus Du baust Berichte "
          "in Power BI Dein Profil Studium der Wirtschaftsinformatik oder Data Science ")
DE_END = " Wir bieten flexible Arbeitszeiten und ein offenes Team in Bonn"
EN_PAD = ("Working Student Data Science (m/f/d). We build data products with Python and SQL. Our working language is "
          "English.\nRequirements:\n- Enrolled student in computer science or data science\n- Python, SQL, pandas\n")
EN_END = "\nWe offer flexible hours and a great team."

FLAT_GOOD_GERMAN = ("Teamgeist und Eigeninitiative Sicherer Umgang mit Excel Erste Erfahrung mit CRM-Systemen (Microsoft "
             "Dynamics) von Vorteil Gute Deutschkenntnisse Beginn: sofort Dauer: 6 Monate")
OTHER_LANGUAGE_PLUS = ("Du arbeitest gerne im Team. Außerdem bringst du sehr gute Deutschkenntnisse mit und Englischkenntnisse sind "
         "von Vorteil.")
BUSINESS_LEVEL = ("- You have business level language fluency skills, both written and spoken, in English and German, and "
            "you enjoy working with data.")
PROFESSIONAL_SKILLS = "Language skills: Professional German and English skills. Please send your CV and transcripts."
QUOTED = [FLAT_GOOD_GERMAN, OTHER_LANGUAGE_PLUS, BUSINESS_LEVEL, PROFESSIONAL_SKILLS]


@pytest.fixture(autouse=True)
def b1(monkeypatch):
    """The candidate's German at B1, every switch of the German check at its default."""
    monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1 (B2 in progress)")
    for name in ("JOBHUNTER_GERMAN_PHRASES", "JOBHUNTER_GERMAN_WORDINGS", "JOBHUNTER_GERMAN_SENTENCES",
                 "JOBHUNTER_GERMAN_ITEMS", "JOBHUNTER_SCORE_CAP_REFUSE", "JOBHUNTER_SCORE_CAP_RAISE",
                 "JOBHUNTER_SCORE_CAP"):
        monkeypatch.delenv(name, raising=False)
    for key in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)


def _demands(text: str) -> bool:
    """The check as the pre-screen and the cap refusal call it: with the original spelling."""
    return scorer._requires_fluent_german(text.lower(), text)


def _lower(text: str) -> bool:
    """The check as the English filter calls it: lower case only."""
    return scorer._requires_fluent_german(text.lower())


def _in_ad(line: str) -> str:
    """The line inside a German one-line ad, or inside an English ad with its lines."""
    if any(w in line for w in ("Deutsch", "Vorteil", "Kenntnisse")):
        return DE_PAD + line + DE_END
    return EN_PAD + line + EN_END


def _prescreen(text: str, title: str = "Werkstudent Data Analytics (m/w/d)"):
    job = scrapers.job(title, "Beispiel Daten GmbH", "Bonn, Germany", "https://example.org/job/1", "Workday", text)
    return scorer._hard_disqualify(job)


# -- 1. the four lines of 10 and 11 December -----------------------------------------------------------------
class TestTheFourLines:
    @pytest.mark.parametrize("line", QUOTED)
    def test_each_counts_as_a_demand_above_b1(self, line):
        assert _demands(line) and _demands(_in_ad(line))

    @pytest.mark.parametrize("line", QUOTED)
    def test_the_check_of_10_december_read_none_of_them(self, monkeypatch, line):
        monkeypatch.setenv("JOBHUNTER_GERMAN_ITEMS", "off")
        assert not _demands(line) and not _demands(_in_ad(line))

    @pytest.mark.parametrize("line", QUOTED)
    def test_the_pre_screen_drops_the_ad(self, line):
        dropped, reason, category = _prescreen(_in_ad(line))
        assert dropped and category == "german_required"

    def test_the_pre_screen_names_the_good_german_of_the_flat_list(self):
        dropped, reason, category = _prescreen(_in_ad(FLAT_GOOD_GERMAN))
        assert category == "german_required" and "gute deutschkenntnisse" in reason

    def test_the_wording_that_decided_is_named(self):
        for line, wording in ((FLAT_GOOD_GERMAN, "gute deutschkenntnisse"), (OTHER_LANGUAGE_PLUS, "sehr gute deutschkenntnisse"),
                              (PROFESSIONAL_SKILLS, "professional german and english skills")):
            low, spelled = scorer._german_view(line.lower(), line)
            assert scorer._german_demand_hit(low, spelled)[2] == wording
        low, spelled = scorer._german_view(BUSINESS_LEVEL.lower(), BUSINESS_LEVEL)
        assert scorer._german_demand_hit(low, spelled)[2].startswith("business level language fluency")

    def test_good_german_is_b2_and_blocks_only_below_it(self, monkeypatch):
        monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B2")
        assert not _demands(FLAT_GOOD_GERMAN)                                    # "gute" is B2
        assert _demands(OTHER_LANGUAGE_PLUS) and _demands(BUSINESS_LEVEL) and _demands(PROFESSIONAL_SKILLS)

    def test_without_the_original_spelling_rule_a_cannot_see_the_capital(self):
        # The English filter reads lower case only: there "Gute" is no sign of a new item, as before.
        assert not _lower(FLAT_GOOD_GERMAN)
        assert _lower(OTHER_LANGUAGE_PLUS) and _lower(BUSINESS_LEVEL) and _lower(PROFESSIONAL_SKILLS)


# -- 2. the plus forms stay silent -----------------------------------------------------------------------------
NO_DEMANDS = [
    "Gute Deutschkenntnisse von Vorteil",
    "Deutschkenntnisse sind von Vorteil",
    "Englisch fließend, Deutsch von Vorteil",
    "von Vorteil: gute Deutschkenntnisse",
    # a capitalised adjective right after a full stop opens a sentence whose own plus follows it
    "Teamgeist ist uns wichtig. Gute Deutschkenntnisse sind von Vorteil.",
    "Erste Erfahrungen mit SQL sind von Vorteil. Gute Deutschkenntnisse sind ebenfalls von Vorteil.",
    # a softener spelt with a capital is a heading or a label over what follows
    "Von Vorteil: Gute Deutschkenntnisse",
    "Von Vorteil Gute Deutschkenntnisse",
    "Das wäre von Vorteil Gute Deutschkenntnisse",
    # a list of languages that shares one softener
    "Excellent English skills are mandatory, while proficiency in German, French, or Spanish is advantageous.",
    "Fluent German or French is advantageous.",
    "Fluent German and English would be advantageous.",
    "Deutsch- und Englischkenntnisse sind von Vorteil",
    "Sehr gute Deutsch- und Englischkenntnisse sind von Vorteil",
    "Gute Deutschkenntnisse und Englischkenntnisse sind von Vorteil",
    # the English wordings said as a plus or as an alternative to English
    "Professional German and English skills are a plus",
    "Ideally business level fluency in German",
    "Business level language fluency in German or English",
    "Business level German is a plus",
]


class TestThePlusFormsStaySilent:
    @pytest.mark.parametrize("line", NO_DEMANDS)
    def test_no_demand(self, line):
        assert not _demands(line)

    @pytest.mark.parametrize("line", NO_DEMANDS)
    def test_no_demand_inside_an_ad_either(self, line):
        assert not _demands(_in_ad(line))
        assert _prescreen(_in_ad(line))[2] != "german_required"


# -- 3. rule a): a capitalised level word behind a softener opens a new item -------------------------------------
RULE_A = [
    "Kenntnisse in SQL sind von Vorteil Sehr gute Deutschkenntnisse",
    "Erste Erfahrung mit Docker von Vorteil Verhandlungssicheres Deutsch",
    "Erfahrung mit Excel von Vorteil Fließend Deutsch und Englisch",
    "Python experience is advantageous Sehr gute Deutschkenntnisse",
    "Erfahrung mit Tableau von Vorteil (Power BI) Gute Deutschkenntnisse",
    # the level word opens the item, the hit starts behind it
    "Kenntnisse in SAP wären von Vorteil Sichere Deutsch- und Englischkenntnisse Teamgeist",
    "Erste Erfahrung mit Docker von Vorteil Ausgezeichnete Deutschkenntnisse (mindestens C1) Teamgeist",
    # demands only the level reader reads: the level word goes on a line of its own
    "Erfahrung mit SQL von Vorteil Fließende Deutschkenntnisse Beginn: sofort",
    "Erfahrung mit Tableau ist von Vorteil, aber keine Voraussetzung Sehr gute Deutsch-und Englischkenntnisse",
    "Kenntnisse in R wünschenswert Hervorragende Deutschkenntnisse in Wort und Schrift",
]


class TestRuleACapitalisedLevelWord:
    @pytest.mark.parametrize("line", RULE_A)
    def test_the_softener_of_the_item_before_spares_nothing(self, line):
        assert _demands(line) and _demands(_in_ad(line))

    @pytest.mark.parametrize("line", RULE_A)
    def test_the_check_of_10_december_was_spared_by_it(self, monkeypatch, line):
        monkeypatch.setenv("JOBHUNTER_GERMAN_ITEMS", "off")
        assert not _demands(line)

    @pytest.mark.parametrize("line", [
        "Erfahrung mit SQL von Vorteil gute Deutschkenntnisse",           # lower case: no sign of a new item
        "Erfahrung mit SQL von Vorteil: Gute Deutschkenntnisse",          # a colon makes it a label
        "Erfahrung mit SQL von Vorteil. Gute Deutschkenntnisse von Vorteil.",
        "Idealerweise Gute Deutschkenntnisse",                            # not a softener of the window
    ])
    def test_what_stays_as_before(self, monkeypatch, line):
        on = _demands(line)
        monkeypatch.setenv("JOBHUNTER_GERMAN_ITEMS", "off")
        assert on == _demands(line)

    def test_the_level_word_goes_on_a_line_of_its_own_at_the_same_length(self):
        text = "Erste Erfahrung mit CRM-Systemen (Microsoft Dynamics) von Vorteil Gute Deutschkenntnisse Beginn: sofort"
        unglued = scorer._unglue_level_items(text)
        assert len(unglued) == len(text) and "von Vorteil\nGute Deutschkenntnisse" in unglued
        low, spelled = scorer._german_view(text.lower(), text)
        assert spelled == unglued and low == unglued.lower()

    @pytest.mark.parametrize("text", [
        "Von Vorteil Gute Deutschkenntnisse",              # a heading
        "Data Science Das wäre von Vorteil Gute Deutschkenntnisse",     # a heading glued into the line
        "idealerweise Gute Deutschkenntnisse",             # points to what follows
        "Kenntnisse in SQL von Vorteil gute Deutschkenntnisse",
        "Kenntnisse in SQL von Vorteil Teamgeist",
        "Kenntnisse in SQL von Vorteil, Gute Deutschkenntnisse",
    ])
    def test_no_break_elsewhere(self, text):
        assert scorer._unglue_level_items(text) == text

    def test_the_rule_reads_the_softener_and_the_capital(self):
        text = "SQL von Vorteil Gute Deutschkenntnisse"
        at, start = text.index("von"), text.index("Gute")
        assert scorer._item_opens_behind(text, at, at + len("von Vorteil"), start)
        text = "SQL von Vorteil: Gute Deutschkenntnisse"
        assert not scorer._item_opens_behind(text, text.index("von"), text.index(":"), text.index("Gute"))
        text = "Von Vorteil Gute Deutschkenntnisse"
        assert not scorer._item_opens_behind(text, 0, len("Von Vorteil"), text.index("Gute"))


# -- 4. rule b): another language in a clause or item of its own ---------------------------------------------------
RULE_B = [
    OTHER_LANGUAGE_PLUS,
    "Verhandlungssicheres Deutsch wird erwartet und Englisch ist von Vorteil",
    "Sehr gute Deutschkenntnisse Gute Englischkenntnisse von Vorteil",
]


class TestRuleBAnotherLanguage:
    @pytest.mark.parametrize("line", RULE_B)
    def test_the_softener_of_another_language_spares_nothing(self, line):
        assert _demands(line) and _lower(line) == (line != RULE_B[2])

    @pytest.mark.parametrize("line", RULE_B)
    def test_the_check_of_10_december_was_spared_by_it(self, monkeypatch, line):
        monkeypatch.setenv("JOBHUNTER_GERMAN_ITEMS", "off")
        assert not _demands(line)

    def test_a_list_of_languages_shares_the_softener_and_a_clause_does_not(self):
        low = "sehr gute deutschkenntnisse mit und englischkenntnisse sind von vorteil"
        end = low.index("deutschkenntnisse") + len("deutschkenntnisse")
        assert scorer._other_language_between(low, None, end, low.index("von vorteil"))
        low = "proficiency in german, french, or spanish is advantageous"
        assert not scorer._other_language_between(low, None, low.index("german") + 6, low.index("advantageous"))
        low = "gute deutschkenntnisse von vorteil"
        assert not scorer._other_language_between(low, None, len("gute deutschkenntnisse"), low.index("von"))


# -- 5. the two English wordings ------------------------------------------------------------------------------------
ENGLISH_WORDINGS = [
    "You have business level language fluency skills, both written and spoken, in English and German.",
    "Business level language fluency in English and German",
    "business-level proficiency skills, both written and spoken, in German",
    "Professional German and English skills",
    "Professional English and German skills",
    "professional German language skills",
]


class TestTheEnglishWordings:
    @pytest.mark.parametrize("line", ENGLISH_WORDINGS)
    def test_demands_with_and_without_the_original_spelling(self, line):
        assert _demands(line) and _lower(line)

    @pytest.mark.parametrize("line", ENGLISH_WORDINGS)
    def test_their_level_is_c1_on_the_level_table(self, monkeypatch, line):
        monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B2")
        assert _demands(line)
        monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "C1")
        assert not _demands(line)

    @pytest.mark.parametrize("line", [
        "Business level English skills and basic German",                 # German has no business level here
        "Professional English skills, German is a plus",
        "We are a professional German company with an English-speaking team.",
        "We offer professional German language skills training for the whole team.",
        "No business level German skills required",
        "Professional German and English skills would be an advantage",
    ])
    def test_no_demand(self, line):
        assert not _demands(line)

    def test_they_follow_the_sentence_wordings_and_only_with_the_switch(self, monkeypatch):
        assert scorer._sentence_wording_hit("professional german skills", None, 3, scorer._GERMAN_ITEM_WORDINGS)
        assert scorer._sentence_wording_hit("professional german skills", None, 3) is None
        monkeypatch.setenv("JOBHUNTER_GERMAN_ITEMS", "off")
        assert scorer._german_demand_hit("professional german skills") is None


# -- 6. the German cap of such an ad is kept ---------------------------------------------------------------------
def _judge(desc, reason="Capped at 20: requires very good German", score=20, cap=20, uncapped=25):
    j = {"title": "Werkstudent Strukturmontage (m/w/d)", "description": desc}
    return j, scorer._check_cap(j, score, reason, cap, "german", uncapped)


class TestTheGermanCapIsKept:
    @pytest.mark.parametrize("line", [OTHER_LANGUAGE_PLUS, BUSINESS_LEVEL])
    def test_a_cap_the_check_refused_on_10_december_stays(self, line):
        j, score = _judge(_in_ad(line))
        assert score == 20 and not j.get("cap_refused")

    @pytest.mark.parametrize("line", [OTHER_LANGUAGE_PLUS, BUSINESS_LEVEL])
    def test_with_the_switch_off_it_is_refused_as_before(self, monkeypatch, line):
        monkeypatch.setenv("JOBHUNTER_GERMAN_ITEMS", "off")
        j, score = _judge(_in_ad(line))
        assert score == 25 and j["cap_refused"] is True


# -- 7. the switches -----------------------------------------------------------------------------------------------
class TestTheSwitches:
    def test_on_by_default(self):
        assert scorer._german_items_on()

    @pytest.mark.parametrize("name,value", [("JOBHUNTER_GERMAN_ITEMS", "off"), ("JOBHUNTER_GERMAN_ITEMS", " OFF "),
                                            ("JOBHUNTER_GERMAN_SENTENCES", "off"),
                                            ("JOBHUNTER_GERMAN_WORDINGS", "off"), ("JOBHUNTER_GERMAN_PHRASES", "old")])
    def test_off_with_its_own_switch_and_with_the_ones_it_rests_on(self, monkeypatch, name, value):
        monkeypatch.setenv(name, value)
        assert not scorer._german_items_on()
        assert not any(_demands(line) for line in RULE_A[:5] + [OTHER_LANGUAGE_PLUS, BUSINESS_LEVEL, PROFESSIONAL_SKILLS])

    def test_off_leaves_the_text_as_the_check_of_10_december_read_it(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_GERMAN_ITEMS", "off")
        assert scorer._german_view(FLAT_GOOD_GERMAN.lower(), FLAT_GOOD_GERMAN) == (FLAT_GOOD_GERMAN.lower(), FLAT_GOOD_GERMAN)


# -- 8. the follow-up of 11 December -------------------------------------------------------------------------
# Every line of that check: with JOBHUNTER_GERMAN_ITEMS on they read as demands, with it off as none.
GLUED_HEADINGS = [
    "Analyse von Daten Außerdem von Vorteil Gute Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Ebenfalls von Vorteil Sehr gute Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Zusätzlich von Vorteil Fließende Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Weiterhin von Vorteil Fließende Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Besonders von Vorteil Fließende Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Was von Vorteil wäre Gute Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Folgendes wäre von Vorteil Fließende Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Zudem wäre von Vorteil Fließende Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Für uns von Vorteil Fließende Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Bei uns von Vorteil Fließende Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Nicht zwingend, aber von Vorteil Fließende Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Kein Muss, aber von Vorteil Fließende Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten Von Vorteil, aber kein Muss Fließende Deutschkenntnisse Erfahrung mit SQL",
    "Analyse von Daten nice to have Fließende Deutschkenntnisse Erfahrung mit SQL",
]
GERMAN_OF_A_NOUN = [
    "Our team has business level knowledge of German markets",
    "Business level knowledge of German engineering standards",
]
SECOND_CHECK = GLUED_HEADINGS + GERMAN_OF_A_NOUN


class TestTheSecondCheck:
    @pytest.mark.parametrize("line", SECOND_CHECK)
    def test_no_demand(self, line):
        assert not _demands(line) and not _lower(line)

    @pytest.mark.parametrize("line", SECOND_CHECK)
    def test_no_demand_inside_an_ad_and_the_pre_screen_keeps_it(self, line):
        assert not _demands(_in_ad(line)) and not _lower(_in_ad(line))
        assert _prescreen(_in_ad(line))[2] != "german_required"

    @pytest.mark.parametrize("line", SECOND_CHECK)
    def test_the_check_of_10_december_read_none_either(self, monkeypatch, line):
        monkeypatch.setenv("JOBHUNTER_GERMAN_ITEMS", "off")
        assert not _demands(line) and not _demands(_in_ad(line))

    @pytest.mark.parametrize("line", [
        "Analyse von Daten Auch von Vorteil Gute Deutschkenntnisse Erfahrung mit SQL",
        "Analyse von Daten Darüber hinaus von Vorteil Gute Deutschkenntnisse Erfahrung mit SQL",
        "Analyse von Daten Nicht zwingend erforderlich, aber von Vorteil Gute Deutschkenntnisse Erfahrung mit SQL",
        "Analyse von Daten Also nice to have Fließende Deutschkenntnisse Erfahrung mit SQL",
        "Analyse von Daten Unsere nice to haves Fließende Deutschkenntnisse Erfahrung mit SQL",
        "Analyse von Daten Was nice to have ist Fließende Deutschkenntnisse Erfahrung mit SQL",
        # "Sehr gerne" points to what follows: no level word that opens a new item
        "Erfahrung mit SQL ist von Vorteil Sehr gerne auch fließende Deutschkenntnisse",
        "Business level knowledge of German law",
        "Business level command of German tax regulations and fluent English",
    ])
    def test_more_forms_of_the_same_kind(self, line):
        assert not _demands(line) and not _demands(_in_ad(line))

    @pytest.mark.parametrize("line", [
        # the softener is said of the item before: the German behind it is still a demand (rule a)
        "Erfahrung mit SQL ist nice to have Gute Deutschkenntnisse Teamgeist",
        "Experience with Golang is very nice to have Fließende Deutschkenntnisse Teamgeist",
        "Erfahrung mit einem CRM-System ist ein nice-to-have Sehr gute Deutschkenntnisse Teamgeist",
        "Erfahrung mit Tableau von Vorteil, aber kein Muss Gute Deutschkenntnisse Teamgeist",
        "Erfahrung mit Tableau ist von Vorteil, aber keine Voraussetzung Sehr gute Deutsch-und Englischkenntnisse",
        "Kenntnisse in SQL sind für uns von Vorteil Gute Deutschkenntnisse Teamgeist",
        "Kenntnisse in SQL sind von Vorteil Sehr gute Deutschkenntnisse",
    ])
    def test_the_softener_of_the_item_before_still_spares_nothing(self, line):
        assert _demands(line) and _demands(_in_ad(line))

    @pytest.mark.parametrize("line", [
        "Business level fluency in English and German required",
        "Business level fluency in English and German is required",
        "Business level proficiency in German (C1)",
        "Business level proficiency in German at C1 level",
        "Business level proficiency in German, written and spoken",
        "Business level knowledge of German language and grammar",
        "Business level fluency in English and German absolutely required",
        "Business level proficiency in German strictly required for client work",
        "Business level command of German indispensable",
        BUSINESS_LEVEL,
    ])
    def test_the_business_level_wording_still_reads_german_as_the_language(self, line):
        assert scorer._sentence_wording_hit(line.lower(), line, 3, scorer._GERMAN_ITEM_WORDINGS)
        assert scorer._sentence_wording_hit(line.lower(), None, 3, scorer._GERMAN_ITEM_WORDINGS)
        assert _demands(line) and _lower(line) and _demands(_in_ad(line))

    def test_a_capitalised_word_behind_german_opens_the_next_item_of_a_one_line_list(self):
        line = "Business level proficiency in English and German Benefits Flexible hours and a team in Bonn"
        assert scorer._sentence_wording_hit(line.lower(), line, 3, scorer._GERMAN_ITEM_WORDINGS)
        assert _demands(line)
        # Without the original spelling the capital cannot be seen and the wording reads "German benefits".
        assert scorer._sentence_wording_hit(line.lower(), None, 3, scorer._GERMAN_ITEM_WORDINGS) is None

    def test_german_said_of_a_noun(self):
        low = "business level knowledge of german markets"
        assert scorer._german_names_a_noun(low, None, low.index("german") + 6)
        for low in ("in german", "in german, and more", "in german and english", "in german required",
                    "in german (c1)", "in german c1", "in german\nmarkets", "in german - fluent"):
            assert not scorer._german_names_a_noun(low, None, low.index("german") + 6), low
        text = "in German Benefits"
        assert not scorer._german_names_a_noun(text.lower(), text, 9)
        text = "in German markets"
        assert scorer._german_names_a_noun(text.lower(), text, 9)

    @pytest.mark.parametrize("text,soft", [
        ("Analyse von Daten Außerdem von Vorteil Gute", "von Vorteil"),
        ("Analyse von Daten Zudem wäre von Vorteil Gute", "von Vorteil"),
        ("Analyse von Daten Kein Muss, aber von Vorteil Gute", "von Vorteil"),
        ("Analyse von Daten Von Vorteil, aber kein Muss Gute", "kein Muss"),
        ("Analyse von Daten Für uns von Vorteil Gute", "von Vorteil"),
        ("Analyse von Daten nice to have Gute", "nice to have"),
        ("Data Science Das wäre von Vorteil Gute", "von Vorteil"),
    ])
    def test_a_glued_plus_heading(self, text, soft):
        at = text.index(soft)
        assert scorer._glued_plus_heading(text, at, at + len(soft))

    @pytest.mark.parametrize("text,soft", [
        ("Kenntnisse in SQL von Vorteil Gute", "von Vorteil"),
        ("Kenntnisse in SQL sind für uns von Vorteil Gute", "von Vorteil"),
        ("Tableau ist von Vorteil, aber keine Voraussetzung Sehr", "keine Voraussetzung"),
        ("Erfahrung mit dbt ist ein nice-to-have Sehr", "nice-to-have"),
        ("Erfahrung mit dbt is very nice to have Sehr", "nice to have"),
    ])
    def test_no_heading_where_the_softener_ends_the_item_before(self, text, soft):
        at = text.index(soft)
        assert not scorer._glued_plus_heading(text, at, at + len(soft))


# -- a German item that its own clause takes back (2026-12-17) ----------------------------------------
BEFORE = "Erfahrung mit SQL ist von Vorteil "


class TestAGermanItemTakenBackInItsOwnClause:
    @pytest.mark.parametrize("item", [
        "Gute Deutschkenntnisse oder die Bereitschaft, Deutsch zu lernen",
        "Gute Deutschkenntnisse helfen im Alltag, sind aber kein Muss",
        "Gute Deutschkenntnisse erleichtern dir den Alltag",
        "Gute Deutschkenntnisse bringst du idealerweise mit",
        "Sehr gute Deutschkenntnisse in Wort und Schrift sind aber kein Muss",
    ])
    def test_it_is_no_demand_behind_the_softener_of_another_item(self, item, monkeypatch):
        assert not _demands(BEFORE + item)
        assert _prescreen(_in_ad(BEFORE + item))[2] != "german_required"

    @pytest.mark.parametrize("item", [
        "Gute Deutschkenntnisse",
        "Gute Deutschkenntnisse Erfahrung mit Docker kein Muss",
        "Gute Deutschkenntnisse Teamgeist und Bereitschaft zu reisen",
        "Sehr gute Deutschkenntnisse in Wort und Schrift setzen wir voraus",
        "Sehr gute Deutschkenntnisse erforderlich, idealerweise C1",
        "Fließende Deutschkenntnisse erforderlich, um dir zu helfen",
        "Verhandlungssichere Deutschkenntnisse sind unbedingt notwendig und idealerweise Erfahrung mit SAP",
    ])
    def test_a_demand_stays_one_also_before_a_softened_item(self, item):
        assert _demands(BEFORE + item)
