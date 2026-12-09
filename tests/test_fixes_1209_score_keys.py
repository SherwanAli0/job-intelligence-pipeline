"""A verdict lands on its own job or on none (9 December 2026).

In the run that ended on 7 December 2026 at 16:44 the model scored ten ads in one
request, and seven of its verdicts were written to the job before the one they
described: a graphic-design side job got 78 and was emailed, a wanted AI
working-student job got 20. The answer named each job by its place in the list,
and only the range of that number was checked. What these tests hold:

1. Every job of a request carries a short key: four signs, a letter first, not a
   number, different within the request, the same for the same job in a half, a
   second question or on the fallback model.
2. The answer schema requires the key, as the first field of every verdict, and
   the prompt asks for it.
3. A verdict whose key is not the key of the job at its index (another job's key,
   a key of no job, no key) is not applied. Its job counts as left out and is
   asked again; a job still without a verdict keeps its row for the next run.
   The 7 December answer, shifted by one, gives no job a verdict of another.
4. The same on every route: the direct route, the batch route, halves, second
   questions, the refusal fallback, each model of the switch, and an answer that
   comes as text.
5. The mismatches are counted (key_mismatch) in the run statistics and logged.
6. JOBHUNTER_SCORE_KEYS=off gives back the request and the reading of before.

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

H45 = "claude-haiku-4-5-20251001"
H55 = "claude-haiku-5-5"
S55 = "claude-sonnet-5-5"

# The ten ads of the group of 7 December, in its order (titles shortened, no employers), and the
# verdict each one got from the model in words of its own ad.
DEC7 = [
    ("Werkstudent ECM Migration (w/m/d)", 35, "Tier 3 IT work without a data or AI component"),
    ("HiWi Informatik-Workshops", 25, "Off-target: workshop delivery, no technical content"),
    ("Intern International Category Management, Tableware", 28, "Off-target: category management"),
    ("Werkstudent Nebenjob Grafikdesign, KI-Content & E-Commerce", 28,
     "Off-target: graphic design and product photography"),
    ("Working Student ECM AI Integration (f/m/d)", 78, "Tier 1 Werkstudent AI: LLMs, AI agents, MCP (+15)"),
    ("Praktikum Vorstudie Elektromotoren", 25, "Hardware domain, no AI or data work"),
    ("Praktikant IT Project Management", 18, "IT project management without a data component"),
    ("NextGen Talent Internship - Junior SAP Consulting", 15, "Capped at 15: on-site outside Germany"),
    ("Internship AI in Mechanical Development", 72, "Tier 1 internship AI: LLMs, Python, Power BI"),
    ("Working Student Global Procurement", 45, "Procurement work, adjacent Tier 3"),
]
VERDICT = {title: (score, reason) for title, score, reason in DEC7}


def _ad(i, title=None):
    return scrapers.job(title or f"Werkstudent Data Science {i}", "Acme GmbH", "Bonn",
                        f"https://example.org/job/{i}", "Greenhouse",
                        "Python, SQL and pandas. Enrolled student, 15-20 hours a week, English-speaking team.")


def _dec7():
    return [_ad(i, title) for i, (title, _, _) in enumerate(DEC7)]


def _titles(request) -> list:
    return re.findall(r"^\[\d+\] Title: (.*)$", request["messages"][0]["content"], re.M)


def _keys(request) -> list:
    return re.findall(r"^    Key: (\S+)$", request["messages"][0]["content"], re.M)


def _entry(request, at, of=None, **extra):
    """The verdict written at index `at` for the job at index `of` (its own by default):
    that job's key, score and reason."""
    of = at if of is None else of
    titles, keys = _titles(request), _keys(request)
    score, reason = VERDICT.get(titles[of], (70, "Tier 1 match"))
    return dict({"key": keys[of], "index": at, "score": score, "reason": reason}, **extra)


def _own(request):
    return [_entry(request, i) for i in range(len(_titles(request)))]


def _shifted(request):
    """The answer of 7 December: the verdicts of jobs 3 to 9 written at indexes 2 to 8, each
    with the key of the job it describes; job 2 got none, job 9 its own as well."""
    n = len(_titles(request))
    return ([_entry(request, 0), _entry(request, 1)] + [_entry(request, i, i + 1) for i in range(2, n - 1)]
            + [_entry(request, n - 1)])


def _answer(entries, stop="end_turn", usage=None, fence=False):
    text = json.dumps({"scores": entries})
    if fence:
        text = "```json\n" + text + "\n```"
    return NS(content=[NS(type="thinking", thinking="", signature="c2ln"), NS(type="text", text=text)],
              stop_reason=stop, usage=usage)


def _refusal():
    return NS(content=[], stop_reason="refusal", usage=None,
              stop_details=NS(type="refusal", category="general_harms", explanation=None))


class Model:
    """messages.create: `reply(kwargs, n)` gives the entries (or a whole response) for call n."""

    def __init__(self, reply):
        self.calls = []
        outer = self

        class _Messages:
            @staticmethod
            def create(**kw):
                outer.calls.append(kw)
                got = reply(kw, len(outer.calls))
                return got if isinstance(got, NS) else _answer(got)

        self.messages = _Messages()

    def titles(self, n):
        return _titles(self.calls[n - 1])


class BatchModel(Model):
    """Model plus messages.batches: `entry(params)` gives each entry's entries or response."""

    def __init__(self, entry, reply):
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
                    got = entry(r["params"])
                    yield NS(custom_id=r["custom_id"],
                             result=NS(type="succeeded", message=got if isinstance(got, NS) else _answer(got)))

            def cancel(self, batch_id):
                pass
        self.messages.batches = _Batches()


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    for name in ("JOBHUNTER_SCORE_KEYS", "JOBHUNTER_SCORE_REASK", "DISABLE_BATCH_API", "JOBHUNTER_SCORER_MODEL",
                 "JOBHUNTER_SCORER_THINKING", "JOBHUNTER_SCORER_EFFORT", "JOBHUNTER_SCORER_FALLBACK_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(scorer.time, "sleep", lambda *_: None)
    monkeypatch.setattr(scorer, "_BATCH_POLL_SECONDS", 0)
    for key in list(scorer.SCORE_CHECKS):
        monkeypatch.setitem(scorer.SCORE_CHECKS, key, 0)


def _failed(j) -> bool:
    return j["score"] == 0 and j["reason"].startswith(scorer.SCORER_FAILED_PREFIX)


def _scores(jobs) -> dict:
    return {j["title"]: j["score"] for j in jobs}


# -- 1. a key for every job --------------------------------------------------------------------------
class TestTheKeys:
    def test_every_job_of_a_request_carries_its_key_right_under_its_title(self):
        jobs = _dec7()
        prompt = scorer._build_prompt(jobs)
        keys = scorer._job_keys(jobs)
        assert re.findall(r"^\[\d+\] Title: .*\n    Key: (\S+)$", prompt, re.M) == keys

    def test_a_key_is_four_signs_a_letter_first_and_no_number(self):
        for key in scorer._job_keys([_ad(i) for i in range(200)]):
            assert re.fullmatch(r"[a-z][a-z2-9]{3}", key) and not key.isdigit()
            assert not set(key) & set("ilox01")

    def test_keys_differ_within_a_request_even_for_the_same_job_twice(self):
        twice = [_ad(0), _ad(0), _ad(1)]
        keys = scorer._job_keys(twice)
        assert len(set(keys)) == 3

    def test_a_job_keeps_its_key_in_a_half_or_a_second_question(self):
        jobs = _dec7()
        whole = dict(zip([j["title"] for j in jobs], scorer._job_keys(jobs)))
        half = jobs[5:]
        assert scorer._job_keys(half) == [whole[j["title"]] for j in half]
        assert scorer._job_keys([jobs[4]]) == [whole[jobs[4]["title"]]]


# -- 2. the schema and the prompt ----------------------------------------------------------------------
class TestTheAnswerFormat:
    def test_the_schema_requires_the_key_as_the_first_field(self):
        item = scorer._SCORE_SCHEMA["properties"]["scores"]["items"]
        assert item["properties"]["key"] == {"type": "string"}
        assert list(item["properties"])[0] == "key"
        assert item["required"] == ["key", "index", "score", "reason"]
        assert scorer._OUTPUT_CONFIG["format"]["schema"] is scorer._SCORE_SCHEMA

    def test_the_prompt_asks_for_the_key_first(self):
        part = scorer._system_prompt("profile").split("OUTPUT FORMAT")[1]
        assert '{"key": "the Key of that job, copied exactly", "index": N' in part
        assert 'Write "key" first' in part
        assert '"key": "<Key of job 0>", "index": 0' in scorer.USER_TEMPLATE

    @pytest.mark.parametrize("model", [H45, H55, S55])
    def test_every_model_gets_the_schema_with_the_key(self, model):
        assert scorer._output_config(model)["format"]["schema"]["properties"]["scores"]["items"]["required"][0] == "key"


# -- 3. a verdict with another job's key is not applied -------------------------------------------
class TestTheShiftedAnswerOf7December:
    def test_no_job_gets_the_verdict_of_another(self, monkeypatch, capsys):
        jobs = _dec7()
        model = Model(lambda kw, n: _shifted(kw) if n == 1 else _own(kw))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=H45, cv_profile="profile")
        got = _scores(jobs)
        assert got["Werkstudent Nebenjob Grafikdesign, KI-Content & E-Commerce"] == 28     # not 78
        assert got["Working Student ECM AI Integration (f/m/d)"] == 78                      # not 20
        assert got["Internship AI in Mechanical Development"] == 72                         # not 15
        assert got["NextGen Talent Internship - Junior SAP Consulting"] == 15               # not 72
        assert got == {title: score for title, score, _ in DEC7}
        # the seven shifted verdicts were not applied: their jobs were asked again, by themselves
        assert scorer.SCORE_CHECKS["key_mismatch"] == 7
        assert scorer.SCORE_CHECKS["left_out"] == 7
        assert model.titles(2) == [t for t, _, _ in DEC7[2:9]]
        out = capsys.readouterr().out
        assert "the verdict for job 3 (Werkstudent Nebenjob Grafikdesign" in out
        assert "carries the key of job 4 (Working Student ECM AI Integration" in out

    def test_without_a_usable_second_answer_the_shifted_jobs_keep_their_rows(self, monkeypatch, tmp_path):
        jobs = _dec7()
        monkeypatch.setattr(scorer, "client", Model(lambda kw, n: _shifted(kw) if n == 1 else []))
        scored = scorer._score_batch(jobs, model=H45, cv_profile="profile")
        assert [j["title"] for j in scored if _failed(j)] == [t for t, _, _ in DEC7[2:9]]
        assert [_scores(jobs)[t] for t, _, _ in (DEC7[0], DEC7[1], DEC7[9])] == [35, 25, 45]
        # node_persist keeps them for the next run instead of marking them seen
        monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
        monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
        saved, lines = {}, []
        monkeypatch.setattr(main, "save_seen", lambda s: saved.update(s))
        for name in ("save_digested", "_record_shown", "_archive_postings", "_write_audit",
                     "_update_source_registry"):
            monkeypatch.setattr(main, name, lambda *a, **k: None)
        monkeypatch.setattr(main, "load_digested", lambda: {})
        monkeypatch.setattr(main, "_archive_scored", lambda scored, skip_ids=(): None)
        monkeypatch.setattr(main, "_record_run_stats", lambda line: lines.append(line))
        import metrics
        import sweep
        monkeypatch.setattr(metrics, "publish", lambda **kw: None)
        monkeypatch.setattr(sweep, "save", lambda: None)
        main.node_persist({"dry_run": False, "seen": {}, "email_ok": True, "all_jobs": scored, "scored": scored})
        assert not {j["id"] for j in jobs[2:9]} & set(saved)
        assert {j["id"] for j in jobs[2:9]} <= set(json.loads((tmp_path / "score_retry.json").read_text()))
        assert lines[0]["scoring"]["key_mismatch"] >= 7

    @pytest.mark.parametrize("given,applied", [
        (None, False), ("", False), (17, False), ("zzzz", False),
        ("KEY", True), (" key ", True), ('"key"', True), ("Key: key", True), ("[key]", True),
    ])
    def test_the_key_must_be_the_jobs_own(self, monkeypatch, given, applied):
        jobs = [_ad(0)]

        def reply(kw, n):
            entry = {"index": 0, "score": 66, "reason": "Tier 1 match"}
            if given is not None:
                key = _keys(kw)[0]
                entry["key"] = given.replace("key", key).replace("KEY", key.upper()) if isinstance(given, str) \
                    else given
            return [entry] if n == 1 else _own(kw)
        model = Model(reply)
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=H45, cv_profile="profile")
        assert len(model.calls) == (1 if applied else 2)
        assert scorer.SCORE_CHECKS["key_mismatch"] == (0 if applied else 1)
        assert jobs[0]["score"] == (66 if applied else 70)

    def test_a_key_of_another_job_at_the_right_place_is_still_not_applied(self, monkeypatch):
        # Two verdicts that swapped their keys: neither is applied, both jobs are asked again.
        jobs = [_ad(0), _ad(1), _ad(2)]

        def reply(kw, n):
            if n == 1:
                return [_entry(kw, 0, 1), _entry(kw, 1, 0), _entry(kw, 2)]
            return [dict(_entry(kw, i), score=60 + i) for i in range(len(_titles(kw)))]
        model = Model(reply)
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=H45, cv_profile="profile")
        assert model.titles(2) == [jobs[0]["title"], jobs[1]["title"]]
        assert [j["score"] for j in jobs] == [60, 61, 70]

    def test_an_answer_whose_keys_all_miss_counts_as_unusable_and_is_asked_again(self, monkeypatch):
        jobs = [_ad(i) for i in range(4)]
        model = Model(lambda kw, n: [dict(e, key="q7q7") for e in _own(kw)] if n == 1 else _own(kw))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=H45, cv_profile="profile")
        assert len(model.calls) == 2 and all(j["score"] == 70 for j in jobs)
        assert scorer.SCORE_CHECKS["key_mismatch"] == 4


# -- 4. every route -----------------------------------------------------------------------------------
class TestEveryRoute:
    def test_the_batch_route(self, monkeypatch):
        jobs = _dec7()
        fake = BatchModel(_shifted, lambda kw, n: _own(kw))
        monkeypatch.setattr(scorer, "client", fake)
        assert scorer._score_groups_via_batch_api([(jobs, H45, "profile")]) is True
        assert _scores(jobs) == {title: score for title, score, _ in DEC7}
        assert fake.titles(1) == [t for t, _, _ in DEC7[2:9]]       # the left-out jobs, asked directly
        assert scorer.SCORE_CHECKS["key_mismatch"] == 7

    def test_a_batch_entry_whose_keys_all_miss_is_scored_directly(self, monkeypatch):
        jobs = [_ad(i) for i in range(3)]
        fake = BatchModel(lambda params: [dict(e, key="q7q7") for e in _own(params)], lambda kw, n: _own(kw))
        monkeypatch.setattr(scorer, "client", fake)
        assert scorer._score_groups_via_batch_api([(jobs, H45, "profile")]) is True
        assert len(fake.calls) == 1 and all(j["score"] == 70 for j in jobs)

    def test_halves_carry_the_keys_of_their_own_jobs(self, monkeypatch):
        jobs = _dec7()

        def reply(kw, n):
            if len(_titles(kw)) > 5:
                return _answer(_own(kw), stop="max_tokens")        # cut off: asked in halves
            return _own(kw)
        model = Model(reply)
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=H45, cv_profile="profile")
        whole = scorer._job_keys(jobs)
        first_half, second_half = model.calls[2], model.calls[3]
        assert _keys(first_half) == whole[:5] and _keys(second_half) == whole[5:]
        assert _scores(jobs) == {title: score for title, score, _ in DEC7}

    def test_a_half_answered_with_the_keys_of_the_other_half_is_not_applied(self, monkeypatch):
        jobs = _dec7()
        other = {}

        def reply(kw, n):
            if len(_titles(kw)) > 5:
                return _answer(_own(kw), stop="max_tokens")
            if n == 3:                                              # the first half, with the second's keys
                other["keys"] = scorer._job_keys(jobs[5:])
                return [dict(e, key=other["keys"][e["index"]]) for e in _own(kw)]
            return _own(kw)
        model = Model(reply)
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=H45, cv_profile="profile")
        assert scorer.SCORE_CHECKS["key_mismatch"] == 5
        assert _scores(jobs) == {title: score for title, score, _ in DEC7}   # asked again and answered

    def test_the_refusal_fallback_answer_is_read_the_same_way(self, monkeypatch):
        monkeypatch.setattr(scorer, "SCORER_FALLBACK_MODEL", H45)
        jobs = _dec7()

        def reply(kw, n):
            if kw["model"] == S55 and n == 1:
                return _refusal()
            if kw["model"] == H45:
                return _shifted(kw)                                 # the fallback shifts its answer
            return _own(kw)
        model = Model(reply)
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=S55, cv_profile="profile")
        assert [c["model"] for c in model.calls] == [S55, H45, S55]
        assert _keys(model.calls[1]) == _keys(model.calls[0])       # the same keys on the fallback model
        assert _scores(jobs) == {title: score for title, score, _ in DEC7}
        assert {j["_scored_by"] for j in jobs[2:9]} == {S55} and {j["_scored_by"] for j in jobs[:2]} == {H45}

    @pytest.mark.parametrize("model_name", [H45, H55, S55])
    def test_every_model_of_the_switch(self, monkeypatch, model_name):
        monkeypatch.setattr(scorer, "HAIKU_MODEL", model_name)
        monkeypatch.setattr(scorer, "SCORE_MAX_TOKENS", 16000 if model_name != H45 else 4096)
        jobs = _dec7()
        model = Model(lambda kw, n: _shifted(kw) if n == 1 else _own(kw))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=model_name, cv_profile="profile")
        assert {c["model"] for c in model.calls} == {model_name}
        assert all(c["output_config"]["format"]["schema"] is scorer._SCORE_SCHEMA for c in model.calls)
        assert _scores(jobs) == {title: score for title, score, _ in DEC7}

    def test_an_answer_that_comes_as_text(self, monkeypatch):
        # Answers outside the structured format (a fenced or bare JSON text) are checked alike.
        jobs = _dec7()
        model = Model(lambda kw, n: _answer(_shifted(kw), fence=True) if n == 1 else _answer(_own(kw), fence=True))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=H45, cv_profile="profile")
        assert _scores(jobs) == {title: score for title, score, _ in DEC7}
        bare = [_ad(0)]
        k = scorer._job_keys(bare)[0]
        assert scorer._apply_scores(bare, json.dumps([{"key": k, "index": 0, "score": 61, "reason": "r"}])) == {0}
        assert scorer._apply_scores(bare, json.dumps([{"key": "q7q7", "index": 0, "score": 9, "reason": "r"}])) == set()
        assert bare[0]["score"] == 61

    def test_a_whole_run_through_score_jobs(self, monkeypatch):
        jobs = _dec7()
        model = Model(lambda kw, n: _shifted(kw) if n == 1 else _own(kw))
        monkeypatch.setattr(scorer, "client", model)
        scorer.score_jobs(jobs)                                     # shuffles the group: keys go with jobs
        assert _scores(jobs) == {title: score for title, score, _ in DEC7}


# -- 5. counted and logged --------------------------------------------------------------------------
class TestCountedAndLogged:
    def test_score_jobs_starts_the_count_at_zero(self, monkeypatch):
        scorer.SCORE_CHECKS["key_mismatch"] = 5
        monkeypatch.setattr(scorer, "client", Model(lambda kw, n: _own(kw)))
        scorer.score_jobs([_ad(0)])
        assert scorer.SCORE_CHECKS["key_mismatch"] == 0

    def test_the_log_names_the_jobs_never_their_text(self, monkeypatch, capsys):
        jobs = [_ad(0, "Werkstudent Data Science A"), _ad(1, "Werkstudent Data Science B")]
        model = Model(lambda kw, n: [_entry(kw, 0, 1), {"index": 1, "score": 50, "reason": "r"}]
                      if n == 1 else _own(kw))
        monkeypatch.setattr(scorer, "client", model)
        scorer._score_batch(jobs, model=H45, cv_profile="profile")
        out = capsys.readouterr().out
        assert ("the verdict for job 0 (Werkstudent Data Science A) carries the key of job 1 "
                "(Werkstudent Data Science B): not applied") in out
        assert "the verdict for job 1 (Werkstudent Data Science B) carries no key" in out
        assert "Python, SQL and pandas" not in out


# -- 6. the switch --------------------------------------------------------------------------------------
class TestTheSwitch:
    @pytest.fixture
    def keys_off(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SCORE_KEYS", "off")
        importlib.reload(scorer)
        yield scorer
        monkeypatch.delenv("JOBHUNTER_SCORE_KEYS", raising=False)
        importlib.reload(scorer)

    def test_off_gives_back_the_request_of_before(self, keys_off):
        sc = keys_off
        item = sc._SCORE_SCHEMA["properties"]["scores"]["items"]
        assert "key" not in item["properties"] and item["required"] == ["index", "score", "reason"]
        prompt = sc._build_prompt([_ad(0)])
        assert "Key:" not in prompt and '"key"' not in prompt
        assert ('Each entry MUST have: {"index": N, "score": 0-100, "reason": "ONE concrete sentence: '
                'identify the cap that applied OR the tier match, and the single biggest factor."}'
                in sc._system_prompt("profile"))

    def test_off_reads_the_answer_by_its_index_alone(self, keys_off, monkeypatch):
        sc = keys_off
        jobs = [_ad(0)]
        monkeypatch.setattr(sc, "client", Model(lambda kw, n: [{"index": 0, "score": 64, "reason": "r"}]))
        sc._score_batch(jobs, cv_profile="profile")
        assert jobs[0]["score"] == 64 and sc.SCORE_CHECKS["key_mismatch"] == 0
