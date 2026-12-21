#!/usr/bin/env bash
# Build HammerDB TPC-C schema once, then run continuous timed OLTP load.
set -euo pipefail

ENV_FILE="${DR_VALIDATION_DB_ENV_FILE:-/etc/ramendr-dr-validation/db.env}"
if [[ -f "$ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
fi

HAMMERDB_HOME="${HAMMERDB_HOME:-${DR_VALIDATION_HAMMERDB_HOME:-/opt/hammerdb/current}}"
WAREHOUSES="${DR_VALIDATION_HAMMERDB_WAREHOUSES:-1}"
VUS="${DR_VALIDATION_HAMMERDB_VUS:-2}"
STATE_DIR="${DR_VALIDATION_HAMMERDB_STATE_DIR:-${DR_VALIDATION_DATA_ROOT:-/var/lib/ramendr-dr-validation}/hammerdb}"
for setting in WAREHOUSES VUS; do
  if [[ ! "${!setting}" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: ${setting} must be a positive integer" >&2
    exit 1
  fi
done
BUILD_VUS="${VUS}"
if [[ "${WAREHOUSES}" -lt "${BUILD_VUS}" ]]; then
  BUILD_VUS="${WAREHOUSES}"
fi
PG_SUPERUSER="${DR_VALIDATION_PG_SUPERUSER:-postgres}"
PG_SUPERUSER_PASSWORD="${DR_VALIDATION_PG_SUPERUSER_PASSWORD:-postgres}"

PG_HOST="${DR_VALIDATION_PG_HOST:-127.0.0.1}"
PG_PORT="${DR_VALIDATION_PG_PORT:-5432}"
PG_DATABASE="${DR_VALIDATION_PG_DATABASE:-tpcc}"
PG_USER="${DR_VALIDATION_PG_USER:-hammerdb}"
PG_PASSWORD="${DR_VALIDATION_PG_PASSWORD:-hammerdb}"
# Generated Tcl files must not contain credentials. HammerDB inherits these
# values from the process environment, including for a schema-only repair.
export PG_PASSWORD PG_SUPERUSER_PASSWORD

cd "$HAMMERDB_HOME"

mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR"
export TMPDIR="${STATE_DIR}/tmp"
mkdir -p "$STATE_DIR/tmp"
chmod 700 "$STATE_DIR/tmp"
export LD_LIBRARY_PATH="${DR_VALIDATION_PG_LIB_DIR:+${DR_VALIDATION_PG_LIB_DIR}:}${LD_LIBRARY_PATH:-/opt/pgdistro/percona-postgresql16/lib}"

write_build_script() {
  cat >"${STATE_DIR}/buildschema.tcl" <<EOF
# Keep workload configuration (including credentials) out of the jobs database.
catch {
  hdbjobs close
  dict set ::genericdict commandline jobs_disable 1
  jobs::init_job_tables
}
dbset db pg
dbset bm TPC-C
diset connection pg_host ${PG_HOST}
diset connection pg_port ${PG_PORT}
diset connection pg_sslmode prefer
diset tpcc pg_count_ware ${WAREHOUSES}
diset tpcc pg_num_vu ${BUILD_VUS}
diset tpcc pg_superuser ${PG_SUPERUSER}
diset tpcc pg_defaultdbase postgres
diset tpcc pg_user ${PG_USER}
diset tpcc pg_dbase ${PG_DATABASE}
diset tpcc pg_tspace pg_default
diset tpcc pg_storedprocs true
diset tpcc pg_partition false
dict set ::configpostgresql tpcc pg_superuserpass \$::env(PG_SUPERUSER_PASSWORD)
dict set ::configpostgresql tpcc pg_pass \$::env(PG_PASSWORD)
puts "SCHEMA BUILD START"
buildschema
puts "SCHEMA BUILD DONE"
EOF
}

write_run_script() {
  cat >"${STATE_DIR}/runload.tcl" <<'EOF'
catch {
  hdbjobs close
  dict set ::genericdict commandline jobs_disable 1
  jobs::init_job_tables
}
proc wait_to_complete {} {
  while {![vucomplete]} {
    update
    after 100
  }
}
EOF
  cat >>"${STATE_DIR}/runload.tcl" <<EOF
dbset db pg
dbset bm TPC-C
diset connection pg_host ${PG_HOST}
diset connection pg_port ${PG_PORT}
diset connection pg_sslmode prefer
diset tpcc pg_superuser ${PG_SUPERUSER}
diset tpcc pg_defaultdbase postgres
diset tpcc pg_user ${PG_USER}
diset tpcc pg_dbase ${PG_DATABASE}
diset tpcc pg_driver timed
diset tpcc pg_total_iterations 10000000
diset tpcc pg_rampup 0
diset tpcc pg_duration 86400
diset tpcc pg_vacuum true
diset tpcc pg_timeprofile true
diset tpcc pg_allwarehouse true
dict set ::configpostgresql tpcc pg_superuserpass \$::env(PG_SUPERUSER_PASSWORD)
dict set ::configpostgresql tpcc pg_pass \$::env(PG_PASSWORD)
while {1} {
  loadscript
  vuset vu ${VUS}
  vucreate
  tcstart
  vurun
  wait_to_complete
  vudestroy
  tcstop
}
EOF
}

schema_is_complete() {
  local psql="${DR_VALIDATION_PSQL:-psql}" result
  if ! command -v "$psql" >/dev/null 2>&1; then
    psql="${DR_VALIDATION_PG_LIB_DIR:-/opt/pgdistro/percona-postgresql16/lib}/../bin/psql"
  fi
  # HammerDB can return zero even when its VU failed. Check the actual tables
  # and procedures; suppress client diagnostics that could contain credentials.
  result="$(PGPASSWORD="$PG_PASSWORD" "$psql" -X -w -v ON_ERROR_STOP=1 \
    -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -d "$PG_DATABASE" -Atqc "
SELECT
  (SELECT count(*) FROM public.warehouse) >= ${WAREHOUSES}
  AND (SELECT count(*) FROM public.district) >= 10::bigint * ${WAREHOUSES}
  AND (SELECT count(*) FROM public.customer) >= 30000::bigint * ${WAREHOUSES}
  AND (SELECT count(*) FROM public.stock) >= 100000::bigint * ${WAREHOUSES}
  AND (SELECT count(*) FROM public.item) >= 100000
  AND (SELECT count(*) FROM public.orders) >= 30000::bigint * ${WAREHOUSES}
  AND (SELECT count(*) FROM public.history) >= 30000::bigint * ${WAREHOUSES}
  AND (SELECT count(*) FROM public.order_line) >= 150000::bigint * ${WAREHOUSES}
  AND (SELECT count(*) FROM public.new_order) >= 0
  AND (SELECT count(DISTINCT p.proname) FROM pg_proc p
       JOIN pg_namespace n ON n.oid=p.pronamespace
       WHERE n.nspname='public' AND p.prokind='p'
       AND p.proname IN ('neword','payment','delivery','ostat','slev')) = 5;
" 2>/dev/null)" || return 1
  [[ "$result" == "t" ]]
}

database_is_empty() {
  local psql="${DR_VALIDATION_PSQL:-psql}" result
  if ! command -v "$psql" >/dev/null 2>&1; then
    psql="${DR_VALIDATION_PG_LIB_DIR:-/opt/pgdistro/percona-postgresql16/lib}/../bin/psql"
  fi
  # Fail closed on connection/query errors; never build over existing objects.
  result="$(PGPASSWORD="$PG_PASSWORD" "$psql" -X -w -v ON_ERROR_STOP=1 \
    -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -d "$PG_DATABASE" -Atqc "
SELECT NOT EXISTS (
  SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND n.nspname !~ '^pg_toast' AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
);
" 2>/dev/null)" || return 1
  [[ "$result" == "t" ]]
}

if schema_is_complete; then
  # Recover a missing marker without rebuilding an already populated database.
  touch "${STATE_DIR}/schema-built"
elif [[ -f "${STATE_DIR}/schema-built" ]] || ! database_is_empty; then
  echo "ERROR: HammerDB TPC-C schema is incomplete or cannot be verified; refusing to rebuild an existing or unverifiable database" >&2
  echo "Rerun install-on-vm.sh to rebuild the database." >&2
  exit 1
else
  echo "Building HammerDB TPC-C schema (${WAREHOUSES} warehouse(s))..."
  write_build_script
  if ! ./hammerdbcli tcl auto "${STATE_DIR}/buildschema.tcl"; then
    echo "ERROR: HammerDB buildschema failed"
    exit 1
  fi
  if ! schema_is_complete; then
    echo "ERROR: HammerDB TPC-C schema is incomplete or cannot be verified" >&2
    exit 1
  fi
  touch "${STATE_DIR}/schema-built"
fi

if [[ "${1:-}" == "--build-only" ]]; then
  exit 0
fi

echo "Starting HammerDB TPC-C workload..."
write_run_script
exec ./hammerdbcli tcl auto "${STATE_DIR}/runload.tcl"
