"""Scoring on Claude Haiku 5.5 (4 December 2026).

The owner's first decision of 4 December 2026 was to score the ads with Claude
Haiku 5.5. His later decision that day made Claude Haiku 4.5 the default again
(in the calibration runs Haiku 5.5 scored a wanted junior job too low in some
runs); Claude Haiku 5.5 stays a choice of the switch, and these tests choose it
with the switch, as a schedule would. What they hold:

1. The model is a switch (JOBHUNTER_SCORER_MODEL), Claude Haiku 4.5 by default.
   claude-haiku-4-5-20251001 gives back the request of before, field for field. The
   application kit asks the scoring model (by default Claude Haiku 4.5; the other
   models are tested in test_fixes_1204_combined.py).
2. The request on Claude Haiku 5.5, on the direct route, the batch route and the
   halves and second questions: thinking and effort as their switches say, no
   sampling field, the answer schema as before, room for thinking and the answer.
3. An answer that begins with thinking blocks is read from its text block. A
   thinking block is never the answer.
4. A refusal (stop_reason "refusal") is asked once on the fallback model; when that
   fails too, the jobs get the failure marker and the retry of the next run. The
   scored archive names the model that gave each verdict.
5. The price table: both rate cards of Claude Haiku 5.5, with the cache multipliers.
6. The prompt cache: the cached block and the settings that are part of its key
   stay the same for every group of a run.
7. The calibration workflow passes the scoring model, thinking and effort to the
   scorer as its switches, and a calibration run says what it ran with.

All offline: fake clients only, no request to the model or to a job site.
"""
import importlib
import json
import re
import sys
import types
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import application_kit
import main
import scorer
import scrapers
from answer_keys import keyed_response

H55 = "claude-haiku-5-5"
H45 = "claude-haiku-4-5-20251001"
SAMPLING = ("temperature", "top_p", "top_k")
SWITCHES = ("JOBHUNTER_SCORER_MODEL", "JOBHUNTER_SCORER_THINKING", "JOBHUNTER_SCORER_EFFORT",
            "JOBHUNTER_SCORER_FALLBACK_MODEL", "JOBHUNTER_SCORE_MAX_TOKENS")
SCHEMA_FORMAT = {"type": "json_schema", "schema": scorer._SCORE_SCHEMA}


# -- fakes -------------------------------------------------------------------------
def _ad(i, title=None, desc=None):
    """A job exactly as the scrapers deliver it: score 0 and an empty reason preset."""
    return scrapers.job(title or f"Werkstudent Data Science {i}", "Acme GmbH", "Bonn",
                        f"https://example.org/job/{i}", "Greenhouse",
                        desc or "Python, SQL and pandas. Enrolled student, 15-20 hours a week, "
                                "English-speaking team.")


def _t(request) -> list[str]:
    """The titles of the ads in a request (keyword arguments or batch params)."""
    return re.findall(r"^\[\d+\] Title: (.*)$", request["messages"][0]["content"], re.M)


def _verdicts(titles, score=70, reason="Tier 1 match", skip=()):
    return json.dumps({"scores": [{"index": i, "score": score, "reason": reason}
                                  for i, title in enumerate(titles) if title not in skip]})


def _thinking(text=""):
    # Thinking text is left out by default on Claude Haiku 5.5: an empty field and a signature.
    return NS(type="thinking", thinking=text, signature="c2lnbmF0dXJl")


def _text(text):
    return NS(type="text", text=text)


def _message(blocks, stop="end_turn", usage=None):
    return NS(content=list(blocks), stop_reason=stop, usage=usage)


def _refusal(blocks=(), category="general_harms", usage=None):
    return NS(content=list(blocks), stop_reason="refusal", usage=usage,
              stop_details=NS(type="refusal", category=category, explanation=None))


def _answer_all(kw, n, score=70):
    return _message([_thinking(), _text(_verdicts(_t(kw), score=score))])


class Model:
    """messages.create: `reply(kwargs, n)` gives the response to call n (from 1),
    or an exception to raise. Each verdict carries the key of the job at its index
    (2026-12-09, answer_keys)."""

    def __init__(self, reply):
        self.calls = []
        outer = self

        class _Messages:
            @staticmethod
            def create(**kw):
                outer.calls.append(kw)
                result = reply(kw, len(outer.calls))
                if isinstance(result, BaseException):
                    raise result
                return keyed_response(result, kw)

        self.messages = _Messages()

    def models(self):
        return [c["model"] for c in self.calls]


class BatchModel(Model):
    """Model plus messages.batches. `batch_reply(params, gi)` gives each entry's
    message, or "errored"."""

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
                    res = batch_reply(r["params"], int(r["custom_id"][1:]))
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
    for name in SWITCHES + ("JOBHUNTER_SCORE_REASK", "JOBHUNTER_SNIPPET_CHARS", "DISABLE_BATCH_API"):
        monkeypatch.delenv(name, raising=False)
    # Claude Haiku 5.5 chosen with the switch, the scorer read again as a run
    # starts (2026-12-04: the default is Claude Haiku 4.5 since the owner's
    # later decision that day). Read again without it afterwards.
    monkeypatch.setenv("JOBHUNTER_SCORER_MODEL", H55)
    importlib.reload(scorer)
    monkeypatch.setattr(scorer.time, "sleep", lambda *_: None)
    monkeypatch.setattr(scorer, "_BATCH_POLL_SECONDS", 0)
    for key in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)
    yield
    monkeypatch.delenv("JOBHUNTER_SCORER_MODEL", raising=False)
    importlib.reload(scorer)


@pytest.fixture
def switches(monkeypatch):
    """Reload scorer with the given switches set; afterwards reload it without them."""
    def _set(**env):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        importlib.reload(scorer)
        return scorer
    yield _set
    for name in SWITCHES:
        monkeypatch.delenv(name, raising=False)
    importlib.reload(scorer)


@pytest.fixture
def usage(monkeypatch):
    monkeypatch.setattr(scorer, "TOKEN_USAGE", {
        "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
        "cache_write_1h": 0, "by_model": {}, "batched": False})
    return lambda **kw: NS(**dict({"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                                   "cache_creation_input_tokens": 0}, **kw))


def _failed(j) -> bool:
    return j["score"] == 0 and j["reason"].startswith(scorer.SCORER_FAILED_PREFIX)


def _persist(monkeypatch, tmp_path, scored):
    """node_persist with every side effect redirected. Returns the seen ids written."""
    monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
    monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
    saved = {}
    monkeypatch.setattr(main, "save_seen", lambda s: saved.update(s))
    monkeypatch.setattr(main, "load_digested", lambda: {})
    monkeypatch.setattr(main, "save_digested", lambda d: None)
    monkeypatch.setattr(main, "_record_shown", lambda top, near: None)
    monkeypatch.setattr(main, "_archive_postings", lambda top, near: None)
    monkeypatch.setattr(main, "_archive_scored", lambda scored, skip_ids=(): None)
    monkeypatch.setattr(main, "_write_audit", lambda: None)
    monkeypatch.setattr(main, "_update_source_registry", lambda c: None)
    monkeypatch.setattr(main, "_record_run_stats", lambda line: None)
    import metrics
    import sweep
    monkeypatch.setattr(metrics, "publish", lambda **kw: None)
    monkeypatch.setattr(sweep, "save", lambda: None)
    main.node_persist({"dry_run": False, "seen": {}, "email_ok": True, "all_jobs": scored, "scored": scored})
    return saved


def _archived(monkeypatch, jobs) -> list[dict]:
    files = {}
    monkeypatch.setattr(main.storage, "read_text", lambda name: files.get(name))
    monkeypatch.setattr(main.storage, "write_text", lambda name, text: files.__setitem__(name, text))
    main._archive_scored([dict(j, disqualified_category="") for j in jobs])
    (text,) = files.values()
    return [json.loads(line) for line in text.splitlines()]


# -- 1. the model is a switch -----------------------------------------------------------
class TestTheModelSwitch:
    def test_the_switch_scores_the_ads_on_claude_haiku_5_5(self):
        assert scorer.HAIKU_MODEL == H55

    def test_the_default_is_claude_haiku_4_5_again(self, switches):
        # The owner's later decision of 4 December 2026 (2026-12-04).
        sc = switches(JOBHUNTER_SCORER_MODEL="")
        assert (sc.HAIKU_MODEL, sc.SCORE_MAX_TOKENS) == (H45, 4096)
        assert sc.scoring_settings() == f"{H45} (no thinking field, no effort)"

    def test_score_jobs_sends_every_group_to_the_chosen_model(self, monkeypatch):
        fake = Model(_answer_all)
        monkeypatch.setattr(scorer, "client", fake)
        jobs = [_ad(i) for i in range(12)]
        scorer.score_jobs(jobs)
        assert fake.calls and set(fake.models()) == {H55}
        assert all(j["score"] == 70 for j in jobs)

    def test_the_switch_brings_back_claude_haiku_4_5(self, switches):
        sc = switches(JOBHUNTER_SCORER_MODEL=H45)
        assert sc.HAIKU_MODEL == H45
        assert sc.SCORE_MAX_TOKENS == 4096                 # the room of before

    def test_empty_switches_mean_the_defaults(self, switches):
        # The calibration workflow passes an input left empty as an empty variable.
        sc = switches(**{name: "" for name in SWITCHES})
        # The default model is Claude Haiku 4.5 since the owner's later decision of 4 December.
        assert (sc.HAIKU_MODEL, sc.SCORER_THINKING, sc.SCORER_EFFORT) == (H45, "adaptive", "low")
        assert sc.SCORER_FALLBACK_MODEL == H45
        assert sc.SCORE_MAX_TOKENS == 4096

    def test_an_unknown_model_keeps_the_default_and_says_so(self, switches, capsys):
        # A typo in the task definition must not leave every job of a run without a score.
        sc = switches(JOBHUNTER_SCORER_MODEL="claude-haiku-5")
        assert sc.HAIKU_MODEL == H45                      # the default since the owner's later decision
        assert "JOBHUNTER_SCORER_MODEL" in capsys.readouterr().out

    def test_the_room_for_an_answer_leaves_space_for_thinking(self):
        assert scorer.SCORE_MAX_TOKENS == 16000

    def test_the_room_switch_still_decides(self, switches):
        assert switches(JOBHUNTER_SCORE_MAX_TOKENS="6000").SCORE_MAX_TOKENS == 6000

    def test_the_application_kit_asks_claude_haiku_4_5_by_default(self, monkeypatch, switches):
        # The kit asks the scoring model since the owner's later decision of 4 December;
        # by default that is Claude Haiku 4.5 with the request of before.
        switches(JOBHUNTER_SCORER_MODEL="")
        sent = []

        class FakeMessages:
            def create(self, **kw):
                sent.append(kw)
                return NS(content=[NS(text=json.dumps({"answers": [{"index": 0, "answer": "October 2026."}]}))])
        fake = types.ModuleType("anthropic")
        fake.Anthropic = lambda api_key=None: NS(messages=FakeMessages())
        monkeypatch.setitem(sys.modules, "anthropic", fake)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
        monkeypatch.setattr(application_kit, "_load_facts", lambda: "Available from October 2026.")
        monkeypatch.setattr(application_kit, "_greenhouse_questions", lambda url: ["When can you start?"])
        monkeypatch.setattr(application_kit, "load_bank", lambda: {})
        monkeypatch.setattr(application_kit, "save_bank", lambda b: None)
        application_kit.enrich_with_kits([{
            "id": "g1", "title": "Working Student Machine Learning", "company": "Acme GmbH",
            "location": "Bonn, Germany", "url": "https://boards.greenhouse.io/acme/jobs/111",
            "source": "Greenhouse", "description": "Python", "_form": "student", "_track": "ML",
            "score": 80, "reason": "r"}], persist=False)
        (kw,) = sent
        assert kw["model"] == H45
        assert "thinking" not in kw and "effort" not in kw.get("output_config", {})


# -- 2. the request on Claude Haiku 5.5 ----------------------------------------------------
def _one_direct_request(monkeypatch, jobs=None, **kw):
    fake = Model(_answer_all)
    monkeypatch.setattr(scorer, "client", fake)
    scorer._score_batch(jobs or [_ad(0)], **kw)
    return fake.calls


def _one_batch_request(monkeypatch, groups):
    fake = BatchModel(lambda params, gi: _answer_all(params, 0), _answer_all)
    monkeypatch.setattr(scorer, "client", fake)
    assert scorer._score_groups_via_batch_api(groups) is True
    return [r["params"] for r in fake.requests], fake


class TestTheRequestOnHaiku55:
    def test_the_whole_direct_request(self, monkeypatch):
        jobs = [_ad(0), _ad(1)]
        expected = {
            "model": H55, "max_tokens": 16000,
            "system": [{"type": "text", "text": scorer._system_prompt("profile"),
                        "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": scorer._build_prompt(jobs)}],
            "output_config": {"format": SCHEMA_FORMAT, "effort": "low"},
            "thinking": {"type": "adaptive"},
        }
        assert _one_direct_request(monkeypatch, jobs, cv_profile="profile") == [expected]

    def test_the_whole_batch_request(self, monkeypatch):
        g0 = [_ad(0), _ad(1)]
        expected = {
            "model": H55, "max_tokens": 16000,
            "system": [{"type": "text", "text": scorer._system_prompt("profile"),
                        "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            "messages": [{"role": "user", "content": scorer._build_prompt(g0)}],
            "output_config": {"format": SCHEMA_FORMAT, "effort": "low"},
            "thinking": {"type": "adaptive"},
        }
        params, fake = _one_batch_request(monkeypatch, [(g0, H55, "profile")])
        assert params == [expected]
        assert fake.calls == [] and all(j["score"] == 70 for j in g0)

    def test_no_sampling_field_no_prefill_and_no_server_fallback(self, monkeypatch):
        (kw,) = _one_direct_request(monkeypatch)
        params, _ = _one_batch_request(monkeypatch, [([_ad(1)], H55, "p")])
        for request in (kw, params[0]):
            assert not set(SAMPLING) & set(request)
            assert "fallbacks" not in request           # no server-side fallback for this model
            assert request["messages"][-1]["role"] == "user"

    @pytest.mark.parametrize("thinking,effort", [
        ("adaptive", "low"), ("adaptive", "medium"), ("adaptive", "high"),
        ("adaptive", "xhigh"), ("adaptive", "max"), ("disabled", "low"),
        ("disabled", "medium"), ("disabled", "high"),
    ])
    def test_thinking_and_effort_as_the_switches_say_on_both_routes(self, monkeypatch, thinking, effort):
        monkeypatch.setattr(scorer, "SCORER_THINKING", thinking)
        monkeypatch.setattr(scorer, "SCORER_EFFORT", effort)
        (kw,) = _one_direct_request(monkeypatch)
        params, _ = _one_batch_request(monkeypatch, [([_ad(1)], H55, "p")])
        for request in (kw, params[0]):
            assert request["thinking"] == {"type": thinking}
            assert request["output_config"] == {"format": SCHEMA_FORMAT, "effort": effort}
            assert not set(SAMPLING) & set(request)

    @pytest.mark.parametrize("effort", ["xhigh", "max"])
    def test_disabled_thinking_holds_effort_at_high(self, monkeypatch, effort):
        # The API answers 400 to thinking switched off above effort high.
        monkeypatch.setattr(scorer, "SCORER_THINKING", "disabled")
        monkeypatch.setattr(scorer, "SCORER_EFFORT", effort)
        (kw,) = _one_direct_request(monkeypatch)
        assert kw["thinking"] == {"type": "disabled"} and kw["output_config"]["effort"] == "high"

    def test_the_switches_are_read_from_the_environment(self, switches):
        sc = switches(JOBHUNTER_SCORER_THINKING="disabled", JOBHUNTER_SCORER_EFFORT="Medium")
        assert sc._thinking_kwargs(H55) == {"thinking": {"type": "disabled"}}
        assert sc._output_config(H55) == {"format": SCHEMA_FORMAT, "effort": "medium"}

    def test_unknown_switch_values_keep_the_defaults(self, switches, capsys):
        sc = switches(JOBHUNTER_SCORER_THINKING="enabled", JOBHUNTER_SCORER_EFFORT="minimal")
        assert (sc.SCORER_THINKING, sc.SCORER_EFFORT) == ("adaptive", "low")
        out = capsys.readouterr().out
        assert "JOBHUNTER_SCORER_THINKING" in out and "JOBHUNTER_SCORER_EFFORT" in out

    def test_halves_after_cut_off_answers_carry_the_same_request(self, monkeypatch):
        jobs = [_ad(i) for i in range(10)]

        def reply(kw, n):
            if len(_t(kw)) > 5:
                return _message([_thinking(), _text(_verdicts(_t(kw))[:40])], stop="max_tokens")
            return _answer_all(kw, n)
        fake = Model(reply)
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert [len(_t(c)) for c in fake.calls] == [10, 10, 5, 5]
        for kw in fake.calls:
            assert kw["model"] == H55 and kw["thinking"] == {"type": "adaptive"}
            assert kw["output_config"]["effort"] == "low" and kw["max_tokens"] == 16000
            assert not set(SAMPLING) & set(kw)
        assert all(j["score"] == 70 for j in jobs)

    def test_a_second_question_for_left_out_jobs_carries_the_same_request(self, monkeypatch):
        jobs = [_ad(i) for i in range(4)]
        left = {jobs[3]["title"]}
        fake = Model(lambda kw, n: _message([_thinking(), _text(_verdicts(_t(kw), skip=left if n == 1 else ()))]))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert [len(_t(c)) for c in fake.calls] == [4, 1]
        assert fake.calls[1]["thinking"] == {"type": "adaptive"}
        assert fake.calls[1]["output_config"]["effort"] == "low"
        assert all(j["score"] == 70 for j in jobs)

    def test_the_batch_routes_second_question_carries_the_same_request(self, monkeypatch):
        g0 = [_ad(i) for i in range(4)]
        left = {g0[0]["title"]}
        fake = BatchModel(lambda params, gi: _message([_thinking(), _text(_verdicts(_t(params), skip=left))]),
                          _answer_all)
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_groups_via_batch_api([(g0, H55, "p")])
        (kw,) = fake.calls
        assert _t(kw) == [g0[0]["title"]]
        assert kw["thinking"] == {"type": "adaptive"} and kw["output_config"]["effort"] == "low"
        assert all(j["score"] == 70 for j in g0)


class TestTheSwitchRestoresHaiku45Exactly:
    @staticmethod
    def _request_of_before(jobs, profile, ttl=None):
        """The request of main 7b552fe, written out as it was."""
        cache = {"type": "ephemeral", "ttl": ttl} if ttl else {"type": "ephemeral"}
        return {"model": H45, "max_tokens": 4096,
                "system": [{"type": "text", "text": scorer._system_prompt(profile), "cache_control": cache}],
                "messages": [{"role": "user", "content": scorer._build_prompt(jobs)}],
                "output_config": {"format": SCHEMA_FORMAT}}

    def test_the_direct_request_is_the_request_of_before(self, switches, monkeypatch):
        sc = switches(JOBHUNTER_SCORER_MODEL=H45)
        jobs = [_ad(0), _ad(1)]
        expected = self._request_of_before(jobs, "profile")
        fake = Model(lambda kw, n: _message([_text(_verdicts(_t(kw)))]))
        monkeypatch.setattr(sc, "client", fake)
        sc._score_batch(jobs, cv_profile="profile")
        assert fake.calls == [expected]
        assert all(j["score"] == 70 for j in jobs)

    def test_the_batch_request_is_the_request_of_before(self, switches, monkeypatch):
        sc = switches(JOBHUNTER_SCORER_MODEL=H45)
        g0 = [_ad(0), _ad(1)]
        expected = self._request_of_before(g0, "profile", ttl="1h")
        fake = BatchModel(lambda params, gi: _message([_text(_verdicts(_t(params)))]), _answer_all)
        monkeypatch.setattr(sc, "client", fake)
        assert sc._score_groups_via_batch_api([(g0, sc.HAIKU_MODEL, "profile")]) is True
        assert [r["params"] for r in fake.requests] == [expected]

    def test_claude_haiku_4_5_never_gets_thinking_or_effort(self):
        assert scorer._thinking_kwargs(H45) == {}
        assert scorer._output_config(H45) == {"format": SCHEMA_FORMAT}

    def test_building_a_haiku_5_5_request_leaves_the_shared_answer_format_alone(self):
        scorer._output_config(H55)
        assert scorer._OUTPUT_CONFIG == {"format": SCHEMA_FORMAT}


# -- 3. an answer that begins with thinking ----------------------------------------------------
class TestAnAnswerThatBeginsWithThinking:
    def test_the_score_is_read_from_the_text_block_after_the_thinking(self, monkeypatch):
        jobs = [_ad(0), _ad(1)]
        fake = Model(lambda kw, n: _answer_all(kw, n, score=77))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert [j["score"] for j in jobs] == [77, 77] and len(fake.calls) == 1

    def test_several_thinking_blocks_and_a_redacted_one_are_passed_over(self, monkeypatch):
        jobs = [_ad(0)]
        fake = Model(lambda kw, n: _message([_thinking(), NS(type="redacted_thinking", data="ZW5j"),
                                             _thinking(), _text(_verdicts(_t(kw), score=64))]))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert jobs[0]["score"] == 64 and len(fake.calls) == 1

    def test_a_thinking_block_is_never_read_as_the_answer(self, monkeypatch):
        # Even a thinking block that carries text shaped like an answer.
        jobs = [_ad(0)]
        decoy = _verdicts(["x"], score=5, reason="decoy")
        fake = Model(lambda kw, n: _message([NS(type="thinking", thinking=decoy, text=decoy, signature="s"),
                                             _text(_verdicts(_t(kw), score=77))]))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert (jobs[0]["score"], jobs[0]["reason"]) == (77, "Tier 1 match")

    def test_an_answer_of_thinking_alone_is_no_answer(self, monkeypatch):
        jobs = [_ad(0)]
        decoy = _verdicts(["x"], score=5, reason="decoy")
        fake = Model(lambda kw, n: _message([NS(type="thinking", thinking=decoy, text=decoy, signature="s")]))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert len(fake.calls) == 2 and _failed(jobs[0])

    def test_thinking_that_used_up_the_room_is_a_cut_off_answer(self, monkeypatch):
        jobs = [_ad(0)]
        fake = Model(lambda kw, n: _message([_thinking()], stop="max_tokens") if n == 1 else _answer_all(kw, n))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert scorer.SCORE_CHECKS["cut_off"] == 1 and jobs[0]["score"] == 70

    def test_an_answer_split_over_two_text_blocks_is_read_whole(self, monkeypatch):
        jobs = [_ad(0)]

        def reply(kw, n):
            text = _verdicts(_t(kw), score=59)
            return _message([_thinking(), _text(text[:20]), _text(text[20:])])
        monkeypatch.setattr(scorer, "client", Model(reply))
        scorer._score_batch(jobs)
        assert jobs[0]["score"] == 59

    def test_the_batch_route_reads_past_the_thinking_blocks(self, monkeypatch):
        g0 = [_ad(0), _ad(1)]
        fake = BatchModel(lambda params, gi: _message([_thinking(), _thinking(), _text(_verdicts(_t(params), score=81))]),
                          _answer_all)
        monkeypatch.setattr(scorer, "client", fake)
        assert scorer._score_groups_via_batch_api([(g0, H55, "p")]) is True
        assert [j["score"] for j in g0] == [81, 81] and fake.calls == []

    def test_a_batch_answer_of_thinking_alone_is_scored_directly(self, monkeypatch):
        g0 = [_ad(0)]
        fake = BatchModel(lambda params, gi: _message([_thinking()]), lambda kw, n: _answer_all(kw, n, score=62))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_groups_via_batch_api([(g0, H55, "p")])
        assert g0[0]["score"] == 62 and len(fake.calls) == 1


# -- 4. a refusal --------------------------------------------------------------------------------
def _refuse_on_haiku_55(score=66, reason="judged again"):
    return lambda kw, n: (_refusal() if kw["model"] == H55
                          else _message([_text(_verdicts(_t(kw), score=score, reason=reason))]))


class TestARefusal:
    def test_a_refused_group_is_asked_once_on_claude_haiku_4_5(self, monkeypatch):
        jobs = [_ad(i) for i in range(3)]
        fake = Model(_refuse_on_haiku_55())
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert fake.models() == [H55, H45]
        assert [(j["score"], j["reason"]) for j in jobs] == [(66, "judged again")] * 3
        assert (scorer.SCORE_CHECKS["refused"], scorer.SCORE_CHECKS["fallback"]) == (1, 1)

    def test_the_fallback_request_is_the_claude_haiku_4_5_request(self, monkeypatch):
        fake = Model(_refuse_on_haiku_55())
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch([_ad(0)], cv_profile="profile")
        first, second = fake.calls
        assert second["model"] == H45 and "thinking" not in second
        assert second["output_config"] == {"format": SCHEMA_FORMAT}        # no effort: it errors on 4.5
        assert (second["system"], second["messages"]) == (first["system"], first["messages"])
        assert not set(SAMPLING) & set(second) and "fallbacks" not in second

    def test_the_refusal_is_read_before_the_content(self, monkeypatch):
        # A refusal in the middle of an answer leaves part of it; that part is never used.
        jobs = [_ad(0)]
        fake = Model(lambda kw, n: (_refusal(blocks=[_text(_verdicts(_t(kw), score=5, reason="partial"))])
                                    if kw["model"] == H55 else _message([_text(_verdicts(_t(kw), score=66))])))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert jobs[0]["score"] == 66 and fake.models() == [H55, H45]

    def test_when_the_fallback_is_refused_too_the_job_waits_for_the_next_run(self, monkeypatch, tmp_path):
        jobs = [_ad(0)]
        fake = Model(lambda kw, n: _refusal())
        monkeypatch.setattr(scorer, "client", fake)
        scored = scorer.score_jobs(jobs)
        assert fake.models() == [H55, H45]
        assert _failed(jobs[0]) and scorer.SCORE_CHECKS["unscored"] == 1
        assert scorer.SCORE_CHECKS["refused"] == 2
        assert jobs[0]["id"] not in _persist(monkeypatch, tmp_path, scored)

    def test_a_fallback_that_fails_otherwise_also_leaves_the_marker(self, monkeypatch):
        jobs = [_ad(0)]
        fake = Model(lambda kw, n: _refusal() if kw["model"] == H55 else RuntimeError("overloaded"))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert fake.models() == [H55, H45] and _failed(jobs[0])

    def test_one_ad_that_both_models_decline_costs_at_most_one_neighbour(self, monkeypatch):
        jobs = [_ad(i) for i in range(10)]
        bad = jobs[0]["title"]
        fake = Model(lambda kw, n: _refusal() if bad in _t(kw) else _answer_all(kw, n))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert _failed(jobs[0])
        assert sum(1 for j in jobs[1:] if j["score"] == 70) >= 8
        assert fake.models()[:2] == [H55, H45]           # the whole group went to the fallback first
        assert len(fake.calls) <= 2 + scorer._EXTRA_ASKS_MAX

    def test_jobs_the_fallback_answer_left_out_are_asked_again(self, monkeypatch):
        jobs = [_ad(i) for i in range(4)]
        left = {jobs[2]["title"], jobs[3]["title"]}

        def reply(kw, n):
            if kw["model"] == H55 and len(_t(kw)) == 4:
                return _refusal()
            if kw["model"] == H45:
                return _message([_text(_verdicts(_t(kw), score=66, skip=left))])
            return _answer_all(kw, n, score=71)
        fake = Model(reply)
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch(jobs)
        assert fake.models() == [H55, H45, H55]
        assert [j["score"] for j in jobs] == [66, 66, 71, 71]

    def test_the_archive_names_the_model_that_gave_each_verdict(self, monkeypatch):
        refused, answered = [_ad(0)], [_ad(1)]
        monkeypatch.setattr(scorer, "client", Model(_refuse_on_haiku_55()))
        scorer._score_batch(refused)
        monkeypatch.setattr(scorer, "client", Model(_answer_all))
        scorer._score_batch(answered)
        rows = _archived(monkeypatch, refused + answered)
        assert [r["model"] for r in rows] == [H45, H55]

    def test_the_fallback_switch_can_be_turned_off(self, switches, monkeypatch):
        sc = switches(JOBHUNTER_SCORER_FALLBACK_MODEL="off")
        fake = Model(lambda kw, n: _refusal())
        monkeypatch.setattr(sc, "client", fake)
        sc._score_batch([_ad(0)])
        assert fake.models() == [H55, H55]          # a second attempt on the same model, as before
        assert sc.SCORE_CHECKS["fallback"] == 0

    def test_with_claude_haiku_4_5_as_the_model_a_refusal_is_handled_as_before(self, switches, monkeypatch):
        sc = switches(JOBHUNTER_SCORER_MODEL=H45)
        fake = Model(lambda kw, n: _refusal() if n == 1 else _message([_text(_verdicts(_t(kw), score=58))]))
        monkeypatch.setattr(sc, "client", fake)
        jobs = [_ad(0)]
        sc._score_batch(jobs)
        assert fake.models() == [H45, H45] and jobs[0]["score"] == 58
        assert all("thinking" not in c and "effort" not in c["output_config"] for c in fake.calls)

    def test_refusals_stay_within_the_runs_limit_of_extra_requests(self, monkeypatch):
        groups = [[_ad(10 * g + i) for i in range(10)] for g in range(6)]
        fake = Model(lambda kw, n: _refusal())
        monkeypatch.setattr(scorer, "client", fake)
        for grp in groups:
            scorer._score_batch(grp)
        assert fake.models()[:2] == [H55, H45]
        assert scorer.SCORE_CHECKS["asked_again"] <= scorer._EXTRA_ASKS_MAX
        assert len(fake.calls) <= 2 * len(groups) + scorer._EXTRA_ASKS_MAX
        assert all(_failed(j) for grp in groups for j in grp)

    def test_a_refused_batch_entry_is_scored_directly_then_on_the_fallback(self, monkeypatch):
        g0 = [_ad(i) for i in range(3)]
        fake = BatchModel(lambda params, gi: _refusal(), _refuse_on_haiku_55(score=63))
        monkeypatch.setattr(scorer, "client", fake)
        assert scorer._score_groups_via_batch_api([(g0, H55, "p")]) is True
        assert fake.models() == [H55, H45]
        assert all(j["score"] == 63 for j in g0)
        assert scorer.SCORE_CHECKS["refused"] == 2 and scorer.SCORE_CHECKS["fallback"] == 1

    def test_a_refused_batch_entry_the_model_then_answers_needs_no_fallback(self, monkeypatch):
        g0 = [_ad(0)]
        fake = BatchModel(lambda params, gi: _refusal(), lambda kw, n: _answer_all(kw, n, score=74))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_groups_via_batch_api([(g0, H55, "p")])
        assert fake.models() == [H55] and g0[0]["score"] == 74

    def test_a_partial_batch_answer_with_a_refusal_is_not_used(self, monkeypatch):
        g0 = [_ad(0)]
        fake = BatchModel(lambda params, gi: _refusal(blocks=[_text(_verdicts(_t(params), score=5))]),
                          lambda kw, n: _answer_all(kw, n, score=74))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_groups_via_batch_api([(g0, H55, "p")])
        assert g0[0]["score"] == 74

    def test_the_log_names_the_refusal_and_its_category(self, monkeypatch, capsys):
        monkeypatch.setattr(scorer, "client", Model(_refuse_on_haiku_55()))
        scorer._score_batch([_ad(0)])
        out = capsys.readouterr().out
        assert "declined" in out and "general_harms" in out and H45 in out


# -- 5. the price table ------------------------------------------------------------------------
class TestThePriceTable:
    def test_the_rates_per_million_tokens(self):
        assert scorer._PRICES[H55] == {"in": 0.10, "out": 0.50}
        assert scorer._PRICES[H55 + "|long"] == {"in": 0.50, "out": 2.50}
        assert scorer._PRICES[H45] == {"in": 1.00, "out": 5.00}

    def test_a_direct_request_on_the_standard_card(self, usage):
        scorer._record_usage(H55, usage(input_tokens=60_000, output_tokens=4_000))
        assert scorer.estimated_cost_usd() == pytest.approx(0.006 + 0.002, abs=1e-4)

    def test_the_batch_route_bills_half(self, usage):
        scorer._record_usage(H55, usage(input_tokens=60_000, output_tokens=4_000), batched=True)
        assert scorer.estimated_cost_usd() == pytest.approx(0.004, abs=1e-4)

    def test_cache_reads_and_writes_use_the_multipliers(self, usage):
        scorer._record_usage(H55, usage(cache_read_input_tokens=80_000))                # 0.1x
        scorer._record_usage(H55, usage(cache_creation_input_tokens=80_000))            # 5 min, 1.25x
        scorer._record_usage(H55, usage(cache_creation_input_tokens=80_000), batched=True)  # 1 h, 2x, half
        assert scorer.estimated_cost_usd() == pytest.approx(0.0008 + 0.01 + 0.008, abs=1e-4)

    def test_a_prompt_over_100000_tokens_is_billed_on_the_long_card(self, usage):
        scorer._record_usage(H55, usage(input_tokens=90_000, cache_read_input_tokens=10_001, output_tokens=2_000))
        assert set(scorer.TOKEN_USAGE["by_model"]) == {H55 + "|long"}
        assert scorer.estimated_cost_usd() == pytest.approx(0.045 + 0.0005 + 0.005, abs=1e-4)

    def test_a_prompt_of_exactly_100000_tokens_stays_on_the_standard_card(self, usage):
        scorer._record_usage(H55, usage(input_tokens=60_000, cache_creation_input_tokens=40_000))
        assert set(scorer.TOKEN_USAGE["by_model"]) == {H55}
        assert scorer.estimated_cost_usd() == pytest.approx(0.006 + 0.005, abs=1e-4)

    def test_claude_haiku_4_5_has_one_card_at_any_length(self, usage):
        scorer._record_usage(H45, usage(input_tokens=150_000))
        assert set(scorer.TOKEN_USAGE["by_model"]) == {H45}
        assert scorer.estimated_cost_usd() == pytest.approx(0.15, abs=1e-4)

    def test_a_run_with_a_fallback_bills_each_model_at_its_rate(self, monkeypatch, usage):
        def reply(kw, n):
            if kw["model"] == H55:
                return _refusal(usage=usage(input_tokens=20_000))
            return _message([_text(_verdicts(_t(kw)))], usage=usage(input_tokens=15_000, output_tokens=1_000))
        monkeypatch.setattr(scorer, "client", Model(reply))
        scorer._score_batch([_ad(0)])
        assert set(scorer.TOKEN_USAGE["by_model"]) == {H55, H45}
        assert scorer.estimated_cost_usd() == pytest.approx(0.002 + 0.015 + 0.005, abs=1e-4)


# -- 6. the prompt cache ---------------------------------------------------------------------------
class TestThePromptCache:
    def test_groups_of_one_track_send_the_same_prefix_and_settings(self, monkeypatch):
        groups = [([_ad(0)], H55, "profile A"), ([_ad(1)], H55, "profile A"), ([_ad(2)], H55, "profile B")]
        params, _ = _one_batch_request(monkeypatch, groups)
        a1, a2, b = params
        assert a1["system"] == a2["system"] != b["system"]
        settings = [(p["model"], p["thinking"], p["output_config"]["effort"], p["max_tokens"]) for p in params]
        assert len(set(map(str, settings))) == 1        # nothing in front of the prefix varies by track

    def test_the_direct_route_repeats_the_prefix_byte_for_byte(self, monkeypatch):
        fake = Model(_answer_all)
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch([_ad(0)], cv_profile="profile A")
        scorer._score_batch([_ad(1)], cv_profile="profile A")
        first, second = fake.calls
        assert json.dumps(first["system"], sort_keys=True) == json.dumps(second["system"], sort_keys=True)
        assert (first["thinking"], first["output_config"]) == (second["thinking"], second["output_config"])
        assert first["system"][-1]["cache_control"] == {"type": "ephemeral"}

    def test_the_cached_block_is_far_above_the_minimum_of_haiku_5_5(self):
        # 512 tokens; no tokenizer packs more than six characters of this text into one token.
        for profile in set(scorer._TRACK_PROFILES.values()):
            assert len(scorer._system_prompt(profile)) > 512 * 6

    def test_a_fallback_leaves_the_next_request_of_the_scoring_model_unchanged(self, monkeypatch):
        fake = Model(lambda kw, n: _refusal() if n == 1 else _answer_all(kw, n))
        monkeypatch.setattr(scorer, "client", fake)
        scorer._score_batch([_ad(0)], cv_profile="profile A")
        scorer._score_batch([_ad(1)], cv_profile="profile A")
        first, fallback, third = fake.calls
        assert fallback["model"] == H45 and third["model"] == H55
        assert (first["system"], first["thinking"], first["output_config"]) == \
            (third["system"], third["thinking"], third["output_config"])


# -- 7. the calibration workflow -------------------------------------------------------------------
WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "calibrate.yml"
INPUTS = {"scorer_model": "JOBHUNTER_SCORER_MODEL", "scorer_thinking": "JOBHUNTER_SCORER_THINKING",
          "scorer_effort": "JOBHUNTER_SCORER_EFFORT"}


class TestTheCalibrationWorkflow:
    @staticmethod
    def _workflow():
        yaml = pytest.importorskip("yaml")
        return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))

    def test_three_optional_inputs_with_empty_defaults(self):
        wf = self._workflow()
        on = wf["on"] if "on" in wf else wf[True]           # PyYAML reads the key "on" as True
        inputs = on["workflow_dispatch"]["inputs"]
        assert set(INPUTS) <= set(inputs)
        for name in INPUTS:
            assert inputs[name]["required"] is False
            assert inputs[name]["default"] == "" and inputs[name]["type"] == "string"

    def test_the_inputs_reach_the_scorer_as_its_switches(self):
        steps = self._workflow()["jobs"]["calibrate"]["steps"]
        (step,) = [s for s in steps if "calibrate.py" in s.get("run", "")]
        for name, switch in INPUTS.items():
            assert step["env"][switch] == "${{ inputs.%s }}" % name

    def test_no_input_is_written_into_a_shell_command(self):
        # The inputs reach the script as environment variables only, never as
        # text inside a command (the workflow scan flags template injection).
        for step in self._workflow()["jobs"]["calibrate"]["steps"]:
            assert "inputs." not in step.get("run", "")

    def test_a_calibration_run_prints_the_settings_it_ran_with(self, monkeypatch, capsys):
        import calibrate
        monkeypatch.setattr(scorer, "client", Model(_answer_all))
        calibrate.run_llm([{"id": "c1", "title": "Werkstudent Data Science", "company": "Acme GmbH",
                            "location": "Bonn", "description": "Python and SQL. Enrolled student.",
                            "expect_band": "high", "track": "DS"}])
        assert f"{H55} (thinking adaptive, effort low)" in capsys.readouterr().out

    def test_the_settings_line_of_each_model(self, switches):
        assert scorer.scoring_settings() == \
            f"{H55} (thinking adaptive, effort low); a declined group is asked once on {H45}"
        sc = switches(JOBHUNTER_SCORER_MODEL=H45, JOBHUNTER_SCORER_EFFORT="medium")
        assert sc.scoring_settings() == f"{H45} (no thinking field, no effort)"
