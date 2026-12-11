"""What a run records of the fixes of 11 December 2026.

1. The run statistics keep what the employers of the older Workday source answered
   (`workday_legacy`): employers asked and with jobs, how each read ended, the answers by
   status and the employers that refused and were left alone for the run.
2. The memory of roles listed by hand (by_hand_listed.jsonl) is per-run state like the
   retry files: a local run must not leave it for git to pick up.

No test makes a connection: every Workday answer comes from a script through the guarded calls.
"""
from pathlib import Path

import pytest

import main
import scrapers
from test_fixes_1209_workday import _offline  # noqa: F401  (autouse: no connection out, a fresh run)
from test_fixes_1209_workday import _posting, _Workday

WERK = ("beispielwerk", "Karriere", "Beispielwerk")
FABRIK = ("musterfabrik", "Jobs", "Musterfabrik")
HUETTE = ("probehuette", "Stellen", "Probehuette")


def _host(dc, tenant="beispielwerk"):
    return f"{tenant}.{dc}.myworkdayjobs.com"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv("JOBHUNTER_WORKDAY_LEGACY_REFUSALS", raising=False)
    monkeypatch.setattr(scrapers, "WORKDAY_LEGACY_REPORT", {})


class TestTheOlderWorkdaySourceInTheRunStatistics:
    def test_a_run_without_the_source_records_nothing(self):
        assert main._workday_legacy_stats() == {}

    def test_one_read_of_three_employers_is_counted(self, monkeypatch):
        _Workday(monkeypatch,
                 postings={_host("wd3", "musterfabrik"): [_posting("musterfabrik", 1)]},
                 lists={_host("wd3"): [429],
                        _host("wd3", "probehuette"): [404] * 6, _host("wd5", "probehuette"): [404] * 6,
                        _host("wd1", "probehuette"): [400] * 6})
        monkeypatch.setattr(scrapers, "WORKDAY_TENANTS", [WERK, FABRIK, HUETTE])
        rows = scrapers.scrape_workday()
        assert len(rows) == 6
        assert main._workday_legacy_stats() == {
            "employers": 3, "with_jobs": 1,
            "ends": {"refused": 1, "read": 1, "no data centre": 1},
            "answers": {"200": 6, "400": 1, "404": 2, "429": 1},
            "refused": ["Beispielwerk"]}

    def test_an_employer_that_was_not_asked_is_counted_as_such(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={_host("wd3"): [_posting("beispielwerk", 1)]})
        scrapers._wd_long_wait(_host("wd5"), 120.0)
        monkeypatch.setattr(scrapers, "WORKDAY_TENANTS", [WERK])
        assert scrapers.scrape_workday() == [] and wd.asked == []
        assert main._workday_legacy_stats() == {
            "employers": 1, "with_jobs": 0, "ends": {"not asked": 1}, "answers": {}, "refused": []}

    def test_with_the_switch_off_nothing_is_recorded(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WORKDAY_LEGACY_REFUSALS", "off")
        _Workday(monkeypatch, lists={_host("wd3"): [429] * 18, _host("wd5"): [429] * 18,
                                     _host("wd1"): [429] * 18})
        monkeypatch.setattr(scrapers, "WORKDAY_TENANTS", [WERK])
        assert scrapers.scrape_workday() == []
        assert main._workday_legacy_stats() == {}

    def test_an_odd_entry_does_not_stop_the_record(self, monkeypatch):
        monkeypatch.setattr(scrapers, "WORKDAY_LEGACY_REPORT", {
            "Odd": "not a dict",
            "Broken": {"answers": {"x.wd3": {"429": "many"}}, "end": "refused"},
            "Fine": {"answers": {"y.wd3": {"200": 2}}, "end": "", "jobs": 4}})
        assert main._workday_legacy_stats() == {
            "employers": 2, "with_jobs": 1, "ends": {"refused": 1, "read": 1},
            "answers": {"200": 2}, "refused": ["Broken"]}


def test_the_memory_of_roles_listed_by_hand_is_ignored_by_git_for_a_local_run():
    ignored = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8").split()
    assert main._BY_HAND_LISTED_FILE == "by_hand_listed.jsonl"
    assert "by_hand_listed.jsonl" in ignored
