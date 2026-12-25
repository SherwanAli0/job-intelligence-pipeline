"""One failed read of a file of kept rows loses no row (10 December 2026, follow-up).

1. body_retry_jobs.json: when its read at the start of a run fails and a later read succeeds, every
   kept row the run did not meet stays as it was. That includes the rows waiting for a place in the list to
   check by hand and the rows first kept more than 14 days ago, which keep no count the run could carry, and
   every count of body_retry.json the run did not meet is carried, however old.
2. score_retry_jobs.json: the same for the jobs the model gave no score. The jobs the run did not meet keep
   their counts and rows, and the email says the file could not be read.
3. A run reads each retry file once: node_scrape keeps what it could read, node_filter reads the rest, and
   a file that cannot be read there stops the run before anything is sent or written. No step reads a retry
   file again later, so a read failing at the end of a run, or a count file failing in the middle of one,
   changes nothing.

No test asks the model or a job site: storage is held in memory and the model is a fake.
"""
import json
import os
from datetime import date, timedelta

import pytest

import main
import storage
import notifier
from test_fixes_1204_review import EN, GONE, OTHERS, _ago, _job, _leaves_out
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
        _fail_first_reads(monkeypatch, "body_retry_jobs.json", 2)            # before and after the scrape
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


# -- 3. each retry file read once a run ------------------------------------------------------------------
def _fail_after_first(monkeypatch, name):
    """Every read of `name` after the first raises, as an S3 error would. Returns the read count."""
    real = main.storage.read_text
    calls = {"n": 0}

    def read(path):
        if str(path).endswith(name):
            calls["n"] += 1
            if calls["n"] > 1:
                raise storage.StorageUnavailable(f"could not read {name}")
        return real(path)
    monkeypatch.setattr(main.storage, "read_text", read)
    return calls


class TestEachRetryFileReadOnceARun:
    def test_rows_held_for_the_next_email_survive_a_failing_read_at_the_end(self, world, monkeypatch):
        rows = [_row(f"b{i:02d}", _board(i), "Personio") for i in range(notifier._BY_HAND_MAX + 2)]
        _seed(world, rows, 2)
        world.sites.scripts = {_board(i): [404] for i in range(len(rows))}
        calls = _fail_after_first(monkeypatch, "body_retry_jobs.json")
        first = world([])                                                     # 15 listed, 2 wait for the next
        assert calls["n"] == 1
        waiting = world.file("body_retry_jobs.json")
        assert len(waiting) == 2 and all(r["_text_by_hand"] for r in waiting.values())
        assert len(first["by_hand"]) == len(rows)
        calls["n"] = -100                                                     # reads work again
        mail = world([])
        assert sorted(mail["by_hand"]) == sorted(waiting)

    def test_a_count_file_no_step_can_read_stops_the_run_before_anything_is_written(self, world, monkeypatch):
        kept = [_row(f"k{i}", _board(i), "Personio") for i in range(3)]
        _seed(world, kept, 1)
        before = dict(world.store)
        _fail_first_reads(monkeypatch, "body_retry_jobs.json")                # the start cannot see the rows
        _fail_first_reads(monkeypatch, "body_retry.json", 5)                  # nor any step the counts
        world.sites.scripts = {_board(9): [404]}
        with pytest.raises(storage.StorageUnavailable):
            world([_row("n1", _board(9), "Personio")])
        assert world.store == before                                          # nothing written

    def test_the_score_counts_are_read_once_and_a_later_failing_read_changes_nothing(self, world_1204, monkeypatch):
        world = world_1204
        world([GONE, OTHERS[0]], _leaves_out(GONE["title"]))                  # no score: kept with its row
        left = _fail_first_reads(monkeypatch, "score_retry_jobs.json")        # the start cannot see the rows
        calls = _fail_after_first(monkeypatch, "score_retry.json")            # one read, then every read fails
        world([OTHERS[1]], _leaves_out(OTHERS[1]["title"]))                   # o2 gets no score either
        assert calls["n"] == 1 and left["n"] == 0
        assert json.loads(world.store["score_retry.json"]) == {"gone-1": 1, "o2": 1}
        assert set(json.loads(world.store["score_retry_jobs.json"])) == {"gone-1", "o2"}
        assert not {"gone-1", "o2"} & set(world.seen())
        calls["n"] = -100                                                     # reads work again
        third = world([OTHERS[2]], lambda t: 70)                              # both judged in the next run
        assert sorted(third["jobs"]) == ["gone-1", "o2", "o3"]

    def test_a_score_count_file_no_step_can_read_stops_the_run(self, world_1204, monkeypatch):
        world = world_1204
        world([GONE, OTHERS[0]], _leaves_out(GONE["title"]))
        before = dict(world.store)
        left = _fail_first_reads(monkeypatch, "score_retry.json", 5)       # every try at the start fails
        with pytest.raises(storage.StorageUnavailable):
            world([OTHERS[1]], _leaves_out(OTHERS[1]["title"]))
        assert world.store == before                                          # no email state, no retry file
        left["n"] = 0                                                         # reads work again
        second = world([OTHERS[1]], lambda t: 70)
        assert sorted(second["jobs"]) == ["gone-1", "o2"]

    def test_the_reads_are_completed_once_and_only_where_needed(self, files, monkeypatch):
        files["body_retry.json"] = json.dumps({"a": 1})
        asked = []
        real = main.storage.read_text

        def read(name):
            asked.append(os.path.basename(str(name)))
            return real(name)
        monkeypatch.setattr(main.storage, "read_text", read)
        reads = main._retry_reads_for_run({"retry_reads": {"score_retry.json": None}})
        assert sorted(asked) == ["body_retry.json", "body_retry_jobs.json", "score_retry_jobs.json"]
        assert reads["body_retry.json"] == json.dumps({"a": 1}) and reads["score_retry.json"] is None
        asked.clear()
        monkeypatch.setenv("JOBHUNTER_BODY_RETRY_ROWS", "off")
        monkeypatch.setenv("JOBHUNTER_SCORE_RETRY_ROWS", "off")
        assert set(main._retry_reads_for_run({})) == {"body_retry.json", "score_retry.json"}
        assert sorted(asked) == ["body_retry.json", "score_retry.json"]

    def test_a_failing_read_in_node_filter_raises_with_the_file_named(self, files, monkeypatch):
        monkeypatch.setattr(main, "_RETRY_READ_PAUSE", 0.0)                 # the tries, without real pauses

        def read(name):
            raise OSError("network down")
        monkeypatch.setattr(main.storage, "read_text", read)
        with pytest.raises(storage.StorageUnavailable, match="body_retry.json"):
            main._retry_reads_for_run({})


# -- 4. the count files before any site is asked, a failed save, a kept row without a count, the switch -
def _fail_first_writes(monkeypatch, name, times=1):
    """Writing `name` raises, as an S3 error would, the first `times` times."""
    real = main.storage.write_text
    left = {"n": times}

    def write(path, text):
        if str(path).endswith(name) and left["n"] > 0:
            left["n"] -= 1
            raise storage.StorageUnavailable(f"could not write {name}")
        return real(path, text)
    monkeypatch.setattr(main.storage, "write_text", write)
    return left


class TestTheCountFilesBeforeAnySiteIsAsked:
    def test_a_count_file_that_fails_three_tries_stops_the_run_before_any_site_is_asked(self, world, monkeypatch):
        world([_row("b0", _board(0), "Personio")])
        before = dict(world.store)
        asked = len(world.sites.asked)
        left = _fail_first_reads(monkeypatch, "score_retry.json", main._RETRY_READ_TRIES)
        with pytest.raises(storage.StorageUnavailable):
            world([_row("b1", _board(1), "Personio")])
        assert left["n"] == 0 and len(world.sites.asked) == asked           # no page asked
        assert world.store == before

    def test_a_count_file_that_answers_at_the_last_try_lets_the_run_go_on(self, world, monkeypatch):
        world.sites.scripts = {_board(0): [404] * 9}
        left = _fail_first_reads(monkeypatch, "body_retry.json", main._RETRY_READ_TRIES - 1)
        world([_row("b0", _board(0), "Personio")])
        assert left["n"] == 0 and world.file("body_retry.json") == {"b0": 1}

    def test_with_the_switch_off_a_count_file_that_cannot_be_read_stops_nothing(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_RETRY_READ_ONCE", "off")
        world.sites.scripts = {_board(0): [404] * 9}
        _fail_first_reads(monkeypatch, "body_retry.json", 20)
        world([_row("b0", _board(0), "Personio")])                         # as before: the run goes on


class TestAFailedSaveOfTheCounts:
    def test_the_rows_of_the_run_stay_unseen_and_kept_and_come_back(self, world, monkeypatch):
        world.sites.scripts = {_board(0): [404, 404], _board(1): [404]}
        world([_row("b0", _board(0), "Personio")])
        assert world.file("body_retry.json") == {"b0": 1}
        left = _fail_first_writes(monkeypatch, "body_retry.json")
        world([_row("b1", _board(1), "Personio")])
        assert left["n"] == 0
        assert world.file("body_retry.json") == {"b0": 1}                   # the counts as they were
        assert sorted(world.file("body_retry_jobs.json")) == ["b0", "b1"]   # both rows kept whole
        assert not {"b0", "b1"} & set(world.seen())                         # not marked seen
        mail = world([])                                                    # both answer now
        assert sorted(mail["jobs"]) == ["b0", "b1"]

    def test_with_the_kept_rows_off_it_marks_them_seen_as_before(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_BODY_RETRY_ROWS", "off")
        world.sites.scripts = {_board(0): [404]}
        _fail_first_writes(monkeypatch, "body_retry.json")
        world([_row("b0", _board(0), "Personio")])
        assert "b0" in world.seen()


class TestAKeptRowWithoutACount:
    def test_it_comes_back_and_is_asked_again(self, files, capsys):
        files["body_retry_jobs.json"] = json.dumps({"b0": ROW})
        files["body_retry.json"] = json.dumps({"other": 1})
        rows = main._body_retry_rows({}, [], {}, {})
        assert [r["id"] for r in rows] == ["b0"]
        assert "1 kept rows had no count" in capsys.readouterr().out

    def test_one_seen_meanwhile_does_not(self, files):
        files["body_retry_jobs.json"] = json.dumps({"b0": ROW})
        files["body_retry.json"] = json.dumps({})
        assert main._body_retry_rows({"b0": "2026-12-10"}, [], {}, {}) == []


class TestKeptRowsPassTheAgeRule:
    def test_a_kept_score_row_without_a_count_is_judged_also_when_the_ad_is_old(self, world_1204, monkeypatch):
        world = world_1204
        world([GONE, OTHERS[0]], _leaves_out(GONE["title"]))                  # no score: kept with its row
        rows = json.loads(world.store["score_retry_jobs.json"])
        rows["gone-1"]["posted_at"] = _ago(hours=80)                          # the ad is old by now
        world.store["score_retry_jobs.json"] = json.dumps(rows)
        world.store["score_retry.json"] = json.dumps({})                      # and its count went missing
        second = world([OTHERS[1]], lambda t: 70)
        assert sorted(second["jobs"]) == ["gone-1", "o2"]

    def test_the_ids_of_the_kept_rows_that_come_back_travel_to_the_filter(self, files):
        files["score_retry_jobs.json"] = json.dumps({"w1": _retry_row("w1")})
        files["score_retry.json"] = json.dumps({})
        report = {}
        main._score_retry_rows({}, [], report, {})
        assert report["back"] == ["w1"]

    def _old_and_uncounted(self, world):
        world([GONE, OTHERS[0]], _leaves_out(GONE["title"]))                  # no score: kept with its row
        rows = json.loads(world.store["score_retry_jobs.json"])
        rows["gone-1"]["posted_at"] = _ago(hours=80)
        world.store["score_retry_jobs.json"] = json.dumps(rows)
        world.store["score_retry.json"] = json.dumps({})

    def test_with_the_exemption_switched_off_such_a_row_meets_the_age_rule(self, world_1204, monkeypatch):
        world = world_1204
        self._old_and_uncounted(world)
        monkeypatch.setenv("JOBHUNTER_SCORE_RETRY_EXEMPT", "off")
        second = world([OTHERS[1]], lambda t: 70)
        assert second["jobs"] == ["o2"]

    def test_one_its_source_lists_again_passes_too(self, world_1204):
        world = world_1204
        self._old_and_uncounted(world)
        again = dict(GONE, posted_at=_ago(hours=80))                          # the same id, listed again
        second = world([again, OTHERS[1]], lambda t: 70)
        assert sorted(second["jobs"]) == ["gone-1", "o2"]

    def test_one_merged_into_another_copy_of_the_job_passes_too(self, world_1204):
        world = world_1204
        self._old_and_uncounted(world)
        copy = dict(GONE, id="gone-2", source="stepstone", url="https://jobs.example.net/gone-2",
                    posted_at=_ago(hours=80))
        second = world([copy, OTHERS[1]], lambda t: 70)
        emailed = set(second["jobs"])
        assert "o2" in emailed and emailed & {"gone-1", "gone-2"}
        assert {"gone-1", "gone-2"} <= set(world.seen())
