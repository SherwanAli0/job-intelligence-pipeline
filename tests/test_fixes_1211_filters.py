"""Two filter fixes of 11 December 2026.

1. MastersFilter: in an internship or student job, "the first master's degree may not have been completed
   before/during the entire internship" asks for someone still studying. A finished-word counts only in the
   degree's own clause and only without a negation before it; "a completed master's degree is required"
   still drops, and so does a junior role whose master's must be completed.
2. Focus-area filter: "Germany (site not stated in result)" and the like are a place not known, as a bare
   "Germany" is, not an on-site place outside North Rhine-Westphalia. A bracket that names a place stays.

Text logic only: no test asks a site or the model. Employers and ad lines are invented.
"""
import os
import re
from datetime import datetime, timedelta, timezone

import pytest

import main

ENGLISH = ("We are an international team and our working language is English. "
           "In this role you build data pipelines and machine learning models with Python and SQL, "
           "and you support the analytics team with dashboards and reports. ")
NOT_YET = "The first master's degree may not have been completed before/during the entire internship."
AUDIT_PLACES = ("Germany (site not stated in result)", "Germany (location not confirmed in snippet)",
                "Germany (location not stated in the search result)")


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    for name in ("JOBHUNTER_MASTERS_NOT_YET", "JOBHUNTER_PLACE_REMARK", "JOBHUNTER_UNKNOWN_LOCATION",
                 "JOBHUNTER_BY_HAND_MEMORY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "_RUN_AUDIT", [])


def _job(title, text="", location="Düsseldorf, North Rhine-Westphalia, Germany", **kw):
    j = {"id": kw.pop("id", "x"), "title": title, "company": kw.pop("company", "Beispiel Rück AG"),
         "location": location, "url": kw.pop("url", "https://jobs.example.org/job/1"), "source": "linkedin",
         "posted_at": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(timespec="seconds"),
         "description": f"{ENGLISH}{text} {ENGLISH}" if text else ENGLISH * 2}
    j.update(kw)
    j["_form"] = main._job_form(j)
    return j


def _masters_ok(title, text):
    return main._no_masters_required(_job(title, text))


# -- 1. a master's that may not be finished yet --------------------------------------------------------
class TestAMastersThatMayNotBeFinished:
    @pytest.mark.parametrize("title", ["AI Engineer Intern (Full Stack Developer)",
                                       "AI Engineer - Operations & Process Intern",
                                       "Intern Financial Analyst Investments"])
    def test_the_sentence_in_an_internship_is_kept(self, title):
        assert _job(title)["_form"] == "internship"
        assert _masters_ok(title, NOT_YET)

    def test_also_with_a_completed_bachelors_degree_in_another_clause(self):
        text = "Requirements: completed bachelor's degree in economics or a related field. " + NOT_YET
        assert _masters_ok("Intern Financial Analyst Investments", text)
        text = "You hold a completed bachelor's degree; " + NOT_YET
        assert _masters_ok("Intern Financial Analyst Investments", text)

    @pytest.mark.parametrize("text", [
        "Voraussetzung: ein Bachelorabschluss; ein Masterabschluss darf noch nicht abgeschlossen sein.",
        "Dein Masterabschluss darf noch nicht abgeschlossen sein.",
        "You have not yet completed your M.Sc. in data science.",
        "Kein abgeschlossener Masterabschluss: du studierst noch.",
    ])
    def test_other_ways_of_saying_it_are_kept(self, text):
        assert _masters_ok("Praktikum Data Science (m/w/d)", text)

    @pytest.mark.parametrize("text", [
        "A completed master's degree required.",
        "A completed master's degree is required.",
        "Your master's degree must have been completed.",
        "You have completed your Master's degree in computer science.",
        "Abgeschlossener Masterabschluss in Informatik.",
        # a negation that the sentence lifts again
        "Applications are not accepted unless you have completed a master's degree.",
    ])
    def test_a_finished_masters_still_drops_an_internship(self, text):
        j = _job("Research Intern", text)
        assert j["_form"] == "internship" and not main._no_masters_required(j)
        assert j["_drop_note"]

    def test_a_junior_role_whose_masters_must_be_completed_still_drops(self):
        j = _job("Junior Data Scientist", "Your master's degree must be completed.")
        assert j["_form"] == "full-time" and not main._no_masters_required(j)

    def test_a_full_time_role_is_read_as_before(self):
        assert not _masters_ok("Junior Data Scientist", NOT_YET)

    def test_with_the_switch_off_the_sentence_drops_as_before(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_MASTERS_NOT_YET", "off")
        assert not _masters_ok("AI Engineer Intern (Full Stack Developer)", NOT_YET)
        assert not _masters_ok("Praktikum Data Science (m/w/d)",
                               "Dein Masterabschluss darf noch nicht abgeschlossen sein.")

    @pytest.mark.parametrize("text,clause", [
        ("first sentence. the master's degree may not be done. next one.", "the master's degree may not be done"),
        ("you study for an m.sc. in data science; we offer more.", "you study for an m.sc. in data science"),
        ("e.g. a master's degree, see dr. who", "e.g. a master's degree, see dr. who"),
    ])
    def test_the_clause_ends_at_a_sentence_mark_not_at_an_abbreviation(self, text, clause):
        m = re.search(r"master's degree|m\.sc", text)
        a, b = main._degree_clause(text, m.start(), m.end())
        assert text[a:b].strip() == clause

    def test_through_the_filters_the_internship_reaches_the_scorer(self, monkeypatch):
        j = _job("AI Engineer Intern (Full Stack Developer)", NOT_YET, id="intern1")
        out, audit = _filter(monkeypatch, [j])
        assert [r["id"] for r in out["new_jobs"]] == ["intern1"] and "intern1" not in audit
        monkeypatch.setenv("JOBHUNTER_MASTERS_NOT_YET", "off")
        again = _job("AI Engineer Intern (Full Stack Developer)", NOT_YET, id="intern1")
        out, audit = _filter(monkeypatch, [again])
        assert out["new_jobs"] == [] and audit["intern1"]["filter"] == "MastersFilter"


# -- 2. a place with a remark that says it is not known ----------------------------------------------------
def _focus(location, title="Werkstudent Data & Analytics (w/m/d)", text=""):
    j = _job(title, text, location=location)
    main._tag_where(j)
    return main._is_in_focus_area(j), j


class TestAPlaceWithARemark:
    @pytest.mark.parametrize("location", AUDIT_PLACES)
    def test_the_three_audit_places_are_kept_as_unknown(self, location):
        kept, j = _focus(location)
        assert j["_form"] == "student" and j["_where"] == "ON-SITE"
        assert kept and j["_where_unknown"] is True

    @pytest.mark.parametrize("location", ["Germany (several offices; NRW offices to be confirmed in ad)",
                                          "Deutschland (Standort unbekannt)", "Germany (multiple locations)",
                                          "Germany (tbd)", "Germany (various sites, not named"])
    def test_other_remarks_of_the_kind_are_kept(self, location):
        assert _focus(location)[0]

    def test_a_place_in_brackets_is_still_judged(self):
        kept, j = _focus("Germany (Munich)")
        assert not kept and not j.get("_where_unknown")

    def test_a_town_on_no_list_is_unchanged(self, monkeypatch):
        on = _focus("Ammerbach")[0]
        monkeypatch.setenv("JOBHUNTER_PLACE_REMARK", "off")
        assert on is False and _focus("Ammerbach")[0] is False

    @pytest.mark.parametrize("location,cut", [
        ("germany (site not stated in result)", "germany  "), ("köln (ehrenfeld)", "köln (ehrenfeld)"),
        ("bonn (hybrid)", "bonn (hybrid)"), ("germany (location unknown", "germany  "), ("", ""),
    ])
    def test_only_a_remark_that_says_it_is_not_known_is_cut(self, location, cut):
        assert main._without_place_remark(location) == cut

    def test_with_the_switch_off_the_three_places_drop_as_before(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_PLACE_REMARK", "off")
        for location in AUDIT_PLACES:
            kept, j = _focus(location)
            assert not kept and not j.get("_where_unknown")

    def test_the_unknown_location_switch_still_drops_them(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_UNKNOWN_LOCATION", "drop")
        assert not _focus(AUDIT_PLACES[0])[0]

    def test_a_row_to_check_by_hand_with_such_a_place_is_listed(self, monkeypatch):
        row = dict(_job("Werkstudent Prompting & Operative KI Einführung (w/m/d)", location=AUDIT_PLACES[2],
                        id="hand1", source="ClaudeWebSearch", url="https://careers.example.net/jobs/ws-1",
                        company="Beispiel Beratung"),
                   description="Werkstudent Prompting und KI Einführung, Teilzeit.", _by_hand=True)
        out, audit = _filter(monkeypatch, [row])
        assert [j["id"] for j in out["by_hand"]] == ["hand1"] and out["by_hand"][0]["_where_unknown"]
        monkeypatch.setenv("JOBHUNTER_PLACE_REMARK", "off")
        out, audit = _filter(monkeypatch, [dict(row)])
        assert out["by_hand"] == []
        assert audit["hand1"]["filter"] == "Focus-area filter" and audit["hand1"]["why"] == "known by title only"


def _filter(monkeypatch, jobs):
    """node_filter over storage in memory, without the text fetch."""
    store = {}
    monkeypatch.setattr(main.storage, "read_text", lambda name: store.get(os.path.basename(str(name))))
    monkeypatch.setattr(main.storage, "write_text",
                        lambda name, text: store.__setitem__(os.path.basename(str(name)), text))
    monkeypatch.setattr(main, "_fill_missing_bodies", lambda js: [])
    monkeypatch.setattr(main, "_skill_radar", lambda js: None)
    main._RUN_AUDIT.clear()
    out = main.node_filter({"seen": {}, "all_jobs": [dict(j) for j in jobs]})
    return out, {r["id"]: r for r in main._RUN_AUDIT}
