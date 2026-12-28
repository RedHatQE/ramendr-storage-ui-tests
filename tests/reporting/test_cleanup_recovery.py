"""Recovery safety and deadline regressions, with no UI/cluster access."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from tests.ui.sanity import test_sanity as s


@pytest.fixture
def recovery(monkeypatch):
    clock = [0.0]
    calls = []
    ui_reads = []
    monkeypatch.setattr(s.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(s, "_STUCK_PVC_NO_PROGRESS_SECONDS", 2)
    monkeypatch.setattr(s, "_STUCK_PVC_EVAL_INTERVAL_SECONDS", 2)
    monkeypatch.setattr(s, "_PRESERVE_REPLICAS", False)
    monkeypatch.setattr(s, "_STUCK_PVC_FALLBACK_ENABLED", True)
    monkeypatch.setattr(s, "_FULL_WIPE_ON_STUCK_VRG", True)
    monkeypatch.setattr(s, "_list_gitops_vm_names", lambda *a, **kw: [])
    monkeypatch.setattr(s, "_gitops_workload_gone", lambda *a, **kw: True)
    monkeypatch.setattr(s, "_try_full_wipe_for_stuck_vrg", lambda *a, **kw: False)
    monkeypatch.setattr(s, "_full_wipe_if_workload_gone", lambda *a, **kw: False)
    monkeypatch.setattr(s, "_source_replication_gone", lambda *a, **kw: False)
    monkeypatch.setattr(s, "_list_stuck_pvcs_on_non_primary", lambda **kw: [])
    monkeypatch.setattr(
        s, "_run_cleanup_non_primary_cluster", lambda **kw: calls.append((clock[0], kw))
    )

    def backend(**kw):
        assert kw.get("deadline", 100) > clock[0]
        return dict(
            phase="FailingOver",
            progression="Completed" if clock[0] >= 6 else "WaitOnUserToCleanUp",
            protected="False",
            protected_reason="Progressing",
            protected_message="volumes not ready",
        )

    monkeypatch.setattr(s, "_get_drpc_protected_condition", backend)

    def ui(name):
        ui_reads.append(clock[0])
        return {"status": "Progressing", "cluster": "ocp-secondary"}

    page = SimpleNamespace(
        page=SimpleNamespace(
            wait_for_timeout=lambda ms: clock.__setitem__(0, clock[0] + ms / 1000)
        ),
        get_drpc_state=ui,
        is_protection_error_status=lambda status: False,
    )
    return clock, calls, ui_reads, page, backend


def _release(page, seconds=8):
    s._wait_for_failover_cleanup_release(
        page,
        "test",
        non_primary_kubeconfig="fake",
        non_primary_cluster="ocp-primary",
        timeout_ms=seconds * 1000,
        poll_interval_ms=1000,
    )


def test_backend_progress_never_requires_a_ui_read(recovery):
    _, calls, ui_reads, page, _ = recovery
    page.get_drpc_state = lambda name: pytest.fail("UI must not block backend progress")
    _release(page)
    assert len(calls) == 1 and calls[0][1]["skip_pvcs"] is True
    assert ui_reads == []


def test_unavailable_ui_is_retried_for_unknown_backend(recovery, monkeypatch):
    clock, calls, reads, page, backend = recovery

    def read(**kw):
        data = backend(**kw)
        data["progression"] = "Completed" if clock[0] >= 2 else "Reconciling"
        return data

    monkeypatch.setattr(s, "_get_drpc_protected_condition", read)

    def unavailable(name):
        reads.append(clock[0])
        raise AssertionError("table reloading")

    page.get_drpc_state = unavailable
    _release(page)
    assert reads == [0, 1] and calls == []


def test_cleanup_no_longer_required_clears_stall(recovery, monkeypatch):
    clock, calls, _, page, backend = recovery

    def read(**kw):
        data = backend(**kw)
        if 1 <= clock[0] < 6:
            data["progression"] = "Reconciling"
        return data

    monkeypatch.setattr(s, "_get_drpc_protected_condition", read)
    monkeypatch.setattr(
        s,
        "_try_full_wipe_for_stuck_vrg",
        lambda *a, **kw: pytest.fail("not a cleanup stall"),
    )
    _release(page)
    assert len(calls) == 1


@pytest.mark.parametrize("field", ["progression", "protected_message"])
def test_release_resets_stall_on_backend_progress(recovery, monkeypatch, field):
    clock, _, _, page, backend = recovery
    wipes = []

    def read(**kw):
        data = backend(**kw)
        if clock[0] >= 1 and clock[0] < 6:
            data[field] = "CleaningUp" if field == "progression" else "new volume step"
        return data

    monkeypatch.setattr(s, "_get_drpc_protected_condition", read)
    monkeypatch.setattr(
        s,
        "_try_full_wipe_for_stuck_vrg",
        lambda *a, **kw: wipes.append(clock[0]) or True,
    )
    _release(page)
    assert wipes == [5]


def test_empty_classification_is_retried_but_deletion_is_one_shot(
    recovery, monkeypatch
):
    clock, calls, _, page, _ = recovery
    classifications = []

    def classify(**kw):
        assert kw["deadline"] > clock[0]
        classifications.append(clock[0])
        return [] if len(classifications) == 1 else ["late-claim"]

    monkeypatch.setattr(s, "_list_stuck_pvcs_on_non_primary", classify)
    _release(page)
    assert classifications == [2, 4]
    assert [t for t, kw in calls if kw.get("cleanup_stuck_pvcs")] == [4]


def test_target_blocker_prevents_every_source_wipe(recovery, monkeypatch):
    _, calls, _, page, backend = recovery
    monkeypatch.setattr(
        s,
        "_get_drpc_protected_condition",
        lambda **kw: {
            **backend(**kw),
            "protected_message": "Kube objects are not protected",
        },
    )
    for helper in (
        "_try_full_wipe_for_stuck_vrg",
        "_full_wipe_if_workload_gone",
        "_list_stuck_pvcs_on_non_primary",
    ):
        monkeypatch.setattr(
            s,
            helper,
            lambda *a, **kw: pytest.fail("target blocker must exclude source recovery"),
        )
    _release(page)
    assert len(calls) == 1 and calls[0][1]["skip_pvcs"]


def test_release_reports_last_state_without_post_deadline_reads(recovery, monkeypatch):
    clock, calls, _, page, backend = recovery
    reads = []

    def read(**kw):
        reads.append(clock[0])
        return backend(**kw)

    def cleanup(**kw):
        assert kw["deadline"] == 1
        clock[0] = 1
        raise s._ReleaseDeadlineExpired()

    monkeypatch.setattr(s, "_get_drpc_protected_condition", read)
    monkeypatch.setattr(s, "_run_cleanup_non_primary_cluster", cleanup)
    with pytest.raises(
        pytest.fail.Exception, match="Last observed backend=.*WaitOnUserToCleanUp"
    ):
        _release(page, 1)
    assert reads == [0]


@pytest.mark.parametrize(
    "helper,args,output",
    [
        ("_get_drpc_protected_condition", (), {"status": {}}),
        ("_list_gitops_vm_names", ("fake",), {"items": []}),
        ("_count_virt_launcher_pods", ("fake",), None),
        ("_non_primary_vrg_demotion_stuck", ("fake", "test"), {"status": {}}),
        ("_list_stuck_pvcs_on_non_primary", (), None),
    ],
)
def test_backend_operations_use_remaining_deadline(
    recovery, monkeypatch, helper, args, output
):
    # Restore the real helper where the fixture supplied a recovery stub.

    # Functions patched by the fixture retain the original implementation in
    # the class/module globals saved before fixture setup below.
    original = ORIGINAL_HELPERS[helper]
    clock = recovery[0]
    clock[0] = 9
    monkeypatch.setattr(s, "_gitops_workload_gone", lambda *a, **kw: True)
    timeouts = []

    def run(*a, **kw):
        timeouts.append(kw["timeout"])
        return subprocess.CompletedProcess(
            [], 0, "" if output is None else json.dumps(output), ""
        )

    monkeypatch.setattr(s.subprocess, "run", run)
    extra = (
        {"expected_source_cluster": "ocp-primary"}
        if helper == "_list_stuck_pvcs_on_non_primary"
        else {}
    )
    original(*args, deadline=10, **extra)
    assert timeouts == [1]


ORIGINAL_HELPERS = {
    name: getattr(s, name)
    for name in (
        "_get_drpc_protected_condition",
        "_list_gitops_vm_names",
        "_count_virt_launcher_pods",
        "_non_primary_vrg_demotion_stuck",
        "_list_stuck_pvcs_on_non_primary",
        "_full_wipe_if_workload_gone",
        "_try_full_wipe_for_stuck_vrg",
        "_run_cleanup_non_primary_cluster",
    )
}


def test_cleanup_timeout_kills_process_group(recovery, monkeypatch):
    clock = recovery[0]
    clock[0] = 9
    timeouts = []
    killed = []

    class Process:
        pid = 123
        returncode = -9

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def communicate(self, **kw):
            if "timeout" in kw:
                timeouts.append(kw["timeout"])
                raise subprocess.TimeoutExpired("mock", kw["timeout"])
            return "", ""

    def popen(*a, **kw):
        assert kw["start_new_session"] is True
        return Process()

    monkeypatch.setattr(s.subprocess, "Popen", popen)
    monkeypatch.setattr(s.os, "killpg", lambda *a: killed.append(a))
    with pytest.raises(s._ReleaseDeadlineExpired):
        ORIGINAL_HELPERS["_run_cleanup_non_primary_cluster"](
            skip_pvcs=True, deadline=10
        )
    assert timeouts == [1] and killed == [(123, s.signal.SIGKILL)]


def test_recovery_script_timeout_is_retried_not_treated_as_expired_budget(
    recovery, monkeypatch
):
    """A recovery script timeout with budget left must not end the failover wait."""
    clock = recovery[0]
    clock[0] = 0
    seen = []

    class Process:
        pid = 321
        returncode = -9

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def communicate(self, **kw):
            if "timeout" in kw:
                seen.append(kw["timeout"])
                raise subprocess.TimeoutExpired("mock", kw["timeout"])
            return "", ""

    monkeypatch.setattr(s.subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(s.os, "killpg", lambda *a: None)
    with pytest.raises(AssertionError, match="PVCs are still Terminating"):
        ORIGINAL_HELPERS["_run_cleanup_non_primary_cluster"](
            skip_pvcs=True,
            recovery_vrg="gitops-vm-protection",
            expected_source_cluster="ocp-primary",
            deadline=1800,
            timeout_seconds=1020,
        )
    assert seen == [1020]


def test_shared_preservation_control_gates_all_full_wipes(recovery, monkeypatch):
    monkeypatch.setattr(s, "_ALLOW_FULL_WIPE", True)
    monkeypatch.setattr(s, "_PRESERVE_REPLICAS", True)
    monkeypatch.setattr(
        s,
        "_gitops_workload_gone",
        lambda *a, **kw: pytest.fail("must gate before reads"),
    )
    assert (
        ORIGINAL_HELPERS["_full_wipe_if_workload_gone"](
            "fake", expected_source_cluster="ocp-primary"
        )
        is False
    )
    assert (
        ORIGINAL_HELPERS["_try_full_wipe_for_stuck_vrg"](
            "fake", "test", expected_source_cluster="ocp-primary"
        )
        is False
    )
    cmds = []
    monkeypatch.setattr(
        s.subprocess,
        "run",
        lambda cmd, **kw: (
            cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        ),
    )
    ORIGINAL_HELPERS["_run_cleanup_non_primary_cluster"](cleanup_stuck_pvcs=True)
    assert "--skip-pvcs" in cmds[0][-1] and "--cleanup-stuck-pvcs" not in cmds[0][-1]


@pytest.mark.parametrize("field", ["progression", "protected_message"])
def test_health_fallback_waits_full_window_after_protection_progress(
    recovery, monkeypatch, field
):
    clock, calls, _, page, _ = recovery
    monkeypatch.setattr(s, "_STUCK_PVC_NO_PROGRESS_SECONDS", 60)
    monkeypatch.setattr(s, "_gitops_workload_gone", lambda *a, **kw: True)
    monkeypatch.setattr(s, "_list_stuck_pvcs_on_non_primary", lambda **kw: ["claim"])

    def ui(name):
        return {
            "status": "Healthy" if clock[0] >= 120 else "Recovering",
            "cluster": "ocp-secondary",
        }

    def backend(**kw):
        return {
            "phase": "FailedOver",
            "progression": ("new step" if clock[0] >= 30 else "old step")
            if field == "progression"
            else "same",
            "protected": "True" if clock[0] >= 120 else "False",
            "protected_reason": "Progressing",
            "protected_message": ("new volume" if clock[0] >= 30 else "old volume")
            if field == "protected_message"
            else "volumes",
        }

    page.get_drpc_state = ui
    monkeypatch.setattr(s, "_get_drpc_protected_condition", backend)
    s._wait_for_drpc_healthy_with_recovery(
        page,
        "test",
        expected_cluster="ocp-secondary",
        cleanup_skip_pvcs=True,
        allow_stuck_pvc_cleanup=True,
        timeout_ms=150000,
    )
    assert [t for t, kw in calls if kw.get("cleanup_stuck_pvcs")] == [90]


@pytest.mark.parametrize("wait", ["health", "terminal"])
def test_target_blocker_prevents_vrg_wipes_in_other_waits(recovery, monkeypatch, wait):
    clock, _, _, page, _ = recovery
    page.get_drpc_state = lambda name: {
        "status": "Healthy" if clock[0] >= 90 else "WaitOnUserToCleanUp",
        "cluster": "ocp-secondary",
    }
    monkeypatch.setattr(
        s,
        "_get_drpc_protected_condition",
        lambda **kw: {
            "phase": "FailedOver",
            "progression": "WaitOnUserToCleanUp",
            "protected": "True" if clock[0] >= 90 else "False",
            "protected_reason": "Progressing",
            "protected_message": "Kube objects not ready",
        },
    )
    monkeypatch.setattr(
        s,
        "_try_full_wipe_for_stuck_vrg",
        lambda *a, **kw: pytest.fail("target blocker must be checked first"),
    )
    if wait == "health":
        s._wait_for_drpc_healthy_with_recovery(
            page,
            "test",
            expected_cluster="ocp-secondary",
            cleanup_skip_pvcs=True,
            timeout_ms=120000,
        )
    else:
        s._wait_for_failover_terminal_status(
            page,
            "test",
            timeout_ms=120000,
            poll_interval_ms=30000,
            cleanup_grace_seconds=0,
        )


@pytest.mark.parametrize("targeted", [False, True])
def test_real_full_wipe_runs_only_after_classification_and_another_window(
    recovery, monkeypatch, targeted
):
    clock, calls, _, page, _ = recovery
    monkeypatch.setattr(s, "_ALLOW_FULL_WIPE", True)
    monkeypatch.setattr(s, "_gitops_workload_gone", lambda *a, **kw: True)
    monkeypatch.setattr(s, "_non_primary_vrg_demotion_stuck", lambda *a, **kw: False)
    for name in ("_try_full_wipe_for_stuck_vrg", "_full_wipe_if_workload_gone"):
        monkeypatch.setattr(s, name, ORIGINAL_HELPERS[name])
    classifications = []

    def classify(**kw):
        classifications.append(clock[0])
        return ["claim"] if targeted else []

    monkeypatch.setattr(s, "_list_stuck_pvcs_on_non_primary", classify)
    _release(page)
    assert classifications[0] == 2
    assert [t for t, kw in calls if kw.get("cleanup_stuck_pvcs")] == (
        [2] if targeted else []
    )
    assert [t for t, kw in calls if kw.get("recovery_vrg")] == [4]


def test_generic_wipe_requires_explicit_opt_in(recovery, monkeypatch):
    monkeypatch.setattr(s, "_ALLOW_FULL_WIPE", False)
    monkeypatch.setattr(
        s,
        "_gitops_workload_gone",
        lambda *a, **kw: pytest.fail("must gate before reads"),
    )
    assert (
        ORIGINAL_HELPERS["_full_wipe_if_workload_gone"](
            "fake", expected_source_cluster="ocp-primary"
        )
        is False
    )


@pytest.mark.parametrize("wait", ["release", "terminal"])
@pytest.mark.parametrize("failure", ["nonzero", "invalid-json", "timeout"])
def test_waits_retry_real_backend_read_failures(recovery, monkeypatch, wait, failure):
    clock, _, _, page, _ = recovery
    reads = []

    def run(*args, **kw):
        reads.append(clock[0])
        assert kw["timeout"] <= 3 - clock[0]
        if len(reads) == 1:
            if failure == "timeout":
                raise subprocess.TimeoutExpired("oc", kw["timeout"])
            return subprocess.CompletedProcess(
                [], 1 if failure == "nonzero" else 0, "bad", "503"
            )
        return subprocess.CompletedProcess(
            [], 0, json.dumps({"status": {"progression": "Completed"}}), ""
        )

    monkeypatch.setattr(s.subprocess, "run", run)
    monkeypatch.setattr(
        s,
        "_get_drpc_protected_condition",
        ORIGINAL_HELPERS["_get_drpc_protected_condition"],
    )
    page.get_drpc_state = lambda name: {
        "status": "FailedOver",
        "cluster": "ocp-secondary",
    }
    if wait == "release":
        _release(page, 3)
    else:
        s._wait_for_failover_terminal_status(
            page, "test", timeout_ms=3000, poll_interval_ms=1000
        )
    assert reads == [0, 1]


@pytest.mark.parametrize("status", ["Protection error", "Critical"])
def test_terminal_errors_keep_waiting_and_report_diagnostics(
    recovery, monkeypatch, status
):
    _, _, _, page, _ = recovery
    page.get_drpc_state = lambda name: {"status": status, "cluster": "ocp-secondary"}
    with pytest.raises(
        pytest.fail.Exception,
        match=f"status='{status}'.*WaitOnUserToCleanUp.*source_vms",
    ):
        s._wait_for_failover_terminal_status(
            page, "test", timeout_ms=3000, poll_interval_ms=1000
        )


@pytest.mark.parametrize("state", ["Unknown", "Secondary"])
@pytest.mark.parametrize(
    "message,ready,expected",
    [
        ("All PVCs of the VolumeReplicationGroup are not ready", "False", True),
        ("volume replication not ready", "False", False),
        ("cluster data not ready", "False", False),
        ("All PVCs are not ready", "Unknown", False),
        ("All PVCs are not ready", "True", False),
    ],
)
def test_vrg_wipe_requires_precise_data_ready_signature(
    recovery, monkeypatch, state, message, ready, expected
):
    monkeypatch.setattr(s, "_gitops_workload_gone", lambda *a, **kw: True)
    vrg = {
        "status": {
            "state": state,
            "conditions": [{"type": "DataReady", "status": ready, "message": message}],
        }
    }
    monkeypatch.setattr(
        s.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, json.dumps(vrg), ""),
    )
    assert s._non_primary_vrg_demotion_stuck("fake", "test") is expected


def test_unavailable_classification_never_enables_full_wipe(recovery, monkeypatch):
    _, calls, _, page, _ = recovery
    monkeypatch.setattr(s, "_list_stuck_pvcs_on_non_primary", lambda **kw: None)
    monkeypatch.setattr(
        s,
        "_try_full_wipe_for_stuck_vrg",
        lambda *a, **kw: pytest.fail("classification never succeeded"),
    )
    _release(page)
    assert len(calls) == 1


@pytest.mark.parametrize("wait", ["release", "terminal"])
def test_backend_outage_expires_with_wait_diagnostics(recovery, monkeypatch, wait):
    clock, _, _, page, _ = recovery
    reads = []

    def read(**kw):
        assert clock[0] < kw["deadline"]
        reads.append(clock[0])
        raise s._RetryableBackendReadError("503")

    monkeypatch.setattr(s, "_get_drpc_protected_condition", read)
    with pytest.raises(pytest.fail.Exception, match="source_vms"):
        if wait == "release":
            _release(page, 3)
        else:
            s._wait_for_failover_terminal_status(
                page, "test", timeout_ms=3000, poll_interval_ms=1000
            )
    assert reads == [0, 1, 2]


@pytest.fixture
def relocate_recovery(recovery, monkeypatch):
    clock, _, _, page, backend = recovery
    page.get_drpc_state = lambda name: {
        "status": "Healthy" if clock[0] >= 6 else "Action needed",
        "cluster": "ocp-primary",
    }

    def read(**kw):
        data = backend(**kw)
        if clock[0] >= 6:
            data.update(phase="Relocated", progression="Completed")
        return data

    monkeypatch.setattr(s, "_get_drpc_protected_condition", read)
    return recovery


def _relocate(page):
    s._wait_for_relocate_secondary_cleared(
        page, "test", timeout_ms=8000, poll_interval_ms=1000
    )


@pytest.mark.parametrize("targeted", [False, True])
def test_relocate_stages_targeted_cleanup_then_narrow_vrg_wipe(
    relocate_recovery, monkeypatch, targeted
):
    clock, calls, _, page, _ = relocate_recovery
    monkeypatch.setattr(s, "_ALLOW_FULL_WIPE", False)
    checked = []

    def stuck(kubeconfig, drpc_name, **kw):
        checked.append((kubeconfig, drpc_name))
        return True

    monkeypatch.setattr(s, "_non_primary_vrg_demotion_stuck", stuck)
    monkeypatch.setattr(
        s,
        "_try_full_wipe_for_stuck_vrg",
        ORIGINAL_HELPERS["_try_full_wipe_for_stuck_vrg"],
    )
    monkeypatch.setattr(
        s,
        "_full_wipe_if_workload_gone",
        ORIGINAL_HELPERS["_full_wipe_if_workload_gone"],
    )
    classifications = []

    def classify(**kw):
        assert kw["expected_source_cluster"] == "ocp-secondary"
        classifications.append(clock[0])
        return ["claim"] if targeted else []

    monkeypatch.setattr(s, "_list_stuck_pvcs_on_non_primary", classify)
    _relocate(page)
    assert classifications[0] == 2
    assert [t for t, kw in calls if kw.get("cleanup_stuck_pvcs")] == (
        [2] if targeted else []
    )
    assert [t for t, kw in calls if kw.get("recovery_vrg")] == [4]
    assert all(kw["expected_source_cluster"] == "ocp-secondary" for _, kw in calls)
    assert checked == [(s.SECONDARY_KUBECONFIG, "test")]


@pytest.mark.parametrize("guard", ["preserve", "blocker", "workload"])
def test_relocate_guards_prevent_classification_and_wipes(
    relocate_recovery, monkeypatch, guard
):
    _, calls, _, page, backend = relocate_recovery
    if guard == "preserve":
        monkeypatch.setattr(s, "_PRESERVE_REPLICAS", True)
    elif guard == "blocker":
        monkeypatch.setattr(
            s,
            "_get_drpc_protected_condition",
            lambda **kw: {
                **backend(**kw),
                "protected_message": "Kube objects not ready",
            },
        )
    else:
        monkeypatch.setattr(s, "_gitops_workload_gone", lambda *a, **kw: False)
    for helper in (
        "_list_stuck_pvcs_on_non_primary",
        "_try_full_wipe_for_stuck_vrg",
        "_full_wipe_if_workload_gone",
    ):
        monkeypatch.setattr(
            s, helper, lambda *a, **kw: pytest.fail("guard must prevent recovery")
        )
    _relocate(page)
    assert all(kw["skip_pvcs"] and not kw.get("cleanup_stuck_pvcs") for _, kw in calls)


@pytest.mark.parametrize("field", ["progression", "protected_message"])
def test_relocate_progress_resets_both_recovery_windows(
    relocate_recovery, monkeypatch, field
):
    clock, calls, _, page, backend = relocate_recovery

    def read(**kw):
        data = backend(**kw)
        if 3 <= clock[0] < 6:
            data[field] = "CleaningUp" if field == "progression" else "new volume step"
        return data

    monkeypatch.setattr(s, "_get_drpc_protected_condition", read)
    monkeypatch.setattr(
        s,
        "_try_full_wipe_for_stuck_vrg",
        lambda *a, **kw: pytest.fail("progress must restart classification window"),
    )
    _relocate(page)
    assert all(kw["skip_pvcs"] for _, kw in calls)


@pytest.mark.parametrize("delay", [0, 1.5])
@pytest.mark.parametrize("wait", ["release", "relocate"])
def test_second_window_starts_after_classification_completes(
    recovery, monkeypatch, delay, wait
):
    clock, calls, _, page, _ = recovery
    if wait == "relocate":
        page.get_drpc_state = lambda name: {
            "status": "Healthy" if clock[0] >= 6 else "Action needed",
            "cluster": "ocp-primary",
        }
    monkeypatch.setattr(s, "_STUCK_PVC_EVAL_INTERVAL_SECONDS", 1)
    classified = []

    def classify(**kw):
        if not classified:
            clock[0] += delay
        classified.append(clock[0])
        return []

    monkeypatch.setattr(s, "_list_stuck_pvcs_on_non_primary", classify)
    monkeypatch.setattr(
        s,
        "_try_full_wipe_for_stuck_vrg",
        lambda *a, **kw: (
            s._run_cleanup_non_primary_cluster(
                skip_pvcs=True, recovery_vrg="test", **kw
            )
            or True
        ),
    )
    (_release if wait == "release" else _relocate)(page)
    wipes = [t for t, kw in calls if kw.get("recovery_vrg")]
    assert wipes == [classified[0] + 2]


@pytest.mark.parametrize(
    "helper,args",
    [
        ("_run_cleanup_non_primary_cluster", ()),
        ("_full_wipe_if_workload_gone", ("fake",)),
        ("_try_full_wipe_for_stuck_vrg", ("fake", "test")),
        ("_list_stuck_pvcs_on_non_primary", ()),
    ],
)
def test_real_recovery_invocations_bind_expected_source(
    recovery, monkeypatch, helper, args
):
    monkeypatch.setattr(s, "_ALLOW_FULL_WIPE", True)
    monkeypatch.setattr(s, "_non_primary_vrg_demotion_stuck", lambda *a, **kw: True)
    monkeypatch.setattr(
        s,
        "_run_cleanup_non_primary_cluster",
        ORIGINAL_HELPERS["_run_cleanup_non_primary_cluster"],
    )
    cmds = []

    def run(cmd, **kw):
        cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(s.subprocess, "run", run)
    extra = (
        {"skip_pvcs": True, "recovery_vrg": "test"}
        if helper == "_run_cleanup_non_primary_cluster"
        else {}
    )
    ORIGINAL_HELPERS[helper](*args, expected_source_cluster="ocp-primary", **extra)
    cmd = (
        cmds[0] if helper == "_list_stuck_pvcs_on_non_primary" else cmds[0][-1].split()
    )
    assert cmd[cmd.index("--expected-cluster") + 1] == "ocp-primary"


@pytest.mark.parametrize("allow", [False, True])
def test_relocate_generic_wipe_stays_opt_in(relocate_recovery, monkeypatch, allow):
    _, calls, _, page, _ = relocate_recovery
    monkeypatch.setattr(s, "_ALLOW_FULL_WIPE", allow)
    monkeypatch.setattr(s, "_non_primary_vrg_demotion_stuck", lambda *a, **kw: False)
    for helper in ("_full_wipe_if_workload_gone", "_try_full_wipe_for_stuck_vrg"):
        monkeypatch.setattr(s, helper, ORIGINAL_HELPERS[helper])
    _relocate(page)
    assert [t for t, kw in calls if kw.get("recovery_vrg")] == ([4] if allow else [])


@pytest.mark.parametrize(
    "kwargs", [{}, {"skip_pvcs": True, "cleanup_stuck_pvcs": True}]
)
def test_destructive_cleanup_requires_source_identity(recovery, kwargs):
    with pytest.raises(ValueError, match="expected_source_cluster"):
        ORIGINAL_HELPERS["_run_cleanup_non_primary_cluster"](**kwargs)


@pytest.mark.parametrize(
    "failure",
    [
        s._RetryableBackendReadError("503"),
        subprocess.TimeoutExpired("oc", 20),
        OSError("exec hiccup"),
    ],
)
def test_healthy_wait_retries_backend_reads_with_remaining_budget(
    recovery, monkeypatch, failure
):
    clock, calls, _, page, _ = recovery
    reads = []
    page.get_drpc_state = lambda name: {"status": "Healthy", "cluster": "ocp-secondary"}

    def read(**kw):
        assert kw["deadline"] == 45
        reads.append(clock[0])
        if len(reads) == 1:
            raise failure
        return {"phase": "FailedOver", "protected": "True"}

    monkeypatch.setattr(s, "_get_drpc_protected_condition", read)
    s._wait_for_drpc_healthy_with_recovery(
        page, "test", expected_cluster="ocp-secondary", timeout_ms=45000
    )
    assert reads == [0, 30] and calls == []


def test_healthy_wait_outage_preserves_diagnostics_and_deadline(recovery, monkeypatch):
    clock, calls, _, page, _ = recovery
    reads = []
    page.get_drpc_state = lambda name: {
        "status": "Recovering",
        "cluster": "ocp-secondary",
    }

    def read(**kw):
        assert clock[0] < kw["deadline"]
        reads.append(clock[0])
        if len(reads) > 1:
            raise s._RetryableBackendReadError("503")
        return {"progression": "Replicating", "protected": "False"}

    monkeypatch.setattr(s, "_get_drpc_protected_condition", read)
    with pytest.raises(
        pytest.fail.Exception, match="UI=.*Recovering.*backend=.*Replicating.*503"
    ):
        s._wait_for_drpc_healthy_with_recovery(
            page, "test", expected_cluster="ocp-secondary", timeout_ms=45000
        )
    assert reads == [0, 30] and clock[0] == 45 and calls == []


def test_healthy_wait_retries_ui_reload(recovery, monkeypatch):
    clock, calls, _, page, _ = recovery

    def ui(name):
        if clock[0] == 0:
            raise AssertionError("row reloading")
        return {"status": "Healthy", "cluster": "ocp-primary"}

    page.get_drpc_state = ui
    monkeypatch.setattr(
        s,
        "_get_drpc_protected_condition",
        lambda **kw: {"phase": "Relocated", "protected": "True"},
    )
    s._wait_for_drpc_healthy_with_recovery(
        page, "test", expected_cluster="ocp-primary", timeout_ms=45000
    )
    assert clock[0] == 30 and calls == []


@pytest.mark.parametrize(
    "failure",
    [
        s._RetryableBackendReadError("503"),
        subprocess.TimeoutExpired("oc", 20),
        OSError("exec hiccup"),
    ],
)
def test_relocate_done_fails_closed_then_succeeds(recovery, monkeypatch, failure):
    page = recovery[3]
    page.get_drpc_state = lambda name: {
        "status": "Progressing",
        "cluster": "ocp-primary",
    }
    reads = []

    def read(**kw):
        reads.append(1)
        if len(reads) == 1:
            raise failure
        return {"phase": "Relocated"}

    monkeypatch.setattr(s, "_get_drpc_protected_condition", read)
    assert s._is_relocate_truly_done(page, "test") is False
    assert s._is_relocate_truly_done(page, "test") is True


def test_relocate_done_fails_closed_during_ui_reload(recovery):
    page = recovery[3]

    def unavailable(name):
        raise AssertionError("row reloading")

    page.get_drpc_state = unavailable
    assert s._is_relocate_truly_done(page, "test") is False


def test_healthy_wait_ui_outage_stops_at_deadline(recovery, monkeypatch):
    clock, calls, _, page, _ = recovery

    def unavailable(name):
        raise AssertionError("row reloading")

    page.get_drpc_state = unavailable
    monkeypatch.setattr(
        s,
        "_get_drpc_protected_condition",
        lambda **kw: pytest.fail("must not use unreadable UI"),
    )
    with pytest.raises(
        pytest.fail.Exception, match="Last observed UI=.*unavailable.*row reloading"
    ):
        s._wait_for_drpc_healthy_with_recovery(
            page, "test", expected_cluster="ocp-primary", timeout_ms=5000
        )
    assert clock[0] == 5 and calls == []


def test_relocate_ui_reloads_do_not_reset_backend_cleanup_windows(
    relocate_recovery, monkeypatch
):
    clock, calls, _, page, _ = relocate_recovery

    def ui(name):
        if clock[0] in {1, 3}:
            raise AssertionError("table reloading")
        return {
            "status": "Healthy" if clock[0] >= 6 else "Action needed",
            "cluster": "ocp-primary",
        }

    page.get_drpc_state = ui
    wipes = []
    monkeypatch.setattr(
        s,
        "_try_full_wipe_for_stuck_vrg",
        lambda *a, **kw: wipes.append(clock[0]) or True,
    )
    _relocate(page)
    assert wipes == [4]


def test_sanity_never_dispatches_namespace_wide_storage_teardown(recovery):
    with pytest.raises(ValueError, match="namespace-wide wipe"):
        ORIGINAL_HELPERS["_run_cleanup_non_primary_cluster"](
            skip_pvcs=False, expected_source_cluster="ocp-primary"
        )


@pytest.mark.parametrize(
    "helper,args",
    [
        ("_full_wipe_if_workload_gone", ("fake",)),
        ("_try_full_wipe_for_stuck_vrg", ("fake", "drpc-under-test")),
    ],
)
def test_automatic_recovery_dispatches_only_vrg_scoped_storage(
    helper, args, recovery, monkeypatch
):
    _, calls, _, _, _ = recovery
    monkeypatch.setattr(s, "_ALLOW_FULL_WIPE", True)
    monkeypatch.setattr(s, "_non_primary_vrg_demotion_stuck", lambda *a, **kw: True)
    ORIGINAL_HELPERS[helper](*args, expected_source_cluster="ocp-primary")
    assert len(calls) == 1
    assert calls[0][1]["skip_pvcs"] is True
    assert calls[0][1]["recovery_vrg"] == (
        "drpc-under-test" if len(args) > 1 else "gitops-vm-protection"
    )


def _stalled_demotion(
    monkeypatch,
    *,
    stuck=lambda *a, **kw: True,
    replication_gone=True,
    awaits_pvc_deletion=False,
):
    monkeypatch.setattr(
        s, "_demotion_awaits_pvc_deletion", lambda *a, **kw: awaits_pvc_deletion
    )
    monkeypatch.setattr(
        s, "_STUCK_PVC_NO_PROGRESS_SECONDS", 100
    )  # window never elapses
    monkeypatch.setattr(
        s, "_source_replication_gone", lambda *a, **kw: replication_gone
    )
    monkeypatch.setattr(s, "_non_primary_vrg_demotion_stuck", stuck)
    monkeypatch.setattr(
        s,
        "_try_full_wipe_for_stuck_vrg",
        ORIGINAL_HELPERS["_try_full_wipe_for_stuck_vrg"],
    )


def test_stalled_demotion_recovers_without_waiting_for_no_progress_window(
    recovery, monkeypatch
):
    _, calls, _, page, _ = recovery
    _stalled_demotion(monkeypatch)
    _release(page)
    assert [t for t, kw in calls if kw.get("recovery_vrg")] == [1]
    assert not [kw for _, kw in calls if kw.get("cleanup_stuck_pvcs")]


def test_stalled_demotion_waits_while_replication_still_exists(recovery, monkeypatch):
    _, calls, _, page, _ = recovery
    _stalled_demotion(monkeypatch, replication_gone=False)
    _release(page)
    assert not [kw for _, kw in calls if kw.get("recovery_vrg")]


def test_stalled_demotion_needs_consecutive_polls(recovery, monkeypatch):
    _, calls, _, page, _ = recovery
    seen = []

    def blip(*a, **kw):
        seen.append(1)
        return len(seen) != 2  # stuck, clear, stuck, stuck...

    _stalled_demotion(monkeypatch, stuck=blip)
    _release(page)
    assert [t for t, kw in calls if kw.get("recovery_vrg")] == [3]


def test_stalled_demotion_respects_preserve_replicas(recovery, monkeypatch):
    _, calls, _, page, _ = recovery
    _stalled_demotion(monkeypatch)
    monkeypatch.setattr(s, "_PRESERVE_REPLICAS", True)
    _release(page)
    assert not [kw for _, kw in calls if kw.get("recovery_vrg")]


def test_stalled_demotion_retries_a_transient_ownership_refusal(recovery, monkeypatch):
    _, calls, _, page, _ = recovery
    _stalled_demotion(monkeypatch)
    attempts = []

    def refused_once(*a, **kw):
        attempts.append(1)
        if len(attempts) == 1:
            raise AssertionError(
                "failed.\nstderr:\nTargeted cleanup refused/incomplete: "
                "No claim instances can be proven to belong to this VRG"
            )
        return True

    monkeypatch.setattr(s, "_try_full_wipe_for_stuck_vrg", refused_once)
    monkeypatch.setattr(
        s,
        "_run_cleanup_non_primary_cluster",
        lambda **kw: refused_once(**kw) if kw.get("recovery_vrg") else None,
    )
    _release(page)
    assert len(attempts) == 2


def test_stalled_demotion_does_not_swallow_other_cleanup_failures(
    recovery, monkeypatch
):
    _, calls, _, page, _ = recovery
    _stalled_demotion(monkeypatch)

    def broken(*a, **kw):
        raise AssertionError("Source workload is present or unknown")

    monkeypatch.setattr(s, "_try_full_wipe_for_stuck_vrg", broken)
    with pytest.raises(AssertionError, match="Source workload"):
        _release(page)


def test_demotion_waiting_for_pvc_deletion_recovers_even_with_replication_present(
    recovery, monkeypatch
):
    """4.22.14-2: VGR still primary, Ramen waits for the user to delete the PVCs."""
    _, calls, _, page, _ = recovery
    _stalled_demotion(
        monkeypatch,
        stuck=lambda *a, **kw: False,
        replication_gone=False,
        awaits_pvc_deletion=True,
    )
    _release(page)
    assert [t for t, kw in calls if kw.get("recovery_vrg")] == [1]


def test_demotion_waiting_for_pvc_deletion_needs_consecutive_polls(
    recovery, monkeypatch
):
    _, calls, _, page, _ = recovery
    seen = []

    def blip(*a, **kw):
        seen.append(1)
        return len(seen) != 2

    _stalled_demotion(
        monkeypatch,
        stuck=lambda *a, **kw: False,
        replication_gone=False,
        awaits_pvc_deletion=False,
    )
    monkeypatch.setattr(s, "_demotion_awaits_pvc_deletion", blip)
    _release(page)
    assert [t for t, kw in calls if kw.get("recovery_vrg")] == [3]


@pytest.mark.parametrize(
    "helper", ["_try_full_wipe_for_stuck_vrg", "_full_wipe_if_workload_gone"]
)
@pytest.mark.parametrize(
    "message",
    [
        "PVCs are still Terminating",
        "No claim instances can be proven",
        "unrelated cleanup failure",
    ],
)
def test_evaluate_shares_recovery_refusal_policy(
    recovery, monkeypatch, helper, message
):
    clock = recovery[0]
    staged = s._StagedCleanupRecovery("fake", "ocp-primary", "test")
    staged.classification_since = 0
    clock[0] = 3
    calls = []

    def attempt(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise AssertionError(message)
        return True

    monkeypatch.setattr(s, helper, attempt)
    if message == "unrelated cleanup failure":
        with pytest.raises(AssertionError, match=message):
            staged.evaluate({}, deadline=100)
        return
    staged.evaluate({}, deadline=100)
    assert not staged.escalated and staged.refusals == 1
    assert staged.scoped_recovery_pending
    clock[0] += 3
    staged.evaluate({}, deadline=100)
    assert staged.escalated and len(calls) == 1
    assert recovery[1][-1][1]["recovery_vrg"] == "test"


@pytest.mark.parametrize("origin", ["evaluate", "recover_demotion_stall"])
@pytest.mark.parametrize("retry_entry", ["evaluate", "recover_demotion_stall"])
def test_pending_scoped_claims_never_reach_targeted_cleanup(
    recovery, monkeypatch, origin, retry_entry
):
    clock, calls = recovery[:2]
    staged = s._StagedCleanupRecovery("fake", "ocp-primary", "test")
    monkeypatch.setattr(s, "_source_replication_gone", lambda *a, **kw: True)
    monkeypatch.setattr(s, "_non_primary_vrg_demotion_stuck", lambda *a, **kw: True)
    monkeypatch.setattr(s, "_demotion_awaits_pvc_deletion", lambda *a, **kw: False)

    def pending(*a, **kw):
        raise AssertionError("PVCs are still Terminating")

    monkeypatch.setattr(s, "_try_full_wipe_for_stuck_vrg", pending)
    if origin == "evaluate":
        staged.classification_since = 0
        clock[0] = 3
        staged.evaluate({}, deadline=100)
    else:
        staged.recover_demotion_stall({}, deadline=100)
        clock[0] = 1
        staged.recover_demotion_stall({}, deadline=100)
    assert staged.scoped_recovery_pending

    def forbidden(**kw):
        pytest.fail(
            "pending scoped claims must not be reclassified for finalizer cleanup"
        )

    monkeypatch.setattr(s, "_list_stuck_pvcs_on_non_primary", forbidden)
    retries = []
    limit = s._DEMOTION_RECOVERY_MAX_REFUSALS + 1

    def resume(**kw):
        assert kw["recovery_vrg"] == "test" and kw["skip_pvcs"]
        assert not kw.get("cleanup_stuck_pvcs")
        retries.append(kw)
        if len(retries) <= limit:
            raise AssertionError("PVCs are still Terminating")

    monkeypatch.setattr(s, "_run_cleanup_non_primary_cluster", resume)
    for _ in range(limit):
        clock[0] += 3
        staged.reset_window()  # Progress must not erase the pending recovery phase.
        getattr(staged, retry_entry)({}, deadline=100)
        assert staged.scoped_recovery_pending and not staged.escalated
    clock[0] += 3
    getattr(staged, retry_entry)({}, deadline=100)
    assert staged.escalated and not staged.scoped_recovery_pending
    assert not calls


@pytest.mark.parametrize("entry", ["evaluate", "recover_demotion_stall"])
def test_kube_object_blocker_breaks_demotion_confirmation(recovery, monkeypatch, entry):
    staged = s._StagedCleanupRecovery("fake", "ocp-primary", "test")
    monkeypatch.setattr(s, "_source_replication_gone", lambda *a, **kw: True)
    monkeypatch.setattr(s, "_non_primary_vrg_demotion_stuck", lambda *a, **kw: True)
    monkeypatch.setattr(s, "_demotion_awaits_pvc_deletion", lambda *a, **kw: False)
    wipes = []
    monkeypatch.setattr(
        s, "_try_full_wipe_for_stuck_vrg", lambda *a, **kw: wipes.append(1) or True
    )
    assert not staged.recover_demotion_stall({}, deadline=100)
    assert staged.stall_polls == 1
    getattr(staged, entry)(
        {"protected_message": "Kube objects not ready"}, deadline=100
    )
    assert staged.stall_polls == 0
    assert not staged.recover_demotion_stall({}, deadline=100)
    assert not wipes
    assert staged.recover_demotion_stall({}, deadline=100)
    assert wipes == [1]


@pytest.mark.parametrize("wait", ["failover", "relocate"])
@pytest.mark.parametrize("change", ["signature", "clear"])
def test_wait_window_changes_require_fresh_demotion_confirmation(
    recovery, monkeypatch, wait, change
):
    clock, _, _, page, backend = recovery
    _stalled_demotion(monkeypatch)
    wipes = []
    monkeypatch.setattr(
        s,
        "_try_full_wipe_for_stuck_vrg",
        lambda *a, **kw: wipes.append(clock[0]) or True,
    )

    def read(**kw):
        data = backend(**kw)
        if change == "signature":
            # Each of the first three qualifying polls has a different signature.
            data["protected_message"] = f"step-{min(int(clock[0]), 2)}"
        elif clock[0] == 1:
            data["progression"] = "Reconciling"
        return data

    monkeypatch.setattr(s, "_get_drpc_protected_condition", read)
    if wait == "relocate":
        page.get_drpc_state = lambda name: {
            "status": "Healthy" if clock[0] >= 6 else "Progressing",
            "cluster": "ocp-primary",
        }
        _relocate(page)
    else:
        _release(page)
    assert wipes == [3]


def test_pending_recovery_retries_once_when_both_entry_points_poll(
    recovery, monkeypatch
):
    clock = recovery[0]
    staged = s._StagedCleanupRecovery("fake", "ocp-primary", "test")
    staged._handle_recovery_refusal(
        AssertionError("PVCs are still Terminating"), deadline=100
    )
    calls = []

    def pending(**kw):
        calls.append(kw)
        raise AssertionError("PVCs are still Terminating")

    monkeypatch.setattr(s, "_run_cleanup_non_primary_cluster", pending)
    clock[0] += 3
    staged.evaluate({}, deadline=100)
    staged.recover_demotion_stall({}, deadline=100)
    assert len(calls) == 1 and staged.scoped_recovery_pending


@pytest.mark.parametrize("entry", ["evaluate", "recover_demotion_stall"])
def test_pending_recovery_propagates_unrelated_failure(recovery, monkeypatch, entry):
    staged = s._StagedCleanupRecovery("fake", "ocp-primary", "test")
    staged.scoped_recovery_pending = True

    def unsafe(**kw):
        raise AssertionError("Claim is now mounted; refusing cleanup")

    monkeypatch.setattr(s, "_run_cleanup_non_primary_cluster", unsafe)
    with pytest.raises(AssertionError, match="now mounted"):
        getattr(staged, entry)({}, deadline=100)
    assert staged.scoped_recovery_pending and not staged.escalated


@pytest.mark.parametrize("wait", ["failover", "relocate"])
def test_wait_finishes_pending_pv_cleanup_after_ramen_releases(
    recovery, monkeypatch, wait
):
    clock, _, _, page, backend = recovery
    _stalled_demotion(monkeypatch)
    attempts = []

    def pending(*a, **kw):
        attempts.append((clock[0], kw))
        if clock[0] < 7:
            raise AssertionError("PVCs are still Terminating")
        return True

    monkeypatch.setattr(s, "_try_full_wipe_for_stuck_vrg", pending)
    monkeypatch.setattr(
        s,
        "_run_cleanup_non_primary_cluster",
        lambda **kw: pending(**kw) if kw.get("recovery_vrg") else None,
    )
    if wait == "failover":
        _release(page, seconds=10)
    else:
        page.get_drpc_state = lambda name: {
            "status": "Healthy" if clock[0] >= 6 else "Action needed",
            "cluster": "ocp-primary",
        }
        s._wait_for_relocate_secondary_cleared(
            page, "test", timeout_ms=10000, poll_interval_ms=1000
        )
    assert clock[0] == 7
    assert [t for t, _ in attempts] == [1, 3, 5, 7]
    assert len({kw["recovery_state"] for _, kw in attempts}) == 1


@pytest.mark.parametrize("finish", [True, False])
def test_healthy_pending_recovery_uses_deadline_and_never_strips_finalizers(
    recovery, monkeypatch, finish
):
    clock, _, _, page, _ = recovery
    page.get_drpc_state = lambda name: {
        "status": "Healthy" if clock[0] >= 60 else "Action needed",
        "cluster": "ocp-secondary",
    }
    monkeypatch.setattr(
        s,
        "_get_drpc_protected_condition",
        lambda **kw: {
            "phase": "FailedOver",
            "protected": "True" if clock[0] >= 60 else "False",
            "protected_reason": "Progressing",
            "protected_message": "",
        },
    )
    attempts = []

    def attempt(*a, **kw):
        assert kw["deadline"] == 100
        assert kw["recovery_state"]
        attempts.append((clock[0], kw["recovery_state"]))
        if not finish or clock[0] < 90:
            raise AssertionError("PVCs are still Terminating")
        return True

    monkeypatch.setattr(s, "_try_full_wipe_for_stuck_vrg", attempt)
    monkeypatch.setattr(
        s,
        "_run_cleanup_non_primary_cluster",
        lambda **kw: attempt(**kw) if kw.get("recovery_vrg") else None,
    )
    monkeypatch.setattr(
        s._StuckPvcFallback,
        "evaluate",
        lambda *a, **kw: pytest.fail("pending claims must retain finalizers"),
    )
    kwargs = dict(
        expected_cluster="ocp-secondary",
        allow_stuck_pvc_cleanup=True,
        timeout_ms=100000,
    )
    # Before the initial recovery, fallback has no authorized pending claims.
    monkeypatch.setattr(s._StuckPvcFallback, "note", lambda *a: 0)
    original_evaluate = s._StuckPvcFallback.evaluate
    monkeypatch.setattr(
        s._StuckPvcFallback,
        "evaluate",
        lambda *a, **kw: None if not attempts else original_evaluate(*a, **kw),
    )
    if finish:
        s._wait_for_drpc_healthy_with_recovery(page, "test", **kwargs)
        assert clock[0] == 90
    else:
        with pytest.raises(
            pytest.fail.Exception, match="did not reach a settled state"
        ):
            s._wait_for_drpc_healthy_with_recovery(page, "test", **kwargs)
        assert clock[0] == 100
    assert [t for t, _ in attempts] == [30, 60, 90]
    assert len({path for _, path in attempts}) == 1
