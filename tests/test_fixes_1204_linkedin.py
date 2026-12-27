"""LinkedIn lane, second round (2026-12-04).

A check of the read share of 1 December found: hours a list gave up in a
LinkedIn-only read appeared in no email; job pages were asked again one or two seconds
after a refusal and doubled the requests of a read; the 48-hour warning could never
clear; with fewer refusals the lists kept fewer ads than before; a keyword search that
went on where a read stopped counted as read although part of its results was never
read. These tests drive the lane with a fake LinkedIn whose postings carry a publish
time and a rank (the order is not by date), so that a window counts back from the
moment of each request, and with a clock that moves only when the lane waits or a
request takes time. No request leaves the machine: sockets are blocked in every test.
"""
import json
import random
import socket
import zlib
from datetime import timedelta

import pytest

import li_inbox
import main
import scrapers
import sweep
from test_full_daily_sweep import (EMPTY, NOW, NRW, _card, _clean_state, _marks, _Resp, _saved,  # noqa: F401
                                   FakeLinkedIn, lane)

REAL_DESCRIBE = scrapers._enrich_jobspy_descriptions
PAGE = ('<html><body><div class="show-more-less-html__markup">'
        + "We are looking for a working student for data analysis with Python and SQL. " * 6
        + "</div></body></html>")
LISTS = ("Werkstudent", "Praktikum")


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def blocked(*a, **k):
        raise RuntimeError("no request may leave the machine in these tests")
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.delenv("JOBHUNTER_LINKEDIN_SHARE", raising=False)
    # The order and the gap of before 28 December 2026: tests/test_fixes_1228_linkedin_turns.py has the new ones.
    monkeypatch.setenv("JOBHUNTER_LINKEDIN_TURNS", "off")
    monkeypatch.setattr(scrapers, "_LI_LIST_GAP_MIN", 100)


def _iso(when):
    return when.isoformat(timespec="seconds")


def _live(monkeypatch, seconds=2400):
    monkeypatch.setattr(scrapers, "_LI_PACE", 3.0)
    monkeypatch.setattr(scrapers, "_LI_SECONDS", seconds)
    monkeypatch.setattr(scrapers, "_LI_DEPTH", 200)
    monkeypatch.setattr(scrapers, "_LI_LIST_LIMIT", 800)


def _switch(monkeypatch, on):
    if on:
        monkeypatch.delenv("JOBHUNTER_LINKEDIN_SHARE", raising=False)
    else:
        monkeypatch.setenv("JOBHUNTER_LINKEDIN_SHARE", "off")


def _write_marks(tmp_path, rows):
    (tmp_path / "search_marks.json").write_text(json.dumps(rows), encoding="utf-8")


class Timed:
    """A LinkedIn whose searches hold postings with a publish time and a rank. A page is
    the ten postings from the asked start among those published within the asked hours
    before the moment of the request, best rank first. Job pages answer with an ad text.
    Refusals by the number of the search request, of the job page, or of any request
    (each counted from the start of the read)."""

    def __init__(self):
        self.clock = [0.0]
        self.posts = {}
        self.calls = []                          # (words, location, start, hours)
        self.log = []                            # (lane seconds, kind, what, status)
        self.refuse_search = lambda n: False
        self.refuse_page = lambda n: False
        self.refuse_any = lambda n: False
        self.page_status = {}
        self.latency = 0.0

    def new_read(self):
        self.calls.clear()
        self.log.clear()

    def add(self, words, location, count, start, end, seed=1, rank=None, title=None):
        rng = random.Random(f"{seed}|{words}|{location}|{start.isoformat()}")
        base = (zlib.crc32(f"{words}|{location}".encode()) % 9000 + 1000) * 100000
        rows = self.posts.setdefault((words, location), [])
        span = (end - start).total_seconds()
        out = []
        for _ in range(count):
            i = len(rows)
            when = start + timedelta(seconds=rng.uniform(0, span))
            name = title(rng, i) if title else f"{words} {i}"
            rows.append((base + i, name, when, rng.random() if rank is None else rank(i)))
            out.append(rows[-1])
        return out

    def wall(self):
        return sweep.run_start() + timedelta(seconds=self.clock[0])

    def results(self, words, location, hours, wall=None):
        wall = wall or self.wall()
        since = wall - timedelta(hours=hours)
        return sorted((r for r in self.posts.get((words, location), []) if since <= r[2] <= wall),
                      key=lambda r: -r[3])

    def get(self, url, params=None, **kw):
        n_any = len(self.log) + 1
        t = self.clock[0]
        self.clock[0] += self.latency
        if "/jobs/view/" in url:
            n = sum(1 for e in self.log if e[1] == "page") + 1
            status = 429 if (self.refuse_page(n) or self.refuse_any(n_any)) else self.page_status.get(n, 200)
            self.log.append((t, "page", url.rsplit("/", 1)[1], status))
            return _Resp(status, PAGE if status == 200 else "")
        assert "seeMoreJobPostings" in url, url
        words, location, start = params["keywords"], params["location"], int(params["start"])
        hours = int(params["f_TPR"][1:]) // 3600
        self.calls.append((words, location, start, hours))
        if self.refuse_search(len(self.calls)) or self.refuse_any(n_any):
            self.log.append((t, "search", (words, start, hours), 429))
            return _Resp(429, "")
        rows = self.results(words, location, hours)[start:start + 10]
        self.log.append((t, "search", (words, start, hours), 200, len(rows)))
        place = "Bonn, North Rhine-Westphalia, Germany" if location == NRW else "Berlin, Germany"
        return _Resp(200, "".join(_card(num, title, place) for num, title, *_ in rows) or EMPTY)

    def starts(self, words):
        return [c[2] for c in self.calls if c[0] == words]

    @staticmethod
    def url(row):
        return f"https://www.linkedin.com/jobs/view/{row[0]}"


class Pipeline:
    """The lane in email runs and LinkedIn-only reads over time, with the seen jobs of the
    delivered email runs, as main.node_scrape, node_persist and read_linkedin_only keep them."""

    def __init__(self, lane, monkeypatch, tmp_path, timed, real_texts=True, **plan):
        self.l = lane(fake=FakeLinkedIn(), **plan)
        self.mp, self.tmp, self.timed = monkeypatch, tmp_path, timed
        monkeypatch.setattr(scrapers.requests, "get", timed.get)
        timed.clock = self.l.clock
        if real_texts:
            monkeypatch.setattr(scrapers, "_enrich_jobspy_descriptions", REAL_DESCRIBE)
        monkeypatch.setattr(main, "_LINKEDIN_READS_FILE", str(tmp_path / "linkedin_reads.jsonl"))
        self.seen: dict = {}
        self.reads = []                          # (kind, requests, seconds)

    def email(self, when, delivered=True):
        """(jobs, warnings, note) of an email run's lane at `when`."""
        self.timed.new_read()
        self.mp.setattr(scrapers, "KNOWN_JOB_IDS", set(self.seen))
        self.mp.setattr(li_inbox, "_now", lambda: when)
        jobs = self.l.run(now=when, save=False)
        warnings, note = scrapers.linkedin_lane_warnings(), scrapers.linkedin_lane_note()
        if delivered:
            sweep.save()
            self.seen.update({j["id"]: "seen" for j in jobs})
        self.reads.append(("email", len(self.timed.log), self.l.clock[0], self._split()))
        return jobs, warnings, note

    def _split(self):
        """(search requests, refused search requests, job pages, seconds from the first request
        to the last) of the read just done."""
        log = self.timed.log
        return (sum(1 for e in log if e[1] == "search"), sum(1 for e in log if e[1] == "search" and e[3] == 429),
                sum(1 for e in log if e[1] == "page"), log[-1][0] - log[0][0] if len(log) > 1 else 0.0)

    def li_only(self, when):
        """The postings a LinkedIn-only read at `when` keeps for the next email run."""
        self.mp.setattr(sweep, "_now", lambda: when)
        self.mp.setattr(li_inbox, "_now", lambda: when)
        self.mp.setattr(main, "load_seen", lambda: dict(self.seen))
        self.timed.new_read()
        self.l.clock[0] = 0.0
        self.l.sleeps.clear()
        main.read_linkedin_only()
        self.reads.append(("li", len(self.timed.log), self.l.clock[0], self._split()))
        return li_inbox.load(now=when)


# -- F1: job pages are asked like search pages ------------------------------------------
class TestJobPages:
    @staticmethod
    def _one_list(lane, monkeypatch, tmp_path, cards=3):
        timed = Timed()
        timed.add("Werkstudent", NRW, cards, NOW - timedelta(hours=20), NOW - timedelta(hours=1))
        p = Pipeline(lane, monkeypatch, tmp_path, timed, pools=(), nrw_only=("Werkstudent",))
        return p.l, timed

    def test_a_refused_job_page_is_waited_out_like_a_search_page(self, lane, monkeypatch, tmp_path):
        l, timed = self._one_list(lane, monkeypatch, tmp_path)
        timed.refuse_page = lambda n: n == 1
        l.run()
        pages = [e for e in timed.log if e[1] == "page"]
        assert [e[3] for e in pages] == [429, 200, 200, 200]
        assert pages[1][2] == pages[0][2]                       # the same page, asked again ...
        assert pages[1][0] - pages[0][0] >= 60                  # ... only after the lane's wait
        assert 60 in l.sleeps and 2.0 not in l.sleeps and 1.0 not in l.sleeps
        r = scrapers.LINKEDIN_REPORT
        assert r["texts"] == {"asked": 4, "refused": 1, "failed": 0, "waited_s": 60}
        assert r["refusals"] == 0 and r["waited_s"] == 0        # search requests only, as before
        assert r["pace_top"] == 6.0 and r["described"] == 3

    def test_no_request_follows_a_refused_job_page_within_the_wait(self, lane, monkeypatch, tmp_path):
        l, timed = self._one_list(lane, monkeypatch, tmp_path, cards=25)
        timed.refuse_page = lambda n: n in (2, 7, 8)
        l.run()
        refused = [i for i, e in enumerate(timed.log[:-1]) if e[3] == 429]
        assert len(refused) == 3
        assert all(timed.log[i + 1][0] - timed.log[i][0] >= 60 for i in refused)

    def test_a_job_page_that_fails_is_asked_once(self, lane, monkeypatch, tmp_path):
        l, timed = self._one_list(lane, monkeypatch, tmp_path)
        timed.page_status = {1: 500}
        l.run()
        pages = [e for e in timed.log if e[1] == "page"]
        assert len(pages) == 3 and len({e[2] for e in pages}) == 3
        assert scrapers.LINKEDIN_REPORT["texts"]["failed"] == 1
        assert scrapers.LINKEDIN_REPORT["described"] == 2

    def test_four_refusals_in_a_row_end_the_lane_on_job_pages_too(self, lane, monkeypatch, tmp_path):
        l, timed = self._one_list(lane, monkeypatch, tmp_path)
        timed.refuse_page = lambda n: True
        l.run()
        assert [s for s in l.sleeps if s >= 60] == [60, 120, 240, 240]
        assert sum(1 for e in timed.log if e[1] == "page") == 5
        r = scrapers.LINKEDIN_REPORT
        assert r["halt"] == "refused" and r["texts_left"] == 2

    @staticmethod
    def _pauses(monkeypatch):
        pauses = []

        def spy(jobs, **kw):
            pauses.append(kw.get("linkedin_pause"))
            return REAL_DESCRIBE(jobs, **kw)
        monkeypatch.setattr(scrapers, "_enrich_jobspy_descriptions", spy)
        return pauses

    def test_after_a_refusal_job_pages_are_held_to_search_requests_at_the_slowest_pace(self, lane, monkeypatch,
                                                                                       tmp_path):
        l, timed = self._one_list(lane, monkeypatch, tmp_path, cards=45)
        timed.refuse_search = lambda n: n == 2
        pauses = self._pauses(monkeypatch)
        l.run()
        # 40 cards after five search requests (4 + 60 + 6 + 6 s so far, and the pause
        # of 6 s after the fifth still to come). Once LinkedIn has refused, a request
        # may cost no less than the slowest pace plus its share of the waits,
        # 12 + 60 / 5 = 24 s: the five search requests and the first job page should
        # have taken 6 x 24 s, so that page waits for what is missing, the rest 24 s.
        per_request = scrapers._LI_PACE_MAX + 60 / 5
        assert pauses[0] == pytest.approx(6 * per_request - (4 + 60 + 6 + 6 + 6))
        assert pauses[1:40] == pytest.approx([per_request] * 39)
        # the last five come after a sixth search request (now 12 + 60 / 6 = 22 s a
        # request): the forty before them paid for four of them, the fifth waits for
        # what is missing (51 x 22 - (88 + 62 + 39 x 24 + 4 x 6) = 12 s)
        assert pauses[40:] == pytest.approx([6.0, 6.0, 6.0, 6.0, 12.0])

    def test_while_a_list_has_hours_to_read_again_the_same_bound_holds(self, lane, monkeypatch, tmp_path):
        timed = Timed()
        timed.add("Werkstudent", NRW, 45, NOW - timedelta(hours=5, minutes=30), NOW - timedelta(minutes=10))
        timed.add("Werkstudent", NRW, 200, NOW - timedelta(hours=30), NOW - timedelta(hours=7), seed=2)
        _write_marks(tmp_path, {"linkedin|nrw|werkstudent": {
            "covered": _iso(NOW - timedelta(hours=4)), "from": _iso(NOW - timedelta(hours=4)),
            "asked": _iso(NOW - timedelta(hours=4)),
            "owed": [{"since": _iso(NOW - timedelta(hours=30)), "until": _iso(NOW - timedelta(hours=8)),
                      "read": 100, "at": _iso(NOW - timedelta(hours=8)), "state": "open", "said": "open"}]}})
        p = Pipeline(lane, monkeypatch, tmp_path, timed, pools=(), nrw_only=("Werkstudent",))
        timed.refuse_search = lambda n: n == 2
        pauses = self._pauses(monkeypatch)
        p.l.run()
        # 12 s (the slowest pace) plus 60 s of waits over five search requests: 24 s a
        # request; the five search requests and this page should have taken 6 x 24 s
        per_request = scrapers._LI_PACE_MAX + 60 / 5
        assert pauses[0] == pytest.approx(6 * per_request - (4 + 60 + 6 + 6 + 6))
        assert pauses[1:40] == pytest.approx([per_request] * 39)

    def test_without_refusals_a_job_page_waits_the_pause(self, lane, monkeypatch, tmp_path):
        l, timed = self._one_list(lane, monkeypatch, tmp_path, cards=25)
        pauses = []

        def spy(jobs, **kw):
            pauses.append(kw.get("linkedin_pause"))
            return REAL_DESCRIBE(jobs, **kw)
        monkeypatch.setattr(scrapers, "_enrich_jobspy_descriptions", spy)
        l.run()
        assert pauses == [4.0] * 25

    def test_the_texts_are_asked_every_40_cards_as_before(self, lane, monkeypatch, tmp_path):
        l, timed = self._one_list(lane, monkeypatch, tmp_path, cards=45)
        l.run()
        kinds = [e[1] for e in timed.log]
        assert kinds == ["search"] * 4 + ["page"] * 40 + ["search"] + ["page"] * 5

    def test_with_the_switch_off_job_pages_are_asked_as_before(self, lane, monkeypatch, tmp_path):
        # 2026-12-09, follow-up: main's quick second ask after a refusal stays only with
        # JOBHUNTER_REFUSED_PAGE_LATER=off (tests/test_fixes_1209_text_fetch.py).
        monkeypatch.setenv("JOBHUNTER_REFUSED_PAGE_LATER", "off")
        l, timed = self._one_list(lane, monkeypatch, tmp_path)
        timed.refuse_page = lambda n: n == 1
        seen = []

        def spy(jobs, **kw):
            seen.append(kw)
            return REAL_DESCRIBE(jobs, **kw)
        monkeypatch.setattr(scrapers, "_enrich_jobspy_descriptions", spy)
        _switch(monkeypatch, False)
        l.run()
        assert [{k: v for k, v in kw.items() if k != "stats"} for kw in seen] == \
            [{"quiet": True, "linkedin_workers": 1, "linkedin_pause": 4.0}] * 3
        assert 2.0 in l.sleeps                                  # main's quick second ask stays
        assert not scrapers.LINKEDIN_REPORT.get("texts")


# -- F1 and F5: against the switch off (main's lane), over many reads ----------------------
QUERIES = ("Search A", "Search B", "Search C", "Search D", "Search E", "Search F")


def _schedule(first, days, per_day):
    """Read times in UTC with a flag for the email runs: the production schedule (06:30,
    10:00, 13:30, 17:00, 22:30 Berlin; emails at 10:00 and 17:00) or a read every two hours."""
    out = []
    for d in range(days):
        day = first + timedelta(days=d)
        if per_day == 5:
            slots = ((5, 30, False), (9, 0, True), (12, 30, False), (16, 0, True), (21, 30, False))
        else:
            slots = tuple((1 + 2 * k, 0, 1 + 2 * k in (9, 15)) for k in range(12))
        out += [(day.replace(hour=hh, minute=mm), email) for hh, mm, email in slots]
    return out


def _many_reads(lane, monkeypatch, tmp_path, on, refusals, per_day, days=2, seconds=900, every=False,
                list_rate=20.0, kw_rate=12.0):
    """Every read of `days` days under one refusal pattern: the pipeline (reads, seen) and
    the list postings and keyword postings ever kept."""
    for name in ("search_marks.json", "linkedin_inbox.jsonl", "linkedin_reads.jsonl"):
        (tmp_path / name).unlink(missing_ok=True)
    first = NOW.replace(hour=0, minute=0, second=0) + timedelta(days=1)
    timed = Timed()
    timed.latency = 0.8
    begin, end = first - timedelta(days=3), first + timedelta(days=days + 1)
    hours = (end - begin).total_seconds() / 3600
    for words in LISTS:
        timed.add(words, NRW, int(list_rate * hours), begin, end, seed=3,
                  title=lambda rng, i, w=words: f"{w} {'Data Science' if rng.random() < 0.25 else 'Marketing'} {i}")
    for words in QUERIES:
        timed.add(words, "Germany", int(kw_rate * hours), begin, end, seed=5)
    # where production stands: the lists read to their end at the last read, the keyword
    # searches long unread
    reads = _schedule(first, days, per_day)
    before = _iso(reads[0][0] - timedelta(hours=4))
    marks = {f"linkedin|nrw|{w.lower()}": {"covered": before, "asked": before} for w in LISTS}
    marks.update({f"linkedin|q|{q.lower()}": {"covered": _iso(reads[0][0] - timedelta(hours=100)), "asked": before}
                  for q in QUERIES})
    _write_marks(tmp_path, marks)
    p = Pipeline(lane, monkeypatch, tmp_path, timed, pools=(), nrw_only=LISTS, queries=QUERIES)
    monkeypatch.setattr(scrapers, "TITLE_IS_TECH",
                        lambda title: main._is_tech_relevant({"title": title, "description": ""}))
    _live(monkeypatch, seconds)
    _switch(monkeypatch, on)
    rng = random.Random(7)
    kept = set()
    for when, email in reads:
        refused = {n for n in range(1, 3000) if rng.random() < refusals}
        if every:
            timed.refuse_any, timed.refuse_search = (lambda n, r=refused: n in r), (lambda n: False)
        else:
            timed.refuse_search, timed.refuse_any = (lambda n, r=refused: n in r), (lambda n: False)
        jobs = p.email(when)[0] if email else p.li_only(when)
        kept |= {j["url"] for j in jobs}
    lists = {timed.url(r) for w in LISTS for r in timed.posts[(w, NRW)]}
    words = {timed.url(r) for q in QUERIES for r in timed.posts[(q, "Germany")]}
    return p, kept & lists, kept & words


def _rate(reads):
    """Requests a minute: the gaps between a read's requests, over all reads (where a read
    stops after its last request does not count)."""
    return sum(max(0, r[1] - 1) for r in reads) / (sum(r[3][3] for r in reads) / 60)


class TestNeverFasterThanMain:
    @pytest.mark.parametrize("refusals,every,per_day", [
        (0.35, False, 5), (0.35, True, 5), (0.35, False, 12), (0.17, False, 5), (0.17, False, 12),
        (0.0, False, 5), (0.0, False, 12)])
    def test_requests_per_minute_and_per_read_are_never_above_mains(self, lane, monkeypatch, tmp_path,
                                                                    refusals, every, per_day):
        old = _many_reads(lane, monkeypatch, tmp_path, False, refusals, per_day, every=every)[0].reads
        new = _many_reads(lane, monkeypatch, tmp_path, True, refusals, per_day, every=every)[0].reads
        assert _rate(new) <= _rate(old) * (1 + 1e-9)
        assert max(r[1] for r in new) <= max(r[1] for r in old)
        assert sum(r[1] for r in new) <= sum(r[1] for r in old)


class TestAsCompleteAsMain:
    @pytest.mark.parametrize("per_day", [5, 12])
    def test_without_refusals_at_least_as_complete_as_main(self, lane, monkeypatch, tmp_path, per_day):
        _, old_lists, old_words = _many_reads(lane, monkeypatch, tmp_path, False, 0.0, per_day)
        _, new_lists, new_words = _many_reads(lane, monkeypatch, tmp_path, True, 0.0, per_day)
        assert new_lists >= old_lists                           # every list posting main kept
        assert len(new_words) >= len(old_words)                 # and as many keyword postings

    @pytest.mark.parametrize("per_day", [5, 12])
    def test_with_some_refusals_the_lists_keep_at_least_what_main_keeps(self, lane, monkeypatch, tmp_path,
                                                                       per_day):
        _, old_lists, _ = _many_reads(lane, monkeypatch, tmp_path, False, 0.17, per_day)
        _, new_lists, _ = _many_reads(lane, monkeypatch, tmp_path, True, 0.17, per_day)
        assert len(new_lists) >= len(old_lists)

    def test_the_lists_new_hours_come_first_and_the_keyword_searches_get_the_rest(self, lane, monkeypatch,
                                                                                  tmp_path):
        timed = Timed()
        for words in LISTS:
            timed.add(words, NRW, 25, NOW - timedelta(hours=20), NOW - timedelta(hours=1))
        timed.add("Search A", "Germany", 25, NOW - timedelta(hours=20), NOW - timedelta(hours=1))
        p = Pipeline(lane, monkeypatch, tmp_path, timed, real_texts=False, pools=(), nrw_only=LISTS,
                     queries=("Search A",))
        p.l.run()
        assert [c[:3] for c in timed.calls] == [
            ("Werkstudent", NRW, 0), ("Praktikum", NRW, 0), ("Werkstudent", NRW, 10), ("Praktikum", NRW, 10),
            ("Werkstudent", NRW, 20), ("Praktikum", NRW, 20),
            ("Search A", "Germany", 0), ("Search A", "Germany", 10), ("Search A", "Germany", 20)]

    @pytest.mark.parametrize("refused", [1, 2])
    def test_a_refused_list_request_hands_the_turn_to_the_other_list_as_before(self, lane, monkeypatch,
                                                                              tmp_path, refused):
        orders = {}
        for on in (False, True):
            timed = Timed()
            for words in LISTS:
                timed.add(words, NRW, 45, NOW - timedelta(hours=20), NOW - timedelta(hours=1))
            timed.refuse_search = lambda n: n == refused
            p = Pipeline(lane, monkeypatch, tmp_path, timed, real_texts=False, pools=(), nrw_only=LISTS)
            _switch(monkeypatch, on)
            p.l.run()
            orders[on] = timed.calls[:refused + 2]
        # after the refusal the other list is asked, then the refused request: as on main
        assert orders[True] == orders[False]


# -- F3: hours a list gives up are said in the email and asked for again ----------------------
class TestHoursGivenUp:
    @staticmethod
    def _busy_list(lane, monkeypatch, tmp_path, cards=600, hours=24):
        timed = Timed()
        timed.add("Werkstudent", NRW, cards, NOW - timedelta(hours=hours), NOW - timedelta(minutes=10))
        return Pipeline(lane, monkeypatch, tmp_path, timed, real_texts=False, pools=(), nrw_only=("Werkstudent",))

    def test_a_list_cut_short_keeps_the_stretch_it_gives_up_in_its_mark(self, lane, monkeypatch, tmp_path):
        p = self._busy_list(lane, monkeypatch, tmp_path)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 40)        # eleven pages at 4 s
        p.email(NOW)
        mark = _saved(tmp_path)["linkedin|nrw|werkstudent"]
        assert mark["owed"] == [{"since": _iso(NOW - timedelta(hours=24)), "until": _iso(NOW), "read": 110,
                                 "at": _iso(NOW), "state": "open", "said": "open"}]
        assert mark["from"] == _iso(NOW)
        assert scrapers.LINKEDIN_REPORT["lists_given_up_h"] == {"nrw|werkstudent": 24}

    def test_hours_given_up_in_a_linkedin_only_read_are_said_in_the_next_email(self, lane, monkeypatch,
                                                                              tmp_path):
        p = self._busy_list(lane, monkeypatch, tmp_path)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 40)
        p.li_only(NOW)
        assert _saved(tmp_path)["linkedin|nrw|werkstudent"]["owed"][0]["said"] == ""
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 60)        # the new hours fit, the rest does not
        _, warnings, _ = p.email(NOW + timedelta(hours=3, minutes=30))
        (said,) = [w for w in warnings if "could not read" in w]
        assert "'Werkstudent'" in said and "24 hours" in said and "110 postings" in said
        assert scrapers._li_span_text(_iso(NOW - timedelta(hours=24)), _iso(NOW)) in said
        assert "asked for again while they are fresh" in said
        assert _saved(tmp_path)["linkedin|nrw|werkstudent"]["owed"][0]["said"] == "open"
        _, warnings, _ = p.email(NOW + timedelta(hours=7))      # said once
        assert not [w for w in warnings if "could not read" in w]

    def test_the_stretch_is_read_again_when_requests_allow(self, lane, monkeypatch, tmp_path):
        p = self._busy_list(lane, monkeypatch, tmp_path)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 40)
        first, _, _ = p.email(NOW)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 10 ** 6)
        later = NOW + timedelta(hours=5)
        second, warnings, _ = p.email(later)
        again = [c for c in p.timed.calls if c[3] == 24 + 5 + sweep.SLACK_HOURS]   # its start, slack, to now
        assert again and again[0][2] == 110 - scrapers._LI_PAGE_SIZE    # one page before the point
        everything = {p.timed.url(r) for r in p.timed.results("Werkstudent", NRW, 24, NOW)}
        assert everything <= {j["url"] for j in first + second}
        (said,) = [w for w in warnings if "read again" in w]
        assert "'Werkstudent'" in said and "24 hours" in said
        assert _saved(tmp_path)["linkedin|nrw|werkstudent"].get("owed", []) == []    # said and done

    def test_a_stretch_whose_start_leaves_the_lists_48_hours_is_said_lost(self, lane, monkeypatch, tmp_path):
        p = self._busy_list(lane, monkeypatch, tmp_path, cards=2000, hours=80)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 40)
        p.email(NOW)                                            # gives up from NOW - 24 h
        _, warnings, _ = p.email(NOW + timedelta(hours=20))
        assert not [w for w in warnings if " lost " in w]
        _, warnings, _ = p.email(NOW + timedelta(hours=25))     # 49 hours after that start
        (said,) = [w for w in warnings if " lost " in w]
        assert "'Werkstudent'" in said and "freshness rule" in said
        assert scrapers._li_span_text(_iso(NOW - timedelta(hours=24)), _iso(NOW)) in said

    def test_an_email_that_is_not_delivered_says_it_again_next_time(self, lane, monkeypatch, tmp_path):
        p = self._busy_list(lane, monkeypatch, tmp_path)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 40)
        p.li_only(NOW)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 60)
        _, first, _ = p.email(NOW + timedelta(hours=3), delivered=False)
        _, second, _ = p.email(NOW + timedelta(hours=4))
        assert [w for w in first if "could not read" in w] == [w for w in second if "could not read" in w] != []

    def test_the_first_read_after_the_change_says_what_the_old_marks_give_up(self, lane, monkeypatch,
                                                                             tmp_path):
        _write_marks(tmp_path, {"linkedin|nrw|werkstudent": {
            "covered": _iso(NOW - timedelta(hours=27)), "asked": _iso(NOW - timedelta(hours=3))}})
        p = self._busy_list(lane, monkeypatch, tmp_path, cards=600, hours=30)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 60)        # its new hours, then part of the rest
        _, warnings, _ = p.email(NOW)
        (said,) = [w for w in warnings if "could not read" in w]
        assert "'Werkstudent'" in said and "26 hours" in said
        entry = _saved(tmp_path)["linkedin|nrw|werkstudent"]["owed"][0]
        assert (entry["since"], entry["until"], entry["read"]) == (
            _iso(NOW - timedelta(hours=29)), _iso(NOW - timedelta(hours=3)), 0)
        assert {c[3] for c in p.timed.calls if c[2] == 0}.issuperset({3 + 2})   # the new hours first

    def test_hours_cut_off_by_the_48_hour_window_are_said_lost(self, lane, monkeypatch, tmp_path):
        _write_marks(tmp_path, {"linkedin|nrw|werkstudent": {
            "covered": _iso(NOW - timedelta(hours=70)), "from": _iso(NOW - timedelta(hours=70)),
            "asked": _iso(NOW - timedelta(hours=3))}})
        p = self._busy_list(lane, monkeypatch, tmp_path, cards=60, hours=30)
        _, warnings, _ = p.email(NOW)
        (said,) = [w for w in warnings if " lost " in w]
        assert "'Werkstudent'" in said and "24 hours" in said
        assert {c[3] for c in p.timed.calls} == {48}

    def test_nothing_given_up_leaves_the_marks_without_an_email_saying_it(self, lane, monkeypatch, tmp_path):
        p = self._busy_list(lane, monkeypatch, tmp_path, cards=4000, hours=200)
        p.timed.add("Werkstudent", NRW, 3200, NOW - timedelta(minutes=10), NOW + timedelta(hours=160), seed=5)
        rng = random.Random(11)
        given, said = set(), []
        for n in range(31):
            when = NOW + timedelta(hours=5 * n)
            monkeypatch.setattr(scrapers, "_LI_SECONDS", rng.choice([30, 60, 200, 10 ** 5]))
            if n % 3 and n != 30:
                p.li_only(when)
            else:
                said += p.email(when)[1]
            for e in _saved(tmp_path).get("linkedin|nrw|werkstudent", {}).get("owed", []):
                given.add((e["since"], e["until"]))
        assert len(given) >= 3
        text = " ".join(said)
        assert all(scrapers._li_span_text(since, until) in text for since, until in given)


# -- F6: a keyword search that goes on counts as read only with its newest results -----------
class TestGoingOn:
    @staticmethod
    def _search(lane, monkeypatch, tmp_path, new_on_top=False):
        timed = Timed()
        old = timed.add("Search A", "Germany", 400, NOW - timedelta(hours=47), NOW - timedelta(minutes=5))
        later = NOW + timedelta(hours=5)
        new = timed.add("Search A", "Germany", 28, NOW + timedelta(minutes=5), later - timedelta(minutes=5),
                        seed=9, rank=(lambda i: 2.0 + i) if new_on_top else None)
        _write_marks(tmp_path, {"linkedin|q|search a": {"covered": _iso(NOW - timedelta(hours=300)),
                                                        "asked": _iso(NOW - timedelta(hours=3))}})
        p = Pipeline(lane, monkeypatch, tmp_path, timed, real_texts=False, pools=(), queries=("Search A",))
        monkeypatch.setattr(scrapers, "_LI_DEPTH", 200)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 40)        # eleven pages
        return p, later, old, new

    @pytest.mark.parametrize("new_on_top", [False, True])
    def test_it_counts_as_read_when_the_same_read_reads_its_newest_results_first(self, lane, monkeypatch,
                                                                                tmp_path, new_on_top):
        p, later, old, new = self._search(lane, monkeypatch, tmp_path, new_on_top)
        top_then = {p.timed.url(r) for r in p.timed.results("Search A", "Germany", 48, NOW)[:200]}
        first, _, _ = p.email(NOW)
        assert _saved(tmp_path)["linkedin|q|search a"]["pass"]["read"] == 110
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 2400)
        second, _, _ = p.email(later)
        calls = p.timed.calls
        newest = [c for c in calls if c[3] == 5 + sweep.SLACK_HOURS]
        assert calls[:len(newest)] == newest and newest[0][2] == 0        # the newest results first
        found = sum(e[4] for e in p.timed.log if e[1] == "search" and e[2][2] == 5 + sweep.SLACK_HOURS)
        rest = calls[len(newest):]
        # then on from one page back, to the depth plus what the newest results held
        assert [c[2:] for c in rest] == [(start, 48 + 5) for start in range(100, 200 + found, 10)]
        kept = {j["url"] for j in first + second}
        assert {p.timed.url(r) for r in new} <= kept                      # every new posting
        assert top_then <= kept                                           # and the first 200 of then
        mark = _saved(tmp_path)["linkedin|q|search a"]
        assert mark["covered"] == _iso(later) and "pass" not in mark and mark["looked"] == _iso(later)

    def test_cut_short_again_it_does_not_count_and_goes_behind(self, lane, monkeypatch, tmp_path):
        p, later, _, _ = self._search(lane, monkeypatch, tmp_path)
        p.email(NOW)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 12)        # four pages of its newest results
        p.email(later)
        mark = _saved(tmp_path)["linkedin|q|search a"]
        assert mark["covered"] == _iso(NOW - timedelta(hours=300))           # not read
        assert "pass" not in mark and mark["looked"] == _iso(later)
        marks = _saved(tmp_path)
        marks["linkedin|q|search b"] = {"covered": _iso(NOW - timedelta(hours=100)), "asked": _iso(NOW)}
        _write_marks(tmp_path, marks)
        p.timed.add("Search B", "Germany", 30, NOW - timedelta(hours=40), NOW)
        monkeypatch.setattr(scrapers, "_queries_by_form", lambda: ["Search A", "Search B"])
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 2400)
        p.email(later + timedelta(hours=3))
        assert p.timed.calls[0][0] == "Search B"                # the one that waited longer goes first

    def test_a_broad_search_whose_newest_results_reach_the_depth_is_not_stitched(self, lane, monkeypatch,
                                                                                 tmp_path):
        p, later, _, _ = self._search(lane, monkeypatch, tmp_path)
        p.email(NOW)
        p.timed.add("Search A", "Germany", 300, NOW + timedelta(minutes=5), later - timedelta(minutes=5), seed=4)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 2400)
        p.email(later)
        assert p.timed.starts("Search A") == list(range(0, 200, 10))      # its newest 200, nothing older
        mark = _saved(tmp_path)["linkedin|q|search a"]
        assert mark["covered"] == _iso(NOW - timedelta(hours=300)) and mark["looked"] == _iso(later)
        assert "pass" not in mark
        r = scrapers.LINKEDIN_REPORT                                      # not read as far as planned
        assert (r["done"], r["cut_short"], r["reasons"]) == (0, 1, {"newest": 1})
        assert "only the newest results of a search could be read" in scrapers.linkedin_lane_note()

    def test_refused_before_its_first_page_the_reading_stays_open(self, lane, monkeypatch, tmp_path):
        p, later, _, _ = self._search(lane, monkeypatch, tmp_path)
        p.email(NOW)
        before = _saved(tmp_path)["linkedin|q|search a"]["pass"]
        p.timed.refuse_search = lambda n: True
        p.email(later)
        assert _saved(tmp_path)["linkedin|q|search a"]["pass"] == before

    def test_a_search_read_in_one_read_counts_as_before(self, lane, monkeypatch, tmp_path):
        p, later, _, _ = self._search(lane, monkeypatch, tmp_path)
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 2400)
        p.email(NOW)
        assert p.timed.starts("Search A") == list(range(0, 200, 10))
        mark = _saved(tmp_path)["linkedin|q|search a"]
        assert mark["covered"] == _iso(NOW) and mark["looked"] == _iso(NOW) and "pass" not in mark


# -- F4: the warning says what matters and clears when the lane keeps up ---------------------
class TestTheWarning:
    def test_it_clears_when_the_lane_keeps_up(self, lane, monkeypatch, tmp_path):
        timed = Timed()
        start = NOW - timedelta(days=3)
        queries = ("Search A", "Search B", "Search C")
        for words in LISTS:
            timed.add(words, NRW, 72 * 10, start, NOW + timedelta(days=3), seed=2)
        for words in queries:
            timed.add(words, "Germany", 72 * 3, start, NOW + timedelta(days=3), seed=4)
        _write_marks(tmp_path, {f"linkedin|q|{q.lower()}": {"covered": _iso(NOW - timedelta(hours=200)),
                                                           "asked": _iso(NOW - timedelta(hours=3))}
                                for q in queries})
        p = Pipeline(lane, monkeypatch, tmp_path, timed, real_texts=False, pools=(), nrw_only=LISTS,
                     queries=queries)
        _live(monkeypatch)
        _, first, _ = p.email(NOW)
        _, second, _ = p.email(NOW + timedelta(hours=7))
        assert not [w for w in first + second if w.startswith("LinkedIn")]

    def test_the_keyword_sentence_counts_the_searches_not_read_in_48_hours(self, lane, monkeypatch, tmp_path):
        _write_marks(tmp_path, {"linkedin|q|search a": {"covered": _iso(NOW - timedelta(hours=60)),
                                                        "asked": _iso(NOW - timedelta(hours=3))},
                                "linkedin|q|search b": {"covered": _iso(NOW - timedelta(hours=900)),
                                                        "asked": _iso(NOW - timedelta(hours=3))},
                                "linkedin|q|search c": {"covered": _iso(NOW - timedelta(hours=10)),
                                                        "asked": _iso(NOW - timedelta(hours=3))}})
        fake = FakeLinkedIn(default=3)
        fake.refuse_from = 1
        lane(fake=fake, pools=(), queries=("Search A", "Search B", "Search C")).run()
        (warning,) = scrapers.linkedin_lane_warnings()
        assert "2 of 3 keyword searches were not read as far as planned in the last 48 hours" in warning
        assert "1 was read in the last day" in warning
        assert "longest" not in warning and "only_here" in warning
        assert scrapers.LINKEDIN_REPORT["unread_h"] == {"q|search a": 60, "q|search b": 900}

    def test_a_list_that_keeps_up_with_its_new_hours_is_not_overdue(self, lane, monkeypatch, tmp_path):
        _write_marks(tmp_path, {"linkedin|nrw|werkstudent": {
            "covered": _iso(NOW - timedelta(hours=60)), "from": _iso(NOW - timedelta(hours=4)),
            "asked": _iso(NOW - timedelta(hours=4)),
            "owed": [{"since": _iso(NOW - timedelta(hours=62)), "until": _iso(NOW - timedelta(hours=4)),
                      "read": 100, "at": _iso(NOW - timedelta(hours=4)), "state": "lost", "said": "lost"}]}})
        lane(fake=FakeLinkedIn(default=3), pools=(), nrw_only=("Werkstudent",)).run()
        assert scrapers.linkedin_lane_warnings() == []

    def test_a_stretch_that_cannot_be_told_in_clock_time_is_said_all_the_same(self):
        said = scrapers._li_owed_sentences({"nrw|werkstudent": [
            {"since": "soon", "until": "later", "read": 40, "at": "", "state": "open", "said": ""}]})
        assert len(said) == 1 and "'Werkstudent'" in said[0] and "40 postings of them read" in said[0]

    def test_with_the_switch_off_the_warning_is_mains(self, lane, monkeypatch, tmp_path):
        _marks(tmp_path, **{"linkedin__nrwq__teilzeit data": 60})
        fake = FakeLinkedIn(default=3)
        fake.refuse_from = 1
        l = lane(fake=fake, pools=())
        monkeypatch.setattr(scrapers, "_LI_NRW_QUERIES", ("Teilzeit Data",))
        _switch(monkeypatch, False)
        l.run()
        assert scrapers.linkedin_lane_warnings() == [
            "LinkedIn: 1 searches (1 of them full lists) have not been read as far as planned for more than "
            "48 hours (longest: 60 h). What they find later can be too old for the freshness rule."]


# -- the switch restores main ------------------------------------------------------------------
class TestTheSwitch:
    def test_with_the_switch_off_the_marks_get_only_mains_fields(self, lane, monkeypatch, tmp_path):
        timed = Timed()
        timed.add("Werkstudent", NRW, 600, NOW - timedelta(hours=24), NOW)
        timed.add("Search A", "Germany", 400, NOW - timedelta(hours=24), NOW)
        p = Pipeline(lane, monkeypatch, tmp_path, timed, real_texts=False, pools=(), nrw_only=("Werkstudent",),
                     queries=("Search A",))
        monkeypatch.setattr(scrapers, "_LI_SECONDS", 200)
        _switch(monkeypatch, False)
        p.email(NOW)
        assert all(set(mark) <= {"covered", "asked"} for mark in _saved(tmp_path).values())

    def test_with_the_switch_off_the_log_has_mains_lines(self, lane, monkeypatch, tmp_path, capsys):
        timed = Timed()
        timed.add("Werkstudent", NRW, 30, NOW - timedelta(hours=20), NOW)
        p = Pipeline(lane, monkeypatch, tmp_path, timed, real_texts=False, pools=(), nrw_only=("Werkstudent",))
        _switch(monkeypatch, False)
        p.l.run()
        out = capsys.readouterr().out
        assert "by part" not in out and "job pages" not in out


# -- which keyword searches bring ads nobody else brought --------------------------------------
class TestTheRecordOfWhatEachSearchBrings:
    def test_each_keyword_search_keeps_its_last_turns_and_the_report_sums_them(self, lane, monkeypatch,
                                                                              tmp_path):
        timed = Timed()
        start = NOW - timedelta(days=1)
        shared = timed.add("Search A", "Germany", 24 * 6, start, start + timedelta(days=6), seed=1)
        timed.posts[("Search B", "Germany")] = list(shared)
        own = timed.add("Search B", "Germany", 24 * 6, start, start + timedelta(days=6), seed=3)
        p = Pipeline(lane, monkeypatch, tmp_path, timed, real_texts=False, pools=(), queries=("Search A", "Search B"))
        for n in range(12):
            p.email(NOW + timedelta(hours=8 * n))
        marks = _saved(tmp_path)
        assert len(marks["linkedin|q|search a"]["turns"]) == len(marks["linkedin|q|search b"]["turns"]) == 10
        record = scrapers.LINKEDIN_REPORT["only_here"]
        assert record["q|search a"][0] == record["q|search b"][0] == 10
        assert record["q|search a"][2] == 0                     # Search B found every one of them too
        assert 0 < record["q|search b"][2] <= len(own)
        assert record["q|search b"][1] == sum(t[1] for t in marks["linkedin|q|search b"]["turns"])

    def test_the_run_statistics_carry_the_new_keys(self, lane, monkeypatch):
        lane(fake=FakeLinkedIn(default=3), pools=(), queries=("Search A",)).run()
        assert {"texts", "owed", "only_here", "unread_h", "parts"} <= set(main._linkedin_lane_stats())


OLD_KEYS = {"searches", "done", "cut_short", "halt", "per_search", "reasons", "requests", "refusals", "waited_s",
            "cards", "kept", "known", "pool_cards_left_out", "described", "unreadable_pages", "cards_unread",
            "seconds", "recorded", "pace_top", "pace_end", "eased", "waiting", "inbox_unreadable", "texts_left",
            "pools"}


class TestTheReport:
    @pytest.mark.parametrize("on", [True, False])
    def test_every_key_of_mains_report_stays(self, lane, monkeypatch, tmp_path, on):
        timed = Timed()
        for words in LISTS:
            timed.add(words, NRW, 120, NOW - timedelta(hours=20), NOW)
        timed.add("Search A", "Germany", 60, NOW - timedelta(hours=20), NOW)
        timed.refuse_search = lambda n: n % 8 in (2, 5, 7)
        p = Pipeline(lane, monkeypatch, tmp_path, timed, pools=(), nrw_only=LISTS, queries=("Search A",))
        _live(monkeypatch)
        _switch(monkeypatch, on)
        p.l.run()
        r = scrapers.LINKEDIN_REPORT
        assert OLD_KEYS <= set(r)
        assert r["requests"] == sum(1 for e in timed.log if e[1] == "search")     # search requests
        assert r["refusals"] == sum(1 for e in timed.log if e[1] == "search" and e[3] == 429)
        assert r["searches"] == 3 and r["done"] + r["cut_short"] == 3
        assert set(r["pools"]) == {"nrw|werkstudent", "nrw|praktikum"}
        assert sum(v[0] for v in r["per_search"].values()) == r["requests"] - r["refusals"]
