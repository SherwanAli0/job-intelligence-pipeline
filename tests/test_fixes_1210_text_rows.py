"""Rows kept without their ad text (10 December 2026).

1. One failed read of body_retry_jobs.json loses no kept row and no count: the run keeps every count of
   body_retry.json it does not meet, never writes the rows file over without having read it, and says so
   in the email's warnings.

No test asks the model or a job site: the real graph runs over storage in memory, the model is a fake,
every page answers from a script through the guarded calls, and time passes only by the fake clock.
"""
import json

import pytest

import main
import storage
from test_fixes_1209_text_fetch import (_board, _li, _offline, _row, world)  # noqa: F401  (fixtures)

UNREAD = "could not be read in this run: they and their counts are kept for the next run"


def _fail_reads(world, monkeypatch, name, times):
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


class TestAFailedReadOfTheKeptRows:
    def test_one_failed_read_loses_no_row_and_no_count(self, world, monkeypatch):
        rows = [_row("b0", _board(0), "Personio"), _row("b1", _board(1), "Personio")]
        world.sites.scripts = {_board(0): [404], _board(1): [404]}
        assert world(rows) is None
        assert world.file("body_retry.json") == {"b0": 1, "b1": 1}
        kept = world.store["body_retry_jobs.json"]
        _fail_reads(world, monkeypatch, "body_retry_jobs.json", 1)
        asked = len(world.sites.asked)
        assert world([]) is None                                          # the run cannot see the kept rows
        assert len(world.sites.asked) == asked                            # so it asks nothing for them
        assert world.file("body_retry.json") == {"b0": 1, "b1": 1}        # their counts stay as they were
        assert world.store["body_retry_jobs.json"] == kept                # and so do the rows
        assert not {"b0", "b1"} & set(world.seen())
        assert any(UNREAD in w for w in world.stats()[-1]["warnings"])
        mail = world([])                                                  # the next run reads them again
        assert sorted(mail["jobs"]) == ["b0", "b1"]
        assert world.file("body_retry.json") == {} and world.file("body_retry_jobs.json") == {}

    def test_a_read_failing_at_both_ends_of_the_run_leaves_the_file_as_it_is(self, world, monkeypatch):
        rows = [_row("li0", _li(0)), _row("li1", _li(1))]
        world.sites.scripts = {_li(0): [429] * 9, _li(1): [429] * 9}
        world(rows)
        kept, counts = world.store["body_retry_jobs.json"], world.file("body_retry.json")
        assert sorted(json.loads(kept)) == ["li0", "li1"]
        left = _fail_reads(world, monkeypatch, "body_retry_jobs.json", 2)
        world([])
        assert left["n"] == 0                                             # read at the start and at the end
        assert world.store["body_retry_jobs.json"] == kept and world.file("body_retry.json") == counts

    def test_a_read_failing_at_the_end_only_does_not_write_this_runs_rows_over_the_kept_ones(self, world, monkeypatch):
        world.sites.scripts = {_board(0): [404] * 9, _board(1): [404] * 9}
        world([_row("b0", _board(0), "Personio")])
        kept = world.store["body_retry_jobs.json"]
        real = main.storage.read_text
        calls = {"n": 0}

        def read(path):
            if str(path).endswith("body_retry_jobs.json"):
                calls["n"] += 1
                if calls["n"] == 2:                                       # node_persist's read
                    raise storage.StorageUnavailable("could not read body_retry_jobs.json")
            return real(path)
        monkeypatch.setattr(main.storage, "read_text", read)
        world([_row("b1", _board(1), "Personio")])
        assert world.store["body_retry_jobs.json"] == kept                # b0's row is still there
        assert world.file("body_retry.json") == {"b0": 2, "b1": 1}        # b1 keeps its count as an id

    def test_with_the_old_counting_too_the_counts_are_kept(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_BODY_RETRY_KEEP_COUNT", "off")
        world.sites.scripts = {_board(0): [404] * 9}
        world([_row("b0", _board(0), "Personio")])
        assert world.file("body_retry.json") == {"b0": 1}
        _fail_reads(world, monkeypatch, "body_retry_jobs.json", 1)
        world([])
        assert world.file("body_retry.json") == {"b0": 1}

    def test_the_plan_carries_every_count_not_met_when_the_rows_were_not_read(self):
        main.storage.write_text(str(main._BODY_RETRY_FILE), json.dumps({"gone": 1, "here": 1}))
        state = {"all_jobs": [{"id": "here"}], "sources_skipped": {}}
        assert main._body_retry_plan([], state)["carried"] == []          # read: an entry not met drops
        plan = main._body_retry_plan([], dict(state, body_rows_unread=True))
        assert plan["carried"] == ["gone"] and plan["nxt"] == {"gone": 1}


@pytest.fixture(autouse=True)
def _retry_files_in_a_temporary_folder(monkeypatch, tmp_path):
    """A local run's retry files, for the tests that use storage without the world fixture."""
    monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
