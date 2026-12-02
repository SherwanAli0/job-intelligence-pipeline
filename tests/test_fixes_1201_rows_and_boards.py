"""Fixes of 2026-12-01: web-search rows that are not one job ad, job boards
that are gone, and a line in the email when an email run left no record.

The web-search rows below are the ones from production: the Arbeitsagentur
search page emailed on 30 November (score 78), the JobLeads internship emailed
on 26 November (score 79 on 260 characters) and the JobLeads ad from
Switzerland emailed on 1 December (score 68 on 303 characters)."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import main

BERLIN = ZoneInfo("Europe/Berlin")


# =================================================================================
# A missed email run
# =================================================================================
def _berlin(*args):
    return datetime(*args, tzinfo=BERLIN)


def _record(end_berlin, **kw):
    rec = {"ts": end_berlin.astimezone(timezone.utc).isoformat(timespec="seconds"), "email_ok": True,
           "digest": 3, "near": 0, "by_hand": 0, "phases": {"scrape": 2400, "filter": 60, "score": 60},
           "warnings": []}
    rec.update(kw)
    return rec


class TestMissedRunLine:
    def test_no_line_on_the_first_run_or_an_empty_history(self):
        assert main._missed_run_warnings([], now=_berlin(2026, 12, 1, 10, 1)) == []
        assert main._missed_run_warnings(None, now=_berlin(2026, 12, 1, 10, 1)) == []

    def test_no_line_after_a_normal_night_or_a_normal_day(self):
        day = [_record(_berlin(2026, 11, 30, 10, 45)), _record(_berlin(2026, 11, 30, 17, 46))]
        assert main._missed_run_warnings(day, now=_berlin(2026, 12, 1, 10, 1)) == []
        assert main._missed_run_warnings(day[:1], now=_berlin(2026, 11, 30, 17, 1)) == []

    def test_a_missed_afternoon_run_is_named_with_the_time_of_the_last_record(self):
        history = [_record(_berlin(2026, 11, 30, 10, 45))]          # the 17:00 run left nothing
        (line,) = main._missed_run_warnings(history, now=_berlin(2026, 12, 1, 10, 1))
        assert line.startswith("Missed run? ")
        assert "Mon 30 Nov 10:45 Berlin time" in line
        assert "Tue 1 Dec 10:01 Berlin time" in line
        assert "23 hours" in line and "10:00 and 17:00" in line
        assert "'" not in line            # node_scrape reads source names between quotes

    def test_a_missed_morning_run_and_the_weekend(self):
        saturday = [_record(_berlin(2026, 11, 28, 17, 43))]
        assert main._missed_run_warnings(saturday, now=_berlin(2026, 11, 29, 10, 0)) == []
        friday = [_record(_berlin(2026, 11, 27, 17, 45))]           # Saturday 10:00 left nothing
        (line,) = main._missed_run_warnings(friday, now=_berlin(2026, 11, 28, 17, 1))
        assert "Fri 27 Nov 17:45" in line and "Sat 28 Nov 17:01" in line

    def test_the_night_the_clocks_go_back_is_no_missed_run(self):
        history = [_record(_berlin(2026, 10, 24, 17, 45))]          # summer time; the next morning is winter time
        assert main._missed_run_warnings(history, now=_berlin(2026, 10, 25, 10, 0)) == []

    def test_a_late_start_is_named_only_beyond_the_limit(self):
        history = [_record(_berlin(2026, 11, 30, 17, 46))]
        assert main._missed_run_warnings(history, now=_berlin(2026, 12, 1, 11, 30)) == []
        (line,) = main._missed_run_warnings(history, now=_berlin(2026, 12, 1, 12, 30))
        assert "Tue 1 Dec 12:30 Berlin time" in line and "started very late" in line

    def test_the_limit_is_a_setting_with_an_environment_override(self, monkeypatch):
        history = [_record(_berlin(2026, 11, 30, 10, 45))]
        now = _berlin(2026, 12, 1, 10, 1)
        assert main._MISSED_RUN_HOURS == 18
        monkeypatch.setenv("JOBHUNTER_MISSED_RUN_HOURS", "26")
        assert main._missed_run_warnings(history, now=now) == []
        monkeypatch.setenv("JOBHUNTER_MISSED_RUN_HOURS", "12")
        assert len(main._missed_run_warnings([_record(_berlin(2026, 11, 30, 17, 46))], now=now)) == 1
        for off in ("0", "off", "OFF", "-3"):
            monkeypatch.setenv("JOBHUNTER_MISSED_RUN_HOURS", off)
            assert main._missed_run_warnings(history, now=now) == [], off
        for unreadable in ("soon", "nan", "inf", ""):
            monkeypatch.setenv("JOBHUNTER_MISSED_RUN_HOURS", unreadable)
            assert len(main._missed_run_warnings(history, now=now)) == 1, unreadable

    def test_a_run_whose_email_failed_still_counts_as_a_run(self):
        history = [_record(_berlin(2026, 11, 30, 10, 45)),
                   _record(_berlin(2026, 11, 30, 17, 46), email_ok=False)]
        assert main._missed_run_warnings(history, now=_berlin(2026, 12, 1, 10, 1)) == []

    def test_unreadable_and_future_times_raise_no_line(self):
        assert main._missed_run_warnings([{"ts": "yesterday"}, {"ts": None}, "junk", 7],
                                         now=_berlin(2026, 12, 1, 10, 1)) == []
        future = [_record(_berlin(2026, 12, 1, 12, 0))]
        assert main._missed_run_warnings(future, now=_berlin(2026, 12, 1, 10, 1)) == []

    def test_a_record_without_a_time_zone_is_read_as_utc(self):
        naive = {"ts": "2026-11-30T09:45:00", "email_ok": True, "digest": 1}    # 10:45 Berlin time
        (line,) = main._missed_run_warnings([naive], now=_berlin(2026, 12, 1, 10, 1))
        assert "Mon 30 Nov 10:45 Berlin time" in line

    def test_the_newest_record_counts_whatever_its_place_in_the_file(self):
        history = [_record(_berlin(2026, 11, 30, 17, 46)), _record(_berlin(2026, 11, 30, 10, 45))]
        assert main._missed_run_warnings(history, now=_berlin(2026, 12, 1, 10, 1)) == []

    def test_a_line_that_no_email_carried_is_repeated_in_the_next_run(self):
        old_line = ("Missed run? The last run record was written on Sat 28 Nov 10:44 Berlin time, and this "
                    "run started on Sun 29 Nov 10:00 Berlin time, 23 hours later.")
        quiet = _record(_berlin(2026, 11, 29, 10, 42), digest=0, near=0, by_hand=0,
                        warnings=[old_line, "Source 'Adzuna' has returned 0 jobs"])
        assert main._missed_run_warnings([quiet], now=_berlin(2026, 11, 29, 17, 1)) == [old_line]
        sent = dict(quiet, digest=2)
        assert main._missed_run_warnings([sent], now=_berlin(2026, 11, 29, 17, 1)) == []
        by_hand_only = dict(quiet, by_hand=1)
        assert main._missed_run_warnings([by_hand_only], now=_berlin(2026, 11, 29, 17, 1)) == []
        failed = dict(quiet, digest=2, email_ok=False)
        assert main._missed_run_warnings([failed], now=_berlin(2026, 11, 29, 17, 1)) == [old_line]
        # Late again: both lines, the old one first, each once.
        both = main._missed_run_warnings([quiet], now=_berlin(2026, 11, 30, 10, 0))
        assert both[0] == old_line and len(both) == 2 and both[1].startswith("Missed run? ")

    def test_the_time_falls_back_to_utc_without_time_zone_data(self, monkeypatch):
        import zoneinfo

        def missing(key):
            raise zoneinfo.ZoneInfoNotFoundError(key)
        monkeypatch.setattr(zoneinfo, "ZoneInfo", missing)
        assert main._berlin_clock(datetime(2026, 11, 30, 9, 45, tzinfo=timezone.utc)) == "Mon 30 Nov 09:45 UTC"


class TestMissedRunInTheBanner:
    @staticmethod
    def _scrape(monkeypatch, history, **fakes):
        import scrapers
        monkeypatch.setattr(main, "load_seen", lambda: {})
        monkeypatch.setattr(main, "_load_run_history", lambda: history)
        monkeypatch.setattr(main, "_load_source_registry", lambda: {})
        monkeypatch.setattr(main, "_absent_source_warnings_from", lambda registry, counts: [])
        monkeypatch.setattr(main, "_quiet_today", lambda registry, counts: [])
        monkeypatch.setattr(main, "scrape_all", lambda: [])
        monkeypatch.setattr(scrapers, "jobspy_lane_warnings", lambda: ["lane 1", "lane 2", "lane 3", "lane 4"])
        for name, fake in fakes.items():
            monkeypatch.setattr(main, name, fake)
        return main.node_scrape({})["health_warnings"]

    def test_the_line_comes_first_in_the_banner(self, monkeypatch):
        last = datetime.now(timezone.utc) - timedelta(hours=30)
        history = [{"ts": last.isoformat(timespec="seconds"), "email_ok": True, "digest": 1,
                    "sources": {"Adzuna": 40}, "phases": {}}] * 3
        warnings = self._scrape(monkeypatch, history,
                                _dead_source_warnings=lambda h, c: ["Source 'Adzuna' has returned 0 jobs"])
        assert warnings[0].startswith("Missed run? ") and "30 hours" in warnings[0]
        assert warnings[1] == "Source 'Adzuna' has returned 0 jobs"
        assert warnings[2:6] == ["lane 1", "lane 2", "lane 3", "lane 4"]

    def test_no_line_after_a_normal_gap(self, monkeypatch):
        recent = datetime.now(timezone.utc) - timedelta(hours=2)
        warnings = self._scrape(monkeypatch, [{"ts": recent.isoformat(timespec="seconds"), "email_ok": True}])
        assert not [w for w in warnings if w.startswith("Missed run?")]

    def test_a_broken_check_does_not_stop_the_run(self, monkeypatch, capsys):
        def broken(history, now=None):
            raise OverflowError("date value out of range")
        warnings = self._scrape(monkeypatch, [{"ts": "2026-11-30T09:45:00+00:00"}], _missed_run_warnings=broken)
        assert warnings[:4] == ["lane 1", "lane 2", "lane 3", "lane 4"]
        assert not [w for w in warnings if w.startswith("Missed run?")]
        assert "[Missed run] could not read the run history (OverflowError)" in capsys.readouterr().out
