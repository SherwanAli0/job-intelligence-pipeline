"""Sources that kept asking after a "no" (11 December 2026).

1. The older Workday source asked wd3, wd5 and wd1 for each of its six keywords and went on
   after any answer, without a log line and without a wait: up to 18 requests in seconds
   from an employer that refused. Now it asks the data centres only until one answers and
   then only that one; a refusal (429, 403, 503, 451) leaves the employer alone for the
   run and reaches the later text fetch; when no data centre answers the employer ends;
   an employer that asked the Workday reader for a longer wait is not asked. The answers
   are counted per host and status and logged. JOBHUNTER_WORKDAY_LEGACY_REFUSALS=off asks
   as before.
   Since later that day a 500, 502 or 504 before any data centre has answered moves on to
   the next data centre for that keyword (it ended the keyword, and an employer on wd5 or wd1
   got nothing); after an answer it ends only that keyword. For steady answers the source
   never asks more than the code of 10 December and finds the same jobs, unless an employer
   refuses; for answers that change between keywords it can ask more, but never above 18.
2. service.bund.de answered 404 to all 60 requests of the 12 runs: the first 404 now ends
   the source for the run. JOBHUNTER_BUND_STOP_ON_404=off asks all five searches.

No test makes a connection: every answer comes from a script through the guarded calls.
"""
import itertools
import random

import pytest

import scrapers
from test_fixes_1209_workday import _offline  # noqa: F401  (autouse: no connection out, a fresh run)
from test_fixes_1209_workday import _new_run, _posting, _Resp, _Workday
from test_sector_sources import BUND_RSS

WERK = ("beispielwerk", "Karriere", "Beispielwerk")
FABRIK = ("musterfabrik", "Jobs", "Musterfabrik")


def _host(dc, tenant="beispielwerk"):
    return f"{tenant}.{dc}.myworkdayjobs.com"


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    for name in ("JOBHUNTER_WORKDAY_LEGACY_REFUSALS", "JOBHUNTER_BUND_STOP_ON_404"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(scrapers, "WORKDAY_LEGACY_REPORT", {})


def _legacy(monkeypatch, *tenants):
    monkeypatch.setattr(scrapers, "WORKDAY_TENANTS", list(tenants or (WERK,)))
    return scrapers.scrape_workday()


def _asked(wd, host=None):
    return [h for _k, h, _u in wd.asked if host is None or h == host]


# -- 1. the older Workday source ---------------------------------------------------------------------
class TestTheOlderWorkdaySource:
    @pytest.mark.parametrize("status", [429, 403, 503, 451])
    def test_a_refusal_stops_the_employer_after_one_request_and_is_logged(self, monkeypatch, capsys, status):
        wd = _Workday(monkeypatch, postings={_host("wd3"): [_posting("beispielwerk", 1)]},
                      lists={_host("wd3"): [status]})
        assert _legacy(monkeypatch) == []
        assert _asked(wd) == [_host("wd3")]                       # no other keyword, no other data centre
        assert (f"[Workday] Beispielwerk: 0 (answers: {status} x1 on beispielwerk.wd3; left alone for the run)"
                in capsys.readouterr().out)

    def test_the_refusal_reaches_the_text_fetch(self, monkeypatch):
        _Workday(monkeypatch, lists={_host("wd3"): [429]})
        _legacy(monkeypatch)
        assert scrapers._wd_refused_run(_host("wd3"))
        assert scrapers._text_refused(f"https://{_host('wd3')}/Karriere/job/Bonn/Data_R1")

    def test_another_employer_goes_on(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={_host("wd3", "musterfabrik"): [_posting("musterfabrik", 1)]},
                      lists={_host("wd3"): [429]})
        rows = _legacy(monkeypatch, WERK, FABRIK)
        assert len(_asked(wd, _host("wd3"))) == 1 and len(_asked(wd, _host("wd3", "musterfabrik"))) == 6
        assert len(rows) == 6 and {r["company"] for r in rows} == {"Musterfabrik"}

    def test_an_employer_that_asked_the_reader_for_a_longer_wait_is_not_asked(self, monkeypatch, capsys):
        wd = _Workday(monkeypatch, postings={_host("wd3"): [_posting("beispielwerk", 1)]})
        scrapers._wd_long_wait(_host("wd5"), 120.0)               # the Workday reader met it on wd5
        assert _legacy(monkeypatch) == [] and wd.asked == []
        assert ("[Workday] Beispielwerk: 0 (not asked: beispielwerk.wd5 asked the Workday reader for a longer "
                "wait in this run)") in capsys.readouterr().out

    def test_once_one_data_centre_answers_only_that_one_is_asked(self, monkeypatch, capsys):
        wd = _Workday(monkeypatch, postings={_host("wd1"): [_posting("beispielwerk", 1)]},
                      lists={_host("wd3"): [404] * 18, _host("wd5"): [404] * 18})
        rows = _legacy(monkeypatch)
        assert _asked(wd) == [_host("wd3"), _host("wd5")] + [_host("wd1")] * 6     # 8, not 18
        assert len(rows) == 6
        assert ("[Workday] Beispielwerk: 6 jobs (answers: 404 x2 on beispielwerk.wd3 and beispielwerk.wd5, "
                "200 x6)") in capsys.readouterr().out

    def test_an_employer_on_the_first_data_centre_gets_one_request_a_keyword(self, monkeypatch, capsys):
        wd = _Workday(monkeypatch, postings={_host("wd3"): [_posting("beispielwerk", i) for i in (1, 2)]})
        assert len(_legacy(monkeypatch)) == 12
        assert _asked(wd) == [_host("wd3")] * 6
        assert "[Workday] Beispielwerk: 12 jobs (answers: 200 x6)" in capsys.readouterr().out

    def test_no_answering_data_centre_ends_the_employer_after_three_requests(self, monkeypatch, capsys):
        wd = _Workday(monkeypatch, lists={_host("wd3"): [404] * 6, _host("wd5"): [422] * 6, _host("wd1"): [400] * 6})
        assert _legacy(monkeypatch) == []
        assert _asked(wd) == [_host("wd3"), _host("wd5"), _host("wd1")]
        assert ("[Workday] Beispielwerk: 0 (answers: 404 x1 on beispielwerk.wd3, 422 x1 on beispielwerk.wd5, "
                "400 x1 on beispielwerk.wd1; no data centre answers: check tenant/site)") in capsys.readouterr().out

    @pytest.mark.parametrize("status", [500, 502, 504])
    def test_a_server_error_before_any_answer_moves_on_for_that_keyword(self, monkeypatch, capsys, status):
        # Changed later on 11 December: this test held that a server error from wd3 ended the keyword
        # without asking wd5 and wd1, so an employer on wd5 or wd1 whose wd3 answered 500 got nothing.
        # Now wd5 is asked for that keyword; its empty 200 behind the error does not make it the data centre,
        # so the next keyword asks wd3 again: 7 requests, as many as the code of 10 December sends here.
        wd = _Workday(monkeypatch, postings={_host("wd3"): [_posting("beispielwerk", 1)]},
                      lists={_host("wd3"): [status]})
        rows = _legacy(monkeypatch)
        assert _asked(wd) == [_host("wd3"), _host("wd5")] + [_host("wd3")] * 5
        assert len(rows) == 5
        assert (f"[Workday] Beispielwerk: 5 jobs (answers: {status} x1 on beispielwerk.wd3, 200 x6)"
                in capsys.readouterr().out)

    def test_a_server_error_after_the_data_centre_is_known_ends_only_that_keyword(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={_host("wd5"): [_posting("beispielwerk", 1)]},
                      lists={_host("wd3"): [404] * 6, _host("wd5"): [200, 500, 404]})
        rows = _legacy(monkeypatch)
        assert _asked(wd) == [_host("wd3")] + [_host("wd5")] * 6
        assert len(rows) == 4

    # -- a server error before any data centre has answered (later on 11 December) ----------------------------
    @pytest.mark.parametrize("status", [500, 502, 504])
    def test_an_employer_on_wd5_whose_wd3_answers_a_server_error_is_read(self, monkeypatch, capsys, status):
        wd = _Workday(monkeypatch, postings={_host("wd5"): [_posting("beispielwerk", 1)]},
                      lists={_host("wd3"): [status] * 6, _host("wd1"): [404] * 6})
        rows = _legacy(monkeypatch)
        assert _asked(wd) == [_host("wd3")] + [_host("wd5")] * 6      # 7; the code of 10 December asks 12
        assert len(rows) == 6
        assert (f"[Workday] Beispielwerk: 6 jobs (answers: {status} x1 on beispielwerk.wd3, 200 x6)"
                in capsys.readouterr().out)

    def test_a_server_error_on_wd5_moves_on_to_wd1(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={_host("wd1"): [_posting("beispielwerk", 1)]},
                      lists={_host("wd3"): [404] * 6, _host("wd5"): [502] * 6})
        rows = _legacy(monkeypatch)
        assert _asked(wd) == [_host("wd3"), _host("wd5")] + [_host("wd1")] * 6
        assert len(rows) == 6

    def test_a_server_error_that_passes_keeps_the_employer_on_wd3(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={_host("wd3"): [_posting("beispielwerk", 1)]},
                      lists={_host("wd3"): [500], _host("wd5"): [404] * 6, _host("wd1"): [422] * 6})
        rows = _legacy(monkeypatch)
        assert _asked(wd) == [_host("wd3"), _host("wd5"), _host("wd1")] + [_host("wd3")] * 5
        assert len(rows) == 5 and scrapers.WORKDAY_LEGACY_REPORT["Beispielwerk"]["end"] == ""

    def test_server_errors_everywhere_ask_as_often_as_before_and_end_no_employer(self, monkeypatch, capsys):
        wd = _Workday(monkeypatch, lists={_host(dc): [500] * 6 for dc in ("wd3", "wd5", "wd1")})
        assert _legacy(monkeypatch) == []
        assert len(wd.asked) == 18                                   # the code of 10 December asks 18 as well
        assert ("[Workday] Beispielwerk: 0 (answers: 500 x18 on beispielwerk.wd3 and beispielwerk.wd5 and "
                "beispielwerk.wd1)") in capsys.readouterr().out

    def test_a_refusal_behind_a_server_error_still_leaves_the_employer_alone(self, monkeypatch, capsys):
        wd = _Workday(monkeypatch, postings={_host("wd1"): [_posting("beispielwerk", 1)]},
                      lists={_host("wd3"): [500] * 6, _host("wd5"): [429] * 6})
        assert _legacy(monkeypatch) == []
        assert _asked(wd) == [_host("wd3"), _host("wd5")]
        assert scrapers._wd_refused_run(_host("wd5"))
        assert ("[Workday] Beispielwerk: 0 (answers: 500 x1 on beispielwerk.wd3, 429 x1 on beispielwerk.wd5; "
                "left alone for the run)") in capsys.readouterr().out

    @staticmethod
    def _both_ways(monkeypatch, combo):
        """Requests and rows of one employer whose three data centres each give one answer all along
        ("jobs": 200 with postings, "none": 200 without), with the switch on and off."""
        postings, lists = {}, {}
        for dc, answer in zip(("wd3", "wd5", "wd1"), combo):
            if answer == "jobs":
                postings[_host(dc)] = [_posting("beispielwerk", 1)]
            lists[_host(dc)] = [200 if answer in ("jobs", "none") else answer] * 18
        seen = {}
        for switch in ("on", "off"):
            _new_run()
            monkeypatch.setenv("JOBHUNTER_WORKDAY_LEGACY_REFUSALS", switch)
            wd = _Workday(monkeypatch, postings=postings, lists=lists)
            seen[switch] = (len(wd.asked), len(_legacy(monkeypatch)))
        return seen

    def test_for_steady_answers_never_more_requests_and_the_same_jobs_as_before(self, monkeypatch):
        for combo in itertools.product(("jobs", "none", 404, 422, 500, 502, 504), repeat=3):
            seen = self._both_ways(monkeypatch, combo)
            assert seen["on"][0] <= seen["off"][0] and seen["on"][1] == seen["off"][1], (combo, seen)

    def test_for_steady_answers_with_a_refusal_never_more_requests_than_before(self, monkeypatch):
        for combo in itertools.product(("jobs", 404, 500, 429, 403, 451, 503), repeat=3):
            seen = self._both_ways(monkeypatch, combo)
            assert seen["on"][0] <= seen["off"][0], (combo, seen)

    def test_for_answers_that_change_between_keywords_never_more_than_eighteen_requests(self, monkeypatch):
        # 17 December 2026: for such answers it can ask more than the code of 10 December. In the first script
        # wd3 is left out after its 404, so the failed requests behind it no longer end a keyword there.
        monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)
        answers = ("jobs", 200, 404, 422, 500, 502, 504, "down")
        rng = random.Random(1217)
        scripts = [{"wd3": [404] + ["down"] * 5, "wd5": [502] * 6, "wd1": [200] * 6}]
        scripts += [{dc: [rng.choice(answers) for _ in range(6)] for dc in ("wd3", "wd5", "wd1")} for _ in range(300)]
        counts = []
        for script in scripts:
            seen = {}
            for switch in ("on", "off"):
                _new_run()
                monkeypatch.setenv("JOBHUNTER_WORKDAY_LEGACY_REFUSALS", switch)
                asked = []

                def post(url, json=None, **kw):
                    dc = url.split(".")[1]
                    answer = script[dc][scrapers.WORKDAY_KEYWORDS.index(json["searchText"])]
                    asked.append(dc)
                    if answer == "down":
                        raise ConnectionError("down")
                    if answer == "jobs":
                        return _Resp(200, {"jobPostings": [_posting("beispielwerk", len(asked))]})
                    return _Resp(answer, {"jobPostings": []})
                monkeypatch.setattr(scrapers, "_guarded_post", post)
                _legacy(monkeypatch)
                seen[switch] = len(asked)
            counts.append((seen["on"], seen["off"]))
        assert counts[0] == (13, 8)
        assert max(on for on, _off in counts) <= 18 and max(off for _on, off in counts) <= 18

    def test_the_answers_are_counted_per_host_and_status(self, monkeypatch):
        _Workday(monkeypatch, postings={_host("wd5"): [_posting("beispielwerk", 1)]},
                 lists={_host("wd3"): [404] * 6, _host("wd5"): [503]})
        _legacy(monkeypatch)
        assert scrapers.WORKDAY_LEGACY_REPORT == {"Beispielwerk": {
            "answers": {"beispielwerk.wd3": {"404": 1}, "beispielwerk.wd5": {"503": 1}}, "end": "refused", "jobs": 0}}

    def test_a_failed_request_ends_only_that_keyword(self, monkeypatch):
        wd = _Workday(monkeypatch, postings={_host("wd3"): [_posting("beispielwerk", 1)]})
        post, calls = wd.post, []

        def flaky(url, json=None, **kw):
            calls.append(url)
            if len(calls) == 1:
                raise ConnectionError("down")
            return post(url, json=json, **kw)
        monkeypatch.setattr(scrapers, "_guarded_post", flaky)
        assert len(_legacy(monkeypatch)) == 5 and len(calls) == 6
        assert scrapers.WORKDAY_LEGACY_REPORT["Beispielwerk"]["answers"] == {
            "beispielwerk.wd3": {"error": 1, "200": 5}}

    def test_with_the_switch_off_it_asks_as_before(self, monkeypatch, capsys):
        monkeypatch.setenv("JOBHUNTER_WORKDAY_LEGACY_REFUSALS", "off")
        wd = _Workday(monkeypatch, lists={_host("wd3"): [429] * 6, _host("wd5"): [404] * 6, _host("wd1"): [404] * 6})
        assert _legacy(monkeypatch) == []
        assert len(wd.asked) == 18
        assert "[Workday] Beispielwerk: 0 (check tenant/site or Cloudflare-blocked)" in capsys.readouterr().out
        assert scrapers.WORKDAY_LEGACY_REPORT == {}

    def test_with_the_switch_off_an_employer_on_wd1_gets_three_requests_a_keyword(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WORKDAY_LEGACY_REFUSALS", "off")
        wd = _Workday(monkeypatch, postings={_host("wd1"): [_posting("beispielwerk", 1)]},
                      lists={_host("wd3"): [404] * 18, _host("wd5"): [404] * 18})
        assert len(_legacy(monkeypatch)) == 6 and len(wd.asked) == 18

    def test_with_refusals_not_left_alone_a_refusal_counts_as_any_other_answer(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_REFUSALS_LEFT_ALONE", "off")
        wd = _Workday(monkeypatch, postings={_host("wd5"): [_posting("beispielwerk", 1)]},
                      lists={_host("wd3"): [429] * 6})
        assert len(_legacy(monkeypatch)) == 6
        assert _asked(wd) == [_host("wd3")] + [_host("wd5")] * 6
        assert not scrapers._wd_refused_run(_host("wd3"))


# -- 2. service.bund.de ------------------------------------------------------------------------------
class _Bund:
    """service.bund.de answering every search with the same status."""

    def __init__(self, monkeypatch, status, text=""):
        self.asked = []
        self.status, self.text = status, text
        monkeypatch.setattr(scrapers, "_guarded_get", self.get)
        monkeypatch.setattr(scrapers, "_page_text", lambda url: "")
        monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)

    def get(self, url, **kw):
        self.asked.append(url)
        return _Resp(self.status, text=self.text)


class TestServiceBundDe:
    def test_a_404_on_the_first_search_sends_no_second_one(self, monkeypatch, capsys):
        bund = _Bund(monkeypatch, 404)
        assert scrapers.scrape_bund_rss() == []
        assert len(bund.asked) == 1 and "templateQueryString=Werkstudent" in bund.asked[0]
        out = capsys.readouterr().out
        assert ("[service.bund.de] search address answers 404; no federal postings since 13 Nov; repair by hand"
                in out)
        assert "[service.bund.de] 0 federal postings within 30 km of Bonn" in out

    def test_a_200_goes_on_as_before(self, monkeypatch):
        bund = _Bund(monkeypatch, 200, BUND_RSS)
        assert len(scrapers.scrape_bund_rss()) == 2
        assert len(bund.asked) == len(scrapers._BUND_QUERIES) == 5

    def test_another_error_does_not_end_it(self, monkeypatch):
        bund = _Bund(monkeypatch, 500)
        assert scrapers.scrape_bund_rss() == [] and len(bund.asked) == 5

    def test_with_the_switch_off_all_five_are_asked(self, monkeypatch, capsys):
        monkeypatch.setenv("JOBHUNTER_BUND_STOP_ON_404", "off")
        bund = _Bund(monkeypatch, 404)
        assert scrapers.scrape_bund_rss() == [] and len(bund.asked) == 5
        assert "repair by hand" not in capsys.readouterr().out
