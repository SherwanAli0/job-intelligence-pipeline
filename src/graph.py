"""
graph.py - the pipeline as an explicit LangGraph state machine.

The run used to be one long function: scrape, dedup, filter, score, rank,
notify, persist. That works, but the stages and their dependencies were
implicit in the order of statements, which makes it hard to see where a run can
exit early, where state is mutated, and where a stage could be retried or
parallelised later.

Here each stage is a node over a shared typed state, and the edges are
declared. Two things this buys immediately:

  * The early exit ("nothing new today") is a conditional edge rather than a
    sys.exit() buried mid-function, so the persist step still runs and the run
    ends cleanly instead of terminating the process.
  * Per-stage timing and errors are recorded uniformly by the node wrapper
    rather than sprinkled through the body.

The nodes deliberately delegate to the existing, tested functions in main.py.
This is an orchestration layer, not a rewrite: the scoring, filtering and
notification logic keeps its test coverage and its behaviour.
"""

from __future__ import annotations

import time
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph


class RunState(TypedDict, total=False):
    """State threaded through the graph. Nodes return partial updates."""
    dry_run: bool
    seen: dict[str, str]
    all_jobs: list[dict]
    new_jobs: list[dict]
    scored: list[dict]
    evidence_jobs: int
    top: list[dict]
    near: list[dict]
    src_counts: dict[str, int]
    health_warnings: list[str]
    run_notes: list[str]
    drop_by_filter_track: Any
    body_unresolved: list[str]
    by_hand: list[dict]          # rows known by title only, listed in the digest without a score
    quiet_note: bool             # nothing to score or list: one line by email (main._quiet_line)
    held_over: list[str]         # ids that wait for a later run (limit of old-dated ads per run)
    text_retry: dict             # rows still without their ad text: kept for the next runs or listed by hand
    body_rows_unread: bool       # the kept rows without text could not be read: their counts are kept
    score_rows_unread: bool      # the kept rows of jobs without a score could not be read: the same
    retry_reads: dict            # what the run read of the retry files, name -> text (main._retry_path)
    retry_rows_back: dict        # ids of the kept rows that came back, score and body: past the age rule
    web_search: dict             # this run's web-search figures (web_search.REPORT)
    sources_skipped: dict        # sources left out on purpose this run, with why (source_cadence.py)
    source_marks: dict           # when slow sources and web-search groups were read; saved on delivery
    dq_counts: Any
    track_mix: dict[str, int]
    closed_dropped: int
    scraped: int
    deduped: int
    email_ok: bool
    phases: dict[str, float]
    stopped_early: bool


def _timed(name: str, fn):
    """Wrap a node so every stage records its duration in state['phases'].

    Stage timing is what decided this pipeline's architecture (a measured
    40-minute scrape against Lambda's 15-minute ceiling), so it is collected
    by the framework rather than left to each stage to remember.
    """
    def node(state: RunState) -> dict:
        t0 = time.time()
        update = fn(state) or {}
        phases = dict(state.get("phases") or {})
        phases[name] = round(time.time() - t0, 1)
        update["phases"] = phases
        return update
    return node


def build_graph(nodes: dict):
    """
    Compile the pipeline graph.

    `nodes` maps stage name -> callable(state) -> partial state update. main.py
    supplies them, which keeps this module free of scraping/scoring imports and
    makes the graph testable with trivial fakes.
    """
    g = StateGraph(RunState)

    # "evidence" is optional: main.py supplies it only when the evidence layer
    # is switched on, so the default topology is unchanged.
    with_evidence = "evidence" in nodes
    names = ["scrape", "filter", "score", "rank", "notify", "persist"]
    if with_evidence:
        names.insert(2, "evidence")
    for name in names:
        g.add_node(name, _timed(name, nodes[name]))

    g.set_entry_point("scrape")
    g.add_edge("scrape", "filter")

    # Nothing new today: skip scoring, ranking and notification, but still
    # persist so last-seen dates are refreshed and the run is recorded. As a
    # plain function this was a sys.exit() in the middle of the body, which
    # skipped the stats write entirely.
    first_scoring_stage = "evidence" if with_evidence else "score"

    def _has_new_jobs(state: RunState) -> str:
        if state.get("new_jobs"):
            return first_scoring_stage
        # Nothing to score, but roles to check by hand: the digest still goes out.
        # The same for the short email about a run that found nothing (2026-12-28).
        return "notify" if state.get("by_hand") or state.get("quiet_note") else "persist"

    g.add_conditional_edges("filter", _has_new_jobs,
                            {first_scoring_stage: first_scoring_stage, "notify": "notify",
                             "persist": "persist"})
    if with_evidence:
        g.add_edge("evidence", "score")
    g.add_edge("score", "rank")
    g.add_edge("rank", "notify")
    g.add_edge("notify", "persist")
    g.add_edge("persist", END)

    return g.compile()


def describe() -> str:
    """Human-readable topology, printed at run start so the logs show the
    shape of the pipeline that actually executed."""
    return ("scrape → filter → [new jobs?] → score → rank → notify → persist"
            "\n                     └\u2500\u2500 none \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500→ persist")
