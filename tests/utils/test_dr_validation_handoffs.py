"""A missing release/threshold must not become unattended validation success."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "scripts/dr-validation/lib.sh"


@pytest.mark.parametrize(
    "progression,released",
    [
        ("Completed", True),
        ("WaitOnUserToCleanUp", False),
        ("", False),
        ("unreadable", False),
    ],
)
def test_release_wait_distinguishes_remaining_obligation(progression, released):
    state = (
        {"status": {"phase": "FailedOver", "progression": progression}}
        if progression
        else {}
    )
    env = {
        **os.environ,
        "TEST_STATUS": json.dumps(state) if progression != "unreadable" else "503",
    }
    result = subprocess.run(
        [
            "bash",
            "-c",
            """source "$1"
oc() { printf '%s' "$TEST_STATUS"; }
POST_DR_RELEASE_TIMEOUT_SECONDS=0
wait_for_dr_cleanup_release
""",
            "test",
            str(LIB),
        ],
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode == (0 if released else 2)
    if not released:
        assert "Operator action required" in result.stderr


@pytest.mark.parametrize("validation_exit", [0, 2])
@pytest.mark.parametrize("release", [0, 2])
def test_post_dr_wrapper_stops_before_vm_wait_and_validation_when_unreleased(
    tmp_path, release, validation_exit
):
    dr = tmp_path / "scripts/dr-validation"
    dr.mkdir(parents=True)
    shutil.copy(ROOT / "scripts/dr-validation/post-dr-automation.sh", dr)
    (
        dr / "lib.sh"
    ).write_text("""REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DR_VALIDATION_MODE=timestamp
log() { echo "$*"; }
err() { echo "$*" >&2; }
ensure_hub_kubeconfig() { :; }
wait_for_dr_cleanup_release() { return "$TEST_RELEASE"; }
wait_for_primary_vms_healthy() { echo VM_WAIT; }
""")
    cleanup = tmp_path / "scripts/cleanup-gitops-vms-non-primary.sh"
    cleanup.write_text("#!/bin/bash\nexit 0\n")
    cleanup.chmod(0o755)
    check = dr / "check-after-dr.sh"
    check.write_text('#!/bin/bash\necho VALIDATION\nexit "$TEST_VALIDATION_EXIT"\n')
    check.chmod(0o755)
    result = subprocess.run(
        ["bash", str(dr / "post-dr-automation.sh")],
        env={
            **os.environ,
            "TEST_RELEASE": str(release),
            "TEST_VALIDATION_EXIT": str(validation_exit),
            "CLEANUP_STUCK_PVCS": "0",
        },
        text=True,
        capture_output=True,
    )
    assert result.returncode == (release or validation_exit)
    assert ("VM_WAIT" in result.stdout) is (release == 0)
    assert ("VALIDATION" in result.stdout) is (release == 0)
    if release:
        assert "explicit operator decision" in result.stderr


@pytest.mark.parametrize("mode", ["timestamp", "hammerdb"])
@pytest.mark.parametrize(
    "case,expected,verified",
    [
        ("strict-policy", 1, True),
        ("known-policy", 0, True),
        ("missing-reference", 2, False),
        ("missing-interval", 2, False),
        ("lookup-error", 2, False),
        ("override", 0, True),
    ],
)
def test_wrappers_preserve_threshold_provenance_and_cannot_pass_fallback(
    tmp_path, mode, case, expected, verified
):
    dr = tmp_path / "scripts/dr-validation"
    dr.mkdir(parents=True)
    for name in ["lib.sh", "check-after-dr.sh", "check-after-dr-hammerdb.sh"]:
        shutil.copy(ROOT / "scripts/dr-validation" / name, dr)
    tools = tmp_path / "bin"
    tools.mkdir()
    fake_oc = tools / "oc"
    fake_oc.write_text(
        '#!/bin/bash\ncase "$2" in\ndrplacementcontrol) printf \'%s\' "$TEST_POLICY"; exit "${TEST_POLICY_EXIT:-0}";;\ndrpolicy) printf \'%s\' "$TEST_INTERVAL";;\nplacementdecision) echo ocp-secondary;;\nesac\n'
    )
    fake_oc.chmod(0o755)
    fake_python = tools / "python3"
    fake_python.write_text(
        "#!"
        + sys.executable
        + """
import json, os, sys
from pathlib import Path
if sys.argv[1:2] == ['-m']:
    output=Path(sys.argv[sys.argv.index('-o')+1])
    output.write_text(json.dumps({'estimated_rpo_seconds_upper_bound':200, 'missing_count':0}))
elif len(sys.argv) > 5 and sys.argv[1] == '-' and sys.argv[5].endswith('.validate.json'):
    Path(sys.argv[5]).write_text(json.dumps({'estimated_rpo_seconds_upper_bound':200, 'missing_count':0}))
else:
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
"""
    )
    fake_python.chmod(0o755)
    for name, suffix in [
        ("collect-logs-incluster.sh", "timestamps.log"),
        ("collect-db-snapshot-incluster.sh", "db-snapshot.json"),
    ]:
        collector = dr / name
        collector.write_text(
            f'#!/bin/bash\nmkdir -p "$1"\necho dummy > "$1/vm.{suffix}"\n'
        )
        collector.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("DR_VALIDATION_")}
    env.update(
        PATH=str(tools) + os.pathsep + os.defpath,
        DR_VALIDATION_MODE=mode,
        DR_VALIDATION_CUTOFF_UTC="2026-01-01T00:00:00Z",
        TEST_POLICY="" if case == "missing-reference" else "workload-policy",
        TEST_INTERVAL=""
        if case == "missing-interval"
        else "120s"
        if case == "strict-policy"
        else "300s",
        KUBECONFIG="dummy",
        TEST_POLICY_EXIT="1" if case == "lookup-error" else "0",
    )
    if case == "override":
        env["DR_VALIDATION_MAX_RPO_SECONDS"] = "200"
    result = subprocess.run(
        ["bash", str(dr / "check-after-dr.sh")], env=env, text=True, capture_output=True
    )
    assert result.returncode == expected, result.stdout + result.stderr
    artifacts = list((tmp_path / ".work").rglob("rpo-threshold.json"))
    assert len(artifacts) == 1
    threshold = json.loads(artifacts[0].read_text())
    assert threshold["verified"] is verified
    if not verified:
        assert threshold["source"] == "fallback"
        assert "INCONCLUSIVE" in result.stderr and "Overall: PASS" not in result.stdout
    else:
        assert threshold["source"] == ("override" if case == "override" else "drpolicy")
