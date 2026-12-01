"""Result metadata and parent execution marker policy, with mocked Jira."""

from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
import requests

from reporting.jira_client import (
    JiraClient,
    JiraConfig,
    JiraAmbiguousWriteError,
    JiraAuthenticationError,
    JiraPermissionError,
    JiraWriteError,
)
from reporting.jira_config import reporting_config_from_env
from reporting.jira_models import TestOutcome, TestResultExecution
from reporting.jira_results import (
    report_test_result,
    build_test_result_fields,
    build_summary,
)
from reporting.versions import ClusterVersions, VersionSnapshot


def _execution(**kwargs):
    values = dict(
        test_case_key="VIRTDR-392",
        scenario="Failover",
        outcome=TestOutcome.PASS,
        run_id="mock-run",
        ocp_version="4.22.19+build.7",
        odf_version="4.22.1-rh.2",
        executed_at=datetime(2026, 11, 29, tzinfo=timezone.utc),
    )
    values.update(kwargs)
    return TestResultExecution(**values)


def _config(dry_run=False):
    return reporting_config_from_env(
        {"JIRA_REPORT_RESULTS": "true", "JIRA_REPORT_DRY_RUN": str(dry_run).lower()}
    )


@pytest.mark.parametrize(
    "outcome, ocp, mark",
    [
        (TestOutcome.PASS, "4.22.19+build.7", True),
        (TestOutcome.FAIL, "4.22.19-rh.1", True),
        (TestOutcome.BLOCKED, "4.22.19", False),
        (TestOutcome.PASS, "unknown", False),
        (TestOutcome.FAIL, None, False),
        (TestOutcome.PASS, "4.22", False),
    ],
)
def test_execution_marker_after_successful_transition(outcome, ocp, mark):
    client = Mock()
    client.create_issue.return_value = "VIRTDR-9000"
    report_test_result(
        _execution(outcome=outcome, ocp_version=ocp), client=client, config=_config()
    )
    names = [c[0] for c in client.mock_calls]
    assert names == ["create_issue", "transition_issue"] + (
        ["add_label"] if mark else []
    )
    if mark:
        client.add_label.assert_called_once_with(
            "VIRTDR-392", "tp-executed-ocp-4.22.19"
        )


@pytest.mark.parametrize("failure", ["create_issue", "transition_issue"])
def test_create_or_transition_failure_skips_marker(failure):
    client = Mock()
    client.create_issue.return_value = "VIRTDR-9000"
    getattr(client, failure).side_effect = RuntimeError("mock failure")
    with pytest.raises(RuntimeError):
        report_test_result(_execution(), client=client, config=_config())
    client.add_label.assert_not_called()


def test_marker_failure_warns_once_and_result_still_succeeds(caplog):
    client = Mock()
    client.create_issue.return_value = "VIRTDR-9000"
    client.add_label.side_effect = RuntimeError("must not leak raw error")
    result = report_test_result(_execution(), client=client, config=_config())
    assert result.issue_key == "VIRTDR-9000"
    client.add_label.assert_called_once()
    assert "VIRTDR-392" in caplog.text
    assert "tp-executed-ocp-4.22.19" in caplog.text
    assert "must not leak" not in caplog.text


def test_dry_run_logs_intended_add_without_jira_calls(caplog):
    client = Mock()
    with caplog.at_level("INFO"):
        result = report_test_result(
            _execution(), client=client, config=_config(dry_run=True)
        )
    assert result.dry_run
    assert not client.mock_calls
    assert "VIRTDR-392" in caplog.text
    assert "{'update': {'labels': [{'add': 'tp-executed-ocp-4.22.19'}]}}" in caplog.text


def test_metadata_has_normalized_labels_full_versions_and_cluster_description():
    snapshot = VersionSnapshot(
        hub=ClusterVersions("4.22.18", "unknown"),
        primary=ClusterVersions("4.22.19+build.7", "4.22.1-rh.2"),
        workload_cluster="primary",
    )
    fields = build_test_result_fields(_execution(versions=snapshot), config=_config())
    assert fields["labels"] == [
        "ramen-dr",
        "automation",
        "backend-odf",
        "ocp-4.22.19",
        "odf-4.22.1",
        "version-mismatch",
    ]
    assert "OCP 4.22.19+build.7 | ODF 4.22.1-rh.2" in fields["summary"]
    lines = [c["content"][0]["text"] for c in fields["description"]["content"]]
    assert "hub: OCP 4.22.18 | ODF unknown" in lines
    assert "primary: OCP 4.22.19+build.7 | ODF 4.22.1-rh.2" in lines
    assert "secondary: OCP unknown | ODF unknown" in lines


def test_summary_limit_retains_version_segment_with_long_scenario():
    summary = build_summary(
        "VIRTDR-392", "a" * 500, "b" * 500, "run", "4.22.19", "4.22.1"
    )
    assert len(summary) <= 255
    assert "OCP 4.22.19 | ODF 4.22.1" in summary
    assert summary.endswith(" | run")


@pytest.mark.parametrize("status", [204, 400, 401, 403, 500, "network"])
def test_client_label_add_is_one_put_and_never_replaces_labels(status):
    session = Mock()
    session.headers = {}
    if status == "network":
        session.put.side_effect = requests.Timeout("sensitive")
    else:
        session.put.return_value.ok = status == 204
        session.put.return_value.status_code = status
    client = JiraClient(
        JiraConfig("https://example.invalid", "mock-email", "mock-token"), session
    )
    if status == 204:
        client.add_label("VIRTDR-392", "tp-executed-ocp-4.22.19")
    else:
        with pytest.raises(
            {
                "network": JiraAmbiguousWriteError,
                401: JiraAuthenticationError,
                403: JiraPermissionError,
            }.get(status, JiraWriteError)
        ):
            client.add_label("VIRTDR-392", "tp-executed-ocp-4.22.19")
    session.put.assert_called_once_with(
        "https://example.invalid/rest/api/3/issue/VIRTDR-392",
        json={"update": {"labels": [{"add": "tp-executed-ocp-4.22.19"}]}},
        timeout=(10.0, 30.0),
    )


def test_shared_scenario_uses_snapshot_and_overrides(monkeypatch):
    from reporting.jira_results import report_scenario_outcome
    from reporting.versions import get_session_versions

    snapshot = VersionSnapshot(
        hub=ClusterVersions("4.22.18", "unknown"),
        primary=ClusterVersions("4.22.19+build.7", "4.22.1-rh.2"),
        secondary=ClusterVersions("4.22.20", "4.22.1-rh.2"),
        workload_cluster="secondary",
    )
    monkeypatch.setattr("reporting.versions.detect_versions", lambda: snapshot)
    get_session_versions.cache_clear()
    config = reporting_config_from_env(
        {
            "JIRA_REPORT_RESULTS": "true",
            "JIRA_REPORT_DRY_RUN": "false",
            "JIRA_REPORT_STRICT": "true",
            "RAMENDR_ODF_VERSION": "4.22.2+override",
        }
    )
    client = Mock()
    client.create_issue.return_value = "VIRTDR-9000"
    client.add_label.side_effect = RuntimeError("label failure never fails strict mode")
    result = report_scenario_outcome(
        "relocate_secondary_to_primary",
        "Relocate",
        TestOutcome.PASS,
        run_id="mock-run",
        client=client,
        config=config,
        raise_on_error=True,
    )
    assert "ocp-4.22.20" in result.fields["labels"]
    assert "odf-4.22.2" in result.fields["labels"]
    assert "version-mismatch" in result.fields["labels"]
    client.add_label.assert_called_once_with("VIRTDR-389", "tp-executed-ocp-4.22.20")
