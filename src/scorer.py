"""
scorer.py - uses Claude to score each job against the candidate's CV profile.

Pipeline:
  1. _hard_disqualify()  - regex pre-screen, sets score=0, skips Claude API call
  2. _score_batch()      - Claude Haiku scores the remaining jobs in batches of 10
"""

import hashlib
import json
import os
import re
import time

import anthropic

from config import CV_PROFILE, CV_PROFILE_AI, CV_PROFILE_ML, CV_PROFILE_DS, SCORER_PROMPT_CONTEXT, CANDIDATE_FACTS
import evidence

# The client is built on first use, not at import time. On Lambda the API key
# arrives from Parameter Store during startup, which happens after imports -
# building the client here would crash the function in its init phase with a
# bare KeyError, before any of our own error handling could report why. Tests
# and callers may still assign `scorer.client` directly to inject a fake.
client = None


# -- Token accounting ---------------------------------------------------------
# Cost per run was previously an estimate quoted from memory. The API reports
# exact usage on every response, so the pipeline now measures what it spent
# instead - the same "measure, don't estimate" discipline that decided Fargate
# over Lambda.
TOKEN_USAGE: dict = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
                     "cache_write_1h": 0, "by_model": {}, "batched": False}

# USD per million tokens. Multipliers on the input rate: cache read 0.1x,
# cache write 1.25x for the default 5-minute TTL and 2x for the 1-hour TTL
# (the batch path uses 1h). The Message Batches API bills everything at 50%.
# 2026-12-04: Claude Haiku 5.5 has two rate cards, chosen per request by the
# length of its prompt (uncached input, cache reads and cache writes together):
# 100,000 tokens or fewer, and more. The multipliers are the same on both. At
# the default 5,000 characters per ad a request stays under 45,000 tokens; ten
# long page texts with JOBHUNTER_SNIPPET_CHARS near its top of 20,000 can pass
# the step, so _record_usage prices each request on its own card.
# Claude Sonnet 5.5 (2026-12-04, when it is the scoring model): 2 / 10 USD on
# one card, cache writes at the usual 1.25x and 2x ($2.50 and $4), but cache
# reads at $0.10 per million, 0.05 of the input price ("cache_read" below
# overrides the 0.1x multiplier for that model only).
_PRICES = {
    "claude-haiku-4-5-20251001": {"in": 1.00, "out": 5.00},
    "claude-haiku-5-5": {"in": 0.10, "out": 0.50},
    "claude-haiku-5-5|long": {"in": 0.50, "out": 2.50},
    "claude-sonnet-5-5": {"in": 2.00, "out": 10.00, "cache_read": 0.10},
}
_LONG_PROMPT_FROM = {"claude-haiku-5-5": 100_000}    # a longer prompt is billed on the "|long" card
_DEFAULT_PRICE = {"in": 3.00, "out": 15.00}
_CACHE_READ_MULT = 0.10
_CACHE_WRITE_5M_MULT = 1.25
_CACHE_WRITE_1H_MULT = 2.00
_BATCH_DISCOUNT = 0.5


def _cache_write_1h_tokens(usage, cache_write: int, batched: bool) -> int:
    """How many of the cache-write tokens used the 1-hour TTL. The API reports
    the split under usage.cache_creation; when it is absent, fall back to what
    this code requests: 1h on the batch path, 5m on the sync path."""
    cc = getattr(usage, "cache_creation", None)
    if cc is not None:
        v = (cc.get("ephemeral_1h_input_tokens") if isinstance(cc, dict)
             else getattr(cc, "ephemeral_1h_input_tokens", None))
        if v is not None:
            try:
                return min(cache_write, int(v or 0))
            except Exception:
                pass
    return cache_write if batched else 0


def _record_usage(model: str, usage, batched: bool = False) -> None:
    """Accumulate token usage from a Messages API response. Never raises: cost
    telemetry must not be able to break a scoring run.

    Batched and synchronous calls are kept in SEPARATE buckets. They used to
    share one bucket per model with a sticky "batched" flag, so the 50%
    discount was applied to synchronous fallback calls as well, and every
    cache write was priced at the 5-minute rate although the batch path
    requests the 1-hour TTL."""
    try:
        if usage is None:
            return
        i = int(getattr(usage, "input_tokens", 0) or 0)
        o = int(getattr(usage, "output_tokens", 0) or 0)
        cr = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        cw = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        cw1h = _cache_write_1h_tokens(usage, cw, batched)
        if i + cr + cw > _LONG_PROMPT_FROM.get(model, float("inf")):
            model = f"{model}|long"         # this request's rate card (2026-12-04)
        TOKEN_USAGE["input"] += i
        TOKEN_USAGE["output"] += o
        TOKEN_USAGE["cache_read"] += cr
        TOKEN_USAGE["cache_write"] += cw
        TOKEN_USAGE["cache_write_1h"] += cw1h
        TOKEN_USAGE["batched"] = TOKEN_USAGE["batched"] or batched
        key = f"{model}|batch" if batched else model
        m = TOKEN_USAGE["by_model"].setdefault(
            key, {"model": model, "in": 0, "out": 0, "cache_read": 0,
                  "cache_write": 0, "cache_write_1h": 0, "batched": batched})
        m["in"] += i; m["out"] += o; m["cache_read"] += cr
        m["cache_write"] += cw; m["cache_write_1h"] += cw1h
    except Exception:
        pass


def estimated_cost_usd() -> float:
    """Cost of this run from measured token counts, in USD."""
    total = 0.0
    for key, u in TOKEN_USAGE["by_model"].items():
        p = _PRICES.get(u.get("model") or key.split("|")[0], _DEFAULT_PRICE)
        discount = _BATCH_DISCOUNT if u.get("batched") else 1.0
        w1h = int(u.get("cache_write_1h", 0) or 0)
        w5m = max(0, int(u.get("cache_write", 0) or 0) - w1h)
        total += (u["in"] / 1e6) * p["in"] * discount
        total += (u["out"] / 1e6) * p["out"] * discount
        total += (u["cache_read"] / 1e6) * p.get("cache_read", p["in"] * _CACHE_READ_MULT) * discount
        total += (w5m / 1e6) * p["in"] * _CACHE_WRITE_5M_MULT * discount
        total += (w1h / 1e6) * p["in"] * _CACHE_WRITE_1H_MULT * discount
    return round(total, 4)


def _client():
    global client
    if client is None:
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY is not set. On AWS it should come from SSM "
                "Parameter Store (JOBHUNTER_SSM_PREFIX); locally, export it."
            )
        client = anthropic.Anthropic(api_key=key)
    return client

# -- Per-track CV routing ------------------------------------------------------
# Each job is classified into a track and scored against the CV framed for that
# track, so a Data Scientist job is judged against the DS-framed CV (statistics,
# experimentation, analytics) rather than the AI-framed one. This is what lifts
# DS/ML scores instead of every role reading as "a stretch for an AI person".
# Data-Analyst jobs use the DS profile (closest data framing); unknown → AI.
_TRACK_PROFILES = {"AI": CV_PROFILE_AI, "ML": CV_PROFILE_ML,
                   "DS": CV_PROFILE_DS, "DA": CV_PROFILE_DS}


def _classify_track(j: dict) -> str:
    """Lightweight keyword classifier → 'AI' | 'ML' | 'DS' | 'DA'. Title-weighted."""
    t = (j.get("title") or "").lower()
    d = (j.get("description") or "").lower()[:600]
    blob = f"{t} {t} {d}"  # title double-weighted

    def has(*kw):
        return any(k in blob for k in kw)

    # Order matters: most-specific first.
    if has("data analyst", "business intelligence", " bi ", "bi analyst",
           "analytics engineer", "reporting analyst", "business analyst",
           "power bi", "tableau", "dashboards"):
        return "DA"
    if has("data scientist", "data science", "quantitative analyst",
           "statistician", "experimentation", "a/b test", "causal"):
        return "DS"
    if has("machine learning", "ml engineer", "mlops", "ml ops",
           "deep learning", "computer vision", " nlp", "nlp ",
           "applied scientist", "research engineer", "pytorch", "tensorflow"):
        return "ML"
    if has(" ai ", "ai engineer", "llm", "genai", "generative ai",
           "ai agent", "agentic", "rag", "prompt", "gpt", "conversational ai"):
        return "AI"
    # Fall back on broad data vs AI hints, else AI (broadest current focus).
    if has("sql", "analytics", "reporting", "data "):
        return "DS"
    return "AI"

def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    """A whole-number setting from the environment, held within lo..hi. A value
    that is not a number falls back to the default: a typo in the task
    definition must not stop a run."""
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        print(f"  [Scorer] {name} is not a whole number: using {default}")
        value = default
    return max(lo, min(hi, value))


def _env_choice(name: str, default: str, allowed: tuple) -> str:
    """A setting from the environment that must be one of `allowed` (2026-12-04).
    Empty means the default (the calibration workflow passes an input left
    empty that way). An unknown value is reported and falls back to the
    default, as in _env_int: a typo must not leave a run's jobs without a score."""
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw not in allowed:
        print(f"  [Scorer] {name}={raw!r} is not one of {', '.join(allowed)}: using {default}")
        return default
    return raw


# -- The scoring model (2026-12-04) --------------------------------------------
# JOBHUNTER_SCORER_MODEL chooses the model that scores the ads. The default is
# Claude Haiku 4.5, with its request exactly as before: no thinking field, no
# effort, 4,096 tokens of room. The owner's decision of 4 December 2026: in the
# calibration runs Claude Haiku 5.5 scored a wanted junior job too low in some
# runs, so the proven model stays the default; until 13 December the two-hourly
# schedule passes claude-sonnet-5-5 (with JOBHUNTER_SCORER_EFFORT=medium), and
# the usual schedules after it score with the default again. Claude Haiku 5.5
# (0.10 / 0.50 USD per million tokens against 1 / 5) stays a choice. The
# application kit asks the same model (application_kit.py).
HAIKU_45_MODEL = "claude-haiku-4-5-20251001"
HAIKU_55_MODEL = "claude-haiku-5-5"
# Claude Sonnet 5.5 can score as well (2026-12-04), with the request of Claude
# Haiku 5.5: adaptive thinking, the effort switch, the answer read from its text
# blocks and a declined group asked once on the fallback model. Two things
# differ, both from its migration notes: thinking switched off is sent as
# "between_tools" (its "disabled" is refused with a 400), and its cache reads
# cost 0.05 of the input price, not 0.1 (_PRICES).
SONNET_55_MODEL = "claude-sonnet-5-5"
_EFFORT_MODELS = (HAIKU_55_MODEL, SONNET_55_MODEL)    # think adaptively and take an effort level
# The name stays HAIKU_MODEL: main.py and calibrate.py import it as the scoring model.
HAIKU_MODEL = _env_choice("JOBHUNTER_SCORER_MODEL", HAIKU_45_MODEL,
                          (HAIKU_45_MODEL, HAIKU_55_MODEL, SONNET_55_MODEL))
# Thinking and effort on Claude Haiku 5.5, which thinks adaptively unless told
# otherwise. Where Haiku 4.5 ran without thinking, the docs advise leaving
# thinking adaptive and choosing a lower effort rather than switching it off:
# the model then thinks little and skips thinking on easy groups. "low" is
# their level for simple, high-volume requests and for their own examples of
# classification on this model, and it stays closest to the thinking-free
# judging that the prompt and the golden set were tuned on. The calibration
# workflow compares the levels ("medium" is the model's own default). Neither
# field goes to Claude Haiku 4.5, which rejects effort. Both switches apply to
# Claude Sonnet 5.5 too, whose notes name "low" for classification as well.
SCORER_THINKING = _env_choice("JOBHUNTER_SCORER_THINKING", "adaptive", ("adaptive", "disabled"))
SCORER_EFFORT = _env_choice("JOBHUNTER_SCORER_EFFORT", "low", ("low", "medium", "high", "xhigh", "max"))
# Claude Haiku 5.5 runs safety classifiers that can decline a request
# (stop_reason "refusal", new against Haiku 4.5), and the API has no fallback
# of its own for this model. A declined group is asked once on this model
# (_score_group); "off" for none.
SCORER_FALLBACK_MODEL = _env_choice("JOBHUNTER_SCORER_FALLBACK_MODEL", HAIKU_45_MODEL,
                                    (HAIKU_45_MODEL, HAIKU_55_MODEL, "off"))


BATCH_SIZE = 10

# Room for the answer to one group of BATCH_SIZE ads (2026-12-01). At 1,500
# tokens six answers were cut off in four runs from 25 to 29 November
# ("Unterminated string" near character 4,900 to 5,800): ten verdicts with
# reason, missing_keywords and cv_hint can need more. The longest reasons run
# to about 800 characters, so ten full verdicts come to about 12,000
# characters, some 3,500 tokens. Only the tokens written are billed.
# 2026-12-04: on Claude Haiku 5.5 thinking counts toward this limit and the
# same text counts as about 30% more tokens (some 4,600 for ten full
# verdicts), so the default there is 16,000, the most a request that is not
# streamed should ask for. The same holds for Claude Sonnet 5.5 (its tokens
# count like Claude Sonnet 5's, also about 30% more than Haiku 4.5's). Claude
# Haiku 4.5 keeps 4,096.
SCORE_MAX_TOKENS = _env_int("JOBHUNTER_SCORE_MAX_TOKENS",
                            16000 if HAIKU_MODEL in _EFFORT_MODELS else 4096, 1000, 16000)

# Mean Haiku score per batch from the last run - a drift signal for
# run_stats.jsonl. If batch means trend up or down over weeks with a stable
# job mix, the judge is drifting, not the market.
SCORE_BATCH_MEANS: list = []

# What went wrong or was corrected while scoring, for run_stats.jsonl
# (main.node_persist, key "scoring"; 2026-12-01). score_jobs sets them to 0.
#   unscored      jobs left without a score at the end (node_persist retries them)
#   left_out      jobs a usable answer left out, counted each time (asked again)
#   cut_off       answers that stopped at SCORE_MAX_TOKENS
#   asked_again   extra requests for halves of a group or for left-out jobs
#   capped        scores lowered to the cap the model named in its answer
#                 (by default since 2026-12-02 only when its reason says that cap applied)
#   cap_mismatch  reasons saying a cap applied below the score, with no cap field (kept)
#   cap_ignored   cap fields outside the prompt's caps (not applied)
# 2026-12-02 (_check_cap):
#   cap_refused       caps not applied for their kind: a place in Germany, or
#                     German with no German demand above the candidate's level
#                     (since 2026-12-28 also three kinds on student jobs, _student_cap_refused)
#   cap_refused_kept  of those, the score stayed: the answer gave no higher
#                     score without the cap
#   cap_no_kind       caps applied although the answer named no kind of the list
#   cap_unconfirmed   cap fields below the score whose reason does not say that
#                     cap applied (kept)
# 2026-12-09 (_apply_scores, _job_keys):
#   key_mismatch      verdicts not applied because their key was missing or was
#                     not the key of the job at their index (the job is asked again)
#   cap_quote_kept    German caps kept although the German check finds no demand:
#                     the reason quotes a German level above the candidate's that
#                     the ad states too (_quoted_german_level)
SCORE_CHECKS: dict = {"unscored": 0, "left_out": 0, "cut_off": 0, "asked_again": 0,
                      "capped": 0, "cap_mismatch": 0, "cap_ignored": 0,
                      "cap_refused": 0, "cap_refused_kept": 0, "cap_no_kind": 0,
                      "cap_unconfirmed": 0, "key_mismatch": 0, "cap_quote_kept": 0}

# Two-stage scoring (budget mode):
#   Stage 2 - Haiku scores everything that survives the pre-screen (cheap bulk)
#   Stage 3 - Sonnet re-scores only the finalists Haiku rates >= the floor,
#             replacing their scores/reasons with sharper judgments.
# HAIKU_MODEL, the model of stage 2, is chosen above with its switches (2026-12-04).
# Sonnet 5: better than Sonnet 4.6 AND cheaper (intro $2/$10 per MTok through
# 2026-08-31, then $3/$15 - never more than 4.6 cost). Sonnet 5 runs adaptive
# thinking by default, so scoring calls explicitly disable it (see
# _thinking_kwargs) to keep behaviour and cost flat.
SONNET_MODEL = "claude-sonnet-5"
SONNET_RESCORE_FLOOR = 50

# -- T3 cost controls ---------------------------------------------------------
# Message Batches API: 50% off ALL tokens; used when there's enough volume to
# be worth the polling latency (a cron pipeline doesn't care about minutes).
# Prompt caching: cache_control on the per-track system prompt - batches of
# the same track share the prompt, so repeats bill at ~0.1x.
# Structured outputs: output_config guarantees valid JSON - no more losing a
# batch of jobs to a malformed reply.
_BATCH_API_MIN_JOBS = 30      # below this, sync calls are simpler and fine
_BATCH_POLL_SECONDS = 20
# How long to wait on the batch queue before cancelling stragglers and scoring
# them synchronously.
#
# Anthropic's queue is genuinely variable: 1.8 min one evening, 30.6 min the
# next morning, for the same workload. The expensive outcome is falling back to
# sync, because those tokens bill at FULL price - one run cost $0.22 instead of
# the usual $0.07 that way. Waiting costs almost nothing by comparison: the
# Fargate task is idle-polling, roughly a cent an hour.
#
# So the timeout is deliberately generous. It exists only as a backstop against
# a batch that never returns, not as a latency control. A timeout also now
# KEEPS whatever finished, so the worst case degrades gradually instead of
# discarding the whole batch.
_BATCH_TIMEOUT_SECONDS = int(os.environ.get("BATCH_TIMEOUT_SECONDS", "5400"))  # 90 min

# What a cap is about, as the answer names it in "cap_kind" (2026-12-02). In
# the week to 1 December 2026 the model held a German city against 14 ads in
# scope although the filters decide the place before it sees an ad. The code
# reads the kind and does not apply two of them (_cap_refused_why): "place"
# never, and "german" when the German check finds no demand above the candidate's level.
# A role outside Germany is "work_authorization", which is applied.
_CAP_KINDS = ("work_authorization", "employment_form", "german", "experience", "seniority", "degree",
              "domain", "research", "stack", "off_target", "place", "other")
_CAP_KIND_LIST = ", ".join(_CAP_KINDS)          # as the OUTPUT FORMAT of the prompt names them

# Every verdict repeats the key of the job it judges, as its first field
# (2026-12-09, _job_keys). JOBHUNTER_SCORE_KEYS=off restores the request and
# the reading of before: no keys, the index alone.
SCORE_KEYS = os.environ.get("JOBHUNTER_SCORE_KEYS", "on").strip().lower() != "off"

_SCORE_SCHEMA = {
    "type": "object",
    "properties": {
        "scores": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    **({"key": {"type": "string"}} if SCORE_KEYS else {}),
                    "index": {"type": "integer"},
                    "score": {"type": "integer"},
                    "reason": {"type": "string"},
                    "missing_keywords": {"type": "array", "items": {"type": "string"}},
                    "cv_hint": {"type": "string"},
                    # The lowest hard cap that applied, left out when none did
                    # (2026-12-01): _check_cap holds the score to it when the
                    # reason says it applied too (2026-12-02).
                    "cap": {"type": "integer"},
                    # What that cap is about, and the score without it
                    # (2026-12-02): _check_cap does not apply a place cap, nor
                    # a German cap without a German demand, and uses this score.
                    "cap_kind": {"type": "string", "enum": list(_CAP_KINDS)},
                    "uncapped_score": {"type": "integer"},
                },
                "required": (["key"] if SCORE_KEYS else []) + ["index", "score", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["scores"],
    "additionalProperties": False,
}
_OUTPUT_CONFIG = {"format": {"type": "json_schema", "schema": _SCORE_SCHEMA}}


def _system_blocks(cv_profile: str, long_ttl: bool = False) -> list[dict]:
    """System prompt as a cacheable block. Batch entries use the 1h TTL (they
    may process over a longer window); sync calls use the default 5m."""
    cc = {"type": "ephemeral"}
    if long_ttl:
        cc["ttl"] = "1h"
    return [{"type": "text", "text": _system_prompt(cv_profile), "cache_control": cc}]


def _thinking_kwargs(model: str) -> dict:
    # Sonnet 5 defaults to adaptive thinking when the field is omitted; scoring
    # is a structured judgment task where thinking spend buys little - disable
    # explicitly. Haiku 4.5 (older API generation) is thinking-off by default.
    # 2026-12-04: Claude Haiku 5.5 gets the field as JOBHUNTER_SCORER_THINKING
    # says, the same on every request of a run: thinking and effort are part of
    # the prompt cache's key, so they must not vary between groups or tracks.
    if model == SONNET_MODEL:
        return {"thinking": {"type": "disabled"}}
    if model == HAIKU_55_MODEL:
        return {"thinking": {"type": SCORER_THINKING}}
    if model == SONNET_55_MODEL:
        # "disabled" is a 400 on Claude Sonnet 5.5; its lowest setting is
        # "between_tools", no thinking before the answer (scoring calls no
        # tool). Only this model accepts that value: the fallback model gets
        # the request of its own model, never this field.
        return {"thinking": {"type": "between_tools" if SCORER_THINKING == "disabled" else SCORER_THINKING}}
    return {}


def _effort(model: str):
    """The effort a scoring request to `model` names (2026-12-04), or None for
    a model that takes no effort. Thinking switched off above effort high is
    refused with a 400 on both models that take one, which would leave every
    job of a run without a score: effort is held at high then."""
    if model not in _EFFORT_MODELS:
        return None
    if SCORER_THINKING == "disabled" and SCORER_EFFORT in ("xhigh", "max"):
        return "high"
    return SCORER_EFFORT


def _output_config(model: str, base: dict | None = None) -> dict:
    """output_config of a request (2026-12-04): `base` (the answer schema of
    scoring by default) plus the effort on the models that take one
    (structured outputs carry over to them, thinking or not). Other models get
    the base object as it is."""
    base = _OUTPUT_CONFIG if base is None else base
    effort = _effort(model)
    return base if effort is None else {**base, "effort": effort}


def scoring_settings(model: str = "") -> str:
    """The scoring model and its settings in one line, for the log of a run and
    of a calibration run (2026-12-04)."""
    model = model or HAIKU_MODEL
    if model in _EFFORT_MODELS:
        text = f"{model} (thinking {_thinking_kwargs(model)['thinking']['type']}, effort {_effort(model)})"
    else:
        text = f"{model} (no thinking field, no effort)"
    fallback = _fallback_model(model)
    return text + (f"; a declined group is asked once on {fallback}" if fallback else "")

# -- Hard disqualifiers - checked BEFORE any Claude API call -------------------
# These patterns catch clear mismatches and set score=0 without spending tokens.

# Numeric year patterns (3, 4, … years)
# Allows ANY 0-3 word qualifier between "of" and "experience" - catches
# "industry experience", "hands-on experience", "relevant practical experience",
# "applicable professional experience", etc.
# Also catches: "with 3+ years", "demonstrated 3 years", "proven 3+ years",
# "successful 5 years" - common phrasings in job descriptions.
# The (?<![--\d]) lookbehinds stop the UPPER bound of a range from matching:
# "2-3 years experience" must read as a 2-year ask (within target), not as
# "3 years" - this false-positive was caught by the golden calibration set.
_RE_EXP_NUM = re.compile(
    '\\b(?<![-\u2013\\d])([3-9]|\\d{2})\\+?\\s*years?\\s+(?:of\\s+)?(?:[\\w-]+\\s+){0,3}experience'
    '|\\b(?<![-\u2013\\d])([3-9]|\\d{2})\\+?\\s*years?\\s+experience'
    r"|\bminimum\s*(of\s+)?([3-9]|\d{2})\s*\+?\s*years?"
    r"|\bat\s+least\s+([3-9]|\d{2})\+?\s*years?"
    '|\\b([3-9]|\\d{2})\\s*[-\u2013]\\s*\\d+\\s*years?\\s+(?:of\\s+)?(?:[\\w-]+\\s+){0,3}experience'
    '|\\b(?<![-\u2013\\d])([3-9]|\\d{2})\\+\\s*years?'
    r"|\bexperience\s*:?\s*([3-9]|\d{2})\+?\s*years?"
    # NEW: "with [optional adjective] N+ years" - e.g.
    #   "with 3+ years", "with proven 3 years", "with strong 5+ years"
    r"|\bwith\s+(?:[\w-]+\s+){0,2}([3-9]|\d{2})\+?\s*years?"
    # NEW: "demonstrated|proven|successful N+ years"
    r"|\b(?:demonstrated|proven|successful|track\s+record\s+of)\s+(?:[\w-]+\s+){0,2}([3-9]|\d{2})\+?\s*years?",
    re.IGNORECASE,
)

# Written-out year patterns ("three years", "minimum three (3) years", etc.)
_RE_EXP_TEXT = re.compile(
    r"\b(three|four|five|six|seven|eight|nine|ten)\s+(?:or\s+more\s+)?"
    r"(?:\(\s*\d+\s*\)\s+)?years?\s+(?:of\s+)?(?:[\w-]+\s+){0,3}experience"
    r"|\b(minimum|at\s+least)\s+(of\s+)?(three|four|five|six|seven|eight|nine|ten)"
    r"(\s*\(\s*\d+\s*\))?\s+years?"
    r"|\bsenior.?level\s+experience\s+required",
    re.IGNORECASE,
)

# Master's-required signals - a COMPLETED Master's/PhD only.
# Used in concert with _RE_BACHELOR_OK and _RE_ENROLLED_CONTEXT below.
#
# This regex used to also catch student-status phrasing ("currently enrolled
# in a Master's programme", "Master's student", "must be enrolled at a
# university") because those marked Werkstudent ads the candidate was ineligible
# for. Since the pivot the candidate IS an enrolled Master's student, so that
# phrasing describes the target situation exactly and disqualifying on it would
# drop every single target role. Only completed-degree demands remain.
_RE_MASTERS_REQ = re.compile(
    r"(?:"
    r"master(?:'s)?\s+degree\s+(?:is\s+)?required"
    r"|must\s+have\s+a\s+master"
    r"|requires\s+a\s+master"
    r"|completed\s+master"
    r"|master\s+of\s+science\s+in\b"
    r"|masterabschluss\s+erforderlich"
    r"|abgeschlossenes\s+masterstudium"
    r")",
    re.IGNORECASE,
)

# Student-status framing. Its presence means the ad is describing WHO may
# apply (an enrolled student), not demanding a finished degree, so the
# Master's disqualifier must stand down.
_RE_ENROLLED_CONTEXT = re.compile(
    r"enrolled|immatrikuliert|eingeschrieben|matriculated|student\s+status"
    r"|pursuing\s+(?:an?\s+|your\s+|their\s+|the\s+)?(?:[\w'-]+\s+){0,2}(?:master|bachelor|degree|ph\.?\s?d|m\.?\s?sc|studies)"
    r"|enrol+ment\s+(?:in|at)\s+(?:an?\s+|the\s+)?(?:[\w'-]+\s+){0,3}(?:master|bachelor|degree|university)"
    r"|working\s+towards?\s+(?:an?\s+|your\s+|their\s+)?(?:[\w'-]+\s+){0,2}(?:master|bachelor|degree|ph\.?\s?d|m\.?\s?sc)"
    r"|master'?s?\s+student|masterstudent"
    r"|werkstudent|working\s+student|studentische|studierende|studying\s+at"
    r"|bachelor(?:'s)?\s+or\s+master|bachelor-\s*oder\s+master",
    re.IGNORECASE,
)
_RE_MASTERS_CONTEXT = re.compile(
    r"(minimum|required|essential)\s+qualifications?[\s\S]{0,300}?\bmaster"
    r"|requirements?\s*:[\s\S]{0,300}?\bmaster\s+degree",
    re.IGNORECASE,
)
_RE_BACHELOR_OK = re.compile(
    r"\b(bachelor|b\.sc\b|\bbsc\b|undergraduate|or\s+equivalent|or\s+related\s+degree|ba/bs)\b",
    re.IGNORECASE,
)

# Senior / Lead title - catches any slip-throughs from main.py filter.
# Uses [a-z] lookbehind/lookahead (NOT \b which considers "_" a word char) so
# titles like "Senior_AI_Engineer" (LinkedIn slug), "Senior-Engineer",
# "(Senior)", "AI Engineer, Senior" all match.
_RE_SENIOR_TITLE = re.compile(
    r"(?<![a-z])"
    r"(expert|senior|sr\.?|lead|principal|staff|"
    r"head[\s_\-]of|director|vice[\s_\-]president|\bvp\b|"
    r"chief|architect|"
    r"engineer[\s_\-]+(ii|iii|iv|v)|"
    r"manager|leiter|leiterin|bereichsleiter)"
    r"(?![a-z])",
    re.IGNORECASE,
)

# Non-Python primary language signals in the JOB TITLE
_RE_NONPY_TITLE = re.compile(
    r"\b("
    r"golang|go\s+(developer|engineer|backend|programmer)|"
    r"rust\s+(developer|engineer|programmer)|"
    r"java\s+(developer|engineer|backend|programmer)|"   # NOT javascript
    r"c\+\+\s*(developer|engineer|programmer|specialist)|"
    r"embedded\s+c\b|"
    r"\.net\s+(developer|engineer|programmer)|"
    r"scala\s+(developer|engineer)|"
    r"kotlin\s+(developer|engineer)"
    r")\b",
    re.IGNORECASE,
)

# Non-Python keywords that appear anywhere (description), paired with absence of Python
_NONPY_DESC_SIGNALS = ("golang", "typescript developer", "typescript engineer",
                        "rust developer", "rust engineer")

# Wrong domain - completely different field
_RE_BAD_DOMAIN = re.compile(
    r"\b("
    r"embedded\s+systems?|tinyml|tiny\s*ml|fpga|microcontroller|"
    r"firmware\s+(developer|engineer)|vhdl|verilog|"
    r"hardware\s+(developer|engineer|design)|"
    r"biomedical\s+(engineer|scientist)|medical\s+device|"
    r"clinical\s+trial|histopath|patholog|radiology|oncolog|"
    r"laboratory\s+information|pharma\s+(engineer|developer)|"
    r"embedded\s+(linux|software|developer|engineer)"
    r")\b",
    re.IGNORECASE,
)

# Location check: regions in a remote location that include Germany, and
# titles written for the German job market (see check 5).
_RE_LOC_COVERS_GERMANY = re.compile(
    r"\b(?:europe|european\s+union|eu|emea|dach|worldwide)\b", re.IGNORECASE)
# "Remote, Anywhere" and "Remote - Global" include Germany too, unless the
# location also names a country or region (filters.whole_world_location;
# 2026-11-24: two "Remote, Anywhere" jobs were dropped as "Germany not confirmed").
_RE_GERMAN_MARKET_TITLE = re.compile(
    r"werkstudent\w*|praktik\w*|studentische\w*"
    r"|\(\s*[mwfdx]\s*/\s*[mwfdx]\s*/\s*(?:[mwfdx]|div\.?|divers)\s*\)",
    re.IGNORECASE,
)
# "Working Student" is the English word for a Werkstudent job, used for the
# German market almost only (2026-11-24: a "Working Student - Data Engineering
# & MLOps" with the location "Remote" was dropped as "Germany not confirmed").
# Almost: it counts only when the ad names no country outside Germany
# ("Must be authorized to work in the United States") and asks for no work
# permit or citizenship of another country ("US citizens only", "Must have a
# US work permit", "Eligible to work in the UK").
_RE_WORKING_STUDENT_TITLE = re.compile(r"\bworking[\s-]+students?\b", re.IGNORECASE)
# A bare "us" is a country only as "the US" or right before the permit word
# ("US citizens"): "please let us know your work permit status" and "tell us
# about your citizenship" ask nothing of another country.
_FOREIGN_COUNTRY = (r"(?:the[ \t]+u\.?s\.?a?|u\.s\.a?\.?|usa|(?:the[ \t]+)?united[ \t]+states|(?:the[ \t]+)?uk"
                    r"|(?:the[ \t]+)?united[ \t]+kingdom|canada|australia|india)")
_PERMIT = (r"(?:citizen\w*|work[ \t]+permit|work[ \t]+authori[sz]ation|green[ \t]+card|security[ \t]+clearance"
           r"|permanent[ \t]+residen\w*)")
_RE_FOREIGN_WORK_AUTH = re.compile(
    r"(?:citizen\w*|work[ \t]+permit|work[ \t]+authori[sz]ation|authori[sz]ed[ \t]+to[ \t]+work"
    r"|eligib\w*[ \t]+to[ \t]+work|right[ \t]+to[ \t]+work|green[ \t]+card|security[ \t]+clearance|visa"
    r"|residen\w*|reside)"
    rf"(?:[ \t]+[^\s.]+){{0,4}}?[ \t]+(?:in|for|of|within)[ \t]+{_FOREIGN_COUNTRY}\b"
    rf"|\bus[ \t]+{_PERMIT}"
    r"|\b(?:u\.s\.a?\.?|usa|united[ \t]+states|uk|united[ \t]+kingdom|canada|canadian|american|british"
    rf"|australian|indian)\b[ \t]+(?:[^\s.]+[ \t]+){{0,2}}?{_PERMIT}"
    r"|\bu\.?s\.?-based[ \t]+(?:candidates|applicants|only)\b",
    re.IGNORECASE)
# What turns such words into no demand: "No US work permit needed", "Residence
# in the UK is not required", "US citizens welcome".
_RE_DEMAND_DENIED_BEFORE = re.compile(r"\b(?:not|no|nicht|keine?|without|ohne)\b[^.]{0,20}$", re.IGNORECASE)
_RE_DEMAND_DENIED_AFTER = re.compile(
    r"^[^.]{0,25}?\b(?:not[ \t]+(?:required|necessary|needed|a[ \t]+requirement|mandatory)|is[ \t]+no[ \t]+requirement"
    r"|welcome|nicht[ \t]+(?:erforderlich|notwendig|n(?:ö|oe)tig))", re.IGNORECASE)


def _asks_foreign_work_permit(text: str) -> bool:
    """Does the ad demand a work permit or citizenship of a country outside
    Germany? A wording the same sentence denies or welcomes is no demand."""
    for m in _RE_FOREIGN_WORK_AUTH.finditer(text):
        if _RE_DEMAND_DENIED_BEFORE.search(text[max(0, m.start() - 25):m.start()]):
            continue
        if _RE_DEMAND_DENIED_AFTER.search(text[m.end():m.end() + 45]):
            continue
        return True
    return False

# A title that names data or ML work (see check 4). "Software" and "developer"
# are deliberately not here: an embedded job is often titled "Software
# Engineer" and says "firmware" only in its text.
_RE_DATA_OR_ML_TITLE = re.compile(
    r"\bdata\b|\bdaten\w*|machine[\s-]+learning|deep[\s-]+learning|\bml\b|\bai\b|\bki\b"
    r"|artificial\s+intelligence|k(?:ü|ue)nstliche\s+intelligenz|\bllm\b|\bgenai\b|\bnlp\b"
    r"|computer\s+vision|analytic\w*|analyst\w*|statisti\w*|scientist\w*"
    r"|\bbi\b|business[\s-]+intelligence",
    re.IGNORECASE,
)
# The domain named in the title itself, in the short forms a title uses.
_RE_BAD_DOMAIN_TITLE = re.compile(
    r"\b(?:embedded|firmware|fpga|vhdl|verilog|microcontroller|mikrocontroller|hardware"
    r"|leiterplatte\w*|medical\s+devices?|medizintechnik\w*)\b",
    re.IGNORECASE,
)
# Agent work in a title ("Agentic AI", "KI-Agenten"); not "Agentur" (agency).
_RE_AGENT_TITLE = re.compile(r"\bagent(?:ic|s|en)?\b", re.IGNORECASE)


def _ai_title_beats_domain() -> bool:
    """JOBHUNTER_DOMAIN_TITLE=old: a domain word in the title drops the ad
    whatever else the title names, as before 2026-12-02."""
    return os.environ.get("JOBHUNTER_DOMAIN_TITLE", "ai").strip().lower() != "old"

# Freelance / contractor-only signals
_RE_FREELANCE_TITLE = re.compile(
    r"\b(freelance|freelancer|freiberuflich)\b", re.IGNORECASE
)
_RE_FREELANCE_DESC = re.compile(
    r"\b("
    r"freelance\s+only|freelancer\s+only|contractors?\s+only|"
    r"contract\s+only|self.?employed|auf\s+freiberuflicher\s+basis|"
    r"als\s+freelancer|no\s+permanent"
    r")\b",
    re.IGNORECASE,
)

# Web analytics focus - GA4, tag management, etc. A bare "GTM" is not here:
# in most ads it means go-to-market (2026-11-24: two strategy and operations
# roles at a process-mining company were dropped as web analytics for "GTM
# planning"); Google Tag Manager is matched by its name.
_RE_WEB_ANALYTICS = re.compile(
    r"\b("
    r"ga4|google\s+analytics\s+4|looker\s+studio|econda|"
    r"tag\s+management|google\s+tag\s+manager|"
    r"adobe\s+analytics|piano\s+analytics|web\s+tracking|"
    r"tracking\s+pixel|conversion\s+tracking|matomo|"
    r"tag\s+implementation"
    r")\b",
    re.IGNORECASE,
)

# ML/AI signals - if present alongside web analytics, keep the job
_RE_ML_SIGNALS = re.compile(
    r"\b("
    r"machine\s+learning|deep\s+learning|neural\s+network|"
    r"data\s+science|large\s+language|llm|\bnlp\b|computer\s+vision|"
    r"model\s+train|pytorch|tensorflow|scikit|xgboost|langchain"
    r")\b",
    re.IGNORECASE,
)

# Non-Germany / Non-EU locations - pre-screener blocklist
_RE_NONGER_LOC = re.compile(
    r"\b("
    # UK
    r"london|manchester|birmingham|united\s+kingdom\b|"
    # USA
    r"new\s+york|san\s+francisco|seattle|boston|chicago|los\s+angeles|"
    r"austin|denver|atlanta|washington\s+d\.?c\.?|united\s+states\b|\busa\b|"
    # Canada
    r"toronto|vancouver|montreal|canada\b|"
    # Australia / NZ
    r"sydney|melbourne|brisbane|australia\b|new\s+zealand\b|"
    # Latin America
    r"brazil|brasil|colombia|mexico|méxico|argentina|chile|peru|"
    r"bogot[aá]|são\s+paulo|rio\s+de\s+janeiro|buenos\s+aires|"
    r"medell[ií]n|santiago|lima|latin\s+america|latam\b|"
    # Middle East (non-EU)
    r"dubai|abu\s+dhabi|saudi\s+arabia|qatar|bahrain|kuwait|oman|"
    r"united\s+arab\s+emirates\b|\buae\b|"
    # Asia
    r"singapore|hong\s+kong|tokyo|bangalore|bengaluru|hyderabad|"
    r"mumbai|delhi|chennai|pune|india\b|china\b|japan\b|"
    r"south\s+korea\b|taiwan\b|philippines\b|vietnam\b|thailand\b|indonesia\b|"
    r"malaysia\b|pakistan\b|"
    # Africa
    r"nigeria\b|kenya\b|south\s+africa\b|egypt\b|nairobi|lagos|cape\s+town|"
    r"johannesburg"
    r")\b",
    re.IGNORECASE,
)

# Germany-presence / remote-eligibility signals - shared with main.py's
# location filter via filters.py so the two stages can never drift apart again.
from filters import (
    is_german_location as _is_german_location,
    is_foreign_location as _is_foreign_location,
    mentions_germany as _mentions_germany,
    GERMANY_TERMS as _GERMANY_TERMS,
    REMOTE_COVERS_GERMANY_SIGNALS as _REMOTE_COVERS_GERMANY_SIGNALS,
    REMOTE_LOCKED_OUT_SIGNALS as _REMOTE_LOCKED_OUT_SIGNALS,
    whole_world_location as _whole_world_location,
    foreign_hint as _foreign_hint,
    junior_qualifier_in_title as _junior_qualifier_in_title,
    employer_history as _employer_history,
    number_start as _number_start,
    graduate_designed_title as _graduate_designed_title,
)

# Unpaid / equity-only compensation
_RE_UNPAID = re.compile(
    r"\b("
    r"unpaid\s+(internship|position|role|placement)|"
    r"equity[\s-]only|no\s+salary|without\s+(pay|compensation|remuneration)|"
    r"volunteer\s+(position|role|opportunity|basis)|"
    r"keine\s+(vergütung|bezahlung)|ehrenamtlich(e|er|es)?\b|"
    r"stipend\s+only|honorarium\s+only"
    r")\b",
    re.IGNORECASE,
)

# 2026-12-01: "Unpaid Internship- AI-Stable diffusion & Generative AI Image
# generation" was emailed with 62. Check 8 read only the ad text, never the
# title, and the text said "(Unpaid mandatory Internship)": a word between the
# two, which the pattern above does not allow. A title that says unpaid now
# decides (unless it also says paid: "paid or unpaid"), and the text is read in
# the other common word orders, for one job, not plural statements such as "we
# offer no unpaid internships". A word for time off right after "unpaid" is a
# benefit, not the pay of the job ("unpaid leave", "no unpaid overtime"), and a
# denial just before the words keeps the ad ("kein unbezahltes Praktikum").
_TIME_OFF = (r"(?:leave|overtime|time|days?|vacations?|holidays?|sabbaticals?|breaks?"
             r"|urlaub\w*|(?:ü|ue)berstunden)\b")
_RE_UNPAID_TITLE = re.compile(rf"\b(?:unpaid|unbezahlt\w*)\b(?!\s+{_TIME_OFF})", re.IGNORECASE)
_RE_PAID_WORD = re.compile(r"\b(?:paid|bezahlt)", re.IGNORECASE)
_RE_UNPAID_WORDING = re.compile(
    rf"\bunpaid,?\s+(?!{_TIME_OFF})(?:[\w-]+\s+){{0,2}}?(?:internship|intern|position|role|placement|traineeship)\b"
    r"|\b(?:internship|position|role|placement|traineeship|\w*praktikum|stelle)\s*(?:is\s+|will\s+be\s+|ist\s+)?"
    rf"[(|:,\-–]?\s*(?:unpaid|unbezahlt)\b(?!\s+{_TIME_OFF})"
    r"|\bunbezahlte[snr]?\s+(?:\w*praktikum|stelle|position|t(?:ä|ae)tigkeit|mitarbeit)\b",
    re.IGNORECASE,
)


def _unpaid_rule_wide() -> bool:
    """JOBHUNTER_UNPAID_RULE=narrow restores check 8 as it was before 2026-12-01."""
    return os.environ.get("JOBHUNTER_UNPAID_RULE", "wide").strip().lower() != "narrow"


def _says_unpaid(t_low: str, d_low: str) -> bool:
    """The wider reading of check 8: an unpaid title, or one of the wordings
    above in the ad text that no denial stands right before."""
    if _RE_UNPAID_TITLE.search(t_low) and not _RE_PAID_WORD.search(t_low):
        return True
    for m in _RE_UNPAID_WORDING.finditer(d_low):
        if not _RE_DEMAND_DENIED_BEFORE.search(d_low[max(0, m.start() - 25):m.start()]):
            return True
    return False

# Fluent / business / native German required - catches English-language JDs
# that bury the German requirement in the body.  The candidate's German level
# is below that bar (see candidate_facts in the private profile).
# NOTE: phrasing varies wildly. JDs use "C1 German", "C1 fluency in German",
# "fluency in German on C1", "C1-level German", "German skills (C1)" etc.
# We match generously, then rely on the softening check to spare
# "German is a plus" type mentions.
_GERMAN_FLUENCY_PHRASES = (
    "fluent german", "business fluent in german", "business-fluent german",
    "verhandlungssicheres deutsch", "verhandlungssicher in deutsch",
    "german native", "native german",
    "mandatory: english and german", "fluent english and german",
    "fluent german and english", "german fluency required",
    "business level german", "business-level german",
    "professional level german", "professional-level german",
    "business proficiency in german",
    # CEFR level mentions - catch any C1/C2 + German combo regardless of word order
    "c1 german", "c2 german", "c1-german", "c2-german",
    "c1 fluency", "c2 fluency", "c1 level", "c2 level",
    "c1-level", "c2-level", "level c1", "level c2",
    "fluency in german", "fluency on c1", "fluency on c2",
    "german (c1", "german (c2", "german c1", "german c2",
    "german skills (c1", "german skills (c2",
    "german at c1", "german at c2",
    "advanced german", "proficient in german",
    # German-language equivalents
    "fließend deutsch", "fliessend deutsch", "muttersprachlich deutsch",
    "deutsch auf muttersprachlichem niveau", "deutsch auf c1",
    "deutsch auf c2", "deutschkenntnisse auf c1", "deutschkenntnisse auf c2",
    # Phrasings that reached a real digest and were NOT caught. The pattern
    # these share is naming German alongside English, which reads as
    # bilingual-friendly but demands C1 German all the same.
    "deutsch- und englischkenntnisse", "deutsch und englischkenntnisse",
    "deutsche und englische sprachkenntnisse",
    "sehr gute deutschkenntnisse", "gute deutschkenntnisse",
    "sehr gute deutsch- und englischkenntnisse",
    "sicher auf deutsch und englisch", "deutsch und englisch fließend",
    "verhandlungssichere deutschkenntnisse",
    "deutschkenntnisse auf mindestens c1", "deutsch mindestens c1",
    "sehr gute deutsch und englischkenntnisse",
    "deutsch- und englischkenntnisse auf mindestens c1",
    "german and english at c1", "german and english (c1",
    "german and english on c1 level", "very good german",
)

# If any of these appear within ~50 chars of a German-fluency phrase, treat the
# requirement as soft (nice-to-have, not blocking) and DON'T disqualify.
_GERMAN_SOFTENING = (
    "german is a plus", "german would be beneficial", "german preferable",
    "preferable on german", "advantageous", "nice to have",
    "wäre von vorteil", "von vorteil",
)


# "Good German" is a B2 demand: it blocks a candidate below B2 and nobody else.
_GERMAN_B2_PHRASES = ("gute deutschkenntnisse",)

# -- Phrase-list hits read again with the level reader (2026-12-02) ------------
# The phrase list drops an ad on a wording alone. The level reader
# (evidence.language_demands) knows which language a level belongs to and when
# an ad calls a demand a plus. In the week to 1 December 2026, 5 of 136 German
# pre-screens were wrong, all through the phrase list:
#   "Fluency in German desirable"                     (Compass Lexecon)
#   "German native-level skills are highly welcome"   (E.CA Economics)
#   "Very good German skills (minimum B1)"            (BMW; at most the candidate's level)
#   "Fluent English required (minimum C1 level). German language skills are a
#   plus"                                             (WMF, Groupe SEB; English's C1)
# A hit now stands unless the words around it show that it is no demand above
# the candidate's level. JOBHUNTER_GERMAN_PHRASES=old restores the phrase list as it was.
#
# Phrases that name no language ("c1 level"): set aside when the level reader
# gives that very level to another language ("Fluent English required (minimum
# C1 level)"). A level it gives to no language still drops: "C2
# level-proficiency in the local language of the office" (Frontier Economics,
# Cologne) means German.
_LEVEL_ONLY_PHRASES = frozenset(p for p in _GERMAN_FLUENCY_PHRASES
                                if "german" not in p and "deutsch" not in p)
# A softener right behind the phrase that ends its item: "Fluency in German
# desirable" (the line ended there). The level reader reads no level there,
# because nothing behind the bare word "German" says it means the language. The
# item ends at a line break, a stop, a comma or the end, or, in a list that
# arrived as one line, where a capitalised word opens the next item; then the
# softener itself must be in lower case, so that a heading such as "Preferred
# Qualifications" behind "Fluent German" softens nothing. Never across a comma
# or a stop: "Fluent German, ideally SAP" keeps the demand. A level noun may
# stand between: "Deutschkenntnisse auf C1-Niveau wären ein Plus" (2026-12-10).
_RE_SOFT_RIGHT_BEHIND = re.compile(
    r"(?i:[ \t(\-–:]*(?:(?:sprachniveau|niveau|level)\)?[ \t]+)?(?:(?:is|are|ist|sind|would\s+be|w(?:ä|ae)ren?)\s+)?"
    r"(?:(?:highly|very|most|strongly|sehr|gerne?)\s+)?"
    r"(?P<soft>desirable|preferred|preferable|welcome|willkommen|nice[- ]to[- ]have|optional"
    r"|(?:a|an|ein|eine)\s+(?:big\s+|great\s+|gro(?:ß|ss)e[rs]?\s+)?(?:plus|advantage|asset|bonus|vorteil)"
    r"|advantageous|beneficial|appreciated|helpful|von\s+vorteil|vorteilhaft|w(?:ü|ue)nschenswert"
    r"|erw(?:ü|ue)nscht|gerne?\s+gesehen|hilfreich"
    r"|not\s+(?:strictly\s+)?(?:required|necessary|needed|mandatory|essential)|not\s+a\s+(?:must|requirement)"
    r"|nicht\s+(?:zwingend\s+|unbedingt\s+)?(?:erforderlich|notwendig|n(?:ö|oe)tig)"
    r"|kein\s+muss|keine\s+(?:voraussetzung|pflicht))\b[ \t)]*)"
    r"(?:$|[\n.;,!?]|(?P<next>(?=[A-ZÄÖÜ])))")
# A capitalised word behind the hit that opens a "plus" heading or item in a
# list that arrived as one line: "Fluent German Preferred Qualifications SAP".
# The level reader would read "preferred" as softening the German; the words
# it is shown end before such a word.
_RE_SOFT_HEADING_AHEAD = re.compile(
    r"(?<![\w-])(?:Preferred|Preferable|Desirable|Desired|Nice|Bonus|Optional|Plus|Pluspunkt\w*|Ideally"
    r"|Idealerweise|W(?:ü|ue)nschenswert|Von Vorteil|Vorteilhaft|Gerne?|Hilfreich|Helpful|Beneficial"
    r"|Advantageous|Erw(?:ü|ue)nscht)\b")


def _german_phrases_read_again() -> bool:
    """JOBHUNTER_GERMAN_PHRASES=old: phrase-list hits decide alone, as before 2026-12-02."""
    return os.environ.get("JOBHUNTER_GERMAN_PHRASES", "read").strip().lower() != "old"


def _phrase_hit_stands(d_low: str, text, start: int, end: int, phrase: str, candidate: int) -> bool:
    """Does the phrase-list hit d_low[start:end] demand German above the
    candidate's level? False only when the words around it show otherwise: a
    phrase that names no language states the level of another language, a
    softener ends its item, or the level reader, on the hit's own line with
    German named there once, reads the demand at most at the candidate's level
    or (when the original spelling is known) as a plus. When the reader reads
    no level there ("Mandatory: English and German") the hit stands."""
    # The original spelling, when it lines up with the lower-cased text: its
    # capital letters show where the items of a one-line list begin.
    spelled = (text is not None and len(text) == len(d_low) and any(ch.isupper() for ch in text))
    src = text if spelled else d_low
    level_only = phrase in _LEVEL_ONLY_PHRASES
    lo = max(d_low.rfind("\n", 0, start) + 1, start - 150)
    if spelled and not level_only and src[start].isupper() and src[start + 1:start + 2].islower():
        lo = start                      # a capitalised word opens the hit's item: "... (preferred) Native German"
    line_end = d_low.find("\n", end)
    hi = min(len(d_low) if line_end == -1 else line_end, end + 150)
    if spelled:
        heading = _RE_SOFT_HEADING_AHEAD.search(src, end, hi)
        hi = heading.start() if heading else hi
    near = src[lo:hi]
    if level_only:
        code = re.search(r"[abc][12]", phrase)
        level = code.group(0).upper() if code else ""
        demands = evidence.language_demands(near)
        if any(d["lang"] == "german" and not d["soft"] and d["rank"] > candidate for d in demands):
            return True
        # German's level as a plus counts only when the plus is German's own
        # ("English is a plus - C1 level German" demands C1; 2026-12-04).
        if (any(d["lang"] == "german" and d["soft"] and d["label"] == level and d["rank"] > candidate
                for d in demands) and evidence.mentions_of(near) == 1 and not _plus_is_germans(near)):
            return True
        # The reader gives the level to a language: English's, or German's as a plus.
        return not any(d["label"] == level for d in demands)
    soft = _RE_SOFT_RIGHT_BEHIND.match(src, end)
    if soft and (soft.group("next") is None or src[soft.start("soft")].islower()):
        return False
    if evidence.mentions_of(near) != 1:
        return True                     # several mentions: which one is the hit's is not known
    demands = [d for d in evidence.language_demands(near) if d["lang"] == "german"]
    if not demands or any(not d["soft"] and d["rank"] > candidate for d in demands):
        return True
    if _level_borrowed(near, candidate, demands):
        return True
    # Every reading is a plus or at most the candidate's level. Without capital letters a
    # "plus" may be the heading of the next item, so only the level counts then.
    if not spelled:
        return any(d["soft"] for d in demands)
    # A plus for a level above the candidate's counts only when it is German's
    # own (2026-12-04, _plus_is_germans).
    return any(d["soft"] and d["rank"] > candidate for d in demands) and not _plus_is_germans(near)


# A plus belongs to the demand it is said of (2026-12-04). The level reader
# calls a German demand soft when a softener stands anywhere in its comma
# clause, also when it is said of another language or another item, so the
# reading above lost demands that the phrase list alone had kept: "Fluent
# German required (English is a plus)", "Fluent German and English is a plus",
# "Sehr gute Deutschkenntnisse | Englischkenntnisse wünschenswert", "English is
# a plus - C1 level German" (656 of 10,206 lines written for the check of 4
# December 2026). A plus now counts for German only when it is tied to German
# in German's own clause: behind it with nothing but the words of the demand
# in between ("German native-level skills are highly welcome", "German (B2) is
# a plus", "Fluent German - a plus"), or with another language that shares it
# ("Deutsch- und Englischkenntnisse sind von Vorteil", "German and English
# skills are a plus"); in front, opening the clause ("Idealerweise sehr gute
# Deutschkenntnisse") or leading into German ("... und idealerweise sehr gute
# Deutschkenntnisse"); or the reader's other signs: a denial in front, German
# or English, a "Nice to have" heading above.
_TIE_WORDS = frozenset("""
is are ist sind was were war waren ware would be been being will also auch zwar very highly most strongly really
sehr gern gerne definitely considered as als a an ein eine einen einem language languages sprache sprachen skill
skills knowledge kenntnisse sprachkenntnisse level niveau native fluent fluency proficient proficiency written
spoken verbal oral writing speaking wort schrift schriftlich mundlich minimum mindestens min at least in both
beide beiden strong big great huge definite real clear nice additional further distinct gross grosse grosses
grosser grossen absolute absolutely certainly business professional good gut gute guten gutes guter excellent
advanced working full near mother tongue
""".split())
_RE_TIE_LEVEL = re.compile(r"^(?:[abc][12]|" + evidence._DEMAND_LEVEL_ALT + r")$")
_RE_TIE_TOKEN = re.compile(r"[a-z0-9]+")
_RE_TIE_COORD = re.compile(r"^(?:und|and|oder|or|sowie)$")
_RE_TIE_BREAK = re.compile(r"[.;!?\n]")
_RE_TIE_CLAUSE = re.compile(r"[.;!?\n,|()\[\]]|\s[-–—]\s")
# Softeners that point to what follows: an adverb, or a heading with a colon.
_RE_TIE_AHEAD = re.compile(
    r"(?:\b(?:idealerweise|im idealfall|ideally|vorzugsweise|preferably|gerne?|optionally)\b"
    r"|(?:" + evidence._SOFT + r")\s*:)")


def _tie_word(w: str) -> bool:
    return w in _TIE_WORDS or bool(_RE_TIE_LEVEL.match(w))


# A level with its preposition between German and the plus (2026-12-10): the
# words "auf", "on", "of", "dem" are no words of the demand, so "Deutschkenntnisse
# auf C1-Niveau sind wünschenswert" and "German skills of at least B2 level would
# be an advantage" read as German at C1 or B2 with another item's plus, and an
# English ad with German as a plus was dropped at the pre-screen.
_RE_TIE_LEVEL_SAID = re.compile(
    r"\b(?:auf|on|at|of)\s+(?:(?:a|an|the|dem|einem)\s+)?(?:(?:mindestens|mind|min|minimum|at\s+least)\s+)?"
    r"(?:[abc][12]|" + evidence._DEMAND_LEVEL_ALT + r")(?:[\s-]*(?:sprachniveau|niveau|level|stufe))?(?![\w-])")


# A level belongs to the language it is said of, too: the reader lets German
# share the level of the language behind it across a spaced dash as across the
# hyphen of "Deutsch- und Englischkenntnisse", so "Fluent German - English B1
# is enough" read as German at B1 (2026-12-04). Read on German's own clause
# (up to " - " or "|"), a demand above the candidate's level stands. Brackets
# stay part of the clause: "Very good German skills (minimum B1)" is B1.
_RE_LEVEL_CLAUSE = re.compile(r"[.;!?\n|]|\s[-–—]\s")


def _level_borrowed(near: str, candidate: int, demands: list) -> bool:
    """`demands`: the reader's German demands on all of `near`."""
    t = evidence._demand_text(near)
    hits = [m for m in evidence._RE_DEMAND_MENTION.finditer(t) if evidence._DEMAND_FORMS[m.group(1)] == "german"]
    if len(hits) != 1:
        return False
    m = hits[0]
    start = max([0] + [c.end() for c in _RE_LEVEL_CLAUSE.finditer(t, 0, m.start())])
    stop = next((c.start() for c in _RE_LEVEL_CLAUSE.finditer(t, m.end())), len(t))
    if (start, stop) == (0, len(t)):
        return False                    # nothing to cut: the reading above stands
    own = [d for d in evidence.language_demands(t[start:stop]) if d["lang"] == "german"]
    if any(not d["soft"] and d["rank"] > candidate for d in own):
        return True
    # German's own clause names no level and the one read for it is another
    # language's: the hit's own words are the demand ("Proficiency in German -
    # English B1 is enough").
    return not own and any(evidence._DEMAND_FORMS.get(w.group(1)) not in (None, "german")
                           for d in demands for w in evidence._RE_DEMAND_MENTION.finditer(d["quote"]))


def _plus_is_germans(near: str) -> bool:
    """Is the plus the level reader read for the German named once in `near`
    German's own? See the comment above."""
    t = evidence._demand_text(near)
    hits = [m for m in evidence._RE_DEMAND_MENTION.finditer(t) if evidence._DEMAND_FORMS[m.group(1)] == "german"]
    if len(hits) != 1:
        return True                     # the reader's verdict stands where German is not named once
    m = hits[0]
    if evidence.german_or_english(t, m.start(), m.end()) or evidence._under_soft_heading(t, m.start()):
        return True
    floor = max([0] + [b.end() for b in _RE_TIE_BREAK.finditer(t, 0, m.start())])
    comma = t.rfind(",", floor, m.start())
    if evidence._RE_NEGATED.search(t[(comma + 1) if comma != -1 else floor:m.start()]):
        return True                     # "keine fliessenden Deutschkenntnisse"
    # In front, in German's own clause.
    clause_start = max([0] + [c.end() for c in _RE_TIE_CLAUSE.finditer(t, 0, m.start())])
    front = t[clause_start:m.start()]
    if evidence._RE_SOFT_START.search(front):
        return True
    segment = evidence._RE_COORD_SPLIT.split(front)[-1]
    for soft in _RE_TIE_AHEAD.finditer(segment):
        if all(_tie_word(w) for w in _RE_TIE_TOKEN.findall(segment[soft.end():])):
            return True
    # Behind: the first softener on German's line, joined to German by nothing
    # but the words of the demand or a language that shares the plus.
    line_end = t.find("\n", m.end())
    line_end = len(t) if line_end == -1 else line_end
    soft = evidence._RE_SOFT_BEHIND.search(t, m.end(), line_end)
    if not soft or _RE_TIE_BREAK.search(t, m.end(), soft.start()) or re.match(r"\s*:", t[soft.end():]):
        return False
    # A level said with a preposition ties as well: "Deutschkenntnisse auf
    # C1-Niveau sind wünschenswert", "German on a C1 level is desirable" (2026-12-10).
    gap = _RE_TIE_LEVEL_SAID.sub(" ", t[m.end():soft.start()])
    words = _RE_TIE_TOKEN.findall(gap)
    other = [i for i, w in enumerate(words) if w in evidence._DEMAND_FORMS and evidence._DEMAND_FORMS[w] != "german"]
    if not other:
        return all(_tie_word(w) or (_RE_TIE_COORD.match(w) and 0 < i < len(words) - 1
                                    and _tie_word(words[i - 1]) and _tie_word(words[i + 1]))
                   for i, w in enumerate(words))
    # Another language between German and the plus shares it only as one
    # group: "Deutsch- und Englischkenntnisse", "Deutsch/Englisch", "Deutsch
    # und Englischkenntnisse", "German and English skills are a plus"; never
    # with "is": "Fluent German and English is a plus" is English's plus.
    k = other[0]
    if len(other) > 1 or not (k == 1 and _RE_TIE_COORD.match(words[0]) or k == 0 and "/" in gap.split(words[0])[0]):
        return False
    rest = words[k + 1:]
    if any(w in ("is", "ist", "was", "war") for w in rest) or not all(_tie_word(w) for w in rest):
        return False
    hyphen = bool(re.match(r"\s*-", gap)) or k == 0
    fused = m.group(1) == "deutsch" and words[k].endswith("kenntnisse")
    plural = any(w in ("are", "sind", "were", "waren") for w in rest)
    shared_noun = bool(rest) and rest[0] in ("skills", "kenntnisse", "knowledge", "language", "sprachkenntnisse")
    return hyphen or fused or plural or shared_noun


def _candidate_german_rank() -> int:
    """CEFR rank of the candidate's German from the private facts (B1 = 3,
    B2 = 4). An unreadable level counts as B2, so only C1 and above blocks."""
    m = re.search(r"\b([abc][12])\b", str(CANDIDATE_FACTS.get("german_level", "")).lower())
    return evidence._LEVEL_RANK[m.group(1)] if m else 4


# -- German demands in wordings the phrase list did not know (2026-12-02) --------
# Real demands for German above the candidate's level in the week to 1 December 2026 that
# neither the phrase list nor the level reader could read. Since the same day a
# German cap of the model is refused when this check finds no demand, so such
# an ad would be scored as if German were not asked for:
#   "Proficiency in German"                      (a bullet of its own; the list
#                                                 knew "proficient in german")
#   "Sehr gute Ausdrucksfähigkeit in Wort und Schrift (Deutsch und Englisch)",
#   "ein sehr gutes sprachliches und schriftliches Ausdrucksvermögen in Deutsch
#   und Englisch", "eine sehr gute verbale, wie schriftliche Ausdrucksweise in
#   deutscher Sprache"
#   "Du kommunizierst sicher und überzeugend auf Deutsch und Englisch (jeweils
#   fließend)"                                   (the reader knows "sicher auf")
#   "Du sprichst und schreibst sehr gut Deutsch (mindestens C1)", with the next
#   heading "Wünschenswert:" glued to it in a list that arrived as one line
#   "Exceptional written and spoken German and English"
# A hit goes through every step a phrase-list hit goes through (a softener
# near it, German offered as an alternative to English, the reading of its own
# line), so "Proficiency in German is a plus" and "(Deutsch von Vorteil)" stay
# soft. A denial in front ("no proficiency in German required") or a weaker
# word in front ("basic", "limited working", "conversational" proficiency) leaves
# the wording to the level reader. Each pattern needs German named in the words
# that carry the level: "Eine sehr gute Ausdrucksfähigkeit in Wort und Schrift"
# without a language is no German demand.
_GERMAN_DEMAND_WORDINGS = (
    re.compile(r"(?<![\w-])proficiency\s+in\s+(?:(?:both\s+)?english\s+(?:and|&)\s+)?german\b"),
    re.compile(r"\bsehr\s+gute[nrs]?\s+(?:[\w-]+,?\s+){0,4}?"
               r"ausdrucks(?:f(?:ä|ae)higkeit|verm(?:ö|oe)gen|weise|-\s+und\s+\w+)\s+"
               r"(?:in\s+(?:wort\s+und\s+schrift|schrift\s+und\s+wort)\s*)?(?:\(\s*|in\s+|auf\s+)(?:der\s+)?"
               r"deutsch(?:e[nr]\s+sprache)?\b"),
    re.compile(r"\b(?:kommuniziere?n|kommunizierst|sprichst|sprechen|schreibst|schreiben"
               r"|verst(?:ä|ae)ndigst|verst(?:ä|ae)ndigen|dr(?:ü|ue)ckst|dr(?:ü|ue)cken)\s+(?:dich\s+|sich\s+)?"
               r"sicher\s+und\s+[a-zäöüß]+\s+(?:auf|in)\s+deutsch\b"),
    re.compile(r"\bdeutsch(?:kenntnisse)?\s*,?\s*(?:(?:in\s+)?(?:wort\s+und\s+schrift|schrift\s+und\s+wort)\s*)?"
               r"\(\s*(?:mindestens|mind\.?|min\.?|ab|niveau|level)?\s*c[12]\s*\)"),
    re.compile(r"\bexceptional\s+(?:(?:written|spoken|verbal|oral)\s+(?:and|&)\s+(?:written|spoken|verbal|oral)\s+)?"
               r"(?:command\s+of\s+|knowledge\s+of\s+)?german\b"),
)
# A weaker level right in front of a wording: the level reader decides then.
_RE_WEAKER_IN_FRONT = re.compile(
    r"\b(?:basic|elementary|beginners?|limited|some|minimal|rudimentary|working|conversational|intermediate"
    r"|functional|general|initial|first|good|reasonable|decent|sufficient|moderate|adequate|erste|[ab][12])"
    r"[\s-]+$")

# -- Two English wordings no reading knew (2026-12-11) ------------------------------
# Two English ads of 10 and 11 December asked for German at business or
# professional level in words that neither the phrase list nor the level reader
# read (the level reader looks for a level in German's own comma clause only):
#   "business level language fluency ... in English and German"   (McKinsey; the
#                                                   German cap was refused, 20 -> 25)
#   "Professional German and English skills"        (an Airbus internship)
# Each carries its level word, ranked like the level words of the sentence
# wordings below (_sentence_level_rank: business level and professional are C1),
# and is read the way they are (_sentence_wording_hit): set aside when that level
# is at most the candidate's, when a plus word stands in its clause in front or
# behind ("Ideally ...", "... are a plus"), when a denial or a weaker word stands
# in front, and wherever a phrase-list hit is set aside (_phrase_spared: "... in
# German or English"). German must be named in the wording itself, and a course
# the employer offers is none ("professional German language skills training").
# JOBHUNTER_GERMAN_ITEMS=off leaves them out.
# 2026-12-11, later the same day: the business-level wording ends with German, so it
# also read "business level knowledge of German markets" and "... of German
# engineering standards" as demands, where German is said of another noun. The
# German that ends it (group "german") now counts only when no word follows on
# its line, or a word that may follow the language in a demand ("and English",
# "is required", "language skills", "at C1 level"); a capitalised word in the
# original spelling opens the next item of a one-line list (_german_names_a_noun).
_GERMAN_ITEM_WORDINGS = (
    re.compile(r"(?<![\w-])(?P<level>business[\s-]+level)\s+(?:(?:language|oral|verbal|written|spoken)\s+){0,2}"
               r"(?:fluency|proficiency|skills?|command|knowledge)(?:\s+skills)?"
               r"(?:[\s,()]+(?:both|verbal|written|oral|spoken|and|&)(?![\w-]))*[\s,()]*"
               r"(?<![\w-])(?:in|of)\s+(?:both\s+)?(?:(?:english|englisch)\s+(?:and|&)\s+)?(?P<german>german)\b"),
    re.compile(r"(?<![\w-])(?P<level>professional)\s+(?:(?:english|englisch)\s+(?:and|&)\s+)?german"
               r"(?:\s+(?:and|&)\s+english)?(?:\s+language)?\s+skills?\b"
               r"(?![\s-]+(?:training|courses?|classes|lessons|programm?e?s?|coaching|support)\b)"),
)
# The words that may follow German, on its line, when German is the language
# demanded: the language's own nouns, a level, a verb or a word of demand (with
# its adverb: "absolutely required"), a joining word or a preposition. Any other
# word is a noun German is said of. "speaking" is left out: "German-speaking
# markets" names no language demand either.
_RE_WORD_BEHIND = re.compile(r"[ \t-]+([a-zäöüß][a-zäöüß0-9]*)")
_RE_GERMAN_FOLLOWER = re.compile(
    r"language|languages|sprache|skills?|proficiency|fluency|knowledge|command|communication|spoken|written"
    r"|writing|verbal|oral|level|native|fluent|fluently|mother|both|and|or|nor|as|plus|also|too|but|is|are|was"
    r"|were|be|being|been|would|will|shall|should|must|may|might|can|could|required|requested|mandatory"
    r"|essential|needed|necessary|expected|compulsory|obligatory|indispensable|crucial|vital|important"
    r"|imperative|absolutely|strictly|definitely|really|very|highly|strongly|always|a|an|preferred|preferable"
    r"|preferably|desired|desirable|advantageous|beneficial|welcome|appreciated|helpful|ideally|at|on|in|to"
    r"|for|with|within|from|by|of|into|when|while|where|which|that|who|since|because|so|if|including"
    r"|especially|particularly|[abc][12]")


def _german_names_a_noun(d_low: str, text, end: int) -> bool:
    """Is the German that ends at d_low[end] said of the word behind it, an
    adjective and no language ("knowledge of German markets")? Not when no word
    follows on its line, or one of the words above, or (with the original
    spelling) a capitalised word that opens the next item (2026-12-11)."""
    behind = _RE_WORD_BEHIND.match(d_low, end)
    if behind is None or _RE_GERMAN_FOLLOWER.fullmatch(behind.group(1)):
        return False
    spelled = text is not None and len(text) == len(d_low)
    return not (spelled and text[behind.start(1)].isupper())


def _german_wordings_on() -> bool:
    """JOBHUNTER_GERMAN_WORDINGS=off leaves the wordings above out. Their soft
    forms rest on the reading of the line, so JOBHUNTER_GERMAN_PHRASES=old
    (no such reading) leaves them out too."""
    return (_german_phrases_read_again()
            and os.environ.get("JOBHUNTER_GERMAN_WORDINGS", "on").strip().lower() != "off")


# -- German demands that reached emails from 4 to 9 December 2026 (2026-12-09) ---
# The check of 9 December found 8 of 153 emailed jobs asking for German above
# B1. Two ways the check missed them:
#
# 1. A heading glued to the line before it, in a list that arrived as one line:
#      "Very good English and German skills (both min. C1) Nice-to-haves First ..."
#      "excellent spoken and written German language skills Beneficial are First ..."
#    The level reader took "Nice-to-haves" and "Beneficial" for a plus said of
#    German. With the original spelling a capitalised plus word standing right
#    after a word, followed by more capitalised text, opens the next item; the
#    check now reads it on a line of its own (_unglue_soft_headings), as the
#    phrase list already did (_RE_SOFT_HEADING_AHEAD). A plus word joined to the
#    line by "is", "are", "a", "ist", "sind" ... ("Fluent German is a Plus ...")
#    stays a plus, and so does one that ends the text.
# 2. Wordings no reading knew, the level in a verb sentence, behind "speaking"
#    or further along German's sentence than the level reading looks:
#      "GERMAN speaking - Professional proficiency minimum."
#      "Auf Deutsch kommunizierst du sicher, auf Englisch kannst du dich verständigen."
#      "Deutsch und Englisch nutzt du sicher im beruflichen Alltag"
#      "Du schreibst klar auf Deutsch und fühlst dich auf Englisch sicher."
#      "Deutschkenntnisse auf ... Anwendungsniveau (mindestens B2)", the level up to 70 characters on
#    Each wording carries its level word, which must be above the candidate's
#    level ("gut" is B2). A plus word in front in its own clause ("Idealerweise
#    schreibst du klar auf Deutsch") or behind it in its clause ("... sicher -
#    das ist ein Plus") sets it aside, and so does everything that sets a
#    phrase-list hit aside (_phrase_spared). "Sich verständigen" is left out:
#    making oneself understood is what a speaker at B1 does.
# JOBHUNTER_GERMAN_SENTENCES=off leaves both out (the check of 4 December).
_GERMAN_LEVEL_SIGN = (r"verhandlungssicher\w*|flie(?:ß|ss)end\w*|muttersprachlich\w*|souver(?:ä|ae)n\w*|einwandfrei\w*"
                      r"|stilsicher\w*|(?:ü|ue)berzeugend\w*|pr(?:ä|ae)zise\w*|fehlerfrei\w*|exzellent\w*|hervorragend\w*"
                      r"|perfekt\w*|ausgezeichnet\w*|sicher|klar|gut")
_GERMAN_SENTENCE_WORDINGS = (
    # "GERMAN speaking - Professional proficiency minimum", "German speaking: fluent"; never the
    # level of another language behind it ("German-speaking, fluent in English").
    re.compile(r"(?<![\w-])(?:german|deutsch)[\s-]+(?:speaking|spoken|speaker)\s*(?:[-–—:(,]\s*)?"
               r"(?:(?:minimum|min\.?|at\s+least|mindestens)\s*:?\s*)?"
               r"(?P<level>full\s+professional(?:\s+(?:working\s+)?proficiency)?|professional(?:\s+working)?\s+proficiency"
               r"|native(?:[\s-]+level)?|bilingual|business[\s-]+(?:fluent|level)|fluent(?:ly)?|fluency|c[12]"
               r"|flie(?:ß|ss)end\w*|verhandlungssicher\w*)(?![\w-])"
               r"(?![^.;,\n]{0,25}\b(?:english|englisch|french|franz\w*|spanish|spanisch\w*|italian|italienisch\w*|dutch"
               r"|niederl\w*|polish|polnisch\w*|chinese|chinesisch\w*|mandarin|japanese|japanisch\w*|arabic|arabisch\w*"
               r"|turkish|t(?:ü|ue)rkisch\w*|russian|russisch\w*|portuguese|portugiesisch\w*)\b)"),
    # The language first, then the verb and its subject: "Auf Deutsch kommunizierst du sicher",
    # "Deutsch und Englisch nutzt du sicher", "In Deutsch drückst du dich souverän aus".
    re.compile(r"(?<![\w-])(?P<langs>(?:(?:auf|in)\s+)?(?:deutsch|englisch)(?:e[nr]?\s+sprache)?"
               r"(?:\s*(?:-|und|&|sowie|/|,)\s*(?:(?:auf|in)\s+)?(?:deutsch|englisch)(?:e[nr]?\s+sprache)?)*)"
               r"\s+(?:kommunizierst|sprichst|schreibst|nutzt|benutzt|verwendest|beherrschst|unterh(?:ä|ae)ltst"
               r"|pr(?:ä|ae)sentierst|formulierst|dr(?:ü|ue)ckst|bewegst|kommunizieren|sprechen|schreiben|nutzen"
               r"|benutzen|verwenden|beherrschen|formulieren|dr(?:ü|ue)cken|bewegen)"
               r"\s+(?:du|sie|ihr)\s+(?:dich\s+|sich\s+|euch\s+)?"
               r"(?:(?:jeweils|beide|beides|absolut|sehr|ganz|stets|problemlos|wirklich)\s+){0,2}"
               r"(?P<level>" + _GERMAN_LEVEL_SIGN + r")(?![a-zäöüß])"),
    # The verb first, then the level and German: "Du schreibst klar auf Deutsch", "Zudem
    # kommunizierst du souverän in deutscher Sprache".
    re.compile(r"(?<![\w-])(?:kommunizierst|sprichst|schreibst|formulierst|pr(?:ä|ae)sentierst|dr(?:ü|ue)ckst\s+dich"
               r"|unterh(?:ä|ae)ltst\s+dich|bewegst\s+dich|kommunizieren|sprechen|schreiben|formulieren"
               r"|pr(?:ä|ae)sentieren|dr(?:ü|ue)cken\s+sich|bewegen\s+sich)"
               r"\s+(?:(?:du|sie)\s+(?:dich\s+|sich\s+)?)?(?:(?:sehr|absolut|ganz|stets|jeweils)\s+)?"
               r"(?P<level>" + _GERMAN_LEVEL_SIGN + r")(?:\s+(?:und|sowie)\s+[a-zäöüß]+)?"
               r"\s+(?:auf|in)\s+(?:der\s+)?deutsch(?:e[nr]?\s+sprache)?(?![a-zäöüß])"),
    # A minimum level further along German's own sentence than the level reading looks: a long
    # "Deutschkenntnisse auf ... Anwendungsniveau (mindestens B2)" (an emailed ad). Not when
    # another language or a plus word stands between (the level may be theirs).
    re.compile(r"(?<![\w-])(?:german|deutsch)\w*(?P<gap>[^.;\n]{0,70}?)(?:\(\s*)?"
               r"(?:mindestens|mind\.?|min\.?|minimum|at\s+least)\s*(?:auf\s+|on\s+)?(?:(?:dem\s+)?(?:niveau|level)\s+)?"
               r"(?P<level>b2|c1|c2)(?![a-z0-9])"),
)
# The rank of a level word of these wordings on the CEFR scale (B1 = 3).
_SENTENCE_LEVEL_RANKS = (
    (re.compile(r"^(?:c2|native|bilingual|muttersprachlich)"), 6),
    (re.compile(r"^(?:gut|b2)"), 4),
)
# A plus word in front of a wording in its own clause, or behind it in its clause.
_RE_SENTENCE_PLUS = re.compile(
    r"\b(?:idealerweise|im\s+idealfall|ideally|vorzugsweise|preferably|preferred|gerne?|optional\w*"
    r"|w(?:ü|ue)nschenswert\w*|von\s+vorteil|vorteilhaft\w*|erw(?:ü|ue)nscht|nice[\s-]to[\s-]have\w*|plus"
    r"|good[\s-]to[\s-]have\w*"
    r"|pluspunkt\w*|bonus|desirable|advantage\w*|beneficial|helpful|hilfreich|willkommen|welcome|kein\s+muss"
    r"|nicht\s+(?:zwingend|unbedingt)|not\s+(?:required|necessary|mandatory)|wenn|falls|if)\b")
_RE_CLAUSE_STOP = re.compile(r"[,.;:!?\n•|]")
# A plus said right behind a minimum level, the bracket closed or not: "(mindestens B2) ist ein Plus".
_RE_PLUS_RIGHT_BEHIND = re.compile(
    r"\s*(?:\)\s*)?(?:(?:is|are|ist|sind|w(?:ä|ae)ren?|would\s+be)\s+)?(?:(?:a|an|ein|eine)\s+)?"
    r"(?:(?:big|great|huge|gro(?:ß|ss)e[rs]?)\s+)?(?:plus|vorteil|von\s+vorteil|advantage\w*|bonus|asset"
    r"|w(?:ü|ue)nschenswert|desirable|preferred|optional|nice[\s-]to[\s-]have|welcome|willkommen)\b")
# Behind a minimum level, a plus joined to it by nothing but the words of the
# demand (_tie_word) is German's own (2026-12-10): "Deutsch auf mindestens B2
# Niveau ist wünschenswert", "German skills of at least B2 level would be an
# advantage". Not a plus said of another item or language: "German (min. C1) and
# a driving licence is an advantage", "German (min. C1) - English is a plus".
_RE_LEVEL_NOUN_AHEAD = re.compile(r"[\s-]*(?:sprachniveau|niveau|level|stufe)\b")
_RE_LEVEL_CLAUSE_END = re.compile(r"[,.;:!?\n•|(\[]|\s[-–—]\s")


def _plus_behind_level(d_low: str, at: int) -> bool:
    """Is a minimum level ending at d_low[at] called a plus right after it in German's clause?"""
    noun = _RE_LEVEL_NOUN_AHEAD.match(d_low, at)
    at = noun.end() if noun else at
    stop = _RE_LEVEL_CLAUSE_END.search(d_low, at, at + 60)
    rest = d_low[at:stop.start() if stop else at + 60]
    plus = _RE_SENTENCE_PLUS.search(rest)
    if not plus or plus.group(0) in ("wenn", "falls", "if"):
        return False
    return all(_tie_word(w) for w in _RE_TIE_TOKEN.findall(evidence._fold(rest[:plus.start()])))
# English joined to the German right in front of it: "- und Englisch", "and English", "als auch in Englisch".
_RE_JOINED_LANGUAGE = re.compile(
    r"\s*-?\s*(?:kenntnisse\s+)?(?:und|and|&|sowie|als\s+auch|as\s+well\s+as)\s+(?:in\s+)?(?:englisch|english)\w*")


def _german_sentences_on() -> bool:
    """JOBHUNTER_GERMAN_SENTENCES=off: no sentence wordings and no glued
    headings (the German check of 4 December 2026). Like the wordings above
    they rest on the reading of the line."""
    return _german_wordings_on() and os.environ.get("JOBHUNTER_GERMAN_SENTENCES", "on").strip().lower() != "off"


def _sentence_level_rank(word: str) -> int:
    for rx, rank in _SENTENCE_LEVEL_RANKS:
        if rx.match(word.strip()):
            return rank
    return 5                                # fluent, verhandlungssicher, sicher, klar, professional proficiency ...


def _sentence_wording_hit(d_low: str, text, candidate: int, patterns=_GERMAN_SENTENCE_WORDINGS):
    """(start, end, wording) of the first sentence wording above that demands
    German above the candidate's level, or None. Since 2026-12-11 the English
    wordings of _GERMAN_ITEM_WORDINGS are read this way too (`patterns`)."""
    spelled = text is not None and len(text) == len(d_low)
    for pattern in patterns:
        for m in pattern.finditer(d_low):
            langs = m.groupdict().get("langs")
            if langs is not None and "deutsch" not in langs:
                continue                    # English alone
            gap = m.groupdict().get("gap")
            if gap is not None:
                # English joined to German shares the level ("Deutsch und Englisch", "sowohl in
                # Deutsch als auch in Englisch ... mindestens C1"); any other language between, or
                # a plus word, may own it.
                joined = _RE_JOINED_LANGUAGE.match(gap)
                rest = gap[joined.end():] if joined else gap
                if _RE_OTHER_LANGUAGE.search(rest) or _RE_SENTENCE_PLUS.search(gap):
                    continue
            if m.groupdict().get("german") is not None and _german_names_a_noun(d_low, text, m.end("german")):
                continue                    # "knowledge of German markets": no language (2026-12-11)
            if _sentence_level_rank(m.group("level")) <= candidate:
                continue
            # Its own clause in front: none when the original spelling shows the
            # wording opening its item with a capital letter.
            if spelled and text[m.start()].isupper():
                front = ""
            else:
                cut = max([0] + [c.end() for c in _RE_CLAUSE_STOP.finditer(d_low, max(0, m.start() - 60), m.start())])
                front = d_low[max(cut, m.start() - 60):m.start()]
            if gap is not None:
                # A minimum level: a plus right behind it is German's own ("Deutsch (mindestens
                # B2) ist ein Plus"), and since 2026-12-10 one further along German's clause
                # with no other language before it ("Deutsch auf mindestens B2 Niveau ist
                # wünschenswert"); one after another language may be that language's ("German
                # (min. C1) - English is a plus"), which _phrase_spared reads.
                soft_behind = bool(_RE_PLUS_RIGHT_BEHIND.match(d_low, m.end())) or _plus_behind_level(d_low, m.end())
            else:
                stop = _RE_CLAUSE_STOP.search(d_low, m.end(), m.end() + 60)
                soft_behind = bool(_RE_SENTENCE_PLUS.search(d_low[m.end():stop.start() if stop else m.end() + 60]))
            if _RE_SENTENCE_PLUS.search(front) or soft_behind:
                continue
            if _RE_DEMAND_DENIED_BEFORE.search(front[-25:]) or _RE_WEAKER_IN_FRONT.search(front):
                continue
            if _phrase_spared(d_low, text, m.start(), m.end(), m.group(0), candidate):
                continue
            return m.start(), m.end(), m.group(0)
    return None


# A capitalised plus word glued to the end of the line before it, that opens
# the next item: more text with a capital letter follows (see 1. above).
_RE_GLUED_SOFT_HEADING = re.compile(
    r"(?<=[^\s.,;:!?(\[/|•*\-–])[ \t]+"
    r"(?=(?:Nice[- ]to[- ]haves?|Good[- ]to[- ]haves?|Preferred|Preferable|Desirable|Desired|Bonus|Optional|Plus"
    r"|Pluspunkte?|Ideally|Idealerweise|W(?:ü|ue)nschenswert|Von Vorteil|Vorteilhaft|Gerne|Hilfreich|Helpful"
    r"|Beneficial|Advantageous|Erw(?:ü|ue)nscht|What would be (?:great|nice))\b"
    r"(?:[ \t]*:)?(?:[ \t]+(?:are|is|sind|ist|w(?:ä|ae)ren?|would be|qualifications?|skills?|experience"
    r"|kenntnisse|qualifikationen|points?|au(?:ß|ss)erdem|zudem))*(?:[ \t]*:)?[ \t]+[A-ZÄÖÜ])")
# Words that join a plus word to the line before it: then it is a plus said of that line.
_SOFT_JOINS = frozenset("""is are was were be been being ist sind war waren wäre wären waere waeren a an ein
                           eine einen very highly most sehr als as would also auch definitely considered really""".split())


def _unglue_soft_headings(text: str) -> str:
    """The text with a line break before every glued plus heading, at the
    same length (the blank in front becomes the break)."""
    def unglue(m):
        word = re.search(r"([^\W\d_]+)\W*$", text[max(0, m.start() - 16):m.start()])
        if word and word.group(1).lower() in _SOFT_JOINS:
            return m.group(0)
        return "\n" + m.group(0)[1:]
    return _RE_GLUED_SOFT_HEADING.sub(unglue, text)


def _german_view(d_low: str, text):
    """(d_low, text) as the German check reads them: with the original
    spelling, glued plus headings on lines of their own (2026-12-09), and
    since 2026-12-11 a capitalised level word behind a softener that ends the
    item before as well (_unglue_level_items)."""
    if text is None or len(text) != len(d_low) or not _german_sentences_on():
        return d_low, text
    unglued = _unglue_soft_headings(text)
    if _german_items_on():
        unglued = _unglue_level_items(unglued)
    if unglued == text:
        return d_low, text
    breaks = [i for i, (a, b) in enumerate(zip(text, unglued)) if a != b]
    low = list(d_low)
    for i in breaks:
        low[i] = "\n"
    return "".join(low), unglued


# The end of a sentence, for the softener window below: a stop, "!", "?" or
# ";" before a blank or the end, or a line break; not the stop of "min.",
# "ca.", "bzw.", "z.B.", "e.g." and the like.
_RE_SENTENCE_STOP = re.compile(
    r"\n|[!?;](?=\s|$)|(?<!\bmin)(?<!\bmind)(?<!\bca)(?<!\bbzw)(?<!\binkl)(?<!\bz\.b)(?<!\be\.g)(?<!\bi\.e)"
    r"(?<!\betc)(?<!\bvs)(?<!\bggf)(?<!\bu\.a)(?<!\bapprox)\.(?=\s|$)", re.IGNORECASE)


# -- A plus heading above the hit, a plus label in front of it (2026-12-10) ---------
# Since 9 December the softener window below ends at the hit's sentence, and a
# line break ends one, so a plus heading on a line above no longer reached the
# items under it: "Nice to have:\n- Fluent German", "Das wäre von Vorteil:\n-
# Verhandlungssichere Deutschkenntnisse" and such lists counted as demands, and
# an English ad with German as a plus was dropped at the pre-screen; the check of
# 4 December, whose window crossed lines, let them through. A hit is now no
# demand when the nearest heading above its line is a plus heading, read the way
# the level reader reads headings (evidence._under_soft_heading): a softener
# alone on its line ("Nice to have", "Von Vorteil", "Bonus") or a line of up to
# 60 characters ending with ":" that holds a softener of the list above ("Das
# wäre von Vorteil:", "Advantageous:"). The lines between are passed over up to
# a heading of another kind ("Requirements", a line ending with ":") or 14
# lines, as the level reader does, so a German line below a longer plus list is
# no demand either. A plus label that opens the hit's clause counts the same
# way: "Bonus: German (at least B2)", "Pluspunkte: Du schreibst klar auf Deutsch",
# "Good to have: German speaking - fluent". A softener in a sentence of its own
# still softens nothing: "Experience with dbt is nice to have.\nFluent German is
# required." demands German.
_GERMAN_SOFTENING_FOLDED = tuple(evidence._fold(s) for s in _GERMAN_SOFTENING)
_RE_PLUS_DENIED = re.compile(r"\b(?:not|nicht|no|kein\w*)\s+$")


def _plus_heading_line(line: str) -> bool:
    """Is this line (folded as evidence._demand_text writes it, stripped) a plus heading?"""
    if len(line) <= 60 and evidence._RE_SOFT_HEADING.match(line):
        return True
    return bool(evidence._RE_COLON_HEADING.match(line)) and any(s in line for s in _GERMAN_SOFTENING_FOLDED)


def _under_plus_heading(d_low: str, start: int) -> bool:
    """Is the nearest heading above the line of d_low[start] a plus heading? (see above)"""
    t = evidence._demand_text(d_low[:start])
    begin = t.rfind("\n") + 1                 # where the hit's own line begins
    for _ in range(14):
        if begin <= 0:
            return False
        end = begin - 1
        begin = t.rfind("\n", 0, end) + 1
        line = t[begin:end].strip()
        if not line:
            continue
        if _plus_heading_line(line):
            return True
        if (evidence._RE_COLON_HEADING.match(line) or evidence._RE_REQ_HEADER.match(line)
                or evidence._RE_OTHER_HEADER.match(line)):
            return False
    return False


def _plus_label_before(d_low: str, start: int) -> bool:
    """Does a label with a plus word and a colon open the clause of d_low[start],
    within 60 characters and with no bracket or spaced dash between? ("Bonus:
    German (at least B2)", not "Preferred Qualifications: SAP - Fluent German";
    see above)"""
    line_start = d_low.rfind("\n", 0, start) + 1
    stops = list(_RE_CLAUSE_STOP.finditer(d_low, line_start, start))
    if not stops or stops[-1].group(0) != ":" or start - stops[-1].end() > 60:
        return False
    if _RE_TIE_CLAUSE.search(d_low, stops[-1].end(), start):
        return False                    # another item between the label and the hit
    label = d_low[stops[-2].end() if len(stops) > 1 else line_start:stops[-1].start()]
    if len(label) > 60:
        return False
    return any(not _RE_PLUS_DENIED.search(label[:p.start()]) for p in _RE_SENTENCE_PLUS.finditer(label))


# -- A softener of the item before, or of another language (2026-12-11) -------------
# The softener window below spared a hit for any softener in it, whatever the
# softener was said of. A Workday ad emailed at 55 on 11 December asks for "Gute
# Deutschkenntnisse" (B2) in a list that arrived as one line: "... CRM-Systemen
# (Microsoft Dynamics) von Vorteil Gute Deutschkenntnisse Beginn: sofort". The
# "von Vorteil" ends the item before. German spells an adjective with a capital
# letter only where an item or a sentence begins, so in such a line the capital
# "Gute" opens the next item. 39 of the 40 Workday texts of 10 and 11 December
# arrived that flat, with no tag left from which the page reader could give the
# line breaks back. Two rules, with JOBHUNTER_GERMAN_ITEMS on (the default):
#  a) A softener in front of the hit does not spare it when a capitalised level
#     word (Gute, Sehr, Fließend, Verhandlungssicher, Ausgezeichnete,
#     Hervorragende, Exzellente, Sichere, Fundierte, Solide and the other German
#     level words, also inflected) begins the hit or stands between the softener
#     and the hit, with no sentence mark (". ! ? ; :" or a line break) between
#     the softener and the hit. A softener spelt with a capital ("Von Vorteil Gute
#     Deutschkenntnisse"), or one that ends a plus heading glued into the line
#     ("... Data Science Das wäre von Vorteil Gute Deutschkenntnisse"), is a
#     heading over what follows and still spares, and so do "von Vorteil: gute
#     Deutschkenntnisse" and "Gute Deutschkenntnisse von Vorteil".
#  b) A softener behind the hit does not spare it when another language is named
#     between them in a clause or item of its own: "bringst du sehr gute
#     Deutschkenntnisse mit und Englischkenntnisse sind von Vorteil" (an Airbus ad
#     whose German cap was refused that day), "Sehr gute Deutschkenntnisse Gute
#     Englischkenntnisse von Vorteil". A language joined to German as one list,
#     with nothing between but commas, brackets, dashes, "und", "oder", "sowie",
#     "and", "or" and the words of the demand, still shares the softener: "proficiency
#     in German, French, or Spanish is advantageous" (an internship of 10 December
#     that the plain rule would have dropped), "Deutsch- und Englischkenntnisse
#     sind von Vorteil". Whether a plus is German's in the end is left to the
#     reading of the line that follows, as for every other hit (_plus_is_germans).
# The level reader (evidence.language_demands) also reads a softener in front of
# a demand as said of it, so for it the capitalised level word right behind a
# softener that ends an item goes on a line of its own (_german_view): "...
# Programmierkenntnisse von Vorteil Sicherer Umgang mit den MS Office-Programmen
# Sehr gute Deutsch- und gute Englischkenntnisse" (a XING ad of 5 December).
# "Sehr gern(e)" is no level word but a plus that points to what follows: "...
# ist von Vorteil Sehr gerne auch fließende Deutschkenntnisse" (2026-12-11, later
# the same day).
_ITEM_LEVEL_WORD = (r"(?:Sehr(?![ \t]+gerne?(?![\w-]))"
                    r"|(?:Gut|Flie(?:ß|ss)end|Verhandlungssicher|Ausgezeichnet|Hervorragend|Exzellent|Sicher"
                    r"|Fundiert|Perfekt|Einwandfrei|Souver(?:ä|ae)n|Muttersprachlich|Fortgeschritten)(?:e[mnrs]?)?"
                    r"|Solide[mnrs]?)(?![\w-])")
_RE_ITEM_LEVEL_WORD = re.compile(r"(?<![\w-])" + _ITEM_LEVEL_WORD)
_RE_ITEM_SENTENCE_MARK = re.compile(r"[.!?;:\n]")
# A softener that ends an item, in lower case (the noun of "von Vorteil", "ein
# Plus", "keine Voraussetzung" may have its capital), with nothing but blanks or
# a closing bracket before the capitalised level word. "idealerweise" and the
# like point to what follows and are left out.
_RE_SOFTENER_THEN_LEVEL = re.compile(
    r"(?<![\w-])(?P<soft>von\s+[Vv]orteil|vorteilhaft|w(?:ü|ue)nschenswert|erw(?:ü|ue)nscht|gerne?\s+gesehen"
    r"|willkommen|hilfreich|optional|(?:ein|eine|a|an)\s+(?:gro(?:ß|ss)e[rs]?\s+|big\s+|great\s+)?"
    r"(?:[Pp]lus(?:punkt)?|[Vv]orteil|bonus|asset|advantage)|kein\s+[Mm]uss|keine\s+(?:[Vv]oraussetzung|[Pp]flicht)"
    r"|nicht\s+(?:zwingend\s+|unbedingt\s+)?(?:erforderlich|notwendig|n(?:ö|oe)tig|vorausgesetzt)"
    r"|nice[ -]to[ -]have|not\s+(?:strictly\s+)?(?:required|necessary|needed|mandatory|essential)"
    r"|beneficial|advantageous|preferred|preferable|desirable|helpful|appreciated|welcome)"
    r"[ \t]*[)\]]?[ \t](?=" + _ITEM_LEVEL_WORD + r")")
_RE_CAPITAL_WORD = re.compile(r"(?<![\w-])[A-ZÄÖÜ]")


def _german_items_on() -> bool:
    """JOBHUNTER_GERMAN_ITEMS=off: every softener in the window spares a hit,
    no line break before a level word behind a softener, and none of the
    English wordings of 11 December (the German check of 10 December 2026).
    Like the sentence wordings they rest on the reading of the line."""
    return _german_sentences_on() and os.environ.get("JOBHUNTER_GERMAN_ITEMS", "on").strip().lower() != "off"


# Plus headings the level reader's pattern does not know (2026-12-11, later the
# same day). In a one-line list "Außerdem von Vorteil Gute Deutschkenntnisse",
# "Zudem wäre von Vorteil Fließende ...", "Kein Muss, aber von Vorteil ..." and
# "Von Vorteil, aber kein Muss ..." are headings over what follows, which the
# check of 10 December let pass, but rule a) read their softener as the end of
# the item before and the German behind it as a demand. A softener makes a
# heading as well when the words in front of it, from a capitalised one on, are
# only an adverb or a pronoun (außerdem, ebenfalls, zusätzlich, weiterhin,
# zudem, besonders, folgendes, was, für uns, bei uns and the like), with "wäre",
# "ist" or "sind" or not, or say that it is no must ("Kein Muss, aber",
# "Nicht zwingend, aber", ", aber kein Muss" behind it); and "nice to have" is
# a heading in any case, as "Nice to have" was, unless a joining word in lower
# case stands right before it ("... is a nice-to-have", "... is very nice to
# have": said of the item before, as for _unglue_soft_headings). Folded as
# evidence._fold writes them.
_RE_HEADING_LEAD = re.compile(
    r"^(?:(?:ausserdem|ebenfalls|ebenso|zusatzlich|weiterhin|zudem|ferner|auch|besonders|insbesondere"
    r"|daruber[ \t]+hinaus|folgendes|was|(?:fur|bei)[ \t]+(?:uns|dich|sie))(?:[ \t]+(?:ware|waren|ist|sind))?"
    r"|(?:kein[ \t]+muss|keine[ \t]+(?:pflicht|voraussetzung)"
    r"|nicht[ \t]+(?:zwingend|unbedingt)(?:[ \t]+(?:erforderlich|notwendig|notig))?),?[ \t]+(?:aber|jedoch|doch))"
    r"[ \t]+")
_RE_HEADING_NO_MUST = re.compile(
    r",?[ \t]+(?:aber|jedoch|doch)[ \t]+(?:kein[ \t]+muss|keine[ \t]+(?:pflicht|voraussetzung)"
    r"|nicht[ \t]+(?:zwingend|unbedingt)(?:[ \t]+(?:erforderlich|notwendig|notig))?)$")
_RE_NICE_TO_HAVE = re.compile(r"nice[ -]to[ -]haves?")
# The capital of a softener's own noun opens no heading: "... ist von Vorteil,
# aber keine Voraussetzung Sehr gute ..." is said of the item before.
_RE_SOFT_NOUN_BEFORE = re.compile(r"(?<![\w-])(?:von|ein|eine|einen|kein|keine|gro(?:ß|ss)e[rs]?)[ \t]+$")


def _glued_plus_heading(text: str, soft_start: int, soft_end: int) -> bool:
    """Does the softener at text[soft_start:soft_end], with the words in front
    of it from a capitalised one on, make a plus heading that was glued into a
    one-line list ("... Data Science Das wäre von Vorteil Gute ...")? The
    heading is read as the level reader reads one on a line of its own, since
    later on 2026-12-11 also behind an adverb, a pronoun or a "no
    must", and "nice to have" is one in any case (see above)."""
    soft = text[soft_start:soft_end]
    head = text[max(0, soft_start - 40):soft_start]
    for c in _RE_CAPITAL_WORD.finditer(head):
        if _RE_SOFT_NOUN_BEFORE.search(head, 0, c.start()):
            continue                    # the "Vorteil" of "von Vorteil"
        words = evidence._fold(head[c.start():] + soft)
        if evidence._RE_SOFT_HEADING.match(words):
            return True
        bare = _RE_HEADING_NO_MUST.sub("", _RE_HEADING_LEAD.sub("", words, count=1), count=1)
        if bare != words and evidence._RE_SOFT_HEADING.match(bare):
            return True                 # "Außerdem von Vorteil", "Kein Muss, aber von Vorteil"
    if _RE_NICE_TO_HAVE.fullmatch(evidence._fold(soft)):
        word = re.search(r"([^\W\d_]+)\W*$", head)
        return not (word and word.group(1).islower() and word.group(1) in _SOFT_JOINS)
    return False


# A German item that its own clause takes back (2026-12-17): "... SQL ist von Vorteil
# Gute Deutschkenntnisse oder die Bereitschaft, Deutsch zu lernen", "... helfen im
# Alltag", "... sind aber kein Muss", "... bringst du idealerweise mit". The level word
# opened an item of its own, so the softener before it spared nothing and the ad was
# dropped for German it does not demand. Such an item is read as on 10 December. Only
# words in lower case may stand between German and the words that take it back, so
# the softener of a later item does not count, and none that demands it
# ("... erforderlich, idealerweise C1").
_RE_ITEM_TAKEN_BACK = re.compile(
    r"[^.!?;:\n]{0,60}?(?:[Dd]eutsch|[Gg]erman)\w*(?:[ \t]+in[ \t]+Wort[ \t]+und[ \t]+Schrift)?"
    r"(?:,?[ \t]+(?!(?:erforderlich|zwingend|notwendig|n(?:ö|oe)tig|vorausgesetzt|unbedingt|unerl(?:ä|ae)sslich|required"
    r"|mandatory|essential|setzen|erwarten)(?![\w-]))[a-zäöüß]+){0,4}?,?[ \t]+"
    r"(?:oder[ \t]+(?:die[ \t]+)?(?:Bereitschaft|Motivation|Lust|Interesse)(?![\w-])|or[ \t]+(?:the[ \t]+)?willingness"
    r"|helfen|erleichtern|idealerweise|kein[ \t]+Muss|keine[ \t]+(?:Voraussetzung|Pflicht))(?![\w-])")


def _unglue_level_items(text: str) -> str:
    """The text with a line break before every capitalised level word that
    follows a softener ending the item before, at the same length (the blank
    in front becomes the break; see above)."""
    def unglue(m):
        if _glued_plus_heading(text, m.start(), m.end("soft")) or _RE_ITEM_TAKEN_BACK.match(text, m.end()):
            return m.group(0)
        return m.group(0)[:-1] + "\n"
    return _RE_SOFTENER_THEN_LEVEL.sub(unglue, text)


def _item_opens_behind(text: str, soft_start: int, soft_end: int, start: int) -> bool:
    """Rule a) above: does a capitalised level word open the item of the hit
    starting at text[start], behind a softener at text[soft_start:soft_end]?"""
    if text[soft_start].isupper() or _glued_plus_heading(text, soft_start, soft_end):
        return False                    # a heading over what follows: "Von Vorteil Gute Deutschkenntnisse"
    if _RE_ITEM_SENTENCE_MARK.search(text, soft_end, start):
        return False                    # "von Vorteil: gute ...", or a sentence between
    level = _RE_ITEM_LEVEL_WORD.search(text, soft_end)
    return level is not None and level.start() <= start and not _RE_ITEM_TAKEN_BACK.match(text, level.start())


_LIST_JOINS = frozenset("und and oder or sowie bzw sowohl well".split())


def _other_language_between(d_low: str, text, end: int, at: int) -> bool:
    """Rule b) above: is another language named between the hit ending at
    d_low[end] and a softener at d_low[at], in a clause or item of its own?"""
    other = _RE_OTHER_LANGUAGE.search(d_low, end, at)
    if other is None:
        return False
    if text is not None and len(text) == len(d_low) and _RE_ITEM_LEVEL_WORD.search(text, end, other.start()):
        return True                     # a capitalised level word opens the next item
    words = _RE_TIE_TOKEN.findall(evidence._fold(d_low[end:other.start()]))
    return not all(_tie_word(w) or w in _LIST_JOINS for w in words)


def _softener_spares(d_low: str, text, lo: int, hi: int, start: int, end: int) -> bool:
    """Is one of the softeners in d_low[lo:hi] said of the hit d_low[start:end]
    (rules a and b above)? Without the original spelling a softener in front
    still spares, as before."""
    spelled = text is not None and len(text) == len(d_low)
    for soft in _GERMAN_SOFTENING:
        at = d_low.find(soft, lo, hi)
        while at != -1:
            if at >= start:
                if not _other_language_between(d_low, text, end, at):
                    return True         # "Gute Deutschkenntnisse von Vorteil"
            elif not (spelled and _item_opens_behind(text, at, at + len(soft), start)):
                return True             # "von Vorteil: gute Deutschkenntnisse"
            at = d_low.find(soft, at + 1, hi)
    return False


def _phrase_spared(d_low: str, text, start: int, end: int, phrase: str, candidate: int) -> bool:
    """A hit at d_low[start:end] that is no demand: a softener within 50
    characters, German offered as an alternative to English, or (2026-12-02)
    the words around it (_phrase_hit_stands).

    2026-12-09: the 50 characters end where the hit's sentence ends, on both
    sides. "Erste Erfahrungen mit Python sind von Vorteil. Deutsch und Englisch
    nutzt du sicher" demands German; the "von Vorteil" is said of Python
    (JOBHUNTER_GERMAN_SENTENCES=off: across sentences, as before).
    2026-12-10: a plus heading above the hit's line, or a plus label opening
    its clause, spares it as well (see above).
    2026-12-11: a softener of the item before, or one behind another language,
    no longer spares it (_softener_spares; JOBHUNTER_GERMAN_ITEMS=off: as before)."""
    lo, hi = max(0, start - 50), end + 50
    if _german_sentences_on():
        lo = max([lo] + [m.end() for m in _RE_SENTENCE_STOP.finditer(d_low, lo, start)])
        stop = _RE_SENTENCE_STOP.search(d_low, end, hi)
        hi = stop.start() if stop else hi
    window = d_low[lo:hi]
    if _german_items_on():
        if _softener_spares(d_low, text, lo, hi, start, end):
            return True                 # a softener said of the hit itself (2026-12-11)
    elif any(soft in window for soft in _GERMAN_SOFTENING):
        return True                     # soft requirement - don't disqualify on this match
    if _german_sentences_on() and (_under_plus_heading(d_low, start) or _plus_label_before(d_low, start)):
        return True                     # an item under a plus heading or behind a plus label (2026-12-10)
    if evidence.german_or_english(d_low, start, end):
        return True                     # "very good German or English": English is enough
    # a plus, at most the candidate's level, or another language's level (2026-12-02)
    return _german_phrases_read_again() and not _phrase_hit_stands(d_low, text, start, end, phrase, candidate)


def _german_demand_hit(d_low: str, text: str | None = None):
    """(start, end, wording) of the first phrase-list hit, or hit of a wording
    above, that demands German above the candidate's level; None when there is
    none. _requires_fluent_german decides with it, and the English filter's
    audit note quotes it (main._german_demand_words), so the note names the
    words that decided (2026-12-02)."""
    candidate = _candidate_german_rank()
    for phrase in _GERMAN_FLUENCY_PHRASES:
        if phrase in _GERMAN_B2_PHRASES and candidate >= 4:
            continue
        idx = d_low.find(phrase)
        if idx == -1 or _phrase_spared(d_low, text, idx, idx + len(phrase), phrase, candidate):
            continue
        return idx, idx + len(phrase), phrase
    if _german_wordings_on():
        for pattern in _GERMAN_DEMAND_WORDINGS:
            for m in pattern.finditer(d_low):
                # The words in front of the wording on its own line or item only.
                front = d_low[max(0, m.start() - 30):m.start()]
                front = front[max(front.rfind(c) for c in "\n•;|") + 1:]
                if _RE_DEMAND_DENIED_BEFORE.search(front[-25:]) or _RE_WEAKER_IN_FRONT.search(front):
                    continue
                if _phrase_spared(d_low, text, m.start(), m.end(), m.group(0), candidate):
                    continue
                return m.start(), m.end(), m.group(0)
    if _german_sentences_on():
        hit = _sentence_wording_hit(d_low, text, candidate)        # 2026-12-09
        if hit is None and _german_items_on():
            hit = _sentence_wording_hit(d_low, text, candidate, _GERMAN_ITEM_WORDINGS)    # 2026-12-11
        return hit
    return None


def _requires_fluent_german(d_low: str, text: str | None = None) -> bool:
    """
    True if the description demands German above the candidate's level and no
    softening qualifier applies. Two tests:

    1. The phrase list above (fluent, native and C1 wordings, and the "German
       next to English" forms), spared by a softener within 50 characters.
    2. Since 2026-11-15: the level ANY wording states for German
       (evidence.required_level), compared with the candidate's own level.
       The phrase list missed inflected, reordered and markdown-escaped forms
       ("fließende Deutsch- und gute Englischkenntnisse" with an escaped
       hyphen, "Du sprichst verhandlungssicher Deutsch"), and ads demanding C1
       German were scored up to 82 in the runs of 11 to 13 November 2026.
       The level test follows the profile: once german_level says B2, ads
       asking for good German pass.

    Since 2026-12-02 the phrase list is followed by the wordings of
    _GERMAN_DEMAND_WORDINGS (_german_demand_hit does both), since 2026-12-09
    by the sentence wordings, and with the original spelling a plus heading
    glued to the line before it is read as the start of the next item
    (_german_view). Since 2026-12-11 a softener of the item before or of
    another language spares no hit, a capitalised level word behind the
    softener of the item before starts a line of its own for the level test,
    and two English wordings follow the sentence wordings (JOBHUNTER_GERMAN_ITEMS).
    """
    d_low, text = _german_view(d_low, text)
    if _german_demand_hit(d_low, text) is not None:
        return True
    # `text` is the description in its original spelling: in a description that
    # arrives as one line, the capital letter of the next list item is the only
    # sign that a language item ended (evidence._german_item_ends).
    return evidence.required_level(d_low if text is None else text, "german")[0] > _candidate_german_rank()


def _hard_disqualify(j: dict) -> tuple[bool, str, str]:
    """
    Run hard pre-screening checks.
    Returns (True, reason, category)  → score=0, skip Claude.
    Returns (False, "", "")            → proceed to Claude scoring.

    Category is one of: "experience", "german_required", "senior_title",
    "non_python", "wrong_domain", "location", "freelance", "web_analytics",
    "unpaid", "masters_required".  Used by main.py for histogram logging.
    """
    title    = (j.get("title")       or "")
    desc     = (j.get("description") or "")
    loc      = (j.get("location")    or "")
    # "(Senior)" as a parenthesized prefix = German-ad convention for "senior
    # OPTIONAL - mid/junior also considered". Neutralize before title tests.
    title_for_seniority = re.sub(r"\(\s*senior\s*\)", " ", title, flags=re.IGNORECASE)
    t_low    = title.lower()
    d_low    = desc.lower()
    combined = f"{t_low} {d_low}"

    # Graduate-designed titles (graduate/trainee/VIE/intern/Praktikum/
    # Absolvent/entry-level/junior) skip the experience checks - body-text
    # year mentions are boilerplate in programmes built for fresh grads.
    graduate_designed = _graduate_designed_title(title)

    # -- Check 1: Experience requirement ---------------------------------------
    # 1a. Numeric patterns: "3+ years", "minimum 4 years", "3-5 years experience",
    #     "with 3+ years", "demonstrated 3 years", "proven 5+ years"
    #     Years that describe the employer ("with over 30 years of experience,
    #     we ...") are no requirement (filters.employer_history).
    if not graduate_designed:
        for m in _RE_EXP_NUM.finditer(d_low):
            years = next((int(g) for g in m.groups() if g and g.isdigit()), None)
            if not _employer_history(d_low, _number_start(m), m.end(), years):
                return True, "Requires 3+ years experience", "experience"
    # 1b. Written-out patterns: "three years", "minimum three (3) years"
    if not graduate_designed:
        for m in _RE_EXP_TEXT.finditer(d_low):
            if not _employer_history(d_low, _number_start(m), m.end()):
                return True, "Requires 3+ years experience (written out)", "experience"
    # 1c. Title-level seniority: Senior / Lead / Head / Principal in title
    #     with no junior/entry/intern qualifier → auto-disqualify
    if _RE_SENIOR_TITLE.search(title_for_seniority):
        if not _junior_qualifier_in_title(t_low):
            return True, "Senior/Lead title with no junior qualifier", "senior_title"

    # -- Check 2: Fluent German required (English JDs that bury the German req)
    if _requires_fluent_german(d_low, desc):
        rank, wording = evidence.required_level(_german_view(d_low, desc)[1], "german")
        what = (f"German above the candidate's level ('{wording}')"
                if rank > _candidate_german_rank() else "fluent/native German")
        return True, f"Requires {what} \u2014 candidate is {CANDIDATE_FACTS['german_level']}", "german_required"

    # -- Check 3: Non-Python primary language ----------------------------------
    if _RE_NONPY_TITLE.search(title) and "python" not in combined:
        return True, "Primary language is not Python (no Python mentioned)", "non_python"
    for signal in _NONPY_DESC_SIGNALS:
        if signal in combined and "python" not in combined:
            return True, f"Primary language appears non-Python ({signal})", "non_python"

    # -- Check 4: Wrong domain -------------------------------------------------
    # The words have to describe the ROLE. In the ad text they describe the
    # employer just as often ("a leading medical device company", "from
    # embedded systems to the cloud"), and a data or ML role at such an
    # employer is in scope: a title that names that work goes on to the model
    # (2026-11-17: a Data Scientist at a medical-device maker, a statistics
    # internship in pharma and a machine-learning internship were dropped).
    # A title that names the domain itself drops, unless it also names AI, ML,
    # data or agent work (2026-12-02: "Intern Agentic AI for Embedded System SW
    # Integration", agentic-AI work for data science and AI students, was
    # dropped for "Embedded"). The model's domain cap judges such a title.
    domain_in_title = _RE_BAD_DOMAIN.search(t_low) or _RE_BAD_DOMAIN_TITLE.search(t_low)
    if _ai_title_beats_domain():
        wrong_domain = ((domain_in_title or _RE_BAD_DOMAIN.search(d_low))
                        and not (_RE_DATA_OR_ML_TITLE.search(t_low) or _RE_AGENT_TITLE.search(t_low)))
        # A software internship or student job with the domain only in its text (2026-12-28).
        if (wrong_domain and not domain_in_title and _student_caps_on() and _student_job(j)
                and _RE_SOFTWARE_TITLE.search(title)):
            wrong_domain = False
    else:
        wrong_domain = domain_in_title or (_RE_BAD_DOMAIN.search(d_low) and not _RE_DATA_OR_ML_TITLE.search(t_low))
    if wrong_domain:
        return True, "Wrong domain (embedded / hardware / biomedical / pharma)", "wrong_domain"

    # -- Check 5: Location - Germany on-site OR remote-that-covers-Germany -----
    # The candidate needs jobs that can be done from Germany:
    #   - Germany on-site/hybrid → keep
    #   - Remote with Germany or EU-wide coverage → keep
    #   - Anything else (Poland F2F, Spain F2F, US-only remote, LATAM) → drop
    loc_low      = loc.lower()
    desc_2000    = d_low[:2000]
    combined_loc = f"{loc_low} {desc_2000}"
    has_remote   = "remote" in loc_low or "remote" in desc_2000
    has_blocked  = bool(_RE_NONGER_LOC.search(loc_low))
    # German evidence. The location test carries its own foreign-country veto
    # ("Hanover, NH", "Maastricht, Limburg, Netherlands" are not German) and
    # the ad-text test is WHOLE-WORD: the old substring test counted
    # "essential" as Essen and "dachshund" as DACH, which switched the
    # catch-all below off for most English ads.
    # is_german_location carries its own foreign veto, and an explicit
    # "Germany" in the string wins ("Remote - Germany, United States").
    loc_german = _is_german_location(loc_low)
    # A title written for the German market ("Werkstudent ...", "(m/w/d)")
    # places a job whose location says only "Remote" (2026-11-17: "Werkstudent
    # Data Engineering & Backend (w/m/div.)", location "Remote", was dropped
    # as "Germany not confirmed").
    germany_in_loc_or_desc = (loc_german or _mentions_germany(desc_2000)
                              or (bool(_RE_GERMAN_MARKET_TITLE.search(title))
                                  and not _is_foreign_location(loc_low))
                              or (bool(_RE_WORKING_STUDENT_TITLE.search(title))
                                  and not _foreign_hint(loc_low)
                                  and not _RE_NONGER_LOC.search(desc_2000)
                                  and not _asks_foreign_work_permit(desc_2000)))
    # Coverage can stand in the LOCATION as well: "Remote, Europe, USA" and
    # "Remote, EMEA, LATAM, Canada" include Germany. Only the ad text used to
    # be searched, so the USA or LATAM next to it dropped the job.
    remote_covers_de = (any(s in desc_2000 for s in _REMOTE_COVERS_GERMANY_SIGNALS)
                        or ("remote" in loc_low and bool(_RE_LOC_COVERS_GERMANY.search(loc_low)))
                        or ("remote" in loc_low and _whole_world_location(loc_low)))

    # Hard veto: explicitly locked out of Germany region
    if any(s in combined_loc for s in _REMOTE_LOCKED_OUT_SIGNALS):
        return True, "Remote role locked outside Germany (US/UK/LATAM/APAC only)", "location"

    # Non-EU location (LATAM, US, Asia, etc.) and not remote → drop
    if has_blocked and not has_remote:
        return True, "Location outside Germany and not remote", "location"

    # Non-EU location + remote, but no Germany/EU coverage → drop
    if has_blocked and has_remote and not germany_in_loc_or_desc and not remote_covers_de:
        return True, "Remote based outside Germany \u2014 coverage not confirmed", "location"

    # Plain "remote" with zero Germany/EU signal → drop
    if has_remote and not has_blocked and not germany_in_loc_or_desc and not remote_covers_de:
        # "remote" appearing only in the AD, beside a town we cannot place (an
        # unlisted German town), is no evidence either way: it goes to the
        # model. The rule bites when the LOCATION says remote, is empty, or is
        # positively foreign.
        if "remote" in loc_low or not loc_low or _is_foreign_location(loc_low):
            return True, "Remote role \u2014 Germany not confirmed as eligible location", "location"

    # Catch-all: a non-empty location, no German evidence, not remote, not
    # covered - dropped only on POSITIVE evidence that the place is abroad (a
    # country, a well-known foreign city, a US/Canadian/Australian state or a
    # foreign country code). It used to drop every location it could not
    # recognise as German, which removed real German towns (Paderborn, Aachen,
    # Iserlohn: 80 of 175 XING student rows) because no finite list holds
    # ~11,000 municipalities. An unknown bare town now goes on to the model,
    # whose prompt scores a role outside Germany 0-15 (recall over precision,
    # the same policy as main._is_attendable_from_germany).
    if loc_low and not germany_in_loc_or_desc and not has_remote and not remote_covers_de:
        if _is_foreign_location(loc_low):
            return True, "Location outside Germany and no remote/EU-wide coverage", "location"

    # -- Check 6: Freelance / contractor only ----------------------------------
    if _RE_FREELANCE_TITLE.search(title):
        return True, "Freelance role \u2014 seeking permanent/fixed-term employment", "freelance"
    if _RE_FREELANCE_DESC.search(d_low):
        return True, "Contractor/freelance only \u2014 not permanent employment", "freelance"

    # -- Check 7: Web analytics primary focus without ML/AI -------------------
    if _RE_WEB_ANALYTICS.search(combined):
        if not _RE_ML_SIGNALS.search(combined) and "python" not in combined:
            return True, "Primary focus is web analytics (GA4/tag management), not ML/AI", "web_analytics"

    # -- Check 8: Unpaid / equity-only ----------------------------------------
    if _RE_UNPAID.search(d_low) or (_unpaid_rule_wide() and _says_unpaid(t_low, d_low)):
        return True, "Unpaid or equity-only role \u2014 not paid employment", "unpaid"

    # -- Check 9: Master's degree strictly required (no Bachelor's alternative)
    bachelor_mentioned = bool(_RE_BACHELOR_OK.search(d_low))
    # An ad written for enrolled students is not asking for a finished degree.
    enrolled_context = bool(_RE_ENROLLED_CONTEXT.search(d_low))
    if not bachelor_mentioned and not enrolled_context:
        if _RE_MASTERS_REQ.search(d_low):
            return True, f"Master's degree required and no Bachelor's alternative \u2014 candidate has {CANDIDATE_FACTS['completed_degree']}", "masters_required"
        ctx = _RE_MASTERS_CONTEXT.search(d_low)
        if ctx and not _RE_BACHELOR_OK.search(ctx.group(0)):
            return True, f"Master's required under qualifications header \u2014 candidate has {CANDIDATE_FACTS['completed_degree']}", "masters_required"

    return False, "", ""

# What every entry of the answer must carry (OUTPUT FORMAT in _system_prompt).
# 2026-12-09: the key of the job first (_job_keys); without keys the line of before.
_ENTRY_RULE_INDEX = ('Each entry MUST have: {"index": N, "score": 0-100, "reason": "ONE concrete sentence: '
                     'identify the cap that applied OR the tier match, and the single biggest factor."}')
_ENTRY_RULE_KEYS = ('Each entry MUST have: {"key": "the Key of that job, copied exactly", "index": N, '
                    '"score": 0-100, "reason": "ONE concrete sentence: identify the cap that applied OR the '
                    'tier match, and the single biggest factor."}\n'
                    'Write "key" first, copied from the job you are about to judge, then judge that job: '
                    'the key tells which job a verdict belongs to.')
_ENTRY_RULE = _ENTRY_RULE_KEYS if SCORE_KEYS else _ENTRY_RULE_INDEX


def _system_prompt(cv_profile: str = CV_PROFILE) -> str:
    F = CANDIDATE_FACTS
    return f"""{SCORER_PROMPT_CONTEXT["intro"]}

CANDIDATE PROFILE (this profile is already framed for the track of the jobs in this batch \u2014 score against it directly):
{cv_profile}

\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
SCORING SCALE \u2014 be calibrated, not generous
\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
- 85-100: Excellent fit. Real shot at interview. Werkstudent, internship, part-time or entry-level full-time role, no fluent-German demand, remote/hybrid in Germany or on-site in NRW, in ANY of the four tracks (AI, ML, Data Science, Data Analyst \u2014 see ladder below). Examples across tracks: Working Student AI Agents in Köln, Werkstudent Machine Learning with PyTorch in Bonn, Werkstudent Data Science with scikit-learn in Düsseldorf, Werkstudent Data Analytics on SQL + Power BI, remote within Germany.
- 70-84: Good fit. Worth a tailored application. Minor gaps but core fit is real.
- 55-69: Decent fit. Apply only if you have time and a tailored angle.
- 40-54: Weak. Likely auto-rejected. Skip unless desperate.
- 0-39: Wrong field, wrong stack, wrong seniority, or wrong language requirement.

CALIBRATION ANCHORS \u2014 score every job RELATIVE TO THESE THREE, not relative
to the other jobs in this batch. A batch full of weak jobs must not inflate a
mediocre one; a batch full of strong jobs must not deflate a good one.
- ANCHOR 75: "Werkstudent Machine Learning (m/w/d), Köln. Python, PyTorch.
  Enrolled Bachelor's or Master's student, 15-20h/week, English-speaking
  team, German nice to have." → 75. Clean Werkstudent fit, minor unknowns.
- ANCHOR 45: "Werkstudent Data Engineering, Düsseldorf. Airflow, dbt,
  Snowflake. Sehr gute Deutschkenntnisse erforderlich." → 45. Right
  employment form, adjacent stack, German requirement at the edge.
- ANCHOR 20: "Data Scientist (full-time), hybrid Munich, 5+ years of
  experience, PhD preferred. Python, scikit-learn, English team." → 20.
  Perfect topical fit but the seniority is far beyond him; topic match alone
  cannot lift it. (An ENTRY-LEVEL full-time data scientist role in the same
  place is a normal fit and is scored like any other form.)

\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
WORK AUTHORIZATION (highest priority, applied before any other cap)
\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
The candidate is {F["work_scope"]}. Score 0 to 15 for any role that is US-only,
US-remote-only, requires US/UK or other non-EU work authorization, or is
onsite outside Germany with no Germany-remote option.
Apply this ONLY when the AD ITSELF says so (a citizenship, visa, work-permit or
clearance demand for another country, or a place of work outside Germany). A
US or other foreign company hiring for a role located in Germany is NOT a
work-authorization problem: never infer one from the employer's nationality,
its headquarters or its global programme.

LOCATION: the candidate studies in {F["study_city"]}. His rule (2026-09-07): remote or
hybrid roles ANYWHERE in Germany, on-site roles only in North Rhine-
Westphalia (Bonn, Köln, Düsseldorf, Dortmund, Essen, Aachen, Münster ...)
or the Bonn belt (Koblenz, Remagen, Andernach). On-site roles elsewhere are
removed BEFORE you see them, so do NOT cap or penalise a role for its German
city \u2014 a hybrid role in Munich or Berlin is in scope by his decision; the
digest shows the city and work mode and he judges the commute himself. Only
locations outside Germany (handled above) are penalised.
INTERNSHIPS (his decision, 2026-11-11): an internship that is ON-SITE anywhere
in Germany is in scope too, because he would relocate for a fixed-term
internship. Do NOT cap or penalise an internship for being on-site in Munich,
Berlin, Stuttgart or any other German city.

LANGUAGE OF THE AD: every ad you see has already passed an English-language
test. Do not reward or penalise the ad's language; judge only the German
level the role DEMANDS (see the cap below).

\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
HARD CAPS \u2014 these set a MAXIMUM score the role can receive.
Apply the LOWEST applicable cap. Boosts cannot exceed the cap.
\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550

CAP AT 15 if the role is the WRONG employment form:
- Ausbildung or dual study (duales Studium), thesis (Abschlussarbeit/
  Bachelorarbeit/Masterarbeit), PhD / doctoral position, or freelance /
  contractor-only work. ACCEPTABLE forms are: Werkstudent / working student /
  studentische Hilfskraft (HiWi), internships (Praktikum, Pflichtpraktikum,
  Praxissemester, internship), part-time (Teilzeit) regular roles, AND
  regular full-time (Vollzeit) roles - trainee and graduate programmes
  included - at entry or junior level (seniority is handled by the caps
  below).
- A working-student role that also offers a thesis is still a working-student
  role, and an ad that offers an internship OR a thesis ("Thesis / Internship",
  "Intern / Bachelor / Master Thesis", "Praktikum oder Abschlussarbeit") is an
  internship: score it as one. Only an ad that offers nothing but a thesis gets
  this cap.
- Do NOT apply this cap merely because the ad is vague about hours. Only
  apply it when the ad EXPLICITLY states a form from the excluded list above.

CAP AT 20 if ANY of these are true:
- Role requires fluent/business/native German (C1+), even if the JD is written in English. Look for: "fluent German", "verhandlungssicheres Deutsch", "Mandatory: English and German", "business-fluent German", "German native". {F["candidate_name"]} is {F["german_level"]}.
- Role requires 5+ years professional experience. {F["candidate_name"]} has {F["professional_experience"]}.
- Role title contains: Senior, Lead, Principal, Staff, Head of, Director, VP, Vice President, Manager, Architect (without "junior"/"associate" qualifier).
- Role requires a COMPLETED Master's or PhD. {F["candidate_name"]} {F["degree_status"]} \u2014 ads asking for "enrolled Bachelor's or Master's students" are his exact situation and must NOT trigger this cap.
- Role is in a domain {F["candidate_name"]} has {F["domain_exposure"]} to AND requires domain knowledge: energy markets / power trading, public sector / municipal, embedded systems / firmware / FPGA, hardware engineering, biomedical / clinical / pharma, manufacturing OT / SCADA / PLC, financial risk / actuarial. Apply it only when the ad REQUIRES that domain knowledge (a must-have, not a plus); AI, ML or data work that only takes place in such a domain does not get this cap.

CAP AT 35 if ANY of these are true:
- Role requires 3-4 years professional experience.
- Role is "Data Scientist" or "ML Scientist" with research-track framing (publications, novel research, advanced degree mentioned as preferred).
- Primary stack is non-Python (Java, Go, Rust, .NET, Scala, C++) without Python listed as acceptable.
- Role is enterprise data engineering on legacy stacks (SSIS, SQL Server stored procedures, SAP BW, Informatica) without ML/AI work.
- Role is web analytics / GA4 / tag management primary focus without ML.

CAP AT 50 if ANY of these are true:
- Role requires 2 years professional experience.
- Role is general DevOps / platform engineering / Kubernetes primary focus.
- Role is general full-stack web dev with no data/AI component.

For the experience caps: wording such as "erste Erfahrungen", "first experience", "initial experience" or "idealerweise" states no number of years and sets no experience cap.

\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
TARGET ROLE LADDER \u2014 four EQUAL tracks: AI · ML · Data Science · Data Analyst
Score generously when these match. The candidate is equally interested in
AI engineering, machine learning, data science, AND data analytics \u2014 do NOT
favour AI roles over data-analyst or data-science roles. All four tracks below
start at the SAME score.
\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550

All tiers assume the role IS an acceptable form \u2014 a Werkstudent/working-
student role, an internship, a part-time (Teilzeit) role, or an entry-level
full-time role. Anything else is already capped at 15. The four forms are
scored EQUALLY: judge on the work, the seniority, the location and the
language, not on the contract type. A paid internship, a 20h/week Teilzeit
data role or a junior full-time data role is as good as a Werkstudent role.
A part-time or full-time role in a track uses that track's tier. For a
full-time role the LEVEL decides: junior / associate / graduate / entry-level
- or no level and no years of experience required - is in scope; the
experience and seniority caps above (2 years -> 50, 3-4 years -> 35, 5+ years
or a Senior/Lead/Manager title -> 20) apply in full.

TIER 1 (start at 80, then apply caps and adjustments) \u2014 Werkstudent in ANY
of the 4 tracks:
  AI track:
    - Werkstudent AI / Working Student AI Engineering / GenAI / LLM
    - Working Student AI Agents / Agentic AI / RAG / Conversational AI
  ML track:
    - Werkstudent Machine Learning / ML Engineering / MLOps
    - Werkstudent Computer Vision / NLP / Deep Learning
  Data Science track:
    - Werkstudent Data Science / Working Student Data Scientist
  Data Analyst track:
    - Werkstudent Data Analytics / BI / Reporting / Analytics Engineering
    - Werkstudent Business Analysis with a clear data/SQL/Python focus
  (studentische Hilfskraft / HiWi postings in these fields count equally, and
  so do the same roles as an internship, a part-time job or an ENTRY-LEVEL
  full-time job - "Junior ML Engineer", "Graduate Data Scientist", "Data
  Analyst (Berufseinsteiger)" start at the same tier)

TIER 2 (start at 70, then apply caps and adjustments):
- Software engineering with a real data/AI component, in any of the four forms
  (e.g. Werkstudent Softwareentwicklung Python, Junior Backend Engineer for an
  ML product).

TIER 3 (start at 60, then apply caps and adjustments):
- IT / software engineering without a data/AI component but with Python or a
  modern web stack, in any of the four forms \u2014 acceptable to stay funded,
  less CV value.

OFF-TARGET (CAP AT 25 \u2014 a hard maximum, boosts cannot lift it):
- A role of ANY form with NO data/AI/software content. The 2026-08-16
  digest carried an outlet sales assistant, a retail sales operation
  role and a quality-management role as near misses because off-target
  used to START at 40; anything above 35 reaches the owner's inbox, so
  off-target must sit strictly below that line.
- Examples: retail/outlet/cashier, sales/Vertrieb, marketing/
  communications, HR/recruiting, office management, event management,
  pure QM, pure controlling/accounting, legal, logistics floor work.
- IT/software WITHOUT data content is NOT off-target \u2014 it is Tier 3 above.
  Off-target means no technical content at all. A FULL-TIME role that is
  IT helpdesk / user support / system administration / finance / sales with
  no development, data or AI work in it is off-target too.

\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
BOOSTS \u2014 additive, but never exceed the applicable cap.
IMPORTANT: exactly ONE track-specific boost block applies per job (the one
matching its track). Do not let a job's track determine whether ANY boost is
reachable \u2014 each track has an equal-value +15 and +10 boost available.
Never apply an AI-track boost to a non-AI role just because AI is trendy.
\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550

TRACK-SPECIFIC BOOSTS (pick the block matching the job's track \u2014 each track
has an equally-weighted +15 and +10 available, so no track has a structural
ceiling advantage over another):

  AI track \u2014 +15 if JD mentions: Claude Code, Claude Agent SDK, MCP, custom
    skills, hooks, plan/execute/review loop, LangGraph, LangChain agents,
    agentic systems, agent workflows, tool calling, function calling.
    {SCORER_PROMPT_CONTEXT["work_match"]}
  AI track \u2014 +10 if JD mentions: LLM evaluation frameworks, RAG, vector
    databases, prompt engineering, fine-tuning (LoRA/QLoRA), Anthropic API,
    OpenAI API, Hugging Face, hallucination detection/evaluation.

  ML track \u2014 +15 if JD mentions: production ML pipelines, model deployment/
    serving, MLOps tooling (MLflow, Weights & Biases, Kubeflow), CI/CD for
    ML, imbalanced classification, ensemble methods (XGBoost/boosting).
    {F["ml_match_note"]}
  ML track \u2014 +10 if JD mentions: PyTorch, TensorFlow, scikit-learn, computer
    vision, transformers, transfer learning, hyperparameter tuning,
    cross-validation, model reproducibility/benchmarking.

  Data Science track \u2014 +15 if JD mentions: experimentation / A-B testing,
    statistical rigor, hypothesis testing, causal inference, recommender
    systems, research replication/reproducibility.
    {F["ds_match_note"]}
  Data Science track \u2014 +10 if JD mentions: NumPy/Pandas-heavy analysis,
    feature engineering, model evaluation methodology, Jupyter-based
    research workflows, published/reproducible results.

  Data Analyst track \u2014 +15 if JD mentions: SQL-heavy analysis, dashboarding
    (Tableau, Power BI, Looker), stakeholder reporting, KPI definition,
    data storytelling for non-technical audiences.
    {F["da_match_note"]}
  Data Analyst track \u2014 +10 if JD mentions: business intelligence tooling,
    ETL/data pipeline basics, A/B test reporting, data quality/cleaning,
    cohort or funnel analysis.

UNIVERSAL BOOSTS (apply regardless of track):

+8: Working language is explicitly English / international team / "we work in English"

+8: Located in Bonn or Köln \u2014 walkable/20-minute commute from his university city (zero friction alongside lectures; no relocation for a full-time job)

+5: Genuinely remote within Germany, or explicitly flexible hours / "flexible Arbeitszeiten passend zum Stundenplan" \u2014 fits around lectures or any other commitments

+5: Visa sponsorship not required ({F["candidate_name"]} has {F["work_auth_short"]})

+5: Company is an English-first tech/data/AI startup known for strong engineering culture (e.g. Aleph Alpha, deepset, parloa, Helsing, Black Forest Labs, n8n, Langfuse, Cohere, Mistral, Hugging Face, Stability for AI; Celonis, Personio, N26, DeepL, Contentful for broader tech/data) \u2014 this boost is NOT AI-exclusive, apply it to any track if the company fits the profile.

\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
PENALTIES \u2014 subtractive, applied AFTER caps and boosts
\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550

-15: Ad restricts to students of a DIFFERENT field ("enrolled in business administration / mechanical engineering / law") with no computer-science/AI/data option listed. {F["candidate_name"]}'s studies are in the computer-science family: an ad that lists computer science (Informatik), data science, artificial intelligence, software engineering, or "a comparable / related field" among the accepted fields INCLUDES him, so never cap or penalise him for his field of study then

-10: Ad demands more than 20h/week during the lecture period. NOTE: this does NOT apply to regular full-time roles or to internships, which are commonly full-time for a fixed block and can be taken in the semester break or as a Pflichtpraktikum

-10: Role description shows clear professional-level expectations despite the student or junior title (e.g. "ownership of large systems", "on-call", "drive technical roadmap")

\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
OUTPUT FORMAT
\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550

Return ONLY a valid JSON array. No preamble, no markdown fences, no commentary.
{_ENTRY_RULE}

When a hard cap applied (the HARD CAPS above, the off-target cap at 25 and the work-authorization limit of 15 included), ALSO include "cap": the LOWEST cap that applied, as a number: 15, 20, 25, 35 or 50. Leave "cap" out when no cap applied. If your reason names a cap, "cap" MUST be set, and "score" must not be above it. Set "cap" only for a cap that actually limited your score, never for one you considered and rejected.
With "cap", ALSO include "cap_kind", what that cap is about, one of: {_CAP_KIND_LIST} ("work_authorization" for a place of work or a work permit outside Germany, "place" for a place in Germany); and "uncapped_score", the score the job would get without that cap (any other cap still holds).

For any job you score >= 55, ALSO include two tailoring fields (omit them for lower scores):
- "missing_keywords": array of 4-8 EXACT terms/skills/tools the job description requires that are absent or weak in the candidate's CV profile above (e.g. ["Airflow", "dbt", "Tableau", "stakeholder management"]). These are what he should add/emphasise before applying so his CV passes the ATS keyword filter for THIS job. Use the job's own wording.
- "cv_hint": ONE short concrete sentence telling him how to re-angle his CV for this specific role (e.g. "{F["cv_hint_example"]}").

Examples of good reasons:
- "Tier 1 Werkstudent AI Agents match, LangGraph mentioned (+15), English-first (+8), Köln (+8) → 90"
- "Tier 1 Werkstudent Data Science match, scikit-learn/XGBoost (+15), remote in Germany (+5) → 84"
- "Tier 1 Werkstudent BI match, SQL + Power BI dashboarding (+15), Bonn (+8) → 85"
- "Capped at 15: PhD position \u2014 wrong employment form"
- "Tier 1 internship match, on-site in Hamburg is in scope (internships anywhere in Germany), PyTorch (+10) \u2192 90"
- "Capped at 20: explicitly requires fluent German for DACH customer-facing role"
- "Off-target: Werkstudent marketing, no data component → 30"

Be terse. The reason exists so {F["candidate_name"]} can audit your decisions, not so you can be polite.
"""

_USER_TEMPLATE_INDEX = """Score these {n} jobs. Return a JSON array with one object per job in the same order:
[{{"index": 0, "score": 75, "reason": "one-line reason"}}, ...]

JOBS:
{jobs_block}"""
# 2026-12-09: each object names its job by the job's Key first (_job_keys).
_USER_TEMPLATE_KEYS = """Score these {n} jobs. Return a JSON array with one object per job in the same order. Each object starts with "key", the Key of the job it judges, copied exactly:
[{{"key": "<Key of job 0>", "index": 0, "score": 75, "reason": "one-line reason"}}, ...]

JOBS:
{jobs_block}"""
USER_TEMPLATE = _USER_TEMPLATE_KEYS if SCORE_KEYS else _USER_TEMPLATE_INDEX


# How much of an ad's text the model is shown. main._archive_scored records it
# with every kept posting, so the archive says what a score was based on.
# 2026-12-01: the whole text the pipeline keeps (scrapers.job keeps 5,000
# characters, LinkedIn rows 3,000) instead of the first 1,500. In two emailed
# ads the line saying German is not required stood at characters 2,064 and
# 2,470, and reasons said "truncated JD". From the texts of 741 judged ads
# (25 Nov to 1 Dec) this adds some 19,000 to 25,000 input tokens to a run,
# about a cent at batch prices. JOBHUNTER_SNIPPET_CHARS=1500 restores the old view.
SNIPPET_CHARS = _env_int("JOBHUNTER_SNIPPET_CHARS", 5000, 500, 20000)


# -- A key for every job of a request (2026-12-09) -----------------------------
# In the run that ended on 7 December 2026 at 16:44 the model scored ten ads in
# one request, and seven of its verdicts were written to the job before the
# one they described: a graphic-design side job got 78 and was emailed, a
# wanted AI working-student job got 20. The answer named each job by its place
# in the list, and _apply_scores checked only that the number was in range.
# Now every job of a request carries a short key, every verdict must repeat it
# first (the answer schema requires it), and a verdict whose key is not the key
# of the job at its index is not applied: that job counts as left out and is
# asked again like any other job an answer left out (_score_group, the batch
# route), and a job still without a verdict at the end keeps its row for the
# next run. The key is no number, so the model cannot count its way to it: it
# must copy it from the job it is judging, and a verdict that drifts to the
# neighbouring job shows it. It is made from the job itself, so a job keeps its
# key in a half or a second question and on the fallback model. Counted as
# key_mismatch in the run statistics.
_KEY_LETTERS = "abcdefghjkmnpqrstuvwyz"     # no i, l or o (they read like digits), no x (a filler sign)
_KEY_SIGNS = _KEY_LETTERS + "23456789"


def _job_keys(batch: list[dict]) -> list[str]:
    """The key of every job of a request, in order: four signs, a letter first,
    different within the request (the prompt and the reading of the answer
    both call this on the same group)."""
    keys: list[str] = []
    for j in batch:
        seed = "\x1f".join(str(j.get(field) or "") for field in ("id", "title", "company", "url"))
        salt = 0
        while True:
            digest = hashlib.sha256(f"{seed}\x1f{salt}".encode("utf-8")).digest()
            key = _KEY_LETTERS[digest[0] % len(_KEY_LETTERS)] + "".join(
                _KEY_SIGNS[b % len(_KEY_SIGNS)] for b in digest[1:4])
            if key not in keys:
                break
            salt += 1                       # the same job twice, or two keys alike: the next one
        keys.append(key)
    return keys


def _key_given(value) -> str:
    """A key as an answer wrote it, without case, blanks, quotes, brackets or a
    "Key:" in front; "" when it is no text."""
    if not isinstance(value, str):
        return ""
    key = value.strip().strip("\"'`[](){}<> ").lower()
    return re.sub(r"^key\s*[:=]\s*", "", key).strip("\"'`[](){}<> ")


def _format_job_block(jobs: list[dict]) -> str:
    keys = _job_keys(jobs) if SCORE_KEYS else None
    lines = []
    for i, j in enumerate(jobs):
        block = (
            f"[{i}] Title: {j['title']}\n"
            + (f"    Key: {keys[i]}\n" if keys else "")
            + f"    Company: {j['company']}\n"
            f"    Location: {j['location']}\n"
            f"    Description snippet: {j['description'][:SNIPPET_CHARS] or 'N/A'}"
        )
        # Evidence layer (off by default): only jobs carrying retrieved
        # evidence get extra lines, so the flag-off prompt is unchanged.
        extra = evidence.evidence_prompt_lines(j)
        if extra:
            block += "\n" + extra
        lines.append(block)
    return "\n\n".join(lines)


def _build_prompt(batch: list[dict]) -> str:
    prompt = USER_TEMPLATE.format(n=len(batch), jobs_block=_format_job_block(batch))
    if evidence.batch_has_evidence(batch):
        prompt += evidence.EVIDENCE_INSTRUCTION
    return prompt


# The hard caps the prompt names (HARD CAPS and OFF-TARGET in _system_prompt).
# A "cap" field with any other value is not applied: a cap the model made up
# must not lower a job (2026-12-01).
_HARD_CAPS = (15, 20, 25, 35, 50)
# A cap named in the words of a reason, with its number: "Capped at 20",
# "capped to 35", "cap of 35", "CAP AT 50", "domain cap 20 applies", "cap
# applies at 50", "the 50 cap", "capped at 0-15" (the top of the range). A
# number of hours, years or percent is no cap ("capped at 20 hours"), and in
# "Tier 2 cap 35" the cap is 35. Whether the words say the cap applied is
# read around it (_cap_taken_back, 2026-12-02).
_RE_CAP_IN_WORDS = re.compile(
    r"\bcap(?:s|ped)?(?:\s+appl(?:ies|ied))?\s*(?:at|of|to|=|:)?\s*(?:0\s*(?:-|–|to)\s*)?(\d{1,3})\b"
    r"(?!\s*(?:h\b|hrs?\b|hours?\b|stunden|std\b|per\s+week|/\s*w|%|percent|years?\b|yrs?\b|months?\b"
    r"|weeks?\b|days?\b|eur|€))"
    r"|\b(\d{1,3})[\s-]*cap\b(?!\s*(?:at|of|to|=|:)?\s*\d)",
    re.IGNORECASE)
# Words that take a cap named in a reason back (2026-12-02). In front of it, in
# its own clause: "no 35 cap", "not capped at 20", "without the 50 cap", "would
# be capped at 20", "likely capped at 50", "avoids the 35 cap". Right behind
# it: "capped at 20 if ...", "cap 35 does not apply", "the 50 cap (2 years) is
# not met". "Boosts cannot lift it past the 25 cap" holds the cap.
_RE_CAP_DENIED_BEFORE = re.compile(
    r"\b(?:no|not|never|nor|neither|without|would|could|should|might|may|if|unless|otherwise|likely|"
    r"unlikely|possibly|potentially|perhaps|maybe|probably|avoid(?:s|ed|ing)?|instead|rather)\b"
    r"|(?<!ca)n['’]t\b"
    r"|\bcan(?:not|\s+not|['’]t)\b(?!\s+(?:lift|exceed|raise|push|bring|move|take|get|go)\b)",
    re.IGNORECASE)
_RE_CAP_DENIED_AFTER = re.compile(
    r"^\W*(?:(?:only|just|also|then|here|still|is|was|were|be|been|does|do|did|has|have|had|applies|"
    r"applied|apply)\s+){0,3}(?:if|unless|would|could|should|might|cannot|never|\w*n['’]t|n/a|"
    r"avoided|waived|lifted|removed|rejected|ruled\s+out|considered|irrelevant|inapplicable|"
    r"not\s+(?:\w+\s+)?(?:appl\w*|trigger\w*|met|hold\w*|relevant|binding|used|reached|hit))\b"
    r"|\b(?:not|n['’]t|never)\s+(?:be\s+|been\s+)?(?:appl\w*|trigger\w*)\b",
    re.IGNORECASE)
# Behind a colon only these take a cap back: "the 50 cap: n/a".
_RE_CAP_DENIED_AFTER_COLON = re.compile(
    r"\s*:\s*(?:n/a|not\s+(?:appl\w*|trigger\w*|met|relevant)|does\s+not\s+apply|doesn['’]t\s+apply)\b",
    re.IGNORECASE)
# Where the clause of a named cap ends ("Capped at 50: no data component" says
# why; the "no" there takes nothing back), and the brackets read on their own.
_RE_CLAUSE_END = re.compile(r"[.;:!?\n→—–]|\s-\s")
_RE_CLAUSE_TURN = re.compile(r"[()\[\]]|\b(?:but|however)\b", re.IGNORECASE)
_RE_BRACKETED = re.compile(r"\([^()\[\]]*\)|\[[^()\[\]]*\]")
_RE_FIRST_BRACKET = re.compile(r"\s*[(\[]([^()\[\]]*)[)\]]")


def _cap_rule() -> str:
    """How a cap the answer names in its "cap" field is held
    (JOBHUNTER_SCORE_CAP, 2026-12-02):
      agree  (the default, and any value other than the two below) a score
             above the cap is lowered to it only when the reason also says in
             words that this cap applied
      field  the cap field alone lowers the score, as from 2026-12-01
      off    the score is never lowered; the cap is still recorded
    A refused cap (a place, or German without a demand in the ad) still gives
    the score without it when that is higher, whatever the rule:
    JOBHUNTER_SCORE_CAP_REFUSE=off stops that."""
    value = os.environ.get("JOBHUNTER_SCORE_CAP", "agree").strip().lower()
    return value if value in ("field", "off") else "agree"


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _cap_taken_back(before: str, after: str) -> bool:
    """Whether the words around a cap named in a reason take it back
    (2026-12-02), so that the reason does not say the cap applied. In doubt
    a cap counts as taken back: the score then stays as the model gave it."""
    # In front: the cap's own clause from the last bracket, "but" or "however"
    # on ("Tier 3 (software without data, 60) capped at 50"), its last 8 words.
    cut = max([0] + [m.end() for m in _RE_CLAUSE_END.finditer(before)]
              + [m.end() for m in _RE_CLAUSE_TURN.finditer(before)])
    if _RE_CAP_DENIED_BEFORE.search(" ".join(before[cut:].split()[-8:])):
        return True
    # Behind: a question mark, a denial behind a colon, a bracket right after
    # the cap on its own ("the 50 cap (not triggered)"), the rest of the clause.
    if after.lstrip().startswith("?") or _RE_CAP_DENIED_AFTER_COLON.match(after):
        return True
    first = _RE_FIRST_BRACKET.match(after)
    if first:
        if _RE_CAP_DENIED_AFTER.search(first.group(1)):
            return True
        after = after[first.end():]
    after = _RE_CLAUSE_END.split(_RE_BRACKETED.sub(" ", after), maxsplit=1)[0]
    after = re.split(r"[,()\[\]]", after, maxsplit=1)[0]     # "capped at 20, not 35" holds 20
    return bool(_RE_CAP_DENIED_AFTER.search(after))


# The whole sentence of a named cap is read as well (2026-12-04). The check of
# 4 December 2026 wrote 146 reasons that name a cap and set it aside, and the
# reading above took 113 of them as applied: a denial after "for <why>", after
# a comma, a dash or a stop was not seen ("cap at 50 for experience, not
# applied", "the 35 cap was set aside", "cap at 20 requires C1 German which is
# absent"). With the same number in the cap field a 72 became 35, under the
# email threshold. In doubt the cap does not count and the score stays.
#
# Anywhere in the cap's sentence, words that can only mean that a cap was set
# aside ("not applied", "does not apply", "no longer applies", "waived",
# "lifted", "ignored", "overridden", "rather than capping", a bare "no")...
_RE_CAP_SET_ASIDE = re.compile(
    r"(?:\bnot|n['’]t)\s+(?:be(?:ing)?\s+|been\s+|yet\s+|really\s+|actually\s+|strictly\s+|even\s+)?"
    r"(?:appl(?:y|ied|ies|ying|icable)|trigger(?:ed|s)?|enforced|imposed|warranted|justified|invoked|appropriate"
    r"|binding|in\s+play|a\s+concern|an\s+issue|called\s+for|in\s+effect|in\s+force)\b"
    r"|\b(?:does|do|did|would|will|should|could|can|may|might)(?:\s+not|n['’]t)\s+(?:\w+\s+)?"
    r"(?:apply|kick\s+in|come\s+into\s+play|trigger)\b"
    r"|\bcannot\s+(?:\w+\s+)?(?:apply|kick\s+in|come\s+into\s+play|trigger)\b"
    r"|\bno\s+longer\s+appl\w*|\bfails?\s+to\s+apply\b|\bnot\s+to\s+apply\b|\bhardly\s+appl\w*"
    r"|\bn/a\b|\bignor(?:e|ed|es|ing)\b|\bset\s+aside\b|\bwaiv(?:e|ed|es|ing)\b"
    r"|\blifted\b(?!\s+(?:it\s+|the\s+score\s+)?(?:to|from|by|past|above)\b)|\bremoved\b(?!\s+(?:from\s+)?\d)"
    r"|\boverrid(?:e|es|den|ing)\b|\boverrul(?:e|ed|es|ing)\b|\b(?:rather|instead)\s+(?:than|of)\b"
    r"|\bdisregard\w*|\bdropped\b(?!\s+(?:it\s+|the\s+score\s+)?(?:to|from|by)\b)|\bskipped\b|\bmoot\b|\bvoid\b"
    r"|\bwithdrawn\b|\bcancel(?:l)?ed\b|\bnegated\b|\boffset\s+by\b|\bunnecessary\b|\bunneeded\b|\bunwarranted\b"
    r"|\bunjustified\b|\bruled\s+out\b|\brejected\b|\bbeside\s+the\s+point\b|\bout\s+of\s+the\s+question\b"
    r"|\bno\s+bearing\b|\bdecided\s+against\b|\bno\s+need\b|\birrelevant\b|\binapplicable\b|\btoo\s+harsh\b"
    r"|\b(?:is|are|seems?|would\s+be|looks?)\s+wrong\b|\bwrong\s+here\b"
    r"|\bscore\s+(?:stays|kept|remains|unchanged)\b|\b(?:stays|kept|remains)\s+at\s+\d|\bkept\s+(?:the\s+)?(?:tier\s+)?score\b"
    r"|\bnone\b|\bnot\s+here\b|\bno\s*(?=[.,;:!?)\]]|$)|\b(?:both|all|each|either)\s+not\s+met\b"
    r"|\bnicht\s+(?:anwendbar|angewendet|relevant|n(?:ö|oe)tig|erforderlich)\b|\bgreift\s+nicht\b"
    r"|\bentf(?:ä|ae)llt\b|\bkein(?:e[nrs]?)?\s+(?:\w+\s+)?cap\b",
    re.IGNORECASE)
# ...words that make it a condition or a guess ("would apply if", "were 2
# years required", "technically", "at worst"), or that call what it would rest
# on optional...
_RE_CAP_HEDGE = re.compile(
    r"\b(?:if|unless|whether|would|could|might|may|should|likely|unlikely|possibly|potentially|perhaps|maybe"
    r"|probably|arguably|nominally|technically|theoretically|hypothetically|conceivabl[ey])\b"
    r"|\bin\s+(?:theory|principle)\b|\bat\s+worst\b|\bworst[\s-]+case\b"
    r"|\bstrict(?:ly)?\s+(?:reading|read|speaking)\b|\bother\s+circumstances\b"
    r"|\bwere\s+(?:this|it|that|there|the|a|an|\d+|two|three|four|five)\b"
    r"|\bwere\s+(?:\w+\s+){0,3}?(?:required|mandatory|needed|demanded|asked|necessary)\b|\bhad\s+(?:\w+\s+){0,3}?been\b"
    r"|\b(?:is|are)\s+(?:only\s+)?(?:optional|desirable|a\s+plus|a\s+wish|nice[\s-]to[\s-]have|preferred)\b"
    r"|\b(?:desirable|optional|preferred)\s+only\b"
    r"|\bonly\s+(?:desirable|optional|preferred|a\s+plus|nice[\s-]to[\s-]have|a\s+wish)\b",
    re.IGNORECASE)
# Words that also describe the job ("requirements are not met", "the form is
# excluded", "considered mandatory", "suggests mid-level", "close to Bonn")
# set a cap aside only right at it. Behind the noun, after a bracket and "for
# <why>": "cap of 35 for seniority not relevant", "the 35 cap for 3+ years is
# not relevant here", "cap at 35 excluded", "cap at 20 absent C1 German
# demand", "cap at 50 for experience does not hold", "a cap of 50 for two
# years was weighed", "the 50 cap was checked".
_RE_CAP_ASIDE_BEHIND = re.compile(      # used with .match(text, pos): anchored there
    r"\s*(?:\([^()]*\)\s*)?,?\s*(?:(?:for|of|on)\s+(?:[\w+/'’-]+\s+){0,5}?)?"
    r"(?:(?:is|are|was|were|be|been|being)\s+)?"
    r"(?:(?:not|n['’]t)\s+(?:(?:really|strictly|actually|even|yet)\s+)?"
    r"(?:relevant|needed|necessary|required|met|reached|used|hit|held|active|valid)"
    r"|(?:does|do|did)(?:\s+not|n['’]t)\s+(?:hold|bite|bind|fit|matter|count)|cannot\s+(?:hold|bite|bind)"
    r"|excluded|absent|weighed|considered|checked|examined|evaluated|assessed|reviewed|contemplated|discussed)\b",
    re.IGNORECASE)
# In front of it: "above the 35 cap threshold", "clear of the 35 cap",
# "escaping the 35 cap", "exempt from the 20 cap", "the 2 years suggest a cap
# at 50", "close to the cap at 50", "nearly capped at 50". The prompt's own
# words hold the cap: "cannot lift an off-target role above 25-cap".
_RE_CAP_ASIDE_IN_FRONT = re.compile(
    r"(?:\babove|\bbeyond|\bshort\s+of(?:\s+triggering)?|\b(?:below|under)\s+the\s+bar\s+(?:for|of)|\bclear\s+of"
    r"|\boutside\s+(?:the\s+)?scope\s+of|\bescap\w*|\bexempt\s+from|\bfree\s+of|\bavoid\w*"
    r"|\bsuggest(?:s|ing|ed)?|\bpoints?\s+to(?:wards)?|\bclose\s+to|\bborderline(?:\s+for)?|\bwould\s+mean"
    r"|\b(?:nearly|almost|hardly|barely))\s+(?:(?:a|an|the|at|to)\s+)?$",
    re.IGNORECASE)
_RE_RAISED_TO = re.compile(
    r"\b(?:lift|lifts|lifting|raise|raises|raising|push|pushes|bring|brings|move|moves|take|takes|get|gets|go"
    r"|goes|rise|rises|climb|climbs)\b(?:\s+[\w'’-]+){0,4}\s*$",
    re.IGNORECASE)
# ...or that state the rule of a cap, not its use, right behind the noun ("cap
# at 15 is for PhD posts", "cap at 50 requires mandatory years", "cap at 20
# reserved for C1 German") or in front of it ("a PhD post gets cap at 15").
# "Capped at 35 for the stack" and "cap 35 for the stack" use the cap.
_RE_CAP_RULE_AFTER = re.compile(        # used with .match(text, pos): anchored there
    r"\s+(?:(?:is|are)\s+(?:only\s+)?(?:for|meant\s+for|intended\s+for|reserved\s+for)"
    r"|only\s+(?:for|applies)|reserved\s+for|meant\s+for|intended\s+for|for\s+(?:required|mandatory|compulsory)"
    r"|applies\s+(?:only\s+)?to|applies\s+only|requires?|needs?|would\s+need|presupposes|demands)\b",
    re.IGNORECASE)
_RE_CAP_RULE_BEFORE = re.compile(r"\b(?:gets?|getting|receives?|earns?)\s+(?:an?\s+|the\s+)?$", re.IGNORECASE)
# Where a sentence ends: a line break, ";", "!", "?", or a stop before a blank
# or the end ("2.5 years" and "e.g." go on).
_RE_SENTENCE_END = re.compile(
    r"[\n;!?]|(?<!\be\.g)(?<!\bi\.e)(?<!\bz\.b)(?<!\bca)(?<!\bvs)(?<!\bincl)(?<!\bapprox)(?<!\betc)\.(?=\s|$)",
    re.IGNORECASE)
# A set-aside that is the whole next sentence belongs to the cap before it:
# "cap at 50 for experience. Not applied."
_RE_CAP_SET_ASIDE_NEXT = re.compile(    # used with .match(text, pos): anchored there
    r"\s*(?:not\s+(?:be(?:ing)?\s+)?(?:appl(?:ied|icable)|trigger(?:ed)?|met|relevant|needed|enforced)|n/a"
    r"|waived|withdrawn|ignored|set\s+aside|overridden|lifted|removed|dropped|skipped|moot|void|none|no"
    r"|does\s+not\s+apply|doesn['’]t\s+apply)\s*(?=[.,;:!?]|$)",
    re.IGNORECASE)


def _cap_unclear(text: str, m) -> bool:
    """Whether the sentence of the cap named at match m does not plainly say
    that it applied (2026-12-04, see the patterns above)."""
    ends = list(_RE_SENTENCE_END.finditer(text))
    start = max([0] + [e.end() for e in ends if e.end() <= m.start()])
    stop = min([len(text)] + [e.start() for e in ends if e.start() >= m.end()])
    sentence = text[start:stop]
    if _RE_CAP_SET_ASIDE.search(sentence) or _RE_CAP_HEDGE.search(sentence):
        return True
    front = _RE_CAP_ASIDE_IN_FRONT.search(text, start, m.start())
    if front and not (front.group(0).lower().startswith(("above", "beyond"))
                      and _RE_RAISED_TO.search(text, start, front.start())):
        return True
    # The noun ("cap at 50", "the 50 cap") can be set aside or stated as a rule
    # behind it; after the verb ("Capped at 50 for 2 years, not met by the
    # candidate") such words describe the job.
    if not m.group(0).lower().startswith("capped"):
        if (_RE_CAP_ASIDE_BEHIND.match(text, m.end()) or _RE_CAP_RULE_AFTER.match(text, m.end())
                or _RE_CAP_RULE_BEFORE.search(text, start, m.start())):
            return True
    following = next((e for e in ends if e.start() >= m.end()), None)
    return bool(following and _RE_CAP_SET_ASIDE_NEXT.match(text, following.end()))


def _caps_named_in_words(reason) -> frozenset:
    """The prompt's caps a reason says in words applied (2026-12-02):
    "Capped at 20: requires C1 German", "domain cap 20 applies", "CAP AT 50".
    A cap the words take back is not among them ("would be capped at 20 if
    ...", "no 35 cap", "the 50 cap does not apply"), nor one whose sentence
    sets it aside, makes it a condition or states its rule (2026-12-04,
    _cap_unclear), nor a number that the reason names once as applied and
    once taken back."""
    text = reason if isinstance(reason, str) else ""
    said, taken_back = set(), set()
    for m in _RE_CAP_IN_WORDS.finditer(text):
        n = int(m.group(1) or m.group(2))
        if n in _HARD_CAPS:
            gone = _cap_taken_back(text[:m.start()], text[m.end():]) or _cap_unclear(text, m)
            (taken_back if gone else said).add(n)
    return frozenset(said - taken_back)


def _cap_refusal_on() -> bool:
    """JOBHUNTER_SCORE_CAP_REFUSE=off applies every cap the model names, as
    before 2026-12-02; its kind and the score without it are still kept."""
    return os.environ.get("JOBHUNTER_SCORE_CAP_REFUSE", "on").strip().lower() != "off"


# Why a cap of a kind is not applied. It is also added to the reason when the
# score was raised, so that a "Capped at 15" reason next to 78 in the digest
# says why.
_REFUSED_WHY = {
    "place": "the filters decide the place",
    "german": "the German check finds no demand above the candidate's level in the ad",
    # Internships and student jobs only (2026-12-28, _student_cap_refused).
    "domain": "a student job in data, AI or software asks for interest in the field, not for experience in it",
    "experience": "a student job asks for no years in the profession",
    "degree": "the ad asks for no doctorate and no finished Master's degree",
}


# -- Caps for experienced hires, held against student jobs (2026-12-28) ----------
# In the 38 days to 27 December the model held 26 jobs to a domain cap although its own
# score without it was 45 or more, 20 of them internships and student jobs. A quantitative
# internship in intraday trading in Düsseldorf (Python, machine learning, in English) went
# from 65 to 20 for "demonstrated interest in and knowledge of energy or financial markets",
# a "Working Student Data & AI Platform in Renewable Energies" from 72 to 35, a Werkstudent
# in business intelligence from 48 to 20 because the employer serves an energy group. An
# internship on AI-ready databases went from 78 to 35 for "two years of demonstrated
# programming experience", which a degree gives, and two student jobs were held to a degree
# cap for the field of study, which is no cap of the prompt. So for a title that names an
# internship or a student job
# - a domain cap is not applied when the title also names data, AI, agent or software work,
# - an experience cap is not applied,
# - a degree cap is applied only when the ad speaks of a doctorate or asks for a finished
#   Master's degree.
# None of this holds when the title names a doctorate ("AI Research Intern (PhD)"), nor for a
# job that only has interns in it ("Internship Program Manager", "Senior Data Scientist -
# mentoring interns", "Data Engineer - kein Praktikum").
# The score is then the one the model gave without the cap, and the reason says so. The same
# student titles are no longer dropped before the model for a domain word that stands only in
# the ad text, when they name software work (_hard_disqualify, check 4: four software
# internships in Berlin were lost to "embedded" on 17 December).
# JOBHUNTER_STUDENT_CAPS=off holds student jobs to every cap, as before.
_RE_STUDENT_JOB_TITLE = re.compile(
    r"\bintern(?:ship|s)?\b|praktik\w*|praxissemester|werkstud\w*|\bworking[\s-]+stud\w*"
    r"|\bstudent(?:ische\w*|\w*[\s-]+(?:worker|assistant|job))|hilfskraft|hilfskräfte|\bhiwi\b",
    re.IGNORECASE)
# A title that opens with a rank is no student job, whatever follows ("Senior Data Scientist -
# mentoring interns", "Head of Internships"); the other phrases speak of somebody else's
# internship, and what is left of the title decides ("Werkstudent Recruiting &
# Praktikantenbetreuung" is one, "Internship Program Manager" is none).
_RE_RANK_TITLE = re.compile(
    r"^\s*(?:senior(?!\s+year)|sr\.?|principal|head\s+of|lead(?!\s+gen)|leiter\w*|leitung|director(?!'))\b",
    re.IGNORECASE)
_RE_OTHERS_INTERNSHIP = re.compile(
    r"\b(?:intern(?:ship)?s?|student\w*|praktik\w*)[\s-]+program\w*[\s-]+(?:manager\w*|coordinator|lead|leiter\w*)\b"
    r"|(?:praktikant|werkstudent)\w*(?:programm|betreu)\w*"
    r"|\b(?:mentor|supervis|coach|betreu)\w*\s+(?:\w+\s+){0,2}(?:interns|praktikant(?:en|innen)|werkstudent(?:en|innen)|students)\b"
    r"|\b(?:kein\w*|no|not\s+an?)\s+(?:intern(?:ship)?|praktik\w*|werkstud\w*|working\s+student)\b",
    re.IGNORECASE)
_RE_SOFTWARE_TITLE = re.compile(
    r"\bsoftware\w*|\b(?:web|app|backend|frontend|full[\s-]?stack)\b|entwickler\w*|\bdeveloper\w*"
    r"|programmier\w*|\bpython\b|\bsql\b|\bcloud\b|\bdevops\b|informatik\w*|computer\s+science",
    re.IGNORECASE)
_RE_DOCTORATE = re.compile(
    r"\bph\.?\s?d\b|\bdoctora\w*|\bdoktor(?:and|at)\w*|\bpromotions(?:stud\w*|stelle\w*)|\bpromovier\w*"
    r"|\bpost-?doc\w*", re.IGNORECASE)


_RE_MASTER_WORD = re.compile(
    r"(?<!scrum )\bmaster(?:abschluss|studium|niveau|degree|'?s)?\b(?!'?s?\s+(?:data|thesis)|\s+of\s+(?!science|arts|engineering))"
    r"|\bmsc\b|\bms\s+degree", re.IGNORECASE)
_RE_FINISHED_WORD = re.compile(
    r"\b(?:holds?|completed|finished|obtained|required|mandatory|must|erforderlich|vorausgesetzt|zwingend)\b"
    r"|abgeschlossen|abschluss|\b(?:have|with|possess)\s+(?:an?\s+)?(?:\w+\s+)?(?:master|msc)|^\W*(?:an?\s+)?(?:master|msc)",
    re.IGNORECASE)
_RE_STUDYING_WORD = re.compile(
    r"enrol|pursu|studying|\bstudy\b|student|studier|immatrikul|eingeschrieben|currently|derzeit|aktuell|laufend|bachelor"
    r"|semester|bevor\b|program", re.IGNORECASE)


def _asks_finished_master(text: str) -> bool:
    """Does a sentence of the ad ask for a finished Master's degree? One that also takes a
    Bachelor's, or speaks of people still studying, does not."""
    if _RE_MASTERS_REQ.search(text):
        return True
    text = re.sub(r"\bm\.\s?sc\b\.?", "msc", text, flags=re.IGNORECASE)
    return any(_RE_MASTER_WORD.search(s) and _RE_FINISHED_WORD.search(s) and not _RE_STUDYING_WORD.search(s)
               for s in re.split(r"[.;!?\n\u2022]", text))


def _student_caps_on() -> bool:
    return os.environ.get("JOBHUNTER_STUDENT_CAPS", "on").strip().lower() != "off"


def _student_job(j: dict) -> bool:
    """An internship or a student job by its title; one the form check read as something
    else ("(Junior) Consultant ... oder Werkstudent" as full-time) is none."""
    title = j.get("title") or ""
    return (not _RE_RANK_TITLE.search(title)
            and bool(_RE_STUDENT_JOB_TITLE.search(_RE_OTHERS_INTERNSHIP.sub(" ", title)))
            and (j.get("_form") or "student") in ("internship", "student"))


def _names_tech_work(title: str) -> bool:
    return bool(_RE_DATA_OR_ML_TITLE.search(title) or _RE_AGENT_TITLE.search(title)
                or _RE_SOFTWARE_TITLE.search(title))


def _student_cap_refused(j: dict, kind) -> bool:
    """Is this a cap that does not hold for a student job (see above)?"""
    if kind not in ("domain", "experience", "degree") or not (_student_caps_on() and _student_job(j)):
        return False
    title, text = j.get("title") or "", j.get("description") or ""
    if _RE_DOCTORATE.search(title):
        return False
    if kind == "domain":
        return _names_tech_work(title)
    if kind == "degree":
        return not (_RE_DOCTORATE.search(text) or _asks_finished_master(text))
    return True


def _cap_raise_checked() -> bool:
    """JOBHUNTER_SCORE_CAP_RAISE=old: a refused German cap gives the score
    without it whatever the reason quotes, and a score without the cap above
    100 counts as 100, as before 2026-12-09."""
    return os.environ.get("JOBHUNTER_SCORE_CAP_RAISE", "checked").strip().lower() != "old"


# -- A German level the model's own reason quotes (2026-12-09) -----------------
# A refused cap gives the model's score without that cap when it is higher.
# A junior process-automation job went from 20 to 78 that way on 6 December
# 2026 and was emailed, although the reason quoted the ad's own
# "Very good English and German skills (both min. C1)", which the German check
# had read as a plus (a heading glued after the line, 1. above). Now a German
# cap is kept as the model named it when its reason ties a German level above
# the candidate's to German (C1, C2, B2, fluent, fließend, verhandlungssicher,
# native, Muttersprache, professional proficiency) and the ad states that level
# next to German too, in a sentence that does not call it a plus. A level the
# ad does not state stays refused: the reason "requires very good German (C1)"
# for an ad that asks for "Sehr gute Englischkenntnisse" is the model's mistake
# the refusal exists for, and the job keeps its score without the cap.
_QUOTE_LEVELS = (
    ("C2", r"c2", 6), ("C1", r"c1", 5), ("B2", r"b2", 4),
    ("native", r"native(?:[\s-]+level)?|mother\s+tongue|muttersprach\w*|bilingual", 6),
    ("fluent", r"fluent(?:ly)?|fluency|flie(?:ß|ss)end\w*", 5),
    ("verhandlungssicher", r"verhandlungssicher\w*|business[\s-]+fluent", 5),
    ("professional proficiency", r"(?:full\s+)?professional(?:\s+working)?\s+proficiency", 5),
)
_RE_QUOTE_LEVELS = [(name, re.compile(r"(?<![a-z0-9])(?:" + pat + r")(?![a-z0-9])"), rank)
                    for name, pat, rank in _QUOTE_LEVELS]
# German as a language only (2026-12-10). The quote rule kept a German cap for
# "based in our German office with fluent English as the working language",
# "Experience with the German market and fluent English are required", "Standort
# Deutschland, fließendes Englisch erforderlich" and "Kunden im deutschen Markt,
# fließendes Englisch ist Pflicht": "German" there is the office's or the market's,
# "Deutschland" and "deutschen Markt" are no language, and "fluent" is English's
# level. "German" now counts only when no such noun follows it, "Deutsch..." as
# Deutsch, Deutschkenntnisse (also misspelt), Deutschniveau or deutschsprachig,
# and its adjective only in "deutsche Sprache", never Deutschland, and a level word
# with another language within 25 characters behind it (before a stop, a bracket or
# German) is that language's.
_GERMAN_NOT_LANGUAGE = (
    r"offices?|markets?|compan(?:y|ies)|firms?|customers?|clients?|teams?|laws?|legal|branch(?:es)?"
    r"|subsidiar(?:y|ies)|entit(?:y|ies)|headquarters|hq|sites?|locations?|universit(?:y|ies)|citizens?"
    r"|citizenship|residen(?:t|ts|ce|cy)|work\s+permits?|government|authorit(?:y|ies)|partners?|industr(?:y|ies)"
    r"|mittelstand|start-?ups?|corporations?|organi[sz]ations?|operations|tax|gaap|labou?r|employment"
    r"|standards|regulations?|regulatory|economy|automotive|engineering|manufacturing|banks?|banking"
    r"|insurance|public|federal|cars?|retail|clinics?|hospitals?|plants?|factor(?:y|ies)|sales|accounting")
_RE_GERMAN_WORD = re.compile(
    r"(?<![a-z])(?:german(?![a-z])(?![\s-]+(?:" + _GERMAN_NOT_LANGUAGE + r")(?![a-z]))"
    r"|deutsch(?!land)(?!(?:e|em|en|er|es)(?![a-zäöüß]))[a-zäöüß]*"
    r"|deutsch(?:e|en|er|es)(?=\s+(?:(?:und|sowie|oder|&)\s+[a-zäöüß]+\s+)?sprach))")
_RE_LEVEL_TAIL_STOP = re.compile(r"[,.;:!?\n()\[\]|/]")
_RE_OTHER_LANGUAGE = re.compile(
    r"\b(?:english|englisch\w*|french|franz(?:ö|oe)sisch\w*|spanish|spanisch\w*|italian|italienisch\w*|dutch"
    r"|niederl(?:ä|ae)ndisch\w*|polish|polnisch\w*|chinese|chinesisch\w*|mandarin|cantonese|japanese|japanisch\w*"
    r"|korean|arabic|arabisch\w*|turkish|t(?:ü|ue)rkisch\w*|russian|russisch\w*|portuguese|portugiesisch\w*"
    r"|swedish|danish|norwegian|finnish|czech|hungarian|hindi)\b")


def _levels_said_for_german(text: str, reach: int) -> dict:
    """{level name: rank} of the levels `text` ties to German: a level word and
    "German" or "Deutsch..." as a language in one sentence (_RE_SENTENCE_STOP),
    at most `reach` characters apart, with no other language between them and,
    since 2026-12-10, none within 25 characters behind the level word."""
    t = text.lower()
    germans = list(_RE_GERMAN_WORD.finditer(t))
    said = {}
    for name, rx, rank in _RE_QUOTE_LEVELS:
        for lv in rx.finditer(t):
            # Another language within 25 characters behind the level owns it
            # ("fluent English as the working language"), see above (2026-12-10).
            tail = t[lv.end():lv.end() + 25]
            cut = _RE_LEVEL_TAIL_STOP.search(tail)
            tail = tail[:cut.start()] if cut else tail
            first = _RE_GERMAN_WORD.search(tail)
            if _RE_OTHER_LANGUAGE.search(tail[:first.start()] if first else tail):
                continue
            for g in germans:
                lo, hi = min(lv.start(), g.start()), max(lv.end(), g.end())
                between = t[min(lv.end(), g.end()):max(lv.start(), g.start())]
                if hi - lo <= reach and not _RE_SENTENCE_STOP.search(between) \
                        and not _RE_OTHER_LANGUAGE.search(between):
                    said[name] = rank
                    break
    return said


def _quoted_german_level(reason, ad: str) -> str:
    """The German level above the candidate's that the model's reason states
    and the ad states as well, next to German, in a sentence without a plus
    word; "" when there is none (see above)."""
    candidate = _candidate_german_rank()
    said = {name for name, rank in _levels_said_for_german(reason if isinstance(reason, str) else "", 60).items()
            if rank > candidate}
    if not said:
        return ""
    view = _unglue_soft_headings(ad)                      # glued headings on lines of their own
    for sentence in _RE_SENTENCE_STOP.split(view):
        stated = set(_levels_said_for_german(sentence, 120)) & said
        if not stated:
            continue
        if _RE_SENTENCE_PLUS.search(sentence.lower()):
            continue                        # a plus word in the sentence: the ad may call it a plus
        demands = [d for d in evidence.language_demands(sentence) if d["lang"] == "german"]
        if demands and all(d["soft"] for d in demands):
            continue
        return sorted(stated)[0]
    return ""


def _cap_refused_why(j: dict, kind, reason: str = "") -> str:
    """Why a cap of this kind is not applied to job j, or "" when it is
    (2026-12-02). A place cap never is: on-site roles outside the candidate's area are
    removed before the model sees an ad, and a role outside Germany is the
    work_authorization kind. A German cap needs the German check
    (_requires_fluent_german, right in 25 of 25 wanted-looking pre-screens in
    the week to 1 December) to find a demand above the candidate's level in the title or
    text: Porsche Financial Services got 20 for "Sehr gute Englischkenntnisse".
    Since 2026-12-09 it is kept as well when the model's reason quotes a German
    level above the candidate's that the ad states (_quoted_german_level)."""
    if not _cap_refusal_on():
        return ""
    if kind == "place":
        return _REFUSED_WHY["place"]
    if kind == "german":
        ad = f"{j.get('title') or ''}\n{j.get('description') or ''}"
        if not _requires_fluent_german(ad.lower(), ad):
            quoted = _quoted_german_level(reason, ad) if _cap_raise_checked() else ""
            if quoted:
                SCORE_CHECKS["cap_quote_kept"] += 1
                print(f"  [Scorer] German cap kept: the German check finds no demand, but the reason quotes "
                      f"German at {quoted}, which the ad states too: {(j.get('title') or '')[:70]}")
                return ""
            return _REFUSED_WHY["german"]
    if _student_cap_refused(j, kind):
        return _REFUSED_WHY[kind]
    return ""


def _refuse_cap(j: dict, score, reason: str, cap, kind: str, uncapped, why: str, title: str):
    """Leave a cap of a refused kind unapplied and return the score to keep:
    the model's own, or the score it gave without the cap when that is higher
    (since 2026-12-09 only a score from 0 to 100; one above 100 is never used).
    Whatever the answer leaves out (no cap, no score without it) or gets wrong
    (a score without the cap below the score or above 100), the job is never
    lowered. The model's numbers stay on the job for the archive."""
    if _is_int(cap) and cap in _HARD_CAPS:
        j["cap"] = cap
    j["cap_refused"] = True
    SCORE_CHECKS["cap_refused"] += 1
    named = f"{kind} cap" + (f" {cap}" if _is_int(cap) else "")
    if not _cap_raise_checked():
        without = min(uncapped, 100) if _is_int(uncapped) and uncapped >= 0 else None
    elif _is_int(uncapped) and 0 <= uncapped <= 100:
        without = uncapped
    else:
        # A score without the cap above 100 is no score of the scale (one answer
        # gave 103): it is never used, and the model's own score stays (2026-12-09).
        without = None
        if _is_int(uncapped) and uncapped > 100:
            print(f"  [Scorer] the answer's score without the {named} is {uncapped}, above 100: not used: {title}")
    if without is not None and (not _is_int(score) or without > score):
        print(f"  [Scorer] {named} not applied ({why}): score {score} -> {without}: "
              f"{title} | {reason[:120]}")
        j["_score_before_cap"] = score      # the model's own number; main.node_score keeps it
        return without
    SCORE_CHECKS["cap_refused_kept"] += 1
    print(f"  [Scorer] {named} not applied ({why}); the answer gives no higher score without it, "
          f"so {str(score)[:12]} stays: {title} | {reason[:120]}")
    return score


def _check_cap(j: dict, score, reason: str, cap, kind=None, uncapped=None):
    """Hold a verdict to the cap the model named in its own answer, and return
    the score to keep (2026-12-01). Seven emailed jobs carried a score above
    the cap their own reason named ("Capped at 20: requires ... C1 German"
    with 45, "capped at 50" with 72), although the prompt says boosts never
    exceed a cap and penalties come after it. The cap is kept on the job for
    the archive, and the model's own number in _score_before_cap.

    Since 2026-12-02 the answer also names what the cap is about (`kind`) and
    the score without it (`uncapped`); both are kept on the job. A cap of a
    kind the code does not apply (_cap_refused_why) goes to _refuse_cap, which
    never lowers a score. A cap without a kind from the list is held and counted.

    The cap field alone is not enough (calibration run of 2026-12-02): the
    model also fills it with a cap it considered and set aside, and two good
    jobs were lowered from 72 to 35 and from 82 to 50 although their reasons
    did not say that a cap applied. By default a score is lowered only when
    the reason also says in words that this cap applied, with the same number
    (_caps_named_in_words); a cap field without such words keeps the score and
    is counted (cap_unconfirmed), words without a cap field too (cap_mismatch).
    JOBHUNTER_SCORE_CAP chooses the rule (_cap_rule)."""
    title = (j.get("title") or "")[:70]
    reason = reason if isinstance(reason, str) else ""
    kind = kind.strip().lower()[:30] if isinstance(kind, str) and kind.strip() else None
    if kind:
        j["cap_kind"] = kind
    if _is_int(uncapped):
        j["uncapped_score"] = uncapped
    why = _cap_refused_why(j, kind, reason)
    if why:
        return _refuse_cap(j, score, reason, cap, kind, uncapped, why, title)
    if _is_int(cap) and cap in _HARD_CAPS:
        j["cap"] = cap
        if kind not in _CAP_KINDS:
            SCORE_CHECKS["cap_no_kind"] += 1
        rule = _cap_rule()
        if rule == "off" or not (_is_int(score) and score > cap):
            return score
        said = _caps_named_in_words(reason)
        if rule == "field" or cap in said:
            print(f"  [Scorer] score {score} lowered to {cap}, the cap the model named"
                  f"{' and its reason says applied' if cap in said else ''}: {title} | {reason[:120]}")
            j["_score_before_cap"] = score
            SCORE_CHECKS["capped"] += 1
            return cap
        SCORE_CHECKS["cap_unconfirmed"] += 1
        other = f"; it says {', '.join(str(n) for n in sorted(said))} applied" if said else ""
        print(f"  [Scorer] the answer names cap {cap} below its score {score}, but its reason does not "
              f"say that cap applied{other} (score kept): {title} | {reason[:120]}")
        return score
    if cap is not None:
        SCORE_CHECKS["cap_ignored"] += 1
        print(f"  [Scorer] cap {str(cap)[:12]} is not one of the prompt's caps, not applied: {title}")
    said = _caps_named_in_words(reason)
    if said and _is_int(score) and score > min(said):
        SCORE_CHECKS["cap_mismatch"] += 1
        print(f"  [Scorer] the reason says a cap of {min(said)} applied but the score is {score} and the "
              f"answer set no usable cap field (score kept): {title} | {reason[:120]}")
    return score


def _whole_score(value):
    """The score of an answer entry as a whole number from 0 to 100, or None
    when it is none: missing, null, true or false, a fraction, a list, text
    that is no number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    elif isinstance(value, str) and re.fullmatch(r"\s*\d{1,3}\s*", value):
        value = int(value)
    if not isinstance(value, int):
        return None
    return max(0, min(100, value))


def _apply_scores(batch: list[dict], raw: str) -> set:
    """Parse a scoring response (structured output or legacy fenced JSON) and
    write score/reason/tailoring fields onto the batch in place. Returns the
    indexes the answer gave a verdict for; a job that is not among them got no
    answer (2026-12-01). An entry that cannot be read counts as missing, and
    no longer costs the readable entries next to it.

    2026-12-09: a verdict counts only when it repeats the key of the job at
    its index (_job_keys). One with another job's key, a key of no job or no
    key is not applied and is counted (key_mismatch); its job is then among
    those the answer left out. Every route reads answers here: the direct
    route, the batch route, halves, second questions and the fallback model."""
    raw = raw.strip()
    # Legacy fence-stripping kept as a harmless fallback
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    data = json.loads(raw.strip())
    scores = data["scores"] if isinstance(data, dict) else data
    keys = _job_keys(batch) if SCORE_KEYS else None
    answered: set = set()
    for item in scores:
        idx = item.get("index") if isinstance(item, dict) else None
        if not _is_int(idx) or not 0 <= idx < len(batch):
            continue
        if keys is not None:
            given = _key_given(item.get("key"))
            if given != keys[idx]:
                SCORE_CHECKS["key_mismatch"] += 1
                other = keys.index(given) if given in keys else None
                whose = (f"the key of job {other} ({(batch[other].get('title') or '')[:50]})" if other is not None
                         else "a key of no job in this request" if given else "no key")
                print(f"  [Scorer] the verdict for job {idx} ({(batch[idx].get('title') or '')[:50]}) "
                      f"carries {whose}: not applied, the job counts as left out")
                continue
        # A score that is no whole number stopped the run further on (a sum, a
        # sort, a "%3d" in the log); a missing one counted as 0 and true as 1.
        # Such an entry now counts as left out, so the job is asked again and
        # then retried; 72.0 and "72" read as 72, and a score is held to 0..100
        # (2026-12-04).
        score = _whole_score(item.get("score"))
        if score is None:
            continue
        j = batch[idx]
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            # A verdict without words is still a verdict. An empty reason is
            # what _finalize_scores reads as "no answer".
            reason = "(no reason given)"
        for key in ("cap", "_score_before_cap", "cap_kind", "uncapped_score", "cap_refused"):
            j.pop(key, None)                # a new verdict replaces an earlier one whole
        j["score"] = _check_cap(j, score, reason, item.get("cap"),
                                item.get("cap_kind"), item.get("uncapped_score"))
        if j.get("cap_refused") and "_score_before_cap" in j:
            kind = "German" if j["cap_kind"] == "german" else j["cap_kind"]
            reason += f" (The {kind} cap was not applied: {_REFUSED_WHY[j['cap_kind']]}.)"
        j["reason"] = reason
        # Optional tailoring fields (present for score >= 55). Kept only
        # when non-empty so a later pass can't blank out an earlier one.
        mk = item.get("missing_keywords")
        if isinstance(mk, list) and mk:
            j["missing_keywords"] = [str(x) for x in mk][:8]
        hint = item.get("cv_hint")
        if isinstance(hint, str) and hint.strip():
            j["cv_hint"] = hint.strip()
        answered.add(idx)
    return answered


# Marker left in `reason` when the model returned no score for a job. main.py's
# node_persist uses it to leave such jobs unseen for a bounded number of retries.
SCORER_FAILED_PREFIX = "[scorer-failed]"


def _finalize_scores(batch: list[dict]) -> list[dict]:
    """Guarantee every job leaves with a score, and that a job without a
    verdict leaves with the marker node_persist retries.

    The marker used to be written with setdefault, which never wrote it in a
    real run: scrapers.job() gives every job "score": 0 and "reason": "", so a
    job the answer left out was saved as judged with an empty reason and marked
    seen (2026-12-01: 16 jobs from 20 November to 1 December). A job counts as
    judged when it carries a reason, which _apply_scores writes for every
    verdict. A verdict from an earlier pass (a re-score stage) is kept when the
    later pass fails; a pre-screened job keeps its "[Pre-screened]" reason."""
    for j in batch:
        reason = j.get("reason")
        if isinstance(reason, str) and reason.strip() and not reason.startswith(SCORER_FAILED_PREFIX):
            j.setdefault("score", 0)
            continue
        j["score"] = 0
        j["reason"] = f"{SCORER_FAILED_PREFIX} no score returned"
    return batch


# How often a group may be asked again in smaller parts (2026-12-01): halved
# after two answers that came back but could not be used (cut off, unreadable,
# or naming none of the jobs), and asked again for the jobs a usable answer
# left out. Three levels take a group of ten down to one or two jobs.
_SCORE_SPLIT_DEPTH = 3
# Extra requests of that kind in one run, all groups together. If every answer
# breaks (an answer format that changed, say), this stops them multiplying the
# bill; the jobs left are marked and tried again by the next run.
_EXTRA_ASKS_MAX = 30


def _reask_on() -> bool:
    """JOBHUNTER_SCORE_REASK=off: no halves and no second question for left-out
    jobs (the jobs are still marked, and node_persist retries them)."""
    return os.environ.get("JOBHUNTER_SCORE_REASK", "on").strip().lower() != "off"


def _cut_off(message) -> bool:
    """The answer stopped at max_tokens. The Messages API reports it as
    stop_reason "max_tokens", on a direct response and on the message of a
    batch entry alike (always set outside streaming)."""
    return getattr(message, "stop_reason", None) == "max_tokens"


def _refused(message) -> bool:
    """The model declined to answer (2026-12-04): stop_reason "refusal", an
    HTTP 200 whose content is empty or part of an answer that must not be
    used. Both routes read it before anything else."""
    return getattr(message, "stop_reason", None) == "refusal"


def _refusal_why(model: str, message) -> str:
    """What the log says about a refusal: the model and the category the API
    names (cyber, bio, frontier_llm, general_harms), never the ad text."""
    details = getattr(message, "stop_details", None)
    category = details.get("category") if isinstance(details, dict) else getattr(details, "category", None)
    return f"{model} declined to answer" + (f" ({category})" if category else "")


def _fallback_model(model: str):
    """The model a group is asked on once more after `model` declined it
    (2026-12-04), or None when the fallback is switched off or is that model."""
    return None if SCORER_FALLBACK_MODEL in ("off", model) else SCORER_FALLBACK_MODEL


def _answer_text(message) -> str:
    """The answer of a response: its text blocks, wherever they stand
    (2026-12-04). On Claude Haiku 5.5 a response can begin with thinking blocks
    (their text is left out unless asked for); a thinking block, redacted or
    not, is never the answer. Raises ValueError when no text block came."""
    parts = [b.text for b in (getattr(message, "content", None) or [])
             if getattr(b, "type", "text") == "text" and isinstance(getattr(b, "text", None), str)]
    if not parts:
        raise ValueError("the answer has no text block")
    return "".join(parts)


# Counters for refusals in run_stats.jsonl (2026-12-04), kept with SCORE_CHECKS:
#   refused   answers a model declined (stop_reason "refusal"), on either route
#   fallback  groups asked again on SCORER_FALLBACK_MODEL after a refusal
SCORE_CHECKS.update(refused=0, fallback=0)


def _ask_once(batch: list[dict], model: str, cv_profile: str):
    """One request on the direct route. Returns (indexes answered, None), or
    (None, (kind, why)): kind "request" when the request itself failed (the
    service is down or refuses), "answer" when an answer came back but was cut
    off, could not be read or named none of the jobs, "refused" when the model
    declined to answer (2026-12-04)."""
    try:
        prompt = _build_prompt(batch)
    except Exception as e:
        return None, ("answer", f"the request could not be built ({type(e).__name__}: {e})")
    try:
        response = _client().messages.create(
            model=model,
            max_tokens=SCORE_MAX_TOKENS,
            system=_system_blocks(cv_profile),
            messages=[{"role": "user", "content": prompt}],
            output_config=_output_config(model),
            **_thinking_kwargs(model),
        )
    except Exception as e:
        return None, ("request", str(e))
    _record_usage(model, getattr(response, "usage", None))
    if _refused(response):
        SCORE_CHECKS["refused"] += 1
        return None, ("refused", _refusal_why(model, response))
    if _cut_off(response):
        SCORE_CHECKS["cut_off"] += 1
        return None, ("answer", f"answer cut off at the limit of {SCORE_MAX_TOKENS} tokens")
    try:
        answered = _apply_scores(batch, _answer_text(response))
    except Exception as e:
        return None, ("answer", str(e) or type(e).__name__)
    if not answered:
        return None, ("answer", "the answer named none of the jobs")
    for i in answered:
        batch[i]["_scored_by"] = model      # the scored archive names the model of each verdict
    return answered, None


def _score_group(batch: list[dict], model: str, cv_profile: str, depth: int = 0) -> None:
    """Score one group on the direct route, in place. Two attempts, as before;
    when the first was declined (a refusal), the second goes to the fallback
    model (2026-12-04). Then, when an answer came back but could not be used,
    each half is asked for separately, so one long or broken answer cannot
    cost the whole group; and the jobs a usable answer left out are asked for
    again. Both stop at _SCORE_SPLIT_DEPTH and at the run's _EXTRA_ASKS_MAX.
    Whatever is still without a verdict is marked by _finalize_scores."""
    if not batch:
        return
    answered, answer_broke = None, False
    asked = model
    for attempt in (1, 2):
        if depth:
            if SCORE_CHECKS["asked_again"] >= _EXTRA_ASKS_MAX:
                return                      # score_jobs says so once, at the end
            SCORE_CHECKS["asked_again"] += 1
        answered, failure = _ask_once(batch, asked, cv_profile)
        if answered is not None:
            break
        kind, why = failure
        # A declined answer came back but cannot be used, like a broken one:
        # it may lead to halves too, so one ad that both models decline costs
        # at most one neighbour (2026-12-04). The fallback takes the place of
        # the second attempt, so a group still makes two requests at most.
        answer_broke = answer_broke or kind in ("answer", "refused")
        print(f"  [Scorer] batch failed (attempt {attempt}/2): {why}")
        fallback = _fallback_model(asked) if kind == "refused" and attempt == 1 else None
        if fallback:
            SCORE_CHECKS["fallback"] += 1
            print(f"  [Scorer] asking {fallback} once for these {len(batch)} jobs")
            asked = fallback
        if attempt == 1:
            time.sleep(3)
    go_on = _reask_on() and depth < _SCORE_SPLIT_DEPTH
    if answered is None:
        # A service that is down is not helped by smaller requests: only an
        # answer that came back and could not be used leads to halves.
        if go_on and answer_broke and len(batch) > 1:
            half = (len(batch) + 1) // 2
            print(f"  [Scorer] asking for the {len(batch)} jobs in two halves")
            _score_group(batch[:half], model, cv_profile, depth + 1)
            _score_group(batch[half:], model, cv_profile, depth + 1)
        return
    missing = [j for i, j in enumerate(batch) if i not in answered]
    if missing:
        SCORE_CHECKS["left_out"] += len(missing)
        print(f"  [Scorer] the answer left out {len(missing)} of {len(batch)} jobs"
              + (": asking again for those" if go_on else ""))
        if go_on:
            _score_group(missing, model, cv_profile, depth + 1)


def _score_batch(batch: list[dict], model: str = HAIKU_MODEL,
                 cv_profile: str = CV_PROFILE) -> list[dict]:
    # Two attempts: one transient API error / malformed response must not cost
    # a batch of jobs (_score_group).
    _score_group(batch, model, cv_profile)
    return _finalize_scores(batch)


def _score_groups_via_batch_api(groups: list[tuple[list[dict], str, str]]) -> bool:
    """
    Score [(jobs, model, cv_profile), ...] through the Message Batches API -
    50% off every token. Returns True if the batch ran; False means the caller
    must fall back to the sync path (nothing was scored). Groups whose entries
    error inside an otherwise-successful batch are re-scored synchronously.
    """
    if os.environ.get("DISABLE_BATCH_API"):
        return False
    try:
        requests = []
        for gi, (grp, model, profile) in enumerate(groups):
            prompt = _build_prompt(grp)
            requests.append({
                "custom_id": f"g{gi}",
                "params": {
                    "model": model,
                    "max_tokens": SCORE_MAX_TOKENS,
                    "system": _system_blocks(profile, long_ttl=True),
                    "messages": [{"role": "user", "content": prompt}],
                    "output_config": _output_config(model),
                    **_thinking_kwargs(model),
                },
            })
        batch = _client().messages.batches.create(requests=requests)
        print(f"  [BatchAPI] submitted {len(requests)} requests as {batch.id} (50% token discount)")

        waited = 0
        timed_out = False
        while True:
            time.sleep(_BATCH_POLL_SECONDS)
            waited += _BATCH_POLL_SECONDS
            batch = _client().messages.batches.retrieve(batch.id)
            if batch.processing_status == "ended":
                break
            if waited >= _BATCH_TIMEOUT_SECONDS:
                # Cancel the stragglers, but HARVEST whatever already finished.
                # Returning False here used to discard completed work: one real
                # run had 8 of 15 groups succeed, cancelled all 15, then
                # re-scored everything synchronously - paying for the batch and
                # again at full price ($0.22 instead of the usual $0.07).
                print(f"  [BatchAPI] timeout after {waited}s \u2014 cancelling stragglers, "
                      f"keeping whatever finished")
                try:
                    _client().messages.batches.cancel(batch.id)
                    # Cancellation is not instant; results are only readable
                    # once the batch reports 'ended'.
                    for _ in range(15):
                        time.sleep(4)
                        batch = _client().messages.batches.retrieve(batch.id)
                        if batch.processing_status == "ended":
                            break
                except Exception as e:
                    print(f"  [BatchAPI] cancel/settle failed: {e}")
                timed_out = True
                break

        ok, redo, left_out = 0, [], []
        seen_ids = set()
        for result in _client().messages.batches.results(batch.id):
            seen_ids.add(result.custom_id)
            gi = int(result.custom_id[1:])
            grp, model, profile = groups[gi]
            if result.result.type != "succeeded":
                redo.append(gi)
                continue
            try:
                msg = result.result.message
                _record_usage(model, getattr(msg, "usage", None), batched=True)
                # A declined entry is scored directly like an errored one; if
                # the model declines there too, the fallback model is asked
                # (_score_group, 2026-12-04).
                if _refused(msg):
                    SCORE_CHECKS["refused"] += 1
                    raise ValueError(_refusal_why(model, msg))
                if _cut_off(msg):
                    SCORE_CHECKS["cut_off"] += 1
                    raise ValueError(f"answer cut off at the limit of {SCORE_MAX_TOKENS} tokens")
                answered = _apply_scores(grp, _answer_text(msg))
                if not answered:
                    raise ValueError("the answer named none of the jobs")
                for i in answered:
                    grp[i]["_scored_by"] = model
            except Exception as e:
                print(f"  [BatchAPI] parse failed for {result.custom_id}: {e}")
                redo.append(gi)
                continue
            ok += 1
            # Jobs this answer left out are asked for again on the direct
            # route (2026-12-01): they used to keep the preset score 0.
            missing = [j for i, j in enumerate(grp) if i not in answered]
            if missing:
                SCORE_CHECKS["left_out"] += len(missing)
                print(f"  [BatchAPI] the answer for {result.custom_id} left out "
                      f"{len(missing)} of {len(grp)} jobs")
                left_out.append((missing, model, profile))
        # Entries the batch never returned at all also need the sync fallback
        redo.extend(gi for gi in range(len(groups)) if f"g{gi}" not in seen_ids)

        for gi in redo:
            grp, model, profile = groups[gi]
            _score_batch(grp, model=model, cv_profile=profile)
        if _reask_on():
            for missing, model, profile in left_out:
                _score_group(missing, model, profile, depth=1)
        for grp, _, _ in groups:
            _finalize_scores(grp)
        print(f"  [BatchAPI] {'timed out' if timed_out else 'done'} after ~{waited}s: "
              f"{ok}/{len(groups)} groups from the batch (50% off), "
              f"{len(redo)} re-scored synchronously, "
              f"{sum(len(m) for m, _, _ in left_out)} jobs left out of an answer"
              + (" and asked for again" if _reask_on() else ""))
        return True

    except Exception as e:
        print(f"  [BatchAPI] unavailable ({e}) \u2014 using sync scoring")
        return False


def score_jobs(jobs: list[dict]) -> list[dict]:
    print(f"Scoring {len(jobs)} jobs...")
    print(f"  Scoring model: {scoring_settings()}")
    for key in SCORE_CHECKS:
        SCORE_CHECKS[key] = 0

    # -- Stage 1: hard pre-screening (no Claude API call) ----------------------
    to_score: list[dict] = []
    prescreened_out = 0
    for j in jobs:
        disqualified, reason, category = _hard_disqualify(j)
        if disqualified:
            j["score"] = 0
            j["reason"] = f"[Pre-screened] {reason}"
            j["disqualified_category"] = category
            prescreened_out += 1
        else:
            j["disqualified_category"] = ""
            to_score.append(j)

    print(f"  Pre-screened out: {prescreened_out} | Sending to Claude: {len(to_score)}")

    # Tag each survivor with its track so both scoring stages route it to the
    # matching CV profile. Jobs are grouped by track and each group scored with
    # its own profile - a DS job is judged against the DS-framed CV, etc.
    for j in to_score:
        j["_track"] = _classify_track(j)
    from collections import Counter
    tcount = Counter(j["_track"] for j in to_score)
    print(f"  Track split: " + ", ".join(f"{k}={v}" for k, v in sorted(tcount.items())))

    def _by_track(pool):
        groups = {}
        for j in pool:
            groups.setdefault(j.get("_track", "AI"), []).append(j)
        return groups

    def _make_groups(pool: list[dict], model: str) -> list[tuple[list[dict], str, str]]:
        import random
        out = []
        for track, group in _by_track(pool).items():
            profile = _TRACK_PROFILES.get(track, CV_PROFILE_AI)
            # P2 debias: batches used to form in stable scrape order, so a
            # job's neighbours were always the same source's postings - and a
            # pointwise judge's absolute score is measurably contaminated by
            # its batch context (arXiv:2506.22316, 2406.07791). Shuffling
            # breaks the systematic pairing; a fresh seed per run means any
            # residual composition effect averages out across runs instead of
            # biasing the same jobs the same way every time.
            group = list(group)
            random.shuffle(group)
            for i in range(0, len(group), BATCH_SIZE):
                out.append((group[i : i + BATCH_SIZE], model, profile))
        return out

    # -- Stage 2: Haiku scoring, per-track profile (cheap bulk pass) ------------
    # Large runs go through the Message Batches API (50% off every token, and
    # a cron pipeline doesn't mind minutes of polling); small runs and any
    # batch failure use the sync path.
    groups = _make_groups(to_score, HAIKU_MODEL)
    if len(to_score) < _BATCH_API_MIN_JOBS or not _score_groups_via_batch_api(groups):
        done = 0
        for batch, model, profile in groups:
            _score_batch(batch, model=model, cv_profile=profile)
            done += len(batch)
            time.sleep(1)
            print(f"  Scored {done}/{len(to_score)}")
    scored = [j for grp, _, _ in groups for j in grp]

    # Jobs still without a verdict carry SCORER_FAILED_PREFIX: node_persist
    # keeps them unseen for another try, main.node_score names them in the
    # digest (2026-12-01).
    SCORE_CHECKS["unscored"] = sum(1 for j in scored
                                   if str(j.get("reason", "")).startswith(SCORER_FAILED_PREFIX))
    print("  Scoring checks: " + ", ".join(f"{k} {v}" for k, v in SCORE_CHECKS.items()))
    if SCORE_CHECKS["asked_again"] >= _EXTRA_ASKS_MAX:
        print(f"  [Scorer] the limit of {_EXTRA_ASKS_MAX} extra requests in one run was reached: "
              f"the jobs left without a score are tried again by the next run")

    SCORE_BATCH_MEANS.clear()
    for grp, _, _ in groups:
        vals = [j.get("score", 0) for j in grp]
        if vals:
            SCORE_BATCH_MEANS.append(round(sum(vals) / len(vals), 1))

    # -- Stage 3: Sonnet re-score of finalists (budget mode), per-track profile -
    # Only jobs Haiku rates >= SONNET_RESCORE_FLOOR get the expensive second
    # opinion. Scoring overwrites score/reason in place on success and leaves
    # the Haiku values untouched on any failure, so this stage can never lose
    # a job - worst case it just keeps the Haiku ranking.
    # Stage 3 REMOVED 2026-09-04 (owner decision, cost): the Sonnet re-score
    # of finalists was a third of every run's bill (~$0.07 of $0.20) for a
    # second opinion on jobs Haiku already ranked. Haiku's ranking is what
    # decides the digest order; the constants above stay so the stage can be
    # restored in one line if the trade ever reverses.

    # Merge Claude-scored jobs with pre-screened (score=0) jobs
    scored_ids = {j["id"] for j in scored}
    all_results = scored + [j for j in jobs if j["id"] not in scored_ids]
    return all_results
