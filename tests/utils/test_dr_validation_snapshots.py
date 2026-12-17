"""Unit tests for multi-VM HammerDB snapshot assertions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.utils.dr_validation import (
    assert_all_hammerdb_snapshots_ready,
    assert_all_hammerdb_snapshots_schema_present,
    assert_hammerdb_schema_present,
    assert_hammerdb_snapshot_ready,
)

_POPULATED_TPCC = {
    "warehouse": 1,
    "district": 10,
    "customer": 3000,
    "stock": 100_000,
    "item": 100_000,
    "orders": 1,
    "order_line": 1,
    "new_order": 0,
    "history": 0,
}


def _snapshot(
    *, backend: str, tpcc: dict | None = None, storage: dict | None = None
) -> dict:
    payload = {
        "database_backend": backend,
        "collected_at_utc": "2026-01-01T00:00:00Z",
        "audit": {"records": [{"seq": 1, "committed_at": "2026-01-01T00:00:00Z"}]},
        "tpcc": tpcc if tpcc is not None else dict(_POPULATED_TPCC),
    }
    if storage is not None:
        payload["storage"] = storage
    return payload


def test_assert_hammerdb_snapshot_ready_enforces_tpcc_thresholds() -> None:
    assert_hammerdb_snapshot_ready(_snapshot(backend="postgres"))
    assert_hammerdb_snapshot_ready(_snapshot(backend="mssql"))

    with pytest.raises(AssertionError, match="customer"):
        assert_hammerdb_snapshot_ready(
            _snapshot(backend="mssql", tpcc={**_POPULATED_TPCC, "customer": 10})
        )


def test_assert_hammerdb_snapshot_ready_checks_dual_disk_layout() -> None:
    assert_hammerdb_snapshot_ready(
        _snapshot(
            backend="postgres",
            storage={"dual_disk": True, "audit_tablespace": "ramendr_os"},
        )
    )
    with pytest.raises(AssertionError, match="dual_disk"):
        assert_hammerdb_snapshot_ready(
            _snapshot(backend="postgres", storage={"dual_disk": False})
        )


_DUAL_DISK_STORAGE = {
    "dual_disk": True,
    "audit_tablespace": "ramendr_os",
}


def test_assert_all_hammerdb_snapshots_ready_validates_each_vm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DR_VALIDATION_HAMMERDB_ALL_VMS", "0")
    monkeypatch.delenv("DR_VALIDATION_HAMMERDB_VMS", raising=False)

    (tmp_path / "linux.db-snapshot.json").write_text(
        json.dumps(
            _snapshot(
                backend="postgres",
                storage=_DUAL_DISK_STORAGE,
            )
        ),
        encoding="utf-8",
    )
    (tmp_path / "windows.db-snapshot.json").write_text(
        json.dumps(
            _snapshot(
                backend="mssql",
                storage=_DUAL_DISK_STORAGE,
            )
        ),
        encoding="utf-8",
    )

    previous = _make_previous_sample(tmp_path)
    assert_all_hammerdb_snapshots_ready(tmp_path, previous_snapshot_dir=previous)


def test_assert_all_hammerdb_snapshots_ready_reports_per_vm_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DR_VALIDATION_HAMMERDB_ALL_VMS", "0")
    monkeypatch.delenv("DR_VALIDATION_HAMMERDB_VMS", raising=False)

    (tmp_path / "good.db-snapshot.json").write_text(
        json.dumps(
            _snapshot(
                backend="postgres",
                storage=_DUAL_DISK_STORAGE,
            )
        ),
        encoding="utf-8",
    )
    (tmp_path / "bad.db-snapshot.json").write_text(
        json.dumps(
            _snapshot(
                backend="mssql",
                tpcc={**_POPULATED_TPCC, "item": 0},
                storage=_DUAL_DISK_STORAGE,
            )
        ),
        encoding="utf-8",
    )

    with pytest.raises(AssertionError, match=r"bad \(mssql\)"):
        assert_all_hammerdb_snapshots_ready(tmp_path)


def test_assert_hammerdb_snapshot_ready_accepts_fresh_status_only_audit() -> None:
    snapshot = {
        "database_backend": "postgres",
        "collected_at_utc": "2026-09-01T12:00:10Z",
        "audit": {
            "records": [],
            "record_count": 3,
            "last_committed_at": "2026-09-01T12:00:01Z",
        },
        "tpcc": dict(_POPULATED_TPCC),
        "storage": _DUAL_DISK_STORAGE,
    }
    assert_hammerdb_snapshot_ready(snapshot, max_age_sec=90)


def test_assert_hammerdb_snapshot_ready_rejects_stale_audit() -> None:
    snapshot = {
        "database_backend": "postgres",
        "collected_at_utc": "2026-09-01T12:00:00Z",
        "audit": {
            "records": [],
            "record_count": 2,
            "last_committed_at": "2026-09-01T10:00:00Z",
        },
        "tpcc": dict(_POPULATED_TPCC),
        "storage": _DUAL_DISK_STORAGE,
    }
    assert_hammerdb_schema_present(snapshot)
    with pytest.raises(AssertionError, match="not fresh"):
        assert_hammerdb_snapshot_ready(snapshot, max_age_sec=90)


def test_assert_hammerdb_schema_present_allows_empty_audit() -> None:
    snapshot = {
        "database_backend": "postgres",
        "audit": {"records": [], "record_count": 0},
        "tpcc": dict(_POPULATED_TPCC),
        "storage": _DUAL_DISK_STORAGE,
    }
    assert_hammerdb_schema_present(snapshot)
    with pytest.raises(AssertionError, match="workload not recording"):
        assert_hammerdb_snapshot_ready(snapshot)


def test_assert_all_hammerdb_snapshots_schema_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DR_VALIDATION_HAMMERDB_ALL_VMS", "0")
    monkeypatch.delenv("DR_VALIDATION_HAMMERDB_VMS", raising=False)

    (tmp_path / "linux.db-snapshot.json").write_text(
        json.dumps(
            {
                "database_backend": "postgres",
                "audit": {"records": []},
                "tpcc": dict(_POPULATED_TPCC),
                "storage": _DUAL_DISK_STORAGE,
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "windows.db-snapshot.json").write_text(
        json.dumps(
            {
                "database_backend": "mssql",
                "audit": {"records": []},
                "tpcc": dict(_POPULATED_TPCC),
                "storage": _DUAL_DISK_STORAGE,
            }
        ),
        encoding="utf-8",
    )

    assert_all_hammerdb_snapshots_schema_present(tmp_path)
    with pytest.raises(AssertionError, match="workload not recording"):
        assert_all_hammerdb_snapshots_ready(tmp_path)


def _make_previous_sample(snapshot_dir: Path) -> Path:
    previous = snapshot_dir / "previous"
    previous.mkdir()
    for path in snapshot_dir.glob("*.db-snapshot.json"):
        payload = json.loads(path.read_text())
        (previous / path.name).write_text(json.dumps(payload))
        payload["collected_at_utc"] = "2026-01-01T00:00:10Z"
        for counter in ("orders", "history", "new_order", "order_line"):
            payload["tpcc"][counter] += 1
        path.write_text(json.dumps(payload))
    return previous


@pytest.fixture
def progress_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setenv("DR_VALIDATION_HAMMERDB_VMS", "linux,windows")
    for name, backend in (("linux", "postgres"), ("windows", "mssql")):
        (tmp_path / f"{name}.db-snapshot.json").write_text(
            json.dumps(_snapshot(backend=backend, storage=_DUAL_DISK_STORAGE))
        )
    return _make_previous_sample(tmp_path), tmp_path


def _change_snapshot(directory: Path, name: str, change) -> None:
    path = directory / f"{name}.db-snapshot.json"
    payload = json.loads(path.read_text())
    change(payload)
    path.write_text(json.dumps(payload))


def test_progress_accepts_both_backends(progress_pair: tuple[Path, Path]) -> None:
    previous, current = progress_pair
    assert_all_hammerdb_snapshots_ready(current, previous_snapshot_dir=previous)


@pytest.mark.parametrize(
    "vm,counter",
    [
        ("linux", "orders"),
        ("linux", "history"),
        ("linux", "order_line"),
        ("windows", "orders"),
        ("windows", "history"),
    ],
)
@pytest.mark.parametrize("delta", [0, -1])
def test_progress_rejects_each_frozen_or_decreasing_counter(
    progress_pair: tuple[Path, Path], vm: str, counter: str, delta: int
) -> None:
    previous, current = progress_pair
    before = json.loads((previous / f"{vm}.db-snapshot.json").read_text())
    _change_snapshot(
        current,
        vm,
        lambda p: p["tpcc"].update({counter: before["tpcc"][counter] + delta}),
    )
    # Audit rows remain present and fresh; the other VM continues to grow.
    with pytest.raises(AssertionError, match=rf"{vm} .*{counter}:"):
        assert_all_hammerdb_snapshots_ready(current, previous_snapshot_dir=previous)


def test_progress_cannot_pass_with_only_one_sample(
    progress_pair: tuple[Path, Path],
) -> None:
    _, current = progress_pair
    with pytest.raises(AssertionError, match="requires two snapshots"):
        assert_all_hammerdb_snapshots_ready(current)


@pytest.mark.parametrize("value", [None, "2", True])
def test_progress_rejects_missing_or_invalid_counters(
    progress_pair: tuple[Path, Path], value
) -> None:
    previous, current = progress_pair
    _change_snapshot(current, "linux", lambda p: p["tpcc"].update(order_line=value))
    with pytest.raises(AssertionError, match="order_line"):
        assert_all_hammerdb_snapshots_ready(current, previous_snapshot_dir=previous)


@pytest.mark.parametrize("queue_size", [0, 1])
def test_progress_allows_drained_or_unchanged_new_order(
    progress_pair: tuple[Path, Path], queue_size: int
) -> None:
    previous, current = progress_pair
    _change_snapshot(previous, "linux", lambda p: p["tpcc"].update(new_order=1))
    _change_snapshot(current, "linux", lambda p: p["tpcc"].update(new_order=queue_size))
    assert_all_hammerdb_snapshots_ready(current, previous_snapshot_dir=previous)


def test_progress_still_requires_new_order_table(
    progress_pair: tuple[Path, Path],
) -> None:
    previous, current = progress_pair
    _change_snapshot(current, "linux", lambda p: p["tpcc"].pop("new_order"))
    with pytest.raises(AssertionError, match="new_order: missing"):
        assert_all_hammerdb_snapshots_ready(current, previous_snapshot_dir=previous)


@pytest.mark.parametrize("stamp", [None, "invalid", "2026-01-01T00:00:00Z"])
def test_progress_rejects_missing_invalid_or_repeated_timestamp(
    progress_pair: tuple[Path, Path], stamp
) -> None:
    previous, current = progress_pair
    _change_snapshot(current, "linux", lambda p: p.update(collected_at_utc=stamp))
    with pytest.raises(AssertionError, match="timestamp|newer snapshot"):
        assert_all_hammerdb_snapshots_ready(current, previous_snapshot_dir=previous)


def test_progress_rejects_changed_backend(progress_pair: tuple[Path, Path]) -> None:
    previous, current = progress_pair
    _change_snapshot(current, "linux", lambda p: p.update(database_backend="mssql"))
    with pytest.raises(AssertionError, match="backend changed"):
        assert_all_hammerdb_snapshots_ready(current, previous_snapshot_dir=previous)


def test_progress_rejects_replaced_vm(progress_pair: tuple[Path, Path]) -> None:
    previous, current = progress_pair
    (previous / "linux.db-snapshot.json").rename(previous / "other.db-snapshot.json")
    with pytest.raises(AssertionError, match="same VM set"):
        assert_all_hammerdb_snapshots_ready(current, previous_snapshot_dir=previous)


def test_progress_keeps_audit_freshness_check(progress_pair: tuple[Path, Path]) -> None:
    previous, current = progress_pair
    _change_snapshot(
        current, "linux", lambda p: p.update(collected_at_utc="2026-01-01T01:00:00Z")
    )
    with pytest.raises(AssertionError, match="not fresh"):
        assert_all_hammerdb_snapshots_ready(
            current, previous_snapshot_dir=previous, max_age_sec=90
        )


def test_progress_allows_stale_previous_audit_with_fresh_current_sample(
    progress_pair: tuple[Path, Path],
) -> None:
    previous, current = progress_pair
    _change_snapshot(
        previous,
        "linux",
        lambda p: p["audit"]["records"][0].update(committed_at="2025-12-31T23:50:00Z"),
    )
    assert_all_hammerdb_snapshots_ready(
        current, previous_snapshot_dir=previous, max_age_sec=90
    )
