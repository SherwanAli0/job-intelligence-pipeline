# Job Intelligence Pipeline

![Tests](https://github.com/SherwanAli0/job-intelligence-pipeline/actions/workflows/test.yml/badge.svg)
![Deploy](https://github.com/SherwanAli0/job-intelligence-pipeline/actions/workflows/deploy.yml/badge.svg)

A Python pipeline that collects job listings, ranks them against configurable candidate profiles, and delivers a personalized digest. Deployed on AWS Fargate with scoring calibration, monitoring, and offline regression tests.

Every day, this pipeline scans **300+ company job boards and public job APIs**, filters
thousands of postings down to the handful worth applying to, scores each one against
track-specific CV profiles with Claude Haiku, and delivers a ranked email digest with
pre-drafted screening answers, keyword-gap tailoring hints and freshness badges.

It runs on **AWS Fargate**, scheduled by EventBridge, with state in S3 and secrets in
SSM Parameter Store. Deploys are automatic from `main` over GitHub OIDC, with no
long-lived AWS keys anywhere.

Built and maintained by [Sherwan Ali](https://github.com/SherwanAli0) as a real
daily-driver, and as a showcase of production-minded LLM engineering on a shoestring
budget: the Batches API, prompt caching and free keyword and pre-screen gates keep most
postings away from the model. Volume and cost figures, with the date and source of each,
are under [Measured figures](#measured-figures).

> This repository was renamed from `job-hunter` to `job-intelligence-pipeline` on 3 November 2026. Old URLs redirect, and the deploy role trusts the repository by its immutable ID-based OIDC subject. The AWS resources it deploys to (ECR repository, ECS cluster and task family, S3 prefixes, SSM paths, IAM roles, log group and schedules) keep their original `job-hunter` names on purpose.

---

## Quick start

The test suite needs no API key and no network (Python 3.11):

```bash
git clone https://github.com/SherwanAli0/job-intelligence-pipeline.git
cd job-intelligence-pipeline
pip install -r requirements.txt -c constraints.txt pytest hypothesis
pytest tests/ -q
```

Everything else needs your own profile file and keys and costs money: a real run, also
with `--dry-run`, scrapes live sources and calls the Claude API. The steps are under
[Run your own](#run-your-own); what the code does is under
[What makes it interesting](#what-makes-it-interesting) and in the [repo tour](#repo-tour).

## Architecture

```mermaid
flowchart TD
    A["Sources<br/>ATS APIs · official job APIs · RSS/JSON feeds"] --> B["Cross-source dedup<br/>(one row per job across names, languages and sources)"]
    B --> C["Recall-friendly filter chain<br/>location · language · experience · seniority · degree"]
    C --> D["Stage 1: deterministic pre-screen<br/>(regex disqualifiers, zero API cost)"]
    D --> E["Stage 2: Haiku scoring<br/>per-track CV profiles, Batches API, structured outputs"]
    E --> G["Ranking layer<br/>closed-posting check · diversity quotas · remote → near Bonn → NRW ordering"]
    G --> H["Email digest<br/>screening-answer kits · tailoring hints · health warnings"]
    G --> I["Durable state (S3)<br/>seen_jobs.json · digested_keys.json · run_stats.jsonl"]
```

**Runtime.** The whole pipeline is one container image. EventBridge Scheduler starts an
ECS Fargate task at 10:00 and at 17:00 Europe/Berlin (so daylight saving is handled for
me; the second run was off from 2026-08-18 to 2026-11-17 and asks the boards only for
what is new since the morning, see the section of 17 November below). The schedule lives
in AWS, not in this repo, so the repo cannot show its current state. The task reads its secrets from SSM
Parameter Store as SecureStrings, reads and writes state in a versioned private S3
bucket, and logs structured JSON to CloudWatch. Fargate was chosen over Lambda only after
measuring the real scrape: about 40 minutes (range 36 to 72) when it moved to Fargate in
July 2026, well past Lambda's 15-minute ceiling, and slower on some later days (one
healthy run took 2 h 03 min, which is why the overlap claim below has a 4-hour TTL). A
push to `main` runs the tests, builds the image, pushes it to ECR and registers a new
task definition revision, authenticating with GitHub OIDC against a least-privilege
role. Pushes that only change Markdown files, `cv/` or the state files do not deploy.

The stages (scrape, filter, score, rank, notify, persist) are wired together as a small
[LangGraph](https://github.com/langchain-ai/langgraph) state machine in
[graph.py](src/graph.py); the nodes call the plain functions in [main.py](src/main.py), and the
graph's only branch skips scoring when nothing new was found.

Two concurrent runs would each see the same jobs as unseen and both send a digest, so
runs take a claim in S3 (conditional write, a TTL longer than the slowest healthy run,
and an owner token so a run that overran cannot release its successor's claim) and a
second run exits cleanly instead of failing. A state file that exists but cannot be
read stops the run: carrying on with empty history would re-send old jobs.

**Sources** (public endpoints; some are unofficial scrapes of public pages): Greenhouse,
Lever, Ashby, Personio, Recruitee, SmartRecruiters and Workday endpoints across 300+
company boards (372 boards plus 47 Workday tenants in
[config.py](src/config.py), counted 2026-12-28); the official **Bundesagentur für Arbeit**
job-search API; the **Adzuna** API; the **Brave Search** API (off until 13 December 2026,
when a web search through the Claude API takes its place: see the section of 4 December); the JobSpy library
(`scrape_jobspy`), further job-board scrapers (see `scrape_all` in
[scrapers.py](src/scrapers.py)); and public feeds
(Arbeitnow, Remotive, WorkingNomads, WeWorkRemotely RSS) plus other public job boards. A
monthly health-check workflow probes the configured
Greenhouse, Lever, Ashby, Personio, Recruitee and SmartRecruiters boards and fails CI
when one has been removed, so the source list can't silently rot.

## What makes it interesting

**LLM scoring with per-track CV routing.** Every surviving job is classified
(AI / ML / Data Science / Data Analyst) and judged by Claude Haiku against a CV profile
*framed for that track*: a Data Scientist job is scored against the DS-framed CV,
not a generic one. A Sonnet re-score of the finalists used to follow; it was measured
at a third of every run's bill for a second opinion on an order Haiku had already set,
and removed. Structured outputs constrain each response to valid JSON; they say nothing
about whether a score is right, which is what the golden set and `calibrate.py` below
are for. A retry plus a score-0 default means a bad API moment cannot crash the run. A
job an answer left out is asked for again in the same run, and a job still without a score
is left out of `seen_jobs.json` so the next runs try it again, at most three attempts in
total (`score_retry.json` counts them, the same pattern as the ad-body retry). Its row is
kept too (`score_retry_jobs.json`), so it is judged again even when its source does not
list it again, and the email names it with its link when it is given up (since 4 December
2026). A retried job passes through every filter except the freshness filter: it was fresh
when it was first found (since 2 December 2026).

**A measured scoring pipeline, not vibes.** A hand-labeled golden set
([golden/](golden/golden_set.jsonl)) gates the deterministic pre-screen in CI on
every push, and [calibrate.py](src/calibrate.py) measures LLM band accuracy on demand
before any prompt edit ships. The calibration set caught a real filter bug on its
first run ("ideally 2-3 years" being read as a 3-year wall).

**Recall-then-precision filtering.** The pre-scorer filter chain is deliberately
recall-friendly (unknown location is kept), while the scorer's disqualifier is the
precision stage. Both share one source of truth ([filters.py](src/filters.py)) so the
two stages can't drift apart. The filter chain is covered by regression tests seeded
with real incidents that once killed good jobs.

**Cost engineering.** Message Batches API (50% off all tokens), prompt caching on
the per-track system prompts, a free keyword gate built from the CV, and a
deterministic pre-screen that keeps most jobs away from the API entirely. Every run
records its token usage, priced per request mode and cache TTL, as `llm_cost_usd` in its
stats line. Only postings that survive the filters and pre-screen reach the model (252
on the 2026-09-04 measurement below), not everything that was scraped.

**Observability.** Every run appends a stats line to `run_stats.jsonl` in the S3
state bucket (per-source counts, filter drops, score distribution, digest mix, token
usage). A source that historically delivers jobs but returns zero for 3 straight runs,
or one that has been silent past a grace period, triggers a red warning banner *inside
the digest email*. Sources switched off on purpose are listed as retired so their
alarm does not become noise. A digest that cannot be sent fails the run.

**Losses are measured, not assumed.** An October 2026 audit traced where suitable jobs
were lost before any rule could judge them, and each fix carries a regression test:
half the search queries never ran after the schedule went to once a day, job ads
whose page failed to load were marked seen and never retried, a location written as
just "Düsseldorf" was dropped by two board integrations, and keyword and page caps
cut student roles before they were read.

**Privacy architecture.** Scoring profiles and personal prompt context load from private S3; contact and salary facts use SSM Parameter Store; drafted answers and pipeline state use private storage. Local `personal/`, CV copies, answers and rendered AWS settings are ignored. Encrypted repository secrets support the manual calibration and rollback workflows. The current source contains no embedded CV profiles and no candidate-specific facts: facts used inside scoring prompts and rule messages come from a private `candidate_facts` key and are substituted at render time, and code comments refer to "the candidate". Search-region lists remain in source as search policy. Previous commits and old container images retain historical public data; Git history has not been rewritten. See [private profile setup](aws/private-profiles.md).

## Design decisions

- **No auto-apply, by choice.** Major ATS platforms require authenticated,
  server-side integrations for submissions, and job boards prohibit automated
  applications. This pipeline optimizes the *human* application instead:
  pre-drafted screening answers, direct apply links, keyword gaps, and follow-up
  reminders. Applying stays a deliberate act, as it should.
- **Filters fail open, the scorer fails closed.** Cheap regex filters keep
  anything ambiguous; the LLM stage (which can read the description) makes the
  precision call. False negatives are unrecoverable; false positives only cost extra scoring spend.
- **State is auditable.** Seen-job ids carry last-seen dates and prune after 60
  days; every run's behaviour is one JSON line of run stats.
- **What it hunts is configuration, not architecture.** The target changed
  completely once already: it looked for junior full-time roles until its owner's
  circumstances changed, then only for Werkstudent (working-student), internship and
  part-time (Teilzeit) IT roles, and since 2026-10-14 for entry-level full-time roles as well.
  English-language ads only: remote or hybrid anywhere
  in Germany, on-site only in North Rhine-Westphalia or the Bonn belt.
  That pivot touched the CV profiles and query lists in
  [config.py](src/config.py), one required-employment-form filter, one location-ranking rule,
  and the labels on the calibration set. The regression suite is what made it
  safe: it caught the spots where the old assumption had leaked into unrelated
  code, including a language filter that treated the word "Werkstudent" itself
  as evidence that a posting was written in German.
- **Measurement outranks intuition.** The first live run of that new target
  returned an empty digest, and the per-filter drop counters said why: the
  ad-language filter had removed 62 of the 76 reachable student roles. The
  German student market advertises in German, so the language of the
  advertisement had stopped being evidence about the job, so for three weeks
  the filter applied only the explicit language *requirement* to student
  roles. Then the owner decided that digests full of
  German ads were not worth the time and reversed it: since 2026-09-07 only
  ads whose body reads as English are sent, stub bodies are fetched in full
  before being judged, and the search runs Germany-wide for remote and
  hybrid roles (on-site only in NRW) with the digest ordered remote → near
  Bonn → NRW → elsewhere, so the smaller English pool is as large as it can be. A funnel that reports what each stage killed turns a
  silent empty inbox into a one-line diagnosis.

## Repo tour

The code is in [src/](src/). Every command in this README is run from the top folder of
the repository.

| File | Role |
|---|---|
| [main.py](src/main.py) | Orchestrator: scrape → dedup → filter → score → rank → notify |
| [scrapers.py](src/scrapers.py) | All source integrations |
| [web_search.py](src/web_search.py) / [source_cadence.py](src/source_cadence.py) | Web search through the Claude API until 13 December 2026, within a daily cap; the sources a run leaves out on purpose, and when the slow ones were last read |
| [open_index.py](src/open_index.py) | Two open job APIs, an index of employers' own job pages and a board of student jobs, and an open list of entry jobs (28 December 2026) |
| [indeed_lists.py](src/indeed_lists.py) / [ba_lists.py](src/ba_lists.py) | Indeed and the Bundesagentur read as complete lists of student, internship and beginner ads |
| [text_lookup.py](src/text_lookup.py) | The text of a LinkedIn ad from another copy of the same ad |
| [coverage_check.py](src/coverage_check.py) | Once a week: how much of a list made by others the pipeline had found by itself |
| [ad_texts.py](src/ad_texts.py) | What an ad's text says about it: copies of an emailed ad, ads of employers that do not seem to exist |
| [scorer.py](src/scorer.py) | Pre-screen + Claude Haiku scoring, Batches API layer |
| [graph.py](src/graph.py) | LangGraph state machine that sequences the stages in `main.py` |
| [filters.py](src/filters.py) | Shared Germany-eligibility term lists (single source of truth) |
| [notifier.py](src/notifier.py) | HTML digest email (+ optional Notion) |
| [application_kit.py](src/application_kit.py) | Fetches real screening questions, drafts answers |
| [track.py](src/track.py) | Application tracker: funnel stats + follow-up nudges |
| [calibrate.py](src/calibrate.py) / [golden/](golden/) | Scoring calibration harness + labeled set |
| [health_check.py](src/health_check.py) | Monthly board-rot detector |
| [liveness.py](src/liveness.py) | Drops postings an employer's own API reports as closed |
| [ad_page.py](src/ad_page.py) | Whether a fetched page is the ad a web-search or Brave row names, or a list, a menu or another job's page |
| [handler.py](src/handler.py) / [storage.py](src/storage.py) | AWS entrypoint, S3 state and the overlap claim guard |
| [secrets_loader.py](src/secrets_loader.py) / [metrics.py](src/metrics.py) | SSM secrets into the environment; optional CloudWatch metrics |
| [robots.py](src/robots.py) / [robots_audit.py](src/robots_audit.py) | robots.txt rules every scraper request is checked against, and the audit that lists what they do not allow |
| [tests/](tests/) | 5,821 offline tests (`pytest --collect-only -q`, 2026-12-28), run on every push to `main` and every pull request |
| [data/](data/) | The two state files the rollback workflow commits: a snapshot from July 2026, production state lives in S3 |
| [examples/](examples/) | Fictional profile file that shows the schema of the private one |
| [aws/](aws/) | Task, schedule and IAM definitions, and `run-now.ps1` for a manual run |

## Run your own

Production runs on AWS: the [deploy workflow](.github/workflows/deploy.yml) builds the
image and registers the task definition, and [aws/](aws/) holds the task, schedule and
IAM definitions. The simplest way to run your own copy is the GitHub Actions workflow
[daily.yml](.github/workflows/daily.yml), kept as a rollback path for the AWS setup. The
workflow file still carries its cron lines; whether it is enabled is a GitHub repository
setting, not something visible in the file.

1. **Fork the repo**, edit search queries and target boards in [config.py](src/config.py), and create your private profile JSON from [the fictional schema](examples/scoring_profiles.example.json). Keep real facts in private storage, not in source.
2. **Add repository secrets** (Settings → Secrets and variables → Actions):

   | Secret | Purpose |
   |---|---|
   | `SCORING_PROFILES_JSON` | Complete private profile JSON for calibration and the rollback workflow |
   | `ANTHROPIC_API_KEY` | Scoring ([console.anthropic.com](https://console.anthropic.com)) |
   | `GMAIL_USER` / `GMAIL_APP_PASSWORD` / `GMAIL_TO` | Digest delivery (use an [app password](https://myaccount.google.com/security)) |
   | `ADZUNA_APP_ID` / `ADZUNA_APP_KEY` | Optional: [developer.adzuna.com](https://developer.adzuna.com), free tier |
   | `BRAVE_API_KEY` | Optional: Brave Search API |
   | `APPKIT_FACTS` | Optional: personal fact sheet for screening-answer drafting |
   | `NOTION_TOKEN` / `NOTION_DATABASE_ID` | Optional: Notion mirror |

3. **Enable the "Daily Job Hunt" workflow** (`gh workflow enable "Daily Job Hunt"`).
   Its cron runs at 05:00 and 13:00 UTC (twice a day, at other hours than the AWS runs);
   trigger it manually from the Actions tab to test. The Tests workflow runs on pushes
   to `main` and on pull requests.

Local run (Python 3.11, the version CI and the Docker image use; the pins in
`constraints.txt` were resolved for it):

```bash
pip install -r requirements.txt -c constraints.txt pytest hypothesis
pytest tests/ -q           # offline test suite, no API keys or network needed
export ANTHROPIC_API_KEY=sk-ant-...
export JOBHUNTER_PROFILE_FILE="$PWD/personal/scoring-profiles.json"  # your real private JSON
python src/main.py --dry-run   # NOT offline and NOT free, see below
```

**What `--dry-run` does.** It runs the real pipeline, not a simulation. It still scrapes
the live sources, sends the surviving postings to Claude (a paid Message Batches API
call), checks employer APIs for closed postings, and, if a fact sheet is configured, may
fetch Greenhouse application questions and draft answers with Haiku (the drafts are
attached in memory and not saved). It skips the email, the Notion mirror, every state
write (`seen_jobs.json`, digest memory, source registry, run stats, the answer bank
`answers.json`) and the overlap claim, with one exception: until 13 December 2026 it also
runs the paid web search through the Claude API, and books what that costs in
`web_search_budget.json`, so the daily cap holds. Use `pytest tests/ -q` for an offline check. The
same applies to the `DRY_RUN` input of the "Run job hunt now" workflow, the `DRY_RUN`
container override and `aws/run-now.ps1 -DryRun`.

A local run without `--dry-run` sends a real digest through Gmail and rewrites
`data/seen_jobs.json`, `data/run_stats.jsonl` and the other state files in the working
directory. The two files committed in [data/](data/) are a snapshot from the July 2026
move to AWS; production state now lives in S3.

## Recall audit (11 November 2026)

One production run was traced end to end: 12,972 ads scraped, 11,092 after cross-source
dedup, 650 new, 25 after the filter chain, 19 scored, 1 emailed. The sources were not the
bottleneck; the losses were inside the pipeline. What changed:

- **Audit trail.** Every job a filter drops and every job the scorer judges is written to
  `audit_<date>.jsonl` in the state store (filter name, or score, pre-screen category and
  reason), and all scores are printed in the run log. Before this, scores under the send
  threshold were recorded nowhere.
- **JobSpy.** LinkedIn and Indeed now run in separate lanes. A LinkedIn query took about 45
  seconds against under one second on Indeed, and in the combined call Indeed waited on
  LinkedIn and was cut off with it at the 30-minute limit. LinkedIn depth is 50 results per
  query (`JOBHUNTER_LINKEDIN_RESULTS`), descriptions are no longer downloaded for postings
  already seen on an earlier day, and the log reports how many queries each site finished.
- **Language rule.** German-language ads are admitted again for student, internship and
  part-time roles and marked "GERMAN AD" in the digest; an ad that demands fluent German is
  still dropped, and full-time roles stay English-only. `JOBHUNTER_GERMAN_ADS=off` restores
  the English-only rule.
- **Location rule.** A location that names no place ("", "Germany") is passed to the scorer
  and marked "LOCATION NOT STATED" instead of being treated as on-site outside NRW. A named
  place outside NRW is still dropped. `JOBHUNTER_UNKNOWN_LOCATION=drop` restores the old rule.
- **Queries and sources.** HiWi, wissenschaftliche Hilfskraft, research-assistant, trainee
  and further junior queries were added. The Arbeitsagentur title screen accepts AI, LLM, NLP
  and research titles. Fourteen guessed Workday tenants that never existed were removed and 22
  verified ones added; the Jobicy feed was added; two dead company-page URLs were corrected.
- **Fixes.** Whole-word matching for non-EU place names and the "US only" lock ("lima" matched
  "climate", "us only" matched "bonus only"); the skill radar matches whole tokens and reads
  the loaded profile; a stopped task releases its run claim on SIGTERM; ad-body fetching
  retries throttled pages, reads schema.org JobPosting data and falls back to the employer URL.

Not measured yet: how many more relevant jobs these changes deliver. The audit file is what
makes that measurable from the next runs on.

## Internship lane and watchlist (11 November 2026)

Large employers open their summer internship intake in November. Four things stood between
those postings and the digest, and each has its own change:

- **Location.** On-site roles outside North Rhine-Westphalia were dropped before scoring. An
  on-site internship anywhere in Germany is now kept and marked `ON-SITE · RELOCATION`. Other
  forms keep the NRW rule, and an internship abroad is not covered.
- **Freshness.** Internships are kept up to 14 days after posting instead of 48 hours, and
  internship queries ask the job boards for the last 7 days instead of 24 hours, so one failed
  run no longer loses that day's postings.
- **Programme wording.** Eight queries were added for the titles programmes use ("Summer
  Internship 2027", "AI Research Intern", "Student Researcher", "Praktikant ...").
- **Watchlist.** `scrape_internship_watchlist` reads the career pages of Google, Apple, SAP and
  Forschungszentrum Jülich directly on every run. The digest states how many roles each page
  listed, and a page that cannot be read is named the same day with its address. Microsoft,
  Meta, DeepMind, Max Planck, DFKI and the Helmholtz portal were tried and left out, because
  their public pages carry no job rows without a browser.

The digest also names sources that usually deliver but were empty in that run.
`JOBHUNTER_INTERNSHIP_LANE=off` restores the previous location and freshness rules. This shows
that the listed sources were read on a given day; it does not show that every internship in
Germany was found.

## Fix list (13 November 2026)

A research pass, rechecked by four independent reviews, produced a list of fixes. All of them
are in this release:

- **Workday labelled foreign jobs as German.** Nine tenants accept the Germany country facet
  and ignore it; in three days 395 foreign postings were labelled ", Germany" and two scored
  above the send threshold. A reply now counts as German only if it carries a `locationCountry`
  facet, and a place the filters know is foreign is never relabelled. Workday's
  "US - City - ST" form is recognised as foreign.
- **robots.txt for every non-API source.** Every request `scrapers.py` makes itself, and
  since 11 December every request of the liveness check and of the application kit, goes
  through a guard that checks the host's robots.txt (RFC 9309, including rules aimed at script
  clients by name); python-jobspy makes its own requests (the DuckDuckGo search library did too: it sent its searches to bing.com/search, which robots.txt disallows, and is off since 2026-11-19). Documented public job APIs are governed by their own terms and exempt; LinkedIn and
  Indeed are owner-accepted exceptions listed in `robots.OWNER_EXCEPTIONS`. The audit found:
  - robots.txt disallowed the CSB feed path `/services/rss/job/` on all 13 CSB employer sites
    in the audit (several of those files answered 404 later the same day); the allowed sitemap
    replaces the feed either way,
  - XING disallows its GraphQL search; the source now reads XING's job sitemaps and each
    page's JSON-LD,
  - service.bund.de disallows its job search; that source switches itself off,
  - Bosch's job page is disallowed (Bosch stays covered through SmartRecruiters).
  `py -3.11 src/robots_audit.py` prints every source address robots.txt does not allow.
- **E.ON** moved from careers.eon.com (Cloudflare challenge, empty since 5 November) to the
  jobs.eon.com sitemap and JSON-LD.
- **LinkedIn guest search** no longer fetches descriptions for postings seen on earlier days,
  and keeps its partial results when it runs into the time limit.
- **New sources:** 30 employers on Workable, Teamtailor and Breezy; the Helmholtz job XML; the
  Max Planck RSS; KIT and DKFZ through the d.vinci adapter (KIT had no student role that day);
  the Jülich watchlist reads the full RSS feed (97 jobs instead of 25).
- **python-jobspy 1.4.1** (from 1.1.82). A lane that returns no rows now becomes a health
  warning in the digest instead of a silent zero.
- **Smaller fixes:** the JSON-LD reader accepts any script-tag attributes, `@graph` and a
  list `@type`; body-fetch failures are logged per host; PDF ads are not read as text; the
  dedup records every source a job was seen on; the skill radar counts Go the language, not
  the word; `track.py` writes outcomes where the AWS run can read them, and `track.py eval`
  reports the interview rate by score band.

StepStone and Glassdoor stay out. StepStone's terms forbid scraping its content for reuse and
its robots.txt disallows its alert and API paths. Glassdoor merged into Indeed, Inc. on
1 July 2026, its robots.txt disallows the endpoint python-jobspy uses, and Indeed is already
a source.

## German-level gate (15 November 2026)

The runs of 11 to 13 November scored ads as strong matches although they demand German far
above the candidate's level. Of 32 ads scored 45 or more that could be fetched again,
13 ask for German above B1; one of them had scored 82. Three holes let them through,
and all three are closed:

- **The pre-screen matched fixed phrases.** It missed inflected forms ("fließende
  Deutschkenntnisse"), other word orders ("Du sprichst verhandlungssicher Deutsch"), other
  nouns ("sehr gute Ausdrucksweise in Deutsch und Englisch") and markdown-escaped hyphens
  (`Deutsch\- und Englischkenntnisse`, as python-jobspy delivers them).
  `evidence.language_demands` now reads the level stated at every mention of a language,
  lets coordinated languages share one level, and ignores a demand the ad calls a plus,
  optional or not required.
- **Nothing compared levels.** `scorer._requires_fluent_german` now drops an ad when the
  German level it demands outright is above `german_level` in the private profile. The gate
  follows the profile: at B1, ads asking for good German (B2) are dropped; once the profile
  says B2, they pass.
- **The evidence matcher called long lines met.** A requirement line longer than six tokens
  went to BM25, where "Sehr gute Deutsch- und gute Englischkenntnisse" overlapped with the
  candidate's own language line. A line that states a language level is now judged on that
  level, whatever its length.

Not changed: the phrase list and its 50-character softening window, ads that name German
without a level (a German-language student ad still arrives with the "German ad" mark), and
the scoring prompt. One golden case (g09, "Deutsch verhandlungssicher") moved from the low
band to the pre-screen, which is what its note already said. The tests in
[tests/test_german_level_gate.py](tests/test_german_level_gate.py) are built from the
wordings of the real ads.

**First production run (16 November 2026).** The gate dropped seven ads for German, and all
seven do demand it. The run also showed what the check of 15 November had not: that check
read the ads as markdown with their list breaks, while production reads the page text.
Three things followed.

- **A level in a noun.** An internship ad asking for "Kommunikations- und
  Präsentationssicherheit in Deutsch und Englisch" was sent with score 48. Nouns about
  speaking and writing that end in "-sicherheit" now state a level; "IT-Sicherheit" and
  the like do not.
- **One-line page text.** `scrapers._fetch_full_description` joined a job page into a
  single line, so "... Excellent English and German skills Strong analytical skills ..."
  gave no sign where a list item ended. The gate took the "strong" of the next item for
  the level of German, a softener of the next item excused a hard demand, and a plus
  behind "or other languages" was not seen. The page text now keeps one line per block
  element (`_block_text`), and the gate no longer lends a level word to a neighbouring
  item when a list does arrive flattened.
- **The cut removed the language line.** Page text is cut at 3,000 characters, and job
  pages state the language requirement near the end. Up to three lines that name a
  language are now kept behind a `[...]` line, inside the same limit
  (`_cut_keeping_language_lines`).

Measured on the LinkedIn ads from the 11 to 13 November audit that were still online (25
before the change, 23 after it): before, the production text and the full text gave a
different verdict for six of them (four demands lost to the cut, one excused by the next
item's softener, one ad with German as a plus dropped); afterwards for none (ten to
twelve of the ads that could be fetched are dropped in both forms). Of the 13 ads sent on 16 November, only the
internship ad above is now dropped.

An independent check before the merge ran 334 inputs, then 93 more on the fixes. It found
14 false demands from a first version of the capital-letter rule ("Strong German Presence
in the DACH region"), a bug in `_block_text` that dropped the text behind mixed `<br>`
tags, and softeners that no longer counted behind a language. All are fixed and the cases
are in the test files named below. One consequence of keeping the lines came out of it
too: a softener that stands alone on a line ("Nice to have", "Von Vorteil:") is a
heading, and the lines under it are a plus until the next heading.

Known limits, on purpose. Where a list still arrives as one line, "Good German Team
player" has the same shape as "A good German Employer", so the gate lets it pass to the
scorer: a wrong pass costs one scored ad, a wrong drop loses a job without a trace. Still
read wrongly: "Strong analytical skills in German and English" counts as a demand, and a
range such as "B2/C1" behind the language name is read as B2. The third round of fixes
was covered by tests and by the real ads, not by a third independent pass.
[tests/test_german_level_flattened.py](tests/test_german_level_flattened.py) and
[tests/test_page_text.py](tests/test_page_text.py) pin these cases, and
[tests/test_german_level_properties.py](tests/test_german_level_properties.py) states the
rule itself with Hypothesis: the level a list demands for German is the level of its
language item, whether the list arrives with line breaks, with bullets or as one line.
Not measured: a pipeline run with these changes.

## Second daily run and the archive of judged postings (17 November 2026)

**A second run at 17:00.** The pipeline had run once a day since 18 August. A second run
at 17:00 Europe/Berlin now picks up what was published after the morning run. It does not
ask the boards for the last 24 hours again: with `JOBHUNTER_SOURCE_WINDOW=since_last_run`,
set on the afternoon schedule as a container override, JobSpy (LinkedIn and Indeed) and
the LinkedIn guest search are asked for the hours since the previous completed run
started, rounded up, plus one hour. After a 10:00 run that is eight hours. The start of
the previous run comes from `run_stats.jsonl` (its timestamp minus its phase times). A
run whose digest could not be sent is skipped, because its postings still count as
unseen, and the window never grows past the normal 24 hours, which is also what a run
gets when the history names no completed run. Internship queries, which otherwise look
back a week, use the same short window in this run: the morning run has made the long
sweep. The Bundesagentur API and Adzuna take whole days and stay at one day and three
days, as on a normal run. Employer boards and feeds have no time range and are read in
full as before; `seen_jobs.json` keeps what the morning run saw out of the second one.
The freshness filter is unchanged. Each stats line records the window as `source_hours`.
If the window cannot be worked out, the run goes on with the normal one.

**Every judged posting is kept with its text.** Up to 16 November the pipeline had sent
9,266 ads to the scorer and kept the text of 346, all of them emailed ones scored 45 or
more; the audit file has every score since 11 November, without the ad text. Nothing
showed what a low score had been given to, so the scorer could not be checked against
hand labels beyond the small calibration set. Each delivered run now appends every
posting that reached the scoring stage to `scored_<date>.jsonl` in the state store: the
text (up to 8,000 characters), the score, the score the model returned before the
stale-posting penalty, the reason, the model, how many characters of the text the model
was shown, and the pre-screen rule for a posting that a rule dropped. A job that stays
unseen for another try (its ad body could not be fetched, or the model returned no score)
is left out and kept when the retry judges it, so each posting is stored once, with the
text its verdict was based on. The files are private state like the postings archive:
git ignores them and they are never part of this repository.

Not measured: a production run with either change.
[tests/test_scored_archive_and_second_run.py](tests/test_scored_archive_and_second_run.py)
covers both.

## An employer's history read as a requirement, and skipped LinkedIn results (17 November 2026)

**The experience filter read a company's history as a requirement.** A working-student ad
reached the pipeline through LinkedIn and was dropped before scoring. Its text opens with
"We are building on more than 180 years of experience in the fashion industry", and the
pattern for a bare "N years of ... experience" took 180 as years asked of the applicant;
four or more always drops. The same sentence stands in the employer's other ads. A mention
now counts as the employer's own history, and drops nothing, only on positive evidence:
the number is 15 or more, or the words right before the number say that the employer has
the experience ("we have", "our team has", "building on", "thanks to our", "wir verfügen
über", "dank unserer"), or the employer names itself right after the mention ("With 10
years of experience, we know the market"). It never counts when the sentence speaks to
or about the applicant ("you", "candidate", "we want", "wir suchen", "mindestens") or a
requirement word follows ("required", "vorausgesetzt"); "we" alone is no evidence, so "We
want 4 years of experience" still drops. The test is in `filters.py` and is used by the
experience filter and by the experience check before the model. A statement in the third
person with a number under 15 ("Acme has 12 years of experience") is still read as a
requirement.
Titles such as "Postgraduate Program" and "Traineeprogramm" now skip the experience
checks, as "Graduate" and "Trainee" already did.

**A drop says why.** No record of that drop existed any more; the cause was found by
running the filters again on the ad text. When the experience filter drops an ad, the
audit line now carries the words it tripped on (`why`).

**The LinkedIn guest search skipped 15 of every 25 results.** One request returns 10
cards (measured: `start` 0, 10 and 20 gave 30 different postings, and `start` 25 began with
the 26th). The lane asked for `start` 0, 25, 50 and so read the results 1 to 10, 26 to 35,
51 to 60. The offset of a query now advances by the number of cards its last request
returned, and the cards of a short last page are read as well. The number of requests per
query is unchanged.

Not measured: a production run with these changes.
[tests/test_experience_history_and_guest_paging.py](tests/test_experience_history_and_guest_paging.py)
covers them.

## A review of every dropped ad (17 November 2026)

Every ad the pipeline dropped in the runs of 11 to 17 November was read again: 7,795
different ads, first by title, place and the rule that dropped them, then the 369 doubtful
ones whose text could still be fetched, together with that text. 292 of those drops were
right, 232 of them for German (the ad asks for German above the profile's level, or it is
a full-time ad written in German). 56 were wrong and 21 could not be judged. The rules
behind the wrong drops were corrected. Run again on the same texts, 51 of the 56 reach the
model, and no right drop gets past a rule that had stopped it (286 stay dropped; the other
six had reached the model before and were scored under 45).

- **The text of a LinkedIn ad with a pay range.** The generic extractor took the first
  block whose class contains "description". On a LinkedIn page with a pay range that is
  the salary note (`compensation--above-description`), so about one LinkedIn ad in ten
  (18 of 188 fetched pages) was judged on "This range is provided by the employer. Your
  actual pay will be based on your skills and experience" and not on its text. LinkedIn's
  own description container is tried first and pay blocks are skipped.
- **Where the work is done.** "Hybrid", "Remote" and "Home-Office" in the title count as
  they do in the ad text; "Data Scientist - Hybrid - Frankfurt" had been read as on-site.
  "Ruhr Region" is in NRW.
- **Degrees.** "Currently pursuing a Master's degree" and "current enrolment in a Master's
  program" describe a student. In an internship or a student job a degree drops the ad
  only when the ad says it has to be finished.
- **Remote regions.** A remote location that names a region with Germany in it ("Remote,
  Europe, USA", "Remote - EMEA") is covered. A title written for the German market
  ("Werkstudent ...", "(m/w/d)") places a job whose location says only "Remote".
- **Wrong domain.** The embedded, hardware and biomedical words have to describe the
  role: in the title, or in the text of an ad whose title names no data or ML work. A data
  scientist at a maker of medical devices goes on to the model; a "Software Engineer"
  whose text says firmware still drops, and so does any title that names the domain.
- **Titles.** The full-time gate knows more tech titles (Forward Deployed Engineer, LLMOps
  Engineer, Database Engineer, "Business-Intelligence" with a hyphen, "Business Analyst
  Energiedatenmanagement", a trainee programme in IT), each narrow enough that
  "Stammdatenpflege", "Database Marketing Manager" and "Field Ops Engineer" stay out.
  "Junior / Mid-Level" is open to juniors. A working-student or Praktikant title is never
  senior ("Working student - PMT Architect"). "(MSc/PhD)" in brackets after a title is a
  list of accepted degrees, not a doctorate. Soft hyphens inside a title are removed.
- **Years in a biography.** "Jane Doe [CEO] • 10+ years in tech executive leadership"
  describes a founder, not the applicant.

Changed on purpose: a test had pinned that the location "Remote - EMEA" drops; it now goes
to the model. Not changed: the freshness rule (68 wanted ads were more than 48 hours old
when the pipeline first saw them), the German rules, and the model's scoring (18 of the
wrong drops were scores under 45 whose reason the ad text does not support; 18 pages gave
the model only the pay note). Not measured: a production run with these changes.
[tests/test_review_of_dropped_ads.py](tests/test_review_of_dropped_ads.py) covers them.

## Reading every search as far as it has to be read (17 November 2026)

The review above counted 68 wanted ads that were dropped only because they were more than
48 hours old when the pipeline first saw them. With a run every day that should not
happen, so the question was why the pipeline saw them late. Three causes, measured:

- **Boards read for the first time.** 40 of the 68 came from Workable, Teamtailor and
  Breezy (added on 13 November) and from Absolventa (readable again from that day). On
  their first run, 642 ads were dropped for age: what already stood on those boards was
  older than two days before the pipeline ever read them.
- **LinkedIn was read only in part.** Two lanes asked its public job search at once
  (python-jobspy with 84 queries, the first 50 results of each, and a second lane with 16).
  In the 10:00 run of 17 November LinkedIn refused 48 of the 84 queries (HTTP 429) and the
  second lane at its second request. Measured the same day, one request every four
  seconds: one query ("Werkstudent Data Science") had 379 results for the last seven
  hours, in an order that is not by date, and the wanted titles were spread over the whole
  list (the first 50 held about four in ten of the ones found in the first 280).
  "Werkstudent" alone had more than 410 for those seven hours.
- **Printed dates.** Some boards print a date older than the day the ad appears there. The
  audit line of an age drop held no date, so the share could not be counted.

XING was checked as well and reads every new ad: of 1,809 wanted postings in its sitemaps,
53 had an id within about two days of the newest, and a run reads the 60 newest.

What changed:

- **One LinkedIn lane** (`scrape_linkedin`) replaces both. One request at a time, three
  seconds apart; after a refusal it waits (60, 120, 240 seconds) and goes on more slowly
  instead of dropping the query, and after four waits in a row without an answer it
  stops. It spends its requests in an order. First, two lists for North Rhine-Westphalia read
  to the end: the words Werkstudent and Praktikum with the state as location, the region
  where on-site work counts. Then the keyword searches, page by page across all of them,
  three pages each (it was five, on the days the query got through at all; five for
  every search do not fit into one paced lane). A list keeps only the cards whose title
  names tech work; the rest would each cost a description fetch to be dropped. Measured
  on LinkedIn before choosing: such a list has about 270 to 340 results for six evening
  hours, under half of them student or intern titles, and those stand anywhere in it;
  "Working Student" and "Internship" bring the same postings as the German words;
  "Trainee" brings 600 apprenticeships and "Junior" hardly a junior title.
- **How far each search was read** ([sweep.py](src/sweep.py)). A search that was cut short
  (a refusal, the lane's time) keeps its place: the next run asks it for everything since
  it was last read as far as planned, and asks it first. The marks are saved only by a run
  that delivered its digest. The digest says in one sentence how many searches were read
  as planned, and warns once a search has gone unread for more than 48 hours.
- **Indeed**: python-jobspy now runs for Indeed alone, with up to 300 results per query
  (three pages; it was one page of 100, sorted by relevance). The run log names the
  queries that still came back full.
- **An age drop keeps its date**: the audit line says "dated 2026-11-09, 8.2 days old
  when first seen".

`JOBHUNTER_LINKEDIN_LANE=legacy` brings the two old lanes back.

Not possible with this address: reading LinkedIn completely for all of Germany.
"Werkstudent" alone is about a thousand postings a day, the first 1,000 results are all a
search serves, and the filter that would cut a list down to remote and hybrid work
(`f_WT`) is ignored (with 1, 2, 3 and without it the same 140 postings came back). The
lane reports requests, refusals and the size of every list in the run statistics, so that
is decided with numbers. Not changed: the freshness rule, and what happens to the ads
already on a board when the pipeline reads it for the first time. Not measured: how many
requests LinkedIn answers from the production address with this pacing.
[tests/test_full_daily_sweep.py](tests/test_full_daily_sweep.py) covers the lane and the marks.

## An ad that is new on a board the pipeline already reads (17 November 2026)

The freshness rule reads the date an ad prints. That date is not always the day the ad
appeared: a re-opened posting keeps its first date, some boards print the day the
requisition was created, and XING postings with a brand-new id carried dates days back.
Such an ad was dropped as old on the day it showed up, although the pipeline could not
have seen it earlier.

Where the pipeline can tell that an ad is new, the printed date no longer decides:

- **Boards read as a whole.** Greenhouse, Lever, Ashby, Personio and Recruitee hand over
  a company's whole list in one answer, and the LinkedIn lists for NRW are read to their
  end. Each scraper names the boards it read. An ad the pipeline has not seen, on a board
  that an earlier delivered run read within the last 48 hours, is new there.
- **XING.** The sitemaps name every posting, and an id only grows with new ones. Every
  posting above the newest id of the last delivered run is read (up to 200; before, the
  newest 60 of everything) and counts as new. The rest of the 60 keeps the date rule.

Unchanged: a board read for the first time has no earlier read, so what already stands on
it is still judged by its date. Keyword searches, Indeed and Adzuna keep the date rule:
there the pipeline sees a part of the results, and an ad it has not seen may be old.
Workable, Teamtailor, Breezy, SmartRecruiters and Workday are not included.

Two safeguards. Every copy of a job that is merged into another one across sources is now
marked as seen with it; until then a losing copy stayed unseen, and when it turned up
alone on a later day it looked new. And at most 60 ads a run get past the age rule this
way: if the memory of seen ads were ever emptied, every old ad on a known board would
look new. Past the limit the printed date decides again and the digest carries a warning.

The email marks such an ad "new on this board", the audit line of its score says so, and
the run log counts them. Not measured: how many ads a day this keeps.
[tests/test_new_on_a_read_board.py](tests/test_new_on_a_read_board.py) covers it.

## Four gaps closed after the first run of the LinkedIn lane (17 November 2026, night)

The lane's first run from the production address read 95 searches with 333 requests, none
refused, both NRW lists to their end, and the whole scrape took 22 minutes where it had
taken 40. Four things were still open:

- **LinkedIn keyword searches are read five pages deep again.** It was three while nobody
  knew what LinkedIn answers from that address. The lane has 40 minutes.
- **A board read for the first time.** What stands on a newly added board is not new, but
  the pipeline could not have seen it earlier: on 14 November three new feeds lost 642 ads
  to the age rule on their first day. Such ads now pass the age rule too, behind the ads
  that are new on known boards and within the same limit of 60 a run. Within the limit,
  ads whose title names tech work go first, so a large board does not use it up on ads
  the later checks drop anyway. What is past the limit waits: it is left out of the
  memory of seen ads, the next run meets it again, and the digest says how many are
  waiting. Not more than 600 wait. Past that the printed date decides, as it did for
  everything past the limit in the section above: without that end, a lost memory of seen
  ads would let every old ad on every board through, 60 a run, for months.
- **Workable, Teamtailor and Breezy** name the boards they read, like the other feeds that
  hand over a company's whole list, so the rule for ads new on a known board covers them.
- **DLR.** From 17 November jobs.dlr.de answers every job page with HTTP 403 and "Policy
  ID: cq_botdefence_system_policy", while its sitemap and robots.txt stay open. The site
  is not asked in another way, and after three refusals it is not asked again in that
  run. What a sitemap address itself says (place, title, link) goes to the digest as a
  list "To check by hand", without a score, after the checks a title and a place can pass
  (student form, tech work in the title, focus area). Read that way on 17 November, the
  list held 12 roles. One email lists 15 of them; the rest stay out of the memory of seen
  ads and follow in the next emails. A copy of the same job that can be read beats the
  copy known by title only. DLR's own spelling of a student role ("Studentin (w/m/d)
  ...") is picked, and a row picked by that spelling alone counts as a student role.

Not included: SmartRecruiters and Workday in the rule for ads new on a known board (their
lists are read in part). A waiting ad whose board is then not read for more than 48
hours is judged by its printed date after all, like any ad on a board that was not read
for that long. Not measured: a morning run with five pages per search.
[tests/test_remaining_gaps.py](tests/test_remaining_gaps.py) covers the four.

## LinkedIn read five times a day (18 November 2026)

The first scheduled run with five pages per search (18 November, 10:00) read 2 of 95
LinkedIn searches as far as planned. LinkedIn refused seven times, and after each refusal
the lane's pause grew by half and never shrank again: from minute 22 on it asked once
every 12 seconds, and 93 searches were cut short. Measured the same day: from a new
production address LinkedIn refused after 20 requests at one every 8 seconds, never sent a
Retry-After header, and an address it had refused was still refused more than an hour
later. Thirteen open-source LinkedIn readers were read for how they cope (JobSpy,
py-linkedin-jobs-scraper and others): those that read more than this one do it with
proxies or a signed-in session, which this project does not use.

- **The pause comes back down.** After a refusal it grows by half (never past 12 s); after
  20 answers in a row it shrinks by the same step, never below 3 s. Same scheme as
  py-linkedin-jobs-scraper.
- **One request at a time, texts included.** The job texts were fetched two at a time
  between the search pages, in bursts, which is what LinkedIn refuses. The lane now
  fetches them one at a time with its own pause, and only within its 40 minutes; past
  them the email run fetches what it needs for the postings that passed the checks.
- **LinkedIn is read five times a day.** Besides the two email runs, LinkedIn is read on
  its own at 06:30, 13:30 and 22:30 (`JOBHUNTER_MODE=linkedin`, `main.read_linkedin_only`):
  the same lane, plan and search marks, no other source, no model, no email. What such a
  read finds waits in `linkedin_inbox.jsonl` (`src/li_inbox.py`) and goes into the next
  email run in front of what that run reads itself; seen_jobs decides what is new, so
  nothing is taken twice. Each read asks only for the hours since the last one, so its
  lists and searches are short enough to finish. Two reads never run at once: a
  LinkedIn-only read skips itself while an email run holds its claim, and an email run
  waits up to 20 minutes for a LinkedIn-only read to finish (a claim older than such a
  run can take is left over from a crash and counts for nothing). If the waiting
  postings cannot be read, the email says so and they follow in the next run; a
  LinkedIn-only read then stops before asking LinkedIn, so it overwrites nothing.
- **"Werkstudent" and "Praktikum" for all of Germany, read to the end.** 135 postings in
  the last hour for "Werkstudent" at noon, 15 requests. With five reads a day such a list
  covers three to eight hours, under LinkedIn's limit of 1,000 results. The cards keep only
  tech titles, like the NRW lists; keyword searches with these words (or "Working Student"
  and "Internship", which LinkedIn answers with the same postings) are read after
  everything else. A list for all of Germany that reaches 1,000 counts as read and the
  digest says so; read for the first time it asks only for the last three hours.
  **Off again since 19 November** (see the next section): neither list finished in five
  reads.
- **Part-time, by search, not as a list.** "Teilzeit" in NRW alone had more than 118
  postings in one hour (measured the same day; LinkedIn refused before the end), 5 with
  tech work in the title and none with both, because LinkedIn matches every ad that
  mentions the word, "Vollzeit oder Teilzeit" too. Fourteen keyword searches pair
  part-time with tech work instead: seven with NRW as location (on-site there is wanted)
  and seven for all of Germany with remote and hybrid words, next to the six part-time
  searches that were there. The filters treat a part-time ad as before: part-time said
  in the title or the text, and tech work in it.

Not included: proxies, other addresses on purpose, a signed-in session, and data bought
from third parties (several sell LinkedIn postings; that needs the owner's decision).
Keyword searches are still read five pages deep, ranked by LinkedIn, not to their end.
[tests/test_linkedin_complete_read.py](tests/test_linkedin_complete_read.py) covers it.

## Fixes after the first day of five LinkedIn reads (19 November 2026)

Each open problem was looked at before anything was changed (the code, the run logs and a
few plain requests to each site).

- **LinkedIn.** From 18 November 11:58 on, LinkedIn refused every read within its first 1 to
  17 requests and then about every fifth, even at a 12-second pause; a read got 96 to 176
  pages. The lists for all of Germany never finished in five reads (they need 100 to 230
  requests a read) and are off again. Five keyword searches look for student roles with
  remote and home-office words instead, and every read now records, per search, the pages
  answered, the postings found, the postings no other search found and how many of those
  were new (`per_search` in the run statistics): the searches that only repeat others can
  be cut on that record. As before 18 November, every keyword search gets its first page
  before any gets a second (with the lists for all of Germany on, those with their words
  had waited until last).
- **Deloitte** had given 0 roles since 14 November. The career-site scraper joined a relative
  link as `host.split("/jobs")[0] + href`, which on a host starting with "jobs." gave
  `https://job/...`, and Deloitte's `/sitemap.xml` is an RSS feed without `<loc>` entries,
  so neither route gave a readable link (the other four "jobs." hosts were rescued by their
  sitemaps). Links are now joined with `urljoin`, and a sitemap without `<loc>` entries is
  read as an RSS feed: 85 student links in Deloitte's feed that day.
- **Workday company pages** fell from about 1,250 jobs to between 0 and 26 with nothing in
  the log. An answer other than 200 ended a company silently. Every such answer is now
  counted and the log names the codes and companies; after a 429 or 503 a company waits
  once (Retry-After, at most 60 s) and asks again; a 403, or a second 429 or 503, leaves
  the company alone for the rest of the pass; a run in which no company gave a job
  and some answered with errors puts a warning in the digest. The cause itself shows in
  the next runs' logs.
- **Web search.** The DuckDuckGo search library sent the 24 searches to bing.com/search,
  which robots.txt disallows for every user agent, and its requests never passed the
  robots guard. It is off (owner's word); the Brave Search API runs the same searches.

[tests/test_sources_fixes_1119.py](tests/test_sources_fixes_1119.py) covers the four.

## A check of five days of runs (24 November 2026)

Every ad the pipeline emailed, scored or dropped from 20 to 24 November was read again, and
three LinkedIn searches were read deeper from another address.

- **LinkedIn keyword searches are read one at a time, each to its end.** Before, every read
  took the first page of each keyword search and then went page by page across all of them.
  LinkedIn's allowance (70 to 140 requests a read) ran out on the first pages: 112 of 114
  searches were cut short in every run, and the keyword searches had not been read to their
  end for 124 to 159 hours. Over nine email runs the first pages (335) brought 56 postings no
  other search found; 15 deeper pages of three searches held 25 new postings the pipeline
  had never seen. Now, after the two NRW lists, the search that has waited longest is read
  to its end (at most 200 results), then the next; what a read does not reach goes first in
  the next one. A keyword search asks for what it has not read to its end, but never for
  more than the age rule lets through (48 hours, a week for an internship search), and no
  longer for a whole day or week again right after it was read.
- **Pre-screen.** "very good German or English" and "German or English" are no German demand
  (English is enough); "Remote, Anywhere", "Worldwide" and "Global" include Germany (not
  "anywhere in the US"); a "Working Student" title places a remote job in Germany like
  "Werkstudent"; a bare "GTM" no longer counts as Google Tag Manager (it is mostly
  go-to-market).
- **Location filter.** "GER" as the country at the end of a location counts as Germany
  ("Heidelberg, GER", not "Austin, TX, GER"), a German place in the location is enough,
  and a foreign city in the first lines of the ad no longer drops a job whose ad names
  Germany as well ("Heidelberg (Germany) or San Francisco Bay Area (USA)").
- **Scoring prompt.** A work-permit cap only when the ad itself asks for one (an internship in
  Munich had been capped for a US permit its ad does not mention); an ad that offers an
  internship or a thesis is an internship; a candidate in the computer-science family is not
  penalised when the ad lists computer science, data science, AI, software engineering or a
  related field.

[tests/test_scorer_fixes_1124.py](tests/test_scorer_fixes_1124.py) covers the pre-screen,
the location filter and the prompt rules; the LinkedIn order is in
[tests/test_full_daily_sweep.py](tests/test_full_daily_sweep.py).

## A week of lost jobs, counted and fixed (2 December 2026)

Everything the pipeline met from 25 November to 1 December was counted again: 14 email runs
and 20 LinkedIn-only reads, 6,677 audit lines (5,823 filter drops and 854 judged ads) and 140
emailed rows. 379 new ads looked like wanted jobs by title and place (330 distinct jobs), and
72 of them were emailed. Most of the rest were dropped for good reasons: 54 were jobs emailed
before, 164 were German-language ads that demand German above the profile's level or are
full-time, 25 were English ads that demand it. Eleven wanted jobs and two more relevant ones
were provably lost. The largest loss could not be counted directly: in the last seven reads
no LinkedIn search was read to its end, 89 of the 114 searches had last been read in full
more than seven days before, and the wanted-looking ads found only on LinkedIn fell from
12.8 a run to 4.7. What changed, by area:

**Scoring** ([scorer.py](src/scorer.py))

- **A job an answer left out is asked for again.** `scrapers.job()` gives every job score 0
  and an empty reason, so the failure marker was never written: 16 jobs from 20 November to
  1 December were saved as judged without a verdict and never looked at again. Such a job now
  carries the marker and is asked for again in the same run; after two unusable answers a
  group of ten is asked for in halves (three levels, at most 30 extra requests a run). A job
  still without a score is retried by the next runs, at most three tries in all. The digest
  says how many, names those on their last try with their links, and is sent for that
  warning even without matches.
- **Room for the answer, and the whole ad.** An answer may use 4,096 tokens (it had 1,500 for
  ten verdicts), and 16,000 on Claude Haiku 5.5 and Claude Sonnet 5.5, which the model switch
  can choose since 4 December 2026 and whose thinking counts toward the limit (see the
  section of 4 and 9 December); a cut-off answer is counted and asked again. The
  model sees up to 5,000 characters of an ad instead of the first 1,500: 641 of 741 judged ads
  were longer, and in 25 ads a line saying German is not required, or that English is the
  working language, stood after character 1,500. This adds about 19,000 to 25,000 input tokens
  to a run, about a cent at the batch prices of Claude Haiku 4.5.
- **The model's own cap is held when its reason says so, and refused where the filters
  decide.** The answer may name the cap it applied, what the cap is about and the score without
  it. A score above the named cap is lowered to it when the reason also says in words that this
  cap applied ("Capped at 20: ...", "domain cap 20 applies"): seven emailed jobs had scores above
  the cap their own reason named. The cap field alone is not enough: in the calibration run of
  2 December the model also named caps it had considered and set aside, and two good jobs were
  lowered from 72 to 35 and from 82 to 50. A cap field without such words, or such words
  without the field, keep the model's score and are counted; words that take a cap back ("would
  be capped at 20 if ...", "no 35 cap", "the cap does not apply") never count, and since 4
  December a set-aside, a condition or the rule of a cap anywhere in the cap's sentence keeps
  the score too ("cap at 50 for experience, not applied", "were 2 years required", "cap at 15
  is for PhD posts"). The prompt asks for the field only when the cap limited the score. A cap for the place in Germany is
  never applied (the filters decide the place), and a cap for German only when the German
  check finds a demand above the profile's level; then the score without the cap is used,
  never a lower one, and the reason says so. The prompt's example that capped an on-site
  Werkstudent in Hamburg is replaced by one that shows the internship rule; a domain cap needs
  the domain as a requirement, and "erste Erfahrungen", "first experience" or "idealerweise"
  state no number of years.
- **Unpaid.** "Unpaid" in a title, and "(Unpaid mandatory Internship)" with a word in between,
  now count; "unpaid leave" and "unpaid overtime" do not. Three of 951 judged ads change, all
  unpaid; one of them had been emailed with 62.
- **The German check reads a phrase with its line.** Five of 136 German pre-screens were
  wrong: "Fluency in German desirable", "German native-level skills are highly welcome", "Very
  good German skills (minimum B1)" and twice "Fluent English required (minimum C1 level).
  German language skills are a plus". A phrase-list hit now gives way when a softener ends its
  item, when the level reader reads the German on that line as a plus or at most at the
  profile's level, or when a phrase that names no language states the level of another
  language. On the 887 texts of the week exactly those five change. Since 4 December a plus or
  a level counts for German only when it is said of German in German's own clause: "Fluent
  German required (English is a plus)" and "Fluent German - English B1 is enough" demand
  German again (on the 887 texts no verdict changes). The check also reads
  wordings it did not know: "Proficiency in German", "sehr gute Ausdrucksfähigkeit in Wort und
  Schrift (Deutsch und Englisch)" and the like, "kommunizierst sicher und überzeugend auf
  Deutsch", "Deutsch (mindestens C1)" and "exceptional written and spoken German". Of the
  1,734 judged or emailed texts saved from 17 November to 1 December nine change, three of
  them emailed in the week (45, 68, 72); their soft forms ("Proficiency in German is a plus",
  "basic proficiency") stay soft.
- **A domain word in a title that also names AI, data or agent work** no longer drops the
  ad ("Intern Agentic AI for Embedded System SW Integration"); the model's domain cap judges it.

**LinkedIn** ([scrapers.py](src/scrapers.py), [sweep.py](src/sweep.py))

- **The lists ask only for their new hours, and they go first.** A list cut short after 50
  cards starts afresh with the hours since that read: its window had grown with every read
  (24, 30, 33, 37 hours) and brought back the same first cards. Since 4 December the hours it
  could not read are kept with its mark, named in the next email (also when a LinkedIn-only
  read gave them up) with the hours and the postings of them read, and read again before the
  keyword searches while they are within the list's 48 hours: from their start to now, from
  one page before the fewest postings read. The email then says they were read again, or
  that they were lost; so are hours older than the 48 hours. (The first version of 1 December
  gave the keyword searches half of every read and dropped what a list did not reach without
  a word; with 17% refused the lists then kept 77% of their postings against 99%.)
- **Job pages are asked like search pages** (4 December): one request each, the lane's
  pause, after a refusal the lane's wait (60, 120, 240 s) and no quick second ask; and once
  LinkedIn has refused in a read, a job page waits until the read's requests so far come no
  faster than search requests at the slowest pace with that read's waits. The version of
  1 December sent about twice the requests of a read.
- **A keyword search cut short goes on in the next read**, since 4 December its newest results
  first; when they end before 200, the rest is read from one page before where it stopped to
  200 plus that many. Only then does it count as read; otherwise it waits behind the others.
  From 24 to 30 November 278 of 727 keyword pages (38%) went to reads that were cut short and
  read again from page one later.
- **The warning counts the keyword searches not read as far as planned in the last 48 hours**
  and clears when every one of them was read in that time; it gives no "longest" figure any
  more and no longer counts the seven part-time keyword searches as full lists. The run
  statistics keep for every keyword search its last ten turns and the postings no other search
  or list found in them (`linkedin_lane.only_here`), to decide which searches can go.

**One row per job** ([main.py](src/main.py), [notifier.py](src/notifier.py))

- **Copies of one job become one row** across sources, names and languages: "Werkstudent" and
  "Working Student", "German Aerospace Center (DLR)" and "DLR", an English and a German ad of
  one job, one role at several sites. Six jobs reached the inbox two or three times in the
  week. Before the filters the English ad is kept, then the employer's own site, then the
  longer text (a 500-character Adzuna snippet no longer beats a full ad); a copy without
  readable text waits for a last merge among the jobs that passed the threshold. The
  emailed memory knows a job under its other names, merged copies are marked seen and
  emailed with it, and staffing agencies keep the old company-and-title key only. Among
  7,250 ads of the week 548 groups of copies formed, 140 of them beyond the old key; all 140
  were read, and none joined two different jobs. Since 4 December a German and an English
  title are versions of one ad only when every word has its counterpart, every merged copy
  leaves an audit row naming the copy it went with, and a role emailed for one town no
  longer blocks the same title in another town: such an ad goes on, and its row says "Same
  role emailed before for another site" with the earlier town.
- **Two tags in the email row.** A German ad whose text says German is not needed gets
  "GERMAN NOT REQUIRED" with those words (24 of 420 German-flagged ads of the week); a score
  that rests on under 800 characters gets "short excerpt: N characters" (all 57 judged Adzuna
  rows had 290 to 500).

**Web-search rows, boards and a missed run** ([main.py](src/main.py),
[health_check.py](src/health_check.py), [config.py](src/config.py))

- **Search pages and lists are dropped with their reason.** The Arbeitsagentur's search page
  "Jobs in Teilzeit in Herten, Westfalen" was scored 78 and emailed on 30 November. The title
  and link rules flag 61 of the 197 web-search rows of the week and none of 7,051 other rows.
- **A web-search row with under 500 characters of text** goes to the list to check by hand
  after every check, instead of being scored on a snippet: eight such rows were scored in the
  week on 252 to 357 characters, among them a JobLeads internship emailed with 79 and a job
  in Switzerland emailed with 68. A JobLeads row takes the city of its title as its place.
- **41 boards that answer 404 are removed** (14 Greenhouse, 3 Lever, 3 Ashby, 20 Personio,
  1 Recruitee), each confirmed by four checks on 1 and 2 December. The health check asks a
  404 twice, five seconds apart, and one board at a time per site.
- **A missed email run is said in the next email** when the last run record is more than 18
  hours older than the start of a run (the normal gap is 16.3 hours, 17.25 on the night the
  clocks go back, about 23 after a missed run).

**Feeds and filters** ([scrapers.py](src/scrapers.py), [main.py](src/main.py))

- **Personio feeds are read as UTF-8.** All 75 feeds that answer send `text/xml` without a
  charset, so umlauts arrived broken ("KÃ¶ln") and four GESIS ads in Köln were dropped as
  on-site outside NRW. 392 titles and 201 places of the 870 live ads were broken. Ads seen
  before keep their ids (870 of 870), so they do not come back as new.
- **Experience words about the company, its staff or its customers are no requirement**
  ("viele langjährige Kolleg:innen", "ein mittelständisches Unternehmen mit langjähriger
  Erfahrung"). Of the 169 experience drops of the week 3 are kept and 166 still drop.
- **A job retried for a missing score passes the age rule**, as a job retried for its ad text
  already did: it was fresh when first found.
- **The English filter and the Master's filter say why** in the audit: the German demand with
  its level, or the share of German words; the words around the degree. The 164
  wanted-looking English-filter drops of the week had left no words.

**Where the fixes meet.** Run together, six places needed one more change: a job retried
under the id of one copy passes the age rule when the next run keeps another copy of it; the
English filter's note quotes the German hit the check decided on, not a phrase the check set
aside; an email sent only because jobs got no score counts as sent for the missed-run line;
the scored archive keeps each copy's own score while the email row shows the highest score
of the copies and says whose it is; the warning banner escapes the job titles it now carries
and counts the warnings past the fifth; a web-search row listed by hand names the copies
merged into it, so a readable copy of the job is one click away.

| Switch | What it does | Default |
|---|---|---|
| `JOBHUNTER_SCORE_REASK` | `off`: no second question in the run for jobs an answer left out and no halves (they are still retried by the next run) | on |
| `JOBHUNTER_SCORE_MAX_TOKENS` | room for one answer, held to 1,000 to 16,000 | 4096 on Claude Haiku 4.5 (the default model), 16000 on Haiku 5.5 and Sonnet 5.5 |
| `JOBHUNTER_SNIPPET_CHARS` | characters of an ad the model sees, held to 500 to 20,000 (1500 is the old view) | 5000 |
| `JOBHUNTER_SCORE_CAP` | when a score above the cap the model named is lowered: `agree` only when its reason says that cap applied; `field` on the cap field alone (the rule of 1 December); `off` never (the cap is still recorded) | agree |
| `JOBHUNTER_SCORE_CAP_REFUSE` | `off`: caps for the place and for German without a demand are applied again | on |
| `JOBHUNTER_UNPAID_RULE` | `narrow`: the unpaid check reads the ad text in the old word orders only | wide |
| `JOBHUNTER_GERMAN_PHRASES` | `old`: a phrase-list hit decides alone, as before 2 December; the new wordings are left out too | read |
| `JOBHUNTER_GERMAN_WORDINGS` | `off`: the German check leaves out the wordings added on 2 December | on |
| `JOBHUNTER_DOMAIN_TITLE` | `old`: a domain word in the title drops the ad whatever else the title names | the new rule |
| `JOBHUNTER_LINKEDIN_SHARE` | `off`: the lane as before 1 December: list windows since the last complete read, every keyword search from page one, job pages with the quick second ask, main's marks and warning | on |
| `JOBHUNTER_SAME_JOB` | `off`: only the old company-and-title key joins copies (no last merge, no same-job test for emailed jobs) | on |
| `JOBHUNTER_ROW_TAGS` | `off`: neither email tag | on |
| `JOBHUNTER_WEB_PAGE_FILTER` | `off`: web-search lists and search pages pass, JobLeads rows keep the scraper's place | on |
| `JOBHUNTER_WEB_MIN_CHARS` | web-search rows with less text are listed by hand; `0` scores them as before | 500 |
| `JOBHUNTER_MISSED_RUN_HOURS` | hours after the last run record that bring the missed-run line; `0` or `off` switch it off. Set it to 26 if the 17:00 run is ever switched off | 18 |
| `JOBHUNTER_EXP_CONTEXT` | `off`: every "mehrjährig", "langjährig" or "several years" counts as a requirement again | on |
| `JOBHUNTER_SCORE_RETRY_EXEMPT` | `off`: jobs retried for a missing score go through the age rule again | on |
| `JOBHUNTER_SCORE_RETRY_ROWS` | `off`: a job without a score is kept as an id only and tried again only if its source lists it again (as before 4 December) | on |
| `JOBHUNTER_OTHER_SITE` | `off`: a role emailed for one town blocks the same title in every other town again, and records without a place feed the same-job test (as before 4 December) | on |

Not switchable on purpose: the failure marker and the digest sent for jobs without a score
(they restore the retry described above), the Personio decoding and its old ids, the audit
notes, the prompt edits, the removed boards and the health check's second ask.

What the fixes cannot do:

- **The model's answers.** An answer whose indexes were shifted gave jobs each other's
  verdicts, and nothing showed it; since 9 December every verdict must repeat its job's key
  (see the section of 4 and 9 December). Whether the model fills the cap, its kind and the score
  without it reliably is not known: a wrong cap still lowers a job when the reason names the
  same wrong cap, a right cap leaves a job too high when the reason does not say it applied,
  and the score without a cap comes from the model and may leave out another cap that still
  holds. The reason is read in English wordings only, and in doubt the model's score stays.
  The counters in `run_stats.jsonl` (`scoring`, among them `cap_unconfirmed` and
  `cap_mismatch`) show these cases.
- **LinkedIn from one address.** With about a third of the requests refused the keyword
  searches cannot keep up in any order: each needed its 20 pages since 24 November, 2,240
  requests for one round of the 112 against about 40 answered a read, so a busy read leaves
  them nothing after the lists, and the warning says so. Hours a list gave up are read again
  only when a read has time after the lists' new hours; at that rate many are said as lost.
  Once LinkedIn refuses, a job page costs more time than before. That LinkedIn keeps the
  order of a stretch between two reads is assumed, not measured: reading given-up hours
  again and the keyword searches' going on rest on it.
- **One row per job.** A German and an English title are joined only when every word has
  its counterpart through a short word list (since 4 December; until then one word in five
  could differ, and two different jobs of one employer could become one row); a pair worded
  with words the list does not know stays two rows. Ads emailed before 1 December carry no
  place, so they block only what the old check blocked (the same company and title key, the
  loose key, the link): a copy of such a job under another name, role word or language can
  come once more. A staffing agency the name list misses counts as an employer.
- **Snippets.** Adzuna rows are still scored on 500 characters: the site refuses this client
  and its API gives no full text. They carry the "short excerpt" tag.
- **Not recovered.** The four GESIS ads and the three experience drops of the week
  stay marked as seen. A Personio ad seen with a broken title keeps its old id, and a copy of
  that job on another source is now merged into it and not judged again.
- **The German check.** In a list that arrived as one line, a softener that ends the item
  before ("... von Vorteil Verhandlungssichere Deutsch- und Englischkenntnisse") still spares
  the demand behind it. The English filter reads the text in lower case and cannot tell a
  heading "Plus" from German as a plus, so there it trusts only a level.
- **By hand and on the schedule.** About one web-search row a day goes to the list to check
  by hand, most of them not wanted. A removed board that comes back is not checked by
  anything. The missed-run limit has to follow the schedule.

Measured in tests: 1,378 new tests in eleven files, each first run against the code before its
change: [tests/test_fixes_1201_scoring.py](tests/test_fixes_1201_scoring.py) (73, 59 failed
there), [tests/test_fixes_1201_cap_kinds.py](tests/test_fixes_1201_cap_kinds.py) (94, 56),
[tests/test_fixes_1201_linkedin.py](tests/test_fixes_1201_linkedin.py) (76, 61; 37 of them
changed on 4 December for the order above),
[tests/test_fixes_1204_linkedin.py](tests/test_fixes_1204_linkedin.py) (48, 38 failed on the
version of 1 December),
[tests/test_fixes_1201_one_row.py](tests/test_fixes_1201_one_row.py) (140, 72),
[tests/test_fixes_1201_rows_and_boards.py](tests/test_fixes_1201_rows_and_boards.py) (103, 91),
[tests/test_fixes_1201_feeds_and_filters.py](tests/test_fixes_1201_feeds_and_filters.py) (86,
33), [tests/test_fixes_1201_combined.py](tests/test_fixes_1201_combined.py) (26, 10 on the
branches merged without the last changes),
[tests/test_fixes_1201_german_wordings.py](tests/test_fixes_1201_german_wordings.py) (44, 16)
and [tests/test_fixes_1201_cap_agreement.py](tests/test_fixes_1201_cap_agreement.py) (213, 187),
and for the fixes of 4 December [tests/test_fixes_1204_review.py](tests/test_fixes_1204_review.py)
(475, 326). The tests that passed there guard what must not change. Seven existing tests in six
files were changed on purpose, each for a rule above, and on 4 December four more in two files
(the LinkedIn order and job pages, each still checking the old behaviour with the switch off) and
three tests of the new files of 1 and 2 December for the rules of that day. The figures from real ads come from the
saved state of the week, read again offline; no test asks the model or a job site. Not
measured: a production run with these changes, and a calibration run of the final prompt
and cap rule (the run of 2 December came before the cap rule above).

## Web search through the Claude API until 13 December, slow sources every ten hours (4 December 2026)

From 4 to 13 December 2026 a full run with an email starts every two hours (the owner's
decision of 4 December; the schedule lives in AWS), and afterwards the 10:00 and 17:00
email runs and the LinkedIn-only reads return. Three changes make the code fit both:

**Web search through the Claude API** ([web_search.py](src/web_search.py)), source
`ClaudeWebSearch`, in place of Brave up to and including 13 December (Berlin date). Up to
five searchers run at once, each taking the next of twelve search groups, the group
searched longest ago first (under the $7 cap below, a run's share usually holds one request,
so most runs start one searcher and the later runs of a day more): nine groups of large
employers (Bonn, Cologne, the Rhineland, the Ruhr and the rest of North Rhine-Westphalia,
consulting, tech, AI and industry, mobility and finance) and the 24 Brave queries in three
groups of eight. A request names the model
`claude-sonnet-5-5` (the owner's choice; a switch selects `claude-opus-5-5`; thinking stays
adaptive, and the effort comes from a switch, `medium` by default), the web search server
tool with dynamic filtering (`web_search_20260209`, the version the documentation names for
both models; up to 8 searches, results localised to Bonn, LinkedIn, Indeed, XING,
StepStone, Glassdoor and eight listing portals blocked) and the server-side fallback the
documentation recommends (`fallbacks: "default"` with the beta header
`server-side-fallback-2026-07-01`). There is no web fetch tool: ad pages are read only by
the pipeline, through its robots guard. The answer comes back through a strict tool
(`report_postings`), because structured output cannot be combined with web search, whose
citations are always on. A posting is kept only when its link is one of the links the
searches of that answer returned, and it keeps the link in the form the search returned it;
blocked sites, listing portals and titles of job lists are dropped, each drop counted with
its reason. The ad page is then read through the robots guard, and a page that gives no ad
text puts the row on the list to check by hand: the model's summary of a search result is
never scored as if it were the ad. The rows take the pipeline's own web-search checks
(search pages and lists, a job link for full-time rows, rows with too little text). An
error ends only the searcher it happened to; the others go on.

**Money.** A daily cap of $7 per Berlin date (the owner's decision of 4 December; $9 when
this section was first written), spread over the day's remaining runs and kept in
`web_search_budget.json` in the state bucket: at most $7 for each day it runs up to 13
December. Scoring what it finds adds a little; the cost of a whole day is in the section of
4 and 9 December. Before a request starts, its highest likely cost is reserved: 150,000
input tokens and a full 20,000 output tokens at the dearer of the model's and its fallback
model's prices, plus 8 searches ($0.58 for Claude Sonnet 5.5, $1.33 for Claude Opus 5.5). A
request starts only when the run's share and the day's cap both hold with every open
reservation counted, so searchers running at once can never pass them together, and a run
starts fewer than five when its share does not hold five. When the answer arrives, its
reservation gives way to the cost worked out from its usage (Claude Sonnet 5.5: $2 and $10
per million input and output tokens, cache writes $2.50 or $4, cache reads $0.10; Claude
Opus 5.5: $4, $20, $5 or $8 and $0.20; a fallback model at its own prices; $10 per 1,000
searches), written at once, also in a dry run, because the money is spent all the same. No
request is retried automatically; a timed-out request stays booked at its reservation; an
unreadable budget file sends nothing, and a broken one counts the day as spent. The web
search's cost is part of the run's `llm_cost_usd`; `run_stats.jsonl` gets a `web_search`
key (model, requests, searches, rows kept, listed by hand and dropped with their reasons,
cost this run and today, the cap, and the same figures per searcher), and the email the
line "Web search: N searches, $X this run, $Y today of the $Z daily cap (K searchers)".

**Brave off, slow sources every ten hours** ([source_cadence.py](src/source_cadence.py),
[scrapers.py](src/scrapers.py), [main.py](src/main.py)). Brave sends no request up to
and including 13 December, nor while `BRAVE_MAX_QUERIES` is negative (the two-hour schedule
passes -1). Adzuna (its free key has daily and weekly limits), Remotive and Jobicy (their
owners ask not to be polled often) and the Workday company pages (which answer HTTP 429
every run) are read at most every ten hours. A source left out on purpose is not called:
the email's source line names it, `run_stats.jsonl` lists it under `sources_skipped`
instead of counting it as zero, and the dead-source checks leave it out and do not count
the runs that skipped it. When each slow source and each web-search group was last read
is kept in `source_reads.json`, saved like the search marks only by a run that
delivered. The email shows five grey notes instead of four.

| Switch | What it does | Default |
|---|---|---|
| `JOBHUNTER_WEB_SEARCH_UNTIL` | last Berlin date with web search; `off` switches it off at once | 2026-12-13 |
| `JOBHUNTER_WEB_SEARCH_DAILY_USD` | daily cap in US dollars for web search; `0` sends nothing | 7.0 |
| `JOBHUNTER_WEB_SEARCH_MODEL` | `claude-sonnet-5-5` or `claude-opus-5-5`; any other value uses the default | claude-sonnet-5-5 |
| `JOBHUNTER_WEB_SEARCH_SEARCHERS` | searchers at once, held to 1 to 10 | 5 |
| `JOBHUNTER_WEB_SEARCH_EFFORT` | `low`, `medium`, `high`, `xhigh` or `max` | medium |
| `JOBHUNTER_WEB_SEARCH_MAX_USES` | searches per request, held to 1 to 20 | 8 |
| `JOBHUNTER_WEB_SEARCH_RUN_HOURS` | hours between two runs, for spreading the cap | 2 |
| `JOBHUNTER_BRAVE_OFF_UNTIL` | last Berlin date on which Brave sends no request; a past date turns it on again | 2026-12-13 |
| `JOBHUNTER_SLOW_SOURCE_HOURS` | Adzuna, Remotive, Jobicy and Workday read at most once in so many hours; `0` every run | 10 |

What these changes cannot do:

- **Not measured against the API.** No request was sent from this change. The request
  follows the documentation and the pinned SDK (`anthropic` 1.4.0 has `fallbacks`, the
  web search tool types and the fallback usage entries, so the pin is unchanged). The first
  live run shows whether web search is enabled for the organisation: if not, the log and
  the email line say so and the run goes on without it. What a request costs is an
  estimate, about $0.20 to $0.30 on Claude Sonnet 5.5.
- **The reservation is an allowance, not a bound.** The API sets no limit on a request's
  input tokens: an answer that reads more than 150,000 of them costs more than its
  reservation, and the day can end over the cap by that much (the next request sees it).
- **Every group once a day.** A simulated day of twelve runs at $7 pays for 33 requests at
  $0.20 each, 22 at $0.30 and 12 at $0.58, all twelve groups each time. With Claude Opus
  5.5 ($1.33 reserved) the runs' shares hold no request before about 14:00, and when a
  request costs more than about $0.40 not every group is searched every day.
- **The spread assumes a run every two hours.** With fewer runs a day it spends less than
  the cap, never more. A run that crosses midnight books its spending to the day it began.
- **Slow sources on the normal schedule.** The 17:00 run comes seven hours after the
  morning run, so from 14 December Adzuna, Remotive, Jobicy and Workday are read once a
  day, at 10:00; `JOBHUNTER_SLOW_SOURCE_HOURS=6` reads them at both runs.
- **The model's reading.** The posting date is what the model read in the search result,
  and an old date drops the row at the age rule as for any source. A link it reports with
  another query string than the search returned is dropped.
- **After 13 December** the source stays in the run and says once in each run's log that
  it sends nothing. If it is ever removed from `scrape_all`, its name belongs in
  `main._RETIRED_SOURCES`, or the registry check reports it as dead.

Measured in tests: 126 new tests in
[tests/test_fixes_1204_web_search.py](tests/test_fixes_1204_web_search.py). Run against
the code before the change with the two new modules in place, 89 failed; the
37 that passed test those modules alone, and without them no test of the file can
run. No existing test was changed, and no test asks the API or a job site.

## Follow-up of 4 and 9 December 2026

After the fixes of 2 December went live (#30), four follow-up changes were made on 4
December, and that evening the owner decided which model scores the ads until 13 December
and what web search may cost. A check of the 63 two-hourly runs from 4 to 9 December (739
ads judged by the model, 153 emailed jobs) found, among other things, three faults that none
of them fixed. All of it is here; the four changes of 4 December are told in more detail in
the sections of 2 and 4 December above (the sentences that say "since 4 December").

**The four changes of 4 December**

- **The fixes of 2 December, checked again** ([main.py](src/main.py),
  [scorer.py](src/scorer.py), [notifier.py](src/notifier.py)). It turned out
  that a German and an English title one word apart could join two different jobs of one
  employer, that cap wordings the model had set aside were read as applied, that a plus next
  to German could spare a German demand, that a job left without a score was never judged
  again when its source did not list it again, and that a role emailed for one town blocked
  the same title in every other town. Since then a German and an English title are one ad
  only when every word has its counterpart, every merged copy leaves an audit row, a
  set-aside or a condition anywhere in a cap's sentence keeps the score, a plus or a level
  counts for German only when it is said of German, a job without a score keeps its row
  (`score_retry_jobs.json`) and is judged again from it, and a role emailed for another town
  goes on with a note. Odd scores and log keys no longer stop a run, and every value the
  email shows is escaped.
- **The LinkedIn lane** ([scrapers.py](src/scrapers.py), [sweep.py](src/sweep.py)). The
  version of 1 December gave up the hours a list could not read without a word and sent
  about twice the requests of a read. Those hours are now kept, named in the next email and
  read again within the list's 48 hours; job pages are asked like search pages, and once
  LinkedIn has refused, a job page waits until the read's requests come no faster than
  search requests at the slowest pace; a keyword search cut short goes on with its newest
  results first.
- **Web search through the Claude API, Brave off, slow sources every ten hours**
  ([web_search.py](src/web_search.py), [source_cadence.py](src/source_cadence.py)), for the
  two-hourly runs up to 13 December: see the section of 4 December above.
- **The scoring model as a switch** ([scorer.py](src/scorer.py),
  [calibrate.yml](.github/workflows/calibrate.yml)). `JOBHUNTER_SCORER_MODEL` chooses Claude
  Haiku 4.5, Claude Haiku 5.5 or Claude Sonnet 5.5. On Haiku 4.5 the request is exactly the
  one of before. The two newer models think adaptively, take an effort level and get 16,000
  tokens of room, because their thinking counts toward it; thinking switched off is sent as
  `disabled` to Haiku 5.5 and as `between_tools` to Sonnet 5.5, which refuses `disabled`. No
  request carries a sampling field, and the answer is read from its text blocks only. A
  group the model declines (`stop_reason` "refusal") is asked once on Claude Haiku 4.5; when
  that fails too, the group goes the way of an unusable answer (halves, then the next run).
  Prices per million input and output tokens: Haiku 4.5 $1 and $5; Haiku 5.5 $0.10 and $0.50
  ($0.50 and $2.50 for a prompt over 100,000 tokens); Sonnet 5.5 $2 and $10, cache reads
  $0.10; batches at half price. The calibration workflow takes the model, thinking and
  effort as inputs. New counters: `scoring.refused` and `scoring.fallback`.

**The owner's decision of 4 December**

- Claude Haiku 4.5 stays the default scoring model: in the calibration runs Claude Haiku
  5.5 scored a wanted junior job too low in some runs. Until 13 December the two-hourly
  schedule passes `JOBHUNTER_SCORER_MODEL=claude-sonnet-5-5` and
  `JOBHUNTER_SCORER_EFFORT=medium`; the usual schedules after it pass no model and score on
  Haiku 4.5 again. The schedules live in AWS.
- The application kit asks the scoring model, with the same request rules. A declined
  request is asked once on the fallback model; a second refusal, a cut-off answer or an
  error leaves the questions for the next run and never stops the run. Its tokens now count
  in the run's `llm_cost_usd` and `tokens`; they were not counted before.
- Web search may spend $7 a day instead of $9 (`JOBHUNTER_WEB_SEARCH_DAILY_USD`; the
  two-hourly schedule passes 7 too).

**The fixes of 9 December**

- **A verdict lands on its own job or on none** ([scorer.py](src/scorer.py)). In the run
  that ended on 7 December at 16:44 seven verdicts in one group of ten were each written to
  the job before the one they described: a graphic-design side job got 78 and an internship
  abroad 72, both emailed, while a wanted AI working-student job got 20 and an AI internship
  15. The code checked only that an answer's index was in range. Now every job of a request
  carries a key of four signs made from its id, title, company and link (a letter first,
  never a number the model could count to), shown under its title, and every verdict gives
  that key first. A verdict whose key is missing or belongs to another job is not applied:
  the job counts as left out and is asked again in the same run, and a job still without a
  verdict keeps its row for the next run. Such verdicts are counted (`scoring.key_mismatch`)
  and logged with both titles. A request still holds ten ads: with the key a shifted answer
  can no longer put a score on the wrong job, it only costs one more request for the jobs it
  concerns; one group in about 74 was shifted from 4 to 9 December.
- **German demands in more wordings** ([scorer.py](src/scorer.py)). Eight of the 153
  emailed jobs asked for German above the profile's level. A plus heading glued to the line
  before ("... (both min. C1) Nice-to-haves First experience ...", also "Beneficial",
  "Wünschenswert", "Von Vorteil") now starts the next item instead of softening the demand
  before it; this reading needs the original spelling, which the pre-screen has. The check
  reads "German speaking - Professional proficiency minimum", German in verb sentences ("Auf
  Deutsch kommunizierst du sicher", "Du schreibst klar auf Deutsch", "Deutsch und Englisch
  nutzt du sicher") and a minimum level up to 70 characters along German's sentence ("...
  (mindestens B2)"); a softener counts only within the demand's sentence, or as a plus
  heading above its line or a plus label in front of it (since 10 December, below). A plus
  word in the clause, another language's level, or a level at or below the profile's still sets a
  wording aside. A German cap the model applied is still refused when the check finds no
  demand, but the score no longer rises when the model's reason quotes a German level above
  the profile's that the ad itself states next to German without a plus (counted as
  `scoring.cap_quote_kept`), and a score without the cap above 100 is never used. On the
  saved answers the one job raised from 20 to 78 in those days keeps its 20, and its ad
  ("both min. C1") is now stopped by the pre-screen before the model.
- **Workday** ([scrapers.py](src/scrapers.py), [main.py](src/main.py)). Job links left out
  the site, so the later text fetch could never read an ad (681 answers 404 from 4 to 9
  December), and the Workday links in the emails most likely led to "page not found" (three
  employers tested: 404 as built, 200 with the site; 16 Workday jobs were emailed since
  September). Links now carry the site (`https://{host}/{site}/job/...`); the older Workday
  source, which had `/job/` twice, builds them the same way. Workday refused 20,032 requests
  with HTTP 429 in 62 runs, and the reader asked an employer's next single ad 0.15 seconds
  after a refusal. Now, once an employer has refused in a run (its list left alone, or a
  single ad answered 429, 451 or 503), none of its single ads is asked again in that run, in
  either pass; the rows go on without text, with the working link. A 451 at the list stage,
  the robots guard's answer when robots.txt disallows the address or cannot be reached,
  leaves the employer alone at once; it used to end only that search, and every further
  search met the same answer. The later text fetch no longer asks a refused page again two
  seconds later, and it asks nothing of a Workday employer that refused the reader; a 500
  keeps its one paced second ask. (This fix first had it ask nothing more of any host that
  refused in the run; the last part of the day below waits such a host out instead.) An ad
  without text kept its retry count only when it failed in that very run, so a run that left
  Workday out (four of five two-hourly runs) erased every Workday entry, and 159 Workday ads
  came back more than three times. An entry now keeps its count when its source was left
  out, when its employer's list did not answer or was cut short, or when its site refused so
  that its page was not asked, for up to 14 days (`body_retry_from.json` says where each
  entry comes from); the three attempts still end every ad whose page was asked.

**The last part of 9 December: refusals waited out, rows without text kept**

- **The later text fetch waits a refusing host out** ([scrapers.py](src/scrapers.py)). Left
  alone after its first refusal, a host had none of its other pages asked there: on the task
  logs of 4 to 9 December that would have left about 197 of the 258 LinkedIn pages LinkedIn
  answered in the text fetch unasked, and those ads came back only if a scrape listed them
  again, which LinkedIn ads rarely do. Now a host that refuses (429, 451 or 503; LinkedIn also
  403 and 999) is asked nothing for 60 seconds after its first refusal, 120 after its second
  and 240 after its third (the LinkedIn lane's waits; a longer Retry-After counts, up to 240,
  and a host that asks for longer than that, or than the time left, is left alone for the run).
  The refused page goes to the end of that host's queue, and the pages of other hosts go on
  meanwhile. The fourth refusal, a waiting budget of 480 seconds spent with nothing else to
  ask, or the text fetch's limit of 900 seconds leaves the host alone for the run, and a
  Workday employer that refused the reader is still not asked (its ads come back with the
  next list). LinkedIn pages go one at a time at the pace the lane ended with (12 seconds in
  every run of those days), 1.5 times as slow after a refusal and a third faster after every
  20 answered pages (12, 8, 5.3, then 3.6 seconds), never under 3, where they went two at a
  time half a second apart. No page is asked more often than before: twice at most, and never
  with more requests than the old fetch sent for it (that fetch asked a refused page again two
  seconds later and a LinkedIn page again a second after an empty answer). A second ask is one
  request, and so is every LinkedIn ask; a 451 outside LinkedIn, which the old fetch never
  asked again, is not asked again; a 500's second ask two seconds later is not made once its
  host has refused meanwhile; and the employer's own page is asked only where the old fetch
  would have gone on to it. A refused page is never asked again at once. Why these limits: the runs of 4 to 9 December took 43 minutes at
  most, the LinkedIn lane 40 of them and the filters with the text fetch about two, so even a
  text fetch at its limit ends a run about an hour before the next two-hourly slot; 480
  seconds lets one host wait out all three pauses and one more host its first.
- **No caller asks a refused page again at once** ([scrapers.py](src/scrapers.py)). JobSpy's
  Indeed pages, the Brave and DuckDuckGo page reads, the web search's page reads and the
  LinkedIn guest search asked a refused page again two seconds later, and a refused XING page
  was read a second time at once. Such a page is now left for later: the later text fetch asks
  it under the rules above, and a row still without text is kept (next point). A 500, 502 or
  504 keeps its one paced second ask.
- **Rows without their ad text are kept** ([main.py](src/main.py),
  [notifier.py](src/notifier.py)). A row whose text could not be fetched (refused, failed, out
  of time, or never asked) was kept as an id only and came back only when a source listed it
  again. A row that has passed every check that does not need the text (the filters before
  the English filter, which drops it for lack of text; since 10 December the two checks that
  read the text wait for it, below) is now kept whole in
  `body_retry_jobs.json` beside `body_retry.json`, like the rows of jobs without a score. The
  next runs add it after the source counts, so it counts neither as its source delivering nor
  in the dead-source checks, and before the merge of copies, so a copy listed again joins it;
  their text fetch asks its page again, also in a run that leaves its source out. Once it has
  its text it goes through every filter and to the model like any row; a row is never scored
  without its text. When its attempts end (three failed asks, or for a page its site would not
  answer, the 14 days of the Workday fix) it goes to the email's list to check by hand, at the
  top, with its link and the note "Its ad text could not be fetched, so it has no score", and
  is marked seen once listed; rows past the list's 15 places stay kept for the next email. The
  email warns when more than five rows go by hand in one run. A run's statistics count them
  under `text_retry`: kept rows back in the run and how many got their text, rows kept, rows
  listed by hand, rows kept as ids only, and what the text fetch waited for and left. The file
  is read and written through [storage.py](src/storage.py) like every state file, under the
  state prefix in S3, and ignored by git for a local run. There is no list of state files to
  extend: each file is read and saved under its own name, and the files added on 4 and 9 December
  (`score_retry_jobs.json`, `body_retry_from.json`, `web_search_budget.json`,
  `source_reads.json`) are handled the same way.

**Repairs of 10 December**

- **A plus heading above a line spares the German on it again** ([scorer.py](src/scorer.py)).
  Since 9 December a softener counted only within the demand's sentence, and a line break
  ends one, so "Nice to have:" above "- Fluent German", or "Das wäre von Vorteil:" above
  "- Verhandlungssichere Deutschkenntnisse", no longer reached the line under it: such an
  English ad was dropped at the pre-screen as demanding German. A demand is now set aside
  when the nearest heading above its line is a plus heading, read as the level reader reads
  headings (a softener alone on its line, or a line ending with ":" that holds one), with the
  lines between passed over up to another heading or 14 lines; a plus label opening the
  demand's clause counts the same way ("Bonus: German (at least B2)", "Pluspunkte: Du
  schreibst klar auf Deutsch"). A softener in a sentence of its own still softens nothing
  ("Experience with dbt is nice to have." above "Fluent German is required.").
- **German as a plus with its level in between** ([scorer.py](src/scorer.py)). "Deutschkenntnisse
  auf C1-Niveau sind wünschenswert", "German on a C1 level is desirable", "Deutsch auf
  mindestens B2 Niveau ist wünschenswert" and "German skills of at least B2 level would be an
  advantage" were read as demands, because the level and its preposition stood between German
  and its plus; now the plus is German's when only the words of the demand stand between. A
  plus of another item or language behind German's level leaves the demand ("German (min. C1)
  and a driving licence is an advantage", "German at least B2 - French is a plus"). On the 1,662
  saved judged and emailed rows of 1 to 9 December these two repairs change no verdict: the 24
  rows that the German check of 9 December newly reads as demanding German still are, and so
  are the ten demand lines of its tests.
- **A German cap kept only for German as a language** ([scorer.py](src/scorer.py)). The rule
  that keeps a German cap when the reason quotes a level the ad states took "our German
  office", "the German market", "Deutschland" and "im deutschen Markt" for German, and the
  "fluent" of "fluent English" for German's level, so an English-only ad kept a cap the model
  set by mistake. Now German counts as a language only, a misspelt "Deutschkentnisse" still
  counts, and a level with another language within 25 characters behind it is that
  language's. The ten German caps of the saved rows keep their verdicts and scores.
- **Rows without their text wait for it before the checks that read it** ([main.py](src/main.py),
  [scrapers.py](src/scrapers.py)). The Tech-relevance and Focus-area filters read the ad text
  when there is one; without it they judged a row on its title and place and dropped it for
  good: 1,479 rows in the 63 runs of 4 to 9 December (median 18 a run, at most 61; 94% of
  the failed pages the logs name were Workday's), while only 52 reached the English filter
  and could be kept. Of the 153 jobs scored 45 or more in those days, 58 would have failed
  these two checks without their text. A row without its text now passes both, is kept whole
  and asked again in the next runs; with its text it goes through every check like any row,
  and when its attempts end it reaches the list to check by hand only if its title and place
  pass those checks, else it is dropped with an audit row (`text_retry.ended_on_title`). The
  Location filter still drops a place it knows is outside the EU. The later text fetch asks a
  Workday host, and any host once it has refused in the run, one page at a time. The added
  requests: about 23 kept rows a run more on average on the figures of 4 to 9 December (at
  most 61 in a run), each asked at most once a run until it has its text, three asks fail,
  or 14 days pass while its site refuses (a host is left alone for the run at its fourth
  refusal), within the text fetch's limits (300 kept rows, 300 pages and 900 seconds a run); the code
  live before these changes sent about 255 requests to Workday hosts in every Workday read
  (221 single ads, at least 34 page asks, each refused page twice).
- **A failed read of the kept rows loses nothing** ([main.py](src/main.py)). When
  `body_retry_jobs.json` could not be read, the run met none of the kept rows and wrote both
  retry files from what it saw, so every kept row and its count were gone without a word.
  Every step also read the retry files anew, and a step whose read failed went on as if the
  file were empty: a failed read at the end of a run lost that run's rows, and a count file
  that could not be read was written over with that run's entries only. Now a run reads each
  of the four retry files (`body_retry.json`, `body_retry_jobs.json`, `score_retry.json`,
  `score_retry_jobs.json`) once. The two count files are read before any site is asked, the
  two files of kept rows after the scrape, and the filter step reads whatever is still
  missing; a file that cannot be read in three tries, five seconds apart, stops the run
  there, before anything more is asked, spent, scored, sent or written, as it does when
  `seen_jobs.json` cannot be read. The next run reads them again and covers the window; the
  email names a missed run only when no run delivered for 18 hours
  (`JOBHUNTER_MISSED_RUN_HOURS`), so a single stopped two-hourly run shows in the task log
  only. No later step reads them again. When the kept rows could not be read at the start,
  the run keeps every count it does not meet, however long it has been kept, and every row
  it did not meet (the rows waiting for a place in the list to check by hand and those kept
  longer than 14 days as well), and the email says that the kept rows could not be read; the
  same for the jobs the model gave no score. When the counts cannot be saved at the end of a
  run, its rows without text stay unseen and kept, instead of being marked seen as before
  (with the kept rows on, and when the file of kept rows itself can be written), and a kept
  row whose count is missing (the count file was replaced or written apart from it) comes
  back and is tried again instead of being dropped; every kept row that comes back passes
  the age rule (on the score side as `JOBHUNTER_SCORE_RETRY_EXEMPT` allows), also when its
  source lists it again or another copy of the job is kept, and a row seen meanwhile stays out. `JOBHUNTER_RETRY_READ_ONCE=off` never
  stops a run for these files: each step reads them itself and goes on as if a file it
  cannot read were empty, as before, so that run's new rows without text and the old counts
  can be lost. Not covered: when a retry file cannot be written at the end of a run (after
  the storage's own retries), that run's new rows without text keep their ids at most and are
  lost unless a source lists them again, as on the live code; when two writes fail in one run,
  a job can be emailed a second time, and a stale row can stay in `score_retry_jobs.json`
  (harmless while its id is seen); a count file that can never be written keeps a kept row
  asked once a run without end; a file of kept rows that cannot be read at all still stops the
  run after the scrape (the filter step tries it again), and one that no longer parses is not
  repaired (every email then says that the kept rows could not be read).
- **Pacing details** ([scrapers.py](src/scrapers.py)). The text fetch treats every LinkedIn
  host name as one host (one page at a time at one pace, also for a link on
  `de.linkedin.com`), and leaves 0.3 seconds between two pages of a Workday host instead of
  asking them back to back. The Workday list stage leaves an employer alone for the run, in
  the base pass and in the full-time pass, when its Retry-After (a number of seconds or a
  date) asks for more than the 60 seconds the reader waits, instead of asking again after 60
  seconds; the log names these employers and the longest wait asked. A Retry-After given as a
  date never shortens the 30 seconds waited before (a date in the past is a clock apart). A
  403 on a single ad is a refusal as on the list. These follow `JOBHUNTER_REFUSALS_LEFT_ALONE`
  (`off` asks as before). An employer left alone this way gives no ads from either pass in
  that run, and the next run asks it again whatever wait it named. An employer refused without
  such a long wait is still asked by the full-time pass, as before; which waits Workday names will show in the log of the first
  runs, and if most employers turn out to be left alone, the switch brings back the old asking.
- **A Retry-After longer than the run waits leaves the host alone** ([scrapers.py](src/scrapers.py)).
  A host that asked for an hour was asked again after 240 seconds; now a Retry-After above
  240 seconds, or above the time the text fetch has left, leaves the host alone for the run,
  and its rows keep their counts.

**Where the parts meet.** On 4 December the list to check by hand got the note "Same role
emailed before for another site" that scored rows show. On 9 December: a job kept for a
missing score whose source lists it again without the ad's text, because its Workday
employer refused the single ad or the text fetch left its host alone, takes the text kept
for it and goes to the model; before, it went to the retry of ads without text and the kept
text was dropped. The local copy of the kept rows, `score_retry_jobs.json`, is ignored by
git like the other retry files. Tested together through the real nodes, with fakes: a
shifted answer in a group with Workday rows; a Workday ad read from its page against the
German check (the page's text puts the plus heading on the line of the demand); the kept
rows, the counts of ads without text and the slow-source cadence over three runs; the keys
of a run's statistics; a Workday job emailed under its old link, still blocked under the new
one; and no email warning for ads that wait for their text.

| Switch | What it does | Default |
|---|---|---|
| `JOBHUNTER_SCORER_MODEL` | the model that scores the ads and drafts the application kit: `claude-haiku-4-5-20251001`, `claude-haiku-5-5` or `claude-sonnet-5-5` (the two-hourly schedule passes Sonnet 5.5 until 13 December) | claude-haiku-4-5-20251001 |
| `JOBHUNTER_SCORER_THINKING` | `adaptive` or `disabled` (sent as `between_tools` to Sonnet 5.5); Haiku 5.5 and Sonnet 5.5 only | adaptive |
| `JOBHUNTER_SCORER_EFFORT` | `low`, `medium`, `high`, `xhigh` or `max`; Haiku 5.5 and Sonnet 5.5 only, held at `high` with thinking switched off (the two-hourly schedule passes `medium`) | low |
| `JOBHUNTER_SCORER_FALLBACK_MODEL` | the model a declined group is asked on once: `claude-haiku-4-5-20251001`, `claude-haiku-5-5` or `off` | claude-haiku-4-5-20251001 |
| `JOBHUNTER_SCORE_KEYS` | `off`: no keys, a verdict goes to the job at its index as before | on |
| `JOBHUNTER_GERMAN_SENTENCES` | `off`: no glued plus headings, no sentence wordings, and the softener window across sentences as before | on |
| `JOBHUNTER_SCORE_CAP_RAISE` | `old`: a refused German cap takes the answer's score without the cap whatever the reason quotes, and one above 100 counts as 100 | checked |
| `JOBHUNTER_SCORE_RETRY_ROWS` | `off`: a job without a score is kept as an id only and judged again only when its source lists it again | on |
| `JOBHUNTER_SCORE_RETRY_TEXT` | `off`: a kept job listed again without the ad's text goes on without it | on |
| `JOBHUNTER_OTHER_SITE` | `off`: a role emailed for one town blocks the same title in every other town again | on |
| `JOBHUNTER_WORKDAY_LINK_SITE` | `off`: the old Workday links (without the site; the older source with `/job/` twice) | on |
| `JOBHUNTER_REFUSALS_LEFT_ALONE` | `off`: single Workday ads asked after a refusal, a 451 ends only that search, and the later text fetch and every other page read ask a refused page again after 2 s and go on asking a host that refused (the next two switches then do nothing) | on |
| `JOBHUNTER_TEXT_FETCH_WAIT` | `off`: the later text fetch leaves a host alone for the run after its first refusal and asks LinkedIn two pages at a time, half a second apart, as in the first Workday fix | on |
| `JOBHUNTER_REFUSED_PAGE_LATER` | `off`: the other page reads (JobSpy's Indeed pages, Brave, DuckDuckGo, the web search, the LinkedIn guest search) ask a refused page again after 2 s | on |
| `JOBHUNTER_TEXT_WAIT_SECONDS` | the later text fetch's waiting budget: seconds spent waiting with nothing else to ask | 480 |
| `JOBHUNTER_TEXT_FETCH_SECONDS` | the most the whole later text fetch may take, LinkedIn's pace included; pages not asked by then wait for the next run | 900 |
| `JOBHUNTER_BODY_RETRY_ROWS` | `off`: an ad without text is kept as an id only, comes back only when a source lists it again, and is dropped when its attempts end | on |
| `JOBHUNTER_BODY_RETRY_KEEP_COUNT` | `off`: an ad without text keeps its count only when it failed in this run, and every failure counts | on |
| `JOBHUNTER_ROWS_WAIT_FOR_TEXT` | `off`: a row without its text is judged by the Tech-relevance and Focus-area filters on its title and place, and kept as an id only when they drop it | on |
| `JOBHUNTER_RETRY_READ_ONCE` | `off`: a retry file that cannot be read never stops a run; each step reads it itself and treats it as empty, so that run's new rows without text and the old counts can be lost | on |
| `JOBHUNTER_WEB_SEARCH_UNTIL` | last Berlin date with web search; `off` switches it off at once | 2026-12-13 |
| `JOBHUNTER_WEB_SEARCH_DAILY_USD` | daily cap in US dollars for web search; `0` sends nothing | 7.0 |
| `JOBHUNTER_WEB_SEARCH_MODEL` | `claude-sonnet-5-5` or `claude-opus-5-5`; any other value uses the default | claude-sonnet-5-5 |
| `JOBHUNTER_WEB_SEARCH_SEARCHERS` | searchers at once, held to 1 to 10 | 5 |
| `JOBHUNTER_WEB_SEARCH_EFFORT` | `low`, `medium`, `high`, `xhigh` or `max` | medium |
| `JOBHUNTER_WEB_SEARCH_MAX_USES` | searches per request, held to 1 to 20 | 8 |
| `JOBHUNTER_WEB_SEARCH_RUN_HOURS` | hours between two runs, for spreading the cap | 2 |
| `JOBHUNTER_BRAVE_OFF_UNTIL` | last Berlin date on which Brave sends no request; a past date turns it on again | 2026-12-13 |
| `JOBHUNTER_SLOW_SOURCE_HOURS` | Adzuna, Remotive, Jobicy and Workday read at most once in so many hours; `0` every run | 10 |

The repairs of 10 December to the German check and the quote rule, the long Retry-After and
the one page at a time follow the switches of what they repair (`JOBHUNTER_GERMAN_SENTENCES`,
`JOBHUNTER_GERMAN_PHRASES=old`, `JOBHUNTER_SCORE_CAP_RAISE=old`, `JOBHUNTER_TEXT_FETCH_WAIT`);
a failed read of the kept rows has no switch. The other fixes of 4 December have no switch
of their own: `JOBHUNTER_SAME_JOB=off`,
`JOBHUNTER_SCORE_CAP=field` or `off` and `JOBHUNTER_GERMAN_PHRASES=old` still turn their
whole rules off, and the LinkedIn lane of 4 December follows `JOBHUNTER_LINKEDIN_SHARE`.
`JOBHUNTER_SCORE_MAX_TOKENS` defaults to 4,096 on Haiku 4.5 and to 16,000 on the two newer
models.

**What it costs.** Estimates from the volumes of 25 November to 1 December (9 to 13 ads
judged per two-hourly run, 106 to 156 a day), at the prices above, unless they say measured:

| | Per two-hourly run | Per day of twelve runs |
|---|---|---|
| Web search (Claude Sonnet 5.5) | about $0.58 on average: the $7 of the day spread over its remaining runs | at most about $7; a simulated day spends $6.60 to $6.96 |
| Scoring on Claude Sonnet 5.5, effort medium (the two-hourly schedule until 13 December) | $0.11 to $0.36 | $1.33 to $4.36 |
| Scoring on Claude Haiku 4.5 (the default) | $0.035 to $0.08; measured: $2.49 for the 63 runs from 4 to 9 December, about $0.04 a run | $0.42 to $0.94; measured: $0.43 to $0.50 |
| Application kit, one request a run at most (a second if the model declines) | $0.013 to $0.07 on Sonnet 5.5, $0.003 to $0.012 on Haiku 4.5 | at most about $0.84 on Sonnet 5.5 |

Claude Haiku 5.5 at effort low would cost $0.005 to $0.014 a run. From 14 December the
usual schedules (two email runs a day, Haiku 4.5, no web search) cost about $0.09 to $0.51
a day.

A day of two-hourly runs until 13 December therefore costs about $8 and at most about
$12.20 ($7 web search, $4.36 scoring, $0.84 application kit). If these changes go live on
10 December, the four days to 13 December cost at most about $49; with the $2.86 spent from
1 to 9 December (measured: Haiku 4.5, no web search) that is at most about $52 of the
owner's budget of about $100 to 13 December. Each day they go live later saves up to $12.20.

What the changes cannot do:

- **The key check sees a verdict given to another job, not a wrong verdict.** A job judged
  on its own text can still be scored too low. If a model ever answered without keys, every
  job of the request would be asked again and then wait for the next run, named in the
  email; `JOBHUNTER_SCORE_KEYS=off` is the way back. That structured output keeps the key as
  the first field was not checked against the API; the check itself does not depend on the
  order.
- **German.** "Communicate effectively in English and German" names no level and is not
  read as a demand (one emailed job of the nine days). The limits named in the section of 2
  December stay, and "Wenn du auf Deutsch sicher kommunizierst, ist das ein Plus" and "Du
  verständigst dich gut auf Deutsch" are still read as demands by the level reader. The new
  wordings were checked on nine days of ads.
- **Fewer Workday texts from the reader.** The reader's own pace (six employers at once, 0.3
  seconds between list pages, 0.15 between single ads) brings refusals in every run. Under
  the refusals of 4 to 9 December nearly every employer refused its list in every run, so the
  reader would get about 2 ad texts a read instead of about 52. The other ads wait without
  their text: since 10 December they are kept whole whatever their title and place say (a
  place outside the EU still drops them), and the following runs ask their pages through the working
  link, one page at a time on each Workday host, also the runs that leave Workday out; an
  employer that refuses every time has its ads listed by hand after 14 days when their title
  and place pass. None of the 23 new Workday ads judged in those days reached 45. Slowing the
  reader, and skipping the full-time pass's list for an employer the base pass left alone
  (about half of the list refusals), are the owner's decisions.
- **A longer text fetch.** LinkedIn pages at the lane's pace and the waits make the later
  text fetch longer: on the task logs of 4 to 9 December, in the 26 runs where LinkedIn refused
  there, a bound of 12 seconds a page plus the waits gives about 9 minutes for LinkedIn's
  pages (median; at most the 900-second limit), where the whole step took about a minute.
  Pages not asked within the limit are kept for the next run. A run's `text_retry.text_fetch`
  says how long it took. Fifteen more minutes of the task (0.5 vCPU, 2 GB) cost under a cent
  a run; no request goes to the model API for this.
- **Rows without text and the place.** Since 10 December a row without its text waits for it
  before the Tech-relevance and Focus-area filters; only the Location filter judges it on its
  place alone, and drops a place it knows is outside the EU or a role locked to another
  country (kept as an id only, `text_retry.ids_only`). A row elsewhere in Europe is kept and
  asked until its text decides. When its attempts end, its title and place decide whether it is
  listed by hand, so a remote job outside North Rhine-Westphalia whose title and place do not
  say so and whose page never answers is dropped then (`text_retry.ended_on_title`).
- **A kept row can be a closed ad**: it fails its three asks and is then listed by hand. And
  a kept row and a copy of the same job under another title spelling are joined only by the
  loose key before the filters, so an email can show the copy with a score and the kept row
  in the list to check by hand.
- **Once, after the change,** every Workday row gets a new id, because its link changed: in
  the first Workday read the listed Workday ads count as new once. Those with text are
  judged again (cents); ads emailed before stay blocked by the emailed memory.
- **The older Workday source** still asks each search on up to three data centres after a
  refusal: its search for the right data centre treats every error as "try the next".
- **A kept text can be older than the ad**: a job listed again without text is judged on
  the text kept when it was first read (up to 8,000 characters).
- **Not addressed here**: repeats under another spelling of the employer or in the other
  language (16 to 24 of the 153 emailed rows of those days had been sent before), and Adzuna
  ads judged again in every run because each read gives them a new link (173 of 214 Adzuna
  verdicts).
- **The cost** is an estimate except the measured Haiku 4.5 figures; the only requests to the
  model API from these changes were the three calibration runs named below.

Measured in tests: [tests/test_fixes_1209_score_keys.py](tests/test_fixes_1209_score_keys.py)
(36, 34 failed on the scorer before), [tests/test_fixes_1209_german.py](tests/test_fixes_1209_german.py)
(87, 37), [tests/test_fixes_1209_workday.py](tests/test_fixes_1209_workday.py) (42, 29),
[tests/test_fixes_1209_combined.py](tests/test_fixes_1209_combined.py) (17, 2 failed on the
code without the change where the parts meet), [tests/test_fixes_1209_text_fetch.py](tests/test_fixes_1209_text_fetch.py)
(56, 46 failed on the code before the last part: the waits, the pace, no link asked more often
than by the old fetch for the same answers, also over sixty seeded mixes of answers, no quick
second ask, and kept rows over several runs through the real
nodes, to their text or to the list by hand, with the state files saved and read through S3),
and for 4 December
[tests/test_fixes_1204_haiku_55.py](tests/test_fixes_1204_haiku_55.py) (71; 48 of its first
65 failed on the code before) and [tests/test_fixes_1204_combined.py](tests/test_fixes_1204_combined.py)
(61: 18 where the four changes meet, 24 for Claude Sonnet 5.5 and 19 for the owner's
decision; with one more in the web-search file, 17 of those 20 failed on the code before
it). The tests that passed there guard what must not change. Existing tests changed on
purpose: the fakes of eight earlier test files repeat the job keys, as the model is asked
to, with no assertion changed; two tests expect the key in the prompt and in the schema; the
test of a score without the cap above 100 now expects it unused (the old expectation stays,
with `JOBHUNTER_SCORE_CAP_RAISE=old`); eight web-search tests built on a $9 day set it and
keep every number, and the cap's own tests expect $7; the Claude Haiku 5.5 tests choose
that model by the switch; a Workday test hands the full-time pass the link with the site;
a fake model name in one test; eleven tests of the text fetch, the quick second ask, the slow
lane of two and the ids-only retry run with the new switch that keeps that behaviour set to
`off`, every assertion kept; and the expected keys of a run's statistics gained
`text_retry`. For the repairs of 10 December: [tests/test_fixes_1210_german.py](tests/test_fixes_1210_german.py)
(66, 36 failed on the code before them) and [tests/test_fixes_1210_text_rows.py](tests/test_fixes_1210_text_rows.py)
(13, 11 failed), four new tests of the long Retry-After in the text-fetch file (all four
failed), [tests/test_fixes_1210_unread_rows.py](tests/test_fixes_1210_unread_rows.py) (31,
25 failed on the code before their change; the other six pin what must not change) and
[tests/test_fixes_1210_pacing.py](tests/test_fixes_1210_pacing.py) (17, 10 failed on the code
before their change; the others pin what must not change); changed on
purpose: the text-fetch test of a Retry-After of 1000 seconds now pins the cap with 240 (1000
leaves the host alone, a new test), the ids-only test of a row dropped for its title runs
with `JOBHUNTER_ROWS_WAIT_FOR_TEXT=off`, two 4 December test files use invented job
titles and employers, the two tests of a failed read at both ends and at the end of a run now
expect the run to stop (after one failed read at the start and three in the filter step)
and the rows of the run to be kept whole (they pinned the old reads), the test of a kept
score row whose count is missing expects it back (it pinned that it stayed away), the test
of a score count file no step can read no longer fails the rows file too (the run now stops
before reading it), the test of one page at a time after a refusal counts only the pages
started once the text fetch knows of the refusal and uses 20 rows (it failed at random when
the pool had started a page while the refused answer was on its way, and with 8 rows it
could pass on code that gave the full pool after a refusal), the test of a near Retry-After
date expects the 30 seconds of before (a date never shortens them) and the test of the log
line its words "so far in this run", four tests that need two pages of one host in flight at
once let the first two wait for each other (they relied on two threads overlapping within 20
milliseconds), and eight older test files
that replace `_body_retry_ids` give their stand-in the run's reads (its signature only). The full suite: 4,490 passed, 1 skipped, and 2 errors
that happen on Windows only (an environment variable longer than Windows allows); every
module in [src/](src/) imports in a fresh interpreter. On the saved state of 4 to 9
December, read again offline: of the 739 jobs the model judged since 4 December 13:30, 12
now count as demanding German and none the other way, among them 7 of the 153 emailed; each
states German above the profile's level in its own words. From the task logs of those days:
about 247 Workday requests a read would have been saved, about 214 single ads and at least
33 in the later text fetch. Three calibration runs of the golden set on 9 December, on this
branch as it stood that day: Claude Sonnet 5.5 at effort medium put 11 and 10 of 15 jobs in
their expected score band, Claude Haiku 4.5 11 of 15, and the pre-screen was right for 21 of
21 in each; the misses were mostly on-site jobs in Berlin or another city out of reach scored
high, which the place filters drop before the model in a run. Not measured: the web search
and a production run with these changes.

## Fixes after the first night of back-to-back runs (11 December 2026)

The follow-up of 4 to 10 December (#31) went live on 10 December at 22:46. Since 10 December
22:00 a run starts every five minutes while no other run holds the run lock (owner's
decision of 10 December; about 27 runs a day). A check of the 12 runs from 10 December 22:46
to 11 December 08:52 found that all 12 ended without an error (2,515 to 3,085 seconds each;
105 of 117 starts skipped by the lock, none stuck). The model judged 65 ads and the
pre-screen stopped 26 more, and every scoring counter stayed at 0. The runs sent 7 emails
with 16 jobs and 31 roles to check by hand, and spent $7.57 ($6.80 of it on web search). The
check also found the faults below. Every change has its own switch, on by default; `off`
gives the code of 10 December.

**What was wrong, and what changed**

- **Pages without a stated character set** ([scrapers.py](src/scrapers.py)). A page whose
  answer named no charset was decoded as Latin-1. 41 of the 91 judged ad texts had garbled
  umlauts (34 of 35 Workday-CXS texts, 5 of 5 Workday, 2 web-search), and a German demand
  such as "fließend" could not be found in them. The page reader now decodes the bytes once,
  trying in this order:
  1. a byte order mark, or the NUL at every second byte that UTF-16 text has without one;
  2. the charset of the Content-Type header (a Latin-1 name over bytes that are valid UTF-8
     with letters of more than one byte is read as UTF-8);
  3. a meta charset in the first 4,096 bytes, else the encoding of an XML declaration, with
     the same exception (a UTF-16 or UTF-32 name found in the page itself is passed over);
  4. strict UTF-8;
  5. with replacement characters for broken bytes: the named charset when it fits, else
     UTF-8 or windows-1252, whichever reads more of the page's letters.

  XING, E.ON and the Personio feeds read their pages the same way. Only bytes already
  received are decoded, so no request is added. `JOBHUNTER_PAGE_CHARSET`.
- **Web-search and Brave rows scored on a page that is not the ad**
  ([web_search.py](src/web_search.py), [ad_page.py](src/ad_page.py),
  [scrapers.py](src/scrapers.py), [main.py](src/main.py)). 7 of the 11 judged web-search
  rows had been scored on a list of jobs, a search page, a home page or a career-site
  header. 5 of the 16 emailed jobs rested on their title and place alone. One of them,
  emailed at 50, had been dropped on its real text five hours earlier for German at B2. A
  row's page now counts as its ad only when two things hold.
  - **The reported title is on the page**: in its headings, its JobPosting data or the start
    of its text. Words may come in any order; gender marks and codes are left out; KI is read
    as AI, and BI, QA, Entwicklung and Development, and compounds such as Datenanalyse and
    Softwareentwicklung, meet their other spellings. A title of role words only ("Werkstudent
    (m/w/d)") needs its role named, and a senior title (senior, lead, head, principal) meets
    only a senior one; seniority is read in the part of a heading that names the job.
  - **The text reads as one ad, not as a list or a menu.** A page whose heading or
    JobPosting names the job, and whose text has headings of two kinds of its own sections
    (its tasks or profile, and one more), is the ad, whatever block of similar jobs it
    carries, unless its title names a list ("Studentenjobs in ...", "25 offene Stellen") or
    the sections stand in the cards of other jobs. A sentence with "Praktikant:in" is no title line. Headings in the Sie form, "Das
    ist die Aufgabe", "Tasks", "What you'll bring", "Über die Rolle", "Voraussetzungen" and
    the like mark an ad section. "you'll" counts as "you will", and "Bewerbungsfrist" is an
    ad phrase.

  Otherwise the row keeps its snippet or summary and carries its reason (`_page_not_ad`)
  with one sentence saying why ("Its page is a list of jobs, not the ad, so it has no
  score."), and the run counts the reasons in `web_search.by_hand_why`. Such a row:
  - takes every filter on its snippet. A snippet too short to judge passes the English
    filter, and one that demands German above the candidate's level is dropped there,
    because such a row never reaches the scorer's German check;
  - keeps the text its page gave (`_page_text`, at most 5,000 characters) for the place
    checks only. The Location filter keeps it when its snippet or its snippet plus that text
    passes, and the remote, hybrid and region tags and the focus-area rule read both, so a
    real ad read as a list is not dropped for its place;
  - goes to the list to check by hand after every check;
  - never has its page asked again, in the run or a later one;
  - gives way to a copy of the same job that has its ad text, so the job is judged on that
    copy, unless only its own place passes the place checks: a role in Bonn known by its
    snippet no longer disappears behind the same title on-site in München.

  The page reader returns the same text as before; it only also reports the page's
  headings and postings. `JOBHUNTER_WEB_AD_CHECK`; `off` brings back the 500-character rule.
- **German in a list that arrived as one line** ([scorer.py](src/scorer.py)). In a
  working-student ad emailed at 55, the "von Vorteil" of the item before spared "Gute
  Deutschkenntnisse", and the same kind of miss was seen in three other ads. In such a line,
  a capitalised level word ("Gute", "Sehr", "Fließend" ...) behind a softener now opens the
  next item. It does not when the softener ends a plus heading glued into the line: one
  behind an adverb or a pronoun ("Außerdem von Vorteil", "Zudem wäre von Vorteil"), one with
  a no-must ("Kein Muss, aber von Vorteil"), or "nice to have" in any case. A softener behind
  a German demand no longer spares it when another language stands between them in a clause
  of its own ("... mit und Englischkenntnisse sind von Vorteil"); a list of languages still
  shares one softener. Two English wordings count as a demand at C1: business-level fluency,
  proficiency or skills in German, and professional German (and English) skills. German said
  of another noun ("business level knowledge of German markets") is none, and neither is an
  item that its own clause takes back ("Gute Deutschkenntnisse oder die Bereitschaft, Deutsch
  zu lernen"). On the saved texts
  this adds 24 demands in 4,720 saved texts of ads and takes none away. `JOBHUNTER_GERMAN_ITEMS`.
- **Repeats in the list to check by hand** ([main.py](src/main.py),
  [notifier.py](src/notifier.py)). Four faults:
  - one role was listed in three emails under three spellings;
  - the 16th row of a list that could show 15 was kept nowhere;
  - an internship was emailed twice, because "Unterföhring (bei München)" counted as
    another site than München;
  - the run log printed the recipient in full, and a failed send printed the sender and the
    recipient in full.

  Now:
  - every row that waits for the next email is kept whole in `body_retry_jobs.json` and comes
    first in the next list. At the file's cap of 300 rows these rows come after every row
    kept there before them, so they are the first cut, and a cut row stays unseen;
  - an email lists a role once: by its link, or by a key of the employer's whole name and
    the title where the towns overlap or one row names none (the same title of one employer
    in another town is listed again);
  - the roles an email listed are remembered for 60 days (UTC days) in
    `by_hand_listed.jsonl`, with the towns of each row. A later copy with ad text is still
    judged, and an older line without towns still counts, in any town;
  - a town after "bei", "near" and the like is a place of the ad for the emailed memory;
  - the email shows a row's own note;
  - the run log names the sender and the recipient by first letter and domain, also in the
    server's answers printed when a send fails.

  `JOBHUNTER_BY_HAND_MEMORY`, `JOBHUNTER_PLACE_NEAR`, `JOBHUNTER_LOG_RECIPIENT`.
- **LinkedIn asked during a wait it was owed** ([scrapers.py](src/scrapers.py)). In 10 of
  the 12 runs, the later text fetch asked for LinkedIn job pages while the wait the LinkedIn
  lane owed after a refusal was still running. The lane now hands over what it owes
  (`linkedin_lane.wait_owed`). The text fetch asks LinkedIn only once that wait is over and
  asks board pages meanwhile; the wait counts from when the text fetch first needs LinkedIn,
  also when that is a board row's apply link. If the wait would end after the text fetch's
  time limit, nothing is sent and the rows are kept for the next run. After the lane stops on
  a refusal, it asks for no more job pages itself. `JOBHUNTER_LINKEDIN_HANDOVER`.
- **A LinkedIn card without its text dropped on its title** ([main.py](src/main.py)). A
  card that reached the filters without its ad text and whose title names no form ("IT
  Support (m/w/d)") counted as full-time, and the Full-time title filter dropped it before
  the text fetch asked its page, even when its ad says Werkstudent. The handover above sends
  more such cards to the filters. Such a card now waits for its text: the text fetch asks its
  page after the owed wait and after the other pages, its form is read again from the text,
  and the filter judges it then. When its attempts end it is judged on its title, and a title
  that says full-time is judged at once, as is one the lane's own title screen would not ask
  for ("Head of Finance"). At most 20 such pages are asked in a run, the oldest first, after
  every other page, and none while LinkedIn refuses them. At most 100 such cards are kept, and
  they are the first cut at the file's cap of 300, so they push no other row out.
  `JOBHUNTER_FORM_WAITS_FOR_TEXT`.
- **Two request paths outside the robots guard** ([liveness.py](src/liveness.py),
  [application_kit.py](src/application_kit.py)). Two kinds of request now go through the
  guard with the scrapers' user agent: the check that an emailed ad is still open, and the
  application kit's questions. A host that refused in the run is left alone, and its job
  counts as open. The check asks one address per host at a time. Documented public APIs stay
  exempt, as before. `JOBHUNTER_GUARD_ALL_REQUESTS`.
- **Filters that dropped wanted roles** ([main.py](src/main.py)). Four internships were
  dropped because "the first master's degree may not have been completed" was read as a
  finished master's. In an internship or student job, a finished-word now counts only in the
  degree's own clause and only without a negation before it. Three working-student roles
  were dropped because their place read "Germany (site not stated in result)". Such a remark
  is now cut before the bare-country test, so the place counts as not known. For the emailed
  memory such a remark, and "on-site" or "flexible: partly on-site", is no town either: a
  role emailed for "Bonn, Germany (on-site)" no longer blocks the same role at "Köln, Germany
  (on-site)". `JOBHUNTER_MASTERS_NOT_YET`, `JOBHUNTER_PLACE_REMARK`.
- **The older Workday source and service.bund.de** ([scrapers.py](src/scrapers.py)). The
  older Workday source asked three data centres for each of six keywords whatever the
  answer, with no wait and no log line: up to 18 requests in seconds to an employer that
  refused. It now asks the data centres only until one answers, then only that one. A 500,
  502 or 504 before any data centre has answered moves on to the next data centre for that
  keyword (never more than the 18 requests of before). A refusal (429, 403, 503, 451) leaves the employer alone for the run and is passed
  on to the later text fetch.
  The answers are counted, logged per employer and kept in the run statistics
  (`workday_legacy`); a report of another shape is counted as far as it can be read and
  never stops the statistics line. service.bund.de answered 404 to all five searches in
  every run, so the first 404 now ends it for the run. `JOBHUNTER_WORKDAY_LEGACY_REFUSALS`,
  `JOBHUNTER_BUND_STOP_ON_404`.

**More jobs from the same LinkedIn requests**

Neither change adds a request.

- **The two lists are read only when due** ([scrapers.py](src/scrapers.py)). With runs back
  to back, the two North Rhine-Westphalia lists used 91 pages for 3 new cards in those 12
  runs, while the keyword searches used 93 pages for 306. A list read less than 100 minutes
  ago is now skipped in that read, and the next read covers the hours since the last one.
  Its requests go to the keyword searches instead. `JOBHUNTER_LINKEDIN_LIST_GAP_MIN` (`0` or
  `off` reads the lists in every read).
- **No job page for a card whose form its title rules out** ([scrapers.py](src/scrapers.py),
  [main.py](src/main.py)). Refused job pages took 45% of the lane's time. A card whose title
  fails the employment-form filter (a thesis, an Ausbildung, dual study, a PhD, freelance
  work) now gets no page request, and the filter drops it as before. A title the full-time
  title filter would drop still gets its page, because its ad can make it a working-student
  or part-time job. On the LinkedIn rows of 10 and 11 December this spares 23 job pages.
  `JOBHUNTER_LINKEDIN_TEXT_GATE`.

| Switch | What it does | Default |
|---|---|---|
| `JOBHUNTER_PAGE_CHARSET` | `off`: the page reader takes the text as `requests` decodes it, and XING, E.ON and Personio read as before | on |
| `JOBHUNTER_WEB_AD_CHECK` | `off`: a web-search page of 500 characters or more is taken as the ad and a shorter one makes a row known by title only, and a Brave row keeps the longer of page text and snippet | on |
| `JOBHUNTER_GERMAN_ITEMS` | `off`: the German check of 10 December (also off with `JOBHUNTER_GERMAN_SENTENCES=off`) | on |
| `JOBHUNTER_BY_HAND_MEMORY` | `off`: the old order and log lines; rows that wait are not saved whole, and no memory of listed roles is kept or written | on |
| `JOBHUNTER_PLACE_NEAR` | `off`: a town after "bei" or "near" is not a place of the ad for the emailed memory | on |
| `JOBHUNTER_LOG_RECIPIENT` | `full`: the run log prints whole addresses, in the line of a sent email and in the answers to a failed send, as before | masked |
| `JOBHUNTER_MASTERS_NOT_YET` | `off`: a finished-word near "master" drops an internship, whatever the clause says | on |
| `JOBHUNTER_PLACE_REMARK` | `off`: a place with a bracketed remark is compared as it is written, and "on-site" and the like count as places for the emailed memory | on |
| `JOBHUNTER_GUARD_ALL_REQUESTS` | `off` or `0`: the liveness check and the application kit ask with `requests.get` as before (six addresses at a time, no refusal record) | on |
| `JOBHUNTER_LINKEDIN_HANDOVER` | `off`: the text fetch takes over only the lane's pace, not the wait it owes | on |
| `JOBHUNTER_FORM_WAITS_FOR_TEXT` | `off`: a LinkedIn card without its text is judged by the Full-time title filter on its title, before the text fetch | on |
| `JOBHUNTER_WORKDAY_LEGACY_REFUSALS` | `off`: the older Workday source asks every data centre for every keyword, as before | on |
| `JOBHUNTER_BUND_STOP_ON_404` | `off`: service.bund.de is asked for all five searches whatever it answers | on |
| `JOBHUNTER_LINKEDIN_LIST_GAP_MIN` | minutes after a list's last read before it is due again; `0` or `off` asks the lists in every read | 100 (300 since 28 December) |
| `JOBHUNTER_LINKEDIN_TEXT_GATE` | `off`: a job page for every unseen card the title screen lets through | on |

**The schedule.** The back-to-back runs (`job-hunter-back-to-back`) ended on 16 December
00:00. Since then the usual schedules run again: two email runs and three LinkedIn reads a
day, Claude Haiku 4.5, no web search, Brave on.

What the changes cannot do:

- **More roles to check by hand.**
  - On the first run of 10 December the list would have had at most 22 roles instead of 16.
    That was counted before such rows met the English, experience, senior-title and master's
    filters on their snippet.
  - A real ad goes by hand too when its text does not read as an ad. Of 2,951 saved real
    ads, 64 do so (2.2%), most of them texts saved as one long line.
  - So does a real ad whose headings and first 1,500 characters lack two thirds of the
    title's words.
  - A page that describes a role in sections of its own and lists openings for it is read
    as the ad when a heading names the job, and is then scored on its general text.
  - A list page that names a remote or hybrid word, or towns in North Rhine-Westphalia, can
    keep a row on the list though the job is outside the focus area. Tech relevance reads
    the snippet alone.
- **Texts stored before the change** stay garbled until their page is read again. A header
  that names a wrong single-byte charset is still believed when the bytes are not UTF-8.
- **German.**
  - A softener of the next item still spares a demand ("Sehr gute Deutschkenntnisse
    Erfahrung mit SQL von Vorteil").
  - A lower-case "nice to have" after a noun is read as a heading, so it spares the German
    demand after it.
  - A demand without a phrase hit is still read as a plus by the level reader when another
    language's plus follows in the same clause.
  - Plus headings other than "Von Vorteil" and "Nice to have" on a line of their own
    ("Wünschenswert, aber kein Muss") are not read as softeners, with the switch on or off.
  - In lower case (the English filter's call) the item rule does not apply.
- **The key of a role listed by hand.**
  - It drops a bracket part that is a code, hours, a length or pay. "(Level 1)" and "(Level
    2)" are two roles.
  - It reads the title as a set of words, so two tracks whose titles hold the same words are
    one role.
  - It names the employer whole, without brackets and without a legal form, group,
    secretariat or country at the end. An employer written in two other ways ("Airbus" and
    "Airbus Defence and Space") gives two keys, so such a role can be listed twice.
  - A row that names no town counts for every town of its role; "on-site" and "site not
    stated" are no towns.
- **The master's rule is a heuristic.** "Do not apply if you have not completed a master's
  degree" in an internship ad is read as still studying; the scorer's own checks still
  apply.
- **A closed ad can be emailed** when its host was left alone in the check. Each host is now
  checked one address at a time, so a host that times out costs up to 8 seconds per address.
  After one refusal from the Greenhouse API, the rest of that email's jobs get no screening
  kit.
- **LinkedIn.**
  - After the lane stops on a refusal, the cards still without text wait for the text fetch
    or the next run (14 days, then by hand).
  - A card without its text whose title names no form is asked after the other pages; when
    its attempts end it is judged on its title, not listed by hand.
  - A list that is due and then refused waits one more read.
  - LinkedIn pages read by other sources, such as the web search's page reads, are not held
    back by the owed wait.
- **The older Workday source** asks wd3 first, and a refusal there leaves the employer alone
  for the run, so an employer that lives on wd5 or wd1 is not read in such a run (the three
  listed live on wd3). When every data centre answers a server error, all three are asked
  for every keyword, 18 requests, as before.
- **Not addressed here** (the owner's decisions):
  - leaving a Workday employer that refused alone in the full-time pass too;
  - a slower Workday reader;
  - a longer gap between the runs;
  - German full-time junior roles without a demand above B1;
  - Adzuna teasers judged on 500 characters;
  - the scoring model after 15 December;
  - student searches for the older Workday source.

**Measured in tests.** Fourteen new files hold 827 tests. In brackets: the number of tests,
then how many failed on the code before.
- [tests/test_fixes_1211_charset.py](tests/test_fixes_1211_charset.py) (80, 74 failed)
- [tests/test_fixes_1211_german.py](tests/test_fixes_1211_german.py) (223, 90 failed)
- [tests/test_fixes_1211_by_hand_rows.py](tests/test_fixes_1211_by_hand_rows.py) (94, 82 failed)
- [tests/test_fixes_1211_mail_log.py](tests/test_fixes_1211_mail_log.py) (30, 28 failed)
- [tests/test_fixes_1211_filters.py](tests/test_fixes_1211_filters.py) (39, 25 failed)
- [tests/test_fixes_1211_copies_and_sites.py](tests/test_fixes_1211_copies_and_sites.py) (18, all failed)
- [tests/test_fixes_1211_linkedin_handover.py](tests/test_fixes_1211_linkedin_handover.py) (26, 21 failed)
- [tests/test_fixes_1211_waiting_cards.py](tests/test_fixes_1211_waiting_cards.py) (41, 30 failed)

Six files cannot run on the code before at all, because it lacks the module or the names
they use:
- [tests/test_fixes_1211_web_page_check.py](tests/test_fixes_1211_web_page_check.py) (141)
- [tests/test_fixes_1211_rows_not_ad.py](tests/test_fixes_1211_rows_not_ad.py) (23)
- [tests/test_fixes_1211_guarded_requests.py](tests/test_fixes_1211_guarded_requests.py) (31)
- [tests/test_fixes_1211_linkedin_lane.py](tests/test_fixes_1211_linkedin_lane.py) (35)
- [tests/test_fixes_1211_sources.py](tests/test_fixes_1211_sources.py) (33)
- [tests/test_fixes_1211_run_record.py](tests/test_fixes_1211_run_record.py) (13)

Employers in these tests are invented, and their pages follow the shapes of saved pages. A
few single demand sentences and job titles are close to those of real ads.

Existing tests changed on purpose:
- the page-reader fakes of [tests/test_brave.py](tests/test_brave.py) and
  [tests/test_fixes_1204_web_search.py](tests/test_fixes_1204_web_search.py) take the new
  `facts` argument (the second one reports its text as an applicant system's own answer, so
  the page check takes it for the ad);
- the web-search test of a page that cannot be read now expects the row to carry its reason
  (`_page_not_ad`) instead of `_by_hand`, because main lists it by hand after the checks on
  its summary;
- the expected keys of a run's statistics gained `workday_legacy`.

The full suite: 5,317 passed, 1 skipped, and 2 errors that happen on Windows only (an
environment variable longer than Windows allows). Every module in [src/](src/) imports in a
fresh interpreter.

Read again offline on saved state:
- the 7 web-search pages of 10 and 11 December that were not the ad all fail the page check
  (4 lists of jobs, 3 menus or home pages), and the 4 real ads pass;
- of 2,951 saved real ads of 500 characters or more, 2,887 pass: 5 read as a list of jobs
  and 59 as a menu.

Not measured: a production run with these changes.

## Whose LinkedIn page is asked first (25 December 2026)

From 18 to 25 December all 37 runs worked, but the ads kept without their text grew from 97 to
230, 198 of them from LinkedIn. LinkedIn answers few job pages a day, and the later text fetch,
which comes after the LinkedIn lane, got none of its 165 LinkedIn pages on 25 December. The pages
LinkedIn does answer went to ads in the order found, senior roles included.

- An ad without its text whose title the Senior-title filter drops whatever the ad says is dropped
  before the text fetch asks its page (50 of the 230 waiting ads; none of the 127 jobs emailed in
  those eight days has such a title). When its attempts ended, such an ad could still reach the
  list to check by hand; now it does not.
- The text fetch and the LinkedIn lane ask the wanted titles first: student and internship titles
  that name tech work, then junior ones, then other tech work.
- The lane begins each read with up to six pages of wanted ads that wait from earlier reads and
  runs, the newest first, at its own pace and inside its own time: they take the place of other
  requests. An ad that gets its text in a LinkedIn-only read reaches the next email run. A page
  answered without a text is offered to the lane twice at most (`linkedin_text_misses.json`).
  LinkedIn's first refusal ends this step for the read: it is waited out, and the searches go on.

`JOBHUNTER_TEXT_ORDER=off` restores the order found; `JOBHUNTER_LINKEDIN_WAITING_TEXTS` sets the
number of pages the lane begins with (6; 0 or off: none). Limits: LinkedIn still decides how many
pages it answers, so the pile of less wanted ads can go on growing up to its cap of 300 rows; the
searches get up to six requests a read less, and a refusal in that step costs them its wait
and a slower pace; "wanted" is read from the title alone.

## Two open job APIs, LinkedIn's pages shared out, repeats found by their text (28 December 2026)

A check of the runs from 16 to 27 December, before the busy weeks of January. All of them worked,
but the emails held ads of employers that do not seem to exist, jobs already sent under another
name, and little from LinkedIn's keyword searches.

**New sources** ([open_index.py](src/open_index.py))

- **FreeHire** (freehire.me): an open index of the job pages of employers on 187 recruiting systems
  and of some 270 job boards, with the full ad text. On 27 December it held 594,000 open jobs in Germany, 77,000 of
  them internships and student jobs, also of employers this pipeline cannot read itself or is often
  refused by. Its API is free for one's own job search and its robots.txt allows it. Seven searches
  are read back to their last read by a delivered run: about ten requests a run. An ad recorded
  since then counts as new also when it prints an earlier date, up to two weeks.
- **WorkingStudentJobs** (workingstudentjobs.de): student jobs and internships, asked only for those
  for which English is enough. Its terms allow programs the API alone, and that gives no ad text, so
  a row holds a summary of the API's fields and says so.
- An internship in Germany passes most filters whatever the work is. A row that only these two hold
  must name tech work in its title, be marked as a tech job there, or name a data tool in its text.
- School placements and apprenticeships whose title adds "Praktikum möglich" are no internships. In
  the index's week to 27 December these two rules leave 360 of 896 ads for the scorer.
- **The job agency** is asked for student jobs and internships in all of Germany (its own class,
  nine searches), not only around Bonn. The three nearest **Workday** employers are asked before the
  43 others: after them they were refused at the first request on five mornings.

**LinkedIn's pages take turns.** From 16 to 18 December the two lists for North Rhine-Westphalia took
all 390 answered search pages, and none of the 112 keyword searches was asked. Since 19 November
6,927 pages of the lists brought 1,308 new ads and 4,330 pages of the keyword searches 9,330; counting
how many of each kind fitted, a keyword page brought about three times as many fitting ads. Now one page
goes to the lists, then two to the keyword searches; a list is due after 300 minutes instead of 100,
so the email runs leave the lists to the three LinkedIn-only reads; a keyword search takes 60 results
in one read instead of 200; and the hours a student search has waited count three times. A card whose
title names neither tech work nor a student form waits for the later text fetch. No request is added.

**What an ad's text says** ([ad_texts.py](src/ad_texts.py)), checked after every other filter:

- *Repeats.* The memory of emailed jobs knows a job by employer and title, and the same ad comes back
  under the name of the group, the industry or the board that copied it. Its text is now compared
  with the emailed ones of the last 45 days. An employer also uses one text for several jobs, so a
  word that only one of the two titles has must stand in the other ad's text, and the same ad for
  another town stays another job. Replayed over the 815 jobs emailed since 20 November, 52 repeats
  would have been left out and 15 more merged into one row within their email.
- *Employers that do not seem to exist.* A series of ads shares one pattern of text under changing
  names: remote from anywhere in Germany, a team so many "hours behind", German benefits. All 32 judged
  since 20 November have it, and none of the 4,580 others. The email names what was left out, with links.

**Small things.** A run that finds nothing sends one line that says what was read and how close the
best ad came, so a quiet day does not look like a failed run. A web-search row without its ad text is
listed by hand only when it names a job, in Germany or remote (14 of 34 entries were news, lists or
jobs abroad).

| Setting | Meaning | Default |
|---|---|---|
| `JOBHUNTER_OPEN_INDEX`, `JOBHUNTER_STUDENT_BOARD`, `JOBHUNTER_BA_STUDENT` | `off` leaves out FreeHire, WorkingStudentJobs, the job agency's nationwide pass | on |
| `JOBHUNTER_LINKEDIN_TURNS` | `off` puts the lists first again | on |
| `JOBHUNTER_LINKEDIN_DEPTH`, `JOBHUNTER_LINKEDIN_LIST_GAP_MIN` | results of a keyword search in one read; minutes until a list is due | 60, 300 |
| `JOBHUNTER_TEXT_REPEATS`, `JOBHUNTER_INVENTED` | `off` switches the check off | on |
| `JOBHUNTER_QUIET_EMAIL`, `JOBHUNTER_HAND_CHECK` | `off`: no email on an empty run; every web-search row is listed | on |

Limits: the index finds an ad three hours to four days after its employer posted it, depending on the
system; ads it takes from Adzuna are previews without a town; the student board's rows rest on a
summary; what a keyword search on LinkedIn lists past its 60th result is not asked for again; and a
rule about texts can be wrong about an ad, which is why the email names what it left out.

Tests: [test_fixes_1228_sources.py](tests/test_fixes_1228_sources.py),
[test_fixes_1228_linkedin_turns.py](tests/test_fixes_1228_linkedin_turns.py),
[test_fixes_1228_texts.py](tests/test_fixes_1228_texts.py).

## Workday asked for Germany, caps on student jobs, more boards (28 December 2026, second part)

A second look the same night at open jobs that had never reached an email.

**Workday was searched worldwide** ([scrapers.py](src/scrapers.py), `_wd_germany_facet`). The reader asks
each employer for its jobs in Germany, under the one name that filter usually has. 13 of the 43
employers name it otherwise (`locationHierarchy1`, `Country`, `Location_Country`) and 12 more list only
single places. Those 25 were searched worldwide, and a search reads its first 100 hits: of the 60 ads read
from NVIDIA and Deutsche Bank on 28 December, 4 were in Germany, where the two had 307 open jobs. Of the
7,040 Workday rows that reached the filters in December, 656 named a place in Germany and 4,204 one abroad.
Every answer names the employer's own filters. So when the usual name is refused or ignored, the whole list is asked once and
Germany is looked up in it, as a country or as all its places there. The same two employers then gave 25
ads, all in Germany, with 27 list requests instead of 38. An empty answer to a filter that works is no
longer repeated worldwide. Some lists hold bare towns ("Penzberg", "Buechen - TUC"): 713 German towns that
the place filters do not name stand in [de_towns.py](src/de_towns.py), read for these lists alone.

The page of an ad that earlier runs have judged is not asked again (up to 30 per employer and run until
now). Its row comes back without a text and is dropped by its id; a new copy of the job from another source
never goes with it ([main.py](src/main.py), `_better_copy`).

**Caps meant for experienced hires were held against student jobs** ([scorer.py](src/scorer.py),
`_student_cap_refused`). Since 20 November the model held 20 internships and student jobs to its cap for
an unknown domain although its own score without it was 45 or more: a quantitative internship in
power trading (Python, machine learning, in English) went from 65 to 20 for "interest in and
knowledge of energy or financial markets". Others met the cap for years of experience, for years of
programming in a degree, or a degree cap for their field of study. For a title that names an internship or
a student job

- the domain cap is not applied when the title also names data, AI, agent or software work,
- the experience cap is not applied,
- the degree cap holds only when the ad speaks of a doctorate or asks for a finished Master's degree.

A title that names a doctorate keeps every cap, and so does a job that only has interns in it
("Internship Program Manager", "Senior Data Scientist - mentoring interns").

The score is then the model's own without the cap, and the reason says so. Replayed over the 4,612 jobs
scored since 20 November, 14 more would have been emailed, none lost. A software internship is no longer
dropped before the model for a word like "embedded" that stands only in its text.

**More boards** ([config.py](src/config.py)). The open index shows which employers publish fitting ads and on
which system. 54 of their boards are now read directly as well, so they do not depend on the index
(QuantCo, Scalefree, amber, Statkraft, Miltenyi Biotec, Bitmovin and others), and six more Workday employers
(GEA, Cognex, ZEISS, TRUMPF's student board, Miele, EMBL). Five boards had moved and are read at their new
address (Trade Republic, GetYourGuide, Qonto, MaibornWolff, tonies). Choco is gone from the systems
read here, and PwC's two worldwide lists hold no job in Germany. **ESO** in Garching joins the watchlist:
paid internships in English that stand on no job board. So does **RWTH Aachen's** own job list, where chairs look
for student assistants, some of them in English, that no student board shows (`_wl_rwth_rows`).

What stands on a board read for the first time passes the age rule 60 ads a run, 600 wait, and for the rest
the printed date decides. That limit went to every title that names tech work, in the order of the boards.
With the first 52 of them on one day (2,639 ads) 35 of the 93 fitting ads would have been dropped as old, 30 of them student or
junior jobs. Now tech ads that are new on a known board go first, then the new boards' student and junior jobs, and
ads abroad and senior titles last ([main.py](src/main.py), `_board_queue`): 44 fitting ads of the new boards in the
first run instead of 22, 76 after three, and no student or junior job lost.

| Setting | Meaning | Default |
|---|---|---|
| `JOBHUNTER_WORKDAY_OWN_FACET` | `off`: the usual name of the filter or none | on |
| `JOBHUNTER_WORKDAY_KNOWN_ADS` | `ask`: the pages of known ads are asked in every run again | skip |
| `JOBHUNTER_STUDENT_CAPS` | `off`: every cap holds for student jobs too | on |
| `JOBHUNTER_NEW_BOARD_ORDER` | `old`: on new boards every tech title comes first, as before | on |

Limits: for an employer that lists only single places, a German town that neither place list knows is not
asked for, and one whose list names no known place in Germany is still searched worldwide; the score without
a cap is the model's own estimate; and a board read for the first time brings only ads the usual age rules
let through.

Tests: [test_fixes_1228_workday.py](tests/test_fixes_1228_workday.py),
[test_fixes_1228_boards.py](tests/test_fixes_1228_boards.py).

## The big boards read as complete lists (28 December 2026, third part)

Every run read its sources without an error, and still nobody could say how much of the market it saw.
So each big board was read whole once and held against what the pipeline had met in December.
In one week LinkedIn, Indeed, the Bundesagentur für Arbeit and Adzuna held 767 different student,
internship and beginner ads in Germany with tech work in the title. The pipeline had met 440 of them (57%): 66%
of the student jobs and internships, 37% of the beginner jobs. By board: 89% of LinkedIn's, 64% of Indeed's, 43% of
Adzuna's and 39% of the Bundesagentur's. An ad counts as met when any source had brought a job of the same employer with
nearly the same title. Nothing had failed. The boards were asked
word pairs ("Werkstudent Data Science"), and an ad that matches none of the pairs is never listed.

**Now they are asked for every ad that carries the form in its words, and the filters decide.**

| Board | Before | Now |
|---|---|---|
| Indeed ([indeed_lists.py](src/indeed_lists.py)) | 84 keyword searches | 53 lists, one per word ("werkstudent", "praktikum", "junior", the names of data work). Indeed ends every search near 600 results, so a longer list is asked for each state too |
| LinkedIn ([scrapers.py](src/scrapers.py), `_LI_WIDE`) | two lists for North Rhine-Westphalia, 112 keyword searches, 10 ads an answer | seven lists for Germany first, 60 ads in the first answer; 30 keyword searches with the time left, one request each |
| Bundesagentur ([ba_lists.py](src/ba_lists.py)) | 41 keyword searches for student jobs and internships | its own class for them read whole, and 17 words |
| Adzuna (`_ADZUNA_LISTS`) | 20 searches, the newest 50 of each | eight lists back to the last read, at most 30 requests a run |

*Indeed.* Over one week the 84 searches found 678 ads and the lists 4,028. Indeed marks 594 of that week's ads
as internships or student jobs itself; 580 stood in the first version of the lists, and of the 14 others the
three that were student jobs stand in the lists by state. In the state of that morning 31 of the new ads reached the scorer
instead of 2.

*LinkedIn* answers about 50 requests in a read, and half of them went to the pages of single ads. Its result page
gives 60 ads in one answer and says how many there are in all. LinkedIn searches by meaning: "Werkstudent" and
"Working Student" bring the same number of results. Joined with words of tech work, the first 60 results of two searches held
29 of the 32 student and internship ads that eleven searches of the same day found together. A read now begins with the
first page of seven lists, goes on in each until two pages bring nothing new of its kind, for half of the
read at most, and only then asks for texts. One read with 44 answers looked at 790 results and found 100 postings
no run had seen; of the 46 student, internship and beginner jobs among them 19 had come through no other source. What the
lists add here is mostly time: an ad no longer waits for days until its keyword search has a turn (23 of the 112 had one
in twelve days). The pace, the waits and the time of a read are the same.

*Texts.* A LinkedIn ad mostly stands somewhere else as well. Before its page is asked, its text is looked for in
this run's rows from Indeed and in the open index ([text_lookup.py](src/text_lookup.py)). A text of another job would
be a score for another job, so employer and title must agree, a short title ("Werkstudent IT") needs the same town, an ad
for another town counts only when two of them have one text, and copies whose texts differ give none. Tried on 3,723 ads of
Indeed: 3,711 got their own text, 12 none, none another's. In that read 23 of 55 texts came this way, before the rule was that strict.

*Bundesagentur.* Of the 155 ads of one week with tech work in the title that the rule on places lets through 60 had
been met. The text of an ad is one request more: a run asks for 300, and the rest of
the first reading follows in the next runs.

*What passes.* The lists hold care, sales and restaurant jobs as well. An ad goes on when its title names tech work or its
text names a tool of it (Python, Java, a dashboard, Power Platform): in the first week of Indeed and the Bundesagentur 109 ads
reached the scorer, without this check 313.

**The same fault in smaller readers.** Arbeitnow, XING, Stellenwerk and Absolventa kept only ads with a word from
short lists of their own, which knew "data" and "software" but not "IT", "SAP" or "Digitalisierung": XING's left out 144 of 393
fitting ads in two days. They now also take every title that the pipeline's own test ranks as a student, internship or beginner
job in tech (`_wanted_title`). GermanTechJobs' feed held 1,983 ads and the first 300 were read, and of its 33 student and
beginner ads of two weeks no run had seen 12; now all of the last two weeks are read. EY, Vodafone, Deloitte and others list links, and the first 60 were opened in every run: of the next 300 ads
154 had never been seen. A page read once is no longer opened again (`_pages_to_read`), so each run goes on where the
last one stopped, and the page itself says where the job is (EY's list holds the whole world).

**An open list of entry jobs** (source "EntryJobsDACH"): the student, internship and junior jobs that 240 employers have on
their own systems, one file a day, free to use. Its main use is a check from outside
([coverage_check.py](src/coverage_check.py)): in the first email run of a Monday the email says how many of that list's tech jobs the
pipeline had found by itself, and names the ones it had not. By hand on 28 December: 57 of 66 with the
sources of that morning, and the open index held six of the nine others.

The email also says how much of each board was read ("LinkedIn: 790 of 4,701 matching ads read, the most likely ones
first"), and warns when a list could not be read to its end. One email now holds up to 150 jobs instead of 55, because a
job past the limit never came back. If LinkedIn's result page cannot be read twice, the read goes on with the address
that gives 10 ads an answer, and the email says so.

| Setting | Meaning | Default |
|---|---|---|
| `JOBHUNTER_LINKEDIN_WIDE`, `JOBHUNTER_INDEED_LISTS`, `JOBHUNTER_BA_LISTS`, `JOBHUNTER_ADZUNA_LISTS` | `off`: that board as before | on |
| `JOBHUNTER_TEXT_LOOKUP` | `off`: every LinkedIn text from its own page | on |
| `JOBHUNTER_TITLE_TEST`, `JOBHUNTER_PAGE_MEMORY` | `off`: each reader's own words alone; the first pages of a list in every run | on |
| `JOBHUNTER_ENTRY_LIST` | `off` leaves the open list out | on |
| `JOBHUNTER_COVERAGE_CHECK` | `off`: no weekly check; `now`: in every run | on |

Limits: LinkedIn decides how many requests it answers, and what ranks low in a list is not read; the figures compare titles, so
an ad counts as "met" when the same employer had nearly the same title; the lists hold what the four boards
show, not what stands on StepStone or on an employer's page alone; and the first reading of each list asks for a week, so the first
email after this change can be longer than usual.

Looked at and left out: karriere.nrw (1,364 ads, no fitting one), the ad lists of BITE (425, none) and HRworks (10 ads),
greenjobs (one fitting ad among 91).

Tests: [test_fixes_1228_coverage.py](tests/test_fixes_1228_coverage.py).

## Evidence retrieval (RAG)

An optional layer that checks every job against what the candidate can actually show. For
each job that reaches scoring it extracts the requirements from the ad, retrieves the
matching chunks of the candidate's private evidence, and labels each requirement
`met`, `partial` or `gap`. The scorer prompt receives those matches, is told to credit only
that evidence and to cite the evidence ids in its reason, and the HTML digest shows a
compact "Requirements vs evidence" table per job (status and source ids).

- **Corpus** ([evidence.py](src/evidence.py)): the private candidate facts (one chunk each, ids such
  as `fact:german_level`), the private track profiles, and optional CV or project text files.
  Free text is split into small chunks with stable ids like `cv:03`.
- **Requirements**: deterministic, no LLM call. Lines in a requirements or qualifications
  section (it ends at "Responsibilities", "We offer" and similar headers), else bullet lines,
  else skills from a vocabulary. Language levels such as "German C1" are always extracted,
  and checked by level: a candidate with B1 is a gap for C1, however similar the words.
- **Retrieval**: pure-Python BM25 by default, so the Fargate image does not grow. Optional
  embeddings (`JOBHUNTER_EVIDENCE_BACKEND=embeddings`, needs `sentence-transformers`, imported
  lazily, falls back to BM25 when absent). Status uses the best chunk's confidence: BM25
  coverage (share of the requirement's idf weight found in the chunk) of at least 0.60 is
  `met`, at least 0.34 is `partial`, below is `gap`.

**Enable it.** The code default is off, so a local or offline run is unchanged unless
`JOBHUNTER_EVIDENCE=1` is set. The production task definition
([aws/task-definition.json](aws/task-definition.json)) sets it, so every scheduled run uses it. Optionally point `JOBHUNTER_EVIDENCE_FILES` at private UTF-8 text files (CV,
project notes; separated by `;` on Windows, `:` elsewhere, 256 KB each) available inside the
container. When on, main.py adds an `evidence` node between `filter` and `score` in the graph.
A failure in this node is logged by exception type only and scoring continues without it.

**Privacy.** The corpus comes from the private profile loaded at runtime and never from the
repository. The module prints counts only, never corpus text; matches live on the in-memory job
dicts and are not written to `seen_jobs.json`, the postings archive, run stats or Notion. The
digest shows requirement text from the ad and evidence ids, not the evidence text. Requirement
text comes from the ad and is HTML-escaped before it reaches the digest.

**Measured retrieval** (`python src/eval_retrieval.py`, BM25, run 2026-11-11, thresholds frozen).
Two sets of fictional labelled requirement and corpus pairs:
[golden/evidence_eval_tuning.jsonl](golden/evidence_eval_tuning.jsonl) (33 pairs, three
candidates) is what the stop list, stemmer, aliases and thresholds were adjusted on, so its
numbers are in-sample. [golden/evidence_eval_heldout.jsonl](golden/evidence_eval_heldout.jsonl)
(23 pairs, two candidates written afterwards, 11 German-language requirement lines) was run once after
the code was fixed and nothing was tuned to it.

| metric | held-out (23 pairs: 16 with evidence, 7 true gaps) | tuning, in-sample (33 pairs: 24 with evidence, 9 gaps) |
|---|---|---|
| recall@1 | 0.812 | 1.000 |
| recall@3 | 0.812 | 1.000 |
| MRR | 0.812 | 1.000 |
| gap precision | 0.583 (7 of 12 predicted gaps) | 0.889 (8 of 9) |
| gap recall | 1.000 (7 of 7) | 0.889 (8 of 9) |

The held-out figures are the honest ones. Its misses are lexical: German compounds and
hyphenated words ("SQL-Kenntnisse", "Statistik-Vorlesungen", "Git-Versionierung") do not match
the plain words in the requirement, and "Workflow orchestration" does not match an Airflow
line. Each is retrieved too low or called a gap although the evidence exists, which is why
precision is low while true gaps are all found. The next step would be compound splitting or
the embedding backend. Embedding numbers are not measured: `sentence-transformers` was not
installed. Corpora of 7 to 10 chunks make ranking easy, so expect real profiles to be harder.

## Measured figures

Figures that can be traced to something in this repository. Anything not listed here has
not been re-measured.

| Figure | Value | Measured | Source |
|---|---|---|---|
| Offline tests | 4,492 collected, run in CI on every push | 2026-12-10 | `pytest --collect-only -q`, Python 3.11, `constraints.txt` |
| Configured company boards | 372 boards + 47 Workday tenants | 2026-12-28 | [config.py](src/config.py) |
| Postings scraped per run | 8,589 to 9,019 before dedup, 7,415 to 7,776 after | 2026-07-19 and 07-20 (4 runs) | [run_stats.jsonl](data/run_stats.jsonl) |
| Posting IDs in seen-state | 26,501 | 2026-07-20 snapshot | [seen_jobs.json](data/seen_jobs.json) |
| Postings sent to Claude | 252 (20 reached the digest) | 2026-09-04 | commit `7d68eba` message |
| LLM bill for that run | about 20 cents, about 7 of them the removed Sonnet re-score | 2026-09-04 | commit `7d68eba` message |
| Expected bill after the cuts | about 7 cents (an estimate, not re-measured here) | 2026-09-04 | commit `7d68eba` message |
| Full-run duration | 40.3 min (range 36 to 72); one slow healthy run 2 h 03 min | July and October 2026 | [aws/README.md](aws/README.md), commit `bc22fe3` message |

The current per-run LLM cost and run time are in each run's `llm_cost_usd` and `phases`
fields in `run_stats.jsonl` in the S3 state bucket, which this repo does not contain.

## License

MIT, see [LICENSE.md](LICENSE.md).

## Private scoring profiles

Candidate facts, including the `candidate_facts` values used inside scoring prompts, are loaded from private S3 or an explicitly selected private local file; they are not embedded in the source. See [private profile setup and rollback](aws/private-profiles.md) and the [fictional example schema](examples/scoring_profiles.example.json). Tests use the fictional example. Normal scoring requires real private profiles and stops startup if they are missing. CV files and rendered AWS configuration stay local and ignored. Existing Git history and old images retain historical public data; this cleanup changes current source only. The private object must be updated before the code that requires it is deployed; the order is in the setup guide.
