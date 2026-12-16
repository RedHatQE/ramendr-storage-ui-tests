"""Generated Tcl handles credentials as data and never serializes them."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest


AUTOPILOT = (
    Path(__file__).resolve().parents[2] / "dr-validation/hammerdb/run-autopilot.sh"
)


@pytest.mark.parametrize(
    "jobs_behavior", ["normal", "missing", "failing", "close-fails"]
)
def test_generated_tcl_keeps_credentials_in_environment(
    tmp_path: Path, jobs_behavior: str
) -> None:
    source = AUTOPILOT.read_text()
    functions = (
        "write_build_script() {"
        + source.split("write_build_script() {", 1)[1].split(
            "if schema_is_complete; then", 1
        )[0]
    )
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    env.update(
        STATE_DIR=str(tmp_path),
        PG_HOST="127.0.0.1",
        PG_PORT="5432",
        WAREHOUSES="1",
        BUILD_VUS="1",
        VUS="2",
        PG_SUPERUSER="test_admin",
        PG_USER="test_user",
        PG_DATABASE="tpcc",
        PG_PASSWORD='dummy test with {braces} $dollar [commands] ; "quotes"',
        PG_SUPERUSER_PASSWORD="dummy admin { [ ; $ value",
    )
    subprocess.run(
        ["bash", "-euc", functions + "\nwrite_build_script\nwrite_run_script\n"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    tclsh = shutil.which("tclsh")
    assert tclsh, "tclsh is required to validate generated HammerDB scripts"
    for name in ("buildschema.tcl", "runload.tcl"):
        script = (tmp_path / name).read_text()
        assert env["PG_PASSWORD"] not in script
        assert env["PG_SUPERUSER_PASSWORD"] not in script
        # Stop before the continuous loop; exercise the real generated config.
        script = script.split("while {1} {", 1)[0]
        harness = r"""
set genericdict {}
set configpostgresql {}
namespace eval jobs {
    proc init_job_tables {} {
        if {[dict get $::genericdict commandline jobs_disable] != 1} {
            error "Jobs persistence must be disabled"
        }
    }
}
proc hdbjobs {args} {}
proc dbset {args} {}
proc diset {args} {
    if {[dict exists $::configpostgresql tpcc pg_pass]} {
        error "diset may persist configuration: credentials must be assigned last"
    }
}
proc buildschema {} {}
"""
        if jobs_behavior == "missing":
            harness += "rename jobs::init_job_tables {}\n"
        elif jobs_behavior == "failing":
            harness += 'proc jobs::init_job_tables {} {error "unavailable"}\n'
        elif jobs_behavior == "close-fails":
            harness += 'proc hdbjobs {args} {error "unavailable"}\n'
        harness += (
            script
            + r"""
if {[dict get $::configpostgresql tpcc pg_pass] ne $::env(PG_PASSWORD)} {exit 1}
if {[dict get $::configpostgresql tpcc pg_superuserpass] ne $::env(PG_SUPERUSER_PASSWORD)} {exit 1}
exit 0
"""
        )
        result = subprocess.run(
            [tclsh], input=harness, env=env, capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stderr
        assert not result.stderr
        assert env["PG_PASSWORD"] not in result.stdout
        assert env["PG_SUPERUSER_PASSWORD"] not in result.stdout


@pytest.fixture
def mock_autopilot(tmp_path: Path) -> tuple[dict[str, str], Path]:
    home = tmp_path / "hammerdb"
    home.mkdir()
    cli = home / "hammerdbcli"
    cli.write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$3" >> "$MOCK_CLI_CALLS"\n'
        'exit "${MOCK_CLI_EXIT:-0}"\n'
    )
    cli.chmod(0o755)
    psql = tmp_path / "psql"
    psql.write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$@" >> "$MOCK_SQL_CALLS"\n'
        'if [[ "${MOCK_INTERRUPT_VERIFY:-0}" == 1 ]]; then\n'
        '  kill -TERM "$PPID"; exit 1\n'
        "fi\n"
        'if [[ "${!#}" == *"SELECT NOT EXISTS"* ]]; then\n'
        '  printf "%s\\n" "${MOCK_DB_EMPTY_RESULT-t}"\n'
        'elif [[ -f "$MOCK_CLI_CALLS" ]]; then\n'
        '  printf "%s\\n" "${MOCK_SCHEMA_RESULT-t}"\n'
        "else\n"
        '  printf "%s\\n" "${MOCK_INITIAL_SCHEMA_RESULT-f}"\n'
        'fi\nexit "${MOCK_SQL_EXIT:-0}"\n'
    )
    psql.chmod(0o755)
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    for key in tuple(env):
        if key.startswith("DR_VALIDATION_") or key == "HAMMERDB_HOME":
            env.pop(key)
    env.update(
        DR_VALIDATION_DB_ENV_FILE=str(tmp_path / "absent.env"),
        DR_VALIDATION_DATA_ROOT=str(tmp_path / "custom data root"),
        HAMMERDB_HOME=str(home),
        DR_VALIDATION_PSQL=str(psql),
        MOCK_CLI_CALLS=str(tmp_path / "cli-calls"),
        MOCK_SQL_CALLS=str(tmp_path / "sql-calls"),
    )
    return env, tmp_path / "custom data root" / "hammerdb"


def _run_build(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(AUTOPILOT), "--build-only"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize("override", [False, True])
def test_build_only_validates_before_marking_complete(
    mock_autopilot: tuple[dict[str, str], Path], override: bool
) -> None:
    env, state = mock_autopilot
    if override:
        state = state.parent / "explicit state"
        env["DR_VALIDATION_HAMMERDB_STATE_DIR"] = str(state)
    result = _run_build(env)
    assert result.returncode == 0, result.stderr
    assert (state / "schema-built").exists()
    calls = Path(env["MOCK_CLI_CALLS"]).read_text().splitlines()
    assert calls == [str(state / "buildschema.tcl")]
    assert "public.orders" in Path(env["MOCK_SQL_CALLS"]).read_text()


@pytest.mark.parametrize("setting", ["WAREHOUSES", "VUS"])
@pytest.mark.parametrize("value", ["0", "-1", "1.5", "invalid"])
def test_invalid_build_settings_never_invoke_hammerdb(
    mock_autopilot: tuple[dict[str, str], Path], setting: str, value: str
) -> None:
    env, state = mock_autopilot
    state.mkdir(parents=True)
    (state / "schema-built").touch()
    env[f"DR_VALIDATION_HAMMERDB_{setting}"] = value
    result = _run_build(env)
    assert result.returncode != 0
    assert "positive integer" in result.stderr
    assert (state / "schema-built").exists()
    assert not Path(env["MOCK_CLI_CALLS"]).exists()
    assert not Path(env["MOCK_SQL_CALLS"]).exists()


@pytest.mark.parametrize("stale_marker", [False, True])
@pytest.mark.parametrize("query_result,query_exit", [("f", "0"), ("", "0"), ("t", "1")])
def test_build_only_rejects_unverified_schema_even_after_cli_success(
    mock_autopilot: tuple[dict[str, str], Path],
    stale_marker: bool,
    query_result: str,
    query_exit: str,
) -> None:
    env, state = mock_autopilot
    if stale_marker:
        state.mkdir(parents=True)
        (state / "schema-built").touch()
    env.update(MOCK_SCHEMA_RESULT=query_result, MOCK_SQL_EXIT=query_exit)
    result = _run_build(env)
    assert result.returncode != 0
    assert "cannot be verified" in result.stderr
    assert (state / "schema-built").exists() is stale_marker
    if stale_marker:
        assert not Path(env["MOCK_CLI_CALLS"]).exists()


def test_build_failure_leaves_no_marker(
    mock_autopilot: tuple[dict[str, str], Path],
) -> None:
    env, state = mock_autopilot
    env["MOCK_CLI_EXIT"] = "1"
    assert _run_build(env).returncode != 0
    assert not (state / "schema-built").exists()
    assert Path(env["MOCK_SQL_CALLS"]).exists()


@pytest.mark.parametrize("marker_exists", [False, True])
def test_existing_complete_build_is_verified_without_rebuilding(
    mock_autopilot: tuple[dict[str, str], Path],
    marker_exists: bool,
) -> None:
    env, state = mock_autopilot
    state.mkdir(parents=True)
    if marker_exists:
        (state / "schema-built").touch()
    env["MOCK_INITIAL_SCHEMA_RESULT"] = "t"
    assert _run_build(env).returncode == 0
    assert (state / "schema-built").exists()
    assert not Path(env["MOCK_CLI_CALLS"]).exists()
    assert Path(env["MOCK_SQL_CALLS"]).exists()


def test_interrupted_verification_preserves_marker_and_restart_does_not_build(
    mock_autopilot: tuple[dict[str, str], Path],
) -> None:
    env, state = mock_autopilot
    state.mkdir(parents=True)
    (state / "schema-built").touch()
    env["MOCK_INTERRUPT_VERIFY"] = "1"
    assert _run_build(env).returncode != 0
    assert (state / "schema-built").exists()
    env.pop("MOCK_INTERRUPT_VERIFY")
    env["MOCK_INITIAL_SCHEMA_RESULT"] = "t"
    assert _run_build(env).returncode == 0
    assert not Path(env["MOCK_CLI_CALLS"]).exists()


@pytest.mark.parametrize("empty_result", ["f", ""])
def test_unmarked_nonempty_or_unverifiable_database_is_not_rebuilt(
    mock_autopilot: tuple[dict[str, str], Path], empty_result: str
) -> None:
    env, state = mock_autopilot
    env["MOCK_DB_EMPTY_RESULT"] = empty_result
    result = _run_build(env)
    assert result.returncode != 0
    assert "Rerun install-on-vm.sh" in result.stderr
    assert not Path(env["MOCK_CLI_CALLS"]).exists()
    assert not (state / "schema-built").exists()


@pytest.mark.parametrize("already_populated", [False, True])
@pytest.mark.parametrize("override", [False, True])
def test_installer_and_wrapper_share_marker_directory(
    mock_autopilot: tuple[dict[str, str], Path],
    already_populated: bool,
    override: bool,
) -> None:
    env, state = mock_autopilot
    if override:
        state = state.parent / "explicit state"
        env["DR_VALIDATION_HAMMERDB_STATE_DIR"] = str(state)
    installer = AUTOPILOT.with_name("install-on-vm.sh").read_text()
    settings = "\n".join(
        line
        for line in installer.splitlines()
        if line.startswith(("DATA_ROOT=", "HAMMERDB_STATE_DIR="))
    )
    block = (
        'if ! tpcc_schema_populated; then\n  echo "Starting HammerDB'
        + installer.split(
            'if ! tpcc_schema_populated; then\n  echo "Starting HammerDB', 1
        )[1].split('tpcc_tables="', 1)[0]
    )
    ready = state.parent / "mock-populated"
    if already_populated:
        ready.parent.mkdir(parents=True, exist_ok=True)
        ready.touch()
    env.update(MOCK_READY=str(ready), MOCK_AUTOPILOT=str(AUTOPILOT))
    # Read the actual unit command, including its flags, instead of giving the
    # mock build-only behavior that the installed unit might not have.
    unit = installer.split(
        "sudo tee /etc/systemd/system/ramendr-dr-hammerdb-build.service", 1
    )[1].split("\nEOF", 1)[0]
    command = next(
        line.removeprefix("ExecStart=")
        for line in unit.splitlines()
        if line.startswith("ExecStart=")
    )
    env["MOCK_EXEC_START"] = command.replace(
        "/usr/local/bin/ramendr-hammerdb-autopilot", 'bash "$MOCK_AUTOPILOT"'
    )
    workload_unit = installer.split(
        "sudo tee /etc/systemd/system/ramendr-dr-hammerdb.service", 1
    )[1].split("\nEOF", 1)[0]
    assert "ExecStart=/usr/local/bin/ramendr-hammerdb-autopilot\n" in workload_unit
    harness = r"""
set -euo pipefail
tpcc_schema_populated() { [[ -f "$MOCK_READY" ]]; }
stop_hammerdb_writer_units() { :; }
sudo() {
  if [[ "$*" == 'systemctl start ramendr-dr-hammerdb-build.service' ]]; then
    export DR_VALIDATION_HAMMERDB_STATE_DIR="$HAMMERDB_STATE_DIR"
    eval "$MOCK_EXEC_START"
    touch "$MOCK_READY"
  elif [[ "$*" != 'systemctl stop ramendr-dr-hammerdb.service' ]]; then
    echo 'Unexpected sudo command' >&2; return 1
  fi
}
sleep() { echo 'Unexpected wait: marker paths differ' >&2; return 1; }
"""
    result = subprocess.run(
        ["bash", "-c", settings + harness + block],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    if already_populated:
        assert not Path(env["MOCK_CLI_CALLS"]).exists()
        assert not (state / "schema-built").exists()
    else:
        assert (state / "schema-built").exists()
        assert Path(env["MOCK_CLI_CALLS"]).read_text().splitlines() == [
            str(state / "buildschema.tcl")
        ]
