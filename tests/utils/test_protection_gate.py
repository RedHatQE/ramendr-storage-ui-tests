"""Exercise the gate with disposable oc/aws commands, without cluster access."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

GATE = Path(__file__).resolve().parents[2] / "scripts/dr-validation/protection-gate.sh"
MOCK = r"""#!/usr/bin/env python3
import base64, json, os, pathlib, sys
root = pathlib.Path(os.environ["MOCK_ROOT"])
args = sys.argv[1:]
with (root / "calls").open("a") as f:
    f.write(pathlib.Path(sys.argv[0]).name + " " + " ".join(args) + "\n")
mode = os.environ.get("MOCK_MODE", "ok")
if pathlib.Path(sys.argv[0]).name == "aws":
    if "delete-object" in args and mode == "delete-error":
        sys.exit(255)
    if "head-object" in args:
        if mode == "secondary-error" and "ocp-secondary" in args:
            sys.exit(255)
        if mode in ("lookup-error", "missing"):
            print("An error occurred (404) when calling the HeadObject operation: Not Found" if mode == "missing" else "endpoint unavailable", file=sys.stderr)
            sys.exit(254 if mode == "missing" else 255)
    sys.exit(0)
if "delete" in args:
    assert (root / "backup/pending-vgrc").read_text().strip() == "old-vgrc"
    assert "--all" not in args and "our-vgr" in args
    (root / "replaced").touch()
    sys.exit(0)
if "drpc" in args:
    print("Deployed||True|2026-12-28T00:00:00Z" if (root / "replaced").exists() else "Deployed||False|")
elif "ramen-hub-operator-config" in args:
    if mode == "bad-config":
        print("{broken yaml")
    else:
        profiles = [{"s3ProfileName": f"s3profile-{c}-ocs-storagecluster", "s3Bucket": c, "s3CompatibleEndpoint": "https://s3.example", "s3SecretRef": {"name": "s3-secret"}} for c in ("ocp-primary", "ocp-secondary")]
        if mode == "missing-profile":
            profiles.pop()
        if mode == "bad-profile":
            profiles[1].pop("s3Bucket")
        print(json.dumps({"s3StoreProfiles": profiles}))
elif "default-ingress-cert" in args:
    print("test CA")
elif "secret" in args:
    print(base64.b64encode(b"test-credential").decode())
elif "pvc" in args:
    if mode == "pvc-error":
        sys.exit(1)
    if "--no-headers" in args:
        print("our-claim Bound pv 10Gi RWO storage 1d")
    else:
        print(json.dumps({"items": [{"metadata": {"name": "our-claim", "labels": {"volumegroupreplication-owner": "our-vgr"}}, "status": {"phase": "Bound"}}]}))
elif "volumereplicationgroup" in args:
    print(json.dumps({"status": {"protectedPVCs": [{"name": "foreign-claim" if mode == "foreign-group" else "our-claim", "namespace": "gitops-vms"}]}}))
elif "volumegroupreplicationcontent" in args:
    print(json.dumps({"items": [{"metadata": {"name": "old-vgrc"}, "spec": {"volumeGroupReplicationRef": {"name": "our-vgr", "namespace": "gitops-vms", "uid": "original"}}}]}))
elif "volumegroupreplication" in args:
    if "our-vgr" in args:
        print("new-vgrc")
    elif "json" in args:
        print(json.dumps({"items": [{"metadata": {"name": "our-vgr", "namespace": "gitops-vms", "uid": "original"}, "status": {"message": 'PersistentVolume "" not found'}}, {"metadata": {"name": "unrelated-vgr"}, "status": {}}]}))
    else:
        print('PersistentVolume "" not found')
else:
    raise RuntimeError(args)
"""


@pytest.fixture
def gate(tmp_path):
    for name in ("oc", "aws"):
        path = tmp_path / name
        path.write_text(
            MOCK.replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1)
        )
        path.chmod(0o755)
    sleeper = tmp_path / "sleep"
    sleeper.write_text("#!/bin/sh\nexit 0\n")
    sleeper.chmod(0o755)
    (tmp_path / "calls").touch()
    for cluster in ("hub", "primary", "secondary"):
        auth = tmp_path / cluster / "auth"
        auth.mkdir(parents=True)
        (auth / "kubeconfig").touch()
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{Path(sys.executable).parent}:{os.environ['PATH']}",
        "MOCK_ROOT": str(tmp_path),
        "HUB_INSTALL_DIR": str(tmp_path / "hub"),
        "PRIMARY_INSTALL_DIR": str(tmp_path / "primary"),
        "SECONDARY_INSTALL_DIR": str(tmp_path / "secondary"),
        "BACKUP_DIR": str(tmp_path / "backup"),
        "DRPC_NAME": "gitops-vm-protection",
        "DRPC_NAMESPACE": "openshift-dr-ops",
        "VM_NAMESPACE": "gitops-vms",
        "GATE_WAIT_SECONDS": "60",
        "GATE_REMEDY_AFTER_SECONDS": "0",
    }

    def run(mode="ok", check_only=False):
        result = subprocess.run(
            ["bash", str(GATE), *(["--check-only"] if check_only else [])],
            env={**env, "MOCK_MODE": mode},
            capture_output=True,
            text=True,
            timeout=10,
        )
        calls = (tmp_path / "calls").read_text()
        return result, calls

    return tmp_path, run


def test_gate_deletes_only_the_scoped_vgr_and_cleans_both_stores(gate):
    root, run = gate
    result, calls = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.count("aws s3api delete-object") == 2
    assert not (root / "backup/pending-vgrc").exists()


@pytest.mark.parametrize(
    "mode",
    ["pvc-error", "bad-config", "bad-profile", "missing-profile", "foreign-group"],
)
def test_unavailable_or_invalid_evidence_prevents_vgr_deletion(gate, mode):
    root, run = gate
    result, calls = run(mode)
    assert result.returncode == 1
    assert " delete " not in calls
    assert not (root / "replaced").exists()


@pytest.mark.parametrize("mode", ["lookup-error", "secondary-error", "delete-error"])
def test_pending_cleanup_resumes_before_healthy_shortcut(gate, mode):
    root, run = gate
    result, calls = run(mode)
    assert result.returncode == 1
    if mode == "lookup-error":
        assert "aws s3api delete-object" not in calls
    assert (root / "backup/pending-vgrc").read_text().strip() == "old-vgrc"
    assert (root / "replaced").exists()
    result, calls = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.count(" delete volumegroupreplication ") == 1
    assert calls.count("aws s3api delete-object") == (
        2 if mode == "lookup-error" else 3
    )
    assert not (root / "backup/pending-vgrc").exists()


def test_only_confirmed_missing_s3_objects_are_accepted(gate):
    root, run = gate
    result, calls = run("missing")
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.count("aws s3api head-object") == 2
    assert "aws s3api delete-object" not in calls
    assert not (root / "backup/pending-vgrc").exists()


def test_check_only_keeps_pending_cleanup_and_blocks_success(gate):
    root, run = gate
    backup = root / "backup"
    backup.mkdir()
    (backup / "pending-vgrc").write_text("old-vgrc\n")
    (root / "replaced").touch()
    result, calls = run(check_only=True)
    assert result.returncode == 1
    assert (backup / "pending-vgrc").exists()
    assert "aws " not in calls


def test_check_only_reports_target_without_mutations(gate):
    root, run = gate
    result, calls = run(check_only=True)
    assert result.returncode == 2, result.stdout + result.stderr
    assert " delete " not in calls and "aws " not in calls
    assert not (root / "backup").exists()
