"""Exercise the actual sanity readiness poll without any guest/cluster access."""

import json
from pathlib import Path
import subprocess

import pytest

from tests.ui.sanity import test_sanity as sanity


@pytest.mark.parametrize("frozen", [False, True])
def test_sanity_requires_two_growing_samples_for_every_vm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frozen: bool
) -> None:
    monkeypatch.setenv("DR_VALIDATION_HAMMERDB_VMS", "linux,windows")
    monkeypatch.setattr(sanity, "_HAMMERDB_OLTP_SETTLE_TIMEOUT_SECONDS", 3)
    monkeypatch.setattr(sanity, "_HAMMERDB_OLTP_SETTLE_POLL_SECONDS", 1)
    clock = [0.0]
    monkeypatch.setattr(sanity.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        sanity.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    calls = []

    def collect(**kwargs):
        assert kwargs["skip_audit_refresh"] is True
        assert kwargs["status_only"] is True
        directory = kwargs["out_dir"]
        directory.mkdir(parents=True)
        calls.append(directory)
        for name, backend in (("linux", "postgres"), ("windows", "mssql")):
            count = 10 if frozen and name == "linux" else 10 + len(calls)
            payload = {
                "database_backend": backend,
                "collected_at_utc": f"2026-12-10T12:00:0{len(calls)}Z",
                "audit": {
                    "record_count": 2,
                    "last_committed_at": "2026-12-10T12:00:00Z",
                },
                "storage": {"dual_disk": True},
                "tpcc": {
                    "warehouse": 1,
                    "district": 10,
                    "customer": 30000,
                    "item": 100000,
                    "stock": 100000,
                    "orders": count,
                    "history": count,
                    "new_order": count,
                    "order_line": count,
                },
            }
            (directory / f"{name}.db-snapshot.json").write_text(json.dumps(payload))
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(sanity, "collect_db_snapshot", collect)
    if frozen:
        with pytest.raises(
            pytest.fail.Exception, match=r"linux .*orders:.*must increase"
        ):
            sanity._wait_until_hammerdb_oltp_ready(tmp_path / "samples")
    else:
        sanity._wait_until_hammerdb_oltp_ready(tmp_path / "samples")
        assert len(calls) == 2
    assert len(calls) >= 2
