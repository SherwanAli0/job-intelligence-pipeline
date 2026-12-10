"""German demands that reached emails from 4 to 9 December 2026, and a refused German cap.

The check of 9 December found 8 of 153 emailed jobs asking for German above B1.
The German check missed them in two ways: a heading glued to the line before it
in a list that arrived as one line ("... (both min. C1) Nice-to-haves First ...")
was read as a plus said of German, and wordings with the level in a verb
sentence, behind "speaking" or far along German's sentence were known to no
reading. And when the code refused the model's German cap it took the model's
score without the cap: one job went from 20 to 78 and was emailed, although the
model's own reason quoted the ad's "both min. C1". What these tests hold:

1. The demands of the emailed ads count (shortened, generic), the plus wordings
   stay silent, and so does an English ad without a German line.
2. A plus heading glued after a line opens the next item; a plus word joined to
   the line ("is a Plus") or ending the text stays a plus.
3. The sentence wordings: their level must be above the candidate's, a plus word
   in their clause sets them aside, and the softener window ends at the sentence.
4. The pre-screen drops such an ad and names the level.
5. A refused German cap never raises the score when the reason quotes a German
   level above the candidate's that the ad states; a level the ad does not state
   (the model's mistake) or one the ad calls a plus still lets the cap be refused.
6. A score without the cap above 100 is never used.
7. JOBHUNTER_GERMAN_SENTENCES=off and JOBHUNTER_SCORE_CAP_RAISE=old give back the
   check and the raise of before.

All offline, no request to the model or to a job site.
"""
import pytest

import scorer
import scrapers


@pytest.fixture(autouse=True)
def b1(monkeypatch):
    """The candidate's German at B1, as the other German-check tests set it (the example profile says A2)."""
    monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1 (B2 in progress)")
    for name in ("JOBHUNTER_GERMAN_PHRASES", "JOBHUNTER_GERMAN_WORDINGS", "JOBHUNTER_GERMAN_SENTENCES",
                 "JOBHUNTER_SCORE_CAP_REFUSE", "JOBHUNTER_SCORE_CAP_RAISE", "JOBHUNTER_SCORE_CAP"):
        monkeypatch.delenv(name, raising=False)
    for key in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)


def _spelled(text: str) -> bool:
    """The check as the pre-screen and the cap refusal call it: with the original spelling."""
    return scorer._requires_fluent_german(text.lower(), text)


def _lower(text: str) -> bool:
    """The check as the English filter calls it: lower case only."""
    return scorer._requires_fluent_german(text.lower())


# -- 1. the demands of the emailed ads, and the plus wordings ------------------------------------------
GLUED = [
    # a section heading glued AFTER the line must not soften the line before it
    "Very good English and German skills (both min. C1) Nice-to-haves First experience with process automation tools",
    "excellent spoken and written German language skills Beneficial are First practical experience in communications",
]
DEMANDS = [
    "GERMAN speaking - Professional proficiency minimum.",
    "Auf Deutsch kommunizierst du sicher, auf Englisch kannst du dich verständigen.",
    "Sehr gute Deutschkenntnisse auf Anwendungsniveau (mindestens B2)",
    # directly after a sentence that ends "... sind ein Plus", with a stop and in a list without one
    "Erste Erfahrungen mit Tableau sind ein Plus. Deutsch und Englisch nutzt du sicher im beruflichen Alltag",
    "Erste Erfahrungen mit Tableau sind ein Plus Deutsch und Englisch nutzt du sicher im beruflichen Alltag",
    "Du schreibst klar auf Deutsch und fühlst dich auf Englisch sicher.",
    "Strong German and English communication skills",
    # a minimum level further along German's item than the level reading looks
    "Deutschkenntnisse auf dem Niveau selbstständiger Sprachverwendung (mindestens B2)",
    "Sehr gute Kenntnisse in deutscher (mind. B2 Level) und englischer Sprache",
    "Du bringst sowohl in Deutsch als auch in Englisch Kenntnisse auf mindestens C1-Niveau mit.",
]
NO_DEMANDS = [
    "German is a plus",
    "German is a plus, but not a requirement",
    "Excellent German is a big plus",
    "Deutschkenntnisse sind von Vorteil",
    "gute Deutschkenntnisse sind wünschenswert",
    "Deutsch, B1 oder C1",
    "verhandlungssicheres Englisch oder Deutsch",
    "You build data pipelines in Python and SQL with an international team. Enrolled students welcome. "
    "Our working language is English.",
]


class TestTheEmailedDemands:
    @pytest.mark.parametrize("text", GLUED)
    def test_a_glued_heading_does_not_soften_the_line_before_it(self, text):
        assert _spelled(text)

    @pytest.mark.parametrize("text", DEMANDS)
    def test_the_demand_counts_with_and_without_the_original_spelling(self, text):
        if "sind ein Plus Deutsch" in text:
            # without a stop, only the capital letter shows where the item with the plus ended
            assert _spelled(text) and not _lower(text)
        else:
            assert _spelled(text) and _lower(text)

    @pytest.mark.parametrize("text", NO_DEMANDS)
    def test_a_plus_or_a_level_at_most_b1_stays_silent(self, text):
        assert not _spelled(text) and not _lower(text)

    @pytest.mark.parametrize("text", GLUED + DEMANDS)
    def test_the_old_check_missed_most_of_them_and_the_switch_brings_it_back(self, monkeypatch, text):
        monkeypatch.setenv("JOBHUNTER_GERMAN_SENTENCES", "off")
        known = {"Sehr gute Deutschkenntnisse auf Anwendungsniveau (mindestens B2)",
                 "Strong German and English communication skills"}
        assert _spelled(text) == (text in known)


# -- 2. glued headings ------------------------------------------------------------------------------------
class TestGluedHeadings:
    @pytest.mark.parametrize("text", [
        "Excellent German Nice-to-haves: SAP",
        "You speak German fluently Bonus: Python",
        "Fluent German Preferred Qualifications: SAP",
        "Good written and spoken German and English Nice-to-have Skills: Docker",
    ])
    def test_a_capitalised_plus_word_followed_by_more_capitalised_text_opens_the_next_item(self, text):
        assert _spelled(text)

    @pytest.mark.parametrize("text", [
        "Fluent German is a Plus Experience with SQL",       # joined to the line by "is a"
        "Very good German skills Nice to have",              # ends the text
        "Deutschkenntnisse Wünschenswert",
        "Fluent English. German Nice to have",
        "German language skills are a plus Strong analytical skills",
        "Great team player Excellent communication skills in English Plus: German",
    ])
    def test_a_plus_said_of_the_line_stays_a_plus(self, text):
        assert not _spelled(text)

    def test_the_text_keeps_its_length(self):
        text = "Very good English and German skills (both min. C1) Nice-to-haves First experience"
        unglued = scorer._unglue_soft_headings(text)
        assert len(unglued) == len(text) and "(both min. C1)\nNice-to-haves First" in unglued


# -- 3. the sentence wordings ------------------------------------------------------------------------------
class TestTheSentenceWordings:
    @pytest.mark.parametrize("text", [
        "In Deutsch und Englisch bewegst du dich sicher",
        "Du kommunizierst klar und strukturiert auf Deutsch und Englisch",
        "Du drückst dich gut auf Deutsch aus",
        "Deutsch beherrschst du gut",
        "Deutsch sprichst du fließend.",
        "Deutsch sprichst du sicher, Englischkenntnisse sind ein Plus",
        "German speaking: native",
        "German language skills at least C1",
    ])
    def test_demands(self, text):
        assert _spelled(text)

    @pytest.mark.parametrize("text", [
        "Idealerweise schreibst du klar auf Deutsch",
        "Deutsch sprichst du sicher - das ist ein Plus",
        "Auf Englisch kommunizierst du sicher, Deutsch ist von Vorteil",
        "Englisch sprichst du fließend, Deutsch ist ein Plus",
        "Auf Deutsch kannst du dich verständigen",
        "German speaking: fluent English required",
        "German-speaking, fluent in English",
        "German speaking customers - fluent English",
        "We serve the German-speaking market from Berlin.",
        "Deutschkenntnisse sind von Vorteil (mindestens B2)",
        "Deutsch von Vorteil, Englisch mindestens C1",
        "Deutsch (mindestens B2) ist ein Plus",
        "Deutsch oder Englisch auf Anwendungsniveau (mindestens B2)",
        "Deutsch und Englisch: Englisch mindestens C1, Deutsch B1",
        "German skills at a minimum level B1",
    ])
    def test_no_demands(self, text):
        assert not _spelled(text)

    def test_good_german_is_b2_and_blocks_only_below_it(self, monkeypatch):
        text = "Auf Deutsch kommunizierst du gut"
        assert _spelled(text)
        monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B2")
        assert not _spelled(text)
        assert _spelled("Auf Deutsch kommunizierst du sicher")             # C1 still blocks at B2

    def test_the_softener_window_ends_at_the_sentence(self):
        assert _spelled("Erste Erfahrungen mit Python sind von Vorteil. Deutsch und Englisch nutzt du sicher")
        assert not _spelled("Deutsch und Englisch nutzt du sicher, das ist von Vorteil")

    def test_the_wording_is_named_as_the_one_that_decided(self):
        text = "Auf Deutsch kommunizierst du sicher, auf Englisch kannst du dich verständigen."
        hit = scorer._german_demand_hit(text.lower(), text)
        assert hit and hit[2] == "auf deutsch kommunizierst du sicher"


# -- 4. the pre-screen ---------------------------------------------------------------------------------------
def _ad(title, desc, location="Dortmund, Germany"):
    return scrapers.job(title, "Acme GmbH", location, "https://example.org/job/1", "Greenhouse", desc)


class TestThePreScreen:
    def test_an_emailed_ad_of_that_kind_is_dropped_and_the_level_named(self):
        desc = ("Your profile: Degree in business informatics. Good communication skills Very good English and "
                "German skills (both min. C1) Nice-to-haves First experience with process automation tools")
        dq, reason, category = scorer._hard_disqualify(_ad("(Junior) Process Automation Manager (all genders)", desc))
        assert dq and category == "german_required"
        assert "C1" in reason or "c1" in reason

    def test_a_sentence_wording_drops_too(self):
        desc = ("Dein Profil: Studium der Informatik. Python und SQL. Auf Deutsch kommunizierst du sicher, auf "
                "Englisch kannst du dich verständigen.")
        dq, reason, category = scorer._hard_disqualify(_ad("Praktikant Produktentwicklung (m/w/d)", desc))
        assert dq and category == "german_required"

    def test_an_english_ad_with_german_as_a_plus_goes_on(self):
        desc = ("Working student data science. Python, SQL, pandas. Fluent English required, German is a plus. "
                "Enrolled student, 15-20 hours a week.")
        assert scorer._hard_disqualify(_ad("Working Student Data Science", desc, "Bonn, Germany"))[0] is False


# -- 5. a refused German cap and the reason's own words --------------------------------------------------------
# The German check reads "Very good English and German skills (both min. C1) Nice-to-haves ..." as a demand
# since this day; with the sentence reading switched off it reads it as a plus, as on 6 December, which is
# where the reason's quote decides.
C1_GLUED = ("Team player Very good English and German skills (both min. C1) Nice-to-haves "
            "First experience with process automation tools")
C1_REASON = ("Capped at 20: the role requires C1 German ('Very good English and German skills "
             "(both min. C1)'); the candidate is B1")


def _judge(desc, reason, score=20, cap=20, uncapped=78, kind="german", title="(Junior) Process Automation Manager"):
    j = {"title": title, "description": desc}
    return j, scorer._check_cap(j, score, reason, cap, kind, uncapped)


class TestARefusedGermanCap:
    def test_the_glued_c1_line_keeps_the_cap(self):
        j, score = _judge(C1_GLUED, C1_REASON)
        assert score == 20 and not j.get("cap_refused")

    def test_a_quoted_level_the_ad_states_keeps_the_cap_where_the_check_still_reads_a_plus(self, monkeypatch, capsys):
        monkeypatch.setenv("JOBHUNTER_GERMAN_SENTENCES", "off")
        assert not _spelled(C1_GLUED)                                    # the check of 6 December
        j, score = _judge(C1_GLUED, C1_REASON)
        assert score == 20 and not j.get("cap_refused")                     # not 78
        assert scorer.SCORE_CHECKS["cap_quote_kept"] == 1
        assert "German cap kept" in capsys.readouterr().out

    @pytest.mark.parametrize("desc,reason", [
        # the model's mistake the refusal exists for: the ad asks for English only
        ("Studium der Data Science. Python und R. Sehr gute Englischkenntnisse. Erfahrung ist ein Plus.",
         "Capped at 20: requires very good German (C1)"),
        # the ad calls German a plus
        ("Python and SQL. Fluent German is a big plus. Enrolled student.", "Capped at 20: requires fluent German"),
        # the level the reason quotes belongs to another language
        ("Fluent Mandarin Chinese (C1) required. German is a plus.", "Capped at 20: requires fluent Mandarin (C1)"),
        # German or English: English is enough
        ("Sprachen: verhandlungssicheres Deutsch oder Englisch. Python.",
         "Capped at 20: requires 'verhandlungssicheres Deutsch' (C1 German fluency)"),
    ])
    def test_otherwise_the_cap_is_refused_and_the_score_without_it_stands(self, desc, reason):
        j, score = _judge(desc, reason, uncapped=72)
        assert score == 72 and j["cap_refused"] is True
        assert scorer.SCORE_CHECKS["cap_quote_kept"] == 0

    def test_a_quoted_level_at_most_the_candidates_never_keeps_the_cap(self, monkeypatch):
        monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "C1")
        j, score = _judge(C1_GLUED, C1_REASON)
        assert score == 78 and j["cap_refused"] is True

    def test_the_old_raise_with_the_switch(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_GERMAN_SENTENCES", "off")
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP_RAISE", "old")
        j, score = _judge(C1_GLUED, C1_REASON)
        assert score == 78 and j["cap_refused"] is True

    @pytest.mark.parametrize("reason,ad,quoted", [
        ("requires professional proficiency in German", "GERMAN speaking - Professional proficiency minimum.",
         "professional proficiency"),
        ("Capped at 20: role requires C1 English and B2 German", "C1 English and B2 German required.", "B2"),
        ("Capped at 20: requires C1 German", "Deutschkenntnisse auf C1-Niveau erforderlich.", "C1"),
        ("Capped at 20: requires fluent German", "Fließende Deutschkenntnisse.", "fluent"),
        # the reason's level is its own reading: the ad states none
        ("Capped at 20: C1 German assumed from 'you communicate well in English and German'",
         "You communicate well in English and German.", ""),
    ])
    def test_which_level_the_reason_and_the_ad_share(self, reason, ad, quoted):
        assert scorer._quoted_german_level(reason, ad) == quoted


# -- 6. a score without the cap above 100 ---------------------------------------------------------------------
class TestAScoreWithoutTheCapAbove100:
    def test_it_is_never_used_for_a_refused_german_cap(self, capsys):
        j, score = _judge("Python and SQL. English is our working language.", "Capped at 20: German required",
                          score=82, uncapped=103)
        assert score == 82 and j["uncapped_score"] == 103 and j["cap_refused"] is True
        assert "above 100: not used" in capsys.readouterr().out

    def test_one_of_at_most_100_is_used(self):
        j, score = _judge("Python and SQL. English is our working language.", "Capped at 20: German required",
                          score=20, uncapped=100)
        assert score == 100
