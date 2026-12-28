"""Exercise the gate with disposable oc/aws commands, without cluster access."""

import json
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
    if "get-object" in args and mode == "replacement-regresses":
        (root / "replaced").unlink()
    if "delete-object" in args and mode == "delete-error":
        sys.exit(255)
    if "head-object" in args:
        if mode == "secondary-error" and "ocp-secondary" in args:
            sys.exit(255)
        if mode in ("lookup-error", "missing"):
            print("An error occurred (404) when calling the HeadObject operation: Not Found" if mode == "missing" else "endpoint unavailable", file=sys.stderr)
            sys.exit(254 if mode == "missing" else 255)
    sys.exit(0)
if "proxy" in args:
    import http.server, socketserver, subprocess
    socket_path = next(a.split("=", 1)[1] for a in args if a.startswith("--unix-socket="))
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            if self.path == "/apis/replication.storage.openshift.io":
                self.wfile.write(json.dumps({"preferredVersion": {"groupVersion": "replication.storage.openshift.io/v1alpha1"}}).encode())
            else:
                # The DELETE waiter sees the old instance disappear. Subsequent
                # gate reads independently exercise replacement validation.
                self.wfile.write(b'{"metadata": {"uid": "replacement"}}')
        def do_DELETE(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert body["preconditions"] == {"uid": "original"}
            if mode == "delete-race":
                (root / "replaced").touch()
                code = 409
            else:
                code = 200 if subprocess.call([sys.executable, sys.argv[0], "delete", "volumegroupreplication", "our-vgr"]) == 0 else 500
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b"{}")
    with socketserver.UnixStreamServer(socket_path, Handler) as server:
        server.serve_forever()
    sys.exit(0)
if "delete" in args:
    state = json.loads((root / "backup/pending-vgrc").read_text())
    assert (state["old_vgrc"], state["vgr_name"], state["vgr_uid"], state["phase"]) == ("old-vgrc", "our-vgr", "original", "delete-pending")
    assert "--all" not in args and "our-vgr" in args
    if mode == "vgr-delete-error":
        sys.exit(1)
    (root / "replaced").touch()
    sys.exit(0)
if "drpc" in args:
    print("Deployed||True|2026-12-28T00:00:00Z" if (root / "replaced").exists() or (root / "healthy").exists() else "Deployed||False|")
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
        replaced = (root / "replaced").exists()
        if mode == "replacement-read-error":
            sys.exit(1)
        if mode == "replacement-missing":
            sys.exit(0)
        uid = "replacement" if replaced and mode != "same-uid-new-content" else "original"
        content = "new-vgrc" if replaced and mode != "replacement-old-content" else "old-vgrc"
        print(json.dumps({"metadata": {"name": "our-vgr", "namespace": "gitops-vms", "uid": uid}, "spec": {"volumeGroupReplicationContentName": content}}))
    elif "json" in args:
        print(json.dumps({"items": [{"metadata": {"name": "our-vgr", "namespace": "gitops-vms", "uid": "original"}, "status": {"message": 'PersistentVolume "" not found'}}, {"metadata": {"name": "unrelated-vgr"}, "status": {}}]}))
    else:
        print('PersistentVolume "" not found')
else:
    raise RuntimeError(args)
"""


def _marker(phase="delete-pending"):
    return {
        "vgr_name": "our-vgr",
        "vgr_uid": "original",
        "old_vgrc": "old-vgrc",
        "namespace": "gitops-vms",
        "drpc": "gitops-vm-protection",
        "drpc_namespace": "openshift-dr-ops",
        "phase": phase,
    }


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
    marker = json.loads((root / "backup/pending-vgrc").read_text())
    assert marker["old_vgrc"] == "old-vgrc" and marker["phase"] == "s3-pending"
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
    (backup / "pending-vgrc").write_text(json.dumps(_marker()))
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


def test_delete_failure_preserves_identity_and_resumes_unstarted_delete(gate):
    root, run = gate
    result, calls = run("vgr-delete-error")
    assert result.returncode == 1
    path = root / "backup/pending-vgrc"
    assert json.loads(path.read_text()) == _marker()
    assert "aws " not in calls
    # Even a Protected DRPC cannot authorize S3 deletion while the old UID lives.
    (root / "healthy").touch()
    result, calls = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert not path.exists()
    assert calls.count(" delete volumegroupreplication ") == 2
    assert calls.count("aws s3api delete-object") == 2


@pytest.mark.parametrize(
    "phase", ["delete-pending", "replacement-pending", "s3-pending"]
)
@pytest.mark.parametrize(
    "mode",
    [
        "replacement-old-content",
        "replacement-missing",
        "replacement-read-error",
        "same-uid-new-content",
    ],
)
def test_resume_requires_both_old_uid_gone_and_different_vgrc(gate, phase, mode):
    root, run = gate
    backup = root / "backup"
    backup.mkdir()
    marker = _marker(phase)
    path = backup / "pending-vgrc"
    path.write_text(json.dumps(marker))
    (root / "replaced").touch()
    result, calls = run(mode)
    assert result.returncode == 1
    saved = json.loads(path.read_text())
    assert {k: v for k, v in saved.items() if k != "phase"} == {
        k: v for k, v in marker.items() if k != "phase"
    }
    assert "aws " not in calls
    assert " delete " not in calls
    # A later retry succeeds only after a verifiable replacement appears.
    result, calls = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.count("aws s3api delete-object") == 2
    assert not path.exists()


def test_legacy_name_only_marker_blocks_unverified_cleanup(gate):
    root, run = gate
    backup = root / "backup"
    backup.mkdir()
    path = backup / "pending-vgrc"
    path.write_text("old-vgrc\n")
    (root / "replaced").touch()
    result, calls = run()
    assert result.returncode == 1
    assert "verify recovery manually" in result.stdout
    assert path.read_text() == "old-vgrc\n"
    assert "aws " not in calls


@pytest.mark.parametrize(
    "mode", ["replacement-missing", "same-uid-new-content", "replacement-old-content"]
)
def test_replacement_timeout_keeps_phase_and_never_deletes_s3(gate, mode):
    root, run = gate
    result, calls = run(mode)
    assert result.returncode == 1, result.stdout + result.stderr
    marker_path = root / "backup/pending-vgrc"
    assert json.loads(marker_path.read_text()) == _marker("replacement-pending")
    assert "aws " not in calls
    result, calls = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.count(" delete volumegroupreplication ") == 1
    assert not marker_path.exists()


def test_rechecks_replacement_immediately_before_s3_deletion(gate):
    root, run = gate
    result, calls = run("replacement-regresses")
    assert result.returncode == 1
    assert "aws s3api get-object" in calls
    assert "aws s3api delete-object" not in calls
    marker_path = root / "backup/pending-vgrc"
    assert json.loads(marker_path.read_text()) == _marker("s3-pending")
    (root / "replaced").touch()
    result, calls = run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker_path.exists()


def test_vgr_replacement_between_selection_and_delete_is_untouched(gate):
    root, run = gate
    result, calls = run("delete-race")
    assert result.returncode == 1
    assert (root / "replaced").exists()
    assert " delete volumegroupreplication " not in calls
    assert "aws s3api delete-object" not in calls
    assert json.loads((root / "backup/pending-vgrc").read_text()) == _marker()


@pytest.mark.parametrize("gate_result", [0, 1])
def test_redeploy_runs_bootstrap_and_status_even_when_protection_fails(gate_result):
    redeploy = (GATE.parents[1] / "redeploy.sh").read_text()
    function = redeploy.split("run_post_pattern_steps() {", 1)[1].split("\n}", 1)[0]
    script = """
wait_for_spoke_resilient_gitops() { return 0; }
fix_spoke_golden_images_on_all_spokes() { :; }
wait_for_convergence() { :; }
stabilize_windows_edge_vms() { :; }
run_protection_gate() { echo GATE; return "$1"; }
setup_dr_validation() { echo BOOTSTRAP; }
show_status() { echo STATUS; }
log() { :; }
""".replace('return "$1"', f"return {gate_result}")
    script += "run_post_pattern_steps() {" + function + "\n}\nrun_post_pattern_steps\n"
    result = subprocess.run(
        ["bash", "-ec", script],
        capture_output=True,
        text=True,
        env={**os.environ, "SKIP_DR_VALIDATION": "0"},
    )
    assert result.returncode == gate_result
    assert result.stdout.splitlines() == ["GATE", "BOOTSTRAP", "STATUS"]
