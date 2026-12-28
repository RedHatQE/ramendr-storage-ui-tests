#!/usr/bin/env bash
# macOS ships bash 3.2 (no mapfile). Re-exec with Homebrew bash when available.
# shellcheck source=lib/gnu-bash-reexec.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/gnu-bash-reexec.sh"
set -euo pipefail

#
# Deploy pinned upstream ramendr-starter-kit with local overrides.
#
# This script is based on the deployment flow currently used in the forked
# starter kit's `redeploy.sh`, but it decouples upstream content by cloning:
#   https://github.com/elsapassaro/ramendr-starter-kit.git
# at a pinned commit on odf-4.22.13-rc and applying overrides from this repository.
#

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK_DIR="${WORK_DIR:-$REPO_ROOT/.work}"
# Variant defaults (including SPOKE_RESILIENT_READY_NAMESPACE) must run before
# resilient-spokes.sh applies its openshift-storage fallback.
# shellcheck source=lib/pattern-variant.sh
source "$REPO_ROOT/scripts/lib/pattern-variant.sh"

# PATTERN_VARIANT selects the install BOM (main.variant): odf | drpartner-s4 | drpartner-minimal.
# Default odf uses the QE fork (preview RHDR in git, mixed Windows/Linux fleet, HammerDB).
resolve_pattern_variant || exit 1

UPSTREAM_DIR="${UPSTREAM_DIR:-$WORK_DIR/upstream/ramendr-starter-kit}"

configure_variant_defaults

# shellcheck source=lib/spoke-metal.sh
source "$REPO_ROOT/scripts/lib/spoke-metal.sh"
# shellcheck source=lib/resilient-spokes.sh
source "$REPO_ROOT/scripts/lib/resilient-spokes.sh"
# shellcheck source=lib/odf-golden-images.sh
source "$REPO_ROOT/scripts/lib/odf-golden-images.sh"
# shellcheck source=lib/private-permissions.sh
source "$REPO_ROOT/scripts/lib/private-permissions.sh"
# shellcheck source=lib/byoc-kubeconfig-secrets.sh
source "$REPO_ROOT/scripts/lib/byoc-kubeconfig-secrets.sh"
# shellcheck source=lib/byoc-import-wait.sh
source "$REPO_ROOT/scripts/lib/byoc-import-wait.sh"

HUB_INSTALL_DIR="${HUB_INSTALL_DIR:-$HOME/git/hub-cluster-install}"
PRIMARY_INSTALL_DIR="${PRIMARY_INSTALL_DIR:-$HOME/git/ocp-primary-install}"
SECONDARY_INSTALL_DIR="${SECONDARY_INSTALL_DIR:-$HOME/git/ocp-secondary-install}"

VALUES_SECRET="${VALUES_SECRET:-$HOME/values-secret.yaml}"

HOSTED_ZONE_ID="${HOSTED_ZONE_ID:-}"
BASE_DOMAIN="${BASE_DOMAIN:-}"
# Set CLEANUP_DNS=1 to opt into bulk Route53 record deletion in the public hosted zone.
# Default preserves the hosted zone and its records across redeploys.
CLEANUP_DNS="${CLEANUP_DNS:-0}"

HUB_REGION="${HUB_REGION:-eu-north-1}"
PRIMARY_REGION="${PRIMARY_REGION:-eu-central-1}"
SECONDARY_REGION="${SECONDARY_REGION:-eu-west-1}"

# Target OCP version for all clusters � hub + spokes should use the same minor version
# to avoid ODF Multicluster Orchestrator incompatibilities.
HUB_OCP_VERSION="${HUB_OCP_VERSION:-4.22.19}"

# Windows edge VMs are part of the protected gitops-vms fleet; fail redeploy if stabilize/OpenSSH fails.
: "${REQUIRE_WINDOWS_VMS:=1}"

# CI=1 (or --ci): plain logs, fail-fast on missing Windows secrets, write .work/ci-status.json.
CI="${CI:-0}"

if [[ "$CI" == "1" ]]; then
  RED=''
  GREEN=''
  YELLOW=''
  NC=''
else
  RED='\033[0;31m'
  GREEN='\033[0;32m'
  YELLOW='\033[1;33m'
  NC='\033[0m'
fi

log() { echo -e "${GREEN}[$(date +%H:%M:%S)]${NC} $*"; }

write_ci_status() {
  local phase="${1:-unknown}"
  mkdir -p "$WORK_DIR"
  python3 - "$WORK_DIR/ci-status.json" "$phase" <<'PY'
import json, sys, time
path, phase = sys.argv[1], sys.argv[2]
try:
    data = json.load(open(path))
except Exception:
    data = {}
data["phase"] = phase
data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
json.dump(data, open(path, "w"), indent=2)
print("", end="")
PY
}

# Strip https://user:token@host/... userinfo so logs never print repo credentials.
sanitize_upstream_repo_url() {
  local url="${1:-}"
  case "$url" in
    https://*@*|http://*@*)
      sed -E 's#^(https?://)[^/@]+@#\1#' <<<"$url"
      ;;
    *)
      printf '%s\n' "$url"
      ;;
  esac
}
warn() { echo -e "${YELLOW}[$(date +%H:%M:%S)] WARNING:${NC} $*"; }
err() { echo -e "${RED}[$(date +%H:%M:%S)] ERROR:${NC} $*"; }

running_in_container() {
  [[ -n "${KUBERNETES_SERVICE_HOST:-}" ]] \
    || [[ -f /.dockerenv ]] \
    || [[ -f /run/.containerenv ]]
}

# kubernetes.core k8s_* modules do not honor KUBECONFIG the way `oc` does.
# In a Tekton pod they prefer the in-cluster ServiceAccount unless
# K8S_AUTH_KUBECONFIG (or the module kubeconfig= arg) is set. Upstream
# validate_byoc.yml passes kubeconfig for spokes but not for "Hub cluster version".
export_hub_kube_auth() {
  local kc="${1:-$HUB_INSTALL_DIR/auth/kubeconfig}"
  export KUBECONFIG="$kc"
  export K8S_AUTH_KUBECONFIG="$kc"
  if running_in_container && [[ -f "$kc" ]]; then
    local kube_home="${HOME:-/tmp}"
    local kube_dir="${kube_home}/.kube"

    # Credentials remain owner-only unless the deployment explicitly supplies a
    # shared GID used by every authorized TaskRun. Never grant access to others.
    set_private_permissions "$(dirname "$kc")" directory || return 1
    set_private_permissions "$kc" || return 1
    mkdir -p "$kube_dir"
    if [[ "$kube_home" != "/" && "$kube_home" != "/tmp" ]]; then
      set_private_permissions "$kube_home" directory || return 1
    fi
    set_private_permissions "$kube_dir" directory || return 1
    install -m 600 "$kc" "$kube_dir/config"
    set_private_permissions "$kube_dir/config" || return 1
  fi
}

# BYOC (regional DR) requires hub/primary/secondary pod and service networks to
# be mutually non-overlapping; validate_byoc.yml only checks this AFTER all three
# clusters are installed, which wastes ~25 min and forces reinstalls because
# clusterNetwork/serviceNetwork are immutable. Fail fast on the .bak configs.
validate_install_config_networks() {
  local out rc=0
  out=$(python3 - "$HUB_INSTALL_DIR" "$PRIMARY_INSTALL_DIR" "$SECONDARY_INSTALL_DIR" <<'PY'
import ipaddress
import os
import sys

import yaml

labels = ["hub", "primary", "secondary"]
nets = {}
for label, install_dir in zip(labels, sys.argv[1:4]):
    path = os.path.join(install_dir, "install-config.yaml.bak")
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}
    except Exception as exc:  # noqa: BLE001 - report any parse/IO failure verbatim
        print(f"cannot parse {path}: {exc}")
        sys.exit(2)
    networking = cfg.get("networking") or {}
    cluster = [
        ipaddress.ip_network(str(entry["cidr"]), strict=False)
        for entry in (networking.get("clusterNetwork") or [])
        if isinstance(entry, dict) and entry.get("cidr")
    ]
    service = []
    for entry in networking.get("serviceNetwork") or []:
        cidr = entry.get("cidr") if isinstance(entry, dict) else entry
        if cidr:
            service.append(ipaddress.ip_network(str(cidr), strict=False))
    nets[label] = {"clusterNetwork": cluster, "serviceNetwork": service}

problems = []
for i, left in enumerate(labels):
    for right in labels[i + 1:]:
        for kind in ("clusterNetwork", "serviceNetwork"):
            for a in nets[left][kind]:
                for b in nets[right][kind]:
                    if a.overlaps(b):
                        problems.append(f"{left} {kind} {a} overlaps {right} {kind} {b}")

if problems:
    print("\n".join(problems))
    sys.exit(1)
PY
) || rc=$?
  if [[ $rc -eq 1 ]]; then
    err "install-config backups have overlapping BYOC networks (upstream validate_byoc would fail after install):"
    while IFS= read -r line; do
      [[ -n "$line" ]] && err "  $line"
    done <<<"$out"
    err "Fix clusterNetwork/serviceNetwork in the affected install-config.yaml.bak files and reinstall those clusters (pod/service CIDRs are immutable)."
    return 1
  elif [[ $rc -ne 0 ]]; then
    err "Cannot validate install-config backups: $out"
    return 1
  fi
  log "install-config networks are BYOC-safe (hub/primary/secondary pod and service CIDRs do not overlap)."
}

# Profiles:
#   full              — local / full redeploy (default)
#   destroy|install   — AWS + openshift-install tooling
#   pattern-prepare   — QE image prep before install-byoc
#   install-byoc      — utility-container / nested pattern.sh (no AWS install tools)
#   pattern-finalize  — post-install-byoc + Windows / DR bootstrap
check_prerequisites() {
  local profile="${1:-full}"
  log "Checking prerequisites (profile=${profile})..."
  local missing=0
  local -a cmds=()
  local need_aws=0 need_install_bak=0 need_values=0 need_virtctl=0 need_zone=0 need_pyyaml=0

  case "$profile" in
    destroy|install|full)
      cmds=(oc openshift-install aws git python3 curl jq)
      if ! running_in_container; then
        cmds+=(podman)
      fi
      need_aws=1
      need_install_bak=1
      need_values=1
      need_zone=1
      need_pyyaml=1
      need_virtctl=1
      ;;
    pattern-prepare)
      cmds=(oc git python3 curl jq)
      if ! running_in_container; then
        cmds+=(podman)
      fi
      need_values=1
      need_pyyaml=1
      need_virtctl=0
      ;;
    install-byoc)
      cmds=(oc git python3 curl jq)
      need_values=0
      need_pyyaml=0
      ;;
    pattern-finalize|dr-bootstrap)
      cmds=(oc git python3 curl jq)
      need_virtctl=1
      ;;
    *)
      err "Unknown prerequisite profile: $profile"
      exit 1
      ;;
  esac

  local cmd
  for cmd in "${cmds[@]}"; do
    if ! command -v "$cmd" &>/dev/null; then
      err "Missing: $cmd"
      missing=1
    fi
  done

  if [[ "$need_pyyaml" -eq 1 ]] && ! python3 -c "import yaml" 2>/dev/null; then
    log "PyYAML not found; installing with pip (user)..."
    if ! python3 -m pip install --user PyYAML >/dev/null 2>&1; then
      err "PyYAML is required for BYOC kubeconfig merge. Install: python3 -m pip install pyyaml"
      missing=1
    elif ! python3 -c "import yaml" 2>/dev/null; then
      err "PyYAML install did not succeed. Install: python3 -m pip install pyyaml"
      missing=1
    fi
  fi

  if [[ "$need_virtctl" -eq 1 && "${REQUIRE_WINDOWS_VMS:-1}" == "1" ]]; then
    if ! command -v virtctl &>/dev/null; then
      err "Missing: virtctl (required for Windows VM SSH verification). On macOS: brew install virtctl"
      missing=1
    fi
    # Password login check (ensure-windows-openssh.sh) needs sshpass when windows-admin is present.
    if ! command -v sshpass &>/dev/null; then
      err "Missing: sshpass (required for Windows password SSH verification). Install sshpass (CI image includes it via EPEL)."
      missing=1
    fi
  fi

  if [[ "$need_zone" -eq 1 ]]; then
    if [[ -z "$HOSTED_ZONE_ID" ]]; then
      err "HOSTED_ZONE_ID is not set. Export it or set a default in this script."
      missing=1
    fi
    if [[ -z "$BASE_DOMAIN" ]]; then
      err "BASE_DOMAIN is not set. Export it or set a default in this script."
      missing=1
    fi
  fi

  if [[ "$need_values" -eq 1 ]]; then
    if [[ ! -f "$VALUES_SECRET" ]]; then
      err "Missing secrets file: $VALUES_SECRET"
      missing=1
    elif [[ "${REQUIRE_WINDOWS_VMS:-1}" == "1" ]]; then
      local missing_windows_secrets
      missing_windows_secrets=$(python3 - "$VALUES_SECRET" <<'PY'
import re, sys

text = open(sys.argv[1]).read()

def has_secret(text: str, secret: str) -> bool:
    try:
        import yaml
        data = yaml.safe_load(text) or {}
        if isinstance(data, dict):
            if secret in data:
                return True
            secrets = data.get("secrets")
            if isinstance(secrets, list):
                for item in secrets:
                    if isinstance(item, dict) and item.get("name") == secret:
                        return True
    except Exception:
        pass
    if re.search(rf"^{re.escape(secret)}:", text, re.MULTILINE):
        return True
    if re.search(
        rf"^\s*- name:\s*{re.escape(secret)}\s*$",
        text,
        re.MULTILINE,
    ):
        return True
    if re.search(
        rf"^\s+name:\s*{re.escape(secret)}\s*$",
        text,
        re.MULTILINE,
    ):
        return True
    return False

for name in ("privatevm-credentials", "windows-admin"):
    if not has_secret(text, name):
        print(name)
PY
)
      if [[ -n "${missing_windows_secrets:-}" ]]; then
        warn "VALUES_SECRET missing Windows VM secrets: $(tr '\n' ' ' <<<"$missing_windows_secrets")"
        warn "Add privatevm-credentials and windows-admin before redeploy (see dr-validation/examples/values-secret-v2-windows.fragment.yaml)."
        if [[ "$CI" == "1" ]]; then
          err "CI=1: refusing to continue without Windows VM secrets."
          missing=1
        fi
      fi
    fi
    if [[ "${PATTERN_VARIANT:-}" == "drpartner-s4" && -f "$VALUES_SECRET" ]]; then
      local missing_s4_secrets
      missing_s4_secrets=$(python3 - "$VALUES_SECRET" <<'PY'
import re, sys

text = open(sys.argv[1]).read()

def has_secret(text: str, secret: str) -> bool:
    try:
        import yaml
        data = yaml.safe_load(text) or {}
        if isinstance(data, dict):
            if secret in data:
                return True
            secrets = data.get("secrets")
            if isinstance(secrets, list):
                for item in secrets:
                    if isinstance(item, dict) and item.get("name") == secret:
                        return True
    except Exception:
        pass
    if re.search(rf"^{re.escape(secret)}:", text, re.MULTILINE):
        return True
    if re.search(rf"^\s*- name:\s*{re.escape(secret)}\s*$", text, re.MULTILINE):
        return True
    if re.search(rf"^\s+name:\s*{re.escape(secret)}\s*$", text, re.MULTILINE):
        return True
    return False

for name in ("s4-ui-credentials", "s4-api-credentials"):
    if not has_secret(text, name):
        print(name)
PY
)
      if [[ -n "${missing_s4_secrets:-}" ]]; then
        warn "VALUES_SECRET missing S4 secrets: $(tr '\n' ' ' <<<"$missing_s4_secrets")"
        warn "Add s4-ui-credentials and s4-api-credentials (see dr-validation/examples/values-secret-v2-s4.fragment.yaml)."
      fi
    fi
  fi

  if [[ "$need_install_bak" -eq 1 ]]; then
    local dir_var dir
    for dir_var in HUB_INSTALL_DIR PRIMARY_INSTALL_DIR SECONDARY_INSTALL_DIR; do
      dir="${!dir_var}"
      if [[ ! -f "$dir/install-config.yaml.bak" ]]; then
        err "Missing install-config backup: $dir/install-config.yaml.bak"
        missing=1
      fi
    done
    if [[ "$profile" != "destroy" && $missing -eq 0 ]] && ! validate_install_config_networks; then
      missing=1
    fi
  fi

  if [[ "$profile" == "install-byoc" ]]; then
    if [[ ! -d "$UPSTREAM_DIR" || ! -f "$UPSTREAM_DIR/pattern.sh" ]]; then
      err "Upstream pattern checkout missing at $UPSTREAM_DIR — run --pattern-prepare first."
      missing=1
    fi
    if [[ ! -f "$HUB_INSTALL_DIR/auth/kubeconfig" ]]; then
      err "Hub kubeconfig missing: $HUB_INSTALL_DIR/auth/kubeconfig"
      missing=1
    fi
  fi

  [[ $missing -eq 1 ]] && { err "Prerequisites not met. Aborting."; exit 1; }

  if [[ "$need_aws" -eq 1 ]]; then
    local account_id
    account_id=$(current_aws_account_id) || { err "Cannot determine AWS account (check credentials)."; exit 1; }
    log "Using AWS account: $account_id"

    if ! verify_hosted_zone_in_account; then
      err "HOSTED_ZONE_ID ($HOSTED_ZONE_ID) is not accessible in the current AWS account."
      exit 1
    fi
    log "Route53 hosted zone $HOSTED_ZONE_ID verified in current account (zone will be preserved)."
  fi
  log "All prerequisites met."
}

current_aws_account_id() {
  local err
  err="$(mktemp)"
  # Do not hide STS errors: "Unable to locate credentials", InvalidClientTokenId,
  # SignatureDoesNotMatch, and endpoint/DNS failures all used to look identical.
  if ! aws sts get-caller-identity --query Account --output text 2>"$err"; then
    err "aws sts get-caller-identity failed (region=${AWS_DEFAULT_REGION:-${AWS_REGION:-unset}} access_key=${AWS_ACCESS_KEY_ID:+set} credentials_file=${AWS_SHARED_CREDENTIALS_FILE:-unset})"
    # AWS CLI does not print the secret key; strip any access-key-shaped tokens.
    sed -E 's/AKIA[A-Z0-9]{16}/AKIA****************/g' "$err" >&2 || true
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
}

verify_hosted_zone_in_account() {
  [[ -n "$HOSTED_ZONE_ID" ]] || return 1
  aws route53 get-hosted-zone --id "$HOSTED_ZONE_ID" \
    --query 'HostedZone.Id' --output text &>/dev/null
}

read_cluster_metadata() {
  local dir="$1"
  local meta="$dir/metadata.json"
  [[ -f "$meta" ]] || return 1
  python3 -c "
import json, sys
d = json.load(open('$meta'))
print(d.get('infraID', ''))
print(d.get('aws', {}).get('region', ''))
" 2>/dev/null
}

cluster_infra_exists() {
  local infra_id="$1"
  local region="$2"
  [[ -n "$infra_id" && -n "$region" ]] || return 1

  local vpc_count
  vpc_count=$(aws ec2 describe-vpcs \
    --region "$region" \
    --filters "Name=tag:kubernetes.io/cluster/${infra_id},Values=owned" \
    --query 'length(Vpcs)' \
    --output text 2>/dev/null || echo "")
  [[ "$vpc_count" =~ ^[1-9][0-9]*$ ]]
}

cluster_install_dirs() {
  echo "hub:$HUB_INSTALL_DIR"
  echo "ocp-primary:$PRIMARY_INSTALL_DIR"
  echo "ocp-secondary:$SECONDARY_INSTALL_DIR"
}

clusters_with_infra_in_account() {
  local entry name dir meta infra_id region
  while IFS= read -r entry; do
    name="${entry%%:*}"
    dir="${entry#*:}"
    meta=$(read_cluster_metadata "$dir") || continue
    infra_id=$(echo "$meta" | sed -n '1p')
    region=$(echo "$meta" | sed -n '2p')
    if cluster_infra_exists "$infra_id" "$region"; then
      echo "$name:$dir:$infra_id:$region"
    fi
  done < <(cluster_install_dirs)
}

ensure_podman_ready() {
  # pattern.sh runs the utility container via podman. On macOS the binary can exist
  # while the podman machine VM is stopped (common after long cluster installs).
  if podman info &>/dev/null; then
    return 0
  fi

  warn "Podman is installed but not reachable (daemon/VM may be stopped)."

  if [[ "$(uname -s)" == "Darwin" ]] && command -v podman &>/dev/null; then
    local machine
    machine=$(podman machine list --format '{{.Name}}' 2>/dev/null | head -1 || true)
    machine="${machine%\*}"
    if [[ -n "$machine" ]]; then
      log "Starting podman machine ${machine}..."
      podman machine start "$machine" &>/dev/null || true
      local socket
      socket=$(podman machine inspect "$machine" --format '{{.ConnectionInfo.PodmanSocket.Path}}' 2>/dev/null || true)
      if [[ -n "$socket" && -S "$socket" ]]; then
        export DOCKER_HOST="unix://${socket}"
      fi
      local tries=0
      while [[ $tries -lt 30 ]]; do
        if podman info &>/dev/null; then
          log "Podman is ready."
          return 0
        fi
        sleep 2
        tries=$((tries + 1))
      done
    fi
    err "Start Podman manually, then re-run: podman machine start"
    err "Or install the helper: sudo podman-mac-helper install && podman machine start"
    return 1
  fi

  err "Podman is not running. Start the Podman service/socket, then re-run deploy."
  return 1
}

hub_pattern_app_health() {
  local app ns
  app="$(hub_pattern_app_name)"
  ns="$(hub_argocd_namespace)"
  oc get application.argoproj.io "$app" \
    -n vp-gitops \
    -o jsonpath='{.status.health.status}' 2>/dev/null \
    || oc get application.argoproj.io "$app" \
      -n "$ns" \
      -o jsonpath='{.status.health.status}' 2>/dev/null || true
}

# Helm --set main.clusterGroupName=null does not drop the field on an existing
# Pattern CR, so a QE hub clustergroup Application keeps fighting the variant.
clear_legacy_cluster_group_name() {
  if ! oc get pattern ramendr-starter-kit -n patterns-operator \
    -o jsonpath='{.spec.clusterGroupName}' 2>/dev/null | grep -q .; then
    return 0
  fi
  log "Clearing leftover Pattern spec.clusterGroupName so only variant ${PATTERN_VARIANT} is reconciled..."
  oc patch pattern ramendr-starter-kit -n patterns-operator --type=json \
    -p '[{"op":"remove","path":"/spec/clusterGroupName"}]' \
    || warn "Could not remove spec.clusterGroupName from Pattern ramendr-starter-kit."
}

# Remove Argo finalizers then delete so managed cluster resources are not pruned.
_orphan_delete_application() {
  local ns="$1" name="$2"
  oc patch "applications.argoproj.io/${name}" -n "$ns" --type merge \
    -p '{"metadata":{"finalizers":null}}' &>/dev/null || true
  oc delete "applications.argoproj.io/${name}" -n "$ns" --wait=false &>/dev/null || true
}

# A previous clustergroup Application (QE hub, or another v1.3 variant) left in
# vp-gitops keeps both parents Degraded (shared ClusterRoles) and blocks later
# sync waves (opp-policy, regional-dr).
retire_previous_clustergroup_apps() {
  local keep child app
  keep="$(hub_pattern_app_name)"
  for app in $(oc get applications.argoproj.io -n vp-gitops \
    -o jsonpath='{.items[*].metadata.name}' 2>/dev/null); do
    case "$app" in
      ramendr-starter-kit-*)
        [[ "$app" == "$keep" ]] && continue
        log "Retiring leftover clustergroup ${app} (orphan delete, no prune)..."
        for child in $(oc get applications.argoproj.io -n "$app" \
          -o jsonpath='{.items[*].metadata.name}' 2>/dev/null); do
          _orphan_delete_application "$app" "$child"
        done
        _orphan_delete_application vp-gitops "$app"
        ;;
    esac
  done
}

# QE fork + v1.3 odf / S4 BOM names. Never delete unlisted DR objects.
_STARTER_KIT_DRPOLICY_NAMES="${RAMENDR_VM_DRPOLICY:-5m-vm} ${RAMENDR_NOVM_DRPOLICY:-5m-novm}"
_STARTER_KIT_DRPC_NAMES="gitops-vm-protection"

_name_in_list() {
  local needle="$1" item
  shift
  for item in "$@"; do
    [[ "$item" == "$needle" ]] && return 0
  done
  return 1
}

_argo_instance_of() {
  local kind="$1" name="$2" ns="${3:-}"
  if [[ -n "$ns" ]]; then
    oc get "$kind" "$name" -n "$ns" \
      -o jsonpath='{.metadata.labels.argocd\.argoproj\.io/instance}' 2>/dev/null || true
  else
    oc get "$kind" "$name" \
      -o jsonpath='{.metadata.labels.argocd\.argoproj\.io/instance}' 2>/dev/null || true
  fi
}

_is_starter_kit_argo_instance() {
  case "${1:-}" in
    ramendr-starter-kit-*|regional-dr) return 0 ;;
    *) return 1 ;;
  esac
}

# Cluster-scoped CRs: delete only allowlisted names or starter-kit Argo instance.
_delete_starter_kit_cluster_crs() {
  local kind="$1"
  shift
  local name instance
  for name in $(oc get "$kind" -o jsonpath='{.items[*].metadata.name}' 2>/dev/null); do
    if _name_in_list "$name" "$@"; then
      log " Deleting leftover ${kind}/${name}..."
      oc delete "$kind" "$name" --wait=false &>/dev/null || true
      continue
    fi
    instance="$(_argo_instance_of "$kind" "$name")"
    if _is_starter_kit_argo_instance "$instance"; then
      log " Deleting leftover ${kind}/${name} (Argo instance=${instance})..."
      oc delete "$kind" "$name" --wait=false &>/dev/null || true
    fi
  done
}

_delete_starter_kit_drpcs() {
  local ns name instance
  while read -r ns name; do
    [[ -z "${name:-}" ]] && continue
    # shellcheck disable=SC2086
    if _name_in_list "$name" ${_STARTER_KIT_DRPC_NAMES}; then
      log " Deleting leftover DRPlacementControl ${ns}/${name}..."
      oc delete drplacementcontrol "$name" -n "$ns" --wait=false &>/dev/null || true
      continue
    fi
    instance="$(_argo_instance_of drplacementcontrol "$name" "$ns")"
    if _is_starter_kit_argo_instance "$instance"; then
      log " Deleting leftover DRPlacementControl ${ns}/${name} (Argo instance=${instance})..."
      oc delete drplacementcontrol "$name" -n "$ns" --wait=false &>/dev/null || true
    fi
  done < <(oc get drplacementcontrol -A \
    -o jsonpath='{range .items[*]}{.metadata.namespace}{" "}{.metadata.name}{"\n"}{end}' \
    2>/dev/null)
}

# Leftover CRs from a previous BOM that GitOps may not prune (immutable DRCluster
# s3ProfileName, partner S4 namespace). Required for variant smoke assertions.
# Only starter-kit allowlisted / Argo-owned objects; never oc delete --all.
cleanup_variant_leftovers() {
  case "${PATTERN_VARIANT:-}" in
    drpartner-minimal)
      log "Removing leftover starter-kit DR / S4 objects (drpartner-minimal has none)..."
      _delete_starter_kit_drpcs
      # shellcheck disable=SC2086
      _delete_starter_kit_cluster_crs drpolicy ${_STARTER_KIT_DRPOLICY_NAMES}
      # shellcheck disable=SC2086
      _delete_starter_kit_cluster_crs drcluster ${SPOKE_CLUSTERS:-ocp-primary ocp-secondary}
      oc delete namespace vp-s4-storage --wait=false &>/dev/null || true
      ;;
    *)
      return 0
      ;;
  esac
}

prepare_upstream() {
  log "Pattern variant: ${PATTERN_VARIANT} (main.variant)"
  log "Preparing upstream checkout at $UPSTREAM_REF..."
  mkdir -p "$WORK_DIR/upstream"

  if [[ ! -d "$UPSTREAM_DIR/.git" ]]; then
    rm -rf "$UPSTREAM_DIR"
    git clone "$UPSTREAM_REPO" "$UPSTREAM_DIR"
  fi

  (
    cd "$UPSTREAM_DIR"
    git remote set-url origin "$UPSTREAM_REPO"
    git fetch --tags --force origin
    # Ensure the tracked fork branch (and pinned SHA) are present locally.
    git fetch --force origin \
      "refs/heads/${UPSTREAM_BRANCH}:refs/remotes/origin/${UPSTREAM_BRANCH}" || true
    git fetch --force origin "$UPSTREAM_REF" || true
    # Use `checkout -B` so HEAD lands on a named local branch even when UPSTREAM_REF
    # is a bare commit SHA. Without a branch name the upstream pattern's Makefile
    # cannot derive target_branch and aborts with "Could not determine target branch".
    git checkout -B "$UPSTREAM_BRANCH" "$UPSTREAM_REF"
    # pattern-install derives target_origin from the branch upstream; checkout -B from
    # a bare SHA leaves no tracking branch unless we set it explicitly.
    if git show-ref --verify --quiet "refs/remotes/origin/${UPSTREAM_BRANCH}"; then
      git branch --set-upstream-to="origin/${UPSTREAM_BRANCH}" "$UPSTREAM_BRANCH"
    fi
  )

  apply_pattern_variant "$UPSTREAM_DIR" || exit 1

  # Patch upstream pattern.sh for automation (non-TTY) and Apple Silicon (amd64 container).
  if [[ -f "$UPSTREAM_DIR/pattern.sh" ]]; then
    log "Patching upstream pattern.sh for automation and platform compatibility..."
    (
      cd "$UPSTREAM_DIR"
      python3 - <<'PY'
from pathlib import Path

path = Path("pattern.sh")
text = path.read_text()

# 0) macOS /usr/bin/bash is 3.2 (set -u + empty arrays fail). Prefer GNU bash.
if text.startswith("#!/bin/bash"):
    text = "#!/usr/bin/env bash" + text[len("#!/bin/bash") :]

# 1) Non-TTY: replace stock podman invocation if not already patched.
if "PODMAN_STDIO_ARGS" not in text:
    needle = "podman run -it --rm --pull=newer \\"
    replacement = """# Podman requires a TTY for `-t`; CI and some automation shells have no TTY. Use `-i` only then.
PODMAN_STDIO_ARGS=(-it)
if [[ ! -t 0 ]] || [[ ! -t 1 ]]; then
 PODMAN_STDIO_ARGS=(-i)
fi

podman run "${PODMAN_STDIO_ARGS[@]}" --rm --pull=newer \\"""
    if needle in text:
        text = text.replace(needle, replacement)

# 2) Apple Silicon: utility-container is amd64; native arm64 pull causes "Illegal instruction".
if "PODMAN_PLATFORM_ARGS" not in text:
    platform_block = """# utility-container is amd64-only; run under emulation on Darwin arm64.
PODMAN_PLATFORM_ARGS=()
if [[ "$(uname -s)" == "Darwin" && "$(uname -m)" == "arm64" ]]; then
 PODMAN_PLATFORM_ARGS=(--platform linux/amd64)
fi

"""
    run_needle = 'podman run "${PODMAN_STDIO_ARGS[@]}" --rm --pull=newer \\'
    run_replacement = (
        platform_block
        + 'podman run "${PODMAN_STDIO_ARGS[@]}" "${PODMAN_PLATFORM_ARGS[@]}" --rm --pull=newer \\'
    )
    if run_needle in text:
        text = text.replace(run_needle, run_replacement)
    else:
        run_needle = "podman run --rm --pull=newer \\"
        if run_needle in text:
            text = text.replace(
                run_needle,
                platform_block + 'podman run "${PODMAN_PLATFORM_ARGS[@]}" --rm --pull=newer \\',
            )

# 3) bash 3.2 `set -u` treats empty "${arr[@]}" as unbound. Guard expansions.
for name in (
    "PKI_HOST_MOUNT_ARGS",
    "PODMAN_PLATFORM_ARGS",
    "PODMAN_ARGS",
    "EXTRA_ARGS_ARRAY",
    "PODMAN_STDIO_ARGS",
):
    text = text.replace(
        f'"${{{name}[@]}}"',
        '${' + name + '[@]+"${' + name + '[@]}"}',
    )

path.write_text(text)
PY
    )
  fi
}

cleanup_dns() {
  if [[ "$CLEANUP_DNS" != "1" ]]; then
    log "Skipping Route53 record cleanup (hosted zone preserved; set CLEANUP_DNS=1 to enable)."
    return 0
  fi
  log "Cleaning stale DNS records from Route53 (CLEANUP_DNS=1)..."
  local stale
  stale=$(aws route53 list-resource-record-sets --hosted-zone-id "$HOSTED_ZONE_ID" \
    --no-paginate --max-items 1000 --output json 2>/dev/null \
    | python3 -c "
import json, sys
data = json.load(sys.stdin)
base = '${BASE_DOMAIN}.'
changes = []
for r in data.get('ResourceRecordSets', []):
  name = r['Name']
  rtype = r['Type']
  if rtype in ('SOA', 'NS'):
    continue
  if rtype in ('A', 'AAAA', 'CNAME') and name != base:
    changes.append({'Action': 'DELETE', 'ResourceRecordSet': r})
  elif rtype == 'TXT' and name != base and base in name:
    changes.append({'Action': 'DELETE', 'ResourceRecordSet': r})
if changes:
  print(json.dumps({'Comment': 'Cleanup stale records', 'Changes': changes}))
else:
  print('')
" 2>/dev/null)

  if [[ -n "$stale" ]]; then
    echo "$stale" > /tmp/dns-cleanup-batch.json
    local count
    count=$(python3 -c "import json; d=json.load(open('/tmp/dns-cleanup-batch.json')); print(len(d['Changes']))")
    aws route53 change-resource-record-sets \
      --hosted-zone-id "$HOSTED_ZONE_ID" \
      --change-batch file:///tmp/dns-cleanup-batch.json &>/dev/null
    log "Stale DNS records cleaned ($count records deleted)."
  else
    log "No stale DNS records found."
  fi
}

release_cluster_orphaned_eips() {
  log "Releasing unassociated Elastic IPs owned by installed clusters..."
  local entry name dir infra_id region rest released=0
  while IFS= read -r entry; do
    name="${entry%%:*}"
    rest="${entry#*:}"
    region="${rest##*:}"
    rest="${rest%:"$region"}"
    infra_id="${rest##*:}"
    dir="${rest%:"$infra_id"}"

    local eips
    eips=$(aws ec2 describe-addresses --region "$region" \
      --filters \
        "Name=tag:kubernetes.io/cluster/${infra_id},Values=owned" \
        "Name=domain,Values=vpc" \
      --query 'Addresses[?AssociationId==null].AllocationId' \
      --output text 2>/dev/null | tr '\t' ' ')
    for eip in $eips; do
      [[ -z "$eip" || "$eip" == "None" ]] && continue
      aws ec2 release-address --region "$region" --allocation-id "$eip" 2>/dev/null \
        && log " Released cluster EIP $eip for $name ($infra_id) in $region" \
        && released=$((released + 1))
    done
  done < <(clusters_with_infra_in_account)
  if [[ "$released" -eq 0 ]]; then
    log "No unassociated cluster-owned EIPs found."
  fi
}

destroy_cluster() {
  local name="$1"
  local dir="$2"

  if [[ ! -f "$dir/metadata.json" ]]; then
    warn "No metadata found for $name -- skipping (not installed in this workspace)."
    return
  fi

  local infra_id region
  infra_id=$(python3 -c "import json; print(json.load(open('$dir/metadata.json'))['infraID'])" 2>/dev/null || echo "")
  region=$(python3 -c "import json; print(json.load(open('$dir/metadata.json'))['aws']['region'])" 2>/dev/null || echo "")

  if [[ -z "$infra_id" || -z "$region" ]]; then
    warn "Incomplete metadata for $name -- skipping destroy."
    return
  fi

  if ! cluster_infra_exists "$infra_id" "$region"; then
    log "$name has no VPC in the current AWS account ($infra_id in $region) -- skipping destroy."
    return
  fi

  log "Destroying $name cluster in current AWS account ($infra_id in $region)..."
  log "Public Route53 hosted zone $HOSTED_ZONE_ID will be preserved (cluster DNS records may still be removed by openshift-install)."
  openshift-install destroy cluster --dir "$dir" --log-level=info 2>&1 \
    || warn "$name destroy had errors (may already be destroyed)"
}

destroy_existing_clusters() {
  local account_id found=0 entry name dir infra_id region rest hub_dir=""
  local -a spoke_pids=()
  account_id=$(current_aws_account_id || echo "unknown")
  log "Destroying only clusters with live infrastructure in AWS account $account_id..."

  while IFS= read -r entry; do
    found=1
    name="${entry%%:*}"
    rest="${entry#*:}"
    region="${rest##*:}"
    rest="${rest%:"$region"}"
    infra_id="${rest##*:}"
    dir="${rest%:"$infra_id"}"
    if [[ "$name" == "hub" ]]; then
      hub_dir="$dir"
    else
      destroy_cluster "$name" "$dir" &
      spoke_pids+=($!)
    fi
  done < <(clusters_with_infra_in_account)

  if [[ "$found" -eq 0 ]]; then
    log "No cluster infrastructure found in the current AWS account -- nothing to destroy."
    return
  fi

  if [[ ${#spoke_pids[@]} -gt 0 ]]; then
    wait "${spoke_pids[@]}"
  fi
  if [[ -n "$hub_dir" ]]; then
    destroy_cluster "hub" "$hub_dir"
  fi
  log "Cluster destroy pass complete."
}

_openshift_install_tarball() {
  local want="$1"
  local os_name arch_suffix=""
  case "$(uname -s)" in
    Darwin) os_name=mac ;;
    Linux) os_name=linux ;;
    *)
      err "Unsupported OS for openshift-install: $(uname -s)"
      return 1
      ;;
  esac
  case "$(uname -m)" in
    arm64 | aarch64) arch_suffix="-arm64" ;;
    x86_64 | amd64) ;;
    *)
      err "Unsupported CPU arch for openshift-install: $(uname -m)"
      return 1
      ;;
  esac
  echo "openshift-install-${os_name}${arch_suffix}-${want}.tar.gz"
}

ensure_openshift_install_version() {
  local want="$HUB_OCP_VERSION"
  local got
  got=$(openshift-install version 2>/dev/null | awk 'NR==1{print $2}')
  if [[ "$got" == "$want" ]] && openshift-install version &>/dev/null; then
    log "openshift-install is already at $want."
    return 0
  fi
  log "openshift-install is at '$got', need $want � downloading..."
  local tarball
  tarball=$(_openshift_install_tarball "$want") || return 1
  local url="https://mirror.openshift.com/pub/openshift-v4/clients/ocp/${want}/${tarball}"
  local tmp
  tmp=$(mktemp -d)
  curl -fsSL "$url" -o "$tmp/openshift-install.tar.gz"
  tar -xzf "$tmp/openshift-install.tar.gz" -C "$tmp" openshift-install
  chmod +x "$tmp/openshift-install"
  local install_dir
  install_dir=$(dirname "$(command -v openshift-install 2>/dev/null || echo "$HOME/.local/bin/openshift-install")")
  mkdir -p "$install_dir"
  mv "$tmp/openshift-install" "$install_dir/openshift-install"
  rm -rf "$tmp"
  log "openshift-install $want installed to $install_dir (${tarball})."
}

install_one_cluster() {
  local name="$1"
  local dir="$2"
  log "Installing $name cluster..."
  cd "$dir"
  rm -rf .clusterapi_output .openshift_install.log .openshift_install_state.json \
    auth metadata.json terraform* 2>/dev/null || true
  cp install-config.yaml.bak install-config.yaml
  if ! openshift-install create cluster --dir . --log-level=info 2>&1; then
    err "$name cluster install failed (see $dir/.openshift_install.log)"
    return 1
  fi
  set_cluster_credentials_permissions "$dir" || return 1
  log "$name cluster installed."
}

install_hub() {
  install_one_cluster "hub" "$HUB_INSTALL_DIR"

  log "Hub cluster installed. Setting up kubeconfig..."
  export_hub_kube_auth "$HUB_INSTALL_DIR/auth/kubeconfig"
  # Local (non-container) path: keep a conventional ~/.kube/config copy.
  if ! running_in_container; then
    mkdir -p "$HOME/.kube"
    chmod 700 "$HOME/.kube"
    install -m 600 "$HUB_INSTALL_DIR/auth/kubeconfig" "$HOME/.kube/config"
    export KUBECONFIG="$HUB_INSTALL_DIR/auth/kubeconfig"
  fi

  log "Hub console: https://console-openshift-console.apps.hub.${BASE_DOMAIN}"
  # Never print kubeadmin to logs (CI/Tekton are shared). Password is on disk for UI tests:
  #   $HUB_INSTALL_DIR/auth/kubeadmin-password
  if [[ "${CI:-0}" != "1" ]]; then
    local pw_file="$HUB_INSTALL_DIR/auth/kubeadmin-password"
    if [[ -f "$pw_file" ]]; then
      log "Hub kubeadmin password: $pw_file (not echoed; use for local console login)"
    else
      warn "Hub kubeadmin-password file missing at $pw_file"
    fi
  fi
}

install_spokes() {
  log "Installing ocp-primary and ocp-secondary in parallel..."
  local primary_pid secondary_pid failed=0
  install_one_cluster "ocp-primary" "$PRIMARY_INSTALL_DIR" &
  primary_pid=$!
  install_one_cluster "ocp-secondary" "$SECONDARY_INSTALL_DIR" &
  secondary_pid=$!
  wait "$primary_pid" || failed=1
  wait "$secondary_pid" || failed=1
  [[ "$failed" -eq 0 ]]
}

scale_hub_workers() {
  log "Scaling hub workers to 6 (required for ODF)..."
  export KUBECONFIG="$HUB_INSTALL_DIR/auth/kubeconfig"
  for ms in $(oc get machinesets.machine.openshift.io -n openshift-machine-api -o name 2>/dev/null); do
    oc scale "$ms" --replicas=2 -n openshift-machine-api 2>/dev/null
  done

  log "Waiting for workers to be Ready..."
  local tries=0
  while [[ $tries -lt 30 ]]; do
    local ready
    ready=$(oc get nodes -l node-role.kubernetes.io/worker --no-headers 2>/dev/null | grep -c " Ready " || true)
    if [[ "$ready" -ge 5 ]]; then
      log " $ready workers Ready."
      break
    fi
    log " $ready/6 workers Ready, waiting..."
    sleep 30
    tries=$((tries + 1))
  done

  log "Labeling workers for ODF storage..."
  for node in $(oc get nodes -l node-role.kubernetes.io/worker -o name 2>/dev/null); do
    oc label "$node" cluster.ocs.openshift.io/openshift-storage="" --overwrite 2>/dev/null
  done
}

# Prepare BYOC values-secret + early spoke import secrets (before install-byoc).
prepare_pattern() {
  export KUBECONFIG="$HUB_INSTALL_DIR/auth/kubeconfig"
  set_cluster_credentials_permissions "$HUB_INSTALL_DIR" || return 1
  set_cluster_credentials_permissions "$PRIMARY_INSTALL_DIR" || return 1
  set_cluster_credentials_permissions "$SECONDARY_INSTALL_DIR" || return 1
  log "Preparing BYOC values-secret and spoke import bootstrap..."
  prepare_byoc_values_secret || exit 1
  bootstrap_byoc_spoke_import || warn "BYOC spoke bootstrap incomplete (will retry after install-byoc)."
}

# Run upstream pattern.sh make install-byoc only.
# In a Tekton/utility container, pattern.sh detects the container and execs make
# directly (no nested podman). Locally it still uses podman + the utility image.
run_install_byoc() {
  export_hub_kube_auth "$HUB_INSTALL_DIR/auth/kubeconfig"

  if [[ -z "${BYOC_VALUES_SECRET:-}" || ! -f "${BYOC_VALUES_SECRET}" ]]; then
    log "BYOC values-secret not ready — preparing now..."
    prepare_byoc_values_secret || exit 1
  fi

  if running_in_container; then
    log "Running inside a container — pattern.sh will exec make install-byoc (no nested podman)."
  else
    ensure_podman_ready || exit 1
  fi

  log "Running upstream pattern install-byoc (loads secrets to Vault, validates BYOC, deploys pattern)..."
  local pattern_exit=0 target_variant="$PATTERN_VARIANT"
  if [[ "$target_variant" == "drpartner-minimal" ]]; then
    log "Omitting TARGET_VARIANT for drpartner-minimal (DNS length); using clusterGroup.name from variant values."
    target_variant=""
  fi

  # Local/podman path: keep parallel bootstrap + early-exit watcher.
  # Container path: bootstrap already ran in prepare_pattern; still start watcher.
  bootstrap_byoc_spoke_import &
  local bootstrap_pid=$!
  (
    cd "$UPSTREAM_DIR"
    export_hub_kube_auth "$HUB_INSTALL_DIR/auth/kubeconfig"
    export VALUES_SECRET="$BYOC_VALUES_SECRET"
    export TARGET_ORIGIN="${TARGET_ORIGIN:-origin}"
    export TARGET_BRANCH="${UPSTREAM_BRANCH}"
    export TARGET_VARIANT="${target_variant}"
    # Background process group + inherited TTY + `podman -it` stops with SIGTTOU.
    # Close stdin so the pattern.sh patch selects -i and podman does not take the TTY.
    pattern_install_exec_in_group ./pattern.sh make install-byoc </dev/null
  ) &
  local pattern_pid=$!
  pattern_install_early_exit_watcher "$pattern_pid" &
  local watcher_pid=$!

  wait "$pattern_pid" || pattern_exit=$?
  pattern_install_stop_group "$pattern_pid"
  kill "$watcher_pid" 2>/dev/null || true
  wait "$watcher_pid" 2>/dev/null || true
  wait "$bootstrap_pid" 2>/dev/null || true
  bootstrap_byoc_spoke_import || warn "BYOC spoke bootstrap incomplete."

  if [[ $pattern_exit -ne 0 ]]; then
    warn "pattern.sh make install-byoc returned non-zero — checking recoverability..."
    if pattern_install_recoverable; then
      warn "Recoverable — continuing (hub=$(hub_pattern_app_health))."
    else
      err "Pattern install failed and cluster appears non-recoverable."
      exit 1
    fi
  fi
  log "install-byoc complete."
}

# Hub/spoke GitOps follow-up after install-byoc (before Windows / DR bootstrap).
finalize_pattern() {
  export KUBECONFIG="$HUB_INSTALL_DIR/auth/kubeconfig"

  clear_legacy_cluster_group_name
  if oc get application.argoproj.io "$(hub_pattern_app_name)" -n vp-gitops &>/dev/null; then
    retire_previous_clustergroup_apps
  else
    warn "Skipping clustergroup retirement — parent application not present yet."
  fi

  cleanup_variant_leftovers

  if ! wait_for_byoc_spoke_import; then
    warn "BYOC spoke import did not complete within timeout; resilient GitOps and DR bootstrap may fail."
  fi
  nudge_progressing_odf_apps

  prepare_spoke_argo_appprojects_on_all_spokes || \
    warn "[spoke-gitops] AppProject/default pre-create incomplete; resilient parent sync may wedge."

  ensure_resilient_spoke_gitops || warn "[placement] resilient-placement did not converge; spoke ODF may be delayed."
  prepare_spoke_argo_appprojects_on_all_spokes || true
  recover_all_spoke_resilient_apps || true
}

deploy_pattern() {
  prepare_pattern
  run_install_byoc
  finalize_pattern
}


wait_for_convergence() {
  log "Waiting for environment convergence (ArgoCD Applications)..."
  export KUBECONFIG="$HUB_INSTALL_DIR/auth/kubeconfig"

  local tries=0 converged=0 ns
  ns="$(hub_argocd_namespace)"
  while [[ $tries -lt 120 ]]; do
    local unhealthy
    unhealthy=$(oc get applications.argoproj.io -n "$ns" \
      -o custom-columns=':.status.sync.status,:.status.health.status' --no-headers 2>/dev/null \
      | grep -Evc 'Synced.*Healthy|Synced.*Progressing' || true)

    if [[ "${unhealthy:-0}" -eq 0 ]]; then
      log "All ArgoCD applications are Synced/Healthy!"
      converged=1
      break
    fi

    log " $unhealthy apps still converging (attempt $tries/120)..."
    sleep 60
    tries=$((tries + 1))

    if [[ $((tries % 10)) -eq 0 ]]; then
      for app in regional-dr opp-policy; do
        oc patch applications.argoproj.io "$app" -n "$ns" --type merge \
          -p '{"operation":{"initiatedBy":{"automated":true},"sync":{}}}' 2>/dev/null || true
      done
      if ! resilient_placement_satisfied 2; then
        refresh_resilient_placements
      fi
      prepare_spoke_argo_appprojects_on_all_spokes || true
      recover_all_spoke_resilient_apps || true
    fi
  done

  if [[ "$converged" -ne 1 ]]; then
    warn "Timed out waiting for all hub ArgoCD apps to be Synced/Healthy (continuing)."
  fi
}

run_post_pattern_steps() {
  if ! wait_for_spoke_resilient_gitops; then
    warn "Spoke resilient GitOps did not converge — spoke ODF may be missing; skipping golden image fix and DR validation."
    export SKIP_DR_VALIDATION=1
  else
    fix_spoke_golden_images_on_all_spokes || \
      warn "Golden image fix-up did not fully succeed — VM root disks may use slow EBS→ODF clones."
  fi

  wait_for_convergence
  stabilize_windows_edge_vms
  local protection_result=0
  if [[ "${SKIP_DR_VALIDATION:-0}" != "1" ]]; then
    run_protection_gate || protection_result=$?
  fi
  setup_dr_validation
  show_status
  [[ "$protection_result" -eq 0 ]] || return "$protection_result"
  log "Post-pattern deploy steps complete!"
}

run_protection_gate() {
  local gate="$REPO_ROOT/scripts/dr-validation/protection-gate.sh"
  if [[ "${SKIP_PROTECTION_GATE:-0}" == "1" ]]; then
    warn "SKIP_PROTECTION_GATE=1 — not checking that the DRPC is Protected."
    return 0
  fi
  if [[ ! -f "$gate" ]]; then
    err "Protection gate script not found: $gate"
    return 1
  fi
  log "Protection gate: waiting for the DRPC to be Protected (auto-repairs the known VGR race)..."
  if ! HUB_INSTALL_DIR="$HUB_INSTALL_DIR" \
    PRIMARY_INSTALL_DIR="$PRIMARY_INSTALL_DIR" \
    SECONDARY_INSTALL_DIR="$SECONDARY_INSTALL_DIR" \
    bash "$gate"; then
    err "Protection gate failed: the DRPC is not Protected. Do NOT run smoke/sanity on this environment."
    err "Read the [protection-gate] lines above; backups of anything it removed are under ~/ramendr-backups/protection-gate-*."
    return 1
  fi
  return 0
}

stabilize_windows_edge_vms() {
  local script="$REPO_ROOT/scripts/stabilize-windows-vms.sh"
  if [[ ! -x "$script" ]]; then
    warn "Windows VM stabilization script not found: $script"
    if [[ "${REQUIRE_WINDOWS_VMS}" == "1" ]]; then
      return 1
    fi
    return 0
  fi
  log "Waiting for gitops-vms Windows VMs, then stabilizing (OS disk import + restart if needed)..."
  if ! HUB_INSTALL_DIR="$HUB_INSTALL_DIR" \
    PRIMARY_INSTALL_DIR="$PRIMARY_INSTALL_DIR" \
    SECONDARY_INSTALL_DIR="$SECONDARY_INSTALL_DIR" \
    REQUIRE_WINDOWS_VMS="$REQUIRE_WINDOWS_VMS" \
    "$script"; then
    warn "Windows VM stabilization failed (HammerDB bootstrap may still proceed on Linux VMs)."
    if [[ "${REQUIRE_WINDOWS_VMS}" == "1" ]]; then
      return 1
    fi
  fi
  return 0
}

setup_dr_validation() {
  if [[ "${SKIP_DR_VALIDATION:-0}" == "1" ]]; then
    log "SKIP_DR_VALIDATION=1 — skipping DR validation bootstrap and snapshots."
    return 0
  fi

  if ! spoke_resilient_gitops_all_ready; then
    warn "Spoke ODF prerequisites not met (${RESILIENT_PARENT_APP} not Synced or openshift-storage missing)."
    warn "Skipping DR validation — re-run with --dr-bootstrap-only after spoke GitOps converges."
    return 0
  fi

  local bootstrap="$REPO_ROOT/scripts/dr-validation/bootstrap.sh"
  if [[ ! -x "$bootstrap" ]]; then
    err "DR validation bootstrap not found: $bootstrap"
    return 1
  fi

  local max_attempts="${DR_VALIDATION_BOOTSTRAP_RETRIES:-6}"
  local retry_sleep="${DR_VALIDATION_BOOTSTRAP_RETRY_SLEEP:-120}"
  local attempt=1
  local bootstrap_ok=0

  log "Post-redeploy: starting DR validation (mode=${DR_VALIDATION_MODE:-hammerdb})..."
  export KUBECONFIG="$HUB_INSTALL_DIR/auth/kubeconfig"
  local ssh_key="${SSH_IDENTITY_FILE:-}"
  if [[ -z "$ssh_key" ]]; then
    if [[ -f "$HOME/.ssh/id_ed25519" ]]; then
      ssh_key="$HOME/.ssh/id_ed25519"
    else
      ssh_key="$HOME/.ssh/id_rsa"
    fi
  fi

  while [[ $attempt -le $max_attempts ]]; do
    log "DR validation bootstrap attempt ${attempt}/${max_attempts}..."
    if HUB_INSTALL_DIR="$HUB_INSTALL_DIR" \
      PRIMARY_INSTALL_DIR="$PRIMARY_INSTALL_DIR" \
      SECONDARY_INSTALL_DIR="$SECONDARY_INSTALL_DIR" \
      SSH_USER="${SSH_USER:-cloud-user}" \
      SSH_IDENTITY_FILE="$ssh_key" \
      "$bootstrap"; then
      if HUB_INSTALL_DIR="$HUB_INSTALL_DIR" \
        PRIMARY_INSTALL_DIR="$PRIMARY_INSTALL_DIR" \
        SECONDARY_INSTALL_DIR="$SECONDARY_INSTALL_DIR" \
        "$REPO_ROOT/scripts/dr-validation/status.sh"; then
        bootstrap_ok=1
        break
      fi
      warn "Bootstrap finished but status verification failed on attempt ${attempt}."
    else
      warn "DR validation bootstrap failed on attempt ${attempt}/${max_attempts}."
    fi
    if [[ $attempt -lt $max_attempts ]]; then
      log "Retrying DR validation bootstrap in ${retry_sleep}s..."
      sleep "$retry_sleep"
    fi
    attempt=$((attempt + 1))
  done

  if [[ "$bootstrap_ok" -ne 1 ]]; then
    if HUB_INSTALL_DIR="$HUB_INSTALL_DIR" \
      PRIMARY_INSTALL_DIR="$PRIMARY_INSTALL_DIR" \
      SECONDARY_INSTALL_DIR="$SECONDARY_INSTALL_DIR" \
      "$REPO_ROOT/scripts/dr-validation/status.sh"; then
      warn "Bootstrap did not finish cleanly, but DR validation workload looks healthy; continuing."
      bootstrap_ok=1
    else
      err "DR validation is not ready after ${max_attempts} automatic bootstrap attempt(s)."
      err "Fix edge VM SSH/cloud-init or HammerDB install logs, then re-run redeploy."
      return 1
    fi
  fi

  log "DR validation bootstrap complete (mode=${DR_VALIDATION_MODE:-hammerdb}; HammerDB writers stay stopped until sanity)."
  if [[ "${DR_VALIDATION_MODE:-hammerdb}" != "hammerdb" ]] && \
    [[ "${SKIP_DR_VALIDATION_SNAPSHOTS:-0}" != "1" ]] && \
    [[ -x "$REPO_ROOT/scripts/dr-validation/start-snapshot-daemon.sh" ]]; then
    if ! HUB_INSTALL_DIR="$HUB_INSTALL_DIR" \
      PRIMARY_INSTALL_DIR="$PRIMARY_INSTALL_DIR" \
      SECONDARY_INSTALL_DIR="$SECONDARY_INSTALL_DIR" \
      "$REPO_ROOT/scripts/dr-validation/start-snapshot-daemon.sh"; then
      err "Could not start automatic timestamp snapshot daemon."
      return 1
    fi
  fi
  return 0
}

show_status() {
  export KUBECONFIG="$HUB_INSTALL_DIR/auth/kubeconfig"
  echo ""
  echo "============================================"
  echo " RamenDR Starter Kit — Environment Status"
  echo "============================================"
  echo ""
  echo "Pattern variant: ${PATTERN_VARIANT} (main.variant)"
  echo "Upstream: $(sanitize_upstream_repo_url "${UPSTREAM_REPO}") @ ${UPSTREAM_REF} (${UPSTREAM_BRANCH})"
  echo ""
  echo "--- Clusters ---"
  oc get managedclusters 2>&1 || echo "Cannot reach hub cluster"
  echo ""
  echo "--- ArgoCD Applications ---"
  oc get applications.argoproj.io -n "$(hub_argocd_namespace)" \
    -o custom-columns='NAME:.metadata.name,SYNC:.status.sync.status,HEALTH:.status.health.status' 2>&1
  echo ""
  echo "--- DR Status ---"
  oc get drpolicy 2>&1 || true
  oc get drplacementcontrol -A 2>&1 || true
  echo ""
  echo "--- DR data validation (QA) ---"
  if [[ "${SKIP_DR_VALIDATION:-0}" == "1" ]]; then
    echo "Skipped (SKIP_DR_VALIDATION=1)"
  else
    if [[ "${DR_VALIDATION_MODE:-hammerdb}" == "hammerdb" ]]; then
      local db_snapshot_root="${DR_VALIDATION_DB_SNAPSHOT_ROOT:-${REPO_ROOT}/.work/dr-validation-db/auto}"
      local db_baseline_link="${db_snapshot_root}/latest"
      baseline_dir=""
      if [[ -L "$db_baseline_link" ]]; then
        if baseline_dir="$(cd "$db_baseline_link" 2>/dev/null && pwd)"; then
          echo "DB baseline: ${baseline_dir} (${db_baseline_link})"
        else
          echo "DB baseline: dangling symlink (${db_baseline_link})"
        fi
      else
        echo "DB baseline: not set (./scripts/dr-validation/save-db-baseline-snapshot.sh)"
      fi
    elif [[ -f "$REPO_ROOT/.work/dr-validation-snapshot-daemon.pid" ]] && \
      kill -0 "$(cat "$REPO_ROOT/.work/dr-validation-snapshot-daemon.pid")" 2>/dev/null; then
      echo "Auto snapshots: running every 5 min -> .work/dr-validation-logs/auto/latest"
    else
      echo "Auto snapshots: not running (./scripts/dr-validation/start-snapshot-daemon.sh)"
    fi
    echo "After DR + UI cleanup: ./scripts/dr-validation/post-dr-automation.sh"
  fi
  if [[ "${SKIP_DR_VALIDATION:-0}" != "1" ]] && [[ -x "$REPO_ROOT/scripts/dr-validation/status.sh" ]]; then
    HUB_INSTALL_DIR="$HUB_INSTALL_DIR" \
      PRIMARY_INSTALL_DIR="$PRIMARY_INSTALL_DIR" \
      SECONDARY_INSTALL_DIR="$SECONDARY_INSTALL_DIR" \
      "$REPO_ROOT/scripts/dr-validation/status.sh" 2>&1 || \
      echo "DR validation status check failed (re-run ./scripts/redeploy.sh --dr-bootstrap-only)."
  fi
  echo ""
  echo "--- Access ---"
  echo "Hub Console: https://console-openshift-console.apps.hub.${BASE_DOMAIN}"
  echo "KUBECONFIG: $HUB_INSTALL_DIR/auth/kubeconfig"
  echo "DR validation mode: ${DR_VALIDATION_MODE:-hammerdb}"
  if [[ "${DR_VALIDATION_MODE:-hammerdb}" == "hammerdb" ]]; then
    echo "HammerDB targets: all edge VMs in gitops-vms (automatic during redeploy when DR_VALIDATION_HAMMERDB_ALL_VMS=1)"
    echo "  Linux: PostgreSQL TPC-C | Windows: SQL Server TPC-C + audit table per VM"
  else
    echo "Timestamp log (each edge VM): /var/lib/ramendr-dr-validation/timestamps.log"
  fi
  echo ""
}

# Install hub + spokes (no pattern). Used by --install-only and full_redeploy.
install_clusters() {
  write_ci_status "install"
  ensure_openshift_install_version
  log "Starting parallel install of hub + ocp-primary + ocp-secondary..."
  local install_failed=0
  install_hub &
  local hub_pid=$!
  install_spokes &
  local spokes_pid=$!
  wait "$hub_pid" || install_failed=1
  wait "$spokes_pid" || install_failed=1
  if [[ "$install_failed" -ne 0 ]]; then
    err "One or more cluster installs failed."
    exit 1
  fi
  log "All three clusters installed."

  create_spoke_metal_machinesets
  scale_hub_workers
  wait_for_spoke_metal_nodes
  write_ci_status "install-complete"
}

full_redeploy() {
  check_prerequisites full
  prepare_upstream
  write_ci_status "destroy"

  destroy_existing_clusters
  release_cluster_orphaned_eips
  cleanup_dns

  install_clusters

  write_ci_status "pattern"
  deploy_pattern
  run_post_pattern_steps
  write_ci_status "complete"
  log "Full redeploy complete!"
}

# Parse optional leading --ci before the stage flag.
if [[ "${1:-}" == "--ci" ]]; then
  CI=1
  # Re-apply plain log colors after late --ci (CI may have been 0 at script top).
  RED=''
  GREEN=''
  YELLOW=''
  NC=''
  shift
fi

case "${1:-}" in
  --destroy-only)
    check_prerequisites destroy
    write_ci_status "destroy"
    [[ -x "$REPO_ROOT/scripts/dr-validation/stop-snapshot-daemon.sh" ]] && \
      "$REPO_ROOT/scripts/dr-validation/stop-snapshot-daemon.sh" || true
    destroy_existing_clusters
    release_cluster_orphaned_eips
    write_ci_status "destroyed"
    log "Environment destroyed (Route53 hosted zone preserved)."
    ;;
  --install-only)
    check_prerequisites install
    prepare_upstream
    install_clusters
    log "Cluster install complete (pattern not deployed)."
    ;;
  --pattern-prepare)
    check_prerequisites pattern-prepare
    prepare_upstream
    write_ci_status "pattern-prepare"
    create_spoke_metal_machinesets
    scale_hub_workers
    wait_for_spoke_metal_nodes
    prepare_pattern
    write_ci_status "pattern-prepared"
    log "Pattern prepare complete (BYOC values-secret ready; run --install-byoc next)."
    ;;
  --install-byoc)
    check_prerequisites install-byoc
    write_ci_status "install-byoc"
    run_install_byoc
    write_ci_status "install-byoc-complete"
    ;;
  --pattern-finalize)
    check_prerequisites pattern-finalize
    write_ci_status "pattern-finalize"
    finalize_pattern
    run_post_pattern_steps
    write_ci_status "complete"
    log "Pattern finalize complete."
    ;;
  --pattern-only)
    check_prerequisites full
    prepare_upstream
    write_ci_status "pattern"
    create_spoke_metal_machinesets
    scale_hub_workers
    wait_for_spoke_metal_nodes
    deploy_pattern
    run_post_pattern_steps
    write_ci_status "complete"
    ;;
  --dr-bootstrap-only)
    check_prerequisites dr-bootstrap
    write_ci_status "dr-bootstrap"
    run_post_pattern_steps
    write_ci_status "complete"
    ;;
  --status)
    show_status
    ;;
  --help|-h)
    echo "Usage: ./scripts/redeploy.sh [--ci] [--destroy-only|--install-only|--pattern-prepare|--install-byoc|--pattern-finalize|--pattern-only|--dr-bootstrap-only|--status|--help]"
    echo ""
    echo " (no args) Full redeploy: destroy clusters in current AWS account + install all 3 + deploy pinned upstream pattern"
    echo " --destroy-only      Destroy clusters that exist in the current AWS account (hosted zone preserved)"
    echo " --install-only      Install hub + two spokes (openshift-install), metal nodes, hub workers; no pattern"
    echo " --pattern-prepare   Upstream checkout + metal/workers + BYOC values-secret (before install-byoc)"
    echo " --install-byoc      Run pattern.sh make install-byoc only (utility-container friendly; no nested podman in K8s)"
    echo " --pattern-finalize  GitOps follow-up + Windows stabilize + DR validation bootstrap"
    echo " --pattern-only      pattern-prepare + install-byoc + pattern-finalize (local one-shot)"
    echo " --dr-bootstrap-only Wait for convergence + automatic DR validation bootstrap (existing env)"
    echo " --status            Show current environment status"
    echo " --ci                Same as CI=1: plain logs, fail-fast missing Windows secrets, write WORK_DIR/ci-status.json"
    echo ""
    echo "Tekton / CI workspace paths (override defaults):"
    echo " WORK_DIR=/workspace/data/.work"
    echo " HUB_INSTALL_DIR=/workspace/data/install/hub"
    echo " PRIMARY_INSTALL_DIR=/workspace/data/install/primary"
    echo " SECONDARY_INSTALL_DIR=/workspace/data/install/secondary"
    echo " VALUES_SECRET=/workspace/secrets/values-secret.yaml"
    echo " CI_SHARED_WORKSPACE_GID=<gid>  Credential group; must match the pod fsGroup/supplementalGroups"
    echo ""
    echo "Pinning:"
    echo " UPSTREAM_REPO           Upstream repo URL (default: $(sanitize_upstream_repo_url "${UPSTREAM_REPO}"))"
    echo " UPSTREAM_REF            Upstream git ref / commit SHA (default: $UPSTREAM_REF)"
    echo " UPSTREAM_BRANCH         Local branch name to create at UPSTREAM_REF (default: $UPSTREAM_BRANCH)"
    echo " PATTERN_VARIANT         Install variant: odf (default) | drpartner-s4 | drpartner-minimal"
    echo "                         All variants use elsapassaro fork ${UPSTREAM_BRANCH} @ ${UPSTREAM_REF}"
    echo "                         Preview RHDR (rhdr-catalog) is committed in the fork; partner BOMs differ in variants/<name>/."
    echo ""
    echo "Environment variables:"
    echo " CI                    Set to 1 for CI mode (plain logs, strict Windows secrets, ci-status.json)"
    echo " WORK_DIR              Working directory for .work/upstream and BYOC values-secret (default: <repo>/.work)"
    echo " HUB_INSTALL_DIR       Hub cluster install directory (default: ~/git/hub-cluster-install)"
    echo " PRIMARY_INSTALL_DIR   Primary spoke install directory (default: ~/git/ocp-primary-install)"
    echo " SECONDARY_INSTALL_DIR Secondary spoke install directory (default: ~/git/ocp-secondary-install)"
    echo " VALUES_SECRET         Path to values-secret.yaml (default: ~/values-secret.yaml)"
    echo " HUB_OCP_VERSION       OCP version for all clusters (default: 4.22.19)"
    echo " HOSTED_ZONE_ID        Route53 hosted zone ID (verified, never deleted)"
    echo " BASE_DOMAIN           Base domain for the clusters (required, no default)"
    echo " CLEANUP_DNS           Set to 1 to bulk-delete DNS records in the hosted zone before install"
    echo " DR_VALIDATION_MODE   hammerdb (default) or timestamp for legacy log validation"
    echo " DR_VALIDATION_HAMMERDB_ALL_VMS  Install on every edge VM (default 1; 0 = legacy single VM)"
    echo " DR_VALIDATION_HAMMERDB_VMS      Comma-separated VM name filter (overrides ALL_VMS)"
    echo " DR_VALIDATION_HAMMERDB_VM       Legacy single VM when ALL_VMS=0 (default rhel9-node-001)"
    echo " DR_VALIDATION_SQL_SSEI_URL       URL for SQL Server 2022 Express media (default: SQLEXPR_x64_ENU.exe CDN; basename is staged filename)"
    echo " DR_VALIDATION_PYTHON_WINDOWS_URL Python amd64 installer URL (staged to Windows VMs)"
    echo " SKIP_DR_VALIDATION    Set to 1 to skip automatic DR validation bootstrap and snapshots"
    echo " SKIP_DR_VALIDATION_SNAPSHOTS  Set to 1 to skip only the 5-min snapshot daemon"
    echo " REQUIRE_WINDOWS_VMS   Fail redeploy if Windows stabilize/OpenSSH fails (default 1; set 0 to warn only)"
    echo " SKIP_WINDOWS_VM_STABILIZE  Set to 1 to skip stabilize-windows-vms.sh entirely"
    echo " DR_VALIDATION_BOOTSTRAP_RETRIES  Automatic bootstrap retries during redeploy (default 6)"
    echo " DR_VALIDATION_BOOTSTRAP_RETRY_SLEEP Seconds between bootstrap retries (default 120)"
    echo " SPOKE_RESILIENT_GITOPS_WAIT_ATTEMPTS  Wait for spoke vp-gitops parent app (default 60)"
    echo " SPOKE_RESILIENT_GITOPS_WAIT_SLEEP     Seconds between spoke GitOps polls (default 60)"
    echo " WINDOWS_VM_APPEAR_WAIT_TRIES          Wait for gitops-vms Windows VMs before stabilize (default 60)"
    echo " WINDOWS_VM_APPEAR_WAIT_SLEEP          Seconds between Windows VM appear polls (default 30)"
    echo " WINDOWS_SSH_WAIT_TRIES                Wait for Windows SSH reachability, all VMs (default 120)"
    echo " WINDOWS_SSH_WAIT_SLEEP                  Seconds between SSH verify polls (default 10)"
    echo " WINDOWS_SSH_USER                      Windows SSH user (default Administrator)"
    echo " WINDOWS_SSH_PASSWORD                  Override windows-admin password from VALUES_SECRET"
    echo " WINDOWS_VM_DV_WAIT_TRIES              Wait for Windows OS DataVolume clone/import (default 180)"
    echo " WINDOWS_VM_STABILIZE_WAIT_TRIES       Wait for Running/ready after restart (default 40)"
    echo " SPOKE_APPPROJECT_PREP_WAIT_ATTEMPTS    Wait for vp-gitops + AppProject/default per spoke (default 40)"
    echo " SPOKE_APPPROJECT_PREP_WAIT_SLEEP       Seconds between AppProject prep polls (default 15)"
    echo " SPOKE_RESILIENT_READY_NAMESPACE  Spoke ns proving resilient GitOps ready"
    echo "                         (default openshift-storage; partner variants use openshift-cnv)"
    echo " SKIP_ODF_GOLDEN_IMAGE_FIX  Set to 1 to skip post-ODF CNV golden image re-import fix"
    echo " ODF_GOLDEN_PROTECTED_DATASOURCES  Never delete these os-images DataSources/PVCs (default: windows2k22,windows2k25)"
    echo " ODF_GOLDEN_IMAGE_WAIT_ATTEMPTS  Wait for golden image re-import per spoke (default 30)"
    echo " ODF_GOLDEN_IMAGE_WAIT_SLEEP     Seconds between golden image polls (default 60)"
    echo " SPOKE_ODF_STORAGE_WAIT_ATTEMPTS   Wait for ODF Available before golden image fix (default 30)"
    echo " SPOKE_ODF_STORAGE_WAIT_SLEEP      Seconds between ODF Available polls (default 30)"
    echo " BYOC_IMPORT_WAIT_ATTEMPTS      Wait for ESO/MC spoke import per step (default 40)"
    echo " BYOC_IMPORT_WAIT_SLEEP         Seconds between BYOC import polls (default 30)"
    echo " BYOC_BOOTSTRAP_SPOKE_IMPORT    Bootstrap spoke hub ns + import secrets (default 1)"
    echo " PATTERN_INSTALL_EARLY_EXIT_CHECKS  Stable checks before cutting install-byoc short (default 3)"
    echo " PATTERN_INSTALL_EARLY_EXIT_SLEEP   Seconds between early-exit polls (default 30)"
    ;;
  *)
    full_redeploy
    ;;
esac
