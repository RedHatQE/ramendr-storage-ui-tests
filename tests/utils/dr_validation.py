"""Shared helpers for HammerDB DR validation in pytest."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from ramendr_dr_validation.tpcc_schema import validate_tpcc_populated

_REPO_ROOT = Path(__file__).resolve().parents[2]
_STATUS_TIMEOUT_SECONDS = float(os.getenv("RAMENDR_DR_STATUS_TIMEOUT_SECONDS", "600"))
_COLLECT_TIMEOUT_SECONDS = float(os.getenv("RAMENDR_DR_COLLECT_TIMEOUT_SECONDS", "600"))
_LOAD_TIMEOUT_SECONDS = float(os.getenv("RAMENDR_DR_LOAD_TIMEOUT_SECONDS", "600"))


def repo_root() -> Path:
    return _REPO_ROOT


def dr_validation_skipped() -> bool:
    return os.getenv("SKIP_DR_VALIDATION", "0") == "1"


def dr_validation_mode() -> str:
    return os.getenv("DR_VALIDATION_MODE", "hammerdb")


def hammerdb_mode_active() -> bool:
    return dr_validation_mode() == "hammerdb" and not dr_validation_skipped()


def expected_hammerdb_vm_count() -> int:
    explicit = os.getenv("DR_VALIDATION_HAMMERDB_VMS", "").strip()
    if explicit:
        return len([part for part in explicit.split(",") if part.strip()])
    if os.getenv("DR_VALIDATION_HAMMERDB_ALL_VMS", "1") == "1":
        return int(os.getenv("DR_VALIDATION_EXPECTED_VMS", "4"))
    return 1


def hub_env(kubeconfig: str) -> dict[str, str]:
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    return env


_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|d|h|m|s)")


def parse_duration_seconds(raw: str) -> float | None:
    """Parse a Kubernetes duration string (``5m``, ``120s``, ``1h30m``, ``1d``).

    Returns ``None`` when *raw* is empty or not a valid duration.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return float(raw)
    units = {"d": 86400, "h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
    parts = _DURATION_RE.findall(raw)
    if not parts or "".join(num + unit for num, unit in parts) != raw:
        return None
    return sum(float(num) * units[unit] for num, unit in parts)


def drpolicy_interval_seconds(
    *, kubeconfig: str, policy_name: str, timeout: float = 20.0
) -> float | None:
    """Read ``spec.schedulingInterval`` from *policy_name* on the hub.

    The DRPolicy is the source of truth for the expected RPO (``5m`` -> 300 s).
    Returns ``None`` when the policy cannot be read or has no parsable interval.
    """
    try:
        result = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "oc",
                "get",
                "drpolicy",
                policy_name,
                "--output=jsonpath={.spec.schedulingInterval}",
            ],
            env=hub_env(kubeconfig),
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return parse_duration_seconds(result.stdout)


def _parse_utc(ts: str) -> datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    parsed = datetime.fromisoformat(ts)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _audit_age_seconds(snapshot: dict) -> float | None:
    audit = snapshot.get("audit") or {}
    last_ts = audit.get("last_committed_at")
    records = audit.get("records") or []
    if not last_ts and records:
        last_ts = records[-1].get("committed_at")
    if not last_ts:
        return None
    last_dt = _parse_utc(str(last_ts))
    ref_raw = snapshot.get("collected_at_utc")
    if ref_raw:
        ref_dt = _parse_utc(str(ref_raw))
    else:
        ref_dt = datetime.now(timezone.utc)
    return (ref_dt - last_dt).total_seconds()


def run_status_hammerdb(
    *, kubeconfig: str, schema_only: bool = False
) -> subprocess.CompletedProcess[str]:
    script = repo_root() / "scripts" / "dr-validation" / "status-hammerdb.sh"
    env = hub_env(kubeconfig)
    cmd = ["bash", str(script)]
    if schema_only:
        cmd.append("--schema-only")
        env["DR_VALIDATION_STATUS_SCHEMA_ONLY"] = "1"
        env["DR_VALIDATION_SKIP_AUDIT_REFRESH"] = "1"
    return subprocess.run(  # noqa: S603
        cmd,  # noqa: S607
        cwd=repo_root(),
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=_STATUS_TIMEOUT_SECONDS,
    )


def _run_hammerdb_load(
    *, kubeconfig: str, action: str
) -> subprocess.CompletedProcess[str]:
    script = (
        repo_root() / "scripts" / "dr-validation" / "control-hammerdb-load-incluster.sh"
    )
    return subprocess.run(  # noqa: S603
        ["bash", str(script), action],  # noqa: S607
        cwd=repo_root(),
        env=hub_env(kubeconfig),
        text=True,
        capture_output=True,
        check=False,
        timeout=_LOAD_TIMEOUT_SECONDS,
    )


def start_hammerdb_load(*, kubeconfig: str) -> subprocess.CompletedProcess[str]:
    return _run_hammerdb_load(kubeconfig=kubeconfig, action="start")


def stop_hammerdb_load(*, kubeconfig: str) -> subprocess.CompletedProcess[str]:
    return _run_hammerdb_load(kubeconfig=kubeconfig, action="stop")


def collect_db_snapshot(
    *,
    kubeconfig: str,
    out_dir: Path,
    skip_audit_refresh: bool = False,
    status_only: bool = False,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    script = (
        repo_root() / "scripts" / "dr-validation" / "collect-db-snapshot-incluster.sh"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    env = hub_env(kubeconfig)
    if skip_audit_refresh:
        env["DR_VALIDATION_SKIP_AUDIT_REFRESH"] = "1"
    if status_only:
        env["DR_VALIDATION_SNAPSHOT_STATUS_ONLY"] = "1"
    collect_timeout = _COLLECT_TIMEOUT_SECONDS if timeout is None else timeout
    return subprocess.run(  # noqa: S603
        ["bash", str(script), str(out_dir)],  # noqa: S607
        cwd=repo_root(),
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=collect_timeout,
    )


def load_hammerdb_snapshot(
    snapshot_dir: Path,
    *,
    vm_name: str | None = None,
) -> dict:
    vm_name = vm_name or os.getenv("DR_VALIDATION_HAMMERDB_VM", "rhel9-node-001")
    expected = f"{vm_name}.db-snapshot.json"
    snapshot_path = snapshot_dir / expected
    if snapshot_path.is_file():
        return json.loads(snapshot_path.read_text(encoding="utf-8"))

    files = sorted(snapshot_dir.glob("*.db-snapshot.json"))
    assert files, f"No DB snapshot JSON found under {snapshot_dir}"
    if len(files) == 1:
        return json.loads(files[0].read_text(encoding="utf-8"))

    available = ", ".join(f.name for f in files)
    raise AssertionError(
        f"No DB snapshot for VM {vm_name!r} ({expected}) under {snapshot_dir}; "
        f"found: {available}"
    )


def load_all_hammerdb_snapshots(snapshot_dir: Path) -> dict[str, dict]:
    files = sorted(snapshot_dir.glob("*.db-snapshot.json"))
    assert files, f"No DB snapshot JSON found under {snapshot_dir}"
    return {
        path.stem.replace(".db-snapshot", ""): json.loads(
            path.read_text(encoding="utf-8")
        )
        for path in files
    }


def assert_hammerdb_schema_present(snapshot: dict) -> None:
    """Require static TPC-C minima and dual-disk layout; audit freshness is optional."""
    tpcc = snapshot.get("tpcc") or {}
    tpcc_errors = validate_tpcc_populated(tpcc)
    assert not tpcc_errors, "TPC-C tables not populated after deploy:\n" + "\n".join(
        f"  - {err}" for err in tpcc_errors
    )

    assert tpcc.get("customer", 0) >= 3000, (
        "customer table should contain 3000 rows per warehouse (numeric c_id + profile fields)"
    )

    storage = snapshot.get("storage") or {}
    if storage:
        assert storage.get("dual_disk") is True, (
            f"HammerDB database is not split across OS and data disks: {storage!r}"
        )


def assert_hammerdb_snapshot_ready(
    snapshot: dict, *, max_age_sec: float | None = None
) -> None:
    """Require audit rows and HammerDB TPC-C minimum row counts on one VM snapshot.

    When ``max_age_sec`` is set, ``last_committed_at`` must be within that many
    seconds of ``collected_at_utc`` (or now). Stale seed rows from schema-only
    install then fail the OLTP-ready check.
    """
    audit = snapshot.get("audit") or {}
    records = audit.get("records") or []
    record_count = audit.get("record_count")
    has_audit = bool(records) or (record_count is not None and int(record_count) >= 1)
    assert has_audit, "dr_validation_audit has no rows — workload not recording"

    if max_age_sec is not None:
        age = _audit_age_seconds(snapshot)
        assert age is not None, (
            "dr_validation_audit has no committed_at — workload not recording"
        )
        clock_skew = float(os.getenv("DR_VALIDATION_STATUS_CLOCK_SKEW_SEC", "30"))
        assert -clock_skew <= age <= max_age_sec, (
            f"dr_validation_audit is not fresh (age={age:.1f}s, max={max_age_sec:.0f}s)"
        )

    assert_hammerdb_schema_present(snapshot)


def assert_all_hammerdb_snapshots_ready(
    snapshot_dir: Path,
    *,
    previous_snapshot_dir: Path | None = None,
    max_age_sec: float | None = None,
) -> None:
    """Require existing readiness checks and TPC-C growth on every VM.

    A fresh audit does not prove OLTP is working. Require two collections of
    the same VM set, with every backend-specific transaction counter advancing.
    """

    def check(snapshot: dict) -> None:
        assert_hammerdb_snapshot_ready(snapshot, max_age_sec=max_age_sec)

    _assert_all_hammerdb_snapshots(snapshot_dir, check)
    assert previous_snapshot_dir is not None, (
        "TPC-C progress requires two snapshots; collect a second sample"
    )
    # Only the latest sample needs a fresh audit; an older sample still proves
    # growth even if collecting the next sample took longer than max_age_sec.
    _assert_all_hammerdb_snapshots(
        previous_snapshot_dir, assert_hammerdb_snapshot_ready
    )
    previous = load_all_hammerdb_snapshots(previous_snapshot_dir)
    current = load_all_hammerdb_snapshots(snapshot_dir)
    assert current.keys() == previous.keys(), (
        "TPC-C progress requires the same VM set in both snapshots: "
        f"previous={sorted(previous)}, current={sorted(current)}"
    )
    failures: list[str] = []
    for vm_name, snapshot in sorted(current.items()):
        try:
            assert_hammerdb_tpcc_advanced(previous[vm_name], snapshot)
        except AssertionError as exc:
            failures.append(f"{vm_name} ({snapshot.get('database_backend')}): {exc}")
    assert not failures, "HammerDB TPC-C progress validation failed:\n" + "\n".join(
        f"  - {item}" for item in failures
    )


def assert_hammerdb_tpcc_advanced(previous: dict, current: dict) -> None:
    """Reject frozen, decreasing, missing or incomparable TPC-C counters."""
    backend = current.get("database_backend")
    counters = {
        "postgres": ("orders", "history", "order_line"),
        "mssql": ("orders", "history"),
    }
    assert backend in counters, f"Unsupported database backend: {backend!r}"
    assert previous.get("database_backend") == backend, "Database backend changed"
    try:
        before_time = _parse_utc(previous["collected_at_utc"])
        after_time = _parse_utc(current["collected_at_utc"])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise AssertionError(
            "TPC-C progress needs valid collection timestamps"
        ) from exc
    assert after_time > before_time, "TPC-C progress needs a newer snapshot"
    before = previous.get("tpcc") or {}
    after = current.get("tpcc") or {}
    failures = []
    for counter in counters[backend]:
        first, last = before.get(counter), after.get(counter)
        if type(first) is not int or type(last) is not int or last <= first:
            failures.append(f"{counter}: {first!r} -> {last!r} (must increase)")
    assert not failures, "; ".join(failures)


def assert_all_hammerdb_snapshots_schema_present(snapshot_dir: Path) -> None:
    """Validate static TPC-C + dual-disk layout on every snapshot (no audit required)."""
    _assert_all_hammerdb_snapshots(snapshot_dir, assert_hammerdb_schema_present)


def _assert_all_hammerdb_snapshots(
    snapshot_dir: Path, check: Callable[[dict], None]
) -> None:
    snapshots = load_all_hammerdb_snapshots(snapshot_dir)
    expected = expected_hammerdb_vm_count()
    assert len(snapshots) >= expected, (
        f"Expected at least {expected} HammerDB snapshot(s), found {len(snapshots)}: "
        f"{sorted(snapshots)}"
    )
    failures: list[str] = []
    for vm_name, snapshot in sorted(snapshots.items()):
        backend = snapshot.get("database_backend", "unknown")
        try:
            check(snapshot)
        except AssertionError as exc:
            failures.append(f"{vm_name} ({backend}): {exc}")
    assert not failures, "HammerDB snapshot validation failed:\n" + "\n".join(
        f"  - {item}" for item in failures
    )
