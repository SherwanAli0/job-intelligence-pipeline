"""Pacing details of 10 December 2026 (follow-up).

1. The later text fetch treats every LinkedIn host name as one host: one page at a time, at one pace,
   whichever name a link carries (www.linkedin.com, de.linkedin.com).
2. It leaves a short pause between two pages of a Workday host instead of asking them back to back.
3. The Workday list stage leaves an employer alone for the run when it asks for a longer wait
   (Retry-After) than the reader gives, instead of asking again after 60 seconds.
4. A 403 on a Workday single ad is a refusal, as on the list: no further single ad of that employer.
3 and 4 follow JOBHUNTER_REFUSALS_LEFT_ALONE: off asks as before.

No test asks a job site: every request goes through the guarded calls the fakes replace.
"""
import threading

import pytest
from collections import Counter
from urllib.parse import urlsplit

import main
import scrapers
from test_fixes_1209_text_fetch import AD as TEXT, Clock, _row
from test_fixes_1209_workday import ACME, HOST, _posting, _read, _Workday
from test_fixes_1209_workday import _offline  # noqa: F401  (autouse: no connection out, a fresh run)


def _text_fetch(monkeypatch, rows, pool=()):
    """The later text fetch over `rows`, every page answering at once with an ad. Returns the pages
    asked as [(time, host)] and the most pages in flight at once per host (LinkedIn's names together).
    The first two pages of a host in `pool` wait for each other, so that two are in flight at once
    whenever the code allows it, also on a slow machine."""
    monkeypatch.setattr(scrapers, "SCRAPE_WORKERS", 6)
    clock = Clock()
    monkeypatch.setattr(scrapers, "_TextClock", lambda: clock, raising=False)
    monkeypatch.setattr(scrapers.time, "sleep", clock.sleep)
    lock, busy, peak, log = threading.Lock(), Counter(), Counter(), []
    meets, entered = {h: threading.Barrier(2, timeout=5) for h in pool}, Counter()

    def fetch(url, once=None):
        host = urlsplit(url).netloc
        group = "linkedin" if "linkedin.com" in host else host
        with lock:
            busy[group] += 1
            peak[group] = max(peak[group], busy[group])
            log.append((clock.now(), host))
            entered[host] += 1
            meet = meets.get(host) if entered[host] <= 2 else None
        if meet is not None:
            try:
                meet.wait()
            except threading.BrokenBarrierError:
                pass
        threading.Event().wait(0.01)
        with lock:
            busy[group] -= 1
        return TEXT * 2
    monkeypatch.setattr(scrapers, "_fetch_full_description", fetch)
    assert main._fill_missing_bodies(rows) == []
    return log, peak


class TestEveryLinkedInHostNameIsOneHost:
    def test_two_names_are_asked_one_page_at_a_time_at_one_pace(self, monkeypatch):
        rows = [_row(f"li{i}", f"https://{'www' if i % 2 else 'de'}.linkedin.com/jobs/view/{i}") for i in range(6)]
        log, peak = _text_fetch(monkeypatch, rows)
        times = [t for t, h in log if "linkedin.com" in h]
        assert len(times) == 6 and {h for _t, h in log} == {"www.linkedin.com", "de.linkedin.com"}
        assert peak["linkedin"] == 1
        assert all(b - a >= scrapers._LI_PACE - 1e-9 for a, b in zip(times, times[1:]))


class TestAPauseBetweenWorkdayPages:
    def test_pages_of_a_workday_host_are_not_asked_back_to_back(self, monkeypatch):
        host = HOST["acme"]
        rows = [_row(f"w{i}", f"https://{host}/AcmeCareers/job/Berlin/Working-Student_R{i}", "Workday-CXS")
                for i in range(5)]
        log, peak = _text_fetch(monkeypatch, rows)
        times = [t for t, h in log if h == host]
        assert len(times) == 5 and peak[host] == 1
        assert all(b - a >= scrapers._TEXT_WD_GAP - 1e-9 for a, b in zip(times, times[1:]))

    def test_other_hosts_keep_their_pool(self, monkeypatch):
        rows = [_row(f"o{i}", f"https://jobs.example.org/job/{i}", "Personio") for i in range(8)]
        log, peak = _text_fetch(monkeypatch, rows, pool=("jobs.example.org",))
        assert len(log) == 8 and peak["jobs.example.org"] >= 2


class _AsksToWait(_Workday):
    """Workday lists whose refusals carry a Retry-After."""

    def __init__(self, monkeypatch, retry_after, **kw):
        super().__init__(monkeypatch, **kw)
        self.retry_after = retry_after

    def post(self, url, json=None, **kw):
        r = super().post(url, json=json, **kw)
        if r.status_code in (429, 503):
            r.headers = {"Retry-After": self.retry_after}
        return r


class TestARetryAfterLongerThanTheReaderWaits:
    def test_the_employer_is_left_alone_instead_of_asked_again_after_60_seconds(self, monkeypatch):
        wd = _AsksToWait(monkeypatch, "120", postings={HOST["acme"]: [_posting("acme", 1)]},
                         lists={HOST["acme"]: [429, 200]})
        assert _read(monkeypatch, ACME) == []
        assert wd.count("list", "acme") == 1 and wd.sleeps == []

    def test_a_shorter_one_is_waited_out_as_before(self, monkeypatch):
        wd = _AsksToWait(monkeypatch, "20", postings={HOST["acme"]: [_posting("acme", 1)]},
                         lists={HOST["acme"]: [429, 200]})
        assert len(_read(monkeypatch, ACME)) == 1
        assert wd.count("list", "acme") == 2 and 20.0 in wd.sleeps

    def test_with_the_switch_off_it_is_asked_again_after_60_seconds(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_REFUSALS_LEFT_ALONE", "off")
        wd = _AsksToWait(monkeypatch, "120", postings={HOST["acme"]: [_posting("acme", 1)]},
                         lists={HOST["acme"]: [429, 200]})
        assert len(_read(monkeypatch, ACME)) == 1
        assert 60.0 in wd.sleeps


class TestA403OnASingleAd:
    def test_it_is_a_refusal_and_no_further_single_ad_is_asked(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", i) for i in range(1, 5)]},
                      details={HOST["acme"]: [200, 403]})
        rows = _read(monkeypatch, ACME)
        assert wd.count("detail", "acme") == 2 and len(rows) == 4
        assert [bool(r.get("_stub")) for r in rows] == [False, True, True, True]

    def test_with_the_switch_off_every_single_ad_is_asked(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_REFUSALS_LEFT_ALONE", "off")
        wd = _Workday(monkeypatch, postings={HOST["acme"]: [_posting("acme", i) for i in range(1, 5)]},
                      details={HOST["acme"]: [200, 403]})
        _read(monkeypatch, ACME)
        assert wd.count("detail", "acme") == 4


# -- the full-time pass, a Retry-After date, the log line, both LinkedIn names refused -----------------
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

from test_fixes_1209_workday import INITECH


class TestBothPassesLeaveAnEmployerThatAskedForALongerWait:
    def test_the_full_time_pass_asks_it_nothing(self, monkeypatch):
        wd = _AsksToWait(monkeypatch, "120", postings={HOST["initech"]: [_posting("initech", 1)]},
                         lists={HOST["initech"]: [429]})
        assert _read(monkeypatch, INITECH, fulltime=True) == []
        assert wd.count("list", "initech") == 1 and wd.sleeps == []
        assert HOST["initech"] in scrapers.workday_lists()[1]                 # its list counts as cut short

    def test_with_the_switch_off_both_passes_ask_as_before(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_REFUSALS_LEFT_ALONE", "off")
        wd = _AsksToWait(monkeypatch, "120", postings={HOST["initech"]: [_posting("initech", 1)]},
                         lists={HOST["initech"]: [429]})
        _read(monkeypatch, INITECH, fulltime=True)
        assert wd.count("list", "initech") > 2 and 60.0 in wd.sleeps

    def test_a_retry_after_given_as_a_date_counts_too(self, monkeypatch):
        later = format_datetime(datetime.now(timezone.utc) + timedelta(hours=1), usegmt=True)
        wd = _AsksToWait(monkeypatch, later, postings={HOST["acme"]: [_posting("acme", 1)]},
                         lists={HOST["acme"]: [429, 200]})
        assert _read(monkeypatch, ACME) == []
        assert wd.count("list", "acme") == 1 and wd.sleeps == []

    @pytest.mark.parametrize("seconds", [20, -3600])
    def test_a_near_or_past_date_never_waits_less_than_before(self, monkeypatch, seconds):
        # A date close by or in the past is a clock apart, not leave to ask at once: 30 s as before.
        when = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=seconds), usegmt=True)
        wd = _AsksToWait(monkeypatch, when, postings={HOST["acme"]: [_posting("acme", 1)]},
                         lists={HOST["acme"]: [429, 200]})
        assert len(_read(monkeypatch, ACME)) == 1
        assert 30.0 in wd.sleeps and not [s for s in wd.sleeps if 0.2 < s < 30.0]

    def test_a_date_between_30_and_60_seconds_away_is_waited_for(self, monkeypatch):
        when = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=50), usegmt=True)
        wd = _AsksToWait(monkeypatch, when, postings={HOST["acme"]: [_posting("acme", 1)]},
                         lists={HOST["acme"]: [429, 200]})
        assert len(_read(monkeypatch, ACME)) == 1
        assert any(45.0 <= s <= 50.0 for s in wd.sleeps)

    def test_the_log_names_them_and_the_longest_wait(self, monkeypatch, capsys):
        _AsksToWait(monkeypatch, "120", postings={HOST["acme"]: [_posting("acme", 1)]},
                    lists={HOST["acme"]: [429]})
        _read(monkeypatch, ACME)
        assert ("[WD-CXS] 1 employers asked for a longer wait than 60s so far in this run (the longest 120s): "
                "left alone for the run (acme)") in capsys.readouterr().out

    def test_the_full_time_pass_names_one_it_met_itself_and_no_end_is_said_so(self, monkeypatch, capsys):
        _AsksToWait(monkeypatch, "inf", postings={HOST["initech"]: [_posting("initech", 1)]},
                    lists={HOST["initech"]: [200] * 4 + [429]})   # 4 base searches answer
        _read(monkeypatch, INITECH, fulltime=True)
        out = capsys.readouterr().out
        assert "[WD-CXS-FT] 1 employers asked for a longer wait than 60s so far in this run (the longest no end " \
               "given): left alone for the run (initech)" in out


class TestBothLinkedInNamesRefused:
    def test_after_four_refusals_every_name_is_left_alone(self, monkeypatch):
        monkeypatch.setattr(scrapers, "SCRAPE_WORKERS", 6)
        clock = Clock()
        monkeypatch.setattr(scrapers, "_TextClock", lambda: clock, raising=False)
        monkeypatch.setattr(scrapers.time, "sleep", clock.sleep)
        asked = []

        def fetch(url, once=None):
            asked.append(url)
            scrapers._PAGE_ANSWER.refused, scrapers._PAGE_ANSWER.status = True, 429
            scrapers._PAGE_ANSWER.statuses, scrapers._PAGE_ANSWER.requests = [429], 1
            return ""
        monkeypatch.setattr(scrapers, "_fetch_full_description", fetch)
        rows = [_row(f"li{i}", f"https://{'www' if i % 2 else 'de'}.linkedin.com/jobs/view/{i}") for i in range(6)]
        assert sorted(main._fill_missing_bodies(rows)) == sorted(r["id"] for r in rows)
        assert len(asked) == 4                                                # the fourth refusal ends it
        assert scrapers._text_refused("https://www.linkedin.com/jobs/view/9")
        assert scrapers._text_refused("https://de.linkedin.com/jobs/view/9")
        assert all(r.get("_text_unasked") for r in rows)
