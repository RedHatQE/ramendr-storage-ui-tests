"""Manual recorder contract; Jira and cluster reads are always mocked."""

import json
import os
from unittest.mock import Mock, patch

import pytest

from reporting import record_result as cli
from reporting.jira_test_cases import RAMENDR_JIRA_TEST_CASES
from reporting.tp_cases import P1, P2, TP_CASES
from reporting.versions import ClusterVersions, VersionSnapshot

BASE = ["--case", "VIRTDR-416", "--outcome", "PASS", "--backend", "dell-powerstore"]
VERSIONS = ["--ocp", "4.22.19+build.7", "--odf", "4.22.1-rh.2"]


@pytest.fixture(autouse=True)
def _isolated_cli(monkeypatch, tmp_path):
    # main() must never load the developer's repository .env.
    monkeypatch.setenv("RAMENDR_ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.setenv("JIRA_RUN_ID", "manual-unit-run")
    monkeypatch.setenv("JIRA_PROJECT_KEY", "VIRTDR")
    monkeypatch.setattr(
        cli,
        "detect_versions",
        Mock(side_effect=AssertionError("unexpected cluster read")),
    )


def _read(capsys):
    return json.loads(capsys.readouterr().out)


def test_scope_exact_and_automation_mapping_stays_separate():
    expected_p1 = (
        "416,421,445,436,418,419,461,463,448,422,423,462,398,401,484,485,391,392,389"
    )
    expected_p2 = "434,435,437,440,452,453,454,455,456,460,464,466,467,471,472,473,476,491,497,439,417,425,427,424,426,449,450,474,475,438,428,429,380,388,390,381,382,383,384,385,386,387,397,521,522,523,524,525"
    assert P1 == {f"VIRTDR-{n}" for n in expected_p1.split(",")}
    assert P2 == {f"VIRTDR-{n}" for n in expected_p2.split(",")}
    assert not P1 & P2
    assert TP_CASES == P1 | P2
    assert set(RAMENDR_JIRA_TEST_CASES.values()) == {
        "VIRTDR-391",
        "VIRTDR-392",
        "VIRTDR-389",
    }


def test_default_dry_run_even_if_environment_requests_real_writes(monkeypatch, capsys):
    monkeypatch.setenv("JIRA_REPORT_RESULTS", "true")
    monkeypatch.setenv("JIRA_REPORT_DRY_RUN", "false")
    constructor = Mock(side_effect=AssertionError("unexpected Jira client"))
    monkeypatch.setattr("reporting.jira_results.JiraClient", constructor)
    assert cli.main(BASE + VERSIONS) == 0
    data = _read(capsys)
    assert data["dry_run"]
    assert data["issue_key"] is None
    assert not data["execution_label_added"]
    fields = data["create"]["fields"]
    assert fields["parent"] == {"key": "VIRTDR-416"}
    assert fields["labels"] == [
        "ramen-dr",
        "manual",
        "backend-dell-powerstore",
        "ocp-4.22.19",
        "odf-4.22.1",
    ]
    assert "OCP 4.22.19+build.7 | ODF 4.22.1-rh.2" in fields["summary"]
    assert len(fields["summary"]) <= 255
    assert fields["description"]["type"] == "doc"
    assert data["parent_update_after_success"] == {
        "issue_key": "VIRTDR-416",
        "body": {"update": {"labels": [{"add": "tp-executed-ocp-4.22.19"}]}},
    }
    constructor.assert_not_called()
    cli.detect_versions.assert_not_called()


@pytest.mark.parametrize(
    "outcome, extra, transition, mark",
    [
        ("PASS", [], "3", True),
        ("FAIL", ["--bug", "VIRTDR-999"], "4", True),
        ("BLOCKED", ["--note", "Storage prerequisite unavailable"], "5", False),
    ],
)
def test_outcomes_and_backend_odf(capsys, outcome, extra, transition, mark):
    args = ["--case", "VIRTDR-434", "--backend", "odf", "--outcome", outcome]
    cli.main(args + VERSIONS + extra)
    data = _read(capsys)
    assert data["transition"] == {"transition": {"id": transition}}
    assert bool(data["parent_update_after_success"]) is mark
    assert "backend-odf" in data["create"]["fields"]["labels"]
    description = json.dumps(data["create"]["fields"]["description"])
    if extra:
        assert extra[-1] in description


@pytest.mark.parametrize(
    "args",
    [
        BASE,
        BASE + ["--ocp", "4.22.19"],
        BASE + ["--odf", "4.22.1"],
        BASE + VERSIONS + ["--from-cluster"],
        BASE + ["--ocp", "unknown", "--odf", "4.22.1"],
        BASE + ["--ocp", "4.22", "--odf", "4.22.1"],
        BASE + VERSIONS + ["--bug", "not-a-key"],
        ["--case", "VIRTDR-999", "--outcome", "PASS", "--backend", "odf"] + VERSIONS,
        ["--case", "VIRTDR-416", "--outcome", "FAIL", "--backend", "odf"] + VERSIONS,
        [
            "--case",
            "VIRTDR-416",
            "--outcome",
            "BLOCKED",
            "--backend",
            "odf",
            "--note",
            "  ",
        ]
        + VERSIONS,
    ],
)
def test_invalid_inputs_fail_before_any_io(monkeypatch, args):
    builder = Mock()
    monkeypatch.setattr(cli, "build_jira_client", builder)
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2
    builder.assert_not_called()
    cli.detect_versions.assert_not_called()


def test_from_cluster_uses_selected_managed_cluster_and_shared_format(
    monkeypatch, capsys
):
    snapshot = VersionSnapshot(
        hub=ClusterVersions("4.22.18", "unknown"),
        secondary=ClusterVersions("4.22.20", "4.22.2+build"),
        workload_cluster="secondary",
    )
    monkeypatch.setattr(cli, "detect_versions", Mock(return_value=snapshot))
    cli.main(BASE + ["--from-cluster"])
    data = _read(capsys)
    fields = data["create"]["fields"]
    assert "ocp-4.22.20" in fields["labels"]
    assert "odf-4.22.2" in fields["labels"]
    assert "version-mismatch" in fields["labels"]
    assert "secondary: OCP 4.22.20 | ODF 4.22.2+build" in json.dumps(
        fields["description"]
    )
    cli.detect_versions.assert_called_once_with()


@pytest.mark.parametrize(
    "ocp,odf", [("unknown", "4.22.1"), ("4.22.19", "unknown"), ("unknown", "unknown")]
)
def test_unreadable_cluster_versions_rejected_before_jira(
    monkeypatch, capsys, ocp, odf
):
    monkeypatch.setattr(
        cli,
        "detect_versions",
        Mock(
            return_value=VersionSnapshot(
                primary=ClusterVersions(ocp, odf), workload_cluster="primary"
            )
        ),
    )
    builder = Mock()
    monkeypatch.setattr(cli, "build_jira_client", builder)
    with pytest.raises(SystemExit) as exc:
        cli.main(BASE + ["--from-cluster", "--write"])
    assert exc.value.code == 2
    builder.assert_not_called()
    error = capsys.readouterr().err
    assert "RAMENDR_ODF_CSV_PREFIX" in error
    assert "workload host" in error


def test_from_cluster_accepts_both_overrides_without_workload_host(monkeypatch, capsys):
    snapshot = VersionSnapshot(ocp_override="4.22.19", odf_override="4.22.1")
    monkeypatch.setattr(cli, "detect_versions", Mock(return_value=snapshot))
    cli.main(BASE + ["--from-cluster"])
    data = _read(capsys)
    assert data["dry_run"]
    assert "ocp-4.22.19" in data["create"]["fields"]["labels"]
    assert "odf-4.22.1" in data["create"]["fields"]["labels"]
    assert "Workload cluster at session start: unknown" in json.dumps(
        data["create"]["fields"]["description"]
    )


@pytest.mark.parametrize("outcome", ["PASS", "FAIL", "BLOCKED"])
def test_write_prints_created_key_and_marker_status(monkeypatch, capsys, outcome):
    client = Mock()
    client.create_issue.return_value = "VIRTDR-9000"
    builder = Mock(return_value=client)
    monkeypatch.setattr(cli, "build_jira_client", builder)
    args = [
        "--case",
        "VIRTDR-416",
        "--outcome",
        outcome,
        "--backend",
        "dell-powerstore",
        "--write",
    ]
    cli.main(args + VERSIONS + ["--note", "Manual test details"])
    data = _read(capsys)
    assert data == {
        "dry_run": False,
        "issue_key": "VIRTDR-9000",
        "execution_label_added": outcome != "BLOCKED",
    }
    assert not builder.call_args.args[0].dry_run
    assert builder.call_args.kwargs == {"capture_versions": False}
    client.create_issue.assert_called_once()
    client.transition_issue.assert_called_once()
    if outcome == "BLOCKED":
        client.add_label.assert_not_called()
    else:
        client.add_label.assert_called_once_with(
            "VIRTDR-416", "tp-executed-ocp-4.22.19"
        )


def test_failed_marker_still_prints_issue_key_and_false(monkeypatch, capsys, caplog):
    client = Mock()
    client.create_issue.return_value = "VIRTDR-9000"
    client.add_label.side_effect = RuntimeError("mock update failure")
    monkeypatch.setattr(cli, "build_jira_client", Mock(return_value=client))
    cli.main(BASE + VERSIONS + ["--write"])
    assert _read(capsys)["execution_label_added"] is False
    assert "VIRTDR-416" in caplog.text
    client.add_label.assert_called_once()


def test_write_without_credentials_fails_clearly_before_any_jira_call(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(BASE + VERSIONS + ["--write"])
    assert exc.value.code == 1
    assert "credentials are unavailable" in capsys.readouterr().err
    cli.detect_versions.assert_not_called()


def test_main_loads_isolated_env_and_exports_win(monkeypatch, tmp_path, capsys):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "JIRA_RUN_ID=from-file\nRAMENDR_COMPOSE_VERSION=compose-from-file\n"
    )
    with patch.dict(
        os.environ,
        {"RAMENDR_ENV_FILE": str(env_file), "JIRA_RUN_ID": "export-wins"},
        clear=True,
    ):
        cli.main(BASE + VERSIONS)
    fields = _read(capsys)["create"]["fields"]
    assert fields["summary"].endswith("export-wins")
    assert fields["customfield_11500"] == "compose-from-file"


def test_env_write_flags_cannot_enable_cli_writes(monkeypatch, tmp_path, capsys):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "JIRA_REPORT_RESULTS=true\nJIRA_REPORT_DRY_RUN=false\nJIRA_RUN_ID=from-file\n"
    )
    constructor = Mock(side_effect=AssertionError("unexpected Jira client"))
    monkeypatch.setattr("reporting.jira_results.JiraClient", constructor)
    with patch.dict(os.environ, {"RAMENDR_ENV_FILE": str(env_file)}, clear=True):
        cli.main(BASE + VERSIONS)
    assert _read(capsys)["dry_run"] is True
    constructor.assert_not_called()


def test_from_cluster_runs_after_env_is_loaded(monkeypatch, tmp_path, capsys):
    env_file = tmp_path / ".env"
    env_file.write_text("RAMENDR_ODF_CSV_PREFIX=explicit-from-env.\n")

    def detect():
        assert os.environ["RAMENDR_ODF_CSV_PREFIX"] == "explicit-from-env."
        return VersionSnapshot(
            primary=ClusterVersions("4.22.19", "4.22.1"), workload_cluster="primary"
        )

    monkeypatch.setattr(cli, "detect_versions", detect)
    with patch.dict(os.environ, {"RAMENDR_ENV_FILE": str(env_file)}, clear=True):
        cli.main(BASE + ["--from-cluster"])
    assert _read(capsys)["dry_run"] is True
