"""
application_kit.py - pre-draft answers to real screening questions (feature B4).

Screening questions are where junior applications die (wrong salary number,
blank "why us", hesitant visa answer). For each digest job hosted on a
Greenhouse board (the largest, cleanest public question API), this fetches the
ACTUAL custom questions and drafts answers with the scoring model (Claude Haiku
4.5 unless JOBHUNTER_SCORER_MODEL says otherwise) - so applying takes 3 minutes
instead of 30.

A reusable answer bank (answers.json) stores answers keyed by normalized
question text, so a question seen once ("What are your salary expectations?")
is answered instantly and for free on every future job.

Cost: at most one model call per run (all unknown questions batched), two after
a refusal. Wrapped so any failure just means jobs arrive without a kit.
"""

import json
import os
import re
from pathlib import Path

import requests

BANK_FILE = Path("answers.json")  # gitignored - persisted via Actions cache, never committed
# Sent only with JOBHUNTER_GUARD_ALL_REQUESTS=off; otherwise the scrapers' user agent (2026-12-11).
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126"}
MAX_KIT_JOBS = 12  # only build kits for the top digest jobs (bounded cost)


def _load_facts() -> str:
    """
    The personal fact sheet (contact details, salary expectation, availability)
    lives OUTSIDE this public repo: the APPKIT_FACTS repo secret in CI, or the
    gitignored personal/facts.md locally. Without it, drafting is skipped.
    """
    env = os.environ.get("APPKIT_FACTS", "").strip()
    if env:
        return env
    p = Path("personal") / "facts.md"
    if p.exists():
        try:
            return p.read_text(encoding="utf-8").strip()
        except Exception:
            return ""
    return ""

# -- Fact gate ----------------------------------------------------------------
# The drafting prompt says "using ONLY these facts", and a model can still slip
# a number in: "5 years", a wrong date, an e-mail address. These answers go into
# real applications, so each draft is checked deterministically: every number,
# date, e-mail address and URL in it must appear in the fact sheet. An answer
# that fails is not banked; the question simply stays unanswered.
_RE_FACT_TOKEN = re.compile(
    r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+"  # e-mail address (anchored: linear time)
    r"|https?://[^\s,;)]+"                       # URL
    r"|\d[\d.,/:%-]*\d|\d",                      # numbers, dates, ranges, years, percentages
    re.IGNORECASE,
)


def _fact_norm(s: str) -> str:
    s = (s or "").lower()
    return re.sub(r"(?<=\d)[.,](?=\d{3}(?!\d))", "", s)          # 45.000 == 45,000


def ungrounded_claims(answer: str, facts: str) -> list[str]:
    """Numbers, dates, e-mail addresses and URLs in `answer` that the fact
    sheet does not contain."""
    f = _fact_norm(facts)
    bad = []
    for m in _RE_FACT_TOKEN.finditer(answer or ""):
        tok = m.group(0).rstrip(".,;:)-/")
        if not tok:
            continue
        # a WHOLE token: "5" must not be found inside "45000", and "1" must not
        # be the leading digit of "1.8"; an address or URL must match to its end
        if "@" in tok or tok.lower().startswith("http"):
            pat = r"(?<![\w@./-])" + re.escape(_fact_norm(tok)) + r"(?![\w@-]|\.\w)"
        else:
            pat = r"(?<![\d.,@])" + re.escape(_fact_norm(tok)) + r"(?!\d|[.,]\d)"
        if not re.search(pat, f):
            bad.append(tok)
    return bad


# Boilerplate question labels we never draft (the form auto-fills these).
_SKIP_LABELS = (
    "first name", "last name", "full name", "email", "phone", "resume", "cv",
    "cover letter", "linkedin", "website", "github", "portfolio", "location",
    "how did you hear", "are you legally", "consent", "gdpr", "privacy",
)

_GH_URL_RE = re.compile(r"greenhouse\.io/([^/?#]+)/jobs/(\d+)", re.IGNORECASE)
_GH_JID_RE = re.compile(r"[?&]gh_jid=(\d+)")


def _norm_q(label: str) -> str:
    return re.sub(r"\s+", " ", (label or "").strip().lower()).rstrip("?:. ")


def load_bank() -> dict:
    import storage
    try:
        raw = storage.read_text(str(BANK_FILE))
    except storage.StorageUnavailable as e:
        # The answer bank is a convenience; an unreadable one must not stop
        # the digest. (It is also not saved over in that case: enrich_with_kits
        # only writes when it has added an answer.)
        print(f"  [AppKit] answer bank unavailable: {e}")
        return {}
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            return {}
    return {}


def save_bank(bank: dict) -> None:
    import storage
    storage.write_text(str(BANK_FILE), json.dumps(bank, indent=2, ensure_ascii=False))


# -- Questions through the robots guard (2026-12-11) ---------------------------
# The question request skipped the scrapers' robots guard and sent its own
# user agent. It now goes through scrapers._guarded_get with the scrapers'
# user agent: boards-api.greenhouse.io is a documented API and stays exempt
# there, so its answers do not change, and the guard takes over if the exempt
# list ever changes. The API host is not asked when it refused in this run
# (scrapers.refused_hosts, or the liveness check just before: liveness.
# LAST_LEFT_ALONE), nor after it refused a question request of this kit (429,
# 451 or 503, as the scrapers count them): the remaining jobs go without a
# kit, and one log line says so. JOBHUNTER_GUARD_ALL_REQUESTS=off (or 0) asks
# with requests.get as before.
_GH_API_HOST = "boards-api.greenhouse.io"
_REFUSALS = (429, 451, 503)
_KIT_REFUSED: set = set()            # API hosts left alone for the rest of this kit


def _guard_all_requests() -> bool:
    return os.environ.get("JOBHUNTER_GUARD_ALL_REQUESTS", "on").strip().lower() not in ("off", "0")


def _greenhouse_questions(url: str) -> list[str]:
    """Return the substantive (non-boilerplate) custom question labels, or []."""
    m = _GH_URL_RE.search(url or "")
    if not m:
        return []
    board, jid = m.group(1), m.group(2)
    try:
        if _guard_all_requests():
            import liveness
            import scrapers
            if _GH_API_HOST in _KIT_REFUSED:
                return []
            if _GH_API_HOST in scrapers.refused_hosts() or _GH_API_HOST in liveness.LAST_LEFT_ALONE:
                _KIT_REFUSED.add(_GH_API_HOST)
                print(f"  [AppKit] {_GH_API_HOST} refused in this run: no questions asked")
                return []
            r = scrapers._guarded_get(
                f"https://{_GH_API_HOST}/v1/boards/{board}/jobs/{jid}",
                params={"questions": "true"}, headers=scrapers.HEADERS, timeout=12,
            )
            if r.status_code in _REFUSALS:
                _KIT_REFUSED.add(_GH_API_HOST)
                print(f"  [AppKit] {_GH_API_HOST} answered {r.status_code}: "
                      "no more questions asked in this run")
        else:
            r = requests.get(
                f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{jid}",
                params={"questions": "true"}, headers=HEADERS, timeout=12,
            )
        if r.status_code != 200:
            return []
        out = []
        for q in r.json().get("questions", []) or []:
            label = (q.get("label") or "").strip()
            if not label or any(s in label.lower() for s in _SKIP_LABELS):
                continue
            out.append(label)
        return out[:8]
    except Exception:
        return []


# The drafts come back as structured output: guaranteed-valid JSON.
_ANSWER_FORMAT = {"format": {"type": "json_schema", "schema": {
    "type": "object",
    "properties": {"answers": {"type": "array", "items": {
        "type": "object",
        "properties": {"index": {"type": "integer"},
                       "answer": {"type": "string"}},
        "required": ["index", "answer"],
        "additionalProperties": False,
    }}},
    "required": ["answers"],
    "additionalProperties": False,
}}}
# Room for an answer on a model that thinks (thinking counts toward the limit;
# only the tokens written are billed). Claude Haiku 4.5 keeps its 1,500.
_THINKING_MAX_TOKENS = 16000


def _draft_answers(client, prompt: str):
    """The drafted answers as parsed JSON, or None when there are none this run
    (2026-12-04). The request goes to the scoring model (scorer.HAIKU_MODEL,
    the switch JOBHUNTER_SCORER_MODEL) with the scoring's rules: on Claude Haiku
    5.5 and Sonnet 5.5 adaptive thinking and the effort switch, room for the
    thinking, no sampling field, the answer read from its text blocks. A
    refusal is asked once on the scorer's fallback model, with that model's own
    request; a second refusal or an answer cut off leaves the questions for the
    next run. Each request counts in the run's model cost (scorer.TOKEN_USAGE)."""
    import scorer
    model = scorer.HAIKU_MODEL
    for attempt in (1, 2):
        resp = client.messages.create(
            model=model,
            max_tokens=_THINKING_MAX_TOKENS if model in scorer._EFFORT_MODELS else 1500,
            messages=[{"role": "user", "content": prompt}],
            output_config=scorer._output_config(model, _ANSWER_FORMAT),
            **scorer._thinking_kwargs(model),
        )
        scorer._record_usage(model, getattr(resp, "usage", None))
        if scorer._refused(resp):
            fallback = scorer._fallback_model(model) if attempt == 1 else None
            print(f"  [AppKit] {scorer._refusal_why(model, resp)}"
                  + (f": asking {fallback} once" if fallback else ": no drafts in this run"))
            if not fallback:
                return None
            model = fallback
            continue
        if scorer._cut_off(resp):
            print("  [AppKit] the answer was cut off at its limit: no drafts in this run")
            return None
        raw = scorer._answer_text(resp).strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            raw = raw[4:] if raw.startswith("json") else raw
        return json.loads(raw.strip())
    return None


def enrich_with_kits(jobs: list[dict], persist: bool = True) -> None:
    """
    For up to MAX_KIT_JOBS Greenhouse-hosted jobs, attach j['app_kit'] = list of
    {q, a}. Answers come from the bank first; unknowns are drafted in ONE call
    to the scoring model and saved back to the bank. Mutates in place; never raises.

    persist=False (a dry run) still drafts and attaches the answers in memory
    but never writes the bank: a dry run must not change state.
    """
    # The fact sheet and the banked answers were written for Werkstudent roles
    # ("hourly Werkstudent rate", "available alongside my studies"). A full-time
    # role would get those answers, which are wrong for it. Until the owner
    # adds the line "FULLTIME_KIT: yes" to the fact sheet (after covering full-
    # time availability and pay in it), full-time jobs get no screening kit.
    facts = _load_facts()
    fulltime_ok = bool(re.search(r"^\s*fulltime_kit\s*:\s*yes\b", facts, re.IGNORECASE | re.MULTILINE))
    targets = [j for j in jobs[:MAX_KIT_JOBS]
               if _GH_URL_RE.search(j.get("url", "") or "")
               and (fulltime_ok or j.get("_form") != "full-time")]
    if not targets:
        return

    bank = load_bank()
    # Collect questions per job + the set of unknowns to draft.
    per_job, unknown = {}, {}
    _KIT_REFUSED.clear()                # a new kit: no API host has refused it yet (2026-12-11)
    for j in targets:
        qs = _greenhouse_questions(j["url"])
        if not qs:
            continue
        per_job[j["id"]] = qs
        for q in qs:
            nq = _norm_q(q)
            if nq not in bank:
                unknown[nq] = q  # keep original wording for the prompt

    # Draft all unknown answers in one call to the scoring model.
    added = 0
    if unknown and not facts:
        print("  [AppKit] no fact sheet (APPKIT_FACTS secret / personal/facts.md) "
              "\u2014 skipping answer drafting")
    elif unknown:
        try:
            import anthropic
            client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
            qlist = list(unknown.values())
            numbered = "\n".join(f"{i}. {q}" for i, q in enumerate(qlist))
            prompt = (
                "Draft concise, honest answers to these job-application screening "
                "questions for the candidate, using ONLY these facts:\n"
                f"{facts}\n"
                "Rules: 1-2 sentences each; first person; confident, not apologetic; "
                "if a fact isn't given, answer generically without inventing specifics. "
                "For yes/no eligibility questions answer directly.\n\n"
                f"QUESTIONS:\n{numbered}"
            )
            # The scoring model and its request rules (2026-12-04, _draft_answers).
            data = _draft_answers(client, prompt)
            items = [] if data is None else (data["answers"] if isinstance(data, dict) else data)
            for item in items:
                i = item.get("index")
                a = (item.get("answer") or "").strip()
                if isinstance(i, int) and 0 <= i < len(qlist) and a:
                    bad = ungrounded_claims(a, facts)
                    if bad:
                        print(f"  [AppKit] answer to {qlist[i][:50]!r} dropped: "
                              f"{bad[:3]} not in the fact sheet")
                        continue
                    bank[_norm_q(qlist[i])] = a
                    added += 1
            if added and persist:           # never write the bank back when nothing was added
                save_bank(bank)
        except Exception as e:
            print(f"  [AppKit] drafting failed: {e}")

    # Attach kits from the (now-updated) bank.
    n = 0
    for j in targets:
        qs = per_job.get(j["id"], [])
        kit = [{"q": q, "a": bank.get(_norm_q(q), "")} for q in qs]
        kit = [x for x in kit if x["a"]]
        if kit:
            j["app_kit"] = kit
            n += 1
    print(f"  [AppKit] attached screening-answer kits to {n} jobs "
          f"({len(unknown)} new answers drafted, bank now {len(bank)})")
