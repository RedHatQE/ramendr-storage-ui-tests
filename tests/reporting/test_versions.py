"""All discovery is mocked: no cluster access or guessed CSV names."""

import json
from unittest.mock import Mock

import pytest

from config import settings
from reporting import versions


def _mock_oc(
    monkeypatch,
    *,
    differing=False,
    missing_csv=False,
    unreachable=None,
    host="primary",
    prefix="chosen-by-user.",
):
    monkeypatch.setenv("RAMENDR_ODF_CSV_PREFIX", prefix)
    for role in ("hub", "primary", "secondary"):
        monkeypatch.setattr(settings, role.upper() + "_KUBECONFIG", role)

    def run(args, kubeconfig, timeout_seconds):
        if kubeconfig == unreachable:
            raise AssertionError("sensitive stderr must not appear")
        if args[1] == "clusterversion":
            value = (
                "4.22.20"
                if differing and kubeconfig == "secondary"
                else "4.22.19+build.7"
            )
            return json.dumps(
                {
                    "status": {
                        "history": [
                            {
                                "state": "Completed",
                                "version": "4.21.1",
                                "startedTime": "2026-01-01T00:00:00Z",
                            },
                            {
                                "state": "Partial",
                                "version": "4.23.0",
                                "startedTime": "2026-03-01T00:00:00Z",
                            },
                            {
                                "state": "Completed",
                                "version": value,
                                "startedTime": "2026-02-01T00:00:00Z",
                            },
                        ]
                    }
                }
            )
        if args[1] == "csv":
            items = (
                []
                if missing_csv
                else [
                    {
                        "metadata": {"name": "chosen-by-user.v4.22.1"},
                        "spec": {"version": "4.22.1-rh.2"},
                        "status": {"phase": "Succeeded"},
                    }
                ]
            )
            # An unrelated operator must never be selected.
            items.append(
                {"metadata": {"name": "unrelated.v9.9.9"}, "spec": {"version": "9.9.9"}}
            )
            return json.dumps({"items": items})
        assert args == ["get", "vmi", "-n", "gitops-vms", "-o", "json"]
        return json.dumps(
            {"items": [{"status": {"phase": "Running"}}] if kubeconfig == host else []}
        )

    mock = Mock(side_effect=run)
    monkeypatch.setattr(versions, "run_oc", mock)
    return mock


def test_normal_newest_completed_and_full_versions(monkeypatch):
    oc = _mock_oc(monkeypatch)
    snapshot = versions.get_session_versions()
    assert snapshot.selected == versions.ClusterVersions(
        "4.22.19+build.7", "4.22.1-rh.2"
    )
    assert snapshot.workload_cluster == "primary"
    assert not snapshot.mismatch
    assert versions.get_session_versions() is snapshot
    assert oc.call_count == 8
    assert all(c.kwargs["timeout_seconds"] == 15 for c in oc.call_args_list)


def test_secondary_is_selected_at_start_and_snapshot_survives_dr(monkeypatch):
    oc = _mock_oc(monkeypatch, differing=True, host="secondary")
    snapshot = versions.get_session_versions()
    assert snapshot.selected.ocp == "4.22.20"
    oc.side_effect = AssertionError("now unreachable after DR")
    assert versions.get_session_versions() is snapshot
    assert oc.call_count == 8


def test_cluster_mismatch_warns(monkeypatch, caplog):
    _mock_oc(monkeypatch, differing=True)
    assert versions.detect_versions().mismatch
    assert "Version mismatch" in caplog.text


@pytest.mark.parametrize("role", ["hub", "primary", "secondary"])
def test_unreachable_cluster_never_fails_or_leaks_stderr(monkeypatch, caplog, role):
    _mock_oc(monkeypatch, unreachable=role)
    snapshot = versions.detect_versions()
    assert getattr(snapshot, role) == versions.ClusterVersions()
    if role != "hub":
        assert snapshot.workload_cluster == "unknown"
        assert snapshot.selected.ocp == "unknown"
    assert "sensitive stderr" not in caplog.text


def test_missing_csv(monkeypatch):
    _mock_oc(monkeypatch, missing_csv=True)
    assert versions.detect_versions().selected.odf == "unknown"


def test_prefix_unset_never_queries_csv(monkeypatch):
    oc = _mock_oc(monkeypatch, prefix="")
    assert versions.detect_versions().selected.odf == "unknown"
    assert all(c.args[0][1] != "csv" for c in oc.call_args_list)


def test_overrides_win_even_when_clusters_are_unreachable(monkeypatch):
    monkeypatch.setenv("RAMENDR_OCP_VERSION", "4.22.8+custom")
    monkeypatch.setenv("RAMENDR_ODF_VERSION", "4.22.9-rh.1")
    snapshot = versions.detect_versions()
    assert snapshot.selected == versions.ClusterVersions("4.22.8+custom", "4.22.9-rh.1")
    assert snapshot.primary == versions.ClusterVersions()


@pytest.mark.parametrize(
    "expected, mismatch", [("4.22.19+build.7", False), ("4.21.0", True)]
)
def test_expected_compares_observation_not_override(
    monkeypatch, caplog, expected, mismatch
):
    _mock_oc(monkeypatch)
    monkeypatch.setenv("RAMENDR_EXPECTED_OCP_VERSION", expected)
    monkeypatch.setenv("RAMENDR_OCP_VERSION", expected)
    assert versions.detect_versions().mismatch is mismatch
    if mismatch:
        assert "expected OCP=4.21.0" in caplog.text


@pytest.mark.parametrize(
    "value, expected",
    [
        ("4.22.1-rh.2", "4.22.1"),
        ("4.22.1+build", "4.22.1"),
        ("4.22.1-rh.2+build.7", "4.22.1"),
        (None, "unknown"),
        ("4.22", "unknown"),
        ("bad-4.22.1", "unknown"),
    ],
)
def test_label_normalization(value, expected):
    assert versions.label_version(value) == expected


@pytest.mark.parametrize("output", ["broken json", "[]", '{"status": {"history": []}}'])
def test_malformed_or_missing_data_never_fails(monkeypatch, output):
    monkeypatch.setenv("RAMENDR_ODF_CSV_PREFIX", "explicit.")
    monkeypatch.setattr(versions, "run_oc", lambda *a, **kw: output)
    assert versions.detect_versions().selected == versions.ClusterVersions()


def test_ambiguous_csv_is_unknown(monkeypatch):
    _mock_oc(monkeypatch)
    original = versions.run_oc

    def duplicate(args, *a, **kw):
        data = json.loads(original(args, *a, **kw))
        if args[1] == "csv":
            data["items"].append(data["items"][0])
        return json.dumps(data)

    monkeypatch.setattr(versions, "run_oc", duplicate)
    assert versions.detect_versions().selected.odf == "unknown"


@pytest.mark.parametrize("hosts", [[], ["primary", "secondary"]])
def test_no_or_multiple_workload_hosts_never_assumes_primary(monkeypatch, hosts):
    _mock_oc(monkeypatch)
    original = versions.run_oc

    def workload(args, kubeconfig, **kw):
        if args[1] == "vmi":
            return json.dumps(
                {
                    "items": [{"status": {"phase": "Running"}}]
                    if kubeconfig in hosts
                    else []
                }
            )
        return original(args, kubeconfig, **kw)

    monkeypatch.setattr(versions, "run_oc", workload)
    snapshot = versions.detect_versions()
    assert snapshot.workload_cluster == "unknown"
    assert snapshot.selected == versions.ClusterVersions()


def test_pytest_captures_before_fixture_actions_once(monkeypatch):
    from types import SimpleNamespace
    from reporting.pytest_jira_plugin import pytest_runtestloop
    from reporting.jira_config import reporting_config_from_env
    from reporting.jira_results import build_jira_client

    monkeypatch.setenv("JIRA_REPORT_RESULTS", "true")
    monkeypatch.setenv("JIRA_REPORT_DRY_RUN", "true")
    oc = _mock_oc(monkeypatch)
    session = SimpleNamespace(
        config=SimpleNamespace(option=SimpleNamespace(collectonly=False)),
        items=[SimpleNamespace(nodeid="tests/ui/sanity/test_sanity.py::test_dr")],
    )
    pytest_runtestloop(session)
    assert oc.call_count == 8
    oc.side_effect = AssertionError("DR has started; no more reads allowed")
    build_jira_client(reporting_config_from_env())
    assert oc.call_count == 8


def test_collection_only_never_captures_versions(monkeypatch):
    from types import SimpleNamespace
    from reporting.pytest_jira_plugin import pytest_runtestloop

    monkeypatch.setenv("JIRA_REPORT_RESULTS", "true")
    oc = _mock_oc(monkeypatch)
    pytest_runtestloop(
        SimpleNamespace(
            config=SimpleNamespace(option=SimpleNamespace(collectonly=True))
        )
    )
    oc.assert_not_called()


def test_reporting_unit_collection_does_not_query_clusters(monkeypatch):
    from types import SimpleNamespace
    from reporting.pytest_jira_plugin import pytest_runtestloop

    monkeypatch.setenv("JIRA_REPORT_RESULTS", "true")
    oc = _mock_oc(monkeypatch)
    session = SimpleNamespace(
        config=SimpleNamespace(option=SimpleNamespace(collectonly=False)),
        items=[
            SimpleNamespace(
                nodeid="tests/reporting/test_versions.py::test_unit",
                get_closest_marker=lambda name: None,
            )
        ],
    )
    pytest_runtestloop(session)
    oc.assert_not_called()


@pytest.mark.parametrize("role", ["primary", "secondary"])
@pytest.mark.parametrize(
    "malformed",
    [
        {},
        {"items": None},
        {"items": {}},
        {"items": [None]},
        {"items": [{}]},
        {"items": [{"status": None}]},
        {"items": [{"status": {"phase": "Running"}, "metadata": []}]},
        {"items": [{"status": {"phase": 42}}]},
        {"items": [{"status": {"phase": "Running"}}, None]},
    ],
)
def test_malformed_managed_workload_read_cannot_select_a_host(
    monkeypatch, role, malformed
):
    other = "secondary" if role == "primary" else "primary"
    _mock_oc(monkeypatch, host=other)
    original = versions.run_oc

    def malformed_workload(args, kubeconfig, **kwargs):
        if args[1] == "vmi" and kubeconfig == role:
            return json.dumps(malformed)
        return original(args, kubeconfig, **kwargs)

    monkeypatch.setattr(versions, "run_oc", malformed_workload)
    snapshot = versions.detect_versions()
    assert snapshot.workload_cluster == "unknown"
    assert snapshot.selected == versions.ClusterVersions()
