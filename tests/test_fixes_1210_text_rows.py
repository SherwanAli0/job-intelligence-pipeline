"""Rows kept without their ad text (10 December 2026).

1. One failed read of body_retry_jobs.json loses no kept row and no count: the run keeps every count of
   body_retry.json it does not meet, never writes the rows file over without having read it, and says so
   in the email's warnings.
2. A row without its text waits for it before the Tech-relevance and Focus-area filters, which read the text:
   it is kept whole, asked in the next runs and judged on its text once it has it; when its attempts end it
   reaches the list to check by hand only if its title and place pass, else it is dropped with an audit row.
   A place outside the EU is still dropped by the Location filter. JOBHUNTER_ROWS_WAIT_FOR_TEXT=off judges such rows
   on title and place, as before.
3. The later text fetch asks a Workday host, and a host once it has refused, one page at a time.

No test asks the model or a job site: the real graph runs over storage in memory, the model is a fake,
every page answers from a script through the guarded calls, and time passes only by the fake clock.
"""
import json
import threading
from collections import Counter
from urllib.parse import urlsplit

import pytest

import main
import scrapers
import storage
from test_fixes_1209_text_fetch import (AD, BOARD, OTHER, WD_HOST, Clock, _board, _li, _offline, _Resp,  # noqa: F401
                                        _row, world)

UNREAD = "could not be read in this run: they and their counts are kept for the next run"


def _fail_reads(world, monkeypatch, name, times):
    """Reading `name` raises, as an S3 error would, the first `times` times."""
    real = main.storage.read_text
    left = {"n": times}

    def read(path):
        if str(path).endswith(name) and left["n"] > 0:
            left["n"] -= 1
            raise storage.StorageUnavailable(f"could not read {name}")
        return real(path)
    monkeypatch.setattr(main.storage, "read_text", read)
    return left


class TestAFailedReadOfTheKeptRows:
    def test_one_failed_read_loses_no_row_and_no_count(self, world, monkeypatch):
        rows = [_row("b0", _board(0), "Personio"), _row("b1", _board(1), "Personio")]
        world.sites.scripts = {_board(0): [404], _board(1): [404]}
        assert world(rows) is None
        assert world.file("body_retry.json") == {"b0": 1, "b1": 1}
        kept = world.store["body_retry_jobs.json"]
        _fail_reads(world, monkeypatch, "body_retry_jobs.json", 2)   # since 2026-12-25 before and after the scrape
        asked = len(world.sites.asked)
        assert world([]) is None                                          # the run cannot see the kept rows
        assert len(world.sites.asked) == asked                            # so it asks nothing for them
        assert world.file("body_retry.json") == {"b0": 1, "b1": 1}        # their counts stay as they were
        assert world.store["body_retry_jobs.json"] == kept                # and so do the rows
        assert not {"b0", "b1"} & set(world.seen())
        assert any(UNREAD in w for w in world.stats()[-1]["warnings"])
        mail = world([])                                                  # the next run reads them again
        assert sorted(mail["jobs"]) == ["b0", "b1"]
        assert world.file("body_retry.json") == {} and world.file("body_retry_jobs.json") == {}

    def test_a_file_no_step_of_the_run_can_read_stops_it_before_anything_is_sent_or_written(self, world, monkeypatch):
        # 2026-12-10: the run read the file at its start and, failing, again at its end, and wrote
        # nothing; now node_filter reads it right after the start, and the run stops there.
        rows = [_row("li0", _li(0)), _row("li1", _li(1))]
        world.sites.scripts = {_li(0): [429] * 9, _li(1): [429] * 9}
        world(rows)
        kept, counts = world.store["body_retry_jobs.json"], world.file("body_retry.json")
        assert sorted(json.loads(kept)) == ["li0", "li1"]
        left = _fail_reads(world, monkeypatch, "body_retry_jobs.json", 2 + main._RETRY_READ_TRIES)
        stats = len(world.stats())
        with pytest.raises(storage.StorageUnavailable):
            world([])
        assert left["n"] == 0                                             # read before and after the scrape, tried 3 times in node_filter
        assert world.store["body_retry_jobs.json"] == kept and world.file("body_retry.json") == counts
        assert len(world.stats()) == stats                                # nothing written, not even the stats
        world([])                                                         # the next run reads it
        assert sorted(world.file("body_retry_jobs.json")) == ["li0", "li1"]

    def test_the_end_of_a_run_reads_nothing_again_and_keeps_this_runs_rows_whole(self, world, monkeypatch):
        # 2026-12-10: node_persist read the file again and, when that read failed, wrote nothing, so b1
        # kept its count as an id only (this test pinned that). Now the run reads each retry file once.
        world.sites.scripts = {_board(0): [404] * 9, _board(1): [404] * 9}
        world([_row("b0", _board(0), "Personio")])
        real = main.storage.read_text
        calls = {"n": 0}

        def read(path):
            if str(path).endswith("body_retry_jobs.json"):
                calls["n"] += 1
                if calls["n"] > 1:                                        # any read after the first fails
                    raise storage.StorageUnavailable("could not read body_retry_jobs.json")
            return real(path)
        monkeypatch.setattr(main.storage, "read_text", read)
        world([_row("b1", _board(1), "Personio")])
        assert calls["n"] == 1                                            # read once, at the start
        assert sorted(world.file("body_retry_jobs.json")) == ["b0", "b1"]  # both rows kept whole
        assert world.file("body_retry.json") == {"b0": 2, "b1": 1}

    def test_with_the_old_counting_too_the_counts_are_kept(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_BODY_RETRY_KEEP_COUNT", "off")
        world.sites.scripts = {_board(0): [404] * 9}
        world([_row("b0", _board(0), "Personio")])
        assert world.file("body_retry.json") == {"b0": 1}
        _fail_reads(world, monkeypatch, "body_retry_jobs.json", 2)   # since 2026-12-25 before and after the scrape
        world([])
        assert world.file("body_retry.json") == {"b0": 1}

    def test_the_plan_carries_every_count_not_met_when_the_rows_were_not_read(self):
        main.storage.write_text(str(main._BODY_RETRY_FILE), json.dumps({"gone": 1, "here": 1}))
        state = {"all_jobs": [{"id": "here"}], "sources_skipped": {}}
        assert main._body_retry_plan([], state)["carried"] == []          # read: an entry not met drops
        plan = main._body_retry_plan([], dict(state, body_rows_unread=True))
        assert plan["carried"] == ["gone"] and plan["nxt"] == {"gone": 1}


# -- 2. a row without its text waits for it before the checks that read it ----------------------------
WD_URL = f"https://{WD_HOST}/AcmeCareers/job/Munich/Working-Student-Data_R7"
REMOTE = AD + "You work fully remote from anywhere in Germany. " + AD
HYBRID = AD + "Hybrid working: two days a week in our office, the rest of the week from home. " + AD
SALES = ("You support our sales team with customer calls, offers and trade fairs. You keep the customer lists up to "
         "date and help to prepare events. We offer flexible hours and a friendly team in the city centre. ") * 2


def _page(text):
    return ('<html><head><script type="application/ld+json">'
            + json.dumps({"@context": "https://schema.org", "@type": "JobPosting",
                          "title": "Working Student", "description": "<p>" + text + "</p>"})
            + "</script></head><body></body></html>")


def _pages(world, monkeypatch, texts):
    """These links answer 200 with these ad texts once their scripted answers are used up."""
    real = scrapers._guarded_get

    def get(url, **kw):
        if url in texts and not world.sites.scripts.get(url):
            world.sites.asked.append((world.sites.clock.t, url, 200))
            return _Resp(200, _page(texts[url]))
        return real(url, **kw)
    monkeypatch.setattr(scrapers, "_guarded_get", get)


def _workday(i="w1", url=WD_URL, location="Munich, Germany"):
    return dict(_row(i, url, "Workday-CXS", title="Working Student Data Science (m/f/d)", company="Acme"),
                location=location, description=f"View full job on Workday: {url}", _stub=True)


def _audit(world):
    return [json.loads(line) for name, text in world.store.items() if name.startswith("audit_")
            for line in text.splitlines() if line.strip()]


class TestARowWithoutItsTextWaitsForIt:
    def test_a_linkedin_row_in_berlin_is_asked_in_the_next_run_and_scored_once_it_has_its_text(self, world, monkeypatch):
        row = dict(_row("li1", _li(1)), location="Berlin, Germany")      # on-site by title and place
        world.sites.scripts = {_li(1): [429] * 4}
        assert world([row]) is None
        assert list(world.file("body_retry_jobs.json")) == ["li1"]       # kept whole, not as an id only
        assert world.stats()[-1]["text_retry"]["kept"] == 1 and world.stats()[-1]["text_retry"]["ids_only"] == 0
        world.sites.scripts = {}
        _pages(world, monkeypatch, {_li(1): REMOTE})
        mail = world([])                                                  # LinkedIn does not list it again
        assert mail["jobs"] == ["li1"] and world.model.asked_for(row["title"]) == 1
        assert world.file("body_retry_jobs.json") == {} and "li1" in world.seen()

    def test_a_workday_row_in_munich_is_asked_between_the_readers_runs_and_scored(self, world, monkeypatch):
        refuse = lambda: scrapers._wd_refuse(WD_HOST)                     # noqa: E731
        for _ in range(2):
            assert world([_workday()], before_scrape=refuse) is None      # its employer refused the reader
        assert world.sites.asked == [] and world.file("body_retry.json") == {"w1": 0}
        assert list(world.file("body_retry_jobs.json")) == ["w1"]
        _pages(world, monkeypatch, {WD_URL: HYBRID})
        mail = world([], skipped={"Workday-CXS": "read every 10 h"})     # a run that leaves the reader out
        assert mail["jobs"] == ["w1"] and world.sites.count(WD_URL) == 1
        assert world.file("body_retry.json") == {} and world.file("body_retry_jobs.json") == {}

    def test_once_it_has_its_text_the_checks_read_it(self, world, monkeypatch):
        rows = [dict(_row("li1", _li(1)), location="Berlin, Germany"),
                _row("li2", _li(2), title="Working Student Sales (m/f/d)")]
        world.sites.scripts = {_li(1): [429] * 4, _li(2): [429] * 4}
        world(rows)
        assert sorted(world.file("body_retry_jobs.json")) == ["li1", "li2"]
        world.sites.scripts = {}
        _pages(world, monkeypatch, {_li(1): AD * 3, _li(2): SALES})       # on-site in Berlin; a sales job
        assert world([]) is None and world.model.calls == []
        drops = {r["id"]: r["filter"] for r in _audit(world) if r.get("stage") == "filter"}
        assert drops["li1"].startswith("Focus-area filter") and drops["li2"].startswith("Tech-relevance filter")
        assert {"li1", "li2"} <= set(world.seen()) and world.file("body_retry_jobs.json") == {}

    def test_when_its_attempts_end_it_must_pass_the_checks_of_title_and_place(self, world):
        rows = [dict(_row("b1", _board(1), "Personio"), location="Berlin, Germany"),
                _row("b2", _board(2), "Personio", title="Working Student Sales (m/f/d)"),
                _row("b3", _board(3), "Personio")]
        world.sites.scripts = {_board(i): [404] * 3 for i in (1, 2, 3)}
        world(rows)
        world([])
        mail = world([])                                                  # the third failed ask
        assert mail["by_hand"] == ["b3"]                                  # only the one a title and place can pass
        assert {"b1", "b2", "b3"} <= set(world.seen())
        assert world.stats()[-1]["text_retry"]["ended_on_title"] == 2
        known = {r["id"]: r for r in _audit(world) if r.get("why") == "known by title only"}
        assert known["b1"]["filter"] == "Focus-area filter" and known["b2"]["filter"] == "Tech-relevance filter"

    def test_a_place_outside_the_eu_is_still_dropped(self, world):
        row = dict(_row("li1", _li(1)), location="Bangalore, Karnataka, India")
        world.sites.scripts = {_li(1): [429] * 4}
        world([row])
        assert world.file("body_retry_jobs.json") == {} and world.file("body_retry.json") == {"li1": 0}
        assert world.stats()[-1]["text_retry"]["ids_only"] == 1

    def test_with_the_switch_off_such_rows_are_judged_on_title_and_place(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_ROWS_WAIT_FOR_TEXT", "off")
        row = dict(_row("li1", _li(1)), location="Berlin, Germany")
        world.sites.scripts = {_li(1): [429] * 4}
        world([row])
        assert world.file("body_retry_jobs.json") == {} and world.file("body_retry.json") == {"li1": 0}
        assert world.stats()[-1]["text_retry"]["ids_only"] == 1


# -- 3. one page at a time on a Workday host and on a host that refused ------------------------------------
class TestOnePageAtATime:
    def _run(self, monkeypatch, rows, refuse=(), pool=()):
        monkeypatch.setattr(scrapers, "SCRAPE_WORKERS", 6)
        clock = Clock()
        monkeypatch.setattr(scrapers, "_TextClock", lambda: clock, raising=False)
        monkeypatch.setattr(scrapers.time, "sleep", clock.sleep)
        lock, now, peak, after, asked_after = threading.Lock(), Counter(), Counter(), Counter(), Counter()
        refused = {}                                   # host -> the fake clock's time of its refusal
        # The first two pages of a host in `pool` wait for each other, so that two are in flight at
        # once whenever the code allows it, also on a slow machine.
        meets, entered = {h: threading.Barrier(2, timeout=5) for h in pool}, Counter()

        def fetch(url):
            host = urlsplit(url).netloc
            with lock:
                now[host] += 1
                peak[host] = max(peak[host], now[host])
                entered[host] += 1
                meet = meets.get(host) if entered[host] <= 2 else None
                # A page started once the text fetch knows of the refusal, i.e. after its first
                # pause (60 s). Pages the pool started while the refused answer was on its way
                # are not counted: the fetch could not know of it yet (the test failed at random).
                if host in refused and clock.now() >= refused[host] + 60:
                    after[host] = max(after[host], now[host])
                    asked_after[host] += 1
            if meet is not None:
                try:
                    meet.wait()
                except threading.BrokenBarrierError:
                    pass
            threading.Event().wait(0.02)
            with lock:
                now[host] -= 1
                if url in refuse and host not in refused:
                    refused[host] = clock.now()
                    scrapers._PAGE_ANSWER.refused, scrapers._PAGE_ANSWER.status = True, 429
                    scrapers._PAGE_ANSWER.statuses, scrapers._PAGE_ANSWER.requests = [429], 1
                    return ""
            return AD * 2
        monkeypatch.setattr(scrapers, "_fetch_full_description", fetch)
        assert main._fill_missing_bodies(rows) == []
        return peak, after, asked_after

    def test_a_workday_host_one_page_at_a_time_while_another_host_uses_the_pool(self, monkeypatch):
        rows = ([_row(f"w{i}", f"https://{WD_HOST}/Acme/job/x_R{i}", "Workday-CXS") for i in range(6)]
                + [_row(f"o{i}", _board(i, OTHER), "Personio") for i in range(8)])
        peak, _, _ = self._run(monkeypatch, rows, pool=(OTHER,))
        assert peak[WD_HOST] == 1 and peak[OTHER] >= 2

    def test_a_host_once_it_has_refused_one_page_at_a_time(self, monkeypatch):
        # 20 rows: with 8, the pool could have started them all before the refused answer came,
        # and the test then passed also on code that gives the full pool after a refusal.
        rows = [_row(f"b{i}", _board(i), "Personio") for i in range(20)]
        peak, after, asked_after = self._run(monkeypatch, rows, refuse={_board(0)}, pool=(BOARD,))
        assert peak[BOARD] >= 2                                           # the full pool before
        assert asked_after[BOARD] >= 2 and after[BOARD] == 1              # one at a time after the pause


@pytest.fixture(autouse=True)
def _retry_files_in_a_temporary_folder(monkeypatch, tmp_path):
    """A local run's retry files, for the tests that use storage without the world fixture."""
    monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
