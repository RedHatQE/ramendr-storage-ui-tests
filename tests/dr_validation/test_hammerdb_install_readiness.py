"""Do not stop a PostgreSQL schema build while orders are still loading."""

from pathlib import Path
import subprocess

import pytest


INSTALLER = (
    Path(__file__).resolve().parents[2] / "dr-validation/hammerdb/install-on-vm.sh"
)


def _check_schema(*, procedures=5, warehouses=1, built_warehouses=1, short_table=""):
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
    *FROM*)
      local count table
      for table in warehouse district customer stock item orders order_line new_order history; do
        if [[ "$query" != *\""$table"\"* ]]; then continue; fi
        case "$table" in
          warehouse) count=$BUILT_WAREHOUSES ;;
          district) count=$((10 * BUILT_WAREHOUSES)) ;;
          customer|orders|history) count=$((30000 * BUILT_WAREHOUSES)) ;;
          stock) count=$((100000 * BUILT_WAREHOUSES)) ;;
          item) count=100000 ;;
          order_line) count=$((150000 * BUILT_WAREHOUSES)) ;;
          new_order) count=0 ;;
        esac
        if [[ "$table" == "$SHORT_TABLE" ]]; then count=$((count - 1)); fi
        echo "$count"; return
      done
      return 1 ;;
    *) echo "Unexpected query" >&2; return 1 ;;
  esac
}
tpcc_schema_populated
"""
    )
    result = subprocess.run(
        [
            "bash",
            "-c",
            f"PROCEDURES={procedures}\nWAREHOUSES={warehouses}\n"
            f"BUILT_WAREHOUSES={built_warehouses}\nSHORT_TABLE={short_table}\n"
            + script,
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    return result


@pytest.mark.parametrize("procedures,ready", [(0, False), (4, False), (5, True)])
def test_schema_readiness_requires_all_transaction_procedures(procedures, ready):
    result = _check_schema(procedures=procedures)
    assert (result.returncode == 0) is ready, result.stderr


@pytest.mark.parametrize(
    "warehouses,built,ready", [(1, 1, True), (2, 1, False), (2, 2, True)]
)
def test_schema_readiness_matches_requested_warehouse_scale(warehouses, built, ready):
    result = _check_schema(warehouses=warehouses, built_warehouses=built)
    assert (result.returncode == 0) is ready, result.stderr


@pytest.mark.parametrize(
    "table",
    [
        "warehouse",
        "district",
        "customer",
        "stock",
        "item",
        "orders",
        "order_line",
        "history",
    ],
)
def test_schema_readiness_rejects_each_underpopulated_table(table):
    assert (
        _check_schema(warehouses=2, built_warehouses=2, short_table=table).returncode
        != 0
    )


@pytest.mark.parametrize(
    "outcome", ["failed", "timeout", "missing-marker", "incomplete"]
)
def test_build_failure_reports_counts_and_journal_before_exit(tmp_path, outcome):
    source = INSTALLER.read_text()
    block = (
        'if ! tpcc_schema_populated; then\n  echo "Starting HammerDB'
        + source.split(
            'if ! tpcc_schema_populated; then\n  echo "Starting HammerDB', 1
        )[1].split('tpcc_tables="', 1)[0]
    )
    harness = r"""
set -euo pipefail
ready=0
tpcc_schema_populated() { [[ "$ready" == 1 ]]; }
tpcc_schema_count_summary() { echo 'warehouse=1 customer=30000'; }
stop_hammerdb_writer_units() { echo cleanup; }
sudo() {
  case "$*" in
    'systemctl start ramendr-dr-hammerdb-build.service')
      case "$OUTCOME" in
        failed) return 1 ;;
        timeout) return 124 ;;
        missing-marker) ready=1 ;;
        incomplete) touch "$HAMMERDB_STATE_DIR/schema-built" ;;
      esac ;;
    'journalctl -u ramendr-dr-hammerdb-build.service --no-pager -n 40')
      echo build-journal; return 1 ;;
    *) echo 'unexpected command' >&2; return 1 ;;
  esac
}
sleep() { echo 'unexpected poll' >&2; exit 99; }
"""
    result = subprocess.run(
        [
            "bash",
            "-c",
            'HAMMERDB_STATE_DIR="$1"\nOUTCOME="$2"\nWAREHOUSES=2\n' + harness + block,
            "test",
            str(tmp_path),
            outcome,
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    assert "warehouse=1 customer=30000" in result.stdout
    assert "build-journal" in result.stdout
    assert "cleanup" in result.stdout
    assert "unexpected poll" not in result.stderr
