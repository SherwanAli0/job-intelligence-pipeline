"""One failed read of a file of kept rows loses no row (10 December 2026, after the check of the repairs).

1. body_retry_jobs.json: when its read at the start of a run fails and its read at the end succeeds, every
   kept row the run did not meet stays as it was. That includes the rows waiting for a place in the list to
   check by hand and the rows first kept more than 14 days ago, which keep no count the run could carry, and
   every count of body_retry.json the run did not meet is carried, however old.
2. score_retry_jobs.json: the same for the jobs the model gave no score. The jobs the run did not meet keep
   their counts and rows, and the email says the file could not be read. When the file cannot be read at the
   end of the run either, or the counts cannot be read, the file is left as it is.

No test asks the model or a job site: storage is held in memory and the model is a fake.
"""
import json
import os
from datetime import date, timedelta

import pytest

import main
import storage
import notifier
from test_fixes_1204_review import EN, GONE, OTHERS, _job, _leaves_out
from test_fixes_1204_review import world as world_1204  # noqa: F401
from test_fixes_1209_text_fetch import _board, _row, _seed, world  # noqa: F401


@pytest.fixture(autouse=True)
def _own_audit(monkeypatch):
    """Each test gets its own run audit (as in test_fixes_1204_review)."""
    monkeypatch.setattr(main, "_RUN_AUDIT", [])


def _fail_first_reads(monkeypatch, name, times=1):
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


@pytest.fixture
def files(monkeypatch):
    """Every state file in memory, by its name."""
    store = {}
    monkeypatch.setattr(main.storage, "read_text", lambda name: store.get(os.path.basename(str(name))))
    monkeypatch.setattr(main.storage, "write_text",
                        lambda name, text: store.__setitem__(os.path.basename(str(name)), text))
    for name in ("JOBHUNTER_BODY_RETRY_ROWS", "JOBHUNTER_BODY_RETRY_KEEP_COUNT", "JOBHUNTER_SCORE_RETRY_ROWS"):
        monkeypatch.delenv(name, raising=False)
    return store


ROW = {"title": "Working Student Data", "url": "https://jobs.example.org/j/1", "company": "Acme",
       "location": "Köln", "source": "Personio"}
ROW2 = dict(ROW, url="https://jobs.example.org/j/2")


def _kept(files, rows, counts, origin=None):
    files["body_retry_jobs.json"] = json.dumps(rows)
    files["body_retry.json"] = json.dumps(counts)
    if origin is not None:
        files["body_retry_from.json"] = json.dumps(origin)


def _a_run_that_could_not_read_them(monkeypatch, all_jobs=(), waiting=(), seen=None):
    """The start of a run fails to read body_retry_jobs.json; its end (node_persist) reads it."""
    _fail_first_reads(monkeypatch, "body_retry_jobs.json")
    report = {}
    assert main._body_retry_rows(seen or {}, list(all_jobs), report) == [] and report.get("unread")
    state = {"all_jobs": list(all_jobs), "seen": dict(seen or {}), "body_rows_unread": True, "by_hand": [],
             "held_over": [], "sources_skipped": {}, "body_unresolved": list(waiting),
             "text_retry": {"waiting": list(waiting), "by_hand": []}}
    keep = main._body_retry_update(list(waiting), state)
    main._body_retry_rows_update(state, keep)
    return keep


class TestAFailedReadOfTheRowsWithoutText:
    def test_an_ordinary_row_keeps_its_row_and_its_count(self, files, monkeypatch):
        _kept(files, {"a": ROW}, {"a": 1})
        assert _a_run_that_could_not_read_them(monkeypatch) == {"a"}
        assert json.loads(files["body_retry_jobs.json"]) == {"a": ROW}
        assert json.loads(files["body_retry.json"]) == {"a": 1}

    def test_a_row_waiting_for_the_list_to_check_by_hand_stays(self, files, monkeypatch):
        hand = dict(ROW, _text_by_hand=True, _text_note="Its ad text could not be fetched, so it has no score.")
        _kept(files, {"h": hand}, {})
        _a_run_that_could_not_read_them(monkeypatch)
        assert json.loads(files["body_retry_jobs.json"]) == {"h": hand}

    def test_a_row_kept_longer_than_14_days_stays_with_its_count(self, files, monkeypatch):
        since = (date.today() - timedelta(days=main._BODY_RETRY_KEEP_DAYS + 6)).isoformat()
        _kept(files, {"o": ROW}, {"o": 1}, {"o": {"source": "Personio", "host": "jobs.example.org", "since": since}})
        assert _a_run_that_could_not_read_them(monkeypatch) == {"o"}
        assert json.loads(files["body_retry_jobs.json"]) == {"o": ROW}
        assert json.loads(files["body_retry.json"]) == {"o": 1}

    def test_a_row_this_run_met_is_left_to_this_run_and_its_new_rows_are_added(self, files, monkeypatch):
        _kept(files, {"a": ROW, "m": ROW2, "s": ROW2}, {"a": 1, "m": 1, "s": 1})
        met = dict(ROW2, id="m", description=EN)                              # listed again, with its text
        new = dict(ROW, id="n", url="https://jobs.example.org/j/3", _body_unresolved=True)
        keep = _a_run_that_could_not_read_them(monkeypatch, all_jobs=[met, new], waiting=["n"],
                                               seen={"s": "2026-12-09"})
        assert keep == {"a", "n", "s"}                                        # "s" not met: its count is carried
        rows = json.loads(files["body_retry_jobs.json"])
        assert set(rows) == {"a", "n"}                                        # "m" this run's, "s" seen
        assert rows["a"] == ROW and rows["n"]["url"] == new["url"]

    def test_without_the_mark_a_row_not_met_drops_as_before(self, files, monkeypatch):
        _kept(files, {"a": ROW}, {"a": 1})
        state = {"all_jobs": [], "seen": {}, "by_hand": [], "held_over": [], "sources_skipped": {},
                 "body_unresolved": [], "text_retry": {}}
        keep = main._body_retry_update([], state)
        main._body_retry_rows_update(state, keep)
        assert keep == set() and json.loads(files["body_retry_jobs.json"]) == {}   # read and not met: it drops

    def test_through_the_graph_rows_waiting_for_the_list_by_hand_reach_the_next_email(self, world, monkeypatch):
        rows = [_row(f"b{i:02d}", _board(i), "Personio") for i in range(notifier._BY_HAND_MAX + 2)]
        _seed(world, rows, 2)
        world.sites.scripts = {_board(i): [404] for i in range(len(rows))}
        world([])                                                             # 15 listed, 2 wait for the next
        waiting = world.file("body_retry_jobs.json")
        assert len(waiting) == 2 and all(r["_text_by_hand"] for r in waiting.values())
        _fail_first_reads(monkeypatch, "body_retry_jobs.json")
        world([])                                                             # cannot see them
        assert world.file("body_retry_jobs.json") == waiting                  # they stay
        assert not set(waiting) & set(world.seen())
        assert any("could not be read in this run" in w for w in world.stats()[-1]["warnings"])
        mail = world([])                                                      # the next run lists them
        assert sorted(mail["by_hand"]) == sorted(waiting) and set(waiting) <= set(world.seen())
        assert world.file("body_retry_jobs.json") == {}


# -- 2. the rows of jobs the model gave no score -------------------------------------------------------
def _retry_row(i, title="Working Student MLOps"):
    return main._retry_row(_job(title, "Epsilon GmbH", id=i))


class TestAFailedReadOfTheRowsWithoutAScore:
    def test_jobs_not_met_keep_their_counts_and_rows(self, files):
        files["score_retry.json"] = json.dumps({"w1": 1, "w2": 2})
        files["score_retry_jobs.json"] = json.dumps({"w1": _retry_row("w1"), "w2": _retry_row("w2")})
        state = {"score_rows_unread": True, "all_jobs": [{"id": "w2"}]}       # w2 was listed again and judged
        keep = main._score_retry_update([_job("Working Student Data", id="n1")], state)
        assert keep == {"w1", "n1"}
        assert json.loads(files["score_retry.json"]) == {"n1": 1, "w1": 1}
        rows = json.loads(files["score_retry_jobs.json"])
        assert set(rows) == {"w1", "n1"} and rows["w1"] == _retry_row("w1")

    def test_a_copy_met_under_another_id_is_left_to_this_run(self, files):
        files["score_retry.json"] = json.dumps({"li": 1})
        files["score_retry_jobs.json"] = json.dumps({"li": _retry_row("li")})
        state = {"score_rows_unread": True, "all_jobs": [{"id": "in", "_merged_ids": ["li"]}]}
        assert main._score_retry_update([], state) == set()

    def test_a_read_failing_at_the_end_too_leaves_the_rows_file_as_it_is(self, files, monkeypatch):
        files["score_retry.json"] = json.dumps({"w1": 1})
        kept = files["score_retry_jobs.json"] = json.dumps({"w1": _retry_row("w1")})
        _fail_first_reads(monkeypatch, "score_retry_jobs.json")
        keep = main._score_retry_update([_job("Working Student Data", id="n1")], {"score_rows_unread": True})
        assert keep == {"w1", "n1"}
        assert json.loads(files["score_retry.json"]) == {"n1": 1, "w1": 1}
        assert files["score_retry_jobs.json"] == kept                         # n1 keeps its count as an id

    def test_counts_that_cannot_be_read_leave_the_rows_file_as_it_is(self, files):
        files["score_retry.json"] = "{not json"
        kept = files["score_retry_jobs.json"] = json.dumps({"w1": _retry_row("w1")})
        main._score_retry_update([_job("Working Student Data", id="n1")], {"score_rows_unread": True})
        assert files["score_retry_jobs.json"] == kept

    def test_without_the_mark_only_this_runs_jobs_are_kept_as_before(self, files):
        files["score_retry.json"] = json.dumps({"w1": 1})
        files["score_retry_jobs.json"] = json.dumps({"w1": _retry_row("w1")})
        assert main._score_retry_update([_job("Working Student Data", id="n1")], {"all_jobs": []}) == {"n1"}
        assert json.loads(files["score_retry.json"]) == {"n1": 1}

    def test_the_read_says_so(self, files, monkeypatch):
        files["score_retry_jobs.json"] = json.dumps({"w1": _retry_row("w1")})
        _fail_first_reads(monkeypatch, "score_retry_jobs.json")
        report = {}
        assert main._score_retry_rows({}, [], report) == [] and report == {"unread": True}

    def test_through_the_graph_one_failed_read_loses_no_job(self, world_1204, monkeypatch):
        world = world_1204
        world([GONE, OTHERS[0]], _leaves_out(GONE["title"]))                  # no score: kept with its row
        assert json.loads(world.store["score_retry.json"]) == {"gone-1": 1}
        kept = world.store["score_retry_jobs.json"]
        _fail_first_reads(monkeypatch, "score_retry_jobs.json")
        second = world([OTHERS[1]], lambda t: 70)                             # its row cannot come back
        assert second["jobs"] == ["o2"]
        assert any("the model gave them no score could not be read" in w for w in second["warnings"])
        assert json.loads(world.store["score_retry.json"]) == {"gone-1": 1}   # its count stays
        assert world.store["score_retry_jobs.json"] == kept                   # and so does its row
        assert "gone-1" not in world.seen()
        third = world([OTHERS[2]], lambda t: 70)                              # the next run judges it
        assert sorted(third["jobs"]) == ["gone-1", "o3"] and "gone-1" in world.seen()
