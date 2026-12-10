"""Do not stop a PostgreSQL schema build while orders are still loading."""

from pathlib import Path
import subprocess

import pytest


INSTALLER = (
    Path(__file__).resolve().parents[2] / "dr-validation/hammerdb/install-on-vm.sh"
)


@pytest.mark.parametrize("procedures,ready", [(0, False), (4, False), (5, True)])
def test_schema_readiness_requires_all_transaction_procedures(
    procedures: int, ready: bool
) -> None:
    source = INSTALLER.read_text()
    # Source only function definitions, never the installer actions.
    functions = source.split("pg_quote_ident() {", 1)[1].split(
        'echo "=== RamenDR HammerDB install', 1
    )[0]
    script = (
        "pg_quote_ident() {"
        + functions
        + r"""
PG_DATABASE=tpcc
PSQL=psql
sudo() {
  local query="${!#}"
  case "$query" in
    *information_schema.tables*) echo 1 ;;
    *pg_proc*) echo "$PROCEDURES" ;;
    *'"warehouse"'*) echo 1 ;;
    *'"district"'*) echo 10 ;;
    *'"customer"'*) echo 30000 ;;
    *'"stock"'*|*'"item"'*) echo 100000 ;;
    *) echo "Unexpected query" >&2; return 1 ;;
  esac
}
tpcc_schema_populated
"""
    )
    result = subprocess.run(
        ["bash", "-c", f"PROCEDURES={procedures}\n" + script],
        text=True,
        capture_output=True,
        check=False,
    )
    assert (result.returncode == 0) is ready, result.stderr
