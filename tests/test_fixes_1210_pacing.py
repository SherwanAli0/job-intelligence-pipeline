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
from collections import Counter
from urllib.parse import urlsplit

import main
import scrapers
from test_fixes_1209_text_fetch import AD as TEXT, Clock, _row
from test_fixes_1209_workday import ACME, HOST, _posting, _read, _Workday
from test_fixes_1209_workday import _offline  # noqa: F401  (autouse: no connection out, a fresh run)


def _text_fetch(monkeypatch, rows):
    """The later text fetch over `rows`, every page answering at once with an ad. Returns the pages
    asked as [(time, host)] and the most pages in flight at once per host (LinkedIn's names together)."""
    monkeypatch.setattr(scrapers, "SCRAPE_WORKERS", 6)
    clock = Clock()
    monkeypatch.setattr(scrapers, "_TextClock", lambda: clock, raising=False)
    monkeypatch.setattr(scrapers.time, "sleep", clock.sleep)
    lock, busy, peak, log = threading.Lock(), Counter(), Counter(), []

    def fetch(url, once=None):
        host = urlsplit(url).netloc
        group = "linkedin" if "linkedin.com" in host else host
        with lock:
            busy[group] += 1
            peak[group] = max(peak[group], busy[group])
            log.append((clock.now(), host))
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
        log, peak = _text_fetch(monkeypatch, rows)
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
