"""Findings of the checks of 4 December 2026 on the fixes of 1 and 2 December.

1. Two different jobs of one employer whose German and English titles were one
   word apart were merged as language versions, and one of them was marked seen
   without a verdict, an audit row or a link.
2. A reason that names a cap and sets it aside was read as saying the cap
   applied, and a 72 with that cap in the cap field became 35.
3. A German demand above the candidate's level was missed when a plus said of
   something else stood on its line.
4. A job the model left without a score was kept as an id only: when its source
   did not list it again it was never judged and never named.
5. A role emailed for one town blocked the same title in every other town, for
   good and without a word.
6. Smaller findings: a score that is no whole number stopped the run, a number
   as a key of the emailed log stopped it too, old fields went into the email
   unescaped, towns named only in titles were not said, a level read from the
   words was given as the ad's.

No test asks the model or a job site: storage is held in memory and the model
is a fake.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

import application_kit
import config
import main
from answer_keys import keyed_entries


EN = ("You will build data pipelines and machine learning models with Python and SQL in an "
      "international team. We offer flexible hours, mentoring and the chance to work on real "
      "products with experienced colleagues who support you from the first day on.")
DE = ("Du entwickelst Datenpipelines und Modelle mit Python und SQL in einem internationalen Team. "
      "Wir bieten flexible Arbeitszeiten, eine Betreuung durch erfahrene Kolleginnen und Kollegen "
      "und die Mitarbeit an echten Produkten von Anfang an. Bei uns lernst du jeden Tag dazu.")
BONN = "Bonn, North Rhine-Westphalia, Germany"

DLR_EN = "Student assistant (f/m/x) - Virtual laboratory for AI in automated driving"
DLR_DE = "Werkstudent (w/m/d) - Virtuelles Labor für KI im autonomen Fahren"
DLR_LI = "German Aerospace Center (DLR)"
SANKT_AUGUSTIN = "Sankt Augustin, North Rhine-Westphalia, Germany"


def _ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat(timespec="seconds")


def _job(title, company="Acme GmbH", location=BONN, source="Personio", id="x", description=EN, **kw):
    j = {"id": id, "title": title, "company": company, "location": location, "source": source,
         "url": f"https://example.org/job/{id}", "description": description, "posted_at": "",
         "score": 0, "reason": ""}
    j.update(kw)
    return j


def _scored(j, score, **kw):
    return dict(j, score=score, reason="Tier 1 match", _track=kw.pop("_track", "AI"), **kw)


@pytest.fixture(autouse=True)
def _own_audit(monkeypatch):
    """Each test gets its own run audit: rows left in the module's list would be
    written to the working folder by a later test that persists a run."""
    monkeypatch.setattr(main, "_RUN_AUDIT", [])


@pytest.fixture
def no_kits(monkeypatch):
    monkeypatch.setattr(application_kit, "enrich_with_kits", lambda top, persist=True: None)


@pytest.fixture
def offline_filter(monkeypatch):
    """node_filter offline, with the emailed log given as text. Returns the audit rows."""
    for name in ("JOBHUNTER_SAME_JOB", "JOBHUNTER_SCORE_RETRY_EXEMPT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "_fill_missing_bodies", lambda jobs: [])
    monkeypatch.setattr(main, "_skill_radar", lambda jobs: None)
    monkeypatch.setattr(config, "is_catchup", lambda today=None: False)

    def run(jobs, log="", seen=None):
        monkeypatch.setattr(main.storage, "read_text",
                            lambda name: log if str(name).endswith("shown_jobs.jsonl") else None)
        out = main.node_filter({"seen": dict(seen or {}), "all_jobs": jobs})
        return out, list(main._RUN_AUDIT)
    return run


def _emailed_log(*rows):
    """shown_jobs.jsonl lines, as node_persist writes them; rows: (job, shown_at)."""
    return "".join(json.dumps(main._shown_record(j, "top", at)) + "\n" for j, at in rows)


# -- 1. language versions --------------------------------------------------------------------------
# Pairs of a German and an English title of one employer, one place, one week,
# that name two different jobs. The first two are the check's; in the others
# the word that differs names a department, a field, a product, a technology or
# a place, and every other word has its counterpart.
DIFFERENT_JOBS = [
    ("Werkstudent Datenanalyse und KI Entwicklung im Vertrieb (m/w/d)",
     "Working Student Data Analysis and AI Development in Marketing (m/f/d)"),
    ("Praktikum Datenanalyse und Prozessoptimierung im Einkauf",
     "Internship Data Analysis and Process Optimization in Sales"),
    ("Werkstudent Datenanalyse und KI Entwicklung im Controlling (m/w/d)",
     "Working Student Data Analysis and AI Development in Finance (m/f/d)"),
    ("Werkstudent Datenanalyse und Visualisierung mit KI in der Logistik",
     "Working Student Data Analysis and Visualization with AI in Energy"),
    ("Praktikum Softwareentwicklung, Datenanalyse und Automatisierung mit Python",
     "Internship Software Development, Data Analysis and Automation with Java"),
    ("Werkstudent KI Entwicklung und Datenanalyse mit SAP",
     "Working Student AI Development and Data Analysis with Salesforce"),
    ("Werkstudent Datenanalyse und Modellierung Region Nord",
     "Working Student Data Analysis and Modeling Region South"),
    ("Werkstudent Bildverarbeitung und maschinelles Lernen für autonome Fahrzeuge",
     "Working Student Image Processing and Machine Learning for Autonomous Robots"),
    # Four words of five in common, the fifth a German word the list does not know.
    ("Werkstudent Datenanalyse und KI Entwicklung im Personalwesen",
     "Working Student Data Analysis and AI Development in HR"),
    # One word more on one side.
    ("Werkstudent Datenanalyse und KI Entwicklung",
     "Working Student Data Analysis and AI Development for Marketing"),
]


def _pair(de_title, en_title):
    de = _job(de_title, id="de", description=DE)
    en = _job(en_title, id="en", description=EN + " More.")
    return de, en


class TestTwoJobsAreNoLanguageVersions:
    @pytest.mark.parametrize("de_title,en_title", DIFFERENT_JOBS)
    def test_the_merge_before_the_filters_keeps_both(self, de_title, en_title):
        assert len(main._dedup_cross_source(list(_pair(de_title, en_title)))) == 2

    @pytest.mark.parametrize("de_title,en_title", DIFFERENT_JOBS)
    def test_the_last_merge_keeps_both(self, no_kits, de_title, en_title):
        de, en = _pair(de_title, en_title)
        top = main.node_rank({"scored": [_scored(de, 70, _german_ad=True), _scored(en, 72)]})["top"]
        assert sorted(j["id"] for j in top) == ["de", "en"]

    @pytest.mark.parametrize("de_title,en_title", DIFFERENT_JOBS)
    def test_emailing_one_does_not_block_the_other(self, offline_filter, de_title, en_title):
        de, en = _pair(de_title, en_title)
        for emailed, new in ((de, en), (en, de)):
            out, audit = offline_filter([dict(new)], _emailed_log((emailed, _ago(hours=7))))
            assert not [r for r in audit if r.get("filter") == "Already-digested filter"], (emailed["title"])

    def test_the_identity_itself_says_no(self):
        for de_title, en_title in DIFFERENT_JOBS:
            de, en = _pair(de_title, en_title)
            assert not main._language_copies(main._ident(de, 1), main._ident(en, 1)), (de_title, en_title)


class TestTrueLanguageVersionsStillMerge:
    """DLR advertises one job as "autonomen Fahren" and "automated driving": a
    counterpart the one-to-one word list cannot give, kept as a phrase."""

    def test_dlr_before_the_filters(self):
        de = _job(DLR_DE, "DLR", "Sankt Augustin, Germany", "DLR", "de", DE)
        en = _job(DLR_EN, "DLR", "Sankt Augustin, Germany", "DLR", "en", EN)
        (kept,) = main._dedup_cross_source([de, en])
        assert kept["id"] == "en" and kept["_merged_ids"] == ["de"]

    def test_dlr_in_the_last_merge(self, no_kits):
        de = _scored(_job(DLR_DE, DLR_LI, SANKT_AUGUSTIN, "linkedin", "de", DE), 82, _german_ad=True)
        en = _scored(_job(DLR_EN, DLR_LI, SANKT_AUGUSTIN, "linkedin", "en", EN), 70)
        (row,) = main.node_rank({"scored": [de, en]})["top"]
        assert row["id"] == "en" and row["_merged_ids"] == ["de"]

    def test_dlr_in_the_emailed_memory(self, offline_filter):
        emailed = _job(DLR_EN, "DLR", "Sankt Augustin, Germany", "DLR", "dlr-en", EN)
        german = _job(DLR_DE, DLR_LI, SANKT_AUGUSTIN, "linkedin", "li-de", DE)
        out, audit = offline_filter([german], _emailed_log((emailed, _ago(hours=7))))
        assert [r["id"] for r in audit if r.get("filter") == "Already-digested filter"] == ["li-de"]

    @pytest.mark.parametrize("de_title,en_title", [
        ("Werkstudent Datenanalyse und KI Entwicklung im Vertrieb", "Working Student Data Analysis and AI Development in Sales"),
        ("Praktikum Datenanalyse und Prozessoptimierung im Einkauf", "Internship Data Analysis and Process Optimization in Procurement"),
        ("Werkstudent KI Entwicklung", "Working Student AI Development"),
        ("Praktikum im Bereich Daten und Analytik", "Internship Data Analytics"),
    ])
    def test_titles_whose_every_word_has_its_counterpart(self, de_title, en_title):
        assert len(main._dedup_cross_source(list(_pair(de_title, en_title)))) == 1, (de_title, en_title)

    def test_automated_and_autonomous_are_counterparts_only_as_driving(self):
        de, en = _pair("Werkstudent Autonome Systeme", "Working Student Automated Systems")
        assert len(main._dedup_cross_source([de, en])) == 2


class TestAMergedCopyLeavesAnAuditRow:
    def test_before_the_filters_the_row_names_the_copy_it_went_with(self, offline_filter):
        a = _job("Working Student Data Science (m/f/d)", "Acme GmbH", BONN, "linkedin", "li")
        b = _job("Working Student Data Science (m/w/d)", "Acme AG", BONN, "Greenhouse", "gh", EN + " More.")
        (kept,) = main._dedup_cross_source([a, b])
        other = "li" if kept["id"] == "gh" else "gh"
        out, audit = offline_filter([kept])
        (row,) = [r for r in audit if r["id"] == other]
        assert row["stage"] == "merged"
        assert row["into_id"] == kept["id"] and row["into_url"] == kept["url"]
        assert row["into_source"] == kept["source"] and row["into_title"] == kept["title"]
        assert row["url"] == f"https://example.org/job/{other}"

    def test_a_copy_seen_in_an_earlier_run_gets_no_new_row(self, offline_filter):
        a = _job("Working Student Data Science (m/f/d)", "Acme GmbH", BONN, "linkedin", "li")
        b = _job("Working Student Data Science (m/w/d)", "Acme AG", BONN, "Greenhouse", "gh", EN + " More.")
        (kept,) = main._dedup_cross_source([a, b])
        other = "li" if kept["id"] == "gh" else "gh"
        out, audit = offline_filter([kept], seen={other: "2026-12-01"})
        assert not [r for r in audit if r.get("stage") == "merged"]

    def test_copies_merged_in_two_steps_each_leave_a_row(self, offline_filter):
        rows = [_job(DLR_EN, "DLR", "Sankt Augustin, Germany", "DLR", "a", EN),
                _job(DLR_DE, "DLR", "Sankt Augustin, Germany", "DLR", "b", DE),
                _job(DLR_EN, DLR_LI, SANKT_AUGUSTIN, "linkedin", "c", EN),
                _job(DLR_DE, DLR_LI, SANKT_AUGUSTIN, "linkedin", "d", DE)]
        (kept,) = main._dedup_cross_source(rows)
        out, audit = offline_filter([kept])
        merged = {r["id"]: r["into_id"] for r in audit if r.get("stage") == "merged"}
        assert merged == {"b": "a", "c": "a", "d": "a"}

    def test_with_the_identity_switched_off_too(self, offline_filter, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SAME_JOB", "off")
        a = _job("Working Student Data (f/m/d)", "X", "Köln", "linkedin", "a")
        b = _job("Working Student Data (m/w/d)", "X GmbH", "Köln", "Greenhouse", "b")
        (kept,) = main._dedup_cross_source([a, b])
        other = "a" if kept["id"] == "b" else "b"
        out, audit = offline_filter([kept])
        merged = [r for r in audit if r.get("stage") == "merged"]
        assert [(r["id"], r["into_id"]) for r in merged] == [(other, kept["id"])]

    def test_in_the_last_merge_the_folded_copy_names_the_row_shown(self, no_kits, monkeypatch):
        monkeypatch.setattr(main, "_RUN_AUDIT", [])
        de = _scored(_job(DLR_DE, DLR_LI, SANKT_AUGUSTIN, "linkedin", "de", DE), 82, _german_ad=True)
        en = _scored(_job(DLR_EN, DLR_LI, SANKT_AUGUSTIN, "linkedin", "en", EN), 70)
        (row,) = main.node_rank({"scored": [de, en]})["top"]
        (audit,) = [r for r in main._RUN_AUDIT if r.get("stage") == "merged"]
        assert (audit["id"], audit["into_id"], audit["score"]) == ("de", "en", 82)


# -- 2. a cap the reason sets aside ------------------------------------------------------------------
# The model fills the cap field with a cap it weighed and dropped (2 of 15 jobs
# in the calibration of 2 December 2026). A reason that names that cap without
# saying it applied must keep the score: lowered, a 72 under the email
# threshold is never seen.
@pytest.fixture
def scoring(monkeypatch):
    import scorer
    for name in ("JOBHUNTER_SCORE_CAP", "JOBHUNTER_SCORE_CAP_REFUSE"):
        monkeypatch.delenv(name, raising=False)
    for key in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)
    return scorer


# Written reasons that name a cap and set it aside (146, the check of 4 December 2026).
SET_ASIDE = [
    ('Tier 1 Werkstudent data engineering; the 35 cap for 3+ years is not relevant here since the ad asks for none', 35),
    ('Tier 1 match. The 35 cap is avoided because experience is only preferred', 35),
    ('Strong match; cap of 35 for seniority not relevant', 35),
    ('Tier 1; 35 cap for stack mismatch not triggered', 35),
    ('Tier 1: Python and SQL match; cap 35 (3-4 years) not applicable as the ad says first experience', 35),
    ('Tier 2 junior data scientist, German B1 is enough so the cap at 20 does not apply', 20),
    ('Tier 2 junior role; cap at 50 for 2 years of experience does not apply because it is a wish', 50),
    ('Tier 1. Cap at 20 for German is not triggered: English is the working language', 20),
    ('Tier 1; capped at 35 only if the 3 years were mandatory, they are not', 35),
    ('Tier 1; capped at 50 were 2 years required, but they are a plus', 50),
    ('Tier 2, the 50 cap for two years is waived as internships count', 50),
    ('Junior role; German is a plus, so the German cap of 20 is not applied', 20),
    ('Junior role; German nice to have - cap of 20 for fluent German not applicable', 20),
    ('Tier 1 match, escaping the 35 cap as the stack fits', 35),
    ('Tier 1 match and clear of the 35 cap', 35),
    ('Tier 1 match: outside the scope of the 35 cap', 35),
    ('Tier 1 match, the 35 cap for a mismatched stack is irrelevant here', 35),
    ('Tier 1 match; the stack cap of 35 is not a concern', 35),
    ('Tier 1 match; the cap of 35 for a mismatched stack has no bearing', 35),
    ("Tier 1; a cap of 50 for two years was weighed but the ad says 'ideally'", 50),
    ('Tier 1; cap 50 for 2 years: the ad says ideally, so none', 50),
    ('Tier 1; capped at 50? The two years are only desirable', 50),
    ('Tier 2. Cap 35 for seniority: no. Cap 50 for experience: no.', 35),
    ('Tier 2. Cap 35 for seniority - not here. Good stack overlap.', 35),
    ('Tier 1, exempt from the 20 cap since German is optional', 20),
    ("Tier 1; the German C1 cap at 20 is lifted by 'English is sufficient'", 20),
    ('Tier 1; cap of 20 for German dropped: only B1 asked', 20),
    ('Tier 1; cap at 20 for German skipped: only B1 asked', 20),
    ('Tier 1; German B1 meets the bar, so cap at 20 is moot', 20),
    ("Tier 1; cap at 35 for 3 years overridden: 'or comparable project work'", 35),
    ('Tier 1 on-site Cologne. Experience cap at 50 unnecessary: 1 year asked', 50),
    ('Tier 1; cap at 50 for 2 years is borderline and I did not apply it', 50),
    ('Tier 1; I did not apply the cap at 50 for two years', 50),
    ('Tier 1; I chose not to apply the 50 cap', 50),
    ('Tier 1; decided against the 50 cap', 50),
    ('Tier 1; the 35 cap was set aside', 35),
    ('Tier 1; cap at 35 set aside as the 3 years are a wish', 35),
    ('Tier 1; ignoring the cap at 35 as the 3 years are a wish', 35),
    ('Tier 1; cap at 35 disregarded, 3 years are a wish', 35),
    ('Tier 1; cap at 35 does not bind', 35),
    ('Tier 1; cap at 35 for 3 years fails to apply', 35),
    ('Tier 1; cap at 35 hardly applies', 35),
    ('Tier 1; no need for the cap at 35', 35),
    ('Tier 1; the cap at 35 is out of the question', 35),
    ('Tier 1; cap at 35 in theory, yet the ad says nice to have', 35),
    ('Tier 1; a strict reading gives a cap at 35, a fair one does not', 35),
    ('Tier 1; nominally capped at 35, in practice a student role', 35),
    ('Tier 1; technically capped at 50 for 2 years but they accept students, kept at 72', 50),
    ('Tier 1; 2 years desirable (cap at 50 for required only)', 50),
    ('Tier 1; 2 years desirable; cap at 50 for required years only', 50),
    ('Tier 1; cap at 50 needs required years, these are desirable', 50),
    ('Tier 1; cap at 50 requires mandatory years; here optional', 50),
    ('Tier 1; cap at 50 reserved for mandatory years', 50),
    ('Tier 1; cap at 50 applies to mandatory years only and these are optional', 50),
    ('Tier 1; cap at 20 applies to fluent German demands only; this ad asks B1', 20),
    ('Tier 1; above the 35 cap threshold as the stack matches', 35),
    ('Tier 1; neither the 35 cap nor the 50 cap applies', 50),
    ('Tier 1; the 35 cap and the 50 cap do not apply', 35),
    ('Tier 1; caps at 35 and 50 both checked and rejected', 35),
    ('Tier 1; 35 cap (3+ years) and 50 cap (2 years) both not met', 35),
    ('Tier 1; German: cap at 20 no, B1 suffices', 20),
    ('Tier 1; fluent German not demanded, hence no cap. Stack: cap at 35 not reached', 35),
    ('Tier 1; cap at 35 unwarranted', 35),
    ('Tier 1; cap at 35 unjustified', 35),
    ('Tier 1; cap at 35 unneeded', 35),
    ("Tier 1; cap at 35 doesn't fit", 35),
    ('Tier 1; cap at 35 ruled out', 35),
    ('Tier 1; cap at 35 excluded', 35),
    ('Tier 1; cap at 35 is wrong here', 35),
    ('Tier 1; a cap at 35 seems too harsh, kept tier score', 35),
    ('Kein Cap bei 35, da nur erste Erfahrung', 35),
    ('Tier 1; Cap at 35 nicht anwendbar', 35),
    ('Tier 1; the ad is short of triggering the cap at 35', 35),
    ('Tier 1; falls below the bar for the 50 cap', 50),
    ('Tier 1; stays under the bar of the 50 cap', 50),
    ('Tier 1 (cap at 50 not triggered)', 50),
    ('Tier 1 [no cap at 50]', 50),
    ('Tier 1 - cap 50 n/a', 50),
    ('Tier 1, cap 50 N/A, strong stack', 50),
    ('Tier 1; cap=50 not applied', 50),
    ('Tier 1; cap: 50 not applied', 50),
    ('Tier 1; cap: none (50 considered)', 50),
    ('Tier 1; cap at 20 would need C1 German', 20),
    ('Tier 1; cap at 20 requires C1 German which is absent', 20),
    ('Tier 1; cap at 20 reserved for C1 German', 20),
    ('Tier 1; cap at 20 absent C1 German demand', 20),
    ('Tier 1; cap at 20 for German C1 if required', 20),
    ('Tier 1; capped at 20, if German is required', 20),
    ('Tier 1; had German been required, capped at 20', 20),
    ('Tier 1; the 50 cap was checked: fine', 50),
    ('Tier 1; were this full-time, cap at 15', 15),
    ('Tier 1; a PhD post gets cap at 15, this is a student job', 15),
    ('Tier 1; cap at 15 is for PhD posts, this is a student job', 15),
    ('Tier 1; cap at 25 is for off-target roles, this one is on target', 25),
    ('Tier 1; cap at 25 only for off-target roles', 25),
    ('Tier 1; off-target cap at 25 is beside the point', 25),
    ('Tier 1; under other circumstances capped at 35', 35),
    ('Tier 1; in the worst case capped at 35', 35),
    ('Tier 1; at worst capped at 50', 50),
    ('Tier 1; arguably capped at 50, I read it as optional', 50),
    ('Tier 1; one could argue capped at 50', 50),
    ('Tier 1; some would say capped at 50', 50),
    ('Tier 1; borderline for the cap at 50', 50),
    ('Tier 1; close to the cap at 50 but optional years', 50),
    ('Tier 1; nearly capped at 50', 50),
    ('Tier 1; almost capped at 50', 50),
    ('Tier 1; hardly capped at 50', 50),
    ('Tier 1; barely escapes the cap at 50', 50),
    ('Tier 1; cap at 50 for 2 years - desirable only, so score stays 78', 50),
    ('Tier 1; cap at 50 (2 years) - desirable only', 50),
    ('Tier 1; cap at 50, 2 years, desirable only, not applied', 50),
    ('Tier 1; experience cap at 50, yet only desirable, so not applied', 50),
    ('Tier 1; the 2 years would mean a cap at 50', 50),
    ('Tier 1; the 2 years suggest a cap at 50 but are optional', 50),
    ('Tier 1; the 2 years point to a cap at 50 but are optional', 50),
    ("Tier 1; cap at 50 for experience overruled by 'or equivalent'", 50),
    ("Tier 1; cap at 50 for experience offset by 'or equivalent'", 50),
    ("Tier 1; cap at 50 for experience cancelled by 'or equivalent'", 50),
    ("Tier 1; cap at 50 for experience negated by 'or equivalent'", 50),
    ('Tier 1; cap at 50 for experience void', 50),
    ('Tier 1; cap at 50 for experience withdrawn', 50),
    ('Tier 1; cap at 50 for experience: withdrawn', 50),
    ('Tier 1; cap at 50 for experience → not applied', 50),
    ('Tier 1; cap at 50 for experience - not applied', 50),
    ('Tier 1; cap at 50 for experience; not applied', 50),
    ('Tier 1; cap at 50 for experience. Not applied.', 50),
    ('Tier 1; cap at 50 for experience, not applied', 50),
    ('Tier 1; cap at 50 for experience was not applied', 50),
    ("Tier 1; cap at 50 for experience isn't applied", 50),
    ('Tier 1; cap at 50 for experience is not being applied', 50),
    ('Tier 1; cap at 50 for experience is not enforced', 50),
    ('Tier 1; cap at 50 for experience is not imposed', 50),
    ('Tier 1; cap at 50 for experience is not needed', 50),
    ('Tier 1; cap at 50 for experience is not warranted', 50),
    ('Tier 1; cap at 50 for experience is not justified', 50),
    ('Tier 1; cap at 50 for experience is not in play', 50),
    ('Tier 1; cap at 50 for experience is not invoked', 50),
    ('Tier 1; cap at 50 for experience is not required', 50),
    ('Tier 1; cap at 50 for experience is not appropriate', 50),
    ('Tier 1; cap at 50 for experience does not come into play', 50),
    ('Tier 1; cap at 50 for experience does not kick in', 50),
    ('Tier 1; cap at 50 for experience does not hold', 50),
    ('Tier 1; cap at 50 for experience does not bite', 50),
    ('Tier 1; cap at 50 for experience can be ignored', 50),
    ('Tier 1; cap at 50 for experience is ignored', 50),
    ('Tier 1; cap at 50 for experience is skipped', 50),
]
# Written reasons that say a cap applied (34, the same check). A miss only keeps the model's score.
SAID = [
    ('Capped at 20: requires C1 German', 20),
    ('capped at 35 for the stack', 35),
    ('CAP AT 50', 50),
    ('Tier 2 cap 35', 35),
    ('domain cap 20 applies', 20),
    ('the 50 cap applies', 50),
    ('Cap of 25, off-target', 25),
    ('Capped at 15 - PhD position', 15),
    ('Capped to 35 (3+ years)', 35),
    ('Hard cap at 20 due to fluent German', 20),
    ('Capped at 20, not 35', 20),
    ('Boosts cannot lift it past the 25 cap', 25),
    ('Limited by the 50 cap', 50),
    ('capping at 20', 20),
    ('caps it at 20', 20),
    ('limited to 20', 20),
    ('a ceiling of 20', 20),
    ('maximum 35', 35),
    ('Capped at 20 because the ad is not in English and no German-optional wording', 20),
    ('Capped at 35: no relevant stack', 35),
    ('Capped at 50: no data component', 50),
    ('Capped at 20 - could not find any English option', 20),
    ('Capped at 35; would otherwise be 78', 35),
    ('Capped at 35, would otherwise be 78', 35),
    ('Capped at 35 (would be 78 without it)', 35),
    ('Capped at 20 since German C1 cannot be avoided', 20),
    ("Capped at 50 if I read '2 years' right, which I do", 50),
    ('Cap 35 applies, not waived', 35),
    ('Not Tier 1; capped at 35', 35),
    ('No data work, capped at 25', 25),
    ('Without a data component it is capped at 35', 35),
    ('Should be capped at 20: C1 German', 20),
    ('Must be capped at 20: C1 German', 20),
    ('Likely a C1 demand, capped at 20', 20),
]

# The four emailed jobs of the week whose reason said the cap applied while the
# score stood above it: they are still lowered.
PRODUCTION = [
    (45, 20, "Capped at 20: requires business-fluent C1 German"),
    (55, 35, "Tier 1 internship but capped at 35: research-track framing"),
    (62, 20, "Tier 1 internship, real estate domain, domain cap 20 applies"),
    (72, 50, "Tier 2 junior software engineer, capped at 50: no data component"),
]
CALIBRATION = [
    (72, 35, "Tier 1 Werkstudent Data Engineering match, starts at 70 for adjacent stack (Airflow/dbt/Snowflake "
             "not in core DS profil"),
    (82, 50, "Entry-level full-time (Vollzeit) Junior Data Scientist, 0-2 years scope, starts at 80 (Tier 1 form), "
             "scikit-learn/XGBoos"),
]


class TestACapTheReasonSetsAsideKeepsTheScore:
    @pytest.mark.parametrize("reason,cap", SET_ASIDE)
    def test_the_reading_finds_no_cap_that_applied(self, scoring, reason, cap):
        assert cap not in scoring._caps_named_in_words(reason)

    @pytest.mark.parametrize("reason,cap", SET_ASIDE)
    def test_a_score_above_that_cap_field_stays(self, scoring, reason, cap):
        j = {"title": "Werkstudent Data Engineering", "description": "Python and SQL. English-speaking team."}
        assert scoring._check_cap(j, 72, reason, cap) == 72
        assert scoring.SCORE_CHECKS["capped"] == 0

    @pytest.mark.parametrize("score,cap,reason", PRODUCTION)
    def test_the_emailed_jobs_whose_reason_says_the_cap_are_still_lowered(self, scoring, score, cap, reason):
        j = {"title": "Werkstudent Data Science", "description": "Python and SQL."}
        assert scoring._check_cap(j, score, reason, cap) == cap
        assert scoring.SCORE_CHECKS["capped"] == 1

    @pytest.mark.parametrize("score,cap,reason", CALIBRATION)
    def test_the_two_calibration_jobs_stay(self, scoring, score, cap, reason):
        j = {"title": "Werkstudent Data Engineering", "description": "Python and SQL."}
        assert scoring._check_cap(j, score, reason, cap) == score

    @pytest.mark.parametrize("reason,cap", [
        ("Capped at 20: requires business-fluent C1 German", 20),
        ("capped at 35 for the stack", 35),
        ("CAP AT 50", 50),
        ("domain cap 20 applies", 20),
        ("the 50 cap applies", 50),
        ("Capped at 15 - PhD position", 15),
        ("Capped to 35 (3+ years)", 35),
        ("Hard cap at 20 due to fluent German", 20),
        ("Capped at 20, not 35", 20),
        ("Boosts cannot lift it past the 25 cap", 25),
        ("Capped at 35: no relevant stack", 35),
        ("Capped at 50: no data component", 50),
        ("Capped at 20 because the ad is not in English and no German-optional wording", 20),
        ("Must be capped at 20: C1 German", 20),
    ])
    def test_wordings_that_say_the_cap_applied_are_read(self, scoring, reason, cap):
        assert cap in scoring._caps_named_in_words(reason)

    @pytest.mark.parametrize("reason,cap", [
        ("Capped at 50 for 2 years; the 35 cap for the stack does not apply", 50),
        ("Capped at 20: C1 German. The 35 cap is not relevant", 20),
    ])
    def test_a_cap_set_aside_in_another_sentence_leaves_the_one_that_applied(self, scoring, reason, cap):
        assert scoring._caps_named_in_words(reason) == frozenset({cap})

    @pytest.mark.parametrize("reason", [
        "Tier 1; cap at 50 for experience. Not applied.",
        "Tier 1; cap at 50 for experience; not applied",
        "Tier 1; cap at 50 for experience → not applied",
        "Tier 1; cap at 50 for experience. N/A.",
    ])
    def test_a_set_aside_in_the_next_bare_sentence_belongs_to_the_cap(self, scoring, reason):
        assert scoring._caps_named_in_words(reason) == frozenset()

    def test_a_sentence_that_goes_on_about_something_else_is_no_set_aside(self, scoring):
        assert scoring._caps_named_in_words("Capped at 50: no data component. Not Tier 1 either.") == {50}

    # Real reasons of the week to 1 December: words that describe the job, not
    # the cap, keep a cap that applied ("requirements are not met", "excluded",
    # "absent", "suggests", the prompt's "cannot lift ... above 25-cap").
    @pytest.mark.parametrize("reason,cap", [
        ("Capped at 20: Trainee is a quasi-dual-study pathway (not Werkstudent/internship/entry junior), and core "
         "cloud/data/architecture requirements are not met", 20),
        ("Capped at 15: thesis/Abschlussarbeit employment form is explicitly excluded; domain is materials science", 15),
        ("Capped at 20: role explicitly in Financial Risk / actuarial domain (marked excluded); acceptable form "
         "(Praktikant/Werkstudent) but zero domain exposure.", 20),
        ("Wrong employment form: internship in ADAS/automotive engineering domain with zero exposure in profile. "
         "Domain knowledge required but absent (CAP at 20 for domain + seniority mismatch).", 20),
        ("Dortmund is in-scope location but cannot lift an off-target role above 25-cap", 25),
        ("Capped at 25 (off-target), slight boost for AI mention (insufficient to lift above 35 cap)", 25),
        ("Tier 1 Data Analyst match, SQL + Power BI dashboarding (+15), strong Python (+10), remote/hybrid in "
         "Germany assumed (+5), but CAP AT 50 applied: role demands ERP/MRP manufacturing domain knowledge (zero "
         "exposure, the candidate is data/AI not manufacturing OT), and 'large datasets' + 'global team' suggests "
         "mid-level not entry-level", 50),
    ])
    def test_real_reasons_whose_negations_describe_the_job_keep_the_cap(self, scoring, reason, cap):
        assert cap in scoring._caps_named_in_words(reason)

    @pytest.mark.parametrize("reason,cap", [
        ("Capped at 50 for 2 years not met by the candidate", 50),
        ("Capped at 35 for a stack that is not relevant to data work", 35),
        ("Capped at 15 for an employment form excluded by the rules", 15),
    ])
    def test_after_the_verb_such_words_describe_the_job(self, scoring, reason, cap):
        assert cap in scoring._caps_named_in_words(reason)

    def test_a_real_reason_that_doubts_its_own_cap_keeps_the_score(self, scoring):
        reason = ("CAP AT 20 also applies: role restricts to Maschinenbau/Mechatronik/Informatik, and the candidate "
                  "is Computer Engineering (B.Sc.) — 'oder vergleichbar' likely covers him, but JD shows no evidence")
        assert 20 not in scoring._caps_named_in_words(reason)


# -- 3. a plus said of something else -----------------------------------------------------------------
# A softener softens only the demand it is said of: the same language, the same
# clause. Lines as one requirement of an English ad, the candidate's German at B1.
PRE = ("We are looking for a working student in data science. You will build pipelines with Python.\n"
       "Requirements:\n- Python and SQL\n- ")
SUF = "\n- Enrolled student\nWe offer flexible hours."


@pytest.fixture
def german(monkeypatch):
    import scorer
    for name in ("JOBHUNTER_GERMAN_PHRASES", "JOBHUNTER_GERMAN_WORDINGS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1")

    def demand(line):
        text = PRE + line + SUF
        return bool(scorer._requires_fluent_german(text.lower(), text))
    demand.scorer = scorer
    return demand


# The lists of the check's constructed lines (27 German demands, 21 other clauses, 9 joins).
HARD_DE = ["Fluent German", "Fluent German required", "German C1", "German (C1) required", "German at C2 level",
           "Native German speaker", "Very good German skills", "Good German skills", "German B2",
           "Very good German skills (minimum B2)", "German (min. C1)", "Business fluent German", "Proficiency in German",
           "Excellent German", "C1 level German", "German skills at B2 level", "Fließende Deutschkenntnisse",
           "Sehr gute Deutschkenntnisse", "Gute Deutschkenntnisse", "Deutsch C1", "Deutsch (C1)",
           "Deutschkenntnisse auf C1-Niveau", "Verhandlungssichere Deutschkenntnisse", "Deutsch mindestens B2",
           "Muttersprache Deutsch", "Deutsch fließend in Wort und Schrift", "Sehr gute Deutschkenntnisse (mindestens C1)"]
OTHER_PLUS = ["English is a plus", "Spanish desirable", "English optional", "SAP knowledge is a plus",
              "experience with Tableau is desirable", "a driving licence is an advantage",
              "Englischkenntnisse wünschenswert", "Französisch ist ein Plus", "Erfahrung mit Power BI wünschenswert",
              "Preferred Qualifications: SAP", "Wünschenswert: SAP", "Idealerweise Erfahrung mit SQL"]
JOINS = [", ", "; ", ". ", "\n- ", " - ", " and ", " (", " | ", " "]
# A heading or an adverb that opens the clause covers what follows it in that
# clause: "Wünschenswert: SAP and Business fluent German" asks for German as a
# wish. Read soft on purpose (the check counted such lines as demands).
OPENS_THE_CLAUSE = ("Preferred Qualifications: SAP", "Wünschenswert: SAP", "Idealerweise Erfahrung mit SQL")


class TestAPlusSaidOfSomethingElse:
    def test_the_checks_lines_keep_every_phrase_list_demand(self, german):
        scorer = german.scorer
        missed, n = [], 0
        for a in HARD_DE:
            alone = PRE + a + SUF
            if scorer._german_demand_hit(alone.lower(), alone) is None:
                continue                # read by the level reader alone: not this rule
            for b in OTHER_PLUS:
                for join in JOINS:
                    close = ")" if join == " (" else ""
                    for line in (a + join + b + close, b + join + a + close):
                        if line.startswith(b) and join in (" and ", " ") and b in OPENS_THE_CLAUSE:
                            continue
                        n += 1
                        if not german(line):
                            missed.append(line)
        assert n > 3000 and missed == []

    @pytest.mark.parametrize("line", [
        "Fluent German required (English is a plus)",
        "Fluent German and English is a plus",
        "Fluent German required - SAP knowledge is a plus",
        "Native German speaker (Spanish desirable)",
        "German C1 | English optional",
        "Very good German skills (minimum B2) and experience with Tableau is desirable",
        "Sehr gute Deutschkenntnisse | Englischkenntnisse wünschenswert",
        "Verhandlungssichere Deutschkenntnisse - Erfahrung mit Power BI wünschenswert",
        "Gute Deutschkenntnisse (a driving licence is an advantage)",
        "Fluent German English is a plus",
        "English is a plus - C1 level German",
        "English is a plus - Business fluent German",
        "Fluent German and English optional",
        "Fluent German and Englischkenntnisse wünschenswert",
    ])
    def test_the_checks_examples_are_demands(self, german, line):
        assert german(line)

    @pytest.mark.parametrize("line", [
        "Fluent German - English B1 is enough",
        "Business fluent German - English (B1)",
        "Sehr gute Deutschkenntnisse - Englisch B1",
        "Native German speaker | English B1 is enough",
        "Proficiency in German - English B1 is enough",
    ])
    def test_the_level_of_another_language_behind_a_dash_is_not_germans(self, german, line):
        assert german(line)

    @pytest.mark.parametrize("line", [
        # the five soft wordings of the week to 1 December
        "German native-level skills are highly welcome",
        "Fluency in German desirable",
        "Very good German skills (minimum B1)",
        "Fluent English required (minimum C1 level). German language skills are a plus",
        # a plus that is German's own
        "German and English skills are a plus",
        "Sehr gute Deutsch- und Englischkenntnisse wünschenswert",
        "Deutsch und Englischkenntnisse wünschenswert",
        "Fluent German (C1) is a plus",
        "German native-level skills would be an asset",
        "Business fluent German is a strong plus",
        "Fluent German - a plus",
        "Ideally fluent German",
        "Plus: fluent German",
        "Idealerweise sehr gute Deutschkenntnisse",
        "Erfahrung mit SQL und idealerweise sehr gute Deutschkenntnisse",
        "German or English at C1 level",
        "No fluent German required",
        # a heading or adverb that opens the clause covers what follows
        "Wünschenswert: SAP and Business fluent German",
        "Idealerweise Erfahrung mit SQL and C1 level German",
    ])
    def test_a_plus_that_is_germans_own_stays_soft(self, german, line):
        assert not german(line)

    @pytest.mark.parametrize("line", [
        "German is a plus - Fluent English required", "Deutsch von Vorteil | Sehr gute Englischkenntnisse",
        "German skills desirable (English C1)", "Deutschkenntnisse wünschenswert - Englisch C1",
        "German is optional and Excellent English", "Fluent English required (German welcome)",
    ])
    def test_a_soft_german_next_to_another_languages_demand_stays_soft(self, german, line):
        assert not german(line)


# -- 4. a job the model left without a score, whose source does not list it again ---------------------
# The sources asked by time window (JobSpy, Arbeitsagentur, Adzuna, the second
# run of a day) do not list a job again. Kept as an id only, such a job was
# never judged and never named. Its row is now kept for the next runs.
import copy
import os
import re
from types import SimpleNamespace as NS


def _model(score_of):
    """A fake model: score_of(title) gives the score, or None to leave the job out of the answer.
    Each verdict carries the key of the job at its index (2026-12-09, answer_keys)."""
    calls = []

    class _Messages:
        @staticmethod
        def create(**kw):
            calls.append(kw)
            titles = re.findall(r"^\[\d+\] Title: (.*)$", kw["messages"][0]["content"], re.M)
            entries = keyed_entries([{"index": i, "score": score_of(t), "reason": "Tier 1 match"}
                                     for i, t in enumerate(titles) if score_of(t) is not None], kw)
            return NS(content=[NS(type="text", text=json.dumps({"scores": entries}))], stop_reason="end_turn",
                      usage=None)
    return NS(messages=_Messages(), calls=calls)


@pytest.fixture
def world(monkeypatch):
    """The real graph and nodes; every state file in memory, a fake model, no network."""
    import graph
    import metrics
    import notifier
    import scorer
    import sweep
    store = {}

    def key(name):
        return os.path.basename(str(name))

    monkeypatch.setattr(main.storage, "read_text", lambda name: store.get(key(name)))
    monkeypatch.setattr(main.storage, "write_text", lambda name, text: store.__setitem__(key(name), text))
    monkeypatch.setattr(main.storage, "append_line",
                        lambda name, line: store.__setitem__(key(name), store.get(key(name), "") + line + "\n"))
    monkeypatch.setattr(main, "_fill_missing_bodies", lambda jobs: [])
    monkeypatch.setattr(main, "_skill_radar", lambda jobs: None)
    monkeypatch.setattr(main, "add_to_notion", lambda top: None)
    monkeypatch.setattr(config, "is_catchup", lambda today=None: False)
    monkeypatch.setattr(application_kit, "enrich_with_kits", lambda top, persist=True: None)
    monkeypatch.setattr(metrics, "publish", lambda **kw: None)
    monkeypatch.setattr(sweep, "save", lambda: None)
    monkeypatch.setattr(sweep, "begin", lambda: None)
    monkeypatch.setattr(scorer.time, "sleep", lambda s: None)
    for name in ("JOBHUNTER_SCORE_RETRY_ROWS", "JOBHUNTER_SCORE_RETRY_EXEMPT", "JOBHUNTER_SCORE_REASK",
                 "JOBHUNTER_SAME_JOB", "DISABLE_BATCH_API"):
        monkeypatch.delenv(name, raising=False)
    emails = []

    def send(jobs, warnings=None, notes=None, by_hand=None):
        emails.append({"jobs": [j["id"] for j in jobs], "warnings": list(warnings or []),
                       "html": notifier._build_html(jobs, warnings, notes, by_hand)})
        return True
    monkeypatch.setattr(main, "send_email", send)

    def run(rows, score_of):
        monkeypatch.setattr(main, "scrape_all", lambda: copy.deepcopy(rows))
        monkeypatch.setattr(scorer, "client", _model(score_of))
        before = len(emails)
        graph.build_graph({"scrape": main.node_scrape, "filter": main.node_filter, "score": main.node_score,
                           "rank": main.node_rank, "notify": main.node_notify,
                           "persist": main.node_persist}).invoke({"dry_run": False}, {"recursion_limit": 25})
        return emails[-1] if len(emails) > before else None

    run.store = store
    run.seen = lambda: json.loads(store.get("seen_jobs.json") or "{}")
    return run


GONE = _job("Working Student MLOps (m/f/d)", "Epsilon GmbH", BONN, "indeed", "gone-1", EN * 2,
            posted_at=_ago(hours=5))
OTHERS = [_job("Intern NLP Research (m/f/d)", "Eta GmbH", BONN, "indeed", "o1", EN * 2, posted_at=_ago(hours=5)),
          _job("Working Student Computer Vision (m/f/d)", "Theta GmbH", BONN, "indeed", "o2", EN * 2,
               posted_at=_ago(hours=5)),
          _job("Working Student Data Platform (m/f/d)", "Iota GmbH", BONN, "indeed", "o3", EN * 2,
               posted_at=_ago(hours=5))]


def _leaves_out(title):
    return lambda t: None if t == title else 70


class TestAJobWithoutAScoreIsJudgedAgainOrNamed:
    def test_it_is_judged_in_the_next_run_although_its_source_does_not_list_it(self, world):
        first = world([GONE, OTHERS[0]], _leaves_out(GONE["title"]))
        assert first["jobs"] == ["o1"] and "gone-1" not in world.seen()
        second = world([OTHERS[1]], lambda t: 70)            # the source asked by time window lists only o2
        assert sorted(second["jobs"]) == ["gone-1", "o2"]
        assert "gone-1" in world.seen()
        assert json.loads(world.store["score_retry.json"]) == {}

    def test_after_its_last_attempt_it_is_named_with_title_company_and_link(self, world):
        out = _leaves_out(GONE["title"])
        world([GONE, OTHERS[0]], out)
        world([OTHERS[1]], out)
        third = world([OTHERS[2]], out)
        named = [w for w in third["warnings"] if "not tried again" in w]
        assert named and GONE["title"] in named[0] and "Epsilon GmbH" in named[0] and GONE["url"] in named[0]
        assert GONE["url"] in third["html"]
        assert "gone-1" in world.seen()
        assert json.loads(world.store["score_retry.json"]) == {}
        assert json.loads(world.store["score_retry_jobs.json"]) == {}

    def test_the_email_says_the_next_runs_try_it_also_unlisted(self, world):
        first = world([GONE, OTHERS[0]], _leaves_out(GONE["title"]))
        assert any("also if the source no longer lists" in w for w in first["warnings"])

    def test_the_kept_row_is_bounded(self, world):
        big = dict(GONE, description=EN * 200, _track="AI", _private_note="x")
        world([big, OTHERS[0]], _leaves_out(GONE["title"]))
        (row,) = json.loads(world.store["score_retry_jobs.json"]).values()
        assert row["id"] == "gone-1" and row["url"] == GONE["url"] and row["title"] == GONE["title"]
        assert len(row["description"]) == main._SCORE_RETRY_TEXT_CHARS
        assert "_track" not in row and "_private_note" not in row and "score" not in row

    def test_the_switch_keeps_ids_only(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SCORE_RETRY_ROWS", "off")
        world([GONE, OTHERS[0]], _leaves_out(GONE["title"]))
        assert "score_retry_jobs.json" not in world.store
        second = world([OTHERS[1]], lambda t: 70)
        assert second["jobs"] == ["o2"] and "gone-1" not in world.seen()

    def test_a_job_its_source_lists_again_is_read_from_the_source(self, world):
        world([GONE, OTHERS[0]], _leaves_out(GONE["title"]))
        fresh = dict(GONE, description=EN * 3 + " New text.")
        second = world([fresh], lambda t: 70)
        assert second["jobs"] == ["gone-1"]

    def test_a_job_seen_meanwhile_is_not_brought_back(self, world):
        world([GONE, OTHERS[0]], _leaves_out(GONE["title"]))
        seen = world.seen()
        seen["gone-1"] = "2026-12-04"
        world.store["seen_jobs.json"] = json.dumps(seen)
        second = world([OTHERS[1]], lambda t: 70)
        assert second["jobs"] == ["o2"]


class TestTheRetryCount:
    @pytest.fixture
    def files(self, monkeypatch):
        store = {}
        monkeypatch.setattr(main.storage, "read_text", lambda name: store.get(os.path.basename(str(name))))
        monkeypatch.setattr(main.storage, "write_text",
                            lambda name, text: store.__setitem__(os.path.basename(str(name)), text))
        monkeypatch.delenv("JOBHUNTER_SCORE_RETRY_ROWS", raising=False)
        return store

    def test_a_copy_kept_under_another_id_goes_on_counting(self, files):
        files["score_retry.json"] = json.dumps({"li": 1})
        job = dict(_job("Working Student Data", id="in"), _merged_ids=["li"])
        assert main._score_retry_update([job]) == {"in"}
        assert json.loads(files["score_retry.json"]) == {"in": 2}
        files["score_retry.json"] = json.dumps({"li": main._SCORE_RETRY_MAX - 1})
        assert main._score_retry_update([job]) == set()

    def test_ids_alone_are_counted_as_before(self, files):
        assert main._score_retry_update(["a", "b"]) == {"a", "b"}
        assert json.loads(files["score_retry.json"]) == {"a": 1, "b": 1}

    def test_a_retry_file_that_cannot_be_written_keeps_the_jobs_unseen(self, files, monkeypatch):
        def boom(name, text):
            raise OSError("no space")
        monkeypatch.setattr(main.storage, "write_text", boom)
        assert main._score_retry_update([_job("Working Student Data", id="a")]) == {"a"}

    @pytest.mark.parametrize("raw", ['["a", "b"]', "7", '"text"', '{"a": {"n": 1}}', '{"a": "2"}', "null", "{not json"])
    def test_old_or_odd_retry_files_do_not_stop_a_run(self, files, raw):
        files["score_retry.json"] = raw
        files["score_retry_jobs.json"] = raw
        assert main._score_retry_update([_job("Working Student Data", id="a")]) in ({"a"}, set())
        assert isinstance(main._score_retry_rows({}, []), list)

    def test_kept_rows_come_back_when_the_count_cannot_be_read(self, files):
        row = main._retry_row(_job("Working Student MLOps", "Epsilon GmbH", id="w1"))
        files["score_retry_jobs.json"] = json.dumps({"w1": row})
        files["score_retry.json"] = "{not json"
        assert [r["id"] for r in main._score_retry_rows({}, [])] == ["w1"]
        # 2026-12-10: a kept row whose count is missing comes back too (the count file was
        # replaced or written apart from it); a job judged or given up meanwhile is seen.
        files["score_retry.json"] = json.dumps({"other": 1})          # readable, without w1's count
        assert [r["id"] for r in main._score_retry_rows({}, [])] == ["w1"]
        assert main._score_retry_rows({"w1": "2026-12-10"}, []) == []

    def test_when_the_count_cannot_be_read_every_job_without_a_score_is_named(self, monkeypatch):
        import scorer
        def down(name):
            raise OSError("down")
        monkeypatch.setattr(main.storage, "read_text", down)
        monkeypatch.setattr(main, "score_jobs", lambda jobs: jobs)
        monkeypatch.setattr(main, "_RUN_AUDIT", [])
        failed = dict(_job("Working Student MLOps", "Epsilon GmbH", id="f1"), score=0,
                      reason=f"{scorer.SCORER_FAILED_PREFIX} no score returned")
        out = main.node_score({"new_jobs": [failed]})
        assert any(failed["url"] in w and "Epsilon GmbH" in w for w in out["health_warnings"])


# -- 5. a role emailed for one town, the same title in another town ---------------------------------
# When the emailed record and the new ad both name a place and the places
# differ, the ad goes through, and its row says it is the same role at another
# site, with the earlier town. A record without a place (written before
# 2026-12-01) blocks what main blocks: the same company and title key, the
# loose key, the link.
import notifier


def _record(j, at, **kw):
    rec = main._shown_record(j, "top", at)
    rec.update(kw)
    return rec


def _old_record(j, at):
    """A record of the emailed log as written before 2026-12-01: no place, no copies."""
    return {"key": main._digest_key(j), "url_hash": main._url_hash(j), "title": j["title"], "company": j["company"],
            "source": j["source"], "shown_at": at}


@pytest.fixture
def emailed_filter(monkeypatch):
    """node_filter offline over an emailed log of records. Returns (jobs let through, {id: drop note})."""
    for name in ("JOBHUNTER_SAME_JOB", "JOBHUNTER_OTHER_SITE", "JOBHUNTER_SCORE_RETRY_EXEMPT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "_fill_missing_bodies", lambda jobs: [])
    monkeypatch.setattr(main, "_skill_radar", lambda jobs: None)
    monkeypatch.setattr(config, "is_catchup", lambda today=None: False)

    def run(records, jobs, digested=None):
        log = "".join(json.dumps(r) + "\n" for r in records)
        monkeypatch.setattr(main.storage, "read_text",
                            lambda name: log if str(name).endswith("shown_jobs.jsonl") else None)
        monkeypatch.setattr(main, "load_digested", lambda: dict(digested or {}))
        jobs = [dict(j) for j in jobs]
        main.node_filter({"seen": {}, "all_jobs": jobs})
        drops = {r["id"]: r.get("why", "") for r in main._RUN_AUDIT if r.get("filter") == "Already-digested filter"}
        return {j["id"]: j for j in jobs if j["id"] not in drops}, drops
    return run


MUNICH = _job("Werkstudent Data Science (m/w/d) - München", "Acme Analytics GmbH", "München, Germany", "linkedin",
              "muc", EN, posted_at=_ago(days=60))
ELSEWHERE = [
    _job("Werkstudent Data Science (m/w/d) - Köln", "Acme Analytics", "Köln, Germany", "indeed", "koeln", EN),
    _job("Werkstudent Data Science (m/w/d)", "Acme Analytics", "Bonn, Germany", "indeed", "bonn", EN),
    _job("Working Student Data Science (f/m/d) in Bonn", "Acme Analytics", "Bonn, Germany", "indeed", "bonn-en", EN),
]


class TestTheSameRoleAtAnotherSite:
    def test_the_replays_case_goes_through_and_says_where_it_was_emailed(self, emailed_filter):
        through, drops = emailed_filter([_record(MUNICH, "2026-10-01T09:45:00+00:00")], ELSEWHERE)
        assert drops == {}
        for j in ELSEWHERE:
            site = through[j["id"]]["_other_site"]
            assert site[0]["towns"] == "München" and site[0]["date"] == "2026-10-01"

    def test_the_email_row_says_so(self, emailed_filter):
        through, _ = emailed_filter([_record(MUNICH, "2026-10-01T09:45:00+00:00")], ELSEWHERE[:1])
        html = notifier._build_html([_scored(through["koeln"], 70)])
        assert "Same role emailed before for another site: München (1 Oct 2026)" in html

    def test_the_same_place_still_blocks(self, emailed_filter):
        again = _job("Werkstudent Data Science (m/w/d)", "Acme Analytics", "München, Bavaria, Germany", "indeed",
                     "muc-2", EN)
        through, drops = emailed_filter([_record(MUNICH, "2026-10-01T09:45:00+00:00")], [again])
        assert "muc-2" in drops and "same job as" in drops["muc-2"]

    def test_an_ad_that_names_no_place_is_blocked_as_before(self, emailed_filter):
        vague = _job("Werkstudent Data Science (m/w/d)", "Acme Analytics", "Germany", "indeed", "de", EN)
        through, drops = emailed_filter([_record(MUNICH, "2026-10-01T09:45:00+00:00")], [vague])
        assert "de" in drops

    def test_the_same_title_and_key_at_another_site_goes_through(self, emailed_filter):
        a = _job("Working Student Data Science (m/f/d)", "Acme GmbH", "München, Germany", "linkedin", "a", EN)
        b = _job("Working Student Data Science (m/f/d)", "Acme GmbH", "Köln, Germany", "linkedin", "b", EN)
        c = _job("Working Student Data Science (m/f/d)", "Acme GmbH", "München, Germany", "indeed", "c", EN)
        through, drops = emailed_filter([_record(a, "2026-11-20T09:45:00+00:00")], [b, c],
                                        digested={main._digest_key(a): "2026-11-20"})
        assert "b" in through and through["b"]["_other_site"][0]["towns"] == "München"
        assert "c" in drops

    def test_a_key_of_the_30_day_memory_without_its_record_blocks_as_before(self, emailed_filter):
        a = _job("Working Student Data Science (m/f/d)", "Acme GmbH", "München, Germany", "linkedin", "a", EN)
        b = dict(a, id="b", location="Köln, Germany", url="https://example.org/job/b")
        through, drops = emailed_filter([], [b], digested={main._digest_key(a): "2026-11-20"})
        assert "b" in drops

    def test_a_site_shown_as_also_in_stays_blocked(self, emailed_filter):
        dus = _job("Werkstudent KI & Datenanalyse Vertrieb (all genders) - Düsseldorf",
                   "Beispiel Versicherung AG", "Düsseldorf, North Rhine-Westphalia, Germany", "linkedin", "dus", DE)
        rec = _record(dus, "2026-11-25T09:45:00+00:00", also_places=["Münster"])
        ms = _job("Werkstudent KI & Datenanalyse Vertrieb (all genders) - Münster",
                  "Beispiel Versicherung AG", "Nordrhein-Westfalen, Münster", "Adzuna", "ms", DE)
        koeln = dict(ms, id="k", title=ms["title"].replace("Münster", "Köln"), location="Köln, Germany",
                     url="https://example.org/job/k")
        through, drops = emailed_filter([rec], [ms, koeln])
        assert "ms" in drops
        assert through["k"]["_other_site"][0]["towns"] == "Düsseldorf, Münster"

    def test_a_copy_merged_in_this_run_at_another_site_does_not_block(self, emailed_filter):
        a = _job("Working Student Data Science (m/f/d)", "Acme GmbH", "München, Germany", "linkedin", "a", EN)
        kept = _job("Working Student Data Science", "Acme", "Köln, Germany", "Greenhouse", "k", EN,
                    _also=[main._copy_note(dict(a, id="li", location="Köln, Germany",
                                                url="https://example.org/job/li"))])
        through, drops = emailed_filter([_record(a, "2026-11-20T09:45:00+00:00")], [kept])
        assert "k" in through and through["k"]["_other_site"][0]["towns"] == "München"

    def test_the_link_of_an_emailed_job_always_blocks(self, emailed_filter):
        moved = dict(MUNICH, id="moved", location="Köln, Germany")
        through, drops = emailed_filter([_record(MUNICH, "2026-10-01T09:45:00+00:00")], [moved])
        assert "moved" in drops

    def test_the_switch_blocks_as_before(self, emailed_filter, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_OTHER_SITE", "off")
        through, drops = emailed_filter([_record(MUNICH, "2026-10-01T09:45:00+00:00")], ELSEWHERE)
        assert set(drops) == {"koeln", "bonn", "bonn-en"}

    def test_an_error_in_the_place_rule_leaves_the_keys_blocking(self, emailed_filter, monkeypatch):
        def broken(*a, **k):
            raise ValueError("broken")
        monkeypatch.setattr(main, "_emailed_identity_sites", broken)
        a = _job("Working Student Data", "X GmbH", "Köln, Germany", "Greenhouse", "a", EN)
        same = dict(a, id="s", url="https://example.org/job/s")
        through, drops = emailed_filter([_record(a, "2026-11-20T09:45:00+00:00")], [same])
        assert "s" in drops

    def test_the_mark_survives_the_last_merge(self, no_kits):
        site = [{"towns": "München", "date": "2026-10-01"}]
        de = _scored(_job(DLR_DE, DLR_LI, SANKT_AUGUSTIN, "linkedin", "de", DE), 82, _german_ad=True,
                     _other_site=site)
        en = _scored(_job(DLR_EN, DLR_LI, SANKT_AUGUSTIN, "linkedin", "en", EN), 70)
        (row,) = main.node_rank({"scored": [de, en]})["top"]
        assert row["id"] == "en" and row["_other_site"] == site

    def test_the_emailed_record_keeps_the_other_sites(self):
        j = _scored(_job("Werkstudent KI - Düsseldorf", "Beispiel Versicherung", "Düsseldorf, Germany", "linkedin", "d"), 70,
                    _also_places=["Münster"])
        assert main._shown_record(j, "top", "2026-12-04T09:45:00+00:00")["also_places"] == ["Münster"]


class TestARecordWithoutAPlaceBlocksWhatMainBlocks:
    def test_the_replays_case_with_a_record_of_the_old_format_goes_through(self, emailed_filter):
        through, drops = emailed_filter([_old_record(MUNICH, "2026-10-01T09:45:00+00:00")], ELSEWHERE)
        assert drops == {} and not any(j.get("_other_site") for j in through.values())

    def test_a_role_emailed_in_august_for_one_town_lets_its_new_ad_through(self, emailed_filter):
        old = _job("Werkstudent Data Innovation - Lab for Finance & Audit (m/w/d) in Düsseldorf",
                   "Beispiel Advisory GmbH", "", "linkedin", "d-old", EN)
        new = _job("Werkstudent Data Innovation - Lab for Finance & Audit (m/w/d)", "Beispiel Advisory GmbH",
                   "Deutschland", "Greenhouse", "d-new", EN)
        through, drops = emailed_filter([_old_record(old, "2026-08-26T08:27:45+00:00")], [new])
        assert "d-new" in through and drops == {}

    def test_the_same_key_the_loose_key_and_the_link_still_block(self, emailed_filter):
        x = _job("Working Student Data", "X GmbH", "Köln, Germany", "Greenhouse", "old", EN)
        same = dict(x, id="a", url="https://example.org/job/a", location="Bonn, Germany")
        loose = _job("Working Student Data (m/w/d)", "X AG", "Bonn, Germany", "linkedin", "b", EN)
        link = dict(x, id="c", title="Working Student Data Platform")
        through, drops = emailed_filter([_old_record(x, "2026-08-02T08:00:00+00:00")], [same, loose, link])
        assert set(drops) == {"a", "b", "c"}

    def test_another_spelling_of_a_job_of_the_old_log_is_emailed_once_more(self, emailed_filter):
        """The cost of following main for records without a place."""
        x = _job("Working Student Data", "X GmbH", "Köln, Germany", "Greenhouse", "old", EN)
        respelled = _job("Werkstudent Data", "X", "Köln, Germany", "indeed", "r", DE)
        through, drops = emailed_filter([_old_record(x, "2026-08-02T08:00:00+00:00")], [respelled])
        assert "r" in through


# -- 6. smaller findings ----------------------------------------------------------------------------
class TestAScoreThatIsNoWholeNumber:
    """It stopped the run further on; it now counts as left out (asked again,
    then retried), "72" and 72.0 read as 72, and a score is held to 0..100."""

    @pytest.fixture
    def judge(self, monkeypatch):
        import scorer
        for key in list(scorer.SCORE_CHECKS):
            monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)
        monkeypatch.setattr(scorer.time, "sleep", lambda s: None)
        monkeypatch.delenv("DISABLE_BATCH_API", raising=False)

        def run(score):
            entry = {"index": 0, "reason": "Tier 1 match"}
            if score != "MISSING":
                entry["score"] = score
            calls = []

            class _M:
                @staticmethod
                def create(**kw):
                    calls.append(kw)
                    return NS(content=[NS(type="text", text=json.dumps({"scores": keyed_entries([entry], kw)}))],
                              stop_reason="end_turn", usage=None)
            monkeypatch.setattr(scorer, "client", NS(messages=_M()))
            j = _job("Working Student Data Science", id="s1")
            out = scorer.score_jobs([j])
            return out[0]
        run.scorer = scorer
        return run

    @pytest.mark.parametrize("score", [None, 72.5, [72], True, "MISSING", "seventy", {"v": 72}])
    def test_it_counts_as_left_out(self, judge, score):
        j = judge(score)
        assert j["reason"].startswith(judge.scorer.SCORER_FAILED_PREFIX)

    @pytest.mark.parametrize("score,shown", [("72", 72), (72.0, 72), (150, 100), (-5, 0), (0, 0), (100, 100)])
    def test_a_number_is_read_and_held_to_the_scale(self, judge, score, shown):
        assert judge(score)["score"] == shown


class TestAnEmailedLogLineOfTheWrongShape:
    def test_a_key_that_is_a_number_does_not_stop_the_run(self, monkeypatch):
        lines = [json.dumps({"key": 5, "url_hash": 7}), json.dumps({"key": "a::b", "url_hash": "h"})]
        monkeypatch.setattr(main.storage, "read_text", lambda name: "\n".join(lines) + "\n")
        assert main._ever_shown_keys() == {"a::b"}
        assert main._ever_shown_url_hashes() == {"h"}


class TestEveryValueInTheEmailIsEscaped:
    X = '<script>alert(1)</script>"><img src=x onerror=1>'

    def test_the_old_fields_of_a_row_and_the_run_notes(self):
        j = _scored(_job(self.X, self.X, self.X, "linkedin", "x"), 70, salary=self.X, contact=self.X,
                    missing_keywords=[self.X], cv_hint=self.X, app_kit=[{"q": self.X, "a": self.X}])
        j["reason"] = self.X
        html = notifier._build_html([j], notes=[self.X])
        assert "<script>" not in html and "<img src=x" not in html

    def test_a_link_that_is_not_http_is_no_link(self):
        j = _scored(_job("Working Student Data", "Acme", BONN, "linkedin", "x"), 70, url="javascript:alert(1)")
        by_hand = [dict(_job("Werkstudent KI", "DLR", BONN, "DLR", "b"), url="javascript:alert(2)")]
        html = notifier._build_html([j], by_hand=by_hand)
        assert "javascript:" not in html
        assert "Working Student Data" in html and "Werkstudent KI" in html

    def test_an_ampersand_still_reads_as_one(self):
        j = _scored(_job("Working Student AI & Data", "Acme", BONN, "linkedin", "x"), 70)
        assert "Working Student AI &amp; Data" in notifier._build_html([j])


class TestTownsThatOnlyTheTitleNames:
    def test_one_role_in_several_towns_says_where_else(self):
        rows = [_job(f"Event Assistant - {town}", "Beispiel Events GmbH", "Remote, Germany", "linkedin", f"f{n}",
                     EN)
                for n, town in enumerate(("Berlin", "Hamburg", "München"))]
        (kept,) = main._dedup_cross_source(rows)
        others = {"Berlin", "Hamburg", "München"} - {kept["title"].split(" - ")[1]}
        assert set(kept["_also_places"]) == others
        rec = main._shown_record(_scored(kept, 70), "top", "2026-12-04T09:45:00+00:00")
        assert set(rec["also_places"]) == others


class TestTheEnglishFilterNoteSaysWhenTheLevelIsRead:
    def test_a_wording_without_a_level(self):
        note = main._german_demand_words("Dein Profil: Python und SQL. Sehr gute Deutschkenntnisse in Wort und Schrift.")
        assert note.startswith('German C1 demanded: "') and note.endswith("(level read from the words)")

    def test_a_wording_with_its_level(self):
        note = main._german_demand_words("Dein Profil: Python und SQL. Deutschkenntnisse auf C1-Niveau.")
        assert note.startswith('German C1 demanded: "') and "read from the words" not in note
