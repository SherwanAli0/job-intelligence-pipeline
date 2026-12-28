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
import json
import re
from types import SimpleNamespace as NS

import pytest

import evidence
import main
import scorer
import scrapers
from answer_keys import keyed_entries, keyed_response


@pytest.fixture
def b1(monkeypatch):
    """A German level of B1, as the other German-check tests use (the example
    profile of the tests says A2)."""
    monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1 (B2 in progress)")


@pytest.fixture(autouse=True)
def _switches_at_their_defaults(monkeypatch):
    for name in ("JOBHUNTER_GERMAN_PHRASES", "JOBHUNTER_DOMAIN_TITLE", "JOBHUNTER_SCORE_CAP_REFUSE",
                 "JOBHUNTER_SCORE_CAP", "JOBHUNTER_SCORE_REASK", "DISABLE_BATCH_API"):
        monkeypatch.delenv(name, raising=False)
    # The caps on student jobs have their own tests (tests/test_fixes_1228_boards.py).
    monkeypatch.setenv("JOBHUNTER_STUDENT_CAPS", "off")
    monkeypatch.setattr(scorer.time, "sleep", lambda *_: None)
    monkeypatch.setattr(scorer, "_BATCH_POLL_SECONDS", 0)
    for key in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)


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
                     "Languages: English Level C1, German is a plus",
                     "German at C1 level is a plus",
                     "German (C1 level) preferred"):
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


# -- 1. the kind of a cap, and caps the code does not apply --------------------------------
def _ad(i=0, title=None, desc=None, location="Bonn"):
    """A job exactly as the scrapers deliver it (score 0 and an empty reason preset)."""
    return scrapers.job(title or f"Praktikum Data Science {i}", "Acme GmbH", location,
                        f"https://example.org/job/{i}", "Greenhouse",
                        desc or "Python, SQL and pandas. Enrolled student, English-speaking team.")


def _answer(entries):
    return NS(content=[NS(type="text", text=json.dumps({"scores": entries}))], stop_reason="end_turn",
              usage=None)


class _Model:
    """messages.create gives every request the answer `reply(titles)`, each verdict with
    the key of the job at its index (2026-12-09, answer_keys)."""

    def __init__(self, reply):
        self.calls = []
        outer = self

        class _Messages:
            @staticmethod
            def create(**kw):
                outer.calls.append(kw)
                return keyed_response(reply(re.findall(r"^\[\d+\] Title: (.*)$", kw["messages"][0]["content"], re.M)),
                                      kw)

        self.messages = _Messages()


def _judge(monkeypatch, job=None, **entry):
    """Score one job with one answer of the model; return the job."""
    j = job or _ad()
    model = _Model(lambda titles: _answer([dict({"index": 0}, **entry)]))
    monkeypatch.setattr(scorer, "client", model)
    scorer._score_batch([j])
    assert len(model.calls) == 1
    return j


# The four ads of the week whose German city the model held against them, as the
# new answer format would name it (the old answers had no kind).
PLACE_CAPS = [
    ("Praktikant Data & AI / Full Stack Development", "Mettlach", 15,
     "Capped at 15: on-site internship in Mettlach, not commutable from Bonn"),
    ("Project & Data Management Intern", "Bremen", 25, "Capped at 25: on-site in Bremen, far from Bonn"),
    ("Praktikum Informatik - Computer Vision", "Damme", 15, "Capped at 15: Damme is not commutable"),
    ("Werkstudent Virtuelles Labor für KI", "Sankt Augustin", 25,
     "Capped at 25: Sankt Augustin is not in the NRW commutable belt"),
]


class TestTheKindOfACap:
    def test_the_schema_offers_a_kind_from_a_fixed_list_and_a_score_without_the_cap(self):
        item = scorer._SCORE_SCHEMA["properties"]["scores"]["items"]
        assert item["properties"]["cap_kind"] == {"type": "string", "enum": list(scorer._CAP_KINDS)}
        assert item["properties"]["uncapped_score"] == {"type": "integer"}
        assert item["properties"]["cap"] == {"type": "integer"}            # as before
        # both new fields are optional; the key of the job is required since 2026-12-09
        assert item["required"] == ["key", "index", "score", "reason"]
        assert {"place", "german", "work_authorization", "domain", "experience", "other"} <= set(scorer._CAP_KINDS)

    def test_the_output_format_asks_for_both_and_names_every_kind(self):
        part = scorer._system_prompt("profile").split("OUTPUT FORMAT")[1]
        assert '"cap_kind"' in part and '"uncapped_score"' in part
        assert all(kind in part for kind in scorer._CAP_KINDS)
        assert "outside Germany" in part and "a place in Germany" in part
        # the earlier rules for "cap" are kept word for word
        assert 'Leave "cap" out when no cap applied' in part
        assert 'If your reason names a cap, "cap" MUST be set' in part

    @pytest.mark.parametrize("title,location,cap,reason", PLACE_CAPS)
    def test_a_place_cap_is_never_applied(self, monkeypatch, title, location, cap, reason):
        j = _judge(monkeypatch, _ad(title=title, location=location),
                   score=cap, reason=reason, cap=cap, cap_kind="place", uncapped_score=78)
        assert j["score"] == 78
        assert (j["cap"], j["cap_kind"], j["uncapped_score"], j["cap_refused"]) == (cap, "place", 78, True)
        assert j["_score_before_cap"] == cap                     # the model's own number, for the archive
        assert j["reason"].startswith(reason) and "place cap was not applied" in j["reason"]
        assert scorer.SCORE_CHECKS["cap_refused"] == 1 and scorer.SCORE_CHECKS["capped"] == 0

    def test_a_refused_cap_is_logged_with_the_job(self, monkeypatch, capsys):
        _judge(monkeypatch, _ad(title="Praktikum Informatik - Computer Vision", location="Damme"),
               score=15, reason="Capped at 15: Damme is not commutable", cap=15, cap_kind="place",
               uncapped_score=80)
        out = capsys.readouterr().out
        assert "place cap 15 not applied" in out and "15 -> 80" in out
        assert "Praktikum Informatik - Computer Vision" in out

    def test_a_place_cap_below_the_score_does_not_lower_it(self, monkeypatch):
        j = _judge(monkeypatch, score=60, reason="Tier 1, capped at 15 for Hamburg", cap=15,
                   cap_kind="place", uncapped_score=60)
        assert j["score"] == 60 and j["cap_refused"] is True
        assert "_score_before_cap" not in j

    @pytest.mark.parametrize("kind,cap", [
        ("work_authorization", 15), ("employment_form", 15), ("experience", 20), ("seniority", 20),
        ("degree", 20), ("domain", 20), ("off_target", 25), ("research", 35), ("stack", 35), ("other", 50),
    ])
    def test_every_other_kind_is_held_as_before(self, monkeypatch, kind, cap):
        j = _judge(monkeypatch, score=cap + 10, reason=f"Capped at {cap}", cap=cap, cap_kind=kind,
                   uncapped_score=cap + 30)
        assert (j["score"], j["cap"], j["cap_kind"], j["uncapped_score"]) == (cap, cap, kind, cap + 30)
        assert not j.get("cap_refused")
        assert scorer.SCORE_CHECKS["capped"] == 1 and scorer.SCORE_CHECKS["cap_refused"] == 0

    def test_a_role_abroad_is_held_as_work_authorization(self, monkeypatch):
        j = _judge(monkeypatch, _ad(title="Data Science Intern", location="Zürich, Switzerland"),
                   score=40, reason="Capped at 15: on-site in Zurich, outside Germany", cap=15,
                   cap_kind="work_authorization", uncapped_score=80)
        assert j["score"] == 15

    def test_the_switch_applies_every_cap_again(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP_REFUSE", "off")
        j = _judge(monkeypatch, score=45, reason="Capped at 15: Hamburg", cap=15, cap_kind="place",
                   uncapped_score=80)
        assert (j["score"], j["cap"], j["cap_kind"]) == (15, 15, "place")
        assert not j.get("cap_refused") and scorer.SCORE_CHECKS["cap_refused"] == 0


class TestIncompleteAndInconsistentAnswers:
    """Whatever an answer leaves out, nothing crashes and no good job is lowered."""

    def test_a_kind_without_a_cap_still_uses_the_score_without_it(self, monkeypatch):
        j = _judge(monkeypatch, score=30, reason="Bremen is far", cap_kind="place", uncapped_score=74)
        assert j["score"] == 74 and j["cap_refused"] is True and "cap" not in j

    def test_a_kind_without_a_cap_or_a_score_without_it_keeps_the_score(self, monkeypatch):
        j = _judge(monkeypatch, score=30, reason="Bremen is far", cap_kind="place")
        assert j["score"] == 30 and j["cap_refused"] is True
        assert scorer.SCORE_CHECKS["cap_refused"] == scorer.SCORE_CHECKS["cap_refused_kept"] == 1

    def test_a_place_cap_without_a_score_without_it_keeps_the_models_score(self, monkeypatch):
        j = _judge(monkeypatch, score=40, reason="Capped at 15: Hamburg", cap=15, cap_kind="place")
        assert j["score"] == 40                                  # not lowered to the cap it gave
        assert "_score_before_cap" not in j and "not applied" not in j["reason"]
        assert scorer.SCORE_CHECKS["cap_refused_kept"] == 1

    def test_a_score_without_the_cap_below_the_score_is_not_used(self, monkeypatch):
        j = _judge(monkeypatch, score=45, reason="Capped at 50: Bremen", cap=50, cap_kind="place",
                   uncapped_score=30)
        assert j["score"] == 45 and j["uncapped_score"] == 30
        assert scorer.SCORE_CHECKS["cap_refused_kept"] == 1

    def test_a_cap_without_a_kind_is_held_as_before_and_counted(self, monkeypatch):
        j = _judge(monkeypatch, score=45, reason="Capped at 20: C1 German", cap=20, uncapped_score=70)
        assert (j["score"], j["cap"]) == (20, 20) and "cap_kind" not in j
        assert scorer.SCORE_CHECKS["cap_no_kind"] == 1 and scorer.SCORE_CHECKS["capped"] == 1

    def test_a_kind_outside_the_list_is_held_like_a_cap_without_a_kind(self, monkeypatch):
        j = _judge(monkeypatch, score=45, reason="Capped at 20", cap=20, cap_kind="commute", uncapped_score=70)
        assert j["score"] == 20 and not j.get("cap_refused")
        assert scorer.SCORE_CHECKS["cap_no_kind"] == 1

    def test_a_made_up_cap_value_of_the_place_kind_is_refused_too(self, monkeypatch):
        j = _judge(monkeypatch, score=42, reason="Capped for Bremen", cap=42, cap_kind="place", uncapped_score=70)
        assert j["score"] == 70 and "cap" not in j

    @pytest.mark.parametrize("entry", [
        {"score": 30, "cap": "15", "cap_kind": "place", "uncapped_score": "80"},
        {"score": 30, "cap": None, "cap_kind": None, "uncapped_score": None},
        {"score": 30, "cap": 15.0, "cap_kind": 7, "uncapped_score": 80.5},
        {"score": 30, "cap": True, "cap_kind": ["place"], "uncapped_score": False},
        {"score": 30, "cap_kind": "place", "uncapped_score": -5},
    ])
    def test_values_of_the_wrong_type_neither_crash_nor_lower_the_score(self, monkeypatch, entry):
        j = _judge(monkeypatch, reason="Tier 2", **entry)
        assert j["score"] == 30 and j["reason"].startswith("Tier 2")

    def test_a_score_without_the_cap_above_100_is_never_used(self, monkeypatch):
        # 2026-12-09: it counted as 100 until then (one answer gave 103); now the model's own
        # score stays, and the number is kept on the job for the archive.
        monkeypatch.delenv("JOBHUNTER_SCORE_CAP_RAISE", raising=False)
        j = _judge(monkeypatch, score=15, reason="Capped at 15: Hamburg", cap=15, cap_kind="place",
                   uncapped_score=130)
        assert j["score"] == 15 and j["uncapped_score"] == 130 and j["cap_refused"] is True

    def test_with_the_raise_switch_old_a_score_without_the_cap_above_100_counts_as_100(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP_RAISE", "old")
        j = _judge(monkeypatch, score=15, reason="Capped at 15: Hamburg", cap=15, cap_kind="place",
                   uncapped_score=130)
        assert j["score"] == 100 and j["uncapped_score"] == 130

    def test_a_new_verdict_replaces_the_cap_fields_of_an_earlier_one(self, monkeypatch):
        j = _judge(monkeypatch, score=15, reason="Capped at 15: Hamburg", cap=15, cap_kind="place",
                   uncapped_score=80)
        monkeypatch.setattr(scorer, "client", _Model(lambda t: _answer([{"index": 0, "score": 66, "reason": "Tier 1"}])))
        scorer._score_batch([j])
        assert (j["score"], j["reason"]) == (66, "Tier 1")
        assert not any(k in j for k in ("cap", "cap_kind", "uncapped_score", "cap_refused", "_score_before_cap"))


# -- 2. a German cap needs a German demand in the ad -------------------------------------
PORSCHE = ("Praktikum Quantitatives Risikomanagement (m/w/d). Du unterstützt statistische Analysen und "
           "Machine-Learning-Modelle in R und Python. Dein Profil: Studium der Data Science, Statistik oder "
           "Mathematik. Sehr gute Englischkenntnisse. Erfahrung in der Modellierung ist ein Plus. Hybrid.")


class TestAGermanCapNeedsAGermanDemand:
    def test_the_porsche_internship_keeps_its_score_without_the_cap(self, monkeypatch, b1):
        j = _judge(monkeypatch, _ad(title="Praktikum Quantitatives Risikomanagement", desc=PORSCHE,
                                    location="Bietigheim-Bissingen"),
                   score=20, reason="Capped at 20: requires very good German (C1)", cap=20, cap_kind="german",
                   uncapped_score=72)
        assert j["score"] == 72 and j["cap_refused"] is True
        assert "German cap was not applied" in j["reason"]

    def test_a_german_cap_with_a_german_demand_in_the_ad_is_held(self, monkeypatch, b1):
        j = _judge(monkeypatch, _ad(desc="Python and SQL. Fluent German is required for client work."),
                   score=45, reason="Capped at 20: fluent German required", cap=20, cap_kind="german",
                   uncapped_score=75)
        assert j["score"] == 20 and not j.get("cap_refused")

    def test_the_title_counts_as_part_of_the_ad(self, monkeypatch, b1):
        j = _judge(monkeypatch, _ad(title="Werkstudent Data Analytics (fließend Deutsch)"),
                   score=45, reason="Capped at 20: fluent German", cap=20, cap_kind="german", uncapped_score=75)
        assert j["score"] == 20

    def test_the_check_follows_the_candidates_level(self, monkeypatch):
        monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "C1")
        j = _judge(monkeypatch, _ad(desc="Python and SQL. Fluent German is required."),
                   score=20, reason="Capped at 20: fluent German", cap=20, cap_kind="german", uncapped_score=75)
        assert j["score"] == 75


class TestTheBatchRouteAndTheArchive:
    def test_the_batch_route_refuses_a_place_cap_too(self, monkeypatch):
        g0 = [_ad(i) for i in range(3)]
        entries = [{"index": 0, "score": 15, "reason": "Capped at 15: Hamburg", "cap": 15, "cap_kind": "place",
                    "uncapped_score": 81},
                   {"index": 1, "score": 45, "reason": "Capped at 20: 5 years", "cap": 20, "cap_kind": "experience",
                    "uncapped_score": 60},
                   {"index": 2, "score": 70, "reason": "Tier 1"}]

        class _Batches:
            def create(self, requests):
                self.requests = requests
                return NS(id="b1", processing_status="in_progress")

            def retrieve(self, batch_id):
                return NS(id=batch_id, processing_status="ended")

            def results(self, batch_id):
                yield NS(custom_id="g0", result=NS(type="succeeded",
                                                   message=_answer(keyed_entries(entries, scorer._build_prompt(g0)))))

        model = _Model(lambda t: _answer([]))
        model.messages.batches = _Batches()
        monkeypatch.setattr(scorer, "client", model)
        assert scorer._score_groups_via_batch_api([(g0, scorer.HAIKU_MODEL, "p")]) is True
        assert [j["score"] for j in g0] == [81, 20, 70]
        assert model.calls == []

    def test_the_saved_row_keeps_the_models_numbers_and_why(self, monkeypatch):
        refused = _judge(monkeypatch, _ad(0, title="Praktikum Informatik - Computer Vision", location="Damme"),
                         score=15, reason="Capped at 15: Damme is not commutable", cap=15, cap_kind="place",
                         uncapped_score=80)
        held = _judge(monkeypatch, _ad(1), score=45, reason="Capped at 20: 5 years", cap=20,
                      cap_kind="experience", uncapped_score=70)
        plain = dict(_ad(2), score=60, reason="Tier 1", disqualified_category="")
        rule = dict(_ad(3), score=0, reason="[Pre-screened] Wrong domain", disqualified_category="wrong_domain")
        monkeypatch.setattr(main, "score_jobs", lambda js: js)
        monkeypatch.setattr(main, "_RUN_AUDIT", [])
        main.node_score({"new_jobs": [refused, held, plain, rule]})
        files = {}
        monkeypatch.setattr(main.storage, "read_text", lambda name: files.get(name))
        monkeypatch.setattr(main.storage, "write_text", lambda name, text: files.__setitem__(name, text))
        main._archive_scored([refused, held, plain, rule])
        (text,) = files.values()
        rows = [json.loads(line) for line in text.splitlines()]
        keys = ("score", "model_score", "cap", "cap_kind", "uncapped_score", "cap_refused")
        assert [tuple(r[k] for k in keys) for r in rows] == [
            (80, 15, 15, "place", 80, True),
            (20, 45, 20, "experience", 70, False),
            (60, 60, None, None, None, False),
            (0, None, None, None, None, False),
        ]

    def test_the_counters_reach_the_run_statistics(self):
        assert {"cap_refused", "cap_refused_kept", "cap_no_kind"} <= set(scorer.SCORE_CHECKS)


# -- the prompt ------------------------------------------------------------------------------
class TestThePrompt:
    prompt = scorer._system_prompt("profile")

    def test_no_example_holds_a_german_city_against_an_ad(self):
        examples = self.prompt.split("Examples of good reasons:")[1]
        assert "not commutable" not in self.prompt
        assert "Capped at 15: on-site Werkstudent in Hamburg" not in self.prompt
        assert "anywhere in Germany" in examples                 # the example that replaced it
        for line in examples.splitlines():
            if line.startswith('- "Capped'):
                assert not re.search(r"Hamburg|Munich|Berlin|Bremen|Stuttgart|commut", line), line

    def test_the_domain_cap_needs_the_ad_to_require_the_domain(self):
        line = next(ln for ln in self.prompt.splitlines() if "a domain" in ln and "AND requires" in ln)
        assert "REQUIRES" in line and "not a plus" in line
        assert "AI, ML or data work that only takes place in such a domain does not get this cap" in self.prompt

    def test_first_experience_states_no_number_of_years(self):
        caps = self.prompt.split("CAP AT 50")[1].split("TARGET ROLE LADDER")[0]
        for wording in ('"erste Erfahrungen"', '"first experience"', '"initial experience"', '"idealerweise"'):
            assert wording in caps
        assert "states no number of years" in caps

    def test_the_caps_of_the_prompt_are_unchanged(self):
        assert {int(n) for n in re.findall(r"CAP AT (\d+)", self.prompt)} == set(scorer._HARD_CAPS)
