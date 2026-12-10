"""Generated Tcl handles credentials as data and never serializes them."""

import os
from pathlib import Path
import shutil
import subprocess


AUTOPILOT = (
    Path(__file__).resolve().parents[2] / "dr-validation/hammerdb/run-autopilot.sh"
)


def test_generated_tcl_keeps_credentials_in_environment(tmp_path: Path) -> None:
    source = AUTOPILOT.read_text()
    functions = (
        "write_build_script() {"
        + source.split("write_build_script() {", 1)[1].split(
            'if [[ ! -f "${STATE_DIR}/schema-built" ]]', 1
        )[0]
    )
    env = os.environ.copy()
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
