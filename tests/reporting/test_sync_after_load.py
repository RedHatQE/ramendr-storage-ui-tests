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


@pytest.mark.parametrize(
    "error",
    [
        s.subprocess.TimeoutExpired("oc", 20),
        OSError("unavailable"),
        s._RetryableBackendReadError("503"),
    ],
)
def test_sync_read_retries_transient_failures(monkeypatch, error):
    now = _clock(monkeypatch)
    calls = []

    def read():
        calls.append(now[0])
        if len(calls) == 1:
            raise error
        return LOAD + timedelta(minutes=3)

    monkeypatch.setattr(s, "_drpc_last_group_sync_utc", read)
    s._wait_for_sync_after_load(LOAD)
    assert len(calls) == 2


@pytest.mark.parametrize("started", [True, False])
def test_shared_precondition_requires_successful_sync(monkeypatch, started):
    monkeypatch.setattr(s, "hammerdb_mode_active", lambda: True)
    monkeypatch.setattr(s, "_SKIP_DR_TIMESTAMP_VALIDATION", False)
    monkeypatch.setattr(s, "_hammerdb_oltp_started", started)
    monkeypatch.setattr(s, "_hammerdb_oltp_synced", False)
    monkeypatch.setattr(s, "_wait_until_hammerdb_oltp_ready", lambda _: None)
    calls = []

    def sync(ready):
        calls.append(ready)
        if len(calls) == 1:
            pytest.fail("replication unavailable")

    monkeypatch.setattr(s, "_wait_for_sync_after_load", sync)
    with pytest.raises(pytest.fail.Exception, match="replication unavailable"):
        s._require_hammerdb_oltp_recording()
    assert s._hammerdb_oltp_synced is False
    assert s._hammerdb_oltp_started is started
    s._require_hammerdb_oltp_recording()
    assert len(calls) == 2 and s._hammerdb_oltp_synced
    assert s._hammerdb_oltp_started is started


def test_transient_read_outage_uses_full_default_wait_budget(monkeypatch):
    now = _clock(monkeypatch)

    def read():
        raise s.subprocess.TimeoutExpired("oc", 20)

    monkeypatch.setattr(s, "_drpc_last_group_sync_utc", read)
    monkeypatch.setattr(s, "_SYNC_AFTER_LOAD_TIMEOUT_SECONDS", 1200)
    with pytest.raises(pytest.fail.Exception, match="within 1200s"):
        s._wait_for_sync_after_load(LOAD)
    assert now[0] == 1200
