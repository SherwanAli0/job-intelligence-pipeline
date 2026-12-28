"""A cap the model names lowers a score only when its reason says that the cap
applied (calibration run of 2 December 2026).

The calibration ran on main and on the branch that holds a score to the cap the
model names in its "cap" field. On the branch two good jobs were lowered to a
cap the model had named although its own score ignored that cap and its reason
did not say that a cap applied:

- "Werkstudent Data Engineering": score 72, cap 35, reason "Tier 1 Werkstudent
  Data Engineering match, starts at 70 for adjacent stack (...". Lowered to 35,
  under the email threshold of 45; the label expects 45 to 69.
- "Junior Data Scientist": score 82, cap 50, reason "Entry-level full-time
  (Vollzeit) Junior Data Scientist, 0-2 years scope, starts at 80 (...".
  Lowered to 50; the label expects 70 to 100.

The defect the cap was built for looked different: emailed jobs whose REASON
said that the cap applied while the score was higher ("Capped at 20: requires
... C1 German" with 45). Now a score is lowered only when both agree, the cap
field and the reason's words, with the same number. Either one alone keeps the
model's score and is counted. A cap the code refuses (a place, German without a
demand) still only ever raises a score.

All offline: fake model answers only, no request to the model or a job site.
"""
import json
import re
from types import SimpleNamespace as NS

import pytest

import main
import scorer
import scrapers
from answer_keys import keyed_entries


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    for name in ("JOBHUNTER_SCORE_CAP", "JOBHUNTER_SCORE_CAP_REFUSE", "JOBHUNTER_SCORE_REASK",
                 "JOBHUNTER_GERMAN_PHRASES", "JOBHUNTER_GERMAN_WORDINGS", "DISABLE_BATCH_API"):
        monkeypatch.delenv(name, raising=False)
    # The caps on student jobs have their own tests (tests/test_fixes_1228_boards.py).
    monkeypatch.setenv("JOBHUNTER_STUDENT_CAPS", "off")
    monkeypatch.setattr(scorer.time, "sleep", lambda *_: None)
    monkeypatch.setattr(scorer, "_BATCH_POLL_SECONDS", 0)
    for key in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)
    # The German level the German-check tests use (the example profile says A2).
    monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1 (B2 in progress)")


def _ad(i=0, title=None, desc=None, location="Bonn"):
    """A job exactly as the scrapers deliver it (score 0 and an empty reason preset)."""
    return scrapers.job(title or f"Werkstudent Data Science {i}", "Acme GmbH", location,
                        f"https://example.org/job/{i}", "Greenhouse",
                        desc or "Python, SQL and pandas. Enrolled student, English-speaking team.")


def _answer(entries):
    return NS(content=[NS(type="text", text=json.dumps({"scores": entries}))], stop_reason="end_turn",
              usage=None)


class _Model:
    """messages.create gives every request the same answer, each verdict with the key
    of the job at its index (2026-12-09, answer_keys)."""

    def __init__(self, entries):
        self.calls = []
        outer = self

        class _Messages:
            @staticmethod
            def create(**kw):
                outer.calls.append(kw)
                return _answer(keyed_entries(entries, kw))

        self.messages = _Messages()


def _judge(monkeypatch, job=None, **entry):
    """Score one job with one answer of the model, through _score_batch; return the job."""
    j = job or _ad()
    model = _Model([dict({"index": 0}, **entry)])
    monkeypatch.setattr(scorer, "client", model)
    scorer._score_batch([j])
    assert len(model.calls) == 1
    return j


def _checks(*keys):
    return tuple(scorer.SCORE_CHECKS[k] for k in keys)


GERMAN_DEMAND = "Python and SQL. Fluent German is required for client work. Enrolled student."

# The two jobs of the calibration run. The log kept the first 120 characters of
# each reason; nothing in them says that a cap applied.
G06 = ("Werkstudent Data Engineering",
       "Werkstudent, 20h/Woche. Airflow, dbt, Snowflake. Deutschkenntnisse von Vorteil, Englisch ist unsere "
       "Teamsprache. Du bist immatrikuliert an einer Hochschule.",
       72, 35,
       "Tier 1 Werkstudent Data Engineering match, starts at 70 for adjacent stack (Airflow/dbt/Snowflake "
       "not in core DS profil")
G11 = ("Junior Data Scientist",
       "Full-time permanent position, 40h/week. Python, scikit-learn, XGBoost. English-speaking team. "
       "Bachelor's degree required, 0-2 years experience.",
       82, 50,
       "Entry-level full-time (Vollzeit) Junior Data Scientist, 0-2 years scope, starts at 80 (Tier 1 form), "
       "scikit-learn/XGBoos")


# -- the calibration run ----------------------------------------------------------------------
class TestTheTwoJobsOfTheCalibrationRun:
    @pytest.mark.parametrize("case", [G06, G11], ids=["g06", "g11"])
    def test_the_model_score_stays_when_only_the_field_names_the_cap(self, monkeypatch, case):
        title, desc, score, cap, reason = case
        j = _judge(monkeypatch, _ad(title=title, desc=desc), score=score, reason=reason, cap=cap)
        assert j["score"] == score
        assert j["cap"] == cap                                   # what the model said is kept
        assert "_score_before_cap" not in j
        assert _checks("capped", "cap_unconfirmed", "cap_mismatch") == (0, 1, 0)

    @pytest.mark.parametrize("case,kind", [(G06, "stack"), (G11, "experience")], ids=["g06", "g11"])
    def test_a_kind_and_a_score_without_the_cap_change_nothing(self, monkeypatch, case, kind):
        title, desc, score, cap, reason = case
        j = _judge(monkeypatch, _ad(title=title, desc=desc), score=score, reason=reason, cap=cap,
                   cap_kind=kind, uncapped_score=score)
        assert (j["score"], j["cap"], j["cap_kind"], j["uncapped_score"]) == (score, cap, kind, score)
        assert not j.get("cap_refused")

    # The reasons were cut in the log. However they went on, words that name the
    # cap without saying that it applied leave the score as it is.
    @pytest.mark.parametrize("case,rest", [
        (G06, "e), English team (+8), 20h/week fits"),
        (G06, "e); no 35 cap: Python is not excluded"),
        (G06, "e); the 35 cap for a non-Python stack does not apply"),
        (G06, "e), would be capped at 35 if the stack were non-Python"),
        (G06, "e) (no stack cap, so no 35 cap)"),
        (G11, "t (+10), English team (+8)"),
        (G11, "t (+10); not capped at 50: 0-2 years is entry level"),
        (G11, "t (+10); the 2-year cap (50) does not apply"),
        (G11, "t (+10), no experience cap since 0-2 years is entry level, avoids the 50 cap"),
    ])
    def test_however_the_reason_went_on_a_cap_it_takes_back_does_not_lower(self, monkeypatch, case, rest):
        title, desc, score, cap, reason = case
        j = _judge(monkeypatch, _ad(title=title, desc=desc), score=score, reason=reason + rest, cap=cap)
        assert j["score"] == score and scorer.SCORE_CHECKS["capped"] == 0

    def test_the_log_says_why_the_score_was_kept(self, monkeypatch, capsys):
        title, desc, score, cap, reason = G06
        _judge(monkeypatch, _ad(title=title, desc=desc), score=score, reason=reason, cap=cap)
        out = capsys.readouterr().out
        assert "names cap 35 below its score 72, but its reason does not say that cap applied" in out
        assert "(score kept)" in out and "Werkstudent Data Engineering" in out
        assert "lowered" not in out

    @pytest.mark.parametrize("case", [G06, G11], ids=["g06", "g11"])
    def test_the_rule_of_1_december_is_one_switch_away(self, monkeypatch, case):
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP", "field")
        title, desc, score, cap, reason = case
        j = _judge(monkeypatch, _ad(title=title, desc=desc), score=score, reason=reason, cap=cap)
        assert (j["score"], j["_score_before_cap"]) == (cap, score)

    def test_the_archive_keeps_the_models_score_and_the_cap_it_named(self, monkeypatch):
        title, desc, score, cap, reason = G06
        j = _judge(monkeypatch, _ad(title=title, desc=desc), score=score, reason=reason, cap=cap)
        monkeypatch.setattr(main, "score_jobs", lambda js: js)
        monkeypatch.setattr(main, "_RUN_AUDIT", [])
        main.node_score({"new_jobs": [j]})
        files = {}
        monkeypatch.setattr(main.storage, "read_text", lambda name: files.get(name))
        monkeypatch.setattr(main.storage, "write_text", lambda name, text: files.__setitem__(name, text))
        main._archive_scored([j])
        (text,) = files.values()
        (row,) = [json.loads(line) for line in text.splitlines()]
        assert (row["score"], row["model_score"], row["cap"]) == (72, 72, 35)


# -- reasons that say the cap applied -----------------------------------------------------------
# The four emailed jobs of the week whose reason said the cap applied while the
# score stood above it.
PRODUCTION = [
    (45, 20, "Capped at 20: requires business-fluent C1 German"),
    (55, 35, "Tier 1 internship but capped at 35: research-track framing"),
    (62, 20, "Tier 1 internship, real estate domain, domain cap 20 applies"),
    (72, 50, "Tier 2 junior software engineer, capped at 50: no data component"),
]


class TestReasonsThatSayTheCapApplied:
    @pytest.mark.parametrize("score,cap,reason", PRODUCTION)
    def test_the_emailed_jobs_are_lowered_to_their_cap(self, monkeypatch, score, cap, reason):
        j = _judge(monkeypatch, score=score, reason=reason, cap=cap)
        assert (j["score"], j["cap"], j["_score_before_cap"]) == (cap, cap, score)
        assert _checks("capped", "cap_unconfirmed", "cap_mismatch") == (1, 0, 0)

    @pytest.mark.parametrize("score,cap,reason,kind,desc", [
        (45, 20, "Capped at 20: requires business-fluent C1 German", "german", GERMAN_DEMAND),
        (55, 35, "Tier 1 internship but capped at 35: research-track framing", "research", None),
        (62, 20, "Tier 1 internship, real estate domain, domain cap 20 applies", "domain", None),
        (72, 50, "Tier 2 junior software engineer, capped at 50: no data component", "stack", None),
    ])
    def test_they_are_lowered_with_the_kind_of_their_cap_too(self, monkeypatch, score, cap, reason, kind, desc):
        j = _judge(monkeypatch, _ad(desc=desc), score=score, reason=reason, cap=cap, cap_kind=kind,
                   uncapped_score=score)
        assert j["score"] == cap and not j.get("cap_refused")

    @pytest.mark.parametrize("score,cap,reason", [
        (68, 50, "Tier 1 Data Analyst match, SQL + Power BI dashboarding (+15), but CAP AT 50 applied: ERP "
                 "manufacturing domain"),
        (55, 35, "Tier 1 (Data Analyst track), BUT capped at 35 for financial-risk domain"),
        (45, 20, "Capped at 20: requires 'verhandlungssichere Deutsch- und Englischkenntnisse' (C1 German), the "
                 "candidate is B1; Bonn on-site (+8) lifts from 20 to 28 but admin focus → 45 floor applied."),
        (40, 35, "Capped at 35 for enterprise controlling/finance domain without ML/AI work, then boosted for "
                 "internship form (+5)"),
        (38, 35, "Capped at 35 + 5 internship boost = 40 (but internship form allows on-site anywhere)"),
        (30, 25, "Off-target: quality management with no data component, Köln (+8) cannot lift it past "
                 "25 cap for off-target roles."),
        (28, 25, "Praktikum in IT portfolio management → Off-target, capped at 25; no data work"),
        (40, 15, "Role requires a permit to work in Costa Rica — capped at 0–15 for a work permit "
                 "outside Germany"),
        (60, 50, "Tier 3 (software without data, 60) capped at 50 (requires 2 years professional experience)"),
    ])
    def test_other_wordings_of_the_week_that_say_it(self, monkeypatch, score, cap, reason):
        j = _judge(monkeypatch, score=score, reason=reason, cap=cap)
        assert j["score"] == cap and scorer.SCORE_CHECKS["capped"] == 1

    def test_the_log_says_both_named_it(self, monkeypatch, capsys):
        _judge(monkeypatch, score=45, reason="Capped at 20: requires C1 German", cap=20)
        out = capsys.readouterr().out
        assert "score 45 lowered to 20, the cap the model named and its reason says applied" in out

    def test_a_score_at_or_under_its_cap_is_left_alone(self, monkeypatch):
        for score in (20, 12):
            j = _judge(monkeypatch, _ad(score), score=score, reason="Capped at 20: C1 German", cap=20)
            assert j["score"] == score and "_score_before_cap" not in j
        assert _checks("capped", "cap_unconfirmed", "cap_mismatch") == (0, 0, 0)


# -- wording that does not say the cap applied -----------------------------------------------------
TAKEN_BACK = [
    "Would be capped at 20 if C1 German were required; German is a plus only",
    "Not capped at 20: German is a plus",
    "No cap applies: entry-level role, German is a plus",
    "No 20 cap applies, German is a plus",
    "no cap of 20 applies",
    "Cap 20 does not apply: German is a plus",
    "The German cap doesn't apply, so no cap 20",
    "Tier 1 match, avoids the 20 cap: German is a plus",
    "Tier 1 match (no German cap, so no 20 cap), Python (+10)",
    "Likely capped at 20 if fluent German is needed",
    "the 20 cap (fluent German) is not triggered",
    "the 20 cap (not triggered: German is a plus)",
    "capped at 20 only if fluent German were required",
    "Tier 1 match without the 20 cap",
    "a cap of 20 would apply to a fluent-German role",
    "could be capped at 20",
    "German is a plus, so not capped at 20",
    "the 20 cap is not relevant here",
    "the 20 cap was considered but German is a plus",
    "the 20 cap was checked but not applied",
    "capped at 20? No, German is a plus",
    "If C1 German were required, capped at 20",
    "neither the 35 nor the 20 cap applies",
    "isn't capped at 20",
    "the 20 cap: n/a",
    "Werkstudent hours capped at 20 hours a week, Tier 1 match",
    "Tier 1 match, 20h/week cap fits",
]


class TestWordingThatDoesNotSayTheCapApplied:
    @pytest.mark.parametrize("reason", TAKEN_BACK)
    def test_the_field_with_such_words_does_not_lower(self, monkeypatch, reason):
        j = _judge(monkeypatch, score=72, reason=reason, cap=20)
        assert j["score"] == 72 and j["cap"] == 20 and "_score_before_cap" not in j
        assert _checks("capped", "cap_unconfirmed") == (0, 1)

    @pytest.mark.parametrize("reason", TAKEN_BACK)
    def test_such_words_without_the_field_are_not_counted(self, monkeypatch, reason):
        j = _judge(monkeypatch, score=72, reason=reason)
        assert j["score"] == 72 and "cap" not in j
        assert _checks("capped", "cap_unconfirmed", "cap_mismatch") == (0, 0, 0)

    def test_a_number_said_once_and_taken_back_once_does_not_count(self, monkeypatch):
        reason = "Capped at 35: research framing; the 35 cap for non-Python stacks does not apply"
        j = _judge(monkeypatch, score=60, reason=reason, cap=35)
        assert j["score"] == 60 and scorer.SCORE_CHECKS["cap_unconfirmed"] == 1

    def test_another_cap_taken_back_beside_it_does_not_stop_one_that_applied(self, monkeypatch):
        reason = "Capped at 50 for the 2-year requirement; no 35 cap: Python is listed"
        j = _judge(monkeypatch, score=72, reason=reason, cap=50)
        assert j["score"] == 50


# -- numbers that disagree --------------------------------------------------------------------------
class TestNumbersThatDisagree:
    @pytest.mark.parametrize("cap,reason", [
        (35, "Capped at 20: requires C1 German"),
        (50, "Tier 2, capped at 35 for the Java stack"),
        (20, "Capped at 50: two years asked"),
        (15, "Off-target, capped at 25"),
    ])
    def test_a_field_and_words_with_different_caps_do_not_lower(self, monkeypatch, cap, reason):
        j = _judge(monkeypatch, score=72, reason=reason, cap=cap)
        assert j["score"] == 72 and j["cap"] == cap
        assert _checks("capped", "cap_unconfirmed", "cap_mismatch") == (0, 1, 0)

    def test_the_log_names_the_cap_the_words_said(self, monkeypatch, capsys):
        _judge(monkeypatch, score=72, reason="Capped at 20: requires C1 German", cap=35)
        out = capsys.readouterr().out
        assert "names cap 35 below its score 72" in out and "it says 20 applied" in out

    def test_a_field_that_matches_one_of_several_caps_said_lowers_to_the_field(self, monkeypatch):
        reason = "Capped at 50: on-site, the field is restricted too. CAP AT 20 also applies: wrong field"
        assert _judge(monkeypatch, _ad(0), score=72, reason=reason, cap=20)["score"] == 20
        assert _judge(monkeypatch, _ad(1), score=72, reason=reason, cap=50)["score"] == 50


# -- the counters --------------------------------------------------------------------------------------
class TestTheCounters:
    def test_words_without_the_field_are_counted_as_before(self, monkeypatch, capsys):
        j = _judge(monkeypatch, score=45, reason="Capped at 20: requires C1 German")
        assert j["score"] == 45 and "cap" not in j
        assert _checks("capped", "cap_unconfirmed", "cap_mismatch") == (0, 0, 1)
        assert "the reason says a cap of 20 applied but the score is 45" in capsys.readouterr().out

    def test_the_field_without_words_is_counted_on_its_own(self, monkeypatch):
        _judge(monkeypatch, score=72, reason="Tier 1 match, Python (+10)", cap=35)
        assert _checks("capped", "cap_unconfirmed", "cap_mismatch") == (0, 1, 0)

    def test_the_field_without_words_under_the_score_is_not_counted(self, monkeypatch):
        _judge(monkeypatch, score=30, reason="Tier 3, no data component", cap=35)
        assert _checks("capped", "cap_unconfirmed", "cap_mismatch") == (0, 0, 0)

    def test_a_cap_word_that_is_not_one_of_the_prompts_caps_is_not_counted(self, monkeypatch):
        _judge(monkeypatch, score=72, reason="Tier 2 data platform role, cap at 70 from Tier 2, then +5 remote")
        assert scorer.SCORE_CHECKS["cap_mismatch"] == 0

    def test_one_run_counts_each_case_once(self, monkeypatch):
        jobs = [_ad(i) for i in range(6)]
        verdicts = [
            {"score": 45, "reason": "Capped at 20: requires C1 German", "cap": 20},      # lowered
            {"score": 72, "reason": "Tier 1 match, Python (+10)", "cap": 35},           # the field only
            {"score": 72, "reason": "Capped at 20: requires C1 German", "cap": 35},      # numbers disagree
            {"score": 45, "reason": "Capped at 20: requires C1 German"},                # the words only
            {"score": 84, "reason": "Would be capped at 20 if C1 German were required"},
            {"score": 66, "reason": "Tier 1 match"},
        ]
        by_title = {j["title"]: v for j, v in zip(jobs, verdicts)}
        model = _Model([])

        def create(**kw):                     # score_jobs shuffles a group: answer by title
            model.calls.append(kw)
            titles = re.findall(r"^\[\d+\] Title: (.*)$", kw["messages"][0]["content"], re.M)
            return _answer(keyed_entries([dict({"index": i}, **by_title[t]) for i, t in enumerate(titles)], kw))
        model.messages.create = create
        monkeypatch.setattr(scorer, "client", model)
        scorer.score_jobs(jobs)
        assert [j["score"] for j in jobs] == [20, 72, 72, 45, 84, 66]
        assert _checks("capped", "cap_unconfirmed", "cap_mismatch") == (1, 2, 1)

    def test_the_new_counter_reaches_the_run_statistics(self, monkeypatch, tmp_path):
        monkeypatch.setitem(scorer.SCORE_CHECKS, "cap_unconfirmed", 3)
        monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
        monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
        stats = []
        monkeypatch.setattr(main, "save_seen", lambda s: None)
        monkeypatch.setattr(main, "load_digested", lambda: {})
        monkeypatch.setattr(main, "save_digested", lambda d: None)
        monkeypatch.setattr(main, "_record_shown", lambda top, near: None)
        monkeypatch.setattr(main, "_archive_postings", lambda top, near: None)
        monkeypatch.setattr(main, "_archive_scored", lambda scored, skip_ids=(): None)
        monkeypatch.setattr(main, "_write_audit", lambda: None)
        monkeypatch.setattr(main, "_update_source_registry", lambda c: None)
        monkeypatch.setattr(main, "_record_run_stats", stats.append)
        import metrics
        import sweep
        monkeypatch.setattr(metrics, "publish", lambda **kw: None)
        monkeypatch.setattr(sweep, "save", lambda: None)
        scored = [dict(_ad(0), score=50, reason="r")]
        main.node_persist({"dry_run": False, "seen": {}, "email_ok": True, "all_jobs": scored, "scored": scored})
        (line,) = stats
        assert line["scoring"]["cap_unconfirmed"] == 3
        json.dumps(line)


# -- the switch -------------------------------------------------------------------------------------
class TestTheSwitch:
    @pytest.mark.parametrize("value,rule", [
        (None, "agree"), ("agree", "agree"), (" AGREE ", "agree"), ("on", "agree"), ("", "agree"),
        ("feild", "agree"), ("field", "field"), (" Field ", "field"), ("off", "off"), ("OFF", "off"),
    ])
    def test_the_values(self, monkeypatch, value, rule):
        if value is not None:
            monkeypatch.setenv("JOBHUNTER_SCORE_CAP", value)
        assert scorer._cap_rule() == rule

    @pytest.mark.parametrize("value,both,field_only", [
        ("agree", 20, 72),          # the default: both must say it
        ("field", 20, 20),          # the cap field alone, as from 1 December
        ("off", 72, 72),            # never lowered
    ])
    def test_what_each_value_does(self, monkeypatch, value, both, field_only):
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP", value)
        assert _judge(monkeypatch, _ad(0), score=72, reason="Capped at 20: C1 German", cap=20)["score"] == both
        j = _judge(monkeypatch, _ad(1), score=72, reason="Tier 1 match, Python (+10)", cap=20)
        assert (j["score"], j["cap"]) == (field_only, 20)         # the cap is recorded under every value

    def test_field_counts_and_logs_as_on_1_december(self, monkeypatch, capsys):
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP", "field")
        _judge(monkeypatch, score=72, reason="Tier 1 match, Python (+10)", cap=35)
        assert _checks("capped", "cap_unconfirmed") == (1, 0)
        assert "score 72 lowered to 35, the cap the model named: " in capsys.readouterr().out

    def test_off_counts_nothing_for_a_cap_field(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP", "off")
        _judge(monkeypatch, _ad(0), score=72, reason="Capped at 20: C1 German", cap=20)
        _judge(monkeypatch, _ad(1), score=72, reason="Tier 1 match", cap=35)
        assert _checks("capped", "cap_unconfirmed", "cap_mismatch") == (0, 0, 0)


# -- refused caps only ever raise -----------------------------------------------------------------------
def _check(job, score, reason, cap=None, kind=None, uncapped=None):
    return scorer._check_cap(job, score, reason, cap, kind, uncapped)


PLAIN = {"title": "Praktikum Data Science", "description": "Python and SQL. English-speaking team."}
DEMANDS = {"title": "Werkstudent Data Analytics", "description": GERMAN_DEMAND}


class TestRefusedCapsComposeWithTheRule:
    """A place cap, or a German cap without a German demand in the ad, is not
    applied: the score becomes the model's own or the score it gave without
    the cap, whichever is higher, under every value of JOBHUNTER_SCORE_CAP."""

    @pytest.mark.parametrize("rule", ["agree", "field", "off"])
    @pytest.mark.parametrize("job,score,reason,cap,kind,uncapped,expected", [
        (PLAIN, 15, "Capped at 15: on-site in Hamburg", 15, "place", 78, 78),
        (PLAIN, 40, "Capped at 15: on-site in Hamburg", 15, "place", None, 40),
        (PLAIN, 40, "Capped at 15: on-site in Hamburg", 15, "place", 30, 40),
        (PLAIN, 30, "Capped at 15: on-site in Hamburg", None, "place", 74, 74),
        (PLAIN, 72, "Tier 1 internship match", 50, "place", None, 72),
        (PLAIN, 72, "Would be capped at 15 for Hamburg", 15, "place", 80, 80),
        (PLAIN, 45, "Capped at 20: fluent German", 20, "german", 75, 75),
        (PLAIN, 45, "Capped at 20: fluent German", 20, "german", None, 45),
        (PLAIN, 45, "Tier 1 match", 20, "german", None, 45),
    ])
    def test_a_refused_cap_never_lowers(self, monkeypatch, rule, job, score, reason, cap, kind, uncapped,
                                        expected):
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP", rule)
        j = dict(job)
        assert _check(j, score, reason, cap, kind, uncapped) == expected
        assert j["cap_refused"] is True
        assert ("_score_before_cap" in j) == (expected != score)
        assert _checks("capped", "cap_unconfirmed", "cap_mismatch") == (0, 0, 0)

    @pytest.mark.parametrize("reason,agree,field,off", [
        ("Capped at 20: fluent German required", 20, 20, 45),
        ("Would be capped at 20 if fluent German were required", 45, 20, 45),
        ("Tier 1 match, Python (+10)", 45, 20, 45),
    ])
    def test_a_german_cap_with_a_german_demand_follows_the_rule(self, monkeypatch, reason, agree, field, off):
        for rule, expected in (("agree", agree), ("field", field), ("off", off)):
            monkeypatch.setenv("JOBHUNTER_SCORE_CAP", rule)
            j = dict(DEMANDS)
            assert _check(j, 45, reason, 20, "german", 75) == expected, rule
            assert not j.get("cap_refused")

    @pytest.mark.parametrize("reason,agree,field,off", [
        ("Capped at 15: on-site in Hamburg", 15, 15, 45),
        ("Tier 1 internship match", 45, 15, 45),
    ])
    def test_with_refusal_off_a_place_cap_follows_the_rule(self, monkeypatch, reason, agree, field, off):
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP_REFUSE", "off")
        for rule, expected in (("agree", agree), ("field", field), ("off", off)):
            monkeypatch.setenv("JOBHUNTER_SCORE_CAP", rule)
            j = dict(PLAIN)
            assert _check(j, 45, reason, 15, "place", 80) == expected, rule
            assert not j.get("cap_refused")

    def test_a_score_without_the_cap_is_not_used_for_a_cap_that_is_not_refused(self, monkeypatch):
        j = dict(PLAIN)
        assert _check(j, 72, "Tier 1 match", 35, "stack", 90) == 72
        assert j["uncapped_score"] == 90 and scorer.SCORE_CHECKS["cap_unconfirmed"] == 1

    def test_the_reason_note_of_a_refused_cap_stays(self, monkeypatch):
        j = _judge(monkeypatch, _ad(location="Hamburg"), score=15, reason="Capped at 15: on-site in Hamburg",
                   cap=15, cap_kind="place", uncapped_score=78)
        assert j["score"] == 78 and "place cap was not applied" in j["reason"]


# -- answers of the wrong shape ---------------------------------------------------------------------
class TestAnswersOfTheWrongShape:
    @pytest.mark.parametrize("cap", ["20", 20.0, True, [20]])
    def test_a_cap_field_of_the_wrong_type_is_ignored_and_the_words_counted(self, monkeypatch, cap):
        j = _judge(monkeypatch, score=45, reason="Capped at 20: requires C1 German", cap=cap)
        assert j["score"] == 45 and "cap" not in j
        assert _checks("cap_ignored", "cap_mismatch", "cap_unconfirmed", "capped") == (1, 1, 0, 0)

    def test_a_cap_field_outside_the_prompts_caps_does_not_lower_with_words_either(self, monkeypatch):
        j = _judge(monkeypatch, score=40, reason="Capped at 10: wrong form", cap=10)
        assert j["score"] == 40 and "cap" not in j
        assert _checks("cap_ignored", "cap_mismatch") == (1, 0)

    @pytest.mark.parametrize("score", ["72", None, 72.5])
    def test_a_score_of_the_wrong_type_is_passed_on_untouched(self, score):
        j = dict(PLAIN)
        assert _check(j, score, "Capped at 20: C1 German", 20) == score
        assert scorer.SCORE_CHECKS["capped"] == 0

    @pytest.mark.parametrize("reason", [None, 7, ["Capped at 20"]])
    def test_a_reason_of_the_wrong_type_neither_crashes_nor_lowers(self, reason):
        j = dict(PLAIN)
        assert _check(j, 72, reason, 20) == 72
        assert scorer.SCORE_CHECKS["cap_unconfirmed"] == 1
        assert scorer._caps_named_in_words(reason) == frozenset()


# -- reading the words ------------------------------------------------------------------------------------
class TestReadingTheWords:
    @pytest.mark.parametrize("reason,caps", [
        ("Capped at 20: requires business-fluent C1 German", {20}),
        ("capped at 35: Java primary stack", {35}),
        ("CAP AT 50: general DevOps focus", {50}),
        ("Tier 1 internship, real estate domain, domain cap 20 applies", {20}),
        ("off-target cap 25 applies", {25}),
        ("Capped at 15 (not an acceptable form): PhD position", {15}),
        ("Capped at 15 or below: US-only role", {15}),
        ("Capped at 20, not 35: fluent German is required", {20}),
        ("Capped at 20 for not meeting the C1 German demand", {20}),
        ("Werkstudent role. Capped at 20 - fluent German required", {20}),
        ("Tier 2 cap 35 for the stack", {35}),
        ("cap applies at 50 (general QA testing)", {50}),
        ("the 2 years → cap 50, then the title → 20", {50}),
        ("FinTech domain (zero exposure) and infra focus (not AI/ML/data-primary) cap at 50 before the boost",
         {50}),
        ("but capped at 50: on-site far north. CAP AT 20 also applies: field restricted", {20, 50}),
        ("Tier 1 match, Python (+10), English team (+8)", set()),
        ("Tier 1 match, capped by location friction", set()),
        ("Tier 2 data platform role, cap at 70 from Tier 2", set()),
    ])
    def test_caps_the_words_say_applied(self, reason, caps):
        assert scorer._caps_named_in_words(reason) == frozenset(caps)

    @pytest.mark.parametrize("reason", TAKEN_BACK)
    def test_caps_the_words_take_back(self, reason):
        assert scorer._caps_named_in_words(reason) == frozenset()


# -- the prompt ---------------------------------------------------------------------------------------------
class TestThePrompt:
    part = scorer._system_prompt("profile").split("OUTPUT FORMAT")[1]
    SENTENCE = 'Set "cap" only for a cap that actually limited your score, never for one you considered and rejected.'

    def test_the_field_is_asked_for_only_a_cap_that_limited_the_score(self):
        assert self.SENTENCE in self.part

    def test_it_narrows_the_rule_before_it_and_the_earlier_rules_stay(self):
        assert ('If your reason names a cap, "cap" MUST be set, and "score" must not be above it. '
                + self.SENTENCE) in self.part
        assert 'Leave "cap" out when no cap applied.' in self.part

    def test_one_sentence_was_added(self):
        assert scorer._system_prompt("profile").count(self.SENTENCE) == 1


# -- the batch route ------------------------------------------------------------------------------------------
class TestTheBatchRoute:
    def test_the_batch_route_follows_the_same_rule(self, monkeypatch):
        g0 = [_ad(i) for i in range(3)]
        entries = [{"index": 0, "score": 45, "reason": "Capped at 20: requires C1 German", "cap": 20},
                   {"index": 1, "score": 72, "reason": G06[4], "cap": 35},
                   {"index": 2, "score": 82, "reason": G11[4], "cap": 50}]

        class _Batches:
            def create(self, requests):
                return NS(id="b1", processing_status="in_progress")

            def retrieve(self, batch_id):
                return NS(id=batch_id, processing_status="ended")

            def results(self, batch_id):
                yield NS(custom_id="g0", result=NS(type="succeeded",
                                                   message=_answer(keyed_entries(entries, scorer._build_prompt(g0)))))

        model = _Model([])
        model.messages.batches = _Batches()
        monkeypatch.setattr(scorer, "client", model)
        assert scorer._score_groups_via_batch_api([(g0, scorer.HAIKU_MODEL, "p")]) is True
        assert [j["score"] for j in g0] == [20, 72, 82]
        assert _checks("capped", "cap_unconfirmed") == (1, 2)
        assert model.calls == []
