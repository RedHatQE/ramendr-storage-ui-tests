#!/usr/bin/env bash
# Post-deploy gate: the DRPC must be Protected=True with a real lastGroupSyncTime
# before smoke/sanity run. Hard-stops with a clear message otherwise.
#
# Known race (4.22.14-2 fresh deploys): Ramen builds the VolumeGroupReplication
# while some VM claims are not bound yet; the VGR then sits at
#   PersistentVolume "" not found
# and never replicates. Proven remedy (observed 2026-12-25/26):
#   1. delete the VGR on the primary spoke  -> Ramen recreates it (new VGRC) and
#      replication starts;
#   2. delete the OLD VGRC object from every S3 store. Ramen only cleans S3 on VRG
#      deletion; a stale copy makes the next failover fail with "conflicting
#      vgrKey in VGRCs ..." (ClusterDataReady=False).
# Every deleted S3 object is saved under ~/ramendr-backups first. No secret value
# is ever printed. With --check-only nothing is changed.
# A pending-vgrc marker in the stable backup directory survives failed runs;
# It records the original VGR UID and recovery phase. Cleanup resumes only after
# a different VGR UID references a new VGRC, before Protected can authorize success.
set -uo pipefail

CHECK_ONLY=0; [[ "${1:-}" == "--check-only" ]] && CHECK_ONLY=1
HUB_KC="${HUB_INSTALL_DIR:-$HOME/git/hub-cluster-install}/auth/kubeconfig"
PRI_KC="${PRIMARY_INSTALL_DIR:-$HOME/git/ocp-primary-install}/auth/kubeconfig"
SEC_KC="${SECONDARY_INSTALL_DIR:-$HOME/git/ocp-secondary-install}/auth/kubeconfig"
DRPC="${DRPC_NAME:-gitops-vm-protection}"; DRPC_NS="${DRPC_NAMESPACE:-openshift-dr-ops}"
VM_NS="${VM_NAMESPACE:-gitops-vms}"
WAIT="${GATE_WAIT_SECONDS:-1500}"; REMEDY_AFTER="${GATE_REMEDY_AFTER_SECONDS:-480}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/ramendr-backups/protection-gate-$DRPC_NS-$DRPC}"
PENDING_CLEANUP="$BACKUP_DIR/pending-vgrc"
log() { echo "[protection-gate $(date +%H:%M:%S)] $*"; }
fail() { log "STOP: $*"; exit 1; }

for kc in "$HUB_KC" "$PRI_KC" "$SEC_KC"; do [[ -f "$kc" ]] || fail "kubeconfig missing: $kc"; done

drpc_state() {
  oc --kubeconfig "$HUB_KC" get drpc "$DRPC" -n "$DRPC_NS" \
    -o jsonpath='{.status.phase}|{.status.progression}|{.status.conditions[?(@.type=="Protected")].status}|{.status.lastGroupSyncTime}' 2>/dev/null
}
protected_ok() { local s; s="$(drpc_state)"; [[ "$(echo "$s" | cut -d'|' -f3)" == "True" && -n "$(echo "$s" | cut -d'|' -f4)" ]]; }
vgr_signature() {
  oc --kubeconfig "$PRI_KC" get volumegroupreplication -n "$VM_NS" \
    -o jsonpath='{range .items[*]}{.status.message}{"\n"}{end}' 2>/dev/null | grep -q 'PersistentVolume "" not found'
}
unbound_claims() {
  local claims
  claims="$(oc --kubeconfig "$PRI_KC" get pvc -n "$VM_NS" --no-headers)" || return 1
  printf '%s\n' "$claims" | awk 'NF && $2 != "Bound" { n++ } END { print n+0 }'
}

load_s3_profiles() {
  local cfg
  command -v aws >/dev/null || fail "aws CLI not found; cannot remove the stale VGRC from S3"
  cfg="$(oc --kubeconfig "$HUB_KC" get cm ramen-hub-operator-config -n openshift-operators -o jsonpath='{.data.ramen_manager_config\.yaml}')" || fail "cannot read Ramen config"
  S3_PROFILES="$(printf '%s' "$cfg" | python3 -c '
import sys, yaml
cfg = yaml.safe_load(sys.stdin)
profiles = cfg["s3StoreProfiles"]
required = {"s3profile-ocp-primary-ocs-storagecluster", "s3profile-ocp-secondary-ocs-storagecluster"}
seen = set()
rows = []
for p in profiles:
    name = p["s3ProfileName"]
    if name not in required:
        continue
    if name in seen:
        raise ValueError("duplicate required S3 profile")
    seen.add(name)
    fields = [name, p["s3Bucket"], p["s3CompatibleEndpoint"], p["s3SecretRef"]["name"]]
    if any(not isinstance(v, str) or not v or any(c in v for c in "|\n\r") for v in fields):
        raise ValueError("invalid required S3 profile")
    rows.append("|".join(fields))
if seen != required:
    raise ValueError("both primary and secondary S3 profiles are required")
print("\n".join(rows))')" || fail "cannot decode/validate required S3 profiles; no remediation allowed"
}

s3_remove_old_vgrc() {   # $1 = old VGRC name; recovery identity loaded from marker
  vgr_replacement_ready || fail "cannot remove S3 metadata before VGR replacement is verified ($PENDING_CLEANUP)"
  load_s3_profiles
  mkdir -p "$BACKUP_DIR" || fail "cannot create backup directory"
  local profile bucket endpoint secret cluster kc ca key lookup_error
  while IFS='|' read -r profile bucket endpoint secret; do
    [[ -n "$profile" ]] || continue
    cluster="$(echo "$profile" | sed -E 's/^s3profile-(.*)-ocs-storagecluster$/\1/')"
    case "$cluster" in ocp-primary) kc="$PRI_KC";; ocp-secondary) kc="$SEC_KC";; *) log "skip unknown profile $profile"; continue;; esac
    ca="$BACKUP_DIR/$cluster-ca.crt"
    oc --kubeconfig "$kc" get cm default-ingress-cert -n openshift-config-managed -o jsonpath='{.data.ca-bundle\.crt}' > "$ca" 2>/dev/null
    [[ -s "$ca" ]] || fail "no ingress CA for $cluster"
    local akid sak
    akid="$(oc --kubeconfig "$HUB_KC" get secret "$secret" -n openshift-operators -o jsonpath='{.data.AWS_ACCESS_KEY_ID}' | base64 -d)"
    sak="$(oc --kubeconfig "$HUB_KC" get secret "$secret" -n openshift-operators -o jsonpath='{.data.AWS_SECRET_ACCESS_KEY}' | base64 -d)"
    [[ -n "$akid" && -n "$sak" ]] || fail "no S3 credentials for $profile"
    key="$DRPC_NS/$DRPC/v1alpha1.VolumeGroupReplicationContent/$1"
    if lookup_error="$(AWS_ACCESS_KEY_ID="$akid" AWS_SECRET_ACCESS_KEY="$sak" AWS_CA_BUNDLE="$ca" AWS_DEFAULT_REGION=noobaa \
         aws s3api head-object --bucket "$bucket" --key "$key" --endpoint-url "$endpoint" 2>&1 >/dev/null)"; then
      AWS_ACCESS_KEY_ID="$akid" AWS_SECRET_ACCESS_KEY="$sak" AWS_CA_BUNDLE="$ca" AWS_DEFAULT_REGION=noobaa \
        aws s3api get-object --bucket "$bucket" --key "$key" --endpoint-url "$endpoint" "$BACKUP_DIR/$cluster-$1.json" >/dev/null || fail "backup of $1 from $cluster failed"
      vgr_replacement_ready || fail "VGR replacement changed; leave active recovery metadata intact ($PENDING_CLEANUP)"
      AWS_ACCESS_KEY_ID="$akid" AWS_SECRET_ACCESS_KEY="$sak" AWS_CA_BUNDLE="$ca" AWS_DEFAULT_REGION=noobaa \
        aws s3api delete-object --bucket "$bucket" --key "$key" --endpoint-url "$endpoint" >/dev/null || fail "delete of $1 from $cluster failed"
      log "removed stale $1 from the $cluster S3 store (backup in $BACKUP_DIR)"
    elif [[ "$lookup_error" == *"An error occurred (404) when calling the HeadObject operation"* ||
            "$lookup_error" == *"An error occurred (NoSuchKey) when calling the HeadObject operation"* ]]; then
      log "$1 not present in the $cluster S3 store (nothing to remove)"
    else
      fail "S3 lookup of $1 in $cluster failed; cleanup remains pending in $PENDING_CLEANUP"
    fi
    unset akid sak
  done <<< "$S3_PROFILES"
}

write_recovery_marker() {  # $1 = recovery phase; identities remain unchanged
  mkdir -p "$BACKUP_DIR" || fail "cannot create recovery directory"
  python3 -c '
import json, sys
name, uid, old, namespace, drpc, drpc_namespace, phase = sys.argv[1:]
json.dump(dict(vgr_name=name, vgr_uid=uid, old_vgrc=old, namespace=namespace,
               drpc=drpc, drpc_namespace=drpc_namespace, phase=phase), sys.stdout)
print()
' "$RECOVERY_VGR" "$RECOVERY_UID" "$RECOVERY_OLD" "$VM_NS" "$DRPC" "$DRPC_NS" "$1" > "$PENDING_CLEANUP.tmp" &&
    mv "$PENDING_CLEANUP.tmp" "$PENDING_CLEANUP" || fail "cannot persist VGR recovery phase"
}

load_recovery_marker() {
  local decoded
  decoded="$(python3 -c '
import json, re, sys
with open(sys.argv[1]) as marker:
    state = json.load(marker)
if (state["namespace"], state["drpc"], state["drpc_namespace"]) != tuple(sys.argv[2:]):
    raise ValueError("recovery marker belongs to another DRPC or namespace")
fields = [state[k] for k in ("vgr_name", "vgr_uid", "old_vgrc", "phase")]
if any(not isinstance(v, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", v) for v in fields):
    raise ValueError("invalid recovery identity")
if fields[-1] not in {"delete-pending", "replacement-pending", "s3-pending"}:
    raise ValueError("invalid recovery phase")
print("|".join(fields))
' "$PENDING_CLEANUP" "$VM_NS" "$DRPC" "$DRPC_NS")" || fail "cannot decode VGR recovery identity in $PENDING_CLEANUP; leave the marker intact and verify recovery manually"
  IFS='|' read -r RECOVERY_VGR RECOVERY_UID RECOVERY_OLD RECOVERY_PHASE <<< "$decoded"
}

vgr_replacement_ready() {
  local current
  current="$(oc --kubeconfig "$PRI_KC" get volumegroupreplication "$RECOVERY_VGR" -n "$VM_NS" --ignore-not-found -o json)" || return 1
  printf '%s' "$current" | python3 -c '
import json, sys
raw = sys.stdin.read()
if not raw.strip():
    sys.exit(1)
vgr = json.loads(raw)
md = vgr["metadata"]
content = vgr.get("spec", {}).get("volumeGroupReplicationContentName")
if (md.get("name") != sys.argv[1] or md.get("namespace") != sys.argv[2]
    or not md.get("uid") or md["uid"] == sys.argv[3] or md.get("deletionTimestamp")
    or not isinstance(content, str) or not content or content == sys.argv[4]):
    sys.exit(1)
' "$RECOVERY_VGR" "$VM_NS" "$RECOVERY_UID" "$RECOVERY_OLD"
}

delete_vgr_with_uid_precondition() (
  # Keep the private Unix socket path below platform limits, even for long backups.
  local work_dir
  work_dir="$(mktemp -d /tmp/ramendr-gate.XXXXXX)" || return 1
  trap 'rm -rf -- "$work_dir"' EXIT
  python3 "$(dirname "${BASH_SOURCE[0]}")/../lib/delete_vgr.py" \
    --kubeconfig "$PRI_KC" --work-dir "$work_dir" --namespace "$VM_NS" \
    --name "$RECOVERY_VGR" --uid "$RECOVERY_UID"
)

wait_for_replacement() {
  local _
  for _ in $(seq 1 30); do
    vgr_replacement_ready && return 0
    sleep 10
  done
  return 1
}

resume_s3_cleanup() {
  [[ -f "$PENDING_CLEANUP" ]] || return 0
  load_recovery_marker
  if [[ $CHECK_ONLY -eq 1 ]]; then
    fail "VGR recovery pending ($RECOVERY_PHASE) in $PENDING_CLEANUP; rerun without --check-only"
  fi
  if [[ "$RECOVERY_PHASE" == "delete-pending" ]]; then
    local current original
    current="$(oc --kubeconfig "$PRI_KC" get volumegroupreplication "$RECOVERY_VGR" -n "$VM_NS" --ignore-not-found -o json)" || fail "cannot read pending VGR"
    original="$(printf '%s' "$current" | python3 -c '
import json, sys
raw = sys.stdin.read()
if not raw.strip():
    print("absent")
else:
    obj = json.loads(raw)
    if obj["metadata"]["uid"] == sys.argv[1]:
        if obj.get("spec", {}).get("volumeGroupReplicationContentName") not in (None, "", sys.argv[2]):
            raise ValueError("original VGR content changed")
        print("original")
    else:
        print("replacement")
' "$RECOVERY_UID" "$RECOVERY_OLD")" || fail "pending VGR identity/content cannot be verified"
    if [[ "$original" == "original" ]]; then
      delete_vgr_with_uid_precondition || fail "VGR delete did not finish; recovery marker: $PENDING_CLEANUP"
    fi
    write_recovery_marker replacement-pending
    wait_for_replacement || fail "VGR replacement is not ready; recovery marker: $PENDING_CLEANUP"
  fi
  vgr_replacement_ready || fail "original VGR removal and replacement with a different VGRC are not verified ($RECOVERY_PHASE); recovery remains pending in $PENDING_CLEANUP"
  write_recovery_marker s3-pending
  s3_remove_old_vgrc "$RECOVERY_OLD"
  rm "$PENDING_CLEANUP" || fail "cannot clear pending S3 cleanup marker"
}

remedy() {
  load_s3_profiles
  local groups claims vrg contents target vgr uid old
  groups="$(oc --kubeconfig "$PRI_KC" get volumegroupreplication -n "$VM_NS" -o json)" || fail "cannot read VGRs"
  claims="$(oc --kubeconfig "$PRI_KC" get pvc -n "$VM_NS" -o json)" || fail "cannot read PVCs"
  vrg="$(oc --kubeconfig "$PRI_KC" get volumereplicationgroup "$DRPC" -n "$DRPC_NS" -o json)" || fail "cannot read DRPC VRG"
  contents="$(oc --kubeconfig "$PRI_KC" get volumegroupreplicationcontent -o json)" || fail "cannot read VGRCs"
  target="$(python3 -c '
import json, sys
groups, claims, vrg, contents = map(json.loads, sys.argv[1:5])
namespace = sys.argv[5]
protected = {(p["namespace"], p["name"]) for p in vrg["status"]["protectedPVCs"]}
candidates = []
for group in groups["items"]:
    if "PersistentVolume \"\" not found" not in group.get("status", {}).get("message", ""):
        continue
    md = group["metadata"]
    members = [p for p in claims["items"] if (p["metadata"].get("labels") or {}).get("volumegroupreplication-owner") == md["name"]]
    if not members or any((namespace, p["metadata"]["name"]) not in protected or p.get("status", {}).get("phase") != "Bound" for p in members):
        continue
    matches = [c["metadata"]["name"] for c in contents["items"] if all(c.get("spec", {}).get("volumeGroupReplicationRef", {}).get(k) == md[k] for k in ("name", "namespace", "uid"))]
    if len(matches) == 1:
        candidates.append((md["name"], md["uid"], matches[0]))
if len(candidates) != 1:
    raise ValueError("expected one stalled VGR with DRPC-owned claims and a matching VGRC")
print("|".join(candidates[0]))' "$groups" "$claims" "$vrg" "$contents" "$VM_NS")" || fail "cannot prove a unique DRPC-scoped remediation target"
  IFS='|' read -r vgr uid old <<< "$target"
  log "VGR $vgr is stuck on the missing-PV signature. Old VGRC: $old"
  if [[ $CHECK_ONLY -eq 1 ]]; then log "--check-only: would delete the VGR and remove $old from S3. Nothing changed."; return 0; fi
  RECOVERY_VGR="$vgr"; RECOVERY_UID="$uid"; RECOVERY_OLD="$old"
  write_recovery_marker delete-pending
  delete_vgr_with_uid_precondition || fail "VGR delete did not finish; recovery marker: $PENDING_CLEANUP"
  write_recovery_marker replacement-pending
  wait_for_replacement || fail "Ramen did not recreate the VGR with a new UID and VGRC within 5 min; recovery marker: $PENDING_CLEANUP"
  log "Ramen recreated $vgr with a new UID and VGRC"
  resume_s3_cleanup
}

resume_s3_cleanup
log "waiting up to ${WAIT}s for DRPC $DRPC Protected=True with a lastGroupSyncTime (check-only=$CHECK_ONLY)"
start=$SECONDS; remedied=0
while (( SECONDS - start < WAIT )); do
  if protected_ok; then log "OK: $(drpc_state)"; exit 0; fi
  elapsed=$(( SECONDS - start ))
  log "not protected yet (${elapsed}s): $(drpc_state)"
  if (( ! remedied && elapsed >= REMEDY_AFTER )); then
    if vgr_signature; then
      if ! unbound="$(unbound_claims)"; then
        fail "cannot read PVCs; refusing remediation"
      elif [[ "$unbound" != "0" ]]; then
        log "VGR signature seen but $unbound claim(s) are not Bound yet; not touching anything"
      else
        remedy; remedied=1; [[ $CHECK_ONLY -eq 1 ]] && exit 2
      fi
    else
      log "no known VGR signature; waiting without touching anything"
    fi
  fi
  sleep 30
done
log "last DRPC state: $(drpc_state)"
fail "DRPC is not Protected after ${WAIT}s. Do not run smoke/sanity. Evidence: oc get vgr,vgrc -A on ocp-primary and the DRPC conditions."
