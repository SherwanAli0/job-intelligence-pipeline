"""Scoring fixes of 2026-12-01.

1. Jobs that an answer of the model left out were saved as judged with score 0
   and an empty reason, and marked seen: scrapers.job() presets "score": 0 and
   "reason": "", so the failure marker was never written and node_persist never
   retried them (27 Nov: 10 jobs, 1 Dec: 6, 20 Nov: 7).
2. Answers were cut off at max_tokens=1500, six times in four runs.
3. The model saw the first 1,500 characters of an ad. Lines that settle the
   German question stood at characters 2,064 and 2,470 of two emailed ads.
4. Emailed scores stood above the cap that the model named in its own reason.
5. "Unpaid Internship- AI-Stable diffusion & Generative AI Image generation"
   was emailed with 62: the unpaid rule never read the title.
6. The new counters go into the run statistics line under one new key.

All offline: fake clients only, no request to the model or to a job site.
"""
import importlib
import json
import re
from types import SimpleNamespace as NS

import pytest

import main
import scorer
import scrapers
from answer_keys import keyed_response


# -- fakes -------------------------------------------------------------------------
def _ad(i, title=None, desc=None, company="Acme GmbH", location="Bonn"):
    """A job exactly as the scrapers deliver it: score 0 and an empty reason preset."""
    return scrapers.job(title or f"Werkstudent Data Science {i}", company, location,
                        f"https://example.org/job/{i}", "Greenhouse",
                        desc or "Python, SQL and pandas. Enrolled student, 15-20 hours a week, "
                                "English-speaking team.")


def _titles_in(prompt: str) -> list[str]:
    return re.findall(r"^\[\d+\] Title: (.*)$", prompt, re.M)


def _entries(titles, skip=(), score=70, reason="Tier 1 match", **extra):
    """One verdict per job, at the job's own index, except for titles in `skip`."""
    return [dict({"index": i, "score": score, "reason": reason}, **extra)
            for i, t in enumerate(titles) if t not in skip]


def _answer(entries, stop="end_turn"):
    return NS(content=[NS(type="text", text=json.dumps({"scores": entries}))],
              stop_reason=stop, usage=None)


def _cut_answer(entries):
    """An answer stopped by max_tokens: the JSON ends in the middle of a string."""
    text = json.dumps({"scores": entries})
    return NS(content=[NS(type="text", text=text[:len(text) // 2])], stop_reason="max_tokens",
              usage=None)


class Model:
    """messages.create: `reply(titles, n)` gives the response to call n (from 1),
    or an exception to raise. Each verdict carries the key of the job at its index
    (2026-12-09, answer_keys)."""

    def __init__(self, reply):
        self.calls = []
        outer = self

        class _Messages:
            @staticmethod
            def create(**kw):
                outer.calls.append(kw)
                result = reply(_titles_in(kw["messages"][0]["content"]), len(outer.calls))
                if isinstance(result, BaseException):
                    raise result
                return keyed_response(result, kw)

        self.messages = _Messages()

    def titles(self, n):
        return _titles_in(self.calls[n - 1]["messages"][0]["content"])

    def sizes(self):
        return [len(_titles_in(c["messages"][0]["content"])) for c in self.calls]


class BatchModel(Model):
    """Model plus messages.batches. `batch_reply(gi, titles)` gives each entry's
    message, "errored", or None for an entry the batch never returns."""

    def __init__(self, batch_reply, reply):
        super().__init__(reply)
        outer = self
        self.requests = []

        class _Batches:
            def create(self, requests):
                outer.requests = requests
                return NS(id="batch_1", processing_status="in_progress")

            def retrieve(self, batch_id):
                return NS(id=batch_id, processing_status="ended")

            def results(self, batch_id):
                for r in outer.requests:
                    res = batch_reply(int(r["custom_id"][1:]),
                                      _titles_in(r["params"]["messages"][0]["content"]))
                    if res is None:
                        continue
                    if res == "errored":
                        yield NS(custom_id=r["custom_id"], result=NS(type="errored"))
                    else:
                        yield NS(custom_id=r["custom_id"],
                                 result=NS(type="succeeded", message=keyed_response(res, r["params"])))

            def cancel(self, batch_id):
                pass

        self.messages.batches = _Batches()


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(scorer.time, "sleep", lambda *_: None)
    monkeypatch.setattr(scorer, "_BATCH_POLL_SECONDS", 0)
    for key in list(getattr(scorer, "SCORE_CHECKS", {})):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)
    for name in ("JOBHUNTER_SCORE_REASK", "JOBHUNTER_SCORE_CAP", "JOBHUNTER_UNPAID_RULE",
                 "JOBHUNTER_SNIPPET_CHARS", "JOBHUNTER_SCORE_MAX_TOKENS", "DISABLE_BATCH_API"):
        monkeypatch.delenv(name, raising=False)


def _failed(j) -> bool:
    return j["score"] == 0 and j["reason"].startswith(scorer.SCORER_FAILED_PREFIX)


def _persist(monkeypatch, tmp_path, scored, **state_kw):
    """node_persist with every side effect redirected. Returns (seen, stats lines)."""
    monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
    monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
    saved, stats = {}, []
    monkeypatch.setattr(main, "save_seen", lambda s: saved.update(s))
    monkeypatch.setattr(main, "load_digested", lambda: {})
    monkeypatch.setattr(main, "save_digested", lambda d: None)
    monkeypatch.setattr(main, "_record_shown", lambda top, near: None)
    monkeypatch.setattr(main, "_archive_postings", lambda top, near: None)
    monkeypatch.setattr(main, "_archive_scored", lambda scored, skip_ids=(): None)
    monkeypatch.setattr(main, "_write_audit", lambda: None)
    monkeypatch.setattr(main, "_update_source_registry", lambda c: None)
    monkeypatch.setattr(main, "_record_run_stats", stats.append)
    import metrics
    import sweep
    monkeypatch.setattr(metrics, "publish", lambda **kw: None)
    monkeypatch.setattr(sweep, "save", lambda: None)
    state = {"dry_run": False, "seen": {}, "email_ok": True, "all_jobs": scored, "scored": scored}
    state.update(state_kw)
    main.node_persist(state)
    return saved, stats


# -- 1. jobs an answer left out ------------------------------------------------------
class TestJobsAnAnswerLeftOut:
    def test_a_job_never_answered_is_marked_failed_although_the_scraper_preset_a_score(self, monkeypatch):
        jobs = [_ad(i) for i in range(10)]
        lost = {j["title"] for j in jobs[4:]}
        monkeypatch.setattr(scorer, "client", Model(lambda t, n: _answer(_entries(t, skip=lost))))
        scorer._score_batch(jobs)
        assert all(j["score"] == 70 and j["reason"] == "Tier 1 match" for j in jobs[:4])
        assert all(_failed(j) for j in jobs[4:])

    def test_the_jobs_an_answer_left_out_are_asked_again_in_the_same_run(self, monkeypatch):
        # The real loss: the answer stopped after part of the group.
        jobs = [_ad(i) for i in range(10)]
        model = Model(lambda t, n: _answer(_entries(t[:4])) if n == 1
                      else _answer(_entries(t, score=66, reason="asked again")))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert model.sizes() == [10, 6]
        assert model.titles(2) == [j["title"] for j in jobs[4:]]
        assert [j["score"] for j in jobs] == [70] * 4 + [66] * 6
        assert scorer.SCORE_CHECKS["left_out"] == 6

    def test_a_real_score_of_zero_with_a_reason_is_a_verdict(self, monkeypatch):
        jobs = [_ad(0), _ad(1)]
        model = Model(lambda t, n: _answer([
            {"index": 0, "score": 0, "reason": "Off-target: sales role, no data work"},
            {"index": 1, "score": 55, "reason": "Tier 3"}]))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert (jobs[0]["score"], jobs[0]["reason"]) == (0, "Off-target: sales role, no data work")
        assert len(model.calls) == 1

    def test_an_answer_with_an_empty_reason_still_counts_as_an_answer(self, monkeypatch):
        jobs = [_ad(0)]
        model = Model(lambda t, n: _answer([{"index": 0, "score": 48, "reason": " "}]))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert jobs[0]["score"] == 48 and jobs[0]["reason"].strip()
        assert not jobs[0]["reason"].startswith(scorer.SCORER_FAILED_PREFIX)
        assert len(model.calls) == 1

    def test_an_unreadable_entry_counts_as_left_out_and_the_rest_are_kept(self, monkeypatch):
        jobs = [_ad(0), _ad(1)]
        model = Model(lambda t, n: _answer([{"index": 0, "score": 61, "reason": "ok"},
                                            {"index": "1", "score": 50, "reason": "bad index"}])
                      if n == 1 else _answer(_entries(t, score=52, reason="again")))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert [j["score"] for j in jobs] == [61, 52]

    def test_a_prescreened_job_is_never_sent_and_keeps_its_reason(self, monkeypatch):
        german = _ad(0, title="Werkstudent Data Science Team",
                     desc="Verhandlungssicheres Deutsch is required. Python and SQL.")
        others = [_ad(i) for i in range(1, 4)]
        model = Model(lambda t, n: _answer(_entries(t)))
        monkeypatch.setattr(scorer, "client", model)
        scorer.score_jobs([german] + others)
        assert german["reason"].startswith("[Pre-screened]") and german["score"] == 0
        assert german["disqualified_category"] == "german_required"
        assert all(german["title"] not in model.titles(n) for n in range(1, len(model.calls) + 1))
        assert all(j["score"] == 70 for j in others)

    def test_score_jobs_counts_the_jobs_left_without_a_score(self, monkeypatch):
        jobs = [_ad(i) for i in range(3)]
        never = jobs[2]["title"]
        monkeypatch.setattr(scorer, "client", Model(lambda t, n: _answer(_entries(t, skip={never}))))
        scorer.score_jobs(jobs)
        assert _failed(jobs[2])
        assert scorer.SCORE_CHECKS["unscored"] == 1

    def test_switching_the_second_question_off_still_marks_the_job(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SCORE_REASK", "off")
        jobs = [_ad(i) for i in range(3)]
        model = Model(lambda t, n: _answer(_entries(t[:1])))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert len(model.calls) == 1
        assert jobs[0]["score"] == 70 and _failed(jobs[1]) and _failed(jobs[2])


class TestBatchRouteAndRedoPath:
    def test_jobs_a_batch_answer_left_out_are_asked_again(self, monkeypatch):
        g0 = [_ad(i) for i in range(10)]
        model = BatchModel(lambda gi, t: _answer(_entries(t[:7])),
                           lambda t, n: _answer(_entries(t, score=61, reason="asked again")))
        monkeypatch.setattr(scorer, "client", model)
        assert scorer._score_groups_via_batch_api([(g0, scorer.HAIKU_MODEL, "profile")]) is True
        assert [j["score"] for j in g0] == [70] * 7 + [61] * 3
        assert model.titles(1) == [j["title"] for j in g0[7:]]

    def test_jobs_never_answered_on_the_batch_route_are_marked_failed(self, monkeypatch):
        g0 = [_ad(i) for i in range(10)]
        model = BatchModel(lambda gi, t: _answer(_entries(t[:7])), lambda t, n: _answer([]))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_groups_via_batch_api([(g0, scorer.HAIKU_MODEL, "profile")])
        assert all(j["score"] == 70 for j in g0[:7])
        assert all(_failed(j) for j in g0[7:])

    def test_the_redo_path_asks_again_for_jobs_its_answer_left_out(self, monkeypatch):
        # The batch entry errored, so the group is scored directly; that answer
        # leaves out two jobs, which are asked for again.
        g0 = [_ad(i) for i in range(5)]
        model = BatchModel(lambda gi, t: "errored",
                           lambda t, n: _answer(_entries(t[:3])) if n == 1
                           else _answer(_entries(t, score=58, reason="asked again")))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_groups_via_batch_api([(g0, scorer.HAIKU_MODEL, "profile")])
        assert [j["score"] for j in g0] == [70] * 3 + [58] * 2

    def test_the_redo_path_marks_jobs_it_never_got_an_answer_for(self, monkeypatch):
        g0, g1 = [_ad(i) for i in range(3)], [_ad(i) for i in range(3, 6)]
        model = BatchModel(lambda gi, t: _answer(_entries(t)) if gi == 0 else None,
                           lambda t, n: RuntimeError("overloaded"))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_groups_via_batch_api([(g0, scorer.HAIKU_MODEL, "p"), (g1, scorer.HAIKU_MODEL, "p")])
        assert all(j["score"] == 70 for j in g0)
        assert all(_failed(j) for j in g1)


class TestEmptyBrokenAndMissingAnswers:
    @pytest.mark.parametrize("empty", [
        NS(content=[NS(type="text", text="")], stop_reason="end_turn", usage=None),
        NS(content=[], stop_reason="end_turn", usage=None),
        NS(content=[NS(type="text", text='{"scores": []}')], stop_reason="end_turn", usage=None),
    ])
    def test_an_empty_answer_is_asked_again_and_then_marked(self, monkeypatch, empty):
        jobs = [_ad(0)]
        model = Model(lambda t, n: empty)
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert len(model.calls) == 2 and _failed(jobs[0])

    def test_one_job_that_breaks_every_answer_costs_at_most_one_neighbour(self, monkeypatch):
        jobs = [_ad(i) for i in range(10)]
        bad = jobs[0]["title"]
        model = Model(lambda t, n: NS(content=[], stop_reason="refusal", usage=None) if bad in t
                      else _answer(_entries(t)))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert _failed(jobs[0])
        assert sum(1 for j in jobs[1:] if j["score"] == 70) >= 8

    def test_a_job_that_cannot_be_put_into_a_request_costs_only_itself(self, monkeypatch):
        jobs = [_ad(i) for i in range(4)]
        del jobs[1]["description"]
        model = Model(lambda t, n: _answer(_entries(t)))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert _failed(jobs[1])
        assert all(jobs[i]["score"] == 70 for i in (0, 2, 3))

    def test_a_cut_off_answer_on_the_redo_path_is_halved(self, monkeypatch):
        g0 = [_ad(i) for i in range(10)]
        model = BatchModel(lambda gi, t: "errored",
                           lambda t, n: _cut_answer(_entries(t)) if len(t) > 5 else _answer(_entries(t)))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_groups_via_batch_api([(g0, scorer.HAIKU_MODEL, "p")])
        assert model.sizes() == [10, 10, 5, 5]
        assert all(j["score"] == 70 for j in g0)

    def test_an_outage_of_the_batch_service_falls_back_and_marks_what_it_cannot_score(
            self, monkeypatch, tmp_path):
        jobs = [_ad(i) for i in range(scorer._BATCH_API_MIN_JOBS)]

        class _Down:
            def create(self, requests):
                raise RuntimeError("service unavailable")
        model = Model(lambda t, n: RuntimeError("overloaded"))
        model.messages.batches = _Down()
        monkeypatch.setattr(scorer, "client", model)
        scored = scorer.score_jobs(jobs)
        assert all(_failed(j) for j in scored)
        assert scorer.SCORE_CHECKS["unscored"] == len(jobs)
        seen, _ = _persist(monkeypatch, tmp_path, scored)
        assert not any(j["id"] in seen for j in jobs)


class TestTheRunKeepsLeftOutJobs:
    def test_a_left_out_job_stays_unseen_through_node_persist(self, monkeypatch, tmp_path):
        jobs = [_ad(i) for i in range(4)]
        never = jobs[3]["title"]
        monkeypatch.setattr(scorer, "client", Model(lambda t, n: _answer(_entries(t, skip={never}))))
        scored = scorer.score_jobs(jobs)
        seen, _ = _persist(monkeypatch, tmp_path, scored)
        assert jobs[3]["id"] not in seen
        assert all(j["id"] in seen for j in jobs[:3])

    def test_a_model_outage_leaves_every_job_unseen(self, monkeypatch, tmp_path):
        jobs = [_ad(i) for i in range(3)]
        monkeypatch.setattr(scorer, "client", Model(lambda t, n: RuntimeError("overloaded")))
        scored = scorer.score_jobs(jobs)
        seen, _ = _persist(monkeypatch, tmp_path, scored)
        assert not any(j["id"] in seen for j in jobs)


class TestTheDigestSaysSo:
    def _score(self, monkeypatch, tmp_path, jobs, tries=None):
        monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
        if tries is not None:
            (tmp_path / "score_retry.json").write_text(json.dumps(tries), encoding="utf-8")
        monkeypatch.setattr(main, "score_jobs", lambda js: js)
        monkeypatch.setattr(main, "_RUN_AUDIT", [])
        return main.node_score({"new_jobs": jobs, "health_warnings": ["An earlier warning."]})

    @staticmethod
    def _unscored(i):
        return dict(_ad(i), reason=f"{scorer.SCORER_FAILED_PREFIX} no score returned",
                    disqualified_category="")

    def test_unscored_jobs_are_reported_first_and_earlier_warnings_kept(self, monkeypatch, tmp_path):
        ok = dict(_ad(9), score=70, reason="Tier 1", disqualified_category="")
        out = self._score(monkeypatch, tmp_path, [self._unscored(1), self._unscored(2), ok])
        warnings = out["health_warnings"]
        assert warnings[-1] == "An earlier warning."
        assert warnings[0].startswith("2 jobs got no score from the model")
        assert "next run" in warnings[0]

    def test_a_job_on_its_last_attempt_is_named_with_its_link(self, monkeypatch, tmp_path):
        last, again = self._unscored(1), self._unscored(2)
        out = self._score(monkeypatch, tmp_path, [last, again],
                          tries={last["id"]: main._SCORE_RETRY_MAX - 1})
        text = " ".join(out["health_warnings"])
        assert last["url"] in text and last["title"] in text
        assert again["url"] not in text
        assert "1 job got no score from the model in this run" in text

    def test_no_warning_when_every_job_was_scored(self, monkeypatch, tmp_path):
        ok = dict(_ad(9), score=70, reason="Tier 1", disqualified_category="")
        out = self._score(monkeypatch, tmp_path, [ok])
        assert "health_warnings" not in out

    def test_the_digest_goes_out_without_matches_when_jobs_got_no_score(self, monkeypatch):
        # With the model down no job reaches the digest, and a digest without
        # matches used to stay unsent, so the warning reached nobody.
        sent = []
        monkeypatch.setattr(main, "send_email", lambda jobs, warnings=None, notes=None, by_hand=None:
                            sent.append((jobs, warnings)) or True)
        monkeypatch.setattr(main, "add_to_notion", lambda top: None)
        out = main.node_notify({"top": [], "near": [], "scored": [self._unscored(1)],
                                "health_warnings": ["1 job got no score from the model in this run."]})
        assert out == {"email_ok": True}
        assert sent == [([], ["1 job got no score from the model in this run."])]

    def test_a_quiet_run_with_every_job_scored_still_sends_nothing(self, monkeypatch):
        sent = []
        monkeypatch.setattr(main, "send_email", lambda *a, **kw: sent.append(a) or True)
        ok = dict(_ad(9), score=20, reason="Off-target", disqualified_category="")
        assert main.node_notify({"top": [], "near": [], "scored": [ok]}) == {"email_ok": True}
        assert sent == []

    def test_an_unreadable_retry_file_still_gives_the_warning(self, monkeypatch, tmp_path):
        monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
        (tmp_path / "score_retry.json").write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(main, "score_jobs", lambda js: js)
        monkeypatch.setattr(main, "_RUN_AUDIT", [])
        out = main.node_score({"new_jobs": [self._unscored(1)]})
        assert out["health_warnings"][0].startswith("1 job got no score from the model")


# -- 2. answers cut off ----------------------------------------------------------------
class TestCutOffAnswers:
    def test_both_routes_ask_for_room_for_ten_full_answers(self, monkeypatch):
        assert scorer.SCORE_MAX_TOKENS >= 4000
        model = Model(lambda t, n: _answer(_entries(t)))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch([_ad(0)])
        assert model.calls[0]["max_tokens"] == scorer.SCORE_MAX_TOKENS
        batch_model = BatchModel(lambda gi, t: _answer(_entries(t)), lambda t, n: _answer(_entries(t)))
        monkeypatch.setattr(scorer, "client", batch_model)
        scorer._score_groups_via_batch_api([([_ad(1)], scorer.HAIKU_MODEL, "p")])
        assert batch_model.requests[0]["params"]["max_tokens"] == scorer.SCORE_MAX_TOKENS

    def test_a_cut_off_answer_is_noticed_counted_and_asked_again(self, monkeypatch):
        jobs = [_ad(i) for i in range(10)]
        model = Model(lambda t, n: _cut_answer(_entries(t)) if n == 1 else _answer(_entries(t)))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert scorer.SCORE_CHECKS["cut_off"] == 1
        assert model.sizes() == [10, 10]
        assert all(j["score"] == 70 for j in jobs)

    def test_two_cut_off_answers_split_the_group_into_halves(self, monkeypatch):
        # One long answer must not cost ten jobs.
        jobs = [_ad(i) for i in range(10)]
        model = Model(lambda t, n: _cut_answer(_entries(t)) if len(t) > 5 else _answer(_entries(t)))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert model.sizes() == [10, 10, 5, 5]
        assert all(j["score"] == 70 for j in jobs)
        assert scorer.SCORE_CHECKS["cut_off"] == 2

    def test_splitting_stops_at_a_bounded_depth(self, monkeypatch):
        jobs = [_ad(i) for i in range(10)]
        model = Model(lambda t, n: _cut_answer(_entries(t)))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert len(model.calls) <= 30
        assert min(model.sizes()) >= 1
        assert all(_failed(j) for j in jobs)

    def test_a_model_outage_is_not_split(self, monkeypatch):
        # Smaller parts help a long or broken answer, not a service that is down.
        jobs = [_ad(i) for i in range(10)]
        model = Model(lambda t, n: RuntimeError("overloaded"))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs)
        assert len(model.calls) == 2
        assert all(_failed(j) for j in jobs)

    def test_extra_requests_in_one_run_are_limited(self, monkeypatch):
        # If every answer breaks (an answer format that changed, say), the extra
        # requests stop at the run's limit instead of multiplying the bill.
        groups = [[_ad(10 * g + i) for i in range(10)] for g in range(6)]
        model = Model(lambda t, n: _cut_answer(_entries(t)))
        monkeypatch.setattr(scorer, "client", model)
        for grp in groups:
            scorer._score_batch(grp)
        assert scorer.SCORE_CHECKS["asked_again"] <= scorer._EXTRA_ASKS_MAX
        assert len(model.calls) <= 2 * len(groups) + scorer._EXTRA_ASKS_MAX
        assert all(_failed(j) for grp in groups for j in grp)

    def test_a_cut_off_batch_answer_is_counted_and_scored_directly(self, monkeypatch):
        g0 = [_ad(i) for i in range(10)]
        model = BatchModel(lambda gi, t: _cut_answer(_entries(t)),
                           lambda t, n: _answer(_entries(t, score=64, reason="direct")))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_groups_via_batch_api([(g0, scorer.HAIKU_MODEL, "p")])
        assert scorer.SCORE_CHECKS["cut_off"] == 1
        assert all(j["score"] == 64 for j in g0)


# -- 3. the model sees the kept text --------------------------------------------------
class TestTheModelSeesTheKeptText:
    def test_a_line_after_character_1500_reaches_the_model(self):
        # In the redcare ad this sentence stood at character 2,064.
        tail = "German language skills are a plus but not required."
        j = _ad(0, desc=("Python and SQL. " * 200)[:2064] + tail)
        assert tail in scorer._build_prompt([j])

    def test_the_whole_5000_characters_the_pipeline_keeps_are_shown(self):
        j = _ad(0, desc="x" * 4990 + "THE-END...")
        assert len(j["description"]) == 5000
        assert "THE-END..." in scorer._build_prompt([j])
        assert scorer.SNIPPET_CHARS >= 5000

    def test_the_archive_records_what_the_model_was_shown(self, monkeypatch):
        files = {}
        monkeypatch.setattr(main.storage, "read_text", lambda name: files.get(name))
        monkeypatch.setattr(main.storage, "write_text", lambda name, text: files.__setitem__(name, text))
        main._archive_scored([dict(_ad(0), score=50, reason="r", disqualified_category="")])
        (text,) = files.values()
        assert json.loads(text)["shown_chars"] == scorer.SNIPPET_CHARS >= 5000

    def test_switches_restore_the_old_view_and_the_old_room(self, monkeypatch):
        try:
            monkeypatch.setenv("JOBHUNTER_SNIPPET_CHARS", "1500")
            monkeypatch.setenv("JOBHUNTER_SCORE_MAX_TOKENS", "1500")
            importlib.reload(scorer)
            assert scorer.SNIPPET_CHARS == 1500 and scorer.SCORE_MAX_TOKENS == 1500
            monkeypatch.setenv("JOBHUNTER_SNIPPET_CHARS", "not a number")
            importlib.reload(scorer)
            assert scorer.SNIPPET_CHARS == 5000         # a typo does not stop the run
        finally:
            monkeypatch.delenv("JOBHUNTER_SNIPPET_CHARS", raising=False)
            monkeypatch.delenv("JOBHUNTER_SCORE_MAX_TOKENS", raising=False)
            importlib.reload(scorer)


# -- 4. the model's own cap -------------------------------------------------------------
class TestTheModelsOwnCap:
    def _one(self, monkeypatch, **entry):
        jobs = [_ad(0)]
        monkeypatch.setattr(scorer, "client", Model(lambda t, n: _answer([dict({"index": 0}, **entry)])))
        scorer._score_batch(jobs)
        return jobs[0]

    def test_the_schema_offers_an_optional_integer_cap(self):
        item = scorer._SCORE_SCHEMA["properties"]["scores"]["items"]
        assert item["properties"]["cap"] == {"type": "integer"}
        assert "cap" not in item["required"]
        assert item["additionalProperties"] is False
        assert scorer._OUTPUT_CONFIG["format"]["schema"] is scorer._SCORE_SCHEMA

    def test_the_output_format_asks_for_the_cap(self):
        part = scorer._system_prompt("profile").split("OUTPUT FORMAT")[1]
        assert '"cap"' in part and "LOWEST" in part
        assert "Leave \"cap\" out when no cap applied" in part
        assert "If your reason names a cap, \"cap\" MUST be set" in part

    def test_the_named_caps_are_the_caps_of_the_prompt(self):
        named = {int(n) for n in re.findall(r"CAP AT (\d+)", scorer._system_prompt("p"))}
        assert set(scorer._HARD_CAPS) == named == {15, 20, 25, 35, 50}

    @pytest.mark.parametrize("score,cap,reason", [
        (45, 20, "Capped at 20: requires business-fluent C1 German"),
        (55, 35, "Tier 1 internship but capped at 35: research-track framing"),
        (62, 20, "Tier 1 internship, real estate domain, domain cap 20 applies"),
        (72, 50, "Tier 2 junior software engineer, capped at 50: no data component"),
    ])
    def test_a_score_above_the_cap_the_model_named_is_lowered_to_it(self, monkeypatch, score, cap, reason):
        j = self._one(monkeypatch, score=score, reason=reason, cap=cap)
        assert (j["score"], j["cap"], j["_score_before_cap"]) == (cap, cap, score)
        assert scorer.SCORE_CHECKS["capped"] == 1

    def test_a_score_under_its_cap_is_left_alone(self, monkeypatch):
        j = self._one(monkeypatch, score=30, reason="Capped at 50: two years asked", cap=50)
        assert (j["score"], j["cap"]) == (30, 50) and "_score_before_cap" not in j
        assert scorer.SCORE_CHECKS["capped"] == 0

    def test_a_cap_named_only_in_words_is_counted_and_the_score_kept(self, monkeypatch):
        j = self._one(monkeypatch, score=45, reason="Capped at 20: requires C1 German")
        assert j["score"] == 45 and "cap" not in j
        assert scorer.SCORE_CHECKS["cap_mismatch"] == 1

    def test_a_conditional_cap_in_words_never_drops_a_good_job(self, monkeypatch):
        j = self._one(monkeypatch, score=84,
                      reason="Would be capped at 20 if C1 German were required; German is a plus only")
        assert j["score"] == 84

    def test_a_cap_outside_the_prompts_caps_is_not_applied(self, monkeypatch):
        j = self._one(monkeypatch, score=40, reason="Tier 3", cap=10)
        assert j["score"] == 40 and "cap" not in j
        assert scorer.SCORE_CHECKS["cap_ignored"] == 1

    def test_the_switch_turns_the_lowering_off_and_keeps_the_cap(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP", "off")
        j = self._one(monkeypatch, score=45, reason="Capped at 20: C1 German", cap=20)
        assert (j["score"], j["cap"]) == (45, 20)

    def test_the_archive_keeps_the_cap_and_the_models_own_number(self, monkeypatch):
        j = self._one(monkeypatch, score=45, reason="Capped at 20: C1 German", cap=20)
        monkeypatch.setattr(main, "score_jobs", lambda js: js)
        monkeypatch.setattr(main, "_RUN_AUDIT", [])
        main.node_score({"new_jobs": [j]})
        assert (j["_model_score"], j["score"]) == (45, 20)
        files = {}
        monkeypatch.setattr(main.storage, "read_text", lambda name: files.get(name))
        monkeypatch.setattr(main.storage, "write_text", lambda name, text: files.__setitem__(name, text))
        no_cap = dict(_ad(1), score=60, reason="Tier 1", disqualified_category="", _model_score=60)
        main._archive_scored([j, no_cap])
        (text,) = files.values()
        rows = [json.loads(line) for line in text.splitlines()]
        assert (rows[0]["score"], rows[0]["model_score"], rows[0]["cap"]) == (20, 45, 20)
        assert rows[1]["cap"] is None


# -- 5. an unpaid ad -------------------------------------------------------------------------
EMAILED_TITLE = "Unpaid Internship- AI-Stable diffusion & Generative AI Image generation"


class TestUnpaid:
    @staticmethod
    def _dq(title="Praktikum Data Science", desc="Python and SQL. Enrolled student."):
        return scorer._hard_disqualify({
            "id": "x", "title": title, "company": "IndieKidz GmbH", "location": "Berlin",
            "url": "https://example.org/x", "source": "Arbeitnow", "posted_at": "", "description": desc})

    def test_the_emailed_unpaid_internship_is_dropped(self):
        dq, _, cat = self._dq(EMAILED_TITLE,
                              "We are looking for a student intern (Unpaid mandatory Internship) who wants "
                              "hands-on work in image generation, LoRA training and agentic workflows. Python.")
        assert dq and cat == "unpaid"

    def test_its_title_alone_is_enough(self):
        dq, _, cat = self._dq(EMAILED_TITLE, "Hands-on work in image generation with Python.")
        assert dq and cat == "unpaid"

    @pytest.mark.parametrize("desc", [
        "We are looking for a student intern (Unpaid mandatory Internship).",
        "This is an unpaid 6-month internship in our data team.",
        "Location: Fully remote. Type: Internship | Unpaid. Duration: 3-6 months.",
        "The internship is unpaid. Interested? Send your CV.",
        "Das Praktikum ist unbezahlt.",
        "Wir bieten ein unbezahltes Praktikum im Bereich Daten.",
        "Praktikum (unbezahlt), 3 Monate, Python.",
        "Wir bieten ein unbezahltes Pflichtpraktikum an.",
        "Pflichtpraktikum (unbezahlt) ab März.",
    ])
    def test_unpaid_wordings_in_the_text(self, desc):
        dq, _, cat = self._dq(desc=desc)
        assert dq and cat == "unpaid"

    @pytest.mark.parametrize("title,desc", [
        ("Praktikum Data Science", "This is a paid internship. Python and SQL."),
        ("Paid Internship Data Science", "Python and SQL."),
        ("Internship Data Science (paid or unpaid)", "Python and SQL."),
        ("Working Student Data Analytics", "30 days of paid vacation and the possibility of unpaid leave."),
        ("Working Student Data Analytics", "Flexible hours and no unpaid overtime."),
        ("Praktikum Data Science", "Internship, unpaid leave possible during exams. Python."),
        ("Werkstudent Data Analytics", "Keine unbezahlten Überstunden, unbezahlter Urlaub nach Absprache."),
        ("Werkstudent Data Analytics", "Bei uns gibt es kein unbezahltes Praktikum: wir zahlen fair."),
    ])
    def test_paid_ads_and_unpaid_leave_are_not_touched(self, title, desc):
        _, _, cat = self._dq(title, desc)
        assert cat != "unpaid"

    def test_the_old_rule_can_be_switched_back(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_UNPAID_RULE", "narrow")
        dq, _, cat = self._dq(EMAILED_TITLE, "Hands-on work in image generation with Python.")
        assert cat != "unpaid"
        dq, _, cat = self._dq(desc="This is an unpaid internship for six months.")
        assert dq and cat == "unpaid"            # the rule as it was still holds


# -- 6. the run statistics line -----------------------------------------------------------
class TestTheStatsLine:
    _EXISTING = {"ts", "sources", "scraped", "deduped", "new", "drops", "dq", "digest", "near",
                 "by_hand", "held_over", "closed", "track_mix", "email_ok", "warnings", "phases",
                 "source_hours", "linkedin_lane", "scrapers", "llm_cost_usd", "batch_means", "tokens"}

    def test_the_counters_go_under_one_new_key_and_the_old_keys_stay(self, monkeypatch, tmp_path):
        for key, value in (("unscored", 2), ("cut_off", 1), ("capped", 3), ("cap_mismatch", 4)):
            monkeypatch.setitem(scorer.SCORE_CHECKS, key, value)
        _, stats = _persist(monkeypatch, tmp_path, [dict(_ad(0), score=50, reason="r")])
        (line,) = stats
        assert self._EXISTING <= set(line)
        assert {k: line["scoring"][k] for k in ("unscored", "cut_off", "capped", "cap_mismatch")} == \
            {"unscored": 2, "cut_off": 1, "capped": 3, "cap_mismatch": 4}
        json.dumps(line)                                   # the line stays plain JSON

    def test_a_scoring_run_fills_the_counters(self, monkeypatch, tmp_path):
        jobs = [_ad(i) for i in range(3)]
        capped, late = jobs[0]["title"], jobs[2]["title"]

        def reply(titles, n):
            if n == 1:
                return _cut_answer(_entries(titles))
            entries = []
            for i, title in enumerate(titles):
                if title == capped:
                    entries.append({"index": i, "score": 45, "reason": "Capped at 20: C1 German", "cap": 20})
                elif not (title == late and n == 2):       # left out of the second answer
                    entries.append({"index": i, "score": 60, "reason": "Tier 1"})
            return _answer(entries)
        monkeypatch.setattr(scorer, "client", Model(reply))
        scored = scorer.score_jobs(jobs)
        _, stats = _persist(monkeypatch, tmp_path, scored)
        counters = stats[0]["scoring"]
        assert (counters["cut_off"], counters["capped"], counters["left_out"], counters["unscored"]) == \
            (1, 1, 1, 0)
        assert [j["score"] for j in jobs] == [20, 60, 60]
