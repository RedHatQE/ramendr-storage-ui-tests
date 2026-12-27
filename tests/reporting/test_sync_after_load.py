"""The DR action must wait for a replication sync taken after the writers are live."""

from datetime import datetime, timedelta, timezone

import pytest

from tests.ui.sanity import test_sanity as s

LOAD = datetime(2026, 12, 27, 15, 12, 0, tzinfo=timezone.utc)


def _clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(s.time, "monotonic", lambda: now[0])

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(s.time, "sleep", sleep)
    return now


def test_waits_until_a_sync_newer_than_the_writers_exists(monkeypatch):
    _clock(monkeypatch)
    reads = iter(
        [
            LOAD - timedelta(minutes=2),  # sync from before the writers started
            None,
            LOAD + timedelta(seconds=5),  # inside the margin, still too early
            LOAD + timedelta(minutes=3),
        ]
    )
    calls = []

    def read():
        calls.append(1)
        return next(reads)

    monkeypatch.setattr(s, "_drpc_last_group_sync_utc", read)
    s._wait_for_sync_after_load(LOAD, timeout_seconds=600)
    assert len(calls) == 4


def test_fails_clearly_when_replication_never_syncs_after_the_writers(monkeypatch):
    _clock(monkeypatch)
    monkeypatch.setattr(
        s, "_drpc_last_group_sync_utc", lambda: LOAD - timedelta(minutes=30)
    )
    with pytest.raises(pytest.fail.Exception, match="No replication sync newer than"):
        s._wait_for_sync_after_load(LOAD, timeout_seconds=60)


def test_parses_the_drpc_timestamp(monkeypatch):
    class Result:
        returncode = 0
        stdout = "2026-12-27T15:05:00Z\n"

    monkeypatch.setattr(s.subprocess, "run", lambda *a, **kw: Result())
    assert s._drpc_last_group_sync_utc() == datetime(
        2026, 12, 27, 15, 5, tzinfo=timezone.utc
    )
    Result.stdout = ""
    assert s._drpc_last_group_sync_utc() is None
