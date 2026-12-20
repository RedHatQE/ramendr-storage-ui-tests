"""Unit tests for the Jira Test Result reporting wiring inside
``tests/ui/sanity/test_sanity.py::test_sanity_disaster_recovery_ui``
(adaptive/resume mode -- ``RAMENDR_SANITY_FORCE_FULL=0``).

Every DR/Playwright/``oc``-touching helper is monkeypatched to a no-op or a
small scripted fake, and the real Jira client class is replaced with an
in-memory fake -- these tests never contact Jira, Playwright, or a real
OpenShift cluster. They call the actual ``test_sanity_disaster_recovery_ui``
method directly (bypassing pytest collection/markers, which don't matter
here) so the resume/PASS/FAIL wiring is verified against the real production
code path rather than a reimplementation of it.

Import the sanity module by its repository-qualified path so these framework
tests run independently of UI test collection. Keeping the module behind an
alias also avoids collecting its UI test class here.
"""

from __future__ import annotations

import pytest

import reporting.jira_results as jira_results
from reporting.jira_client import JiraWriteError
from tests.ui.sanity import test_sanity as sanity
from tests.utils.pattern_variant import vm_drpolicy_name

_VM_DRPOLICY = vm_drpolicy_name()
_HEALTHY_PRIMARY_FRESH = {
    "policy": _VM_DRPOLICY,
    "cluster": "ocp-primary",
    "status": "Healthy",
}
_HEALTHY_SECONDARY_POST_FAILOVER = {
    "policy": _VM_DRPOLICY,
    "cluster": "ocp-secondary",
    "status": "Healthy",
}
_HEALTHY_PRIMARY_POST_RELOCATE = {
    "policy": _VM_DRPOLICY,
    "cluster": "ocp-primary",
    "status": "Healthy",
}


class _FakeLoginPage:
    def __init__(self, page):
        pass

    def open(self, base_url):
        pass

    def assert_page_loaded(self):
        pass

    def login(self, username, password):
        pass


class _FakeDashboardPage:
    def __init__(self, page):
        pass

    def assert_page_loaded(self):
        pass

    def dismiss_welcome_if_present(self):
        pass


class _FakeDRPCPage:
    """Scripted DRPC page object: enough of the real DRPCPage surface for
    the adaptive flow, no network/browser calls. ``initiate_*_dialog``
    updates ``_state`` to the settled post-action state directly -- the
    intermediate progress states aren't relevant to Jira wiring, and the
    real settling loops are separately monkeypatched to no-ops below.
    """

    def __init__(self, page, *, initial_state: dict):
        self._state = dict(initial_state)

    def navigate(self, base_url):
        pass

    def assert_in_disaster_recovery_view(self):
        pass

    def navigate_policies_tab(self):
        pass

    def assert_drpolicy(self, name, *, expected_status, expected_applications):
        pass

    def navigate_protected_applications_tab(self):
        pass

    def assert_drpc(self, name, *, expected_policy, expected_cluster):
        pass

    def assert_drpc_actions_menu(self, name):
        pass

    def get_drpc_state(self, name):
        return dict(self._state)

    def open_failover_dialog(self, name):
        pass

    def assert_failover_dialog_contents(self):
        pass

    def cancel_failover_dialog(self):
        pass

    def click_failover_initiate(self):
        self._state = dict(_HEALTHY_SECONDARY_POST_FAILOVER)

    def wait_for_failover_dialog_closed(self):
        pass

    def wait_for_relocate_dialog_closed(self):
        pass

    def wait_for_failover_progress_state(self, name):
        pass

    def open_failover_progress_popover(self, name):
        pass

    def assert_failover_progress_popover(self, *, expected_target_cluster):
        pass

    def wait_for_failover_complete_state(self, name, *, expected_cluster, timeout_ms):
        pass

    def open_relocate_dialog(self, name):
        pass

    def assert_relocate_dialog_contents(self):
        pass

    def click_relocate_initiate(self):
        self._state = dict(_HEALTHY_PRIMARY_POST_RELOCATE)

    def wait_for_relocate_complete_state(self, name, *, expected_cluster, timeout_ms):
        pass


class FakeSanityJiraClient:
    """In-memory fake covering both VIRTDR-392 and VIRTDR-389 parents,
    since one real client instance is shared by both scenario boundaries."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.created: list[tuple[str, dict]] = []
        self.transitions_applied: list[tuple[str, str]] = []
        self.fail_create_for: set[str] = set()
        self._next_seq = 9000

    def create_issue(self, fields):
        parent_key = fields["parent"]["key"]
        self.calls.append(("create_issue", parent_key))
        if parent_key in self.fail_create_for:
            raise JiraWriteError("simulated create failure")
        self._next_seq += 1
        key = f"RHELTEST-{self._next_seq}"
        self.created.append((key, fields))
        return key

    def transition_issue(self, issue_key, transition_id):
        self.calls.append(("transition_issue", issue_key, str(transition_id)))
        self.transitions_applied.append((issue_key, str(transition_id)))

    def outcome_for_parent(self, parent_key: str) -> str | None:
        """Return the last transition id applied to the Test Result created
        for *parent_key*, or None if nothing was ever created for it."""
        for key, fields in self.created:
            if fields["parent"]["key"] == parent_key:
                applied = [t for k, t in self.transitions_applied if k == key]
                return applied[-1] if applied else None
        return None

    def summary_for_parent(self, parent_key: str) -> str | None:
        for _key, fields in self.created:
            if fields["parent"]["key"] == parent_key:
                return fields["summary"]
        return None


def _make_run_dr_data_validation(raise_for_phase: str | None = None):
    calls: list[str] = []

    def fn(*, phase, initiated_utc=None):
        calls.append(phase)
        if phase == raise_for_phase:
            raise AssertionError(f"simulated DR data validation failure for {phase}")

    fn.calls = calls  # type: ignore[attr-defined]
    return fn


def _make_save_hammerdb_baseline_snapshot(raise_for_phase: str | None = None):
    """Scripted replacement for ``_save_hammerdb_baseline_snapshot`` that can
    raise for a specific phase -- used to simulate a failure that happens
    *before* the corresponding ``initiate_*_dialog()`` call, i.e. before the
    scenario's ``*_initiated`` flag is ever set."""
    calls: list[str] = []

    def fn(*, phase):
        calls.append(phase)
        if phase == raise_for_phase:
            raise AssertionError(
                f"simulated HammerDB baseline snapshot failure for {phase}"
            )

    fn.calls = calls  # type: ignore[attr-defined]
    return fn


def _patch_common(
    monkeypatch, *, initial_state: dict, backend_phase: str, client, force_full=False
):
    """Patch every DR/Playwright/oc-touching dependency of test_sanity.py's
    DR flow to a no-op or scripted fake.

    ``force_full=False`` (default) forces RAMENDR_SANITY_FORCE_FULL off so
    the resume-aware adaptive branch runs; ``force_full=True`` leaves
    ``_FORCE_FULL_SANITY`` at its real default (``True``) so
    ``_run_force_full_sanity_dr_flow`` runs instead -- both flows share the
    same ``DRPCPage`` method surface, so the same ``_FakeDRPCPage`` covers
    either one.
    """
    monkeypatch.setattr(sanity, "_FORCE_FULL_SANITY", force_full)
    monkeypatch.setattr(sanity, "_require_ui_credentials", lambda: None)
    monkeypatch.setattr(sanity, "LoginPage", _FakeLoginPage)
    monkeypatch.setattr(sanity, "DashboardPage", _FakeDashboardPage)
    monkeypatch.setattr(
        sanity,
        "DRPCPage",
        lambda page: _FakeDRPCPage(page, initial_state=initial_state),
    )
    monkeypatch.setattr(
        sanity,
        "_get_drpc_protected_condition",
        lambda: {
            "preferred_cluster": "ocp-primary",
            "failover_cluster": "ocp-secondary"
            if backend_phase == "FailedOver"
            else "",
            "phase": backend_phase,
            "progression": "",
            "protected": "True",
            "protected_reason": "",
            "protected_message": "",
            "no_cluster_data_conflict": "True",
            "no_cluster_data_conflict_reason": "",
        },
    )
    monkeypatch.setattr(sanity, "_save_hammerdb_baseline_snapshot", lambda **kw: None)
    monkeypatch.setattr(sanity, "_require_hammerdb_oltp_recording", lambda **kw: None)
    monkeypatch.setattr(sanity, "_run_cleanup_non_primary_cluster", lambda **kw: None)
    monkeypatch.setattr(
        sanity, "_wait_for_vms_running_with_ssh_service", lambda *a, **kw: []
    )
    monkeypatch.setattr(sanity, "_probe_ssh_via_pod", lambda *a, **kw: None)
    monkeypatch.setattr(sanity, "_assert_rto_within_standard", lambda **kw: None)
    monkeypatch.setattr(
        sanity, "_wait_for_drpc_healthy_with_recovery", lambda *a, **kw: None
    )
    monkeypatch.setattr(sanity, "_assert_managed_clusters_available", lambda: None)
    monkeypatch.setattr(sanity, "_is_relocate_truly_done", lambda *a, **kw: True)
    monkeypatch.setattr(
        sanity, "_wait_for_relocate_secondary_cleared", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        sanity, "_wait_for_failover_cleanup_release", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        sanity, "_wait_for_failover_terminal_status", lambda *a, **kw: None
    )
    monkeypatch.setattr(sanity, "_relocate_best_effort_progress", lambda *a, **kw: None)
    # _jira_reporting_setup() now builds its client via
    # reporting.jira_results.build_jira_client() rather than instantiating
    # JiraClient directly in test_sanity.py -- patch it where it's actually
    # constructed.
    monkeypatch.setattr(jira_results, "JiraClient", lambda config: client)


def _enable_jira_env(monkeypatch, **overrides):
    env = {
        "JIRA_REPORT_RESULTS": "true",
        "JIRA_REPORT_DRY_RUN": "false",
        "JIRA_BASE_URL": "https://example.invalid",
        "JIRA_EMAIL": "test@example.invalid",
        "JIRA_API_TOKEN": "not-a-real-token",
        "JIRA_RUN_ID": "test-run-id",
    }
    env.update(overrides)
    for key, value in env.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)


def _run_sanity_test(monkeypatch, *, run_dr_data_validation):
    monkeypatch.setattr(sanity, "_run_dr_data_validation", run_dr_data_validation)
    sanity.TestUiSanity().test_sanity_disaster_recovery_ui(object())


# --------------------------------------------------------------------------
# Fresh run: both scenarios genuinely execute -> both report.
# --------------------------------------------------------------------------


def test_fresh_run_reports_failover_pass_and_relocate_pass(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch)

    _run_sanity_test(monkeypatch, run_dr_data_validation=_make_run_dr_data_validation())

    assert client.outcome_for_parent("VIRTDR-392") == "3"  # PASS
    assert client.outcome_for_parent("VIRTDR-389") == "3"  # PASS


@pytest.mark.parametrize("force_full", [False, True])
def test_failover_cleanup_runs_before_terminal_status_wait(monkeypatch, force_full):
    """Regression: Ramen can skip FailedOver and park in WaitOnUserToCleanUp.

    The non-primary cleanup must be driven before the terminal UI wait, otherwise
    the wait burns its timeout and cleanup never runs.
    """
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=force_full,
    )
    _enable_jira_env(monkeypatch)
    order: list[str] = []
    monkeypatch.setattr(
        sanity,
        "_wait_for_failover_cleanup_release",
        lambda *a, **kw: order.append("cleanup"),
    )
    monkeypatch.setattr(
        sanity,
        "_wait_for_failover_terminal_status",
        lambda *a, **kw: order.append("terminal"),
    )

    _run_sanity_test(monkeypatch, run_dr_data_validation=_make_run_dr_data_validation())

    assert order[:2] == ["cleanup", "terminal"], order


def test_fresh_run_failover_and_relocate_share_one_run_id(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_RUN_ID="shared-run-xyz")

    _run_sanity_test(monkeypatch, run_dr_data_validation=_make_run_dr_data_validation())

    failover_summary = client.summary_for_parent("VIRTDR-392")
    relocate_summary = client.summary_for_parent("VIRTDR-389")
    assert failover_summary.endswith("| shared-run-xyz")
    assert relocate_summary.endswith("| shared-run-xyz")


# --------------------------------------------------------------------------
# Resume behavior
# --------------------------------------------------------------------------


def test_resume_after_failover_does_not_report_a_false_failover_pass(monkeypatch):
    """post_failover: only relocate genuinely executes this invocation --
    VIRTDR-392 must get NO Jira Test Result, VIRTDR-389 gets PASS."""
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_SECONDARY_POST_FAILOVER,
        backend_phase="FailedOver",
        client=client,
    )
    _enable_jira_env(monkeypatch)

    _run_sanity_test(monkeypatch, run_dr_data_validation=_make_run_dr_data_validation())

    assert client.outcome_for_parent("VIRTDR-392") is None  # never created
    assert client.outcome_for_parent("VIRTDR-389") == "3"  # PASS


def test_resume_after_relocate_fabricates_no_results(monkeypatch):
    """post_relocate: nothing new is executed this invocation -- neither
    VIRTDR-392 nor VIRTDR-389 should get a Jira Test Result."""
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_POST_RELOCATE,
        backend_phase="Relocated",
        client=client,
    )
    _enable_jira_env(monkeypatch)

    _run_sanity_test(monkeypatch, run_dr_data_validation=_make_run_dr_data_validation())

    assert client.created == []
    assert client.outcome_for_parent("VIRTDR-392") is None
    assert client.outcome_for_parent("VIRTDR-389") is None


# --------------------------------------------------------------------------
# Independent failure attribution
# --------------------------------------------------------------------------


def test_failure_during_failover_reports_only_failover_fail(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch)

    import pytest

    with pytest.raises(AssertionError, match="failover"):
        _run_sanity_test(
            monkeypatch,
            run_dr_data_validation=_make_run_dr_data_validation(
                raise_for_phase="failover"
            ),
        )

    assert client.outcome_for_parent("VIRTDR-392") == "4"  # FAIL
    assert client.outcome_for_parent("VIRTDR-389") is None  # never even started


def test_failover_pass_then_relocate_fail_reported_independently(monkeypatch):
    """The example from the spec: failover succeeds, relocate fails ->
    VIRTDR-392 PASS, VIRTDR-389 FAIL (never both FAIL)."""
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch)

    import pytest

    with pytest.raises(AssertionError, match="relocate"):
        _run_sanity_test(
            monkeypatch,
            run_dr_data_validation=_make_run_dr_data_validation(
                raise_for_phase="relocate"
            ),
        )

    assert client.outcome_for_parent("VIRTDR-392") == "3"  # PASS
    assert client.outcome_for_parent("VIRTDR-389") == "4"  # FAIL


# --------------------------------------------------------------------------
# Failures before the DR action was actually initiated
#
# Regression coverage for a CodeRabbit finding on PR #28: failover_reporter /
# relocate_reporter are constructed before the corresponding
# initiate_*_dialog() call succeeds (they cover HammerDB baseline capture and
# the initiate click itself too). If something raises in that window -- e.g.
# the baseline snapshot -- the *_initiated flag is never set, so no DR action
# was actually attempted, and the safety-net except block must NOT call
# close_failure() for that reporter: doing so would create and fail a real
# Jira Test Result for an action this invocation never took.
# --------------------------------------------------------------------------


def test_failure_before_failover_initiation_reports_no_jira_result(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    monkeypatch.setattr(
        sanity,
        "_save_hammerdb_baseline_snapshot",
        _make_save_hammerdb_baseline_snapshot(raise_for_phase="failover"),
    )
    _enable_jira_env(monkeypatch)

    import pytest

    with pytest.raises(AssertionError, match="baseline snapshot"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )

    # click_failover_initiate() was never reached -> failover_initiated
    # stayed False -> no Jira Test Result may exist for either scenario.
    assert client.created == []
    assert client.outcome_for_parent("VIRTDR-392") is None
    assert client.outcome_for_parent("VIRTDR-389") is None


def test_failure_before_relocate_initiation_reports_no_jira_result(monkeypatch):
    """Resumes from a completed failover (so relocate_reporter is the one
    under test in isolation): the baseline snapshot for relocate raises
    before click_relocate_initiate() succeeds, so relocate_was_initiated stays
    False and VIRTDR-389 must get no Jira Test Result. VIRTDR-392 also
    gets none, since resuming into post_failover never opens that boundary."""
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_SECONDARY_POST_FAILOVER,
        backend_phase="FailedOver",
        client=client,
    )
    monkeypatch.setattr(
        sanity,
        "_save_hammerdb_baseline_snapshot",
        _make_save_hammerdb_baseline_snapshot(raise_for_phase="relocate"),
    )
    _enable_jira_env(monkeypatch)

    import pytest

    with pytest.raises(AssertionError, match="baseline snapshot"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )

    assert client.created == []
    assert client.outcome_for_parent("VIRTDR-392") is None
    assert client.outcome_for_parent("VIRTDR-389") is None


# --------------------------------------------------------------------------
# Reporting disabled / dry-run
# --------------------------------------------------------------------------


def test_reporting_disabled_makes_zero_jira_calls(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_RESULTS="false")

    _run_sanity_test(monkeypatch, run_dr_data_validation=_make_run_dr_data_validation())

    assert client.calls == []
    assert client.created == []


def test_dry_run_makes_no_jira_writes(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_DRY_RUN="true")

    _run_sanity_test(monkeypatch, run_dr_data_validation=_make_run_dr_data_validation())

    # Dry-run makes zero Jira calls at all -- not even a GET.
    assert client.calls == []
    assert client.created == []
    assert client.transitions_applied == []


# --------------------------------------------------------------------------
# Jira-reporting failure while the scenario itself fails/succeeds
# --------------------------------------------------------------------------


def test_jira_reporting_failure_while_scenario_fails_preserves_original_exception(
    monkeypatch,
):
    client = FakeSanityJiraClient()
    client.fail_create_for.add("VIRTDR-392")
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch)

    import pytest

    # The DR/scenario exception -- not a Jira error -- must be what escapes.
    with pytest.raises(AssertionError, match="failover"):
        _run_sanity_test(
            monkeypatch,
            run_dr_data_validation=_make_run_dr_data_validation(
                raise_for_phase="failover"
            ),
        )


def test_jira_reporting_failure_after_pass_respects_strict_flag(monkeypatch):
    client = FakeSanityJiraClient()
    client.fail_create_for.add("VIRTDR-392")
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_STRICT="true")

    import pytest

    with pytest.raises(JiraWriteError):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )


def test_jira_reporting_failure_after_pass_is_swallowed_by_default(monkeypatch):
    client = FakeSanityJiraClient()
    client.fail_create_for.add("VIRTDR-392")
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_STRICT="false")

    # Must NOT raise -- the scenario itself passed, and JIRA_REPORT_STRICT
    # defaults to false, so the Jira write failure is only logged.
    _run_sanity_test(monkeypatch, run_dr_data_validation=_make_run_dr_data_validation())

    assert client.outcome_for_parent("VIRTDR-389") == "3"  # relocate still PASS


# --------------------------------------------------------------------------
# _run_force_full_sanity_dr_flow (RAMENDR_SANITY_FORCE_FULL=1, the DEFAULT
# flow) -- mirrors the adaptive-flow coverage above. Both flows share the
# same DRPCPage method surface, so the same _FakeDRPCPage covers either.
# --------------------------------------------------------------------------


def test_force_full_fresh_run_reports_failover_pass_and_relocate_pass(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=True,
    )
    _enable_jira_env(monkeypatch)

    _run_sanity_test(monkeypatch, run_dr_data_validation=_make_run_dr_data_validation())

    assert client.outcome_for_parent("VIRTDR-392") == "3"  # PASS
    assert client.outcome_for_parent("VIRTDR-389") == "3"  # PASS


@pytest.mark.parametrize("force_full", [False, True])
@pytest.mark.parametrize("frozen", [False, True])
def test_relocate_checks_growth_before_opening_dialog(monkeypatch, force_full, frozen):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=force_full,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="false")
    order = []

    def check(*, force=False):
        if force:
            order.append("growth")
            if frozen:
                pytest.fail("OLTP did not resume after failover")

    def baseline(*, phase):
        if phase == "relocate":
            order.append("baseline")

    monkeypatch.setattr(sanity, "_require_hammerdb_oltp_recording", check)
    monkeypatch.setattr(sanity, "_save_hammerdb_baseline_snapshot", baseline)
    monkeypatch.setattr(
        _FakeDRPCPage,
        "open_relocate_dialog",
        lambda self, name: order.append("dialog"),
    )
    if frozen:
        with pytest.raises(pytest.fail.Exception, match="did not resume"):
            _run_sanity_test(
                monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
            )
        assert order == ["growth"]
        assert client.outcome_for_parent("VIRTDR-389") is None
        assert all(
            fields["parent"]["key"] != "VIRTDR-389" for _, fields in client.created
        )
    else:
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
        assert order == ["growth", "dialog", "baseline"]


def test_force_full_failover_and_relocate_share_one_run_id(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=True,
    )
    _enable_jira_env(monkeypatch, JIRA_RUN_ID="shared-run-force-full")

    _run_sanity_test(monkeypatch, run_dr_data_validation=_make_run_dr_data_validation())

    failover_summary = client.summary_for_parent("VIRTDR-392")
    relocate_summary = client.summary_for_parent("VIRTDR-389")
    assert failover_summary.endswith("| shared-run-force-full")
    assert relocate_summary.endswith("| shared-run-force-full")


def test_force_full_failure_during_failover_reports_only_failover_fail(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=True,
    )
    _enable_jira_env(monkeypatch)

    import pytest

    with pytest.raises(AssertionError, match="failover"):
        _run_sanity_test(
            monkeypatch,
            run_dr_data_validation=_make_run_dr_data_validation(
                raise_for_phase="failover"
            ),
        )

    assert client.outcome_for_parent("VIRTDR-392") == "4"  # FAIL
    assert client.outcome_for_parent("VIRTDR-389") is None  # never even started


def test_force_full_failover_pass_then_relocate_fail_reported_independently(
    monkeypatch,
):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=True,
    )
    _enable_jira_env(monkeypatch)

    import pytest

    with pytest.raises(AssertionError, match="relocate"):
        _run_sanity_test(
            monkeypatch,
            run_dr_data_validation=_make_run_dr_data_validation(
                raise_for_phase="relocate"
            ),
        )

    assert client.outcome_for_parent("VIRTDR-392") == "3"  # PASS
    assert client.outcome_for_parent("VIRTDR-389") == "4"  # FAIL


# --------------------------------------------------------------------------
# Regression coverage: _run_force_full_sanity_dr_flow previously wrapped
# dialog validation/baseline-snapshot steps INSIDE the `with
# jira_test_case_result(...)` block, so a precondition failure before
# click_failover_initiate()/click_relocate_initiate() would have
# fabricated a Jira FAIL for a DR action that was never actually attempted
# -- the same bug the adaptive flow's *_initiated-flag gating (tested
# above) already avoided. _run_force_full_sanity_dr_flow now uses the same
# manual start()/close_success()/close_failure() pattern, gated on
# failover_initiated/relocate_initiated.
# --------------------------------------------------------------------------


def test_force_full_failure_before_failover_initiation_reports_no_jira_result(
    monkeypatch,
):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=True,
    )
    monkeypatch.setattr(
        sanity,
        "_save_hammerdb_baseline_snapshot",
        _make_save_hammerdb_baseline_snapshot(raise_for_phase="failover"),
    )
    _enable_jira_env(monkeypatch)

    import pytest

    with pytest.raises(AssertionError, match="baseline snapshot"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )

    # click_failover_initiate() was never reached -> failover_initiated
    # stayed False -> no Jira Test Result may exist for either scenario.
    assert client.created == []
    assert client.outcome_for_parent("VIRTDR-392") is None
    assert client.outcome_for_parent("VIRTDR-389") is None


def test_force_full_failure_before_relocate_initiation_reports_no_jira_result(
    monkeypatch,
):
    """Failover genuinely passes and closes PASS; the baseline snapshot for
    relocate then raises before click_relocate_initiate() succeeds, so
    relocate_initiated stays False and VIRTDR-389 must get no Jira Test
    Result. VIRTDR-392 keeps its already-committed PASS."""
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=True,
    )
    monkeypatch.setattr(
        sanity,
        "_save_hammerdb_baseline_snapshot",
        _make_save_hammerdb_baseline_snapshot(raise_for_phase="relocate"),
    )
    _enable_jira_env(monkeypatch)

    import pytest

    with pytest.raises(AssertionError, match="baseline snapshot"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )

    assert client.outcome_for_parent("VIRTDR-392") == "3"  # PASS, unaffected
    assert client.outcome_for_parent("VIRTDR-389") is None  # never initiated


# BLOCKED is opt-in; it must never turn an uninitiated action into FAIL.


@pytest.mark.parametrize("force_full", [False, True])
@pytest.mark.parametrize("phase", ["failover", "relocate"])
@pytest.mark.parametrize("blocked", [False, True])
def test_precondition_outcome_and_no_duplicates(
    monkeypatch, force_full, phase, blocked
):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=force_full,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED=str(blocked).lower())
    monkeypatch.setattr(
        sanity,
        "_save_hammerdb_baseline_snapshot",
        _make_save_hammerdb_baseline_snapshot(raise_for_phase=phase),
    )
    with pytest.raises(AssertionError, match="baseline snapshot"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
    parent = "VIRTDR-392" if phase == "failover" else "VIRTDR-389"
    assert client.outcome_for_parent(parent) == ("5" if blocked else None)
    assert sum(
        fields["parent"]["key"] == parent for _, fields in client.created
    ) == int(blocked)
    if phase == "relocate":
        assert client.outcome_for_parent("VIRTDR-392") == "3"
    else:
        assert client.outcome_for_parent("VIRTDR-389") is None


@pytest.mark.parametrize("force_full", [False, True])
@pytest.mark.parametrize("phase", ["failover", "relocate"])
@pytest.mark.parametrize("failure_method", ["dialog", "initiate"])
@pytest.mark.parametrize("failure_type", [AssertionError, pytest.fail.Exception])
def test_pre_dialog_and_initiate_failures_are_blocked(
    monkeypatch, force_full, phase, failure_method, failure_type
):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=force_full,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="true")
    method = (
        f"assert_{phase}_dialog_contents"
        if failure_method == "dialog"
        else f"click_{phase}_initiate"
    )

    def fail(self, *a, **kw):
        raise failure_type("pre-action failure")

    monkeypatch.setattr(_FakeDRPCPage, method, fail)
    with pytest.raises(failure_type, match="pre-action"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
    parent = "VIRTDR-392" if phase == "failover" else "VIRTDR-389"
    assert client.outcome_for_parent(parent) == "5"
    assert sum(fields["parent"]["key"] == parent for _, fields in client.created) == 1


@pytest.mark.parametrize("force_full", [False, True])
def test_initiated_action_stays_fail_when_blocked_enabled(monkeypatch, force_full):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=force_full,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="true")
    with pytest.raises(AssertionError, match="failover"):
        _run_sanity_test(
            monkeypatch,
            run_dr_data_validation=_make_run_dr_data_validation(
                raise_for_phase="failover"
            ),
        )
    assert client.outcome_for_parent("VIRTDR-392") == "4"
    assert len(client.created) == 1


def test_resumed_run_attributes_precondition_to_relocate(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_SECONDARY_POST_FAILOVER,
        backend_phase="FailedOver",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="true")
    monkeypatch.setattr(
        sanity,
        "_save_hammerdb_baseline_snapshot",
        _make_save_hammerdb_baseline_snapshot(raise_for_phase="relocate"),
    )
    with pytest.raises(AssertionError, match="baseline"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
    assert client.outcome_for_parent("VIRTDR-392") is None
    assert client.outcome_for_parent("VIRTDR-389") == "5"
    assert len(client.created) == 1


def test_startup_precondition_failure_is_blocked_and_keeps_original_exception(
    monkeypatch,
):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="true")

    def fail():
        raise AssertionError("missing OLTP baseline")

    monkeypatch.setattr(sanity, "_require_hammerdb_oltp_recording", fail)
    with pytest.raises(AssertionError, match="missing OLTP baseline"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
    assert client.outcome_for_parent("VIRTDR-392") == "5"
    assert len(client.created) == 1


def test_blocked_reporting_failure_keeps_original_precondition_exception(monkeypatch):
    client = FakeSanityJiraClient()
    client.fail_create_for.add("VIRTDR-392")
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="true", JIRA_REPORT_STRICT="true")
    monkeypatch.setattr(
        sanity,
        "_save_hammerdb_baseline_snapshot",
        _make_save_hammerdb_baseline_snapshot(raise_for_phase="failover"),
    )
    with pytest.raises(AssertionError, match="baseline"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
    assert client.calls.count(("create_issue", "VIRTDR-392")) == 1


def test_resumed_failover_validation_is_relocate_precondition(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_SECONDARY_POST_FAILOVER,
        backend_phase="FailedOver",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="true")

    def fail(*a, **kw):
        raise AssertionError("resume not settled")

    monkeypatch.setattr(sanity, "_wait_for_failover_terminal_status", fail)
    with pytest.raises(AssertionError, match="resume not settled"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
    assert client.outcome_for_parent("VIRTDR-392") is None
    assert client.outcome_for_parent("VIRTDR-389") == "5"
    assert len(client.created) == 1


@pytest.mark.parametrize("force_full", [False, True])
@pytest.mark.parametrize("phase", ["failover", "relocate"])
@pytest.mark.parametrize("blocked", [False, True])
def test_popup_close_failure_after_click_is_fail(
    monkeypatch, force_full, phase, blocked
):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=force_full,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED=str(blocked).lower())

    def fail(self):
        raise AssertionError("popup stayed open after successful click")

    monkeypatch.setattr(_FakeDRPCPage, f"wait_for_{phase}_dialog_closed", fail)
    with pytest.raises(AssertionError, match="popup stayed open"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
    parent = "VIRTDR-392" if phase == "failover" else "VIRTDR-389"
    assert client.outcome_for_parent(parent) == "4"
    assert sum(fields["parent"]["key"] == parent for _, fields in client.created) == 1
    if phase == "relocate":
        assert client.outcome_for_parent("VIRTDR-392") == "3"
    else:
        assert client.outcome_for_parent("VIRTDR-389") is None


@pytest.mark.parametrize("force_full", [False, True])
@pytest.mark.parametrize("backend_phase", ["Deployed", "Relocated"])
@pytest.mark.parametrize("failure_stage", ["oltp", "login"])
def test_startup_pytest_fail_reports_blocked_preserves_original(
    monkeypatch, force_full, backend_phase, failure_stage
):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase=backend_phase,
        client=client,
        force_full=force_full,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="true")
    original = []

    def fail(*args):
        try:
            pytest.fail(f"{failure_stage} precondition failed")
        except pytest.fail.Exception as exc:
            original.append(exc)
            raise

    if failure_stage == "oltp":
        monkeypatch.setattr(sanity, "_require_hammerdb_oltp_recording", fail)
    else:
        monkeypatch.setattr(_FakeLoginPage, "login", fail)
    with pytest.raises(pytest.fail.Exception) as caught:
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
    assert caught.value is original[0]
    should_report = backend_phase == "Deployed" or force_full
    assert client.outcome_for_parent("VIRTDR-392") == ("5" if should_report else None)
    assert len(client.created) == int(should_report)


@pytest.mark.parametrize(
    "backend",
    [
        None,
        {},
        {"phase": "Deployed"},
        {"phase": "Relocated", "preferred_cluster": "ocp-primary"},
        {"phase": "Deployed", "preferred_cluster": "ocp-secondary"},
    ],
)
def test_startup_unknown_state_never_defaults_to_failover(monkeypatch, backend):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="true")

    def fail():
        pytest.fail("startup failed before UI state")

    def read_state():
        if backend is None:
            raise AssertionError("hub unreachable")
        return backend

    monkeypatch.setattr(sanity, "_require_hammerdb_oltp_recording", fail)
    monkeypatch.setattr(sanity, "_get_drpc_protected_condition", read_state)
    with pytest.raises(pytest.fail.Exception, match="startup failed"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
    assert client.calls == []


def test_startup_failed_over_state_attributes_relocate(monkeypatch):
    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_SECONDARY_POST_FAILOVER,
        backend_phase="FailedOver",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="true")

    def fail():
        pytest.fail("startup relocate precondition")

    monkeypatch.setattr(sanity, "_require_hammerdb_oltp_recording", fail)
    with pytest.raises(pytest.fail.Exception, match="startup relocate"):
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
    assert client.outcome_for_parent("VIRTDR-392") is None
    assert client.outcome_for_parent("VIRTDR-389") == "5"
    assert len(client.created) == 1


@pytest.mark.parametrize(
    "failure", [pytest.skip.Exception("skip"), KeyboardInterrupt()]
)
def test_startup_skip_and_interrupt_never_enter_reporting(monkeypatch, failure):
    from unittest.mock import Mock

    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="true")
    read = Mock(side_effect=AssertionError("must not read for skips or interrupts"))
    monkeypatch.setattr(sanity, "_get_drpc_protected_condition", read)

    def fail():
        raise failure

    monkeypatch.setattr(sanity, "_require_hammerdb_oltp_recording", fail)
    with pytest.raises(type(failure)) as caught:
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )
    assert caught.value is failure
    read.assert_not_called()
    assert client.calls == []


@pytest.mark.parametrize("force_full", [False, True])
@pytest.mark.parametrize("phase", ["failover", "relocate"])
@pytest.mark.parametrize(
    "failure_type", [pytest.skip.Exception, KeyboardInterrupt, SystemExit]
)
def test_dialog_cancellation_with_open_boundary_does_not_report(
    monkeypatch, force_full, phase, failure_type
):
    from unittest.mock import Mock

    client = FakeSanityJiraClient()
    _patch_common(
        monkeypatch,
        initial_state=_HEALTHY_PRIMARY_FRESH,
        backend_phase="Deployed",
        client=client,
        force_full=force_full,
    )
    _enable_jira_env(monkeypatch, JIRA_REPORT_BLOCKED="true")
    failure = failure_type("cancel during dialog validation")
    precondition = Mock()
    monkeypatch.setattr(
        jira_results.JiraScenarioReporter, "close_precondition_failure", precondition
    )
    initiated = Mock()
    monkeypatch.setattr(_FakeDRPCPage, f"click_{phase}_initiate", initiated)

    def cancel(self):
        raise failure

    monkeypatch.setattr(_FakeDRPCPage, f"assert_{phase}_dialog_contents", cancel)
    with pytest.raises(failure_type) as caught:
        _run_sanity_test(
            monkeypatch, run_dr_data_validation=_make_run_dr_data_validation()
        )

    assert caught.value is failure
    precondition.assert_not_called()
    initiated.assert_not_called()
    parent = "VIRTDR-392" if phase == "failover" else "VIRTDR-389"
    assert client.outcome_for_parent(parent) is None
    assert all(fields["parent"]["key"] != parent for _, fields in client.created)
    # A completed failover remains PASS when relocation is cancelled.
    if phase == "relocate":
        assert client.outcome_for_parent("VIRTDR-392") == "3"
    else:
        assert client.calls == []
