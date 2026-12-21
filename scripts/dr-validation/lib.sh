#!/usr/bin/env bash
# Shared helpers for DR validation scripts (no secrets logged).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DR_VALIDATION_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DR_VALIDATION_DIR="${DR_VALIDATION_DIR:-$REPO_ROOT/dr-validation}"
VM_NAMESPACE="${VM_NAMESPACE:-gitops-vms}"
DRPC_NAMESPACE="${DRPC_NAMESPACE:-openshift-dr-ops}"
DRPC_NAME="${DRPC_NAME:-gitops-vm-protection}"
PLACEMENT_NAME="${PLACEMENT_NAME:-gitops-vm-protection-placement-1}"

SSH_USER="${SSH_USER:-cloud-user}"
SSH_IDENTITY_FILE="${SSH_IDENTITY_FILE:-$HOME/.ssh/id_rsa}"
DR_VALIDATION_LOG_PATH="${DR_VALIDATION_LOG_PATH:-/var/lib/ramendr-dr-validation/timestamps.log}"
DR_VALIDATION_MODE="${DR_VALIDATION_MODE:-hammerdb}"
# Legacy single-VM filter (used only when DR_VALIDATION_HAMMERDB_ALL_VMS=0).
DR_VALIDATION_HAMMERDB_VM="${DR_VALIDATION_HAMMERDB_VM:-rhel9-node-001}"
# Install HammerDB on every edge VM in gitops-vms (2 Linux + 2 Windows by default).
DR_VALIDATION_HAMMERDB_ALL_VMS="${DR_VALIDATION_HAMMERDB_ALL_VMS:-1}"
# Optional comma-separated VM name filter (overrides ALL_VMS and legacy HAMMERDB_VM).
DR_VALIDATION_HAMMERDB_VMS="${DR_VALIDATION_HAMMERDB_VMS:-}"
# SQL Server 2022 Express media for Windows HammerDB. Prefer the full SQLEXPR
# offline installer: the old SQL2022-SSEI-Expr.exe CDN path 404s, and
# go.microsoft.com/fwlink/?linkid=2216019 now redirects to SQL 2025 Express.
# Override with a reachable SSEI or SQLEXPR URL if needed (basename becomes the staged filename).
DR_VALIDATION_SQL_SSEI_URL="${DR_VALIDATION_SQL_SSEI_URL:-https://download.microsoft.com/download/3/8/d/38de7036-2433-4207-8eae-06e247e17b25/SQLEXPR_x64_ENU.exe}"
DR_VALIDATION_PYTHON_WINDOWS_VERSION="${DR_VALIDATION_PYTHON_WINDOWS_VERSION:-3.12.7}"
DR_VALIDATION_PYTHON_WINDOWS_URL="${DR_VALIDATION_PYTHON_WINDOWS_URL:-https://www.python.org/ftp/python/${DR_VALIDATION_PYTHON_WINDOWS_VERSION}/python-${DR_VALIDATION_PYTHON_WINDOWS_VERSION}-amd64.exe}"
DR_VALIDATION_ODBC_DRIVER_MSI_URL="${DR_VALIDATION_ODBC_DRIVER_MSI_URL:-https://go.microsoft.com/fwlink/?linkid=2361646}"
WINDOWS_SSH_USER="${WINDOWS_SSH_USER:-Administrator}"
VALUES_SECRET="${VALUES_SECRET:-$HOME/values-secret.yaml}"
# Full fleet size in gitops-vms (2 Linux + 2 Windows); post-DR checks still use this.
DR_VALIDATION_EXPECTED_VMS="${DR_VALIDATION_EXPECTED_VMS:-4}"
# Linux DR data disk mount and PostgreSQL split-tablespace layout (see hammerdb/install-on-vm.sh).
DR_VALIDATION_DATA_DISK_MOUNT="${DR_VALIDATION_DATA_DISK_MOUNT:-/mnt/ramendr-data}"
DR_VALIDATION_OS_TABLESPACE="${DR_VALIDATION_OS_TABLESPACE:-ramendr_os}"
# Windows DR data disk drive letter for SQL Server PRIMARY filegroup (audit uses ramendr_os on OS disk).
DR_VALIDATION_DATA_DISK_DRIVE="${DR_VALIDATION_DATA_DISK_DRIVE:-D}"
# Bootstrap waits only for Linux edge VMs (Windows DR bootstrap is separate).
DR_VALIDATION_BOOTSTRAP_VM_COUNT="${DR_VALIDATION_BOOTSTRAP_VM_COUNT:-2}"
DR_VALIDATION_BOOTSTRAP_VM_PATTERN="${DR_VALIDATION_BOOTSTRAP_VM_PATTERN:-rhel}"
DR_VALIDATION_DB_SNAPSHOT_ROOT="${DR_VALIDATION_DB_SNAPSHOT_ROOT:-${REPO_ROOT}/.work/dr-validation-db/auto}"
# Semver-tagged utility container for in-cluster DR validation Jobs (override via env).
# Spokes are amd64-only; bump the tag when intentionally upgrading utility-container.
DR_VALIDATION_UTILITY_CONTAINER_IMAGE="${DR_VALIDATION_UTILITY_CONTAINER_IMAGE:-quay.io/validatedpatterns/utility-container:v1.0.5}"
DR_VALIDATION_INTERVAL="${DR_VALIDATION_INTERVAL:-10.0}"
DR_VALIDATION_SNAPSHOT_INTERVAL="${DR_VALIDATION_SNAPSHOT_INTERVAL:-300}"
DR_VALIDATION_SNAPSHOT_KEEP="${DR_VALIDATION_SNAPSHOT_KEEP:-1}"
AUTO_SNAPSHOT_ROOT="${REPO_ROOT}/.work/dr-validation-logs/auto"
# shellcheck disable=SC2034  # used by start/stop/snapshot-daemon.sh via source
SNAPSHOT_DAEMON_PID_FILE="${REPO_ROOT}/.work/dr-validation-snapshot-daemon.pid"
# shellcheck disable=SC2034  # used by start/stop/snapshot-daemon.sh via source
SNAPSHOT_DAEMON_LOG="${REPO_ROOT}/.work/dr-validation-snapshot-daemon.log"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log() { echo -e "${GREEN}[dr-validation]${NC} $*"; }
warn() { echo -e "${YELLOW}[dr-validation] WARNING:${NC} $*"; }
err() { echo -e "${RED}[dr-validation] ERROR:${NC} $*" >&2; }

require_cmd() {
  local c
  for c in "$@"; do
    command -v "$c" &>/dev/null || { err "Missing required command: $c"; exit 1; }
  done
}

# Convert a Kubernetes duration ("5m", "120s", "1h30m", "1d", "500ms") to whole seconds.
dr_validation_duration_to_seconds() {
  local raw="${1:-}"
  [[ -n "$raw" ]] || return 1
  python3 - "$raw" <<'PY'
import re
import sys

raw = sys.argv[1].strip()
if not raw:
    sys.exit(1)
if raw.isdigit():
    print(int(raw))
    raise SystemExit(0)
units = {"d": 86400, "h": 3600, "m": 60, "s": 1, "ms": 0.001}
parts = re.findall(r"(\d+(?:\.\d+)?)(ms|d|h|m|s)", raw)
if not parts or "".join(num + unit for num, unit in parts) != raw:
    sys.exit(1)
print(int(sum(float(num) * units[unit] for num, unit in parts)))
PY
}

# Print the schedulingInterval of the DRPolicy behind the VM-protection DRPC.
# The policy is the source of truth for the post-DR RPO threshold (5m -> 300s);
# DR_VALIDATION_MAX_RPO_SECONDS remains an explicit operator override.
# shellcheck disable=SC2120  # optional policy name; callers may pass one
dr_policy_interval_seconds() {
  local policy="${1:-}" raw seconds
  if [[ -z "$policy" ]]; then
    if ! policy="$(oc get drplacementcontrol "$DRPC_NAME" -n "$DRPC_NAMESPACE" \
      -o jsonpath='{.spec.drPolicyRef.name}' --request-timeout=20s 2>/dev/null)"; then
      return 1
    fi
  fi
  [[ -n "$policy" ]] || return 1
  if ! raw="$(oc get drpolicy "$policy" \
    -o jsonpath='{.spec.schedulingInterval}' --request-timeout=20s 2>/dev/null)"; then
    return 1
  fi
  [[ -n "$raw" ]] || return 1
  seconds="$(dr_validation_duration_to_seconds "$raw" 2>/dev/null || true)"
  [[ -n "$seconds" ]] || return 1
  echo "$seconds"
}

# Max allowed data loss after DR: explicit override, else the DRPolicy interval.
dr_validation_max_rpo_seconds() {
  if [[ -n "${DR_VALIDATION_MAX_RPO_SECONDS:-}" ]]; then
    echo "$DR_VALIDATION_MAX_RPO_SECONDS"
    return 0
  fi
  local seconds
  if seconds="$(dr_policy_interval_seconds)"; then
    echo "$seconds"
    return 0
  fi
  echo "${DR_VALIDATION_MAX_RPO_FALLBACK_SECONDS:-300}"
}

# Machine-readable provenance; the numeric fallback is diagnostic, not proof of RPO.
dr_validation_rpo_threshold() {
  local seconds source verified
  source=fallback verified=false
  seconds="${DR_VALIDATION_MAX_RPO_FALLBACK_SECONDS:-300}"
  if [[ -n "${DR_VALIDATION_MAX_RPO_SECONDS:-}" ]]; then
    seconds="$DR_VALIDATION_MAX_RPO_SECONDS" source=override verified=true
  elif seconds="$(dr_policy_interval_seconds)"; then
    source=drpolicy verified=true
  else
    seconds="${DR_VALIDATION_MAX_RPO_FALLBACK_SECONDS:-300}"
  fi
  python3 - "$seconds" "$source" "$verified" <<'PYCODE'
import json, math, sys
try:
    seconds = float(sys.argv[1])
except ValueError:
    seconds = 0
valid = math.isfinite(seconds) and seconds > 0
print(json.dumps({"seconds": seconds if valid else None, "source": sys.argv[2],
                  "verified": valid and sys.argv[3] == "true"}))
PYCODE
}

# Distinguish source release from the later VM boot/health wait. No storage wipe
# is authorized here; return the outstanding obligation to the operator.
wait_for_dr_cleanup_release() {
  local deadline=$((SECONDS + ${POST_DR_RELEASE_TIMEOUT_SECONDS:-300})) state progression
  while :; do
    if ! state="$(oc get drplacementcontrol "$DRPC_NAME" -n "$DRPC_NAMESPACE" -o json --request-timeout=20s 2>/dev/null)"; then
      state=""
    fi
    progression="$(printf '%s' "$state" | python3 -c '
import json,sys
try:
    status=json.load(sys.stdin).get("status") or {}
    print((status.get("progression") or status.get("phase") or "").strip().lower())
except (ValueError, AttributeError):
    print("unavailable")
' 2>/dev/null || true)"
    case "$progression" in
      completed|deployed|failedover|relocated) return 0 ;;
    esac
    if [[ "$SECONDS" -ge "$deadline" ]]; then
      echo "DR source release is unverified (progression=${progression:-unavailable})." >&2
      echo "Operator action required: inspect DRPC/VRG and remaining source DataVolumes/PVCs; choose storage cleanup explicitly, then rerun." >&2
      return 2
    fi
    sleep 5
  done
}

determine_primary_cluster() {
  local placement_cluster
  placement_cluster=$(oc get placementdecision -n "$DRPC_NAMESPACE" \
    -l cluster.open-cluster-management.io/placement="$PLACEMENT_NAME" \
    -o jsonpath='{.items[0].status.decisions[0].clusterName}' 2>/dev/null || true)
  if [[ -n "$placement_cluster" ]]; then
    echo "$placement_cluster"
    return 0
  fi
  oc get drplacementcontrol "$DRPC_NAME" -n "$DRPC_NAMESPACE" \
    -o jsonpath='{.spec.preferredCluster}' 2>/dev/null || true
}

resolve_spoke_kubeconfig() {
  local cluster="$1"
  local install_dir=""
  case "$cluster" in
    ocp-primary) install_dir="${PRIMARY_INSTALL_DIR:-$HOME/git/ocp-primary-install}" ;;
    ocp-secondary) install_dir="${SECONDARY_INSTALL_DIR:-$HOME/git/ocp-secondary-install}" ;;
    *)
      err "Unknown cluster name: $cluster (expected ocp-primary or ocp-secondary)"
      return 1
      ;;
  esac
  local kc="$install_dir/auth/kubeconfig"
  if [[ ! -f "$kc" ]]; then
    err "Kubeconfig not found: $kc"
    return 1
  fi
  echo "$kc"
}

list_vm_ssh_hosts() {
  local kubeconfig="$1"
  KUBECONFIG="$kubeconfig" VM_NAMESPACE="$VM_NAMESPACE" python3 -c "
import json, os, subprocess, sys

raw = subprocess.check_output(
    ['oc', 'get', 'route,service,vmi', '-n', os.environ['VM_NAMESPACE'], '-o', 'json'],
    env=os.environ,
)
data = json.loads(raw)
items = data.get('items', [])
routes = [i for i in items if i.get('kind') == 'Route']
services = [i for i in items if i.get('kind') == 'Service']
vmis = [i for i in items if i.get('kind') == 'VirtualMachineInstance']

hosts = {}
for route in routes:
    name = route['metadata']['name']
    host = route.get('status', {}).get('ingress', [{}])[0].get('host', '')
    if host:
        hosts[name] = host

if hosts:
    for name, host in sorted(hosts.items()):
        print(f'{name}\t{host}\t22')
    sys.exit(0)

# No Routes (common with NodePort-only gitops-vms): use node IP + NodePort on the VMI node.
node_ips = {}
for vmi in vmis:
    if vmi.get('status', {}).get('phase') != 'Running':
        continue
    name = vmi['metadata']['name']
    node = vmi.get('status', {}).get('nodeName', '')
    if node:
        node_ips[name] = node

nodes_json = json.loads(subprocess.check_output(
    ['oc', 'get', 'nodes', '-o', 'json'],
    env=os.environ,
))
node_addr = {}
for node in nodes_json.get('items', []):
    nname = node['metadata']['name']
    ext = ''
    internal = ''
    for addr in node.get('status', {}).get('addresses', []):
        if addr.get('type') == 'ExternalIP':
            ext = addr.get('address', '')
        if addr.get('type') == 'InternalIP':
            internal = addr.get('address', '')
    node_addr[nname] = ext or internal

for svc in services:
    name = svc['metadata']['name']
    spec = svc.get('spec', {})
    if spec.get('type') != 'NodePort':
        continue
    ports = [p for p in spec.get('ports', []) if p.get('port') == 22 or p.get('name') == 'ssh']
    if not ports:
        continue
    nodeport = ports[0].get('nodePort')
    if not nodeport:
        continue
    node = node_ips.get(name, '')
    ip = node_addr.get(node, '')
    if ip:
        print(f'{name}\t{ip}\t{nodeport}')
"
}

# Password line from a cloud-init userData blob (VALUES_SECRET / Vault).
password_from_cloud_init_userdata() {
  local userdata="${1:-}"
  [[ -n "$userdata" ]] || return 1
  python3 -c "
import re, sys
m = re.search(r'(?m)^password:\s*(\S+)\s*$', sys.argv[1])
sys.exit(1) if not m else print(m.group(1))
" "$userdata" 2>/dev/null
}

cloud_init_password_from_vault() {
  ensure_hub_kubeconfig
  local userdata
  userdata="$(oc exec -n vault vault-0 -- vault kv get -field=userData secret/global/cloud-init 2>/dev/null || true)"
  password_from_cloud_init_userdata "$userdata" 2>/dev/null || true
}

windows_admin_password_from_vault() {
  ensure_hub_kubeconfig
  oc exec -n vault vault-0 -- vault kv get -field=password secret/global/windows-admin 2>/dev/null || true
}

# Print one field from VALUES_SECRET for secret <name> / field <field>.
# Supports flat "name:\n  field: value" and v2.0 nested fields list (same
# secret_block boundary rules exercised by test-lib.sh).
values_secret_field() {
  local secret_name="$1" field_name="$2"
  [[ -f "$VALUES_SECRET" ]] || return 1
  python3 - "$VALUES_SECRET" "$secret_name" "$field_name" <<'PY'
import re, sys

text = open(sys.argv[1]).read()
secret, field = sys.argv[2], sys.argv[3]

# Flat form: only search inside this secret's indented block (do not
# leak into a later top-level secret's same-named field, e.g. password).
flat = re.search(rf"(?m)^( *){re.escape(secret)}:\s*$", text)
if flat:
    indent, start = flat.group(1), flat.end()
    if text[start:start + 1] == "\n":
        start += 1
    pos, base_width = start, len(indent)
    for line in text[start:].splitlines(keepends=True):
        if line.strip():
            width = len(line) - len(line.lstrip(" "))
            if width <= base_width:
                break
        pos += len(line)
    section = text[start:pos]
    child_indent = None
    for line in section.splitlines():
        if line.strip():
            child_indent = len(line) - len(line.lstrip(" "))
            break
    if child_indent is not None:
        fm = re.search(
            rf"(?m)^{' ' * child_indent}{re.escape(field)}:\s*(.*)$",
            section,
        )
        if fm:
            raw = fm.group(1).rstrip()
            if raw.startswith(("|", ">")):
                after = section[fm.end() :]
                if after.startswith("\n"):
                    after = after[1:]
                lines = []
                content_indent = None
                for line in after.splitlines(keepends=True):
                    if line.strip():
                        width = len(line) - len(line.lstrip(" "))
                        if width <= child_indent:
                            break
                        if content_indent is None:
                            content_indent = width
                        lines.append(
                            line[content_indent:] if content_indent <= len(line) else ""
                        )
                    else:
                        lines.append("\n" if line.endswith("\n") else "")
                print("".join(lines).rstrip("\n"))
                raise SystemExit(0)
            val = raw.strip()
            if val[:1] in "'\"" and val[-1:] == val[:1]:
                val = val[1:-1]
            else:
                val = val.split("#", 1)[0].strip().strip("'\"")
            if val:
                print(val)
                raise SystemExit(0)

def _block_end(rest: str, indent: str) -> int:
    indent_width = len(indent)
    pos = 0
    for line in rest.splitlines(keepends=True):
        stripped = line.strip()
        if stripped:
            width = len(line) - len(line.lstrip(" "))
            if width < indent_width:
                return pos
            if width == indent_width and re.match(r"- (?:name:|fields:)", stripped):
                return pos
        pos += len(line)
    return len(rest)

def secret_block(name: str) -> str:
    m = re.search(rf"^( *)- name:\s*{re.escape(name)}\s*$", text, re.MULTILINE)
    if m:
        indent = m.group(1)
        rest = text[m.end() :]
        return text[m.start() : m.end() + _block_end(rest, indent)]
    for m in re.finditer(r"^( *)- fields:", text, re.MULTILINE):
        indent = m.group(1)
        rest = text[m.end() :]
        block = text[m.start() : m.end() + _block_end(rest, indent)]
        if re.search(rf"name:\s*{re.escape(name)}\s*$", block, re.MULTILINE):
            return block
    return ""

block = secret_block(secret)
if not block:
    raise SystemExit(1)
m = re.search(
    rf"^\s*- name:\s*{re.escape(field)}\s*\n(\s*)value:\s*(.*)$",
    block,
    re.MULTILINE,
)
if not m:
    raise SystemExit(1)
value_indent, raw = m.group(1), m.group(2).rstrip()
if raw.startswith(("|", ">")):
    base_width = len(value_indent)
    after = block[m.end() :]
    if after.startswith("\n"):
        after = after[1:]
    lines = []
    content_indent = None
    for line in after.splitlines(keepends=True):
        if line.strip():
            width = len(line) - len(line.lstrip(" "))
            if width <= base_width:
                break
            if content_indent is None:
                content_indent = width
            lines.append(line[content_indent:] if content_indent <= len(line) else "")
        else:
            lines.append("\n" if line.endswith("\n") else "")
    print("".join(lines).rstrip("\n"))
    raise SystemExit(0)
val = raw.strip()
if val[:1] in "'\"" and val[-1:] == val[:1]:
    val = val[1:-1]
else:
    val = val.split("#", 1)[0].strip().strip("'\"")
if not val:
    raise SystemExit(1)
print(val)
PY
}

# Linux edge SSH password: explicit env → Vault cloud-init → VALUES_SECRET.
# Sets LINUX_SSH_PASSWORD.
load_linux_ssh_password() {
  if [[ -n "${LINUX_SSH_PASSWORD:-}" ]]; then
    return 0
  fi
  if [[ -n "${DR_VALIDATION_SSH_PASSWORD:-}" ]]; then
    LINUX_SSH_PASSWORD="${DR_VALIDATION_SSH_PASSWORD}"
    return 0
  fi
  LINUX_SSH_PASSWORD="$(cloud_init_password_from_vault)"
  [[ -n "${LINUX_SSH_PASSWORD:-}" ]] && return 0
  LINUX_SSH_PASSWORD="$(values_secret_field cloud-init password 2>/dev/null || true)"
  [[ -n "${LINUX_SSH_PASSWORD:-}" ]] && return 0
  LINUX_SSH_PASSWORD="$(password_from_cloud_init_userdata "$(values_secret_field cloud-init userData 2>/dev/null || true)" || true)"
  [[ -n "${LINUX_SSH_PASSWORD:-}" ]]
}

SSH_OPTS=()

ssh_extra_opts() {
  SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=15)
  if [[ -f "$SSH_IDENTITY_FILE" ]]; then
    SSH_OPTS+=(-i "$SSH_IDENTITY_FILE")
  fi
}

# Seconds since the last valid record in a timestamp log (-1 if missing/empty).
log_last_record_age_seconds() {
  local log_file="$1"
  PYTHONPATH="${DR_VALIDATION_DIR}${PYTHONPATH:+:$PYTHONPATH}" python3 -c "
from datetime import datetime, timezone
from pathlib import Path
from ramendr_dr_validation.records import parse_line
import sys

path = Path(sys.argv[1])
if not path.is_file():
    print(-1)
    sys.exit(0)
lines = [ln for ln in path.read_text().splitlines() if ln.strip() and not ln.startswith('#')]
if not lines:
    print(-1)
    sys.exit(0)
rec = parse_line(lines[-1], len(lines))
age = (datetime.now(timezone.utc) - rec.timestamp).total_seconds()
print(int(age))
" "$log_file"
}

wait_for_edge_vms() {
  require_cmd oc python3
  local expected="${DR_VALIDATION_EXPECTED_VMS}"
  local max_tries="${DR_VALIDATION_WAIT_MAX_TRIES:-60}"
  local sleep_sec="${DR_VALIDATION_WAIT_SLEEP:-30}"

  ensure_hub_kubeconfig

  log "Waiting for ${expected} edge VM(s) and SSH routes in ${VM_NAMESPACE}..."
  local tries=0
  while [[ $tries -lt $max_tries ]]; do
    local primary spoke_kc running routes
    primary="$(determine_primary_cluster)"
    [[ -z "$primary" ]] && primary="ocp-primary"

    if ! spoke_kc="$(resolve_spoke_kubeconfig "$primary" 2>/dev/null)"; then
      sleep "$sleep_sec"
      tries=$((tries + 1))
      continue
    fi

    running=$(KUBECONFIG="$spoke_kc" oc get vm -n "$VM_NAMESPACE" --no-headers 2>/dev/null \
      | awk '$3 ~ /Running/ { c++ } END { print c+0 }')
    routes=0
    while IFS= read -r _; do
      routes=$((routes + 1))
    done < <(list_vm_ssh_hosts "$spoke_kc")

    log "  primary=${primary} running_vms=${running}/${expected} ssh_endpoints=${routes}/${expected}"
    if [[ "$running" -ge "$expected" ]] && [[ "$routes" -ge "$expected" ]]; then
      log "Edge VMs and SSH endpoints are ready on ${primary}."
      return 0
    fi
    sleep "$sleep_sec"
    tries=$((tries + 1))
  done
  err "Timed out waiting for edge VMs/routes."
  return 1
}

_count_vms_on_spoke() {
  local kubeconfig="$1" pattern="$2" status="${3:-}"
  KUBECONFIG="$kubeconfig" oc get vm -n "$VM_NAMESPACE" --no-headers 2>/dev/null \
    | awk -v pat="$pattern" -v st="$status" '
      $1 ~ pat { if (st == "" || $3 ~ st) c++ } END { print c+0 }'
}

_count_ssh_hosts_on_spoke() {
  local kubeconfig="$1" pattern="$2"
  local count=0 route_name
  while IFS=$'\t' read -r route_name _ _; do
    [[ -z "$route_name" ]] && continue
    [[ "$route_name" =~ $pattern ]] || continue
    count=$((count + 1))
  done < <(list_vm_ssh_hosts "$kubeconfig")
  echo "$count"
}

# Wait for HammerDB target VMs before bootstrap (respects allowlist via hammerdb_target_vm_count).
wait_for_bootstrap_vms_healthy() {
  local expected pattern
  if dr_validation_uses_hammerdb; then
    expected="$(hammerdb_target_vm_count)"
    pattern="."
  elif [[ "${DR_VALIDATION_HAMMERDB_ALL_VMS:-1}" == "1" ]]; then
    expected="${DR_VALIDATION_EXPECTED_VMS:-4}"
    pattern="."
  else
    expected="${DR_VALIDATION_BOOTSTRAP_VM_COUNT:-2}"
    pattern="${DR_VALIDATION_BOOTSTRAP_VM_PATTERN:-rhel}"
  fi
  local max_tries="${DR_VALIDATION_HEALTH_WAIT_TRIES:-40}"
  local sleep_sec="${DR_VALIDATION_HEALTH_WAIT_SLEEP:-30}"

  require_cmd oc python3
  ensure_hub_kubeconfig

  log "Waiting for ${expected} Running edge VM(s) matching '${pattern}' on current primary (up to $((max_tries * sleep_sec / 60)) min)..."
  local tries=0
  while [[ $tries -lt $max_tries ]]; do
    local primary spoke_kc running
    primary="$(determine_primary_cluster)"
    [[ -z "$primary" ]] && primary="ocp-primary"
    if ! spoke_kc="$(resolve_spoke_kubeconfig "$primary" 2>/dev/null)"; then
      sleep "$sleep_sec"
      tries=$((tries + 1))
      continue
    fi
    running="$(_count_vms_on_spoke "$spoke_kc" "$pattern" "Running")"
    log "  primary=${primary} running_bootstrap_vms=${running}/${expected} (pattern=${pattern})"
    if [[ "$running" -ge "$expected" ]]; then
      log "Bootstrap edge VMs are Running on ${primary}."
      return 0
    fi
    sleep "$sleep_sec"
    tries=$((tries + 1))
  done
  err "Timed out waiting for Running bootstrap VMs on primary."
  return 1
}

wait_for_bootstrap_ssh_endpoints() {
  local max_tries="${DR_VALIDATION_WAIT_MAX_TRIES:-60}"
  local sleep_sec="${DR_VALIDATION_WAIT_SLEEP:-30}"

  require_cmd oc python3
  ensure_hub_kubeconfig

  if dr_validation_uses_hammerdb; then
    local expected
    expected="$(hammerdb_target_vm_count)"
    log "Waiting for SSH endpoint(s) on ${expected} HammerDB target VM(s)..."
    local tries=0
    while [[ $tries -lt $max_tries ]]; do
      local primary spoke_kc hosts ready=0
      primary="$(determine_primary_cluster)"
      [[ -z "$primary" ]] && primary="ocp-primary"
      if spoke_kc="$(resolve_spoke_kubeconfig "$primary" 2>/dev/null)" && \
        hosts="$(get_hammerdb_vm_hosts "$spoke_kc" 2>/dev/null)" && [[ -n "$hosts" ]]; then
        while IFS= read -r _; do
          ready=$((ready + 1))
        done <<< "$hosts"
        log "  primary=${primary} hammerdb_ssh_endpoints=${ready}/${expected}"
        if [[ "$ready" -ge "$expected" ]]; then
          log "SSH endpoints ready for HammerDB targets on ${primary}."
          return 0
        fi
      else
        ready=0
        log "  primary=${primary} hammerdb_ssh_endpoints=${ready}/${expected}"
      fi
      log "  waiting for HammerDB SSH endpoints (attempt $((tries + 1))/${max_tries})..."
      sleep "$sleep_sec"
      tries=$((tries + 1))
    done
    err "Timed out waiting for HammerDB VM SSH endpoint(s)."
    return 1
  fi

  local expected="${DR_VALIDATION_BOOTSTRAP_VM_COUNT:-2}"
  local pattern="${DR_VALIDATION_BOOTSTRAP_VM_PATTERN:-rhel}"
  log "Waiting for ${expected} SSH endpoint(s) matching '${pattern}' in ${VM_NAMESPACE}..."
  local tries=0
  while [[ $tries -lt $max_tries ]]; do
    local primary spoke_kc routes
    primary="$(determine_primary_cluster)"
    [[ -z "$primary" ]] && primary="ocp-primary"
    if ! spoke_kc="$(resolve_spoke_kubeconfig "$primary" 2>/dev/null)"; then
      sleep "$sleep_sec"
      tries=$((tries + 1))
      continue
    fi
    routes="$(_count_ssh_hosts_on_spoke "$spoke_kc" "$pattern")"
    log "  primary=${primary} ssh_endpoints=${routes}/${expected} (pattern=${pattern})"
    if [[ "$routes" -ge "$expected" ]]; then
      log "Bootstrap SSH endpoints are ready on ${primary}."
      return 0
    fi
    sleep "$sleep_sec"
    tries=$((tries + 1))
  done
  err "Timed out waiting for bootstrap SSH endpoints."
  return 1
}

ensure_hub_kubeconfig() {
  local hub_install_dir="${HUB_INSTALL_DIR:-$HOME/git/hub-cluster-install}"
  if [[ -z "${KUBECONFIG:-}" ]] && [[ -f "${hub_install_dir}/auth/kubeconfig" ]]; then
    export KUBECONFIG="${hub_install_dir}/auth/kubeconfig"
  fi
}

collect_logs_to_dir() {
  local out_dir="$1"
  mkdir -p "$out_dir"
  require_cmd oc scp ssh python3
  ssh_extra_opts
  ensure_hub_kubeconfig

  local primary spoke_kc
  primary="$(determine_primary_cluster)"
  [[ -n "$primary" ]] || { err "Could not determine primary cluster"; return 1; }
  spoke_kc="$(resolve_spoke_kubeconfig "$primary")"

  local collected=0
  while IFS=$'\t' read -r route_name host port; do
    [[ -z "$route_name" ]] && continue
    port="${port:-22}"
    local dest="${out_dir}/${route_name}.timestamps.log"
    if scp -P "$port" "${SSH_OPTS[@]}" "${SSH_USER}@${host}:${DR_VALIDATION_LOG_PATH}" "$dest" 2>/dev/null; then
      collected=$((collected + 1))
    else
      warn "Could not fetch log from ${host}:${port}"
    fi
  done < <(list_vm_ssh_hosts "$spoke_kc")

  cat >"${out_dir}/metadata.json" <<META
{
  "collected_at_utc": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "primary_cluster": "${primary}",
  "vm_count": ${collected},
  "log_path": "${DR_VALIDATION_LOG_PATH}"
}
META

  if [[ "$collected" -eq 0 ]]; then
    err "No logs collected into ${out_dir}"
    return 1
  fi
  log "Collected ${collected} log(s) from ${primary} -> ${out_dir}"
  return 0
}

prune_auto_snapshots() {
  local keep="${DR_VALIDATION_SNAPSHOT_KEEP:-1}"
  [[ -d "$AUTO_SNAPSHOT_ROOT" ]] || return 0
  local dirs=()
  while IFS= read -r d; do
    dirs+=("$d")
  done < <(find "$AUTO_SNAPSHOT_ROOT" -mindepth 1 -maxdepth 1 -type d ! -name 'latest' | sort)
  local count=${#dirs[@]}
  if [[ "$count" -le "$keep" ]]; then
    return 0
  fi
  local to_remove=$((count - keep))
  local i=0
  for d in "${dirs[@]}"; do
    [[ $i -ge $to_remove ]] && break
    rm -rf "$d"
    i=$((i + 1))
  done
}

update_latest_snapshot_link() {
  local snap_dir="$1"
  mkdir -p "$AUTO_SNAPSHOT_ROOT"
  ln -sfn "$(basename "$snap_dir")" "${AUTO_SNAPSHOT_ROOT}/latest"
}

is_auto_db_snapshot_dir() {
  local out_dir="$1"
  local canonical_out="" canonical_root=""
  [[ -d "$out_dir" ]] || return 1
  canonical_out="$(cd "$out_dir" && pwd)"
  mkdir -p "$DR_VALIDATION_DB_SNAPSHOT_ROOT"
  canonical_root="$(cd "$DR_VALIDATION_DB_SNAPSHOT_ROOT" && pwd)"
  [[ "$canonical_out" == "${canonical_root}/"* ]]
}

update_latest_db_snapshot_link() {
  local snap_dir="$1"
  mkdir -p "$DR_VALIDATION_DB_SNAPSHOT_ROOT"
  ln -sfn "$(basename "$snap_dir")" "${DR_VALIDATION_DB_SNAPSHOT_ROOT}/latest"
}

# Resolve auto/latest to an absolute baseline directory.
# Returns 0 and prints the path when valid; 1 when missing; 2 when dangling.
resolve_db_baseline_dir() {
  local root="$1"
  local link="${root}/latest"
  local resolved=""
  if [[ ! -L "$link" ]]; then
    return 1
  fi
  if resolved="$(cd "$link" 2>/dev/null && pwd)"; then
    echo "$resolved"
    return 0
  fi
  return 2
}

seed_db_baseline_snapshot_if_missing() {
  local stamp dest count
  mkdir -p "$DR_VALIDATION_DB_SNAPSHOT_ROOT"
  if [[ -L "${DR_VALIDATION_DB_SNAPSHOT_ROOT}/latest" ]]; then
    shopt -s nullglob
    local existing=("${DR_VALIDATION_DB_SNAPSHOT_ROOT}/latest"/*.db-snapshot.json)
    shopt -u nullglob
    if [[ ${#existing[@]} -ge 1 ]]; then
      return 0
    fi
  fi
  stamp="$(date +%Y%m%d-%H%M%S)"
  dest="${DR_VALIDATION_DB_SNAPSHOT_ROOT}/${stamp}"
  log "Seeding initial DB baseline snapshot -> ${dest}"
  if ! "$DR_VALIDATION_SCRIPT_DIR/collect-db-snapshot-incluster.sh" "$dest"; then
    err "Could not seed initial DB baseline snapshot."
    return 1
  fi
}

prune_auto_snapshots_db() {
  local keep="${DR_VALIDATION_SNAPSHOT_KEEP:-1}"
  [[ -d "$DR_VALIDATION_DB_SNAPSHOT_ROOT" ]] || return 0
  local dirs=()
  while IFS= read -r d; do
    dirs+=("$d")
  done < <(find "$DR_VALIDATION_DB_SNAPSHOT_ROOT" -mindepth 1 -maxdepth 1 -type d ! -name 'latest' | sort)
  local count=${#dirs[@]}
  if [[ "$count" -le "$keep" ]]; then
    return 0
  fi
  local to_remove=$((count - keep))
  local i=0
  for d in "${dirs[@]}"; do
    [[ $i -ge $to_remove ]] && break
    rm -rf "$d"
    i=$((i + 1))
  done
}

wait_for_primary_vms_healthy() {
  local expected="${DR_VALIDATION_EXPECTED_VMS}"
  local max_tries="${DR_VALIDATION_HEALTH_WAIT_TRIES:-40}"
  local sleep_sec="${DR_VALIDATION_HEALTH_WAIT_SLEEP:-30}"

  require_cmd oc python3
  ensure_hub_kubeconfig

  log "Waiting for ${expected} Running edge VM(s) on current primary (up to $((max_tries * sleep_sec / 60)) min)..."
  local tries=0
  while [[ $tries -lt $max_tries ]]; do
    local primary spoke_kc running
    primary="$(determine_primary_cluster)"
    [[ -z "$primary" ]] && primary="ocp-primary"
    if ! spoke_kc="$(resolve_spoke_kubeconfig "$primary" 2>/dev/null)"; then
      sleep "$sleep_sec"
      tries=$((tries + 1))
      continue
    fi
    running=$(KUBECONFIG="$spoke_kc" oc get vm -n "$VM_NAMESPACE" --no-headers 2>/dev/null \
      | awk '$3 ~ /Running/ { c++ } END { print c+0 }')
    log "  primary=${primary} running_vms=${running}/${expected}"
    if [[ "$running" -ge "$expected" ]]; then
      log "Edge VMs are Running on ${primary}."
      return 0
    fi
    sleep "$sleep_sec"
    tries=$((tries + 1))
  done
  err "Timed out waiting for Running VMs on primary."
  return 1
}

verify_writers_recording() {
  require_cmd ssh
  ssh_extra_opts
  local expected="${DR_VALIDATION_EXPECTED_VMS}"

  local primary spoke_kc
  primary="$(determine_primary_cluster)"
  [[ -z "$primary" ]] && primary="ocp-primary"
  spoke_kc="$(resolve_spoke_kubeconfig "$primary")"

  local ok=0 fail=0 log_path="${DR_VALIDATION_LOG_PATH}"
  while IFS=$'\t' read -r route_name host port; do
    [[ -z "$route_name" ]] && continue
    port="${port:-22}"
    if ssh -p "$port" "${SSH_OPTS[@]}" "${SSH_USER}@${host}" bash -s "$log_path" <<'CHECK' 2>/dev/null
set -euo pipefail
log_path="$1"
systemctl is-active --quiet ramendr-dr-writer.service
test -s "$log_path"
tail -n 1 "$log_path" | grep -qE '^[0-9]+,'
CHECK
    then
      log "  OK ${route_name} (${host}:${port})"
      ok=$((ok + 1))
    else
      warn "  FAIL ${route_name} (${host}:${port})"
      fail=$((fail + 1))
    fi
  done < <(list_vm_ssh_hosts "$spoke_kc")

  if [[ "$ok" -lt "$expected" ]] || [[ "$fail" -gt 0 ]]; then
    err "Verified ${ok}/${expected} writers; ${fail} failed."
    return 1
  fi
  log "All ${ok} timestamp writer(s) running and recording."
  return 0
}

dr_validation_uses_hammerdb() {
  [[ "${DR_VALIDATION_MODE}" == "hammerdb" ]]
}

hammerdb_vm_platform() {
  local name="$1"
  if [[ "$name" == windows* ]]; then
    echo windows
  else
    echo linux
  fi
}

hammerdb_vm_ssh_user() {
  local name="$1"
  if [[ "$(hammerdb_vm_platform "$name")" == windows ]]; then
    echo "${WINDOWS_SSH_USER}"
  else
    echo "${SSH_USER}"
  fi
}

hammerdb_vm_is_target() {
  local name="$1"
  local vm
  if [[ -n "${DR_VALIDATION_HAMMERDB_VMS:-}" ]]; then
    IFS=',' read -ra targets <<< "${DR_VALIDATION_HAMMERDB_VMS}"
    for vm in "${targets[@]}"; do
      vm="${vm#"${vm%%[![:space:]]*}"}"
      vm="${vm%"${vm##*[![:space:]]}"}"
      [[ -n "$vm" && "$name" == "$vm" ]] && return 0
    done
    return 1
  fi
  if [[ "${DR_VALIDATION_HAMMERDB_ALL_VMS:-1}" == "1" ]]; then
    return 0
  fi
  [[ "$name" == "${DR_VALIDATION_HAMMERDB_VM}" ]]
}

hammerdb_target_vm_count() {
  if [[ -n "${DR_VALIDATION_HAMMERDB_VMS:-}" ]]; then
    local count=0 vm
    IFS=',' read -ra targets <<< "${DR_VALIDATION_HAMMERDB_VMS}"
    for vm in "${targets[@]}"; do
      vm="${vm#"${vm%%[![:space:]]*}"}"
      vm="${vm%"${vm##*[![:space:]]}"}"
      [[ -n "$vm" ]] && count=$((count + 1))
    done
    echo "$count"
    return 0
  fi
  if [[ "${DR_VALIDATION_HAMMERDB_ALL_VMS:-1}" == "1" ]]; then
    echo "${DR_VALIDATION_EXPECTED_VMS:-4}"
    return 0
  fi
  echo 1
}

load_mssql_credentials() {
  if [[ -n "${DR_VALIDATION_MSSQL_SA_PASSWORD:-}" \
    && -n "${DR_VALIDATION_MSSQL_USER:-}" \
    && -n "${DR_VALIDATION_MSSQL_PASSWORD:-}" ]]; then
    return 0
  fi
  local sa user pw
  sa="$(values_secret_field mssql-hammerdb sa_password 2>/dev/null || true)"
  user="$(values_secret_field mssql-hammerdb user 2>/dev/null || true)"
  pw="$(values_secret_field mssql-hammerdb password 2>/dev/null || true)"
  # Require all three from VALUES_SECRET before assigning (no partial fill).
  [[ -n "$sa" && -n "$user" && -n "$pw" ]] || return 1
  DR_VALIDATION_MSSQL_SA_PASSWORD="${DR_VALIDATION_MSSQL_SA_PASSWORD:-$sa}"
  DR_VALIDATION_MSSQL_USER="${DR_VALIDATION_MSSQL_USER:-$user}"
  DR_VALIDATION_MSSQL_PASSWORD="${DR_VALIDATION_MSSQL_PASSWORD:-$pw}"
  return 0
}

ensure_mssql_credentials() {
  load_mssql_credentials || true
  if [[ -n "${DR_VALIDATION_MSSQL_SA_PASSWORD:-}" \
    && -n "${DR_VALIDATION_MSSQL_USER:-}" \
    && -n "${DR_VALIDATION_MSSQL_PASSWORD:-}" ]]; then
    return 0
  fi
  err "Windows MSSQL install requires DR_VALIDATION_MSSQL_SA_PASSWORD, DR_VALIDATION_MSSQL_USER, and DR_VALIDATION_MSSQL_PASSWORD (or mssql-hammerdb in VALUES_SECRET)."
  return 1
}

# Windows Administrator SSH password: explicit env → Vault → VALUES_SECRET.
# Sets WINDOWS_SSH_PASSWORD.
load_windows_ssh_password() {
  if [[ -n "${WINDOWS_SSH_PASSWORD:-}" ]]; then
    return 0
  fi
  if [[ -n "${DR_VALIDATION_WINDOWS_SSH_PASSWORD:-}" ]]; then
    WINDOWS_SSH_PASSWORD="${DR_VALIDATION_WINDOWS_SSH_PASSWORD}"
    return 0
  fi
  WINDOWS_SSH_PASSWORD="$(windows_admin_password_from_vault)"
  [[ -n "${WINDOWS_SSH_PASSWORD:-}" ]] && return 0
  WINDOWS_SSH_PASSWORD="$(values_secret_field windows-admin password 2>/dev/null || true)"
  [[ -n "${WINDOWS_SSH_PASSWORD:-}" ]]
}

# Load Linux (+ Windows when needed) SSH passwords for HammerDB in-cluster Jobs.
# Password-only: does not use ssh-privatekey from values-secret or ~/.ssh.
load_hammerdb_ssh_passwords() {
  local need_windows="${1:-0}"
  if ! load_linux_ssh_password; then
    err "Linux edge SSH password missing. Set DR_VALIDATION_SSH_PASSWORD or ensure Vault secret/global/cloud-init has userData password (hub kubeconfig required)."
    return 1
  fi
  if [[ "$need_windows" == "1" ]] || [[ "${need_windows}" == "true" ]]; then
    if ! load_windows_ssh_password; then
      err "Windows Administrator SSH password missing. Set DR_VALIDATION_WINDOWS_SSH_PASSWORD / WINDOWS_SSH_PASSWORD or ensure Vault secret/global/windows-admin password (hub kubeconfig required)."
      return 1
    fi
  fi
  return 0
}

get_hammerdb_vm_hosts() {
  local kubeconfig="$1"
  local count=0 route_name host port platform ssh_user
  while IFS=$'\t' read -r route_name host port; do
    [[ -z "$route_name" ]] && continue
    hammerdb_vm_is_target "$route_name" || continue
    platform="$(hammerdb_vm_platform "$route_name")"
    ssh_user="$(hammerdb_vm_ssh_user "$route_name")"
    echo "${route_name}	${host}	${port:-22}	${platform}	${ssh_user}"
    count=$((count + 1))
  done < <(list_vm_ssh_hosts "$kubeconfig")
  if [[ "$count" -eq 0 ]]; then
    err "No SSH endpoints for HammerDB targets in gitops-vms."
    return 1
  fi
}

get_hammerdb_vm_host() {
  local kubeconfig="$1"
  get_hammerdb_vm_hosts "$kubeconfig" | head -1
}
