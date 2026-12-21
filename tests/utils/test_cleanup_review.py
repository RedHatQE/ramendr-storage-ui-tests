"""Cleanup review regressions; every oc invocation uses a local fake."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
CLEANUP = ROOT / "scripts/cleanup-gitops-vms-non-primary.sh"
FUNCTIONS = (
    CLEANUP.read_text()
    .split("get_cluster_kubeconfig() {", 1)[1]
    .split("# Run main function", 1)[0]
)
FUNCTIONS = "get_cluster_kubeconfig() {" + FUNCTIONS


PV_TRANSPORT_STUB = r"""
cleanup_selected_pv_instances() {
  local names pv remaining
  names=$(printf '%s\n' "$1" | python3 -c 'import json,sys; print("\n".join(json.loads(line)["name"] for line in sys.stdin if line.strip()))')
  while IFS= read -r pv; do
    [[ -n "$pv" ]] || continue
    oc delete pv "$pv" --ignore-not-found --wait=false || return 1
  done <<< "$names"
  remaining=$(oc get pv -o json | python3 -c 'import json,sys; print(sum(i["metadata"]["name"] in set(sys.argv[1].splitlines()) for i in json.load(sys.stdin)["items"]))' "$names")
  [[ "$remaining" -eq 0 ]]
}
"""


@pytest.fixture
def shell(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"pvcs": [], "pvs": [], "calls": []}))
    fake = tmp_path / "oc"
    fake.write_text(
        "#!"
        + sys.executable
        + "\n"
        + r"""
import json, os, sys
from pathlib import Path
p=Path(os.environ['FAKE_STATE']); s=json.loads(p.read_text())
a=[x for x in sys.argv[1:] if not x.startswith('--kubeconfig=')]
s['calls'].append(a)
def done(data=None, code=0):
    p.write_text(json.dumps(s))
    if data is not None: print(json.dumps(data) if not isinstance(data,str) else data)
    sys.exit(code)
if a[:2] == ['get','placementdecision']: done(s.get('primary','ocp-primary'))
if a[:2] == ['get','drplacementcontrol']: done('test-policy')
if a[:2] == ['get','drpolicy']: done('ocp-primary ocp-secondary')
if a[:2] == ['get','namespace']:
    done('namespace/gitops-vms' if s.get('namespace','present')=='present' else '',
         1 if s.get('namespace')=='unavailable' else 0)
if a[:2] in (['get','managedclusters'],['get','managedcluster']): done('ok')
if a[:2] == ['get','pvc']:
    if '-o' in a and a[a.index('-o')+1]=='json':
        failures=s.get('pvc_read_failures',0)
        if failures:
            s['pvc_read_failures']=failures-1; done(code=1)
        done({'items':s['pvcs']})
    done('2026-12-13T00:00:00Z')
if a[:2] == ['get','pv']:
    if s.get('pv_read_failure'): done(code=1)
    done({'items':s['pvs']})
if a[:2] == ['delete','pvc']:
    if not s.get('keep_pvc'): s['pvcs']=[x for x in s['pvcs'] if x['metadata']['name']!=a[2]]
    done()
if a[:2] == ['label','pv']:
    for x in s['pvs']:
        if x['metadata']['name']==a[2]:
            labels=x['metadata'].setdefault('labels',{})
            for arg in a[3:]:
                if '=' in arg and not arg.startswith('--'):
                    key,value=arg.split('=',1); labels[key]=value
    done()
if a[:2] == ['delete','pv']:
    if not s.get('keep_pv'): s['pvs']=[x for x in s['pvs'] if x['metadata']['name']!=a[2]]
    done()
if a[:1] == ['patch']: done()
done('unexpected fake oc invocation',97)
"""
    )
    fake.chmod(0o755)
    env = {
        "PATH": str(tmp_path) + os.pathsep + os.environ.get("PATH", os.defpath),
        "FAKE_STATE": str(state),
        "TEST_DIR": str(tmp_path),
        "TEST_REPO_ROOT": str(ROOT),
    }
    prelude = r"""
set -euo pipefail
KUBECONFIG=unused VM_NAMESPACE=gitops-vms NON_PRIMARY_CLUSTER=ocp-secondary
RED='' GREEN='' YELLOW='' NC=''
WORK_DIR="$TEST_DIR" SKIP_PVCS=1 CLEANUP_STUCK_PVCS=0 LIST_STUCK_PVCS=0 AUTO_CONFIRM=yes
sleep() { :; }
"""

    def run(body):
        return subprocess.run(
            ["bash", "-c", prelude + FUNCTIONS + PV_TRANSPORT_STUB + "\n" + body],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    return state, run, env


@pytest.mark.parametrize(
    "args,valid",
    [
        ("--cleanup-stuck-pvcs", False),
        ("--skip-pvcs --cleanup-stuck-pvcs", True),
        ("--cleanup-vrg dr", False),
        ("--skip-pvcs --cleanup-vrg dr", False),
        ("--skip-pvcs --cleanup-vrg dr --expected-cluster ocp-primary", True),
    ],
)
def test_stuck_option_is_validated_before_cluster_access(shell, args, valid):
    state, _, env = shell
    prefix = CLEANUP.read_text().split("# shellcheck source=lib/drpc-guards.sh", 1)[0]
    r = subprocess.run(
        ["bash", "-c", prefix + "\nexit 0", "test", *args.split()],
        env=env,
        text=True,
        capture_output=True,
    )
    assert (r.returncode == 0) is valid
    assert json.loads(state.read_text())["calls"] == []


@pytest.mark.parametrize("namespace,valid", [("absent", True), ("unavailable", False)])
@pytest.mark.parametrize("list_mode", [0, 1])
def test_namespace_read_must_confirm_absence(shell, namespace, valid, list_mode):
    state, run, _ = shell
    s = json.loads(state.read_text())
    s["namespace"] = namespace
    state.write_text(json.dumps(s))
    r = run(f"get_cluster_kubeconfig() {{ :; }}\nLIST_STUCK_PVCS={list_mode}\nmain")
    assert (r.returncode == 0) is valid, r.stderr
    assert not any(
        c[0] in ("delete", "patch") for c in json.loads(state.read_text())["calls"]
    )


@pytest.mark.parametrize("failures,valid", [(0, True), (1, True), (20, False)])
def test_pvc_read_failure_never_counts_as_verified_deletion(shell, failures, valid):
    state, run, _ = shell
    s = json.loads(state.read_text())
    s.update(pvc_read_failures=failures)
    state.write_text(json.dumps(s))
    r = run("delete_named_pvcs test claim && cleanup_pvs_for_claims claim")
    assert (r.returncode == 0) is valid, r.stderr
    if not valid:
        assert not any(
            c[:2] == ["get", "pv"] for c in json.loads(state.read_text())["calls"]
        )


def _pv(name, claim, marked=False, *, uid=None, phase="Released"):
    uid = uid or f"{claim}-uid"
    return {
        "metadata": {
            "name": name,
            "uid": name + "-uid",
            "resourceVersion": "1",
            "labels": {
                "ramendr.openshift.io/cleanup-selected": "true",
                "ramendr.openshift.io/cleanup-claim-uid": uid,
            }
            if marked
            else {},
        },
        "spec": {
            "persistentVolumeReclaimPolicy": "Retain",
            "claimRef": {"namespace": "gitops-vms", "name": claim, "uid": uid},
        },
        "status": {"phase": phase},
    }


def test_retain_pv_cleanup_failure_is_retryable_after_pvc_disappears(shell):
    state, run, _ = shell
    s = json.loads(state.read_text())
    s.update(
        pvcs=[
            {"metadata": {"name": "claim", "uid": "claim-uid"}},
            {"metadata": {"name": "live", "uid": "live-uid"}},
        ],
        pvs=[
            _pv("selected", "claim"),
            _pv("replica", "other"),
            _pv("still-bound", "live", True),
        ],
        keep_pv=True,
    )
    state.write_text(json.dumps(s))
    r = run(
        "mark_pvs_for_cleanup claim && cleanup_unmanaged_pvcs claim && cleanup_pvs_for_claims claim"
    )
    assert r.returncode != 0
    s = json.loads(state.read_text())
    assert [p["metadata"]["name"] for p in s["pvcs"]] == ["live"]
    assert (
        s["pvs"][0]["metadata"]["labels"]["ramendr.openshift.io/cleanup-selected"]
        == "true"
    )
    s["keep_pv"] = False
    state.write_text(json.dumps(s))
    r = run('cleanup_pvs_for_claims ""')
    assert r.returncode == 0, r.stderr
    assert [p["metadata"]["name"] for p in json.loads(state.read_text())["pvs"]] == [
        "replica",
        "still-bound",
    ]


@pytest.mark.parametrize("empty_namespace", [False, True])
def test_main_propagates_selected_orphan_failure(shell, empty_namespace):
    _, run, _ = shell
    r = run(
        f"list_cluster_resources() {{ return {int(empty_namespace)}; }}\n"
        + r"""
get_cluster_kubeconfig() { :; }
cleanup_virt_launcher_pods() { :; }
list_pvc_claims_in_use() { :; }
list_unmanaged_pvcs() { :; }
cleanup_unmanaged_pvcs() { :; }
mark_pvs_for_cleanup() { :; }
cleanup_pvs_for_claims() { return 1; }
main
"""
    )
    assert r.returncode != 0
    if not empty_namespace:
        assert "selected orphan PV cleanup incomplete" in r.stderr


def test_post_dr_stops_after_selected_pv_cleanup_failure(tmp_path):
    scripts = tmp_path / "scripts"
    dr = scripts / "dr-validation"
    dr.mkdir(parents=True)
    (dr / "post-dr-automation.sh").write_text(
        (ROOT / "scripts/dr-validation/post-dr-automation.sh").read_text()
    )
    (dr / "lib.sh").write_text(
        'REPO_ROOT="'
        + str(tmp_path)
        + '"\nlog() { :; }\nerr() { echo "$*" >&2; }\nensure_hub_kubeconfig() { :; }\nwait_for_primary_vms_healthy() { echo unexpected; }\n'
    )
    cleanup = scripts / "cleanup-gitops-vms-non-primary.sh"
    cleanup.write_text(
        '#!/bin/bash\n[[ "$*" == "--yes --skip-pvcs" ]] || exit 97\nexit 1\n'
    )
    cleanup.chmod(0o755)
    r = subprocess.run(
        ["bash", str(dr / "post-dr-automation.sh")],
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", os.defpath), "CLEANUP_STUCK_PVCS": "0"},
    )
    assert r.returncode != 0
    assert "selected orphan PVs remain" in r.stderr
    assert "unexpected" not in r.stdout


@pytest.mark.parametrize(
    "profile,validate", [("destroy", False), ("install", True), ("full", True)]
)
def test_redeploy_network_gate_skips_only_destroy(profile, validate):
    lines = (ROOT / "scripts/redeploy.sh").read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if '"$profile" != "destroy"' in line)
    gate = "\n".join(lines[start : start + 3])
    body = (
        f"profile={profile}\nmissing=0\nvalidate_install_config_networks() {{ echo CHECKED; return 1; }}\n"
        + gate
        + "\necho missing=$missing"
    )
    r = subprocess.run(["bash", "-c", body], text=True, capture_output=True)
    assert ("CHECKED" in r.stdout) is validate
    assert f"missing={int(validate)}" in r.stdout


@pytest.mark.parametrize(
    "mode",
    [[], ["--skip-pvcs", "--cleanup-stuck-pvcs"], ["--skip-pvcs", "--list-stuck-pvcs"]],
)
@pytest.mark.parametrize(
    "expected,success", [("ocp-secondary", True), ("ocp-primary", False)]
)
def test_discovery_must_match_expected_cluster_before_spoke_access(
    shell, mode, expected, success
):
    state, _, env = shell
    # Run real argument parsing and discovery, stopping before spoke access.
    prefix = CLEANUP.read_text().split(
        "# Function to get kubeconfig for a managed cluster", 1
    )[0]
    prefix = prefix.replace(
        'source "${REPO_ROOT}/scripts/lib/drpc-guards.sh"',
        "assert_safe_to_cleanup_non_primary() { :; }",
    )
    prefix = prefix.replace(
        'WORK_DIR="/tmp/edge-gitops-vms-cleanup"', 'WORK_DIR="$TEST_DIR"'
    )
    script = Path(env["TEST_DIR"]) / "discover.sh"
    script.write_text(prefix)
    result = subprocess.run(
        [
            "bash",
            str(script),
            "--force",
            "--yes",
            *mode,
            "--expected-cluster",
            expected,
            expected,
        ],
        text=True,
        capture_output=True,
        check=False,
        env={**env, "KUBECONFIG": "unused"},
    )
    assert (result.returncode == 0) is success, result.stderr
    if not success:
        assert "differs from expected" in result.stderr
    # Even the positional fallback cannot override a different discovered target.
    calls = json.loads(state.read_text())["calls"]
    assert all(
        c[0] == "get"
        and c[1]
        in {"managedclusters", "placementdecision", "drplacementcontrol", "drpolicy"}
        for c in calls
    )


@pytest.mark.parametrize("claims", ["", "claim"])
@pytest.mark.parametrize(
    "case",
    [
        "matching",
        "rebound",
        "legacy",
        "no-ref-uid",
        "bound",
        "pending",
        "failed",
        "empty-phase",
        "live",
    ],
)
def test_selected_pv_requires_matching_uid_and_released_phase(shell, claims, case):
    state, run, _ = shell
    pv = _pv("selected", "claim", True)
    data = json.loads(state.read_text())
    if case == "rebound":
        pv["spec"]["claimRef"]["uid"] = "replacement-claim-uid"
    elif case == "legacy":
        pv["metadata"]["labels"].pop("ramendr.openshift.io/cleanup-claim-uid")
    elif case == "no-ref-uid":
        pv["spec"]["claimRef"].pop("uid")
    elif case in {"bound", "pending", "failed", "empty-phase"}:
        pv["status"]["phase"] = {
            "bound": "Bound",
            "pending": "Pending",
            "failed": "Failed",
            "empty-phase": "",
        }[case]
    elif case == "live":
        data["pvcs"] = [{"metadata": {"name": "claim", "uid": "new-claim-uid"}}]
    data["pvs"] = [pv]
    state.write_text(json.dumps(data))
    result = run(f'cleanup_pvs_for_claims "{claims}"')
    assert (result.returncode == 0) is (case not in {"bound", "pending"}), result.stderr
    if case in {"bound", "pending"}:
        assert "cleanup deferred" in result.stderr
    data = json.loads(state.read_text())
    deleted = case in {"matching", "failed", "empty-phase"}
    assert (data["pvs"] == []) is deleted
    assert any(c[:2] == ["delete", "pv"] for c in data["calls"]) is deleted


def test_mark_uses_live_claim_uid_and_skips_older_pvs_with_reused_name(shell):
    state, run, _ = shell
    data = json.loads(state.read_text())
    data["pvcs"] = [{"metadata": {"name": "claim", "uid": "new-uid"}}]
    data["pvs"] = [
        _pv("old", "claim", uid="old-uid"),
        _pv("current", "claim", uid="new-uid", phase="Bound"),
    ]
    state.write_text(json.dumps(data))
    result = run("mark_pvs_for_cleanup claim")
    assert result.returncode == 0, result.stderr
    pvs = json.loads(state.read_text())["pvs"]
    assert pvs[0]["metadata"]["labels"] == {}
    assert (
        pvs[1]["metadata"]["labels"]["ramendr.openshift.io/cleanup-claim-uid"]
        == "new-uid"
    )


def test_mark_fails_without_verified_live_claim_uid(shell):
    state, run, _ = shell
    data = json.loads(state.read_text())
    data["pvcs"] = [{"metadata": {"name": "claim"}}]
    data["pvs"] = [_pv("old", "claim")]
    state.write_text(json.dumps(data))
    result = run("mark_pvs_for_cleanup claim")
    assert result.returncode != 0
    assert not any(
        c[0] in {"label", "delete", "patch"}
        for c in json.loads(state.read_text())["calls"]
    )


def test_deferred_pv_cleanup_requires_retry_after_release(shell):
    state, run, _ = shell
    data = json.loads(state.read_text())
    data["pvs"] = [_pv("selected", "claim", True, phase="Bound")]
    state.write_text(json.dumps(data))
    result = run('cleanup_pvs_for_claims ""')
    assert result.returncode != 0 and "cleanup deferred" in result.stderr
    data = json.loads(state.read_text())
    assert not any(c[:2] == ["delete", "pv"] for c in data["calls"])
    data["pvs"][0]["status"]["phase"] = "Released"
    state.write_text(json.dumps(data))
    assert run('cleanup_pvs_for_claims ""').returncode == 0
    assert json.loads(state.read_text())["pvs"] == []


def test_stuck_classification_keeps_snapshot_identity(shell):
    state, run, _ = shell
    data = json.loads(state.read_text())
    data["pvcs"] = [
        {
            "metadata": {
                "name": "claim",
                "uid": "classified-uid",
                "resourceVersion": "7",
                "deletionTimestamp": "now",
            }
        }
    ]
    state.write_text(json.dumps(data))
    result = run('list_stuck_pvcs "" "" identities')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "name": "claim",
        "uid": "classified-uid",
        "resourceVersion": "7",
    }


@pytest.mark.parametrize("exit_code", [0, 17])
def test_concurrent_invocations_keep_credentials_private(tmp_path, exit_code):
    # Exercise the production initialization and kubeconfig acquisition, with two
    # hubs returning different dummy credentials for the same spoke name.
    prefix = CLEANUP.read_text().split("# Main execution starts here", 1)[0]
    prefix = prefix.replace('source "${REPO_ROOT}/scripts/lib/drpc-guards.sh"', ":")
    acquire = FUNCTIONS.split("# Function to list VM-related resources", 1)[0]
    script = tmp_path / "acquire.sh"
    script.write_text(
        prefix
        + acquire
        + """
get_cluster_kubeconfig ocp-secondary >/dev/null
printf '%s\\n' "$KUBECONFIG"
read -r _
exit "${TEST_EXIT:-0}"
"""
    )
    fake = tmp_path / "oc"
    fake.write_text(
        "#!"
        + sys.executable
        + """
import base64, os, sys
from pathlib import Path
args=sys.argv[1:]
if args[:2] == ['get', 'secret']:
    print(base64.b64encode(os.environ['TEST_HUB'].encode()).decode())
else:
    path=next(a.split('=',1)[1] for a in args if a.startswith('--kubeconfig='))
    sys.exit(0 if Path(path).read_text().strip() == os.environ['TEST_HUB'] else 1)
"""
    )
    fake.chmod(0o755)
    processes = []
    try:
        paths = []
        for hub, mode in [
            ("environment-A", "--cleanup-stuck-pvcs"),
            ("environment-B", "--list-stuck-pvcs"),
        ]:
            env = {
                **os.environ,
                "PATH": str(tmp_path) + os.pathsep + os.defpath,
                "TEST_HUB": hub,
                "KUBECONFIG": "dummy-hub",
                "TEST_EXIT": str(exit_code),
            }
            process = subprocess.Popen(
                ["bash", str(script), "--skip-pvcs", mode],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            processes.append(process)
            path = Path(process.stdout.readline().strip())
            assert path.is_file()
            paths.append(path)
        assert paths[0] != paths[1]
        for path, hub in zip(paths, ["environment-A", "environment-B"]):
            assert path.read_text().strip() == hub
            assert path.stat().st_mode & 0o777 == 0o400
            assert path.parent.stat().st_mode & 0o777 == 0o700
        for process in processes:
            _, stderr = process.communicate("go\n", timeout=5)
            assert process.returncode == exit_code, stderr
        assert all(not path.parent.exists() for path in paths)
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate()


@pytest.mark.parametrize("namespace", ["absent", "present"])
@pytest.mark.parametrize(
    "answer,authorized", [("no", False), ("yes", True), ("eof", False)]
)
def test_interactive_resume_requires_current_confirmation(
    shell, namespace, answer, authorized
):
    state, run, _ = shell
    data = json.loads(state.read_text())
    data["namespace"] = namespace
    data["pvs"] = [_pv("selected", "claim", True)]
    state.write_text(json.dumps(data))
    input_redirect = "</dev/null" if answer == "eof" else f'<<< "{answer}"'
    result = run(
        """get_cluster_kubeconfig() { :; }
list_cluster_resources() { return 1; }
AUTO_CONFIRM=no
main """
        + input_redirect
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(state.read_text())
    assert any(c[:2] == ["delete", "pv"] for c in data["calls"]) is authorized
    if not authorized:
        assert data["pvs"][0]["metadata"]["name"] == "selected"
        assert "Deletion cancelled" in result.stdout


def test_scoped_mode_bypasses_namespace_wide_teardown(shell):
    state, run, _ = shell
    result = run("""
REPO_ROOT="$TEST_REPO_ROOT"
DRPC_NAMESPACE=openshift-dr-ops
RECOVERY_VRG=drpc
get_cluster_kubeconfig() { :; }
list_cluster_resources() { echo UNSCOPED_LIST >&2; return 1; }
delete_resources() { echo UNSCOPED_DELETE >&2; return 1; }
cleanup_gitops_pvs() { echo UNSCOPED_PVS >&2; return 1; }
python3() {
  if [[ "$1" == "$REPO_ROOT/scripts/lib/cleanup_claims.py" ]]; then
    echo "SCOPED_HELPER $*"
  else
    command python3 "$@"
  fi
}
main
""")
    assert result.returncode == 0, result.stderr
    assert "SCOPED_HELPER" in result.stdout and "--recover-vrg drpc" in result.stdout
    assert "UNSCOPED" not in result.stderr
    assert not any(
        c[0] in {"delete", "patch", "label"}
        for c in json.loads(state.read_text())["calls"]
    )
