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
# cleanup resumes from it before Protected=True can authorize success.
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

s3_remove_old_vgrc() {   # $1 = old VGRC name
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

resume_s3_cleanup() {
  [[ -f "$PENDING_CLEANUP" ]] || return 0
  local old
  old="$(cat "$PENDING_CLEANUP")" || fail "cannot read pending VGRC cleanup"
  [[ "$old" =~ ^[a-z0-9][a-z0-9.-]*$ ]] || fail "invalid pending VGRC name"
  if [[ $CHECK_ONLY -eq 1 ]]; then
    fail "S3 cleanup pending for $old in $PENDING_CLEANUP; rerun without --check-only"
  fi
  s3_remove_old_vgrc "$old"
  rm "$PENDING_CLEANUP" || fail "cannot clear pending S3 cleanup marker"
}

remedy() {
  load_s3_profiles
  local groups claims vrg contents target vgr old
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
        candidates.append((md["name"], matches[0]))
if len(candidates) != 1:
    raise ValueError("expected one stalled VGR with DRPC-owned claims and a matching VGRC")
print("|".join(candidates[0]))' "$groups" "$claims" "$vrg" "$contents" "$VM_NS")" || fail "cannot prove a unique DRPC-scoped remediation target"
  IFS='|' read -r vgr old <<< "$target"
  log "VGR $vgr is stuck on the missing-PV signature. Old VGRC: $old"
  if [[ $CHECK_ONLY -eq 1 ]]; then log "--check-only: would delete the VGR and remove $old from S3. Nothing changed."; return 0; fi
  mkdir -p "$BACKUP_DIR" || fail "cannot create backup directory"
  printf '%s\n' "$old" > "$PENDING_CLEANUP.tmp" &&
    mv "$PENDING_CLEANUP.tmp" "$PENDING_CLEANUP" || fail "cannot persist pending VGRC cleanup"
  oc --kubeconfig "$PRI_KC" delete volumegroupreplication "$vgr" -n "$VM_NS" --wait=true --timeout=300s || fail "VGR delete did not finish; cleanup marker: $PENDING_CLEANUP"
  local new
  for _ in $(seq 1 30); do
    new="$(oc --kubeconfig "$PRI_KC" get volumegroupreplication "$vgr" -n "$VM_NS" -o jsonpath='{.spec.volumeGroupReplicationContentName}' 2>/dev/null)"
    [[ -n "$new" && "$new" != "$old" && "$new" != *" "* ]] && break; sleep 10
  done
  [[ -n "${new:-}" && "$new" != "$old" ]] || fail "Ramen did not recreate the VGRC within 5 min"
  log "Ramen recreated the group as $new"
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
