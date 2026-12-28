"""UI sanity tests for the RamenDR ACM console.

Run after scripts/redeploy.sh completes (HammerDB TPC-C schema should be present;
this module starts OLTP writers after DRPC is Healthy and stops them on teardown).

Storage recovery can delete replicas: classified stuck-PVC deletion and the narrow
Ramen #2370 VRG-scoped recovery are enabled by default. Generic workload-gone
recovery requires RAMENDR_SANITY_ALLOW_FULL_WIPE=1 and the same ownership proof.
Neither path authorizes a namespace-wide wipe. Set
RAMENDR_SANITY_PRESERVE_REPLICAS=1 to disable all automatic replica deletion.

Usage:
    pytest tests/ui/sanity/test_sanity.py -m smoke

    # Default: full failover → relocate cycle (RAMENDR_SANITY_FORCE_FULL=1).
    # Resume/adaptive mode (skip steps when cluster is already post-DR):
    RAMENDR_SANITY_FORCE_FULL=0 pytest tests/ui/sanity/test_sanity.py -m smoke

After each DR phase (failover to secondary, relocate back to primary), the test
runs ./scripts/dr-validation/check-after-dr.sh (HammerDB PostgreSQL by default, or
legacy timestamp logs when DR_VALIDATION_MODE=timestamp).
Set RAMENDR_SANITY_SKIP_DR_VALIDATION=1 or SKIP_DR_VALIDATION=1 to skip that step.
The failover wait is DRPC-aware: once the UI reads FailedOver, the test keeps polling
the DRPC progression and runs the non-primary cleanup once as soon as Ramen reports
WaitOnUserToCleanUp (the source workload must be released before the target VMs can
start). If Ramen is still there RAMENDR_SANITY_STUCK_PVC_NO_PROGRESS_SECONDS (default
300) later without progress, the test rechecks stuck PVCs at a bounded interval
and makes at most one targeted attempt with --cleanup-stuck-pvcs. VRG-scoped storage recovery
is considered only after another unchanged window, for the narrow #2370 signature
or with RAMENDR_SANITY_ALLOW_FULL_WIPE=1. It gives up after
RAMENDR_SANITY_FAILOVER_CLEANUP_TIMEOUT_SECONDS (default 1800) with the progression and
source-VM list in the failure message.

Fast path: once the workload is gone, Ramen has deleted the source spoke's
VolumeGroupReplication/VolumeReplication objects and the demoted VRG reports
DataReady=False "All PVCs ... not ready" on two consecutive polls, the VRG-scoped
storage recovery (--cleanup-vrg) runs immediately instead of waiting for further
no-progress windows. It removes the old primary's DataVolumes/PVCs that Ramen needs
gone before a discovered app can leave WaitOnUserToCleanUp (as in DFBUGS-13393).

After a failover/relocate stalls with the workload already gone, the recovery wait
escalates once to cleanup-gitops-vms-non-primary.sh --skip-pvcs --cleanup-stuck-pvcs
when the non-primary spoke has no VMs/virt-launcher pods, the DRPC has shown no
progress for RAMENDR_SANITY_STUCK_PVC_NO_PROGRESS_SECONDS (default 300), and the
cleanup script classifies at least one PVC as stuck. Disable with
RAMENDR_SANITY_STUCK_PVC_FALLBACK=0. Set RAMENDR_SANITY_PRESERVE_REPLICAS=1 to
disable every automatic replica recovery and classified stuck-PVC deletion.
Default RTO hard limit is 1200s (20 min); override with RAMENDR_SANITY_MAX_RTO_SECONDS.
Warn when RTO exceeds 900s (RAMENDR_SANITY_RTO_WARN_SECONDS); fail only above the 20 min limit.
DR validation subprocess timeout defaults to 900s (RAMENDR_SANITY_DR_VALIDATION_TIMEOUT_SECONDS).
HammerDB OLTP settle retries until RAMENDR_SANITY_HAMMERDB_SETTLE_SECONDS (default 180);
audit freshness is RAMENDR_SANITY_HAMMERDB_FRESHNESS_MAX_AGE_SECONDS (default 60).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from config.settings import (
    BASE_URL,
    EXPECTED_EDGE_VM_COUNT,
    HUB_KUBECONFIG,
    HUB_PASSWORD,
    HUB_USERNAME,
    PRIMARY_KUBECONFIG,
    SECONDARY_KUBECONFIG,
)
from tests.utils.pattern_variant import has_vm_drpc, vm_drpolicy_name
from pages.dashboard_page import DashboardPage
from pages.drpc_page import DRPCPage
from pages.login_page import LoginPage
from reporting.jira_client import JiraClient
from reporting.jira_config import JiraReportingConfig, reporting_config_from_env
from reporting.jira_results import (
    build_jira_client,
    get_session_run_id,
    jira_test_case_result,
)
from tests.utils.dr_validation import (
    assert_all_hammerdb_snapshots_ready,
    collect_db_snapshot,
    drpolicy_interval_seconds,
    hammerdb_mode_active,
    start_hammerdb_load,
    stop_hammerdb_load,
)

_FORCE_FULL_SANITY = os.getenv("RAMENDR_SANITY_FORCE_FULL", "1").lower() not in {
    "0",
    "false",
    "no",
}

_SKIP_DR_TIMESTAMP_VALIDATION = (
    os.getenv("RAMENDR_SANITY_SKIP_DR_VALIDATION", "0").lower() in {"1", "true", "yes"}
    or os.getenv("SKIP_DR_VALIDATION", "0") == "1"
)

# DRPolicy that backs the gitops-vm-protection DRPC; its schedulingInterval is
# the expected RPO and is read from the cluster instead of being hardcoded.
_VM_DRPOLICY = vm_drpolicy_name()
_DRPOLICY_INTERVAL_SECONDS: float | None = None
_DRPOLICY_INTERVAL_FETCHED = False

_MAX_RTO_SECONDS = float(os.getenv("RAMENDR_SANITY_MAX_RTO_SECONDS", "1200"))
_RTO_WARN_SECONDS = float(os.getenv("RAMENDR_SANITY_RTO_WARN_SECONDS", "900"))
_DR_VALIDATION_TIMEOUT_SECONDS = float(
    os.getenv("RAMENDR_SANITY_DR_VALIDATION_TIMEOUT_SECONDS", "900")
)
_CLEANUP_TIMEOUT_SECONDS = float(
    os.getenv(
        "RAMENDR_SANITY_CLEANUP_TIMEOUT_SECONDS",
        os.getenv("RAMENDR_SANITY_DR_VALIDATION_TIMEOUT_SECONDS", "600"),
    )
)
# One switch gates every automatic full wipe and classified stuck-PVC deletion.
# The recovery script waits up to RAMENDR_RECOVERY_PVC_RELEASE_SECONDS (default 420)
# for Ramen to release the claims, so it needs more than the generic cleanup limit.
_RECOVERY_CLEANUP_TIMEOUT_SECONDS = (
    float(os.getenv("RAMENDR_RECOVERY_PVC_RELEASE_SECONDS", "420")) + 600
)
_PRESERVE_REPLICAS = os.getenv("RAMENDR_SANITY_PRESERVE_REPLICAS", "0").lower() in {
    "1",
    "true",
    "yes",
}


_ALLOW_FULL_WIPE = os.getenv("RAMENDR_SANITY_ALLOW_FULL_WIPE", "0").lower() in {
    "1",
    "true",
    "yes",
}


class _RetryableBackendReadError(Exception):
    """The hub status could not be read; a wait may retry within its deadline."""


class _ReleaseDeadlineExpired(Exception):
    """An operation exhausted its caller's release-wait budget."""


def _bounded_timeout(limit: float, deadline: float | None) -> float:
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _ReleaseDeadlineExpired("release deadline exhausted")
    return min(limit, remaining)


# One-shot escalation for PVCs left stuck on the failed-over-from spoke. Fires only
# when the workload is gone, the DRPC shows no progress for the configured window,
# and the cleanup script classifies a claim as stuck (see _StuckPvcFallback).
_STUCK_PVC_FALLBACK_ENABLED = os.getenv(
    "RAMENDR_SANITY_STUCK_PVC_FALLBACK", "1"
).lower() not in {"0", "false", "no"}
_STUCK_PVC_NO_PROGRESS_SECONDS = float(
    os.getenv("RAMENDR_SANITY_STUCK_PVC_NO_PROGRESS_SECONDS", "300")
)
# Minimum spacing between stuck-PVC classifications (each one runs the script).
_STUCK_PVC_EVAL_INTERVAL_SECONDS = 120.0
# How many edge VMs the test expects (2 Linux + 2 Windows; SSH on port 22).
_EXPECTED_VMS = int(os.getenv("RAMENDR_EXPECTED_VMS", str(EXPECTED_EDGE_VM_COUNT)))
# Hard timeout for the SSH-reachability polling that ends the RTO clock (default 30 min).
_SSH_RTO_TIMEOUT_SECONDS = float(os.getenv("RAMENDR_SSH_RTO_TIMEOUT_SECONDS", "1800"))
# Image used for the ephemeral in-cluster SSH-probe pod.  busybox ships nc and is tiny.
# Override with RAMENDR_PROBE_IMAGE if busybox is not available on your nodes.
_PROBE_IMAGE = os.getenv("RAMENDR_PROBE_IMAGE", "busybox")
# Probe pod sleep only needs to cover pod-ready wait + TCP polling inside _probe_ssh_via_pod.
_PROBE_POD_SLEEP_SECONDS = 900
# How long to wait for DRPC to reach Healthy after a failover/relocate (default 60 min).
# Ceph RBD mirroring must re-establish at least one sync after failover before
# DataProtected=True, which can take significantly longer than the DR operation itself.
_DRPC_HEALTHY_TIMEOUT_MS = int(
    float(os.getenv("RAMENDR_SANITY_DRPC_HEALTHY_TIMEOUT_SECONDS", "1800")) * 1000
)
_HAMMERDB_OLTP_SETTLE_TIMEOUT_SECONDS = float(
    os.getenv("RAMENDR_SANITY_HAMMERDB_SETTLE_SECONDS", "180")
)
_HAMMERDB_OLTP_SETTLE_POLL_SECONDS = float(
    os.getenv("RAMENDR_SANITY_HAMMERDB_SETTLE_POLL_SECONDS", "10")
)
# Freshness is independent of the settle deadline so raising the retry window
# does not silently accept older audit rows.
_HAMMERDB_OLTP_FRESHNESS_MAX_AGE_SECONDS = float(
    os.getenv("RAMENDR_SANITY_HAMMERDB_FRESHNESS_MAX_AGE_SECONDS", "60")
)
_hammerdb_oltp_started = False
_hammerdb_oltp_synced = False

#: Shown verbatim in every Jira Test Result's "Test function" line reported
#: from this module -- both DR scenarios (failover, relocate) are reported
#: from inside this one pytest test, regardless of which internal flow
#: (force-full or adaptive/resume) drives them.
_JIRA_TEST_FUNCTION = "tests/ui/sanity/test_sanity.py::test_sanity_disaster_recovery_ui"


def _jira_reporting_setup() -> tuple[JiraClient | None, JiraReportingConfig, str]:
    """Build the (client, config, run_id) shared by both DR scenarios reported
    from one ``test_sanity_disaster_recovery_ui`` invocation.

    Reporting is opt-in (``JIRA_REPORT_RESULTS=false`` by default), and
    dry-run is the default when enabled. Session versions are captured by
    ``build_jira_client`` before either DR scenario starts.
    ``run_id`` is resolved once per pytest *process* via
    ``get_session_run_id()`` (not just once per invocation) so that failover,
    relocate, and any marker-based smoke Test Results reported in the same
    ``pytest ...`` run all share one run id, even when ``$JIRA_RUN_ID``
    isn't set and a fallback must be generated.
    """
    config = reporting_config_from_env()
    client = build_jira_client(config)
    return client, config, get_session_run_id(config)


def _startup_precondition_scenario() -> str | None:
    """Use read-only backend state when startup failed before UI state was known."""
    try:
        config = reporting_config_from_env()
        if not (config.report_results and config.report_blocked):
            return None
        state = _get_drpc_protected_condition()
        if (
            state.get("phase") == "Deployed"
            or (_FORCE_FULL_SANITY and state.get("phase") == "Relocated")
        ) and state.get("preferred_cluster") == "ocp-primary":
            return "failover_primary_to_secondary"
        if (
            not _FORCE_FULL_SANITY
            and state.get("phase") == "FailedOver"
            and state.get("failover_cluster") == "ocp-secondary"
        ):
            return "relocate_secondary_to_primary"
    except (Exception, pytest.fail.Exception):
        # Unavailable/invalid state cannot identify a scenario. Never infer one.
        return None
    return None


def _report_startup_precondition_failure(
    scenario_key: str | None, exc: Exception | pytest.fail.Exception
) -> None:
    """Attribute startup failures to the next planned scenario, when enabled."""
    if scenario_key is None:
        return
    try:
        config = reporting_config_from_env()
        if not (config.report_results and config.report_blocked):
            return
        client = build_jira_client(config)
        scenario = (
            "Failover primary to secondary"
            if scenario_key == "failover_primary_to_secondary"
            else "Relocate secondary to primary"
        )
        jira_test_case_result(
            scenario_key,
            scenario=scenario,
            run_id=get_session_run_id(config),
            client=client,
            config=config,
            test_function=_JIRA_TEST_FUNCTION,
        ).start().close_precondition_failure(exc)
    except (Exception, pytest.fail.Exception):
        # Never replace the original sanity exception with a reporting failure.
        import logging

        logging.getLogger(__name__).warning(
            "Unable to report startup BLOCKED for %s", scenario_key
        )


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _vm_drpolicy_interval_seconds() -> float | None:
    """Resolve the DRPolicy schedulingInterval once for RTO messaging."""
    global _DRPOLICY_INTERVAL_SECONDS, _DRPOLICY_INTERVAL_FETCHED
    if not _DRPOLICY_INTERVAL_FETCHED:
        _DRPOLICY_INTERVAL_SECONDS = drpolicy_interval_seconds(
            kubeconfig=HUB_KUBECONFIG, policy_name=_VM_DRPOLICY
        )
        _DRPOLICY_INTERVAL_FETCHED = True
    return _DRPOLICY_INTERVAL_SECONDS


def _drpolicy_target_label(interval_seconds: float | None) -> str:
    """Human-readable DRPolicy RPO target (``5m`` -> ``~5m (5m-vm)``)."""
    if not interval_seconds:
        return f"the {_VM_DRPOLICY} DRPolicy interval (could not read it)"
    if interval_seconds % 60 == 0:
        return f"~{interval_seconds / 60:.0f}m ({_VM_DRPOLICY})"
    return f"~{interval_seconds:.0f}s ({_VM_DRPOLICY})"


def _assert_rto_within_standard(*, phase: str, started_at: float | None) -> None:
    """Assert measured failover/relocate duration is within the configured RTO."""
    if started_at is None:
        print(
            f"NOTE: RTO check skipped for {phase} (operation start time not observed)"
        )
        return
    elapsed = time.monotonic() - started_at
    if elapsed > _RTO_WARN_SECONDS:
        print(
            f"WARNING: {phase} RTO exceeded {_RTO_WARN_SECONDS:.0f}s "
            f"(elapsed={elapsed:.1f}s; DRPolicy target is "
            f"{_drpolicy_target_label(_vm_drpolicy_interval_seconds())}). "
            f"Still within {_MAX_RTO_SECONDS:.0f}s hard limit."
        )
    assert elapsed <= _MAX_RTO_SECONDS, (
        f"{phase} RTO standard breached: elapsed={elapsed:.1f}s "
        f"max={_MAX_RTO_SECONDS:.1f}s. "
        "Adjust RAMENDR_SANITY_MAX_RTO_SECONDS only if SLO changes."
    )
    print(
        f"{phase} RTO check passed: elapsed={elapsed:.1f}s <= "
        f"max={_MAX_RTO_SECONDS:.1f}s"
    )


def _wait_for_vms_running_with_ssh_service(
    kubeconfig: str,
    *,
    cluster_name: str,
    expected: int = _EXPECTED_VMS,
    timeout_s: float = _SSH_RTO_TIMEOUT_SECONDS,
    poll_interval_s: float = 15.0,
) -> list[str]:
    """Block until *expected* edge VMs on *cluster_name* are Running with SSH services.

    The edge VMs are exposed via NodePort on cluster-internal IPs only, so direct
    TCP connects from the external test runner are not possible.  Instead, we poll
    the Kubernetes API (via kubeconfig) for:
      1. *expected* VirtualMachineInstances in phase Running in gitops-vms.
      2. *expected* NodePort Services with SSH (port 22) in gitops-vms.

    Both conditions being met means the VM infrastructure is up and SSH is
    configured on the cluster side.  Actual end-to-end SSH connectivity is not
    verified here because NodePorts are on cluster-internal IPs unreachable from
    the external test runner.

    Returns the ClusterIP addresses of all discovered SSH NodePort services so
    the caller can pass them to _probe_ssh_via_pod() for in-cluster verification.

    The caller stops the RTO clock immediately after this function returns.
    """
    vm_namespace = "gitops-vms"
    deadline = time.monotonic() + timeout_s
    attempt = 0
    last_running: list[str] = []
    last_ssh_svcs: list[str] = []
    last_ssh_cluster_ips: list[str] = []

    while time.monotonic() < deadline:
        attempt += 1
        env = os.environ.copy()
        env["KUBECONFIG"] = kubeconfig

        # Count Running VMIs. KubeVirt does NOT support --field-selector status.phase,
        # so we fetch all VMIs as JSON and filter by phase in Python.
        running_names: list[str] = []
        try:
            r = subprocess.run(  # noqa: S603
                [  # noqa: S607
                    "oc",
                    "get",
                    "vmi",
                    "-n",
                    vm_namespace,
                    "-o",
                    "json",
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
                env=env,
            )
            if r.returncode == 0:
                vmi_data = json.loads(r.stdout)
                running_names = [
                    item["metadata"]["name"]
                    for item in vmi_data.get("items", [])
                    if item.get("status", {}).get("phase", "").lower() == "running"
                ]
        except (subprocess.TimeoutExpired, OSError, ValueError, KeyError):
            pass

        # Count NodePort Services with an SSH (port 22) entry; collect ClusterIPs
        # so the in-cluster probe knows where to connect.
        ssh_svc_names: list[str] = []
        ssh_svc_cluster_ips: list[str] = []
        try:
            r2 = subprocess.run(  # noqa: S603
                [  # noqa: S607
                    "oc",
                    "get",
                    "svc",
                    "-n",
                    vm_namespace,
                    "-o",
                    "json",
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
                env=env,
            )
            if r2.returncode == 0:
                svc_data = json.loads(r2.stdout)
                for item in svc_data.get("items", []):
                    if item.get("spec", {}).get("type") != "NodePort":
                        continue
                    ports = item.get("spec", {}).get("ports", [])
                    if any(
                        p.get("port") == 22 or p.get("name") == "ssh" for p in ports
                    ):
                        ssh_svc_names.append(item["metadata"]["name"])
                        cluster_ip = item.get("spec", {}).get("clusterIP", "")
                        if cluster_ip and cluster_ip != "None":
                            ssh_svc_cluster_ips.append(cluster_ip)
        except (subprocess.TimeoutExpired, OSError, ValueError, KeyError):
            pass

        last_running = running_names
        last_ssh_svcs = ssh_svc_names
        last_ssh_cluster_ips = ssh_svc_cluster_ips

        if ssh_svc_names and len(ssh_svc_cluster_ips) < len(ssh_svc_names):
            print(
                f"  WARNING: {len(ssh_svc_names)} SSH services found but only "
                f"{len(ssh_svc_cluster_ips)} have valid ClusterIPs; "
                f"probe coverage will be incomplete."
            )

        remaining = max(0, int(deadline - time.monotonic()))
        print(
            f"  [vm-ready attempt={attempt}] cluster={cluster_name} "
            f"running_vmis={running_names} ssh_services={ssh_svc_names} "
            f"remaining={remaining}s"
        )

        if (
            len(running_names) >= expected
            and len(ssh_svc_names) >= expected
            and len(ssh_svc_cluster_ips) >= expected
        ):
            print(
                f"  All {expected} VM(s) are Running with SSH services on {cluster_name}."
            )
            return ssh_svc_cluster_ips

        sleep_for = min(poll_interval_s, max(0.0, deadline - time.monotonic()))
        if sleep_for > 0:
            time.sleep(sleep_for)

    pytest.fail(
        f"Timed out waiting for {expected} VM(s) Running with SSH services on "
        f"{cluster_name} (limit={timeout_s:.0f}s). "
        f"Last running VMIs: {last_running}. Last SSH services: {last_ssh_svcs}"
    )
    return last_ssh_cluster_ips  # unreachable; satisfies type checker


def _launch_ssh_probe_pod(kubeconfig: str, *, namespace: str = "gitops-vms") -> str:
    """Create an ephemeral idle pod for in-cluster TCP probing. Returns the pod name."""
    pod_name = f"ramendr-ssh-probe-{uuid.uuid4().hex[:8]}"
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    try:
        subprocess.run(  # noqa: S603
            [  # noqa: S607
                "oc",
                "run",
                pod_name,
                "-n",
                namespace,
                "--restart=Never",
                f"--image={_PROBE_IMAGE}",
                "--",
                "sh",
                "-c",
                f"sleep {_PROBE_POD_SLEEP_SECONDS}",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass
    print(f"  [ssh-probe] pod {pod_name!r} submitted to {namespace}")
    return pod_name


def _probe_ssh_via_pod(
    kubeconfig: str,
    cluster_ips: list[str],
    *,
    namespace: str = "gitops-vms",
    port: int = 22,
    pod_ready_timeout_s: float = 60.0,
    probe_timeout_s: float = 300.0,
    probe_interval_s: float = 10.0,
) -> None:
    """Launch a probe pod and exec TCP SSH checks to each VM ClusterIP.

    Called after VMs are Running with SSH services so the pod only needs to stay
    alive through scheduling (~seconds) and the in-function probe window.  Waits up
    to pod_ready_timeout_s for the pod to become Running, then polls connectivity
    for up to probe_timeout_s.  Guest SSH may lag KubeVirt Running by 30-60 s.

    Since this runs before _assert_rto_within_standard, pod startup and probe
    retries are included in the RTO measurement.

    Always deletes the pod on exit.  Calls pytest.fail() if the pod never becomes
    Running or probe_timeout_s is exhausted with unreachable IPs.
    """
    if not cluster_ips:
        print("  [ssh-probe] no ClusterIPs to probe — skipping in-cluster check.")
        return

    pod_name = _launch_ssh_probe_pod(kubeconfig, namespace=namespace)

    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig

    # Wait for the probe pod to be Running.
    pod_deadline = time.monotonic() + pod_ready_timeout_s
    pod_running = False
    while time.monotonic() < pod_deadline:
        try:
            r = subprocess.run(  # noqa: S603
                [  # noqa: S607
                    "oc",
                    "get",
                    "pod",
                    pod_name,
                    "-n",
                    namespace,
                    "-o",
                    "jsonpath={.status.phase}",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if r.returncode == 0 and r.stdout.strip() == "Running":
                pod_running = True
                break
        except (subprocess.TimeoutExpired, OSError):
            pass
        time.sleep(5)

    if not pod_running:
        phase = ""
        try:
            r = subprocess.run(  # noqa: S603
                [  # noqa: S607
                    "oc",
                    "get",
                    "pod",
                    pod_name,
                    "-n",
                    namespace,
                    "-o",
                    "jsonpath={.status.phase}",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if r.returncode == 0:
                phase = r.stdout.strip()
        except (subprocess.TimeoutExpired, OSError):
            pass
        _delete_probe_pod(kubeconfig, pod_name, namespace=namespace)
        phase_hint = f" (phase={phase!r})" if phase else ""
        pytest.fail(
            f"SSH probe pod {pod_name!r} did not become Running within "
            f"{pod_ready_timeout_s:.0f}s, so VM reachability could not be verified"
            f"{phase_hint}."
        )

    # Poll until every ClusterIP is reachable or the deadline expires.
    # Retrying is necessary because KubeVirt marks VMIs Running before the
    # guest SSH daemon has finished starting.
    probe_deadline = time.monotonic() + probe_timeout_s
    pending = list(cluster_ips)

    while pending and time.monotonic() < probe_deadline:
        newly_ok: list[str] = []
        for ip in list(pending):
            try:
                r = subprocess.run(  # noqa: S603
                    [  # noqa: S607
                        "oc",
                        "exec",
                        pod_name,
                        "-n",
                        namespace,
                        "--",
                        "sh",
                        "-c",
                        f"nc -z -w 5 {ip} {port} && echo OK || echo FAIL",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                if r.returncode == 0 and "OK" in r.stdout:
                    print(f"  [ssh-probe] TCP {ip}:{port} — OK")
                    newly_ok.append(ip)
                else:
                    remaining_s = max(0, int(probe_deadline - time.monotonic()))
                    print(
                        f"  [ssh-probe] TCP {ip}:{port} — not yet reachable "
                        f"(retrying, {remaining_s}s left)"
                    )
            except (subprocess.TimeoutExpired, OSError) as exc:
                print(f"  [ssh-probe] TCP {ip}:{port} — exec error: {exc}")

        for ip in newly_ok:
            pending.remove(ip)

        if pending:
            sleep_for = min(
                probe_interval_s, max(0.0, probe_deadline - time.monotonic())
            )
            if sleep_for > 0:
                time.sleep(sleep_for)

    _delete_probe_pod(kubeconfig, pod_name, namespace=namespace)

    if pending:
        pytest.fail(
            f"In-cluster SSH TCP probe timed out for {len(pending)} VM service(s) "
            f"after {probe_timeout_s:.0f}s:\n"
            + "\n".join(f"  - {ip}:{port}" for ip in pending)
        )
    print(
        f"  [ssh-probe] all {len(cluster_ips)} VM SSH service(s) reachable in-cluster."
    )


def _delete_probe_pod(
    kubeconfig: str, pod_name: str, *, namespace: str = "gitops-vms"
) -> None:
    """Delete the ephemeral probe pod, ignoring all errors."""
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    try:
        subprocess.run(  # noqa: S603
            [  # noqa: S607
                "oc",
                "delete",
                "pod",
                pod_name,
                "-n",
                namespace,
                "--ignore-not-found",
                "--wait=false",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass


def _save_hammerdb_baseline_snapshot(*, phase: str) -> None:
    """Capture a fresh DB baseline on the HammerDB VM immediately before Initiate."""
    if _SKIP_DR_TIMESTAMP_VALIDATION:
        return
    if os.getenv("DR_VALIDATION_MODE", "hammerdb") != "hammerdb":
        return

    script_path = (
        _repo_root() / "scripts" / "dr-validation" / "save-db-baseline-snapshot.sh"
    )
    assert script_path.exists(), f"Baseline snapshot script not found: {script_path}"

    env = os.environ.copy()
    env["KUBECONFIG"] = HUB_KUBECONFIG
    try:
        result = subprocess.run(  # noqa: S603
            ["bash", str(script_path)],  # noqa: S607
            cwd=_repo_root(),
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout=_DR_VALIDATION_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        pytest.fail(
            f"HammerDB baseline snapshot timed out before {phase} "
            f"(limit={_DR_VALIDATION_TIMEOUT_SECONDS:.0f}s).\n"
            f"stdout:\n{stdout}\n"
            f"stderr:\n{stderr}"
        )
    assert result.returncode == 0, (
        f"HammerDB baseline snapshot failed before {phase}.\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )


def _run_dr_data_validation(
    *, phase: str, initiated_utc: datetime | None = None
) -> None:
    """Collect DR validation data and assert continuity after failover or relocate.

    Uses check-after-dr.sh with HammerDB PostgreSQL validation on
    DR_VALIDATION_HAMMERDB_VM (default `rhel9-node-001`). Set
    DR_VALIDATION_MODE=timestamp for the legacy per-VM timestamp log checks.

    initiated_utc: UTC datetime of the "Initiate" UI click that started the DR
    operation.  When provided it is forwarded as DR_VALIDATION_CUTOFF_UTC so
    check-after-dr.sh can enforce the RPO relative to the exact initiation moment.
    When None (resume/adaptive mode) the cutoff-based RPO check is skipped.
    """
    if _SKIP_DR_TIMESTAMP_VALIDATION:
        print(
            f"NOTE: Skipping DR data validation after {phase} "
            "(RAMENDR_SANITY_SKIP_DR_VALIDATION or SKIP_DR_VALIDATION)"
        )
        return

    script_path = _repo_root() / "scripts" / "dr-validation" / "check-after-dr.sh"
    assert script_path.exists(), f"DR validation script not found: {script_path}"

    env = os.environ.copy()
    env["KUBECONFIG"] = HUB_KUBECONFIG
    if initiated_utc is not None:
        env["DR_VALIDATION_CUTOFF_UTC"] = initiated_utc.isoformat()
    else:
        env.pop("DR_VALIDATION_CUTOFF_UTC", None)
    cmd = ["bash", str(script_path)]
    try:
        result = subprocess.run(  # noqa: S603
            cmd,  # noqa: S607
            cwd=_repo_root(),
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout=_DR_VALIDATION_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        pytest.fail(
            f"DR data validation timed out after {phase} "
            f"(limit={_DR_VALIDATION_TIMEOUT_SECONDS:.0f}s; "
            "increase RAMENDR_SANITY_DR_VALIDATION_TIMEOUT_SECONDS if needed).\n"
            f"stdout:\n{stdout}\n"
            f"stderr:\n{stderr}"
        )
    assert result.returncode == 0, (
        f"DR data validation failed after {phase} "
        "(HammerDB PostgreSQL / audit continuity or collect errors — see dr-validation/README.md).\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )


def _run_cleanup_non_primary_cluster(
    *,
    skip_pvcs: bool = False,
    cleanup_stuck_pvcs: bool = False,
    recovery_vrg: str | None = None,
    recovery_state: str | None = None,
    recovery_resume: bool = False,
    expected_source_cluster: str | None = None,
    deadline: float | None = None,
    timeout_seconds: float | None = None,
):
    """Run non-primary cleanup script (auto-confirm) after DR action-needed.

    Pass skip_pvcs=True during failover and relocate cleanup. The non-primary
    spoke still holds the VolumeGroupReplication replicas Ramen demotes after
    failover, and Kubernetes GC cascades VM -> DataVolume -> PVC through
    ownerReferences; deleting those PVCs while replication is settling breaks
    lastGroupSyncTime and leaves DRPC Protected=False (former primary after
    failover, secondary during relocate). The script therefore deletes each VM
    with --cascade=orphan and then stops its VMI, keeping DV + PVC in place.

    With --skip-pvcs the script still removes unmanaged leftovers: PVCs not
    owned by a DataVolume/VirtualMachine, not mounted by a pod and not
    VGR/Ramen/CDI-protected. Those orphans block WaitOnUserToCleanUp after
    failover once the VMs are gone.

    cleanup_stuck_pvcs additionally passes --cleanup-stuck-pvcs (ODF known issue:
    PVCs left on the failed-over-from cluster). It is only used by the one-shot
    _StuckPvcFallback escalation, never by the periodic cleanup loops, because
    deleting still-demoting replicas breaks lastGroupSyncTime. Destructive calls
    require expected_source_cluster; the script rejects discovery of another spoke
    before it accesses that spoke, including when --force is used.
    """
    if _PRESERVE_REPLICAS:
        skip_pvcs = True
        cleanup_stuck_pvcs = False
        recovery_vrg = None
    if (
        not skip_pvcs or cleanup_stuck_pvcs or recovery_vrg
    ) and not expected_source_cluster:
        raise ValueError("Destructive cleanup requires expected_source_cluster")
    if not skip_pvcs:
        raise ValueError(
            "Sanity cannot authorize a namespace-wide wipe; use VRG-scoped recovery"
        )
    cleanup_limit = (
        _CLEANUP_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    )
    cleanup_timeout = _bounded_timeout(cleanup_limit, deadline)
    repo_root = _repo_root()
    script_path = repo_root / "scripts" / "cleanup-gitops-vms-non-primary.sh"
    assert script_path.exists(), f"Cleanup script not found: {script_path}"

    if cleanup_stuck_pvcs and not skip_pvcs:
        raise ValueError("cleanup_stuck_pvcs requires skip_pvcs=True")

    # --force bypasses the drpc-guard PlacementDecision check, which can block
    # during an in-flight relocate triggered by the test itself (the decision
    # is briefly empty while the relocation is progressing).
    flags = "--force"
    if skip_pvcs:
        flags += " --skip-pvcs"
    if cleanup_stuck_pvcs:
        flags += " --cleanup-stuck-pvcs"
    if recovery_vrg:
        if not skip_pvcs:
            raise ValueError("VRG-scoped recovery requires skip_pvcs=True")
        flags += f" --cleanup-vrg {shlex.quote(recovery_vrg)}"
    if expected_source_cluster:
        flags += f" --expected-cluster {shlex.quote(expected_source_cluster)}"
    cmd = f"printf 'yes\\n' | {shlex.quote(str(script_path))} {flags}"
    env = os.environ.copy()
    env.pop("RAMENDR_RECOVERY_STATE_FILE", None)
    env.pop("RAMENDR_RECOVERY_RESUME", None)
    if recovery_resume:
        env["RAMENDR_RECOVERY_RESUME"] = "1"
    if recovery_state:
        env["RAMENDR_RECOVERY_STATE_FILE"] = recovery_state
    env["KUBECONFIG"] = HUB_KUBECONFIG
    try:
        if deadline is None:
            result = subprocess.run(  # noqa: S603
                ["bash", "-lc", cmd],  # noqa: S607
                cwd=repo_root,
                env=env,
                text=True,
                capture_output=True,
                check=False,
                timeout=cleanup_timeout,
            )
        else:
            # Kill the entire cleanup process group on expiry; killing only
            # the shell would leave its oc/cleanup children running past budget.
            _bounded_timeout(cleanup_timeout, deadline)
            with subprocess.Popen(  # noqa: S603
                ["bash", "-lc", cmd],  # noqa: S607
                cwd=repo_root,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            ) as process:
                try:
                    stdout, stderr = process.communicate(
                        timeout=_bounded_timeout(cleanup_timeout, deadline)
                    )
                except (subprocess.TimeoutExpired, _ReleaseDeadlineExpired):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.communicate()
                    raise
                result = subprocess.CompletedProcess(
                    cmd, process.returncode, stdout, stderr
                )
    except subprocess.TimeoutExpired as exc:
        if deadline is not None:
            if recovery_vrg and deadline - time.monotonic() > 0:
                # Observed 2026-12-27: the recovery script waits for Ramen to
                # release the claims and hit its own time limit while most of the
                # failover budget was left. That must not end the whole wait.
                # The script only marks claims for deletion and is safe to re-run.
                raise AssertionError(
                    "PVCs are still Terminating: the storage recovery script "
                    f"reached its {cleanup_limit:.0f}s limit while Ramen was still "
                    "releasing the claims; retrying within the failover budget"
                ) from exc
            raise _ReleaseDeadlineExpired("cleanup exceeded release budget") from exc
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        pytest.fail(
            "cleanup-gitops-vms-non-primary.sh timed out "
            f"(limit={_CLEANUP_TIMEOUT_SECONDS:.0f}s; "
            "increase RAMENDR_SANITY_CLEANUP_TIMEOUT_SECONDS if needed).\n"
            f"stdout:\n{stdout}\n"
            f"stderr:\n{stderr}"
        )
    assert result.returncode == 0, (
        "cleanup-gitops-vms-non-primary.sh failed.\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )

    # The script's output is the only record of what it orphaned/stopped/deleted
    # (and of a detach that silently matched nothing). Keep the tail in the
    # pytest log even on success; failures print the full output above.
    tail = (result.stdout or "").strip().splitlines()[-40:]
    if tail:
        print(
            f"--- cleanup-gitops-vms-non-primary.sh output "
            f"({flags}; last {len(tail)} lines) ---"
        )
        for line in tail:
            print(line)


def _assert_managed_clusters_available():
    """Assert ocp-primary and ocp-secondary clusters are joined and available."""
    expected = {"ocp-primary", "ocp-secondary"}
    result = subprocess.run(  # noqa: S603
        [
            "oc",
            f"--kubeconfig={HUB_KUBECONFIG}",
            "get",
            "managedclusters",
            "--output=json",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"Failed to read managedclusters from hub.\nstderr:\n{result.stderr}"
    )
    raw = result.stdout
    clusters = {
        item["metadata"]["name"]: item
        for item in json.loads(raw)["items"]
        if item["metadata"]["name"] in expected
    }

    missing = expected - clusters.keys()
    assert not missing, f"ManagedCluster(s) not found: {missing}"

    failures = []
    for name, cluster in clusters.items():
        conditions = {
            c["type"]: c["status"]
            for c in cluster.get("status", {}).get("conditions", [])
        }
        joined = conditions.get("ManagedClusterJoined", "False")
        available = conditions.get("ManagedClusterConditionAvailable", "False")
        if joined != "True" or available != "True":
            failures.append(
                f"{name}: ManagedClusterJoined={joined} "
                f"ManagedClusterConditionAvailable={available}"
            )

    assert not failures, "ManagedCluster(s) not joined/available:\n" + "\n".join(
        f"  - {f}" for f in failures
    )


# The HammerDB writers start only minutes before the DR action. A failover started
# before the first replication snapshot that contains their rows loses every row
# written since the writers started, and the data check then reports the RPO as the
# age of the last row written by an earlier run (observed 2026-12-27: ~49 min, with
# the 4 minutes of new writes missing, which is inside the 5 minute RPO). So the DR
# action waits for a sync taken after the writers are live.
_SYNC_AFTER_LOAD_TIMEOUT_SECONDS = float(
    os.getenv("RAMENDR_SANITY_SYNC_AFTER_LOAD_TIMEOUT_SECONDS", "1200")
)
_SYNC_AFTER_LOAD_MARGIN_SECONDS = 20.0
_SYNC_AFTER_LOAD_POLL_SECONDS = 15.0


def _drpc_last_group_sync_utc() -> datetime | None:
    """DRPC status.lastGroupSyncTime as an aware UTC datetime, None if not set."""
    result = subprocess.run(  # noqa: S603
        [
            "oc",
            f"--kubeconfig={HUB_KUBECONFIG}",
            "get",
            "drplacementcontrol",
            "gitops-vm-protection",
            "-n",
            "openshift-dr-ops",
            "-o",
            "jsonpath={.status.lastGroupSyncTime}",
        ],
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
    )
    value = result.stdout.strip()
    if result.returncode != 0 or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _wait_for_sync_after_load(
    load_ready_utc: datetime, *, timeout_seconds: float | None = None
) -> None:
    """Block until a replication sync newer than the live HammerDB writers exists."""
    limit = (
        _SYNC_AFTER_LOAD_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    )
    needed = load_ready_utc + timedelta(seconds=_SYNC_AFTER_LOAD_MARGIN_SECONDS)
    deadline = time.monotonic() + limit
    last = None
    while True:
        try:
            last = _drpc_last_group_sync_utc()
        except (_RetryableBackendReadError, subprocess.TimeoutExpired, OSError) as exc:
            print(f"  Replication sync read unavailable; retrying: {exc}")
        if last is not None and last >= needed:
            print(
                f"  Replication sync {last.isoformat()} is newer than the live "
                f"HammerDB writers ({load_ready_utc.isoformat()}); DR can start."
            )
            return
        if time.monotonic() >= deadline:
            break
        print(
            f"  Waiting for a replication sync after the writers went live "
            f"(lastGroupSyncTime={last.isoformat() if last else None}, "
            f"need >= {needed.isoformat()})."
        )
        time.sleep(
            min(_SYNC_AFTER_LOAD_POLL_SECONDS, max(0, deadline - time.monotonic()))
        )
    pytest.fail(
        f"No replication sync newer than {needed.isoformat()} within {limit:.0f}s "
        f"(lastGroupSyncTime={last.isoformat() if last else None}). Starting DR now "
        "would lose the new writes and break the RPO check; replication is lagging."
    )


def _get_drpc_protected_condition(*, deadline: float | None = None) -> dict[str, str]:
    """Read DRPC Protected / NoClusterDataConflict status from the hub API."""
    result = subprocess.run(  # noqa: S603
        [
            "oc",
            f"--kubeconfig={HUB_KUBECONFIG}",
            "get",
            "drplacementcontrol",
            "gitops-vm-protection",
            "-n",
            "openshift-dr-ops",
            "-o",
            "json",
        ],
        text=True,
        capture_output=True,
        check=False,
        timeout=_bounded_timeout(20, deadline),
    )
    if result.returncode != 0:
        raise _RetryableBackendReadError(
            f"Failed to read DRPlacementControl status from hub: {result.stderr}"
        )
    try:
        drpc = json.loads(result.stdout)
    except ValueError as exc:
        raise _RetryableBackendReadError("Invalid DRPlacementControl JSON") from exc
    status = drpc.get("status", {})
    conditions = {c["type"]: c for c in status.get("conditions", [])}
    protected = conditions.get("Protected", {})
    resource_conditions = {
        c["type"]: c for c in status.get("resourceConditions", {}).get("conditions", [])
    }
    no_conflict = resource_conditions.get("NoClusterDataConflict", {})
    return {
        "preferred_cluster": drpc.get("spec", {}).get("preferredCluster", ""),
        "failover_cluster": drpc.get("spec", {}).get("failoverCluster", ""),
        "phase": status.get("phase", ""),
        "progression": status.get("progression", ""),
        "protected": protected.get("status", ""),
        "protected_reason": protected.get("reason", ""),
        "protected_message": protected.get("message", ""),
        "no_cluster_data_conflict": no_conflict.get("status", ""),
        "no_cluster_data_conflict_reason": no_conflict.get("reason", ""),
    }


# Substrings of the DRPC Protected message that mean the blocker is kube-object
# protection on the target, not source volumes. Deleting source PVCs cannot help
# in that state, and doing it destroys replicas needlessly.
_KUBE_OBJECT_BLOCKER_MARKERS = (
    "kube object",
    "kubeobjects",
    "clusterdataprotected",
)


def _drpc_blocker_is_kube_objects(backend: dict[str, str]) -> bool:
    """True when the DRPC is blocked on kube-object protection, not volumes."""
    message = (backend.get("protected_message") or "").lower()
    return any(marker in message for marker in _KUBE_OBJECT_BLOCKER_MARKERS)


_GITOPS_VMS_NAMESPACE = "gitops-vms"
_RELOCATE_COMPLETE_TIMEOUT_MS = int(
    float(os.getenv("RAMENDR_SANITY_RELOCATE_COMPLETE_TIMEOUT_SECONDS", "1800")) * 1000
)
# How long the failover wait keeps driving WaitOnUserToCleanUp before giving up.
# Ramen only reaches the stalled demoted-VRG state (VGR deleted, DataReady=False)
# roughly 17 minutes after the failover starts (4.22.14-2 run 2026-12-24), so the
# budget has to cover that plus the recovery itself.
_FAILOVER_CLEANUP_TIMEOUT_MS = int(
    float(os.getenv("RAMENDR_SANITY_FAILOVER_CLEANUP_TIMEOUT_SECONDS", "1800")) * 1000
)
# Consecutive polls the stalled-VRG signature must hold before the fast path acts.
_DEMOTION_STALL_CONFIRM_POLLS = 2
_DEMOTION_RECOVERY_MAX_REFUSALS = 8
_FAILOVER_TERMINAL_STATUS_RE = re.compile(
    r"^(?:FailedOver|Failover\s*complete|Healthy)$",
    re.IGNORECASE,
)
_FAILOVER_CLEANUP_STATUS_RE = re.compile(
    r"WaitOnUserToCleanUp|Action\s*needed",
    re.IGNORECASE,
)
_DRPC_NAMESPACE = "openshift-dr-ops"
# Ramen #2370 workaround: when the demoted VRG stays Unknown/DataReady=False
# after the workload is gone, the only path that unblocks the DRPC is deleting
# the leftover DataVolumes/PVCs on the failed-over-from spoke. Enabled by
# default because without it the sanity test waits until timeout; set to 0 to
# disable this specific workaround. The shared preservation switch also gates
# generic full wipes; this VRG-specific switch alone does not preserve replicas.
_FULL_WIPE_ON_STUCK_VRG = os.getenv("RAMENDR_SANITY_FULL_WIPE_ON_STUCK_VRG", "1") != "0"


def _list_gitops_vm_names(
    kubeconfig: str, *, deadline: float | None = None
) -> list[str] | None:
    """Return VirtualMachine names in gitops-vms on the given cluster.

    Returns None when the API call fails so callers can retry instead of
    treating a transient error as an empty namespace.
    """
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    try:
        result = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "oc",
                "get",
                "vm",
                "-n",
                _GITOPS_VMS_NAMESPACE,
                "-o",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=_bounded_timeout(20, deadline),
            check=False,
            env=env,
        )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout)
        return [item["metadata"]["name"] for item in data.get("items", [])]
    except (subprocess.TimeoutExpired, OSError, ValueError, KeyError):
        return None


def _drpc_ui_indicates_relocate_complete(drpc_page: DRPCPage, drpc_name: str) -> bool:
    """True when the ACM UI shows DRPC on primary in a post-relocate state."""
    try:
        state = drpc_page.get_drpc_state(drpc_name)
    except Exception as exc:  # noqa: BLE001 - row may reload mid-relocate
        print(f"  [relocate-done] UI read failed ({exc}); still waiting")
        return False
    cluster = state["cluster"].strip()
    status_lower = state["status"].strip().lower()
    if cluster != "ocp-primary":
        return False
    if status_lower in {"relocated", "relocate complete", "healthy"}:
        return True
    try:
        backend = _get_drpc_protected_condition()
    except (subprocess.TimeoutExpired, _RetryableBackendReadError, OSError) as exc:
        print(f"  [relocate-done] Backend read failed ({exc}); still waiting")
        return False
    return backend.get("phase") == "Relocated"


def _is_relocate_truly_done(drpc_page: DRPCPage, drpc_name: str) -> bool:
    """Relocate is done only when ocp-secondary has no gitops-vms VMs and UI is settled on primary."""
    secondary_vms = _list_gitops_vm_names(SECONDARY_KUBECONFIG)
    if secondary_vms is None or secondary_vms:
        return False
    return _drpc_ui_indicates_relocate_complete(drpc_page, drpc_name)


def _relocate_needs_user_cleanup(drpc_page: DRPCPage, status: str) -> bool:
    """Return True when Ramen expects manual non-primary cleanup during relocate."""
    status_lower = status.strip().lower()
    return status_lower in {
        "waitonusertocleanup",
        "action needed",
    } or drpc_page.is_protection_error_status(status)


def _relocate_best_effort_progress(drpc_page: DRPCPage, drpc_name: str) -> None:
    """Open relocate progress popover when available; ignore UI timing gaps."""
    try:
        drpc_page.wait_for_relocate_progress_state(drpc_name)
        drpc_page.open_failover_progress_popover(drpc_name)
        drpc_page.assert_relocate_progress_popover(
            expected_source_cluster="ocp-secondary"
        )
    except AssertionError:
        pass


def _wait_for_relocate_secondary_cleared(
    drpc_page: DRPCPage,
    drpc_name: str,
    *,
    timeout_ms: int = _RELOCATE_COMPLETE_TIMEOUT_MS,
    poll_interval_ms: int = 30_000,
) -> None:
    """Wait for source release and settled placement on primary during relocate.

    Run preserving cleanup first. If the source has no workload and DRPC cleanup
    stops progressing, classify/delete stuck claims, then allow another unchanged
    window before the narrow #2370 workaround or an opted-in generic wipe.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    last_cleanup_at: float | None = None
    cleanup_waiting_since: float | None = None
    cleanup_signature = None
    recovery = _StagedCleanupRecovery(SECONDARY_KUBECONFIG, "ocp-secondary", drpc_name)
    backend: dict[str, str] = {}
    state = {"status": "(unavailable)", "cluster": "(unavailable)"}
    secondary_vms = None

    while time.monotonic() < deadline:
        try:
            backend = _get_drpc_protected_condition(deadline=deadline)
            secondary_vms = _list_gitops_vm_names(
                SECONDARY_KUBECONFIG, deadline=deadline
            )
            try:
                state = drpc_page.get_drpc_state(drpc_name)
            except Exception as exc:  # noqa: BLE001 - table may reload
                print(f"  [relocate-wait] UI unavailable ({exc}); using backend")
                state = {"status": "(unavailable)", "cluster": "(unavailable)"}
            status = state["status"].strip()
            progression = (
                (backend.get("progression") or backend.get("phase") or "")
                .strip()
                .lower()
            )
            backend_needs_cleanup = progression in {
                "waitonusertocleanup",
                "cleaningup",
                "waitforusertocleanup",
            }
            needs_cleanup = backend_needs_cleanup or _relocate_needs_user_cleanup(
                drpc_page, status
            )
            if recovery.scoped_recovery_pending:
                recovery._resume_scoped_recovery(deadline=deadline)
            if (
                not recovery.scoped_recovery_pending
                and secondary_vms == []
                and state["cluster"].strip() == "ocp-primary"
                and not needs_cleanup
                and (
                    status.lower() in {"relocated", "relocate complete", "healthy"}
                    or backend.get("phase") == "Relocated"
                )
            ):
                _bounded_timeout(20, deadline)
                print("  Relocate settled: source VMs cleared and DRPC on ocp-primary.")
                return

            now = time.monotonic()
            print(
                f"  [relocate-wait] secondary_vms={secondary_vms} "
                f"dr_status={status!r} progression={progression!r} "
                f"remaining={max(0, deadline - now):.0f}s"
            )
            signature = _drpc_progress_signature(backend)
            if not backend_needs_cleanup:
                signature = (status, state["cluster"], *signature)
            if not needs_cleanup:
                cleanup_waiting_since = None
                cleanup_signature = None
                recovery.reset_window()
            else:
                if cleanup_waiting_since is None or signature != cleanup_signature:
                    cleanup_waiting_since = now
                    cleanup_signature = signature
                    recovery.reset_window()
                if last_cleanup_at is None or (
                    secondary_vms and now - last_cleanup_at > 60
                ):
                    _run_cleanup_non_primary_cluster(
                        skip_pvcs=True,
                        expected_source_cluster="ocp-secondary",
                        deadline=deadline,
                    )
                    last_cleanup_at = time.monotonic()
                    cleanup_waiting_since = last_cleanup_at
                elif now - cleanup_waiting_since >= _STUCK_PVC_NO_PROGRESS_SECONDS:
                    recovery.evaluate(backend, deadline=deadline)
                if last_cleanup_at is not None:
                    recovery.recover_demotion_stall(backend, deadline=deadline)
        except _ReleaseDeadlineExpired:
            break
        except (subprocess.TimeoutExpired, _RetryableBackendReadError, OSError) as exc:
            print(f"  [relocate-wait] Backend read failed ({exc}); retrying")

        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        drpc_page.page.wait_for_timeout(min(poll_interval_ms, remaining_ms))

    pytest.fail(
        f"Relocate did not complete within {timeout_ms // 1000}s. "
        f"secondary_vms={secondary_vms}, UI={state!r}, backend={backend!r}. "
        "Check DRPC progression and non-primary cleanup on ocp-secondary."
    )


def _non_primary_cluster_for(expected_cluster: str) -> str:
    if expected_cluster == "ocp-primary":
        return "ocp-secondary"
    if expected_cluster == "ocp-secondary":
        return "ocp-primary"
    raise ValueError(f"Unexpected DRPC cluster {expected_cluster!r}")


def _non_primary_kubeconfig_for(expected_cluster: str) -> str:
    """Kubeconfig of the spoke being failed over from."""
    if expected_cluster == "ocp-secondary":
        return PRIMARY_KUBECONFIG
    if expected_cluster == "ocp-primary":
        return SECONDARY_KUBECONFIG
    raise ValueError(f"Unexpected DRPC cluster {expected_cluster!r}")


def _count_virt_launcher_pods(
    kubeconfig: str, *, deadline: float | None = None
) -> int | None:
    """Number of virt-launcher pods left in gitops-vms, or None if unknown."""
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    try:
        result = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "oc",
                "get",
                "pods",
                "-n",
                _GITOPS_VMS_NAMESPACE,
                "-l",
                "kubevirt.io=virt-launcher",
                "-o",
                "name",
            ],
            capture_output=True,
            text=True,
            timeout=_bounded_timeout(20, deadline),
            check=False,
            env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    return len([line for line in result.stdout.splitlines() if line.strip()])


def _gitops_workload_gone(kubeconfig: str, *, deadline: float | None = None) -> bool:
    """True when that spoke has no VirtualMachines and no virt-launcher pods."""
    vms = _list_gitops_vm_names(kubeconfig, deadline=deadline)
    if vms is None or vms:
        return False
    return _count_virt_launcher_pods(kubeconfig, deadline=deadline) == 0


def _non_primary_vrg_demotion_stuck(
    kubeconfig: str, drpc_name: str, *, deadline: float | None = None
) -> bool:
    """Detect the Ramen demotion bug (RamenDR/ramen#2370).

    After the workload is gone, the demoted VRG can stay Unknown or Secondary
    with ``DataReady=False`` ("All PVCs ... not ready") and never requeue.
    Unknown also requires empty ``protectedPVCs``; Secondary is the stall seen
    on 4.22.13-2. The DRPC stays in ``WaitOnUserToCleanUp``.

    Requires no VMs/virt-launcher pods so this never triggers while the claims
    are still in use. Any read failure returns False (unknown state).
    """
    if not _gitops_workload_gone(kubeconfig, deadline=deadline):
        return False

    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    try:
        result = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "oc",
                "get",
                "vrg",
                drpc_name,
                "-n",
                _DRPC_NAMESPACE,
                "-o",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=_bounded_timeout(20, deadline),
            check=False,
            env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    if result.returncode != 0:
        return False
    try:
        vrg = json.loads(result.stdout)
    except ValueError:
        return False

    status = vrg.get("status") or {}
    vrg_state = (status.get("state") or "").strip().lower()
    if vrg_state not in {"unknown", "secondary"}:
        return False
    conditions = {c.get("type"): c for c in status.get("conditions") or []}
    ready = conditions.get("DataReady") or {}
    if ready.get("status") != "False":
        return False
    message = (ready.get("message") or "").lower()
    if "all pvcs" not in message:
        return False
    # state=Unknown is the original #2370 signature and also requires that no
    # PVCs are tracked. A VRG reporting state=Secondary with DataReady=False
    # ("All PVCs not ready") after the workload is gone is the same stall seen
    # on 4.22.13-2: the old primary keeps its PVCs/DVs, never creates its
    # VolumeReplication, and the DRPC stays WaitOnUserToCleanUp. For discovered
    # apps Ramen expects the user to delete the PVCs with the workload, so the
    # recovery still needs ownership/usage proof for this VRG downstream.
    if vrg_state == "unknown" and status.get("protectedPVCs"):
        return False
    return True


def _demotion_awaits_pvc_deletion(
    kubeconfig: str, drpc_name: str, *, deadline: float | None = None
) -> bool:
    """Detect Ramen waiting for the user to delete the old primary's PVCs.

    Seen on 4.22.14-2 (2026-12-26): the demoted VRG is desired=secondary, the
    workload is gone, but the VolumeGroupReplication/VolumeReplication on that
    spoke is still ``replicationState: primary`` and Ramen logs "VolumeReplication
    cannot become Secondary, as its PersistentVolumeClaim is not marked for
    deletion". For a discovered app that deletion is the user's step, so the
    DRPC stays in WaitOnUserToCleanUp until the claims go. Replication objects
    are still present here, unlike the #2370 signature. Any read failure
    returns False (unknown state).
    """
    if not _gitops_workload_gone(kubeconfig, deadline=deadline):
        return False
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig

    def _get(args: list[str]):
        try:
            result = subprocess.run(  # noqa: S603
                ["oc", "get", *args, "-o", "json"],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=_bounded_timeout(20, deadline),
                check=False,
                env=env,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        if result.returncode != 0:
            return None
        try:
            return json.loads(result.stdout)
        except ValueError:
            return None

    vrg = _get(["vrg", drpc_name, "-n", _DRPC_NAMESPACE])
    if not vrg:
        return False
    if (vrg.get("spec") or {}).get("replicationState", "").lower() != "secondary":
        return False
    if ((vrg.get("status") or {}).get("state") or "").lower() not in {
        "unknown",
        "secondary",
    }:
        return False
    for resource in (
        "volumegroupreplications.replication.storage.openshift.io",
        "volumereplications.replication.storage.openshift.io",
    ):
        listing = _get([resource, "-n", _GITOPS_VMS_NAMESPACE])
        if listing is None:
            return False
        for item in listing.get("items") or []:
            if (item.get("spec") or {}).get(
                "replicationState", ""
            ).lower() == "primary":
                return True
    return False


def _source_replication_gone(kubeconfig: str, *, deadline: float | None = None) -> bool:
    """True when the source spoke has no VolumeGroupReplication/VolumeReplication.

    Ramen deletes them itself once it gives up demoting the claims. While any
    still exists the demotion is in flight and the claims must not be touched.
    Any read failure returns False (unknown state).
    """
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    for resource in (
        "volumegroupreplications.replication.storage.openshift.io",
        "volumereplications.replication.storage.openshift.io",
    ):
        try:
            result = subprocess.run(  # noqa: S603
                [  # noqa: S607
                    "oc",
                    "get",
                    resource,
                    "-n",
                    _GITOPS_VMS_NAMESPACE,
                    "-o",
                    "name",
                ],
                capture_output=True,
                text=True,
                timeout=_bounded_timeout(20, deadline),
                check=False,
                env=env,
            )
        except (subprocess.TimeoutExpired, OSError):
            return False
        if result.returncode != 0 or result.stdout.strip():
            return False
    return True


def _full_wipe_if_workload_gone(
    kubeconfig: str,
    *,
    expected_source_cluster: str,
    drpc_name: str = "gitops-vm-protection",
    deadline: float | None = None,
    recovery_state: str | None = None,
) -> bool:
    """Opt in to storage recovery scoped to the triggering VRG.

    The legacy environment/helper names remain compatible. The recipient proves
    claim membership and pod absence, and uses conditional DV/PVC/PV mutations.
    Unknown membership is refused; this never authorizes namespace-wide teardown.
    """
    if _PRESERVE_REPLICAS or not _ALLOW_FULL_WIPE:
        return False
    if not _gitops_workload_gone(kubeconfig, deadline=deadline):
        return False
    print(
        f"  Workload gone; requesting storage recovery scoped to VRG {drpc_name!r}. "
        "The recipient must prove ownership and reject mounted claims."
    )
    _run_cleanup_non_primary_cluster(
        skip_pvcs=True,
        recovery_vrg=drpc_name,
        recovery_state=recovery_state,
        expected_source_cluster=expected_source_cluster,
        deadline=deadline,
        timeout_seconds=_RECOVERY_CLEANUP_TIMEOUT_SECONDS,
    )
    return True


def _try_full_wipe_for_stuck_vrg(
    kubeconfig: str,
    drpc_name: str,
    *,
    expected_source_cluster: str,
    deadline: float | None = None,
    recovery_state: str | None = None,
) -> bool:
    """Recover only proven source-replica storage for the stalled #2370 VRG.

    The downstream scoped recipient validates the VRG identity/state, claim
    ownership and pod usage before conditional DV/PVC/PV deletion.
    """
    if _PRESERVE_REPLICAS or not _FULL_WIPE_ON_STUCK_VRG:
        return False
    if not (
        _non_primary_vrg_demotion_stuck(kubeconfig, drpc_name, deadline=deadline)
        or _demotion_awaits_pvc_deletion(kubeconfig, drpc_name, deadline=deadline)
    ):
        return False
    print(
        "  Ramen VRG demotion is stuck (state=Unknown/Secondary; either DataReady="
        "False 'All PVCs not ready' or Ramen waiting for the PVCs to be deleted). "
        f"Requesting storage recovery scoped to {drpc_name!r} on the source spoke."
    )
    _run_cleanup_non_primary_cluster(
        skip_pvcs=True,
        recovery_vrg=drpc_name,
        recovery_state=recovery_state,
        expected_source_cluster=expected_source_cluster,
        deadline=deadline,
        timeout_seconds=_RECOVERY_CLEANUP_TIMEOUT_SECONDS,
    )
    return True


def _list_stuck_pvcs_on_non_primary(
    *, expected_source_cluster: str, deadline: float | None = None
) -> list[str] | None:
    """Ask the cleanup script which claims it classifies as stuck (read-only).

    Runs ``cleanup-gitops-vms-non-primary.sh --force --skip-pvcs
    --list-stuck-pvcs``, which deletes nothing. The classification lives in one
    place (claims in Terminating, or unprotected group members whose
    VolumeGroupReplication is gone — never a pod-mounted claim), so the test
    cannot drift from the destructive path. Returns None when the
    classification could not be produced, so callers never act on unknown
    state.
    """
    repo_root = _repo_root()
    script_path = repo_root / "scripts" / "cleanup-gitops-vms-non-primary.sh"
    if not script_path.exists():
        print(f"  Stuck-PVC fallback skipped: {script_path} not found")
        return None

    env = os.environ.copy()
    env["KUBECONFIG"] = HUB_KUBECONFIG
    try:
        result = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "bash",
                str(script_path),
                "--force",
                "--skip-pvcs",
                "--list-stuck-pvcs",
                "--expected-cluster",
                expected_source_cluster,
            ],
            cwd=repo_root,
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout=_bounded_timeout(120, deadline),
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"  Stuck-PVC classification failed: {exc}")
        return None
    if result.returncode != 0:
        print(
            "  Stuck-PVC classification failed "
            f"(exit={result.returncode}): {(result.stderr or '').strip()[:400]}"
        )
        return None
    return [
        line.split("=", 1)[1].strip()
        for line in result.stdout.splitlines()
        if line.startswith("STUCK_PVC=") and line.split("=", 1)[1].strip()
    ]


class _StuckPvcFallback:
    """One-shot escalation for PVCs stuck on the failed-over-from spoke.

    Fires only when every condition holds:
      1. no VirtualMachines and no virt-launcher pods remain on that spoke;
      2. the DRPC (status, cluster, phase, Protected condition) has been
         unchanged for ``no_progress_seconds``;
      3. the cleanup script classifies at least one claim as stuck.

    On success it runs ``--skip-pvcs --cleanup-stuck-pvcs`` exactly once per
    wait loop, logging the PVC names first. ``attempted`` records that so a
    later poll never repeats it.
    """

    def __init__(
        self,
        *,
        non_primary_kubeconfig: str,
        non_primary_cluster: str,
        no_progress_seconds: float,
    ):
        self.non_primary_kubeconfig = non_primary_kubeconfig
        self.non_primary_cluster = non_primary_cluster
        self.no_progress_seconds = no_progress_seconds
        self.attempted = False
        self._signature: tuple[str, ...] | None = None
        self._stable_since = time.monotonic()
        # The classification shells out to the cleanup script; re-check at most
        # once every _EVAL_INTERVAL_SECONDS while waiting.
        self._last_eval_at = float("-inf")

    def note(self, signature: tuple[str, ...]) -> float:
        """Record the current DR signature; return seconds it has been unchanged."""
        now = time.monotonic()
        if signature != self._signature:
            self._signature = signature
            self._stable_since = now
            return 0.0
        return now - self._stable_since

    def evaluate(self, *, stable_for: float) -> list[str] | None:
        """Return the stuck PVC names when every condition holds, else None."""
        if (
            _PRESERVE_REPLICAS
            or self.attempted
            or stable_for < self.no_progress_seconds
        ):
            return None
        now = time.monotonic()
        if now - self._last_eval_at < _STUCK_PVC_EVAL_INTERVAL_SECONDS:
            return None
        self._last_eval_at = now
        if not _gitops_workload_gone(self.non_primary_kubeconfig):
            return None
        stuck = _list_stuck_pvcs_on_non_primary(
            expected_source_cluster=self.non_primary_cluster
        )
        if not stuck:
            return None
        return stuck


def _drpc_progress_signature(backend: dict[str, str]) -> tuple[str, ...]:
    """Fields that identify a new backend reconciliation/protection step."""
    return tuple(
        backend.get(key, "")
        for key in (
            "phase",
            "progression",
            "protected",
            "protected_reason",
            "protected_message",
            "no_cluster_data_conflict",
            "no_cluster_data_conflict_reason",
        )
    )


class _StagedCleanupRecovery:
    """After a no-progress window, classify/clean claims, then wait before a wipe."""

    def __init__(self, kubeconfig: str, source_cluster: str, drpc_name: str):
        self.kubeconfig = kubeconfig
        self.source_cluster = source_cluster
        self.drpc_name = drpc_name
        self.classification_since: float | None = None
        self.targeted_attempted = False
        self.escalated = False
        self.last_eval_at = float("-inf")
        self.stall_polls = 0
        self.refusals = 0
        self._authorization_dir = tempfile.TemporaryDirectory(
            prefix="ramendr-recovery-"
        )
        self.recovery_state = str(Path(self._authorization_dir.name) / "selection.json")
        self.scoped_recovery_pending = False
        self.last_scoped_attempt_at = float("-inf")

    def reset_window(self) -> None:
        self.classification_since = None
        self.stall_polls = 0

    def recover_demotion_stall(
        self, backend: dict[str, str], *, deadline: float
    ) -> bool:
        """Act at once on a provably stalled demotion (no extra no-progress window).

        Ramen cannot leave WaitOnUserToCleanUp for a discovered app until the old
        primary's DataVolumes/PVCs are gone. The state is definitive when the
        workload is gone, Ramen has already deleted the replication objects, and
        the demoted VRG reports DataReady=False "All PVCs ... not ready" on
        consecutive polls. Recovery stays VRG-scoped (ownership and pod-usage
        proof in cleanup_claims.py); it never runs on an in-flight demotion.
        """
        if (
            _PRESERVE_REPLICAS
            or not _FULL_WIPE_ON_STUCK_VRG
            or self.escalated
            or _drpc_blocker_is_kube_objects(backend)
        ):
            self.stall_polls = 0
            return False
        if self.scoped_recovery_pending:
            return self._resume_scoped_recovery(deadline=deadline)
        if not (
            _gitops_workload_gone(self.kubeconfig, deadline=deadline)
            and (
                (
                    _source_replication_gone(self.kubeconfig, deadline=deadline)
                    and _non_primary_vrg_demotion_stuck(
                        self.kubeconfig, self.drpc_name, deadline=deadline
                    )
                )
                or _demotion_awaits_pvc_deletion(
                    self.kubeconfig, self.drpc_name, deadline=deadline
                )
            )
        ):
            self.stall_polls = 0
            return False
        self.stall_polls += 1
        if self.stall_polls < _DEMOTION_STALL_CONFIRM_POLLS:
            return False
        try:
            self.escalated = _try_full_wipe_for_stuck_vrg(
                self.kubeconfig,
                self.drpc_name,
                expected_source_cluster=self.source_cluster,
                recovery_state=self.recovery_state,
                deadline=deadline,
            )
        except AssertionError as exc:
            self._handle_recovery_refusal(exc, deadline=deadline)
            return False
        return self.escalated

    def _resume_scoped_recovery(self, *, deadline: float) -> bool:
        """Once scoped recovery starts, never downgrade to finalizer cleanup."""
        if (
            time.monotonic() - self.last_scoped_attempt_at
            < _STUCK_PVC_EVAL_INTERVAL_SECONDS
        ):
            return False
        self.last_scoped_attempt_at = time.monotonic()
        try:
            _run_cleanup_non_primary_cluster(
                skip_pvcs=True,
                recovery_vrg=self.drpc_name,
                expected_source_cluster=self.source_cluster,
                recovery_state=self.recovery_state,
                recovery_resume=True,
                deadline=deadline,
                timeout_seconds=_RECOVERY_CLEANUP_TIMEOUT_SECONDS,
            )
        except AssertionError as exc:
            self._handle_recovery_refusal(exc, deadline=deadline)
            return False
        self.scoped_recovery_pending = False
        self.escalated = True
        return True

    def _handle_recovery_refusal(self, exc: AssertionError, *, deadline: float) -> None:
        waiting_for_ramen = any(
            message in str(exc)
            for message in (
                "PVCs are still Terminating",
                "PV cleanup deferred until release",
            )
        )
        ownership_refusal = "No claim instances can be proven" in str(exc)
        if (
            not (waiting_for_ramen or ownership_refusal)
            or (
                not waiting_for_ramen
                and self.refusals >= _DEMOTION_RECOVERY_MAX_REFUSALS
            )
            or time.monotonic() >= deadline
        ):
            raise exc
        # This state survives progress/window resets. A later classifier must not
        # select these terminating claims for cleanup that strips finalizers.
        self.scoped_recovery_pending = True
        self.last_scoped_attempt_at = time.monotonic()
        self.refusals += 1
        self.stall_polls = 0
        reason = str(exc).split("stderr:", 1)[-1].strip()[:1500]
        print(
            f"  Scoped storage recovery pending; retrying within the DR deadline: {reason}"
        )

    def evaluate(self, backend: dict[str, str], *, deadline: float) -> None:
        now = time.monotonic()
        if _drpc_blocker_is_kube_objects(backend):
            self.stall_polls = 0
            return
        if (
            _PRESERVE_REPLICAS
            or self.escalated
            or now - self.last_eval_at < _STUCK_PVC_EVAL_INTERVAL_SECONDS
        ):
            return
        self.last_eval_at = now
        if self.scoped_recovery_pending:
            self._resume_scoped_recovery(deadline=deadline)
            return
        if not _gitops_workload_gone(self.kubeconfig, deadline=deadline):
            return
        stuck_pvcs = []
        if _STUCK_PVC_FALLBACK_ENABLED and not self.targeted_attempted:
            stuck_pvcs = _list_stuck_pvcs_on_non_primary(
                expected_source_cluster=self.source_cluster, deadline=deadline
            )
        if stuck_pvcs is None:
            return
        if self.classification_since is None:
            # Classification may be slow; the next window starts at completion.
            self.classification_since = time.monotonic()
        if stuck_pvcs:
            print(f"  Targeted cleanup on {self.source_cluster}: {stuck_pvcs}")
            _run_cleanup_non_primary_cluster(
                skip_pvcs=True,
                cleanup_stuck_pvcs=True,
                expected_source_cluster=self.source_cluster,
                deadline=deadline,
            )
            self.targeted_attempted = True
            self.classification_since = time.monotonic()
        elif (
            time.monotonic() - self.classification_since
            >= _STUCK_PVC_NO_PROGRESS_SECONDS
        ):
            try:
                self.escalated = _try_full_wipe_for_stuck_vrg(
                    self.kubeconfig,
                    self.drpc_name,
                    expected_source_cluster=self.source_cluster,
                    recovery_state=self.recovery_state,
                    deadline=deadline,
                ) or _full_wipe_if_workload_gone(
                    self.kubeconfig,
                    drpc_name=self.drpc_name,
                    expected_source_cluster=self.source_cluster,
                    recovery_state=self.recovery_state,
                    deadline=deadline,
                )
            except AssertionError as exc:
                self._handle_recovery_refusal(exc, deadline=deadline)


def _wait_for_failover_cleanup_release(
    drpc_page: DRPCPage,
    drpc_name: str,
    *,
    non_primary_kubeconfig: str,
    non_primary_cluster: str,
    timeout_ms: int = _FAILOVER_CLEANUP_TIMEOUT_MS,
    poll_interval_ms: int = 30_000,
) -> None:
    """Drive source release within one deadline, using backend evidence first.

    Run preserving cleanup once. Escalate only while cleanup remains required
    and its progress signature has been unchanged for the configured window.
    Classify stuck claims first, retrying unavailable reads at a bounded interval.
    Targeted deletion is one-shot. A full wipe requires another unchanged window
    after classification/targeted deletion; target kube-object blockers exclude both.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    first_cleanup_at: float | None = None
    cleanup_signature = None
    cleanup_attempted = False
    recovery = _StagedCleanupRecovery(
        non_primary_kubeconfig, non_primary_cluster, drpc_name
    )
    backend: dict[str, str] = {}
    state = {"status": "(unavailable)", "cluster": "(unavailable)"}
    source_vms = None
    released = {"failedover", "relocated", "completed", "deployed"}
    cleanup_states = {"waitonusertocleanup", "cleaningup", "waitforusertocleanup"}

    while time.monotonic() < deadline:
        try:
            backend = _get_drpc_protected_condition(deadline=deadline)
            progression = (
                backend.get("progression") or backend.get("phase") or ""
            ).strip()
            if recovery.scoped_recovery_pending:
                recovery._resume_scoped_recovery(deadline=deadline)
            if progression.lower() in released and not recovery.scoped_recovery_pending:
                _bounded_timeout(20, deadline)
                print(f"  Failover released by Ramen (progression={progression!r}).")
                return

            needs_cleanup = progression.lower() in cleanup_states
            # A missing UI row must not veto authoritative backend cleanup.
            status = "(backend cleanup)"
            if not needs_cleanup:
                try:
                    state = drpc_page.get_drpc_state(drpc_name)
                    status = state["status"].strip()
                    needs_cleanup = status.lower() in {
                        "waitonusertocleanup",
                        "action needed",
                        "protection error",
                    } or drpc_page.is_protection_error_status(status)
                except Exception as exc:  # noqa: BLE001 - UI row may reload
                    print(f"  [failover-wait] UI unavailable ({exc}); retrying")
                    status = "(unavailable)"
            _bounded_timeout(20, deadline)
            source_vms = _list_gitops_vm_names(
                non_primary_kubeconfig, deadline=deadline
            )
            signature = (status, *_drpc_progress_signature(backend))
            now = time.monotonic()
            print(
                f"  [failover-wait] progression={progression!r} dr_status={status!r} "
                f"source_vms={source_vms} remaining={max(0, deadline - now):.0f}s"
            )
            if not needs_cleanup:
                first_cleanup_at = None
                cleanup_signature = None
                recovery.reset_window()
            elif signature != cleanup_signature or first_cleanup_at is None:
                cleanup_signature = signature
                first_cleanup_at = now
                recovery.reset_window()

            if needs_cleanup and not cleanup_attempted:
                _run_cleanup_non_primary_cluster(
                    skip_pvcs=True,
                    expected_source_cluster=non_primary_cluster,
                    deadline=deadline,
                )
                cleanup_attempted = True
                first_cleanup_at = time.monotonic()
            elif (
                needs_cleanup
                and first_cleanup_at is not None
                and now - first_cleanup_at >= _STUCK_PVC_NO_PROGRESS_SECONDS
            ):
                recovery.evaluate(backend, deadline=deadline)
            if needs_cleanup and cleanup_attempted:
                recovery.recover_demotion_stall(backend, deadline=deadline)
        except _ReleaseDeadlineExpired:
            break
        except (subprocess.TimeoutExpired, _RetryableBackendReadError, OSError) as exc:
            print(f"  Backend read failed ({exc}); retrying within release deadline")

        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        drpc_page.page.wait_for_timeout(min(poll_interval_ms, remaining_ms))

    pytest.fail(
        "Failover did not leave WaitOnUserToCleanUp within "
        f"{timeout_ms // 1000}s. Last observed backend={backend!r}, "
        f"UI={state!r}, source_vms={source_vms!r}. "
        "Check the DRPC Protected message and the non-primary cleanup output."
    )


def _wait_for_failover_terminal_status(
    drpc_page: DRPCPage,
    drpc_name: str,
    *,
    expected_cluster: str = "ocp-secondary",
    timeout_ms: int = 900_000,
    poll_interval_ms: int = 15_000,
    cleanup_grace_seconds: float = 60.0,
) -> None:
    """Wait for the terminal post-failover UI status, tolerating VRG settling.

    After the non-primary cleanup Ramen can briefly report
    ``WaitOnUserToCleanUp`` again (or the target VRG can stay in
    ``Replicating`` for one 5-minute snapshot cycle). Those are transitional,
    not failures: keep polling instead of tripping on the first unexpected
    label. If Ramen asks for source cleanup again, drive one additional
    cleanup pass -- the initial pass was already run by
    ``_wait_for_failover_cleanup_release`` before this wait.
    """
    deadline = time.monotonic() + (timeout_ms / 1000)
    cleanup_runs = 0
    # Give the initial cleanup pass (run by _wait_for_failover_cleanup_release)
    # time to settle before considering a second one.
    last_cleanup_at = time.monotonic()
    last_reported: tuple[str, str, str] | None = None
    backend: dict[str, str] = {}

    while time.monotonic() < deadline:
        try:
            state = drpc_page.get_drpc_state(drpc_name)
        except Exception as exc:  # noqa: BLE001 - table can reload mid-failover
            print(f"  [failover-terminal] DRPC row read failed ({exc}); retrying")
            drpc_page.page.wait_for_timeout(poll_interval_ms)
            continue
        status = state["status"].strip()
        cluster = state["cluster"].strip()
        try:
            backend = _get_drpc_protected_condition(deadline=deadline)
        except _ReleaseDeadlineExpired:
            break
        except (subprocess.TimeoutExpired, _RetryableBackendReadError, OSError) as exc:
            print(f"  [failover-terminal] Backend read failed ({exc}); retrying")
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms > 0:
                drpc_page.page.wait_for_timeout(min(poll_interval_ms, remaining_ms))
            continue
        progression = (backend.get("progression") or backend.get("phase") or "").strip()
        progression_lower = progression.lower()

        report = (status, cluster, progression)
        if report != last_reported:
            remaining = max(0, int(deadline - time.monotonic()))
            print(
                f"  [failover-terminal] status={status!r} cluster={cluster!r} "
                f"progression={progression!r} remaining={remaining}s"
            )
            last_reported = report

        if cluster == expected_cluster and _FAILOVER_TERMINAL_STATUS_RE.search(status):
            return

        needs_cleanup = (
            _FAILOVER_CLEANUP_STATUS_RE.search(status) is not None
            or progression_lower
            in {"waitonusertocleanup", "cleaningup", "waitforusertocleanup"}
            or drpc_page.is_protection_error_status(status)
        )
        if (
            needs_cleanup
            and cleanup_runs == 0
            and (time.monotonic() - last_cleanup_at) > cleanup_grace_seconds
        ):
            print(
                "  [failover-terminal] Ramen is still asking for non-primary "
                "cleanup — running it once more"
            )
            _run_cleanup_non_primary_cluster(
                skip_pvcs=True,
                expected_source_cluster=_non_primary_cluster_for(expected_cluster),
                deadline=deadline,
            )
            cleanup_runs += 1
            last_cleanup_at = time.monotonic()

        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        drpc_page.page.wait_for_timeout(min(poll_interval_ms, remaining_ms))

    try:
        state = drpc_page.get_drpc_state(drpc_name)
    except Exception:  # noqa: BLE001 - already failing; report best-effort state
        state = {"status": "(unreadable)", "cluster": "(unreadable)"}
    pytest.fail(
        f"DRPC '{drpc_name}' did not reach a terminal failover status on "
        f"'{expected_cluster}' within {timeout_ms // 1000}s: "
        f"status={state['status']!r} cluster={state['cluster']!r} "
        f"progression={(backend.get('progression') or backend.get('phase'))!r} "
        f"source_vms={_list_gitops_vm_names(_non_primary_kubeconfig_for(expected_cluster))}. "
        "Check the DRPC Protected message and the non-primary cleanup output."
    )


def _wait_for_drpc_healthy_with_recovery(
    drpc_page: DRPCPage,
    drpc_name: str,
    *,
    expected_cluster: str,
    cleanup_skip_pvcs: bool = True,
    allow_stuck_pvc_cleanup: bool = False,
    timeout_ms: int = 1_800_000,
):
    """Wait for Healthy DR status, running cleanup when protection/action-needed appears.

    Protection error is usually transient after manual cleanup: Ramen reports
    conflicting workload data on the non-primary cluster until that spoke is
    cleaned and reconciliation completes.

    cleanup_skip_pvcs: when True, DV/VM-owned and VGR-protected PVC/PV deletion is
    skipped during recovery cleanup, but unmanaged leftovers are still removed.
    Must be True after failover (former primary) and during relocate (secondary)
    so Ramen can finish VGR demotion/promotion.

    allow_stuck_pvc_cleanup: enable the one-shot _StuckPvcFallback for claims the
    cleanup script classifies as stuck. Only the post-failover/relocate waits
    enable it; the periodic cleanup itself never deletes still-demoting replicas.
    """
    poll_interval_ms = 30_000
    deadline = time.monotonic() + (timeout_ms / 1000)
    last_cleanup_at = 0.0
    cleanup_started_at: float | None = None
    cleanup_signature = None
    recovery = _StagedCleanupRecovery(
        _non_primary_kubeconfig_for(expected_cluster),
        _non_primary_cluster_for(expected_cluster),
        drpc_name,
    )
    stuck_fallback = None
    if (
        allow_stuck_pvc_cleanup
        and _STUCK_PVC_FALLBACK_ENABLED
        and not _PRESERVE_REPLICAS
    ):
        stuck_fallback = _StuckPvcFallback(
            non_primary_kubeconfig=_non_primary_kubeconfig_for(expected_cluster),
            non_primary_cluster=_non_primary_cluster_for(expected_cluster),
            no_progress_seconds=_STUCK_PVC_NO_PROGRESS_SECONDS,
        )

    state = {"status": "(unavailable)", "cluster": "(unavailable)"}
    backend: dict[str, str] = {}
    last_read_error = None
    while time.monotonic() < deadline:
        try:
            state = drpc_page.get_drpc_state(drpc_name)
        except Exception as exc:  # noqa: BLE001 - row may reload mid-DR
            last_read_error = str(exc)
            print(f"  [healthy-wait] UI read failed ({exc}); retrying")
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms > 0:
                drpc_page.page.wait_for_timeout(min(poll_interval_ms, remaining_ms))
            continue
        status = state["status"].strip()
        status_lower = status.lower()
        cluster = state["cluster"].strip()

        try:
            backend = _get_drpc_protected_condition(deadline=deadline)
        except _ReleaseDeadlineExpired:
            break
        except (subprocess.TimeoutExpired, _RetryableBackendReadError, OSError) as exc:
            last_read_error = str(exc)
            print(f"  [healthy-wait] Backend read failed ({exc}); retrying")
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms > 0:
                drpc_page.page.wait_for_timeout(min(poll_interval_ms, remaining_ms))
            continue
        try:
            if recovery.scoped_recovery_pending:
                recovery._resume_scoped_recovery(deadline=deadline)
        except _ReleaseDeadlineExpired:
            break
        if (
            cluster == expected_cluster
            and status_lower == "healthy"
            and not recovery.scoped_recovery_pending
        ):
            if backend["protected"] == "True":
                phase = backend.get("phase", "")
                # Settled phases: Relocated (after relocate) or Deployed (fresh/no action)
                # on primary; FailedOver on secondary. These are terminal until the next
                # DR action — Ramen does not auto-transition Relocated→Deployed.
                if expected_cluster == "ocp-primary":
                    if phase in {"Deployed", "Relocated"}:
                        return
                    print(
                        f"  UI Healthy + Protected=True but backend phase={phase!r}; "
                        "waiting for Deployed/Relocated on primary..."
                    )
                else:
                    if phase == "FailedOver":
                        return
                    print(
                        f"  UI Healthy + Protected=True but backend phase={phase!r}; "
                        "waiting for FailedOver on secondary..."
                    )
            if backend["protected_reason"] == "Error":
                print(
                    "WARNING: UI is Healthy but DRPC Protected=False; "
                    f"reason={backend['protected_reason']!r} "
                    f"message={backend['protected_message']!r}"
                )

        needs_cleanup = status_lower in {
            "waitonusertocleanup",
            "action needed",
            "protection error",
        } or drpc_page.is_protection_error_status(status)

        if needs_cleanup:
            now = time.monotonic()
            signature = (status_lower, cluster, *_drpc_progress_signature(backend))
            if cleanup_started_at is None or signature != cleanup_signature:
                cleanup_started_at = now
                cleanup_signature = signature
            elif (
                cleanup_skip_pvcs
                and not _drpc_blocker_is_kube_objects(backend)
                and not recovery.escalated
                and not recovery.scoped_recovery_pending
                and (now - cleanup_started_at) >= _STUCK_PVC_NO_PROGRESS_SECONDS
            ):
                try:
                    recovery.escalated = _try_full_wipe_for_stuck_vrg(
                        recovery.kubeconfig,
                        drpc_name,
                        expected_source_cluster=recovery.source_cluster,
                        deadline=deadline,
                        recovery_state=recovery.recovery_state,
                    )
                except AssertionError as exc:
                    recovery._handle_recovery_refusal(exc, deadline=deadline)
                if recovery.escalated or recovery.scoped_recovery_pending:
                    last_cleanup_at = now
            if (now - last_cleanup_at) > 60:
                print(
                    f"DR status {status!r} on {cluster!r} — running non-primary cleanup"
                )
                _run_cleanup_non_primary_cluster(
                    skip_pvcs=cleanup_skip_pvcs,
                    expected_source_cluster=_non_primary_cluster_for(expected_cluster),
                    deadline=deadline,
                )
                last_cleanup_at = now
        else:
            cleanup_started_at = None
            cleanup_signature = None

        if stuck_fallback is not None and not recovery.scoped_recovery_pending:
            stable_for = stuck_fallback.note(
                (
                    status_lower,
                    cluster,
                    *_drpc_progress_signature(backend),
                )
            )
            action_needed = needs_cleanup or backend.get("protected") == "False"
            if action_needed and _drpc_blocker_is_kube_objects(backend):
                print(
                    "  DRPC is blocked on kube-object protection; not escalating "
                    "to --cleanup-stuck-pvcs."
                )
                action_needed = False
            if action_needed:
                stuck_pvcs = stuck_fallback.evaluate(stable_for=stable_for)
                if stuck_pvcs:
                    print(
                        f"DRPC '{drpc_name}' unchanged for {stable_for:.0f}s with no "
                        f"workload left on {stuck_fallback.non_primary_cluster} — "
                        "running one-shot --cleanup-stuck-pvcs for: "
                        + ", ".join(stuck_pvcs)
                    )
                    _run_cleanup_non_primary_cluster(
                        skip_pvcs=True,
                        cleanup_stuck_pvcs=True,
                        expected_source_cluster=stuck_fallback.non_primary_cluster,
                    )
                    stuck_fallback.attempted = True
                    last_cleanup_at = time.monotonic()

        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        drpc_page.page.wait_for_timeout(min(poll_interval_ms, remaining_ms))

    pytest.fail(
        f"DRPC '{drpc_name}' did not reach a settled state on cluster "
        f"'{expected_cluster}' within {timeout_ms // 1000}s. "
        f"Last observed UI={state!r}, backend={backend!r}, read_error={last_read_error!r}. "
        "Check DRPC Protected condition and backend VRG/Ceph mirroring status."
    )


def _run_force_full_sanity_dr_flow(
    drpc_page: DRPCPage,
    drpc_name: str = "gitops-vm-protection",
):
    """Run the full failover → relocate cycle with no resume shortcuts.

    Always executes (and reports) both scenarios -- there is no resume logic
    in this flow. Each scenario is reported independently via
    ``jira_test_case_result``, using the same manual ``start()`` /
    ``close_success()`` / ``close_failure()`` pattern as the adaptive/resume
    flow below (rather than a bare ``with`` block spanning dialog
    validation too): a boundary is only ever closed with **FAIL** if this
    invocation successfully returned from ``click_failover_initiate()`` /
    ``click_relocate_initiate()`` before waiting for the dialog to close.
    A precondition/dialog-validation failure before that point re-raises and
    optionally reports BLOCKED when JIRA_REPORT_BLOCKED is enabled. It can
    never report FAIL.
    """
    jira_client, jira_config, run_id = _jira_reporting_setup()

    # --- VIRTDR-392 (failover_primary_to_secondary) Jira boundary starts.
    failover_reporter = jira_test_case_result(
        "failover_primary_to_secondary",
        scenario="Failover primary to secondary",
        run_id=run_id,
        client=jira_client,
        config=jira_config,
        test_function=_JIRA_TEST_FUNCTION,
    ).start()
    failover_initiated = False
    try:
        drpc_page.assert_drpc(
            drpc_name,
            expected_policy=_VM_DRPOLICY,
            expected_cluster="ocp-primary",
        )
        drpc_page.assert_drpc_actions_menu(drpc_name)

        drpc_page.open_failover_dialog(drpc_name)
        drpc_page.assert_failover_dialog_contents()
        drpc_page.cancel_failover_dialog()

        drpc_page.open_failover_dialog(drpc_name)
        drpc_page.assert_failover_dialog_contents()
        _save_hammerdb_baseline_snapshot(phase="failover")
        failover_started_at = time.monotonic()
        failover_initiated_utc = datetime.now(timezone.utc)
        drpc_page.click_failover_initiate()
        failover_initiated = True
        drpc_page.wait_for_failover_dialog_closed()

        try:
            drpc_page.wait_for_failover_progress_state(drpc_name)
            drpc_page.open_failover_progress_popover(drpc_name)
            drpc_page.assert_failover_progress_popover(
                expected_target_cluster="ocp-secondary"
            )
        except AssertionError:
            pass

        # Ramen can go FailingOver -> WaitOnUserToCleanUp without the UI ever
        # showing FailedOver. Drive the non-primary cleanup first; the terminal
        # wait below tolerates the VRG settle window after it.
        _wait_for_failover_cleanup_release(
            drpc_page,
            drpc_name,
            non_primary_kubeconfig=PRIMARY_KUBECONFIG,
            non_primary_cluster="ocp-primary",
        )
        _wait_for_failover_terminal_status(
            drpc_page,
            drpc_name,
            expected_cluster="ocp-secondary",
            timeout_ms=900_000,
        )
        # RTO ends when all VMs are Running with SSH services on the secondary,
        # confirmed by both the Kubernetes API signal and an in-cluster TCP probe.
        failover_ssh_ips = _wait_for_vms_running_with_ssh_service(
            SECONDARY_KUBECONFIG, cluster_name="ocp-secondary"
        )
        _probe_ssh_via_pod(SECONDARY_KUBECONFIG, failover_ssh_ips)
        _assert_rto_within_standard(phase="failover", started_at=failover_started_at)
        _wait_for_drpc_healthy_with_recovery(
            drpc_page,
            drpc_name,
            expected_cluster="ocp-secondary",
            cleanup_skip_pvcs=True,
            allow_stuck_pvc_cleanup=True,
            timeout_ms=_DRPC_HEALTHY_TIMEOUT_MS,
        )
        _assert_managed_clusters_available()
        _run_dr_data_validation(phase="failover", initiated_utc=failover_initiated_utc)
    except (Exception, pytest.fail.Exception) as exc:
        # Only report FAIL for a DR action this invocation actually
        # initiated -- never for a precondition/dialog-validation/baseline
        # failure that preceded click_failover_initiate().
        if failover_initiated:
            failover_reporter.close_failure(exc)
        else:
            failover_reporter.close_precondition_failure(exc)
        raise
    else:
        failover_reporter.close_success()
    # --- VIRTDR-392 Jira boundary ends (PASS committed before relocate starts).

    # --- VIRTDR-389 (relocate_secondary_to_primary) Jira boundary starts.
    relocate_reporter = jira_test_case_result(
        "relocate_secondary_to_primary",
        scenario="Relocate secondary to primary",
        run_id=run_id,
        client=jira_client,
        config=jira_config,
        test_function=_JIRA_TEST_FUNCTION,
    ).start()
    relocate_initiated = False
    try:
        state_before_relocate = drpc_page.get_drpc_state(drpc_name)
        assert state_before_relocate["cluster"] == "ocp-secondary", (
            "Expected DRPC on ocp-secondary before relocate, got "
            f"{state_before_relocate['cluster']!r}"
        )
        assert state_before_relocate["status"].strip().lower() == "healthy", (
            "Expected DR status Healthy before relocate — DRPC must be Protected=True "
            "before triggering relocate to avoid Ceph split-brain. Got "
            f"{state_before_relocate['status']!r}"
        )

        _require_hammerdb_oltp_recording(force=True)
        drpc_page.open_relocate_dialog(drpc_name)
        drpc_page.assert_relocate_dialog_contents()
        _save_hammerdb_baseline_snapshot(phase="relocate")
        relocate_started_at = time.monotonic()
        relocate_initiated_utc = datetime.now(timezone.utc)
        drpc_page.click_relocate_initiate()
        relocate_initiated = True
        drpc_page.wait_for_relocate_dialog_closed()

        _relocate_best_effort_progress(drpc_page, drpc_name)
        _wait_for_relocate_secondary_cleared(
            drpc_page,
            drpc_name,
            timeout_ms=_RELOCATE_COMPLETE_TIMEOUT_MS,
        )

        drpc_page.wait_for_relocate_complete_state(
            drpc_name,
            expected_cluster="ocp-primary",
            timeout_ms=_RELOCATE_COMPLETE_TIMEOUT_MS,
        )
        relocate_ssh_ips = _wait_for_vms_running_with_ssh_service(
            PRIMARY_KUBECONFIG, cluster_name="ocp-primary"
        )
        _probe_ssh_via_pod(PRIMARY_KUBECONFIG, relocate_ssh_ips)
        _assert_rto_within_standard(phase="relocate", started_at=relocate_started_at)
        _wait_for_drpc_healthy_with_recovery(
            drpc_page,
            drpc_name,
            expected_cluster="ocp-primary",
            cleanup_skip_pvcs=True,
            allow_stuck_pvc_cleanup=True,
            timeout_ms=_DRPC_HEALTHY_TIMEOUT_MS,
        )
        _assert_managed_clusters_available()
        _run_dr_data_validation(phase="relocate", initiated_utc=relocate_initiated_utc)
    except (Exception, pytest.fail.Exception) as exc:
        # Only report FAIL for a DR action this invocation actually
        # initiated -- never for a precondition/dialog-validation/baseline
        # failure that preceded click_relocate_initiate().
        if relocate_initiated:
            relocate_reporter.close_failure(exc)
        else:
            relocate_reporter.close_precondition_failure(exc)
        raise
    else:
        relocate_reporter.close_success()
    # --- VIRTDR-389 Jira boundary ends.


def _require_ui_credentials():
    """Skip the calling test if BASE_URL, HUB_USERNAME, or HUB_PASSWORD are unset."""
    if not BASE_URL:
        pytest.skip(
            "BASE_URL is empty — set BASE_DOMAIN or RAMENDR_BASE_URL before running UI tests"
        )
    missing = [
        name
        for name, val in [
            ("RAMENDR_HUB_USERNAME", HUB_USERNAME),
            ("RAMENDR_HUB_PASSWORD", HUB_PASSWORD),
        ]
        if not val
    ]
    if missing:
        pytest.skip(f"Required env var(s) not set: {', '.join(missing)}")


def _wait_until_hammerdb_oltp_ready(snapshot_root: Path) -> None:
    """Poll until every VM passes readiness and advances TPC-C between samples."""
    deadline = time.monotonic() + _HAMMERDB_OLTP_SETTLE_TIMEOUT_SECONDS
    last_error = "HammerDB OLTP did not become ready (no snapshot collected yet)"
    attempt = 0
    previous_snapshot_dir = None
    collect_cap = float(os.getenv("RAMENDR_DR_COLLECT_TIMEOUT_SECONDS", "600"))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        attempt += 1
        snapshot_dir = snapshot_root / f"settle-{attempt}"
        collect_timeout = min(remaining, collect_cap)
        try:
            collected = collect_db_snapshot(
                kubeconfig=HUB_KUBECONFIG,
                out_dir=snapshot_dir,
                skip_audit_refresh=True,
                status_only=True,
                timeout=collect_timeout,
            )
        except subprocess.TimeoutExpired:
            last_error = (
                f"snapshot collect exceeded remaining settle time "
                f"({collect_timeout:.0f}s)"
            )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(_HAMMERDB_OLTP_SETTLE_POLL_SECONDS, remaining))
            continue
        if collected.returncode == 0:
            try:
                assert_all_hammerdb_snapshots_ready(
                    snapshot_dir,
                    previous_snapshot_dir=previous_snapshot_dir,
                    max_age_sec=_HAMMERDB_OLTP_FRESHNESS_MAX_AGE_SECONDS,
                )
                return
            except AssertionError as exc:
                last_error = str(exc)
            previous_snapshot_dir = snapshot_dir
        else:
            last_error = (
                f"snapshot collect failed:\n{collected.stdout}\n{collected.stderr}"
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_HAMMERDB_OLTP_SETTLE_POLL_SECONDS, remaining))
    pytest.fail(
        "HammerDB OLTP did not start recording within "
        f"{_HAMMERDB_OLTP_SETTLE_TIMEOUT_SECONDS:.0f}s.\n{last_error}"
    )


def _require_hammerdb_oltp_recording(*, force: bool = False) -> None:
    """Require live HammerDB writers and a successful later replication sync."""
    global _hammerdb_oltp_synced
    if not hammerdb_mode_active() or _SKIP_DR_TIMESTAMP_VALIDATION:
        return
    if _hammerdb_oltp_started and _hammerdb_oltp_synced and not force:
        return
    _hammerdb_oltp_synced = False
    with tempfile.TemporaryDirectory(prefix="hammerdb-oltp-check-") as raw:
        try:
            _wait_until_hammerdb_oltp_ready(Path(raw))
        except pytest.fail.Exception as exc:
            if _hammerdb_oltp_started:
                raise
            pytest.fail(
                f"{exc}\nRun test_hammerdb_oltp_ready_before_dr first, or "
                "./scripts/dr-validation/start-hammerdb-load-incluster.sh."
            )
    _wait_for_sync_after_load(datetime.now(timezone.utc))
    _hammerdb_oltp_synced = True


@pytest.fixture(scope="module")
def stop_hammerdb_load_after_sanity():
    """Stop HammerDB writers after this module if this session started them."""
    yield
    if not _hammerdb_oltp_started:
        return
    last = None
    for attempt in range(1, 4):
        last = stop_hammerdb_load(kubeconfig=HUB_KUBECONFIG)
        if last.returncode == 0:
            return
        print(
            f"WARNING: HammerDB load stop attempt {attempt}/3 failed "
            f"(exit={last.returncode}); retrying..."
        )
        time.sleep(5)
    assert last is not None
    pytest.fail(
        "Failed to stop HammerDB load after sanity "
        f"(last exit={last.returncode}).\n{last.stdout}\n{last.stderr}"
    )


@pytest.mark.smoke
@pytest.mark.requires_stage
@pytest.mark.skipif(
    not has_vm_drpc(),
    reason=(
        "Partner variants do not deploy the VM DRPolicy "
        f"({_VM_DRPOLICY}) / gitops-vm-protection"
    ),
)
@pytest.mark.usefixtures("stop_hammerdb_load_after_sanity")
class TestUiSanity:
    """Verify the core Disaster Recovery UI flow is reachable and healthy."""

    def test_hammerdb_oltp_ready_before_dr(self, page, tmp_path):
        """Start HammerDB writers after DRPC is Healthy; wait until audit is live."""
        global _hammerdb_oltp_started, _hammerdb_oltp_synced
        if not hammerdb_mode_active():
            pytest.skip("HammerDB DR validation is disabled")
        if _SKIP_DR_TIMESTAMP_VALIDATION:
            pytest.skip("DR validation skipped")
        _require_ui_credentials()

        login_page = LoginPage(page)
        login_page.open(BASE_URL)
        login_page.assert_page_loaded()
        login_page.login(HUB_USERNAME, HUB_PASSWORD)

        dashboard = DashboardPage(page)
        dashboard.assert_page_loaded()
        dashboard.dismiss_welcome_if_present()

        drpc_page = DRPCPage(page)
        drpc_page.navigate(BASE_URL)
        drpc_page.assert_in_disaster_recovery_view()
        drpc_page.navigate_protected_applications_tab()

        state = drpc_page.get_drpc_state("gitops-vm-protection")
        expected_cluster = state["cluster"] or "ocp-primary"
        print(
            "Waiting for DRPC Protected/settled before starting HammerDB OLTP "
            f"(status={state['status']!r} cluster={expected_cluster!r})."
        )
        _wait_for_drpc_healthy_with_recovery(
            drpc_page,
            "gitops-vm-protection",
            expected_cluster=expected_cluster,
            timeout_ms=_DRPC_HEALTHY_TIMEOUT_MS,
        )

        _hammerdb_oltp_synced = False
        _hammerdb_oltp_started = True
        started = start_hammerdb_load(kubeconfig=HUB_KUBECONFIG)
        assert started.returncode == 0, (
            "Failed to start HammerDB autopilot + audit on edge VMs.\n"
            f"stdout:\n{started.stdout}\n"
            f"stderr:\n{started.stderr}"
        )
        _wait_until_hammerdb_oltp_ready(tmp_path / "hammerdb-oltp")
        _wait_for_sync_after_load(datetime.now(timezone.utc))
        _hammerdb_oltp_synced = True

    def test_sanity_disaster_recovery_ui(self, page):
        """Sanity DR UI walkthrough after smoke: reach DR view and verify actions."""
        precondition_scenario = None
        try:
            _require_ui_credentials()
            _require_hammerdb_oltp_recording()

            login_page = LoginPage(page)
            login_page.open(BASE_URL)
            login_page.assert_page_loaded()
            login_page.login(HUB_USERNAME, HUB_PASSWORD)

            dashboard = DashboardPage(page)
            dashboard.assert_page_loaded()
            dashboard.dismiss_welcome_if_present()

            drpc_page = DRPCPage(page)
            drpc_page.navigate(BASE_URL)
            drpc_page.assert_in_disaster_recovery_view()

            # --- Policies tab ---
            drpc_page.navigate_policies_tab()
            drpc_page.assert_drpolicy(
                _VM_DRPOLICY,
                expected_status="Validated",
                expected_applications="1 Application",
            )

            # --- Protected applications tab ---
            drpc_page.navigate_protected_applications_tab()
            state = drpc_page.get_drpc_state("gitops-vm-protection")
            assert state["policy"] == _VM_DRPOLICY, (
                f"DRPC 'gitops-vm-protection' policy mismatch: {state['policy']!r} "
                f"(expected {_VM_DRPOLICY!r})"
            )

            drpc_backend = _get_drpc_protected_condition()
            drpc_phase = (drpc_backend.get("phase") or "").strip()
            if state["cluster"] == "ocp-primary" and (
                drpc_phase == "Deployed"
                or (_FORCE_FULL_SANITY and drpc_phase == "Relocated")
            ):
                precondition_scenario = "failover_primary_to_secondary"
            elif (
                not _FORCE_FULL_SANITY
                and state["cluster"] == "ocp-secondary"
                and drpc_phase == "FailedOver"
            ):
                precondition_scenario = "relocate_secondary_to_primary"
            # Fresh deploy: UI is Critical while ClusterDataProtected is Uploading.
            if (
                state["cluster"] == "ocp-primary"
                and drpc_phase in {"", "Deployed"}
                and state["status"].strip().lower() != "healthy"
            ):
                print(
                    "DR status is not Healthy yet; waiting for cluster-data protection "
                    f"(status={state['status']!r} protected={drpc_backend.get('protected')!r} "
                    f"reason={drpc_backend.get('protected_reason')!r})."
                )
                _wait_for_drpc_healthy_with_recovery(
                    drpc_page,
                    "gitops-vm-protection",
                    expected_cluster="ocp-primary",
                    timeout_ms=_DRPC_HEALTHY_TIMEOUT_MS,
                )
                state = drpc_page.get_drpc_state("gitops-vm-protection")
                drpc_backend = _get_drpc_protected_condition()
                drpc_phase = (drpc_backend.get("phase") or "").strip()

            if _FORCE_FULL_SANITY:
                assert state["cluster"] == "ocp-primary", (
                    "RAMENDR_SANITY_FORCE_FULL requires gitops-vm-protection on "
                    f"ocp-primary before starting; got cluster={state['cluster']!r} "
                    f"status={state['status']!r}"
                )
        except (Exception, pytest.fail.Exception) as exc:
            scenario = precondition_scenario or _startup_precondition_scenario()
            _report_startup_precondition_failure(scenario, exc)
            raise

        if _FORCE_FULL_SANITY:
            _run_force_full_sanity_dr_flow(drpc_page)
            return

        status_lower_initial = state["status"].strip().lower()
        on_primary = state["cluster"] == "ocp-primary"
        on_secondary = state["cluster"] == "ocp-secondary"

        post_relocate = on_primary and drpc_phase == "Relocated"
        post_failover = on_secondary and drpc_phase == "FailedOver"
        ready_for_failover = (
            on_primary
            and status_lower_initial == "healthy"
            and drpc_phase in {"", "Deployed"}
        )
        is_already_completed = False
        failover_initiated = False
        failover_started_at: float | None = None
        failover_initiated_utc: datetime | None = None
        relocate_started_at: float | None = None
        relocate_initiated_utc: datetime | None = None
        relocate_was_initiated = False

        # Independent Jira Test Result boundaries for this invocation. Each
        # starts out None and opens before its scenario's preconditions.
        # Initiated actions report PASS/FAIL; failed preconditions optionally
        # report BLOCKED. Completed phases skipped on resume are not reported.
        jira_client, jira_config, run_id = _jira_reporting_setup()
        failover_reporter = None
        relocate_reporter = None

        # Everything below is one try/except so that ANY exception -- no
        # matter which branch/step it comes from -- reports FAIL for
        # whichever scenario boundary is still open (i.e. hasn't already
        # been closed with a PASS) before re-raising. A boundary that
        # already closed successfully (e.g. failover PASS, before relocate
        # even starts) is never retroactively marked FAIL by a later,
        # independent relocate failure.
        try:
            if post_failover:
                # Resume validation is a precondition for the upcoming relocate.
                relocate_reporter = jira_test_case_result(
                    "relocate_secondary_to_primary",
                    scenario="Relocate secondary to primary",
                    run_id=run_id,
                    client=jira_client,
                    config=jira_config,
                    test_function=_JIRA_TEST_FUNCTION,
                ).start()
            # Fresh flow: healthy on primary, then trigger failover.
            if ready_for_failover:
                # This invocation is genuinely driving failover -- open its
                # independent Jira boundary now (dialog validation onward).
                # See docs/jira-test-result-reporting.md for why post_failover
                # resume never reaches this branch and so never opens one.
                failover_reporter = jira_test_case_result(
                    "failover_primary_to_secondary",
                    scenario="Failover primary to secondary",
                    run_id=run_id,
                    client=jira_client,
                    config=jira_config,
                    test_function=_JIRA_TEST_FUNCTION,
                ).start()

                drpc_page.assert_drpc(
                    "gitops-vm-protection",
                    expected_policy=_VM_DRPOLICY,
                    expected_cluster="ocp-primary",
                )
                drpc_page.assert_drpc_actions_menu("gitops-vm-protection")

                # --- Failover popup (cancel path) ---
                drpc_page.open_failover_dialog("gitops-vm-protection")
                drpc_page.assert_failover_dialog_contents()
                drpc_page.cancel_failover_dialog()

                # --- Failover popup (initiate path) ---
                drpc_page.open_failover_dialog("gitops-vm-protection")
                drpc_page.assert_failover_dialog_contents()

                _save_hammerdb_baseline_snapshot(phase="failover")
                failover_started_at = time.monotonic()
                failover_initiated_utc = datetime.now(timezone.utc)
                drpc_page.click_failover_initiate()
                failover_initiated = True
                drpc_page.wait_for_failover_dialog_closed()
            elif post_failover:
                is_already_completed = status_lower_initial in {
                    "failedover",
                    "failover complete",
                    "healthy",
                    "protection error",
                }
            elif post_relocate:
                pass
            else:
                assert state["cluster"] in {"ocp-primary", "ocp-secondary"}, (
                    "Unexpected DRPC cluster before DR progression checks: "
                    f"{state['cluster']!r} phase={drpc_phase!r} status={state['status']!r}"
                )

            run_failover_phase = (
                failover_initiated or post_failover
            ) and not post_relocate

            if run_failover_phase and (
                failover_initiated or (post_failover and not is_already_completed)
            ):
                # Best-effort failover progress path.
                try:
                    drpc_page.wait_for_failover_progress_state("gitops-vm-protection")
                    drpc_page.open_failover_progress_popover("gitops-vm-protection")
                    drpc_page.assert_failover_progress_popover(
                        expected_target_cluster="ocp-secondary"
                    )
                except AssertionError:
                    pass

            if run_failover_phase:
                # --- Wait for failover completion + healthy (up to 15 minutes) ---
                # Drive cleanup before waiting for a terminal UI status: Ramen
                # can skip the FailedOver label and park in WaitOnUserToCleanUp.
                _wait_for_failover_cleanup_release(
                    drpc_page,
                    "gitops-vm-protection",
                    non_primary_kubeconfig=PRIMARY_KUBECONFIG,
                    non_primary_cluster="ocp-primary",
                )
                _wait_for_failover_terminal_status(
                    drpc_page,
                    "gitops-vm-protection",
                    expected_cluster="ocp-secondary",
                    timeout_ms=900_000,
                )
                # RTO ends when all VMs are Running with SSH services on the secondary,
                # confirmed by both the K8s API signal and an in-cluster TCP probe.
                failover_ssh_ips = _wait_for_vms_running_with_ssh_service(
                    SECONDARY_KUBECONFIG, cluster_name="ocp-secondary"
                )
                _probe_ssh_via_pod(SECONDARY_KUBECONFIG, failover_ssh_ips)
                _assert_rto_within_standard(
                    phase="failover", started_at=failover_started_at
                )
                _wait_for_drpc_healthy_with_recovery(
                    drpc_page,
                    "gitops-vm-protection",
                    expected_cluster="ocp-secondary",
                    cleanup_skip_pvcs=True,
                    allow_stuck_pvc_cleanup=True,
                    timeout_ms=_DRPC_HEALTHY_TIMEOUT_MS,
                )

                # --- Cluster health check before relocate ---
                _assert_managed_clusters_available()
                _run_dr_data_validation(
                    phase="failover", initiated_utc=failover_initiated_utc
                )

                # VIRTDR-392 boundary ends here (PASS committed) -- only
                # when this invocation actually opened it above. A resumed
                # post_failover run never set failover_initiated and so
                # never created a reporter; nothing is reported here for it.
                if failover_reporter is not None:
                    failover_reporter.close_success()
                    failover_reporter = None

                # Fresh runs open relocate after committing failover PASS;
                # resumed runs already opened it before resume validation.
                if relocate_reporter is None:
                    relocate_reporter = jira_test_case_result(
                        "relocate_secondary_to_primary",
                        scenario="Relocate secondary to primary",
                        run_id=run_id,
                        client=jira_client,
                        config=jira_config,
                        test_function=_JIRA_TEST_FUNCTION,
                    ).start()

                state_before_relocate = drpc_page.get_drpc_state("gitops-vm-protection")
                assert state_before_relocate["cluster"] == "ocp-secondary", (
                    "Expected DRPC to be on ocp-secondary before relocate, got "
                    f"{state_before_relocate['cluster']!r}"
                )
                assert state_before_relocate["status"].strip().lower() == "healthy", (
                    "Expected DR status Healthy before relocate — DRPC must be Protected=True "
                    "before triggering relocate to avoid Ceph split-brain. Got "
                    f"{state_before_relocate['status']!r}"
                )

                # --- Relocate from secondary back to primary ---
                _require_hammerdb_oltp_recording(force=True)
                drpc_page.open_relocate_dialog("gitops-vm-protection")
                drpc_page.assert_relocate_dialog_contents()
                _save_hammerdb_baseline_snapshot(phase="relocate")
                relocate_started_at = time.monotonic()
                relocate_initiated_utc = datetime.now(timezone.utc)
                drpc_page.click_relocate_initiate()
                relocate_was_initiated = True
                drpc_page.wait_for_relocate_dialog_closed()

            if not _is_relocate_truly_done(drpc_page, "gitops-vm-protection"):
                if relocate_was_initiated:
                    _relocate_best_effort_progress(drpc_page, "gitops-vm-protection")
                _wait_for_relocate_secondary_cleared(
                    drpc_page,
                    "gitops-vm-protection",
                    timeout_ms=_RELOCATE_COMPLETE_TIMEOUT_MS,
                )

            # --- Wait for relocate completion + healthy on primary ---
            drpc_page.wait_for_relocate_complete_state(
                "gitops-vm-protection",
                expected_cluster="ocp-primary",
                timeout_ms=_RELOCATE_COMPLETE_TIMEOUT_MS,
            )
            relocate_ssh_ips = _wait_for_vms_running_with_ssh_service(
                PRIMARY_KUBECONFIG, cluster_name="ocp-primary"
            )
            _probe_ssh_via_pod(PRIMARY_KUBECONFIG, relocate_ssh_ips)
            _assert_rto_within_standard(
                phase="relocate", started_at=relocate_started_at
            )
            _wait_for_drpc_healthy_with_recovery(
                drpc_page,
                "gitops-vm-protection",
                expected_cluster="ocp-primary",
                cleanup_skip_pvcs=True,
                allow_stuck_pvc_cleanup=True,
                timeout_ms=_DRPC_HEALTHY_TIMEOUT_MS,
            )
            _assert_managed_clusters_available()
            _run_dr_data_validation(
                phase="relocate", initiated_utc=relocate_initiated_utc
            )

            # VIRTDR-389 boundary ends here -- only when this invocation
            # actually opened it above (run_failover_phase was True and
            # relocate was genuinely initiated this run).
            if relocate_reporter is not None:
                relocate_reporter.close_success()
                relocate_reporter = None
        except (Exception, pytest.fail.Exception) as exc:
            # Report an initiated action as FAIL, or optionally report its
            # precondition failure as BLOCKED. Closed reporters cannot report
            # twice; always preserve the original exception.
            if failover_reporter is not None:
                if failover_initiated:
                    failover_reporter.close_failure(exc)
                else:
                    failover_reporter.close_precondition_failure(exc)
            if relocate_reporter is not None:
                if relocate_was_initiated:
                    relocate_reporter.close_failure(exc)
                else:
                    relocate_reporter.close_precondition_failure(exc)
            raise
