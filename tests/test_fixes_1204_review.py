"""Findings of the independent check of 4 December 2026 on the fixes of 1 and 2 December.

1. Two different jobs of one employer whose German and English titles were one
   word apart were merged as language versions, and one of them was marked seen
   without a verdict, an audit row or a link.

No test asks the model or a job site: storage is held in memory and the model
is a fake.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

import application_kit
import config
import main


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
