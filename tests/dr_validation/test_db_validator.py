"""Unit tests for HammerDB PostgreSQL snapshot validation."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ramendr_dr_validation.db_validator import (
    compare_cross_disk_coherence,
    compare_tpcc_counts,
    validate_snapshot_file,
)


def _snapshot(
    records: list[dict],
    tpcc: dict[str, int] | None = None,
    *,
    storage: dict | None = None,
) -> dict:
    payload = {
        "collected_at_utc": "2026-06-15T12:00:00.000Z",
        "vm_name": "edgenode-0",
        "database_backend": "postgres",
        "database": "tpcc",
        "audit": {
            "record_count": len(records),
            "first_seq": records[0]["seq"] if records else None,
            "last_seq": records[-1]["seq"] if records else None,
            "records": records,
        },
        "tpcc": tpcc
        or {
            "warehouse": 1,
            "district": 10,
            "customer": 3000,
            "stock": 100_000,
            "item": 100_000,
            "orders": 900,
            "order_line": 0,
            "new_order": 0,
            "history": 0,
        },
    }
    if storage is not None:
        payload["storage"] = storage
    return payload


def _write_snapshot(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def test_validate_continuous_audit_passes(tmp_path: Path) -> None:
    records = [
        {
            "seq": i,
            "committed_at": f"2026-06-15T12:00:{i:02d}.000Z",
            "hostname": "edgenode-0",
            "source": "db_audit",
        }
        for i in range(1, 6)
    ]
    after = tmp_path / "edgenode-0.db-snapshot.json"
    _write_snapshot(after, _snapshot(records))

    payload = validate_snapshot_file(after, interval=10.0)
    assert payload["ok"] is True
    assert payload["seq_gaps"] == []


def test_validate_detects_audit_gap(tmp_path: Path) -> None:
    records = [
        {
            "seq": 1,
            "committed_at": "2026-06-15T12:00:01.000Z",
            "hostname": "edgenode-0",
            "source": "db_audit",
        },
        {
            "seq": 3,
            "committed_at": "2026-06-15T12:00:11.000Z",
            "hostname": "edgenode-0",
            "source": "db_audit",
        },
    ]
    after = tmp_path / "edgenode-0.db-snapshot.json"
    _write_snapshot(after, _snapshot(records))

    payload = validate_snapshot_file(after, interval=10.0)
    assert payload["ok"] is False
    assert payload["max_seq_gap"] == 1
    assert payload["estimated_rpo_seconds_upper_bound"] == 10.0


def test_validate_tpcc_regression_against_baseline(tmp_path: Path) -> None:
    before_records = [
        {
            "seq": i,
            "committed_at": f"2026-06-15T12:00:{i:02d}.000Z",
            "hostname": "edgenode-0",
            "source": "db_audit",
        }
        for i in range(1, 4)
    ]
    after_records = before_records + [
        {
            "seq": 4,
            "committed_at": "2026-06-15T12:00:40.000Z",
            "hostname": "edgenode-0",
            "source": "db_audit",
        }
    ]
    before = tmp_path / "before.json"
    after = tmp_path / "after.json"
    _write_snapshot(
        before,
        _snapshot(
            before_records,
            tpcc={
                "customer": 3000,
                "orders": 900,
                "warehouse": 1,
                "district": 10,
                "stock": 100_000,
                "item": 100_000,
                "order_line": 0,
                "new_order": 0,
                "history": 0,
            },
        ),
    )
    _write_snapshot(
        after,
        _snapshot(
            after_records,
            tpcc={
                "customer": 2990,
                "orders": 890,
                "warehouse": 1,
                "district": 10,
                "stock": 100_000,
                "item": 100_000,
                "order_line": 0,
                "new_order": 0,
                "history": 0,
            },
        ),
    )

    payload = validate_snapshot_file(
        after,
        before_path=before,
        interval=10.0,
    )
    assert payload["ok"] is False
    assert payload["tpcc_regressions"]


def test_rpo_from_cutoff_uses_last_pre_cutoff_record(tmp_path: Path) -> None:
    records = [
        {
            "seq": 1,
            "committed_at": "2026-06-15T12:00:00.000Z",
            "hostname": "edgenode-0",
            "source": "db_audit",
        },
        {
            "seq": 2,
            "committed_at": "2026-06-15T12:00:30.000Z",
            "hostname": "edgenode-0",
            "source": "db_audit",
        },
        {
            "seq": 3,
            "committed_at": "2026-06-15T12:02:00.000Z",
            "hostname": "edgenode-0",
            "source": "db_audit",
        },
    ]
    after = tmp_path / "edgenode-0.db-snapshot.json"
    _write_snapshot(after, _snapshot(records))

    payload = validate_snapshot_file(
        after,
        interval=10.0,
        cutoff_utc=datetime(2026, 6, 15, 12, 1, 0, tzinfo=timezone.utc).isoformat(),
    )
    assert payload["rpo_from_cutoff_seconds"] == 30.0


def test_validate_fails_when_baseline_compare_missing(tmp_path: Path) -> None:
    after = tmp_path / "edgenode-0.db-snapshot.json"
    _write_snapshot(
        after,
        _snapshot(
            [
                {
                    "seq": 1,
                    "committed_at": "2026-06-15T12:00:01.000Z",
                    "hostname": "edgenode-0",
                    "source": "db_audit",
                }
            ]
        ),
    )
    missing_baseline = tmp_path / "missing-baseline.json"

    payload = validate_snapshot_file(
        after,
        before_path=missing_baseline,
        interval=10.0,
    )

    assert payload["ok"] is False
    assert any("Baseline snapshot not found" in err for err in payload["parse_errors"])


def test_validate_rejects_non_positive_interval(tmp_path: Path) -> None:
    after = tmp_path / "edgenode-0.db-snapshot.json"
    _write_snapshot(
        after,
        _snapshot(
            [
                {
                    "seq": 1,
                    "committed_at": "2026-06-15T12:00:01.000Z",
                    "hostname": "edgenode-0",
                    "source": "db_audit",
                }
            ]
        ),
    )

    with pytest.raises(ValueError, match="interval must be positive"):
        validate_snapshot_file(after, interval=0)


def test_compare_cross_disk_detects_audit_only_recovery() -> None:
    dual = {"dual_disk": True, "audit_tablespace": "ramendr_os"}
    before = _snapshot(
        [
            {
                "seq": 10,
                "committed_at": "2026-06-15T12:00:10.000Z",
                "hostname": "edgenode-0",
                "source": "db_audit",
            }
        ],
        tpcc={"orders": 900, "order_line": 0, "new_order": 0, "history": 0},
        storage=dual,
    )
    after = _snapshot(
        [
            {
                "seq": 15,
                "committed_at": "2026-06-15T12:01:00.000Z",
                "hostname": "edgenode-0",
                "source": "db_audit",
            }
        ],
        tpcc={"orders": 900, "order_line": 0, "new_order": 0, "history": 0},
        storage=dual,
    )

    issues = compare_cross_disk_coherence(before, after)
    assert issues
    assert "OS-disk-only" in issues[0]


def test_compare_cross_disk_detects_tpcc_only_recovery() -> None:
    dual = {"dual_disk": True, "audit_tablespace": "ramendr_os"}
    before = _snapshot(
        [
            {
                "seq": 10,
                "committed_at": "2026-06-15T12:00:10.000Z",
                "hostname": "edgenode-0",
                "source": "db_audit",
            }
        ],
        tpcc={"orders": 900, "order_line": 0, "new_order": 0, "history": 0},
        storage=dual,
    )
    after = _snapshot(
        [
            {
                "seq": 10,
                "committed_at": "2026-06-15T12:00:10.000Z",
                "hostname": "edgenode-0",
                "source": "db_audit",
            }
        ],
        tpcc={"orders": 950, "order_line": 5, "new_order": 0, "history": 2},
        storage=dual,
    )

    issues = compare_cross_disk_coherence(before, after)
    assert issues
    assert "data-disk-only" in issues[0]


def test_compare_cross_disk_detects_dual_disk_metadata_cleared() -> None:
    dual = {"dual_disk": True, "audit_tablespace": "ramendr_os"}
    before = _snapshot(
        [
            {
                "seq": 10,
                "committed_at": "2026-06-15T12:00:10.000Z",
                "hostname": "edgenode-0",
                "source": "db_audit",
            }
        ],
        tpcc={"orders": 900, "order_line": 0, "new_order": 0, "history": 0},
        storage=dual,
    )
    after = _snapshot(
        [
            {
                "seq": 15,
                "committed_at": "2026-06-15T12:01:00.000Z",
                "hostname": "edgenode-0",
                "source": "db_audit",
            }
        ],
        tpcc={"orders": 950, "order_line": 0, "new_order": 0, "history": 0},
        storage={"dual_disk": False},
    )

    issues = compare_cross_disk_coherence(before, after)
    assert issues == [
        "cross-disk: baseline snapshot had dual_disk=True but after snapshot "
        "omits or clears dual_disk metadata"
    ]


def test_validate_cross_disk_coherence_against_baseline(tmp_path: Path) -> None:
    dual = {"dual_disk": True, "audit_tablespace": "ramendr_os"}
    before_records = [
        {
            "seq": i,
            "committed_at": f"2026-06-15T12:00:{i:02d}.000Z",
            "hostname": "edgenode-0",
            "source": "db_audit",
        }
        for i in range(1, 4)
    ]
    after_records = before_records + [
        {
            "seq": 4,
            "committed_at": "2026-06-15T12:00:40.000Z",
            "hostname": "edgenode-0",
            "source": "db_audit",
        }
    ]
    tpcc_before = {
        "customer": 3000,
        "orders": 900,
        "warehouse": 1,
        "district": 10,
        "stock": 100_000,
        "item": 100_000,
        "order_line": 0,
        "new_order": 0,
        "history": 0,
    }
    tpcc_after = {**tpcc_before, "orders": 905, "history": 2}
    before = tmp_path / "before.json"
    after = tmp_path / "after.json"
    _write_snapshot(before, _snapshot(before_records, tpcc=tpcc_before, storage=dual))
    _write_snapshot(after, _snapshot(after_records, tpcc=tpcc_after, storage=dual))

    payload = validate_snapshot_file(
        after,
        before_path=before,
        interval=10.0,
    )
    assert payload["ok"] is True
    assert payload["cross_disk_inconsistencies"] == []


def test_compare_tpcc_counts_ignores_new_order_shrinking() -> None:
    """TPC-C Delivery deletes from new_order, so a lower count is not data loss."""
    before = {
        "orders": 41417,
        "order_line": 413915,
        "new_order": 9408,
        "history": 41527,
    }
    after = {
        "orders": 113755,
        "order_line": 1137176,
        "new_order": 8693,
        "history": 114482,
    }
    assert compare_tpcc_counts(before, after) == []


def test_compare_tpcc_counts_still_flags_lost_orders() -> None:
    before = {"orders": 900, "new_order": 100, "history": 50}
    after = {"orders": 890, "new_order": 80, "history": 50}
    assert compare_tpcc_counts(before, after) == [
        "orders: row count decreased 900 -> 890"
    ]


def _rows(start: int, end: int, base: str = "12:00") -> list[dict]:
    return [
        {
            "seq": i,
            "committed_at": f"2026-06-15T{base}:{i:02d}.000Z",
            "hostname": "edgenode-0",
            "source": "db_audit",
        }
        for i in range(start, end + 1)
    ]


def _loss_case(tmp_path: Path, after_records: list[dict], tolerance: float):
    before_records = _rows(1, 20)
    full = {
        "customer": 30000,
        "orders": 30900,
        "warehouse": 1,
        "district": 10,
        "stock": 100_000,
        "item": 100_000,
        "order_line": 155000,
        "new_order": 0,
        "history": 30500,
    }
    before = tmp_path / "before.json"
    after = tmp_path / "after.json"
    _write_snapshot(before, _snapshot(before_records, tpcc=full))
    _write_snapshot(after, _snapshot(after_records, tpcc={**full, "orders": 30850}))
    return validate_snapshot_file(
        after,
        before_path=before,
        interval=10.0,
        cutoff_utc="2026-06-15T12:00:21.000Z",
        tail_loss_tolerance_seconds=tolerance,
    )


def test_tail_loss_is_strict_by_default(tmp_path: Path) -> None:
    after = _rows(1, 14) + _rows(15, 16, base="12:30")
    payload = _loss_case(tmp_path, after, tolerance=0.0)
    assert payload["ok"] is False
    assert payload["tolerated_tail_loss"] is None


def test_tail_loss_within_tolerance_passes(tmp_path: Path) -> None:
    after = _rows(1, 14) + _rows(15, 16, base="12:30")
    payload = _loss_case(tmp_path, after, tolerance=900.0)
    assert payload["ok"] is True
    assert payload["missing_count"] == 0
    assert payload["tpcc_regressions"] == []
    assert payload["tolerated_tail_loss"]["lost_rows"] == 6
    assert payload["rpo_from_cutoff_seconds"] == 6.0


def test_tail_loss_older_than_tolerance_still_fails(tmp_path: Path) -> None:
    after = _rows(1, 14) + _rows(15, 16, base="12:30")
    payload = _loss_case(tmp_path, after, tolerance=5.0)
    assert payload["ok"] is False
    assert payload["tolerated_tail_loss"] is None


def test_hole_in_the_middle_is_never_tolerated(tmp_path: Path) -> None:
    after = _rows(1, 9) + _rows(12, 20)
    payload = _loss_case(tmp_path, after, tolerance=900.0)
    assert payload["ok"] is False
    assert payload["tolerated_tail_loss"] is None


def test_cross_disk_skips_audit_heuristic_only_when_tail_loss_is_tolerated() -> None:
    dual = {"dual_disk": True, "audit_tablespace": "ramendr_os"}
    row = {
        "committed_at": "2026-06-15T12:00:10.000Z",
        "hostname": "edgenode-0",
        "source": "db_audit",
    }
    before = _snapshot(
        [{"seq": 10, **row}],
        tpcc={"orders": 900, "order_line": 0, "new_order": 0, "history": 0},
        storage=dual,
    )
    after = _snapshot(
        [{"seq": 4, **row}],
        tpcc={"orders": 950, "order_line": 5, "new_order": 20, "history": 2},
        storage=dual,
    )
    assert compare_cross_disk_coherence(before, after)
    assert compare_cross_disk_coherence(before, after, tail_loss_tolerated=True) == []

    cleared = _snapshot([{"seq": 4, **row}], storage={"dual_disk": False})
    assert compare_cross_disk_coherence(before, cleared, tail_loss_tolerated=True)


def test_tolerated_tail_loss_still_detects_os_disk_only_recovery():
    before = _snapshot(_rows(1, 10), tpcc={"orders": 900}, storage={"dual_disk": True})
    after = _snapshot(_rows(1, 11), tpcc={"orders": 850}, storage={"dual_disk": True})
    issues = compare_cross_disk_coherence(before, after, tail_loss_tolerated=True)
    assert any("OS-disk-only" in issue for issue in issues)


@pytest.mark.parametrize(
    "table", ["customer", "warehouse", "district", "stock", "item"]
)
def test_tail_loss_does_not_waive_static_table_loss(tmp_path, table):
    _loss_case(tmp_path, _rows(1, 14), tolerance=900)
    path = tmp_path / "after.json"
    snapshot = json.loads(path.read_text())
    before_path = tmp_path / "before.json"
    before = json.loads(before_path.read_text())
    before["tpcc"][table] += 10
    snapshot["tpcc"][table] = before["tpcc"][table] - 1
    _write_snapshot(before_path, before)
    _write_snapshot(path, snapshot)
    result = validate_snapshot_file(
        path,
        before_path=tmp_path / "before.json",
        interval=10,
        cutoff_utc="2026-06-15T12:00:21Z",
        tail_loss_tolerance_seconds=900,
    )
    assert result["tolerated_tail_loss"] is not None
    assert not result["ok"]
    assert (
        f"{table}: row count decreased {before['tpcc'][table]} -> {snapshot['tpcc'][table]}"
        in result["tpcc_regressions"]
    )


def test_tail_loss_requires_surviving_baseline_rows(tmp_path):
    result = _loss_case(tmp_path, _rows(1, 5, base="12:30"), tolerance=900)
    assert result["tolerated_tail_loss"] is None
    assert not result["ok"]


@pytest.mark.parametrize(
    "table,floor", [("orders", 30000), ("order_line", 150000), ("history", 30000)]
)
@pytest.mark.parametrize("warehouses", [1, 2])
def test_tail_loss_cannot_waive_build_time_rows(tmp_path, table, floor, warehouses):
    _loss_case(tmp_path, _rows(1, 14), tolerance=900)
    before_path, after_path = tmp_path / "before.json", tmp_path / "after.json"
    before, after = (
        json.loads(before_path.read_text()),
        json.loads(after_path.read_text()),
    )
    for snapshot in (before, after):
        snapshot["tpcc"].update(
            warehouse=warehouses,
            orders=30000 * warehouses + 100,
            order_line=150000 * warehouses + 100,
            history=30000 * warehouses + 100,
        )
    before["tpcc"][table] = floor * warehouses + 100
    after["tpcc"][table] = floor * warehouses - 1
    _write_snapshot(before_path, before)
    _write_snapshot(after_path, after)
    result = validate_snapshot_file(
        after_path,
        before_path=before_path,
        interval=10,
        cutoff_utc="2026-06-15T12:00:21Z",
        tail_loss_tolerance_seconds=900,
    )
    assert result["tolerated_tail_loss"] is not None
    assert not result["ok"]
    assert any(
        issue.startswith(table + ":") and "build-time floor" in issue
        for issue in result["tpcc_regressions"]
    )


@pytest.mark.parametrize(
    "table,floor", [("orders", 30000), ("order_line", 150000), ("history", 30000)]
)
def test_tail_loss_waives_only_post_build_increment(table, floor):
    before = {"warehouse": 2, table: floor * 2 + 100}
    after = {"warehouse": 2, table: floor * 2}
    assert compare_tpcc_counts(before, after)
    assert compare_tpcc_counts(before, after, tail_loss_tolerated=True) == []
    assert compare_tpcc_counts({table: 100}, {table: 99}, tail_loss_tolerated=True)


@pytest.mark.parametrize("tolerance", [float("nan"), float("inf"), float("-inf"), -1.0])
def test_nonfinite_or_negative_tail_tolerance_keeps_strict_checks(tmp_path, tolerance):
    result = _loss_case(tmp_path, _rows(1, 14), tolerance)
    assert result["tolerated_tail_loss"] is None
    assert result["ok"] is False


@pytest.mark.parametrize("cutoff", ["14", "18", "20"])
def test_every_lost_timestamp_must_be_at_or_before_cutoff(tmp_path, cutoff):
    _loss_case(tmp_path, _rows(1, 14), 900)
    result = validate_snapshot_file(
        tmp_path / "after.json",
        before_path=tmp_path / "before.json",
        interval=10,
        cutoff_utc=f"2026-06-15T12:00:{cutoff}Z",
        tail_loss_tolerance_seconds=900,
    )
    assert (result["tolerated_tail_loss"] is not None) == (cutoff == "20")
    assert result["ok"] == (cutoff == "20")
