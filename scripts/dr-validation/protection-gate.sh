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
set -uo pipefail

CHECK_ONLY=0; [[ "${1:-}" == "--check-only" ]] && CHECK_ONLY=1
HUB_KC="${HUB_INSTALL_DIR:-$HOME/git/hub-cluster-install}/auth/kubeconfig"
PRI_KC="${PRIMARY_INSTALL_DIR:-$HOME/git/ocp-primary-install}/auth/kubeconfig"
SEC_KC="${SECONDARY_INSTALL_DIR:-$HOME/git/ocp-secondary-install}/auth/kubeconfig"
DRPC="${DRPC_NAME:-gitops-vm-protection}"; DRPC_NS="${DRPC_NAMESPACE:-openshift-dr-ops}"
VM_NS="${VM_NAMESPACE:-gitops-vms}"
WAIT="${GATE_WAIT_SECONDS:-1500}"; REMEDY_AFTER="${GATE_REMEDY_AFTER_SECONDS:-480}"
BACKUP_DIR="$HOME/ramendr-backups/protection-gate-$(date +%H%M%S)"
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
unbound_claims() { oc --kubeconfig "$PRI_KC" get pvc -n "$VM_NS" --no-headers 2>/dev/null | grep -vc ' Bound ' || true; }

s3_remove_old_vgrc() {   # $1 = old VGRC name
  command -v aws >/dev/null || fail "aws CLI not found; cannot remove the stale VGRC from S3"
  mkdir -p "$BACKUP_DIR"
  local cfg profile bucket endpoint secret cluster kc ca key
  cfg="$(oc --kubeconfig "$HUB_KC" get cm ramen-hub-operator-config -n openshift-operators -o jsonpath='{.data.ramen_manager_config\.yaml}')" || fail "cannot read Ramen config"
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
    if AWS_ACCESS_KEY_ID="$akid" AWS_SECRET_ACCESS_KEY="$sak" AWS_CA_BUNDLE="$ca" AWS_DEFAULT_REGION=noobaa \
         aws s3api head-object --bucket "$bucket" --key "$key" --endpoint-url "$endpoint" >/dev/null 2>&1; then
      AWS_ACCESS_KEY_ID="$akid" AWS_SECRET_ACCESS_KEY="$sak" AWS_CA_BUNDLE="$ca" AWS_DEFAULT_REGION=noobaa \
        aws s3api get-object --bucket "$bucket" --key "$key" --endpoint-url "$endpoint" "$BACKUP_DIR/$cluster-$1.json" >/dev/null || fail "backup of $1 from $cluster failed"
      AWS_ACCESS_KEY_ID="$akid" AWS_SECRET_ACCESS_KEY="$sak" AWS_CA_BUNDLE="$ca" AWS_DEFAULT_REGION=noobaa \
        aws s3api delete-object --bucket "$bucket" --key "$key" --endpoint-url "$endpoint" >/dev/null || fail "delete of $1 from $cluster failed"
      log "removed stale $1 from the $cluster S3 store (backup in $BACKUP_DIR)"
    else
      log "$1 not present in the $cluster S3 store (nothing to remove)"
    fi
    unset akid sak
  done < <(printf '%s' "$cfg" | python3 -c '
import sys, yaml
for p in (yaml.safe_load(sys.stdin).get("s3StoreProfiles") or []):
    print("|".join([p["s3ProfileName"], p["s3Bucket"], p["s3CompatibleEndpoint"], p["s3SecretRef"]["name"]]))')
}

remedy() {
  local old; old="$(oc --kubeconfig "$PRI_KC" get volumegroupreplicationcontent -o jsonpath='{.items[*].metadata.name}' 2>/dev/null)"
  [[ -n "$old" && "$old" != *" "* ]] || fail "expected exactly one VGRC on ocp-primary, found: '${old}'"
  log "VGR is stuck on 'PersistentVolume \"\" not found' (unbound claims at the time: $(unbound_claims)). Old VGRC: $old"
  if [[ $CHECK_ONLY -eq 1 ]]; then log "--check-only: would delete the VGR and remove $old from S3. Nothing changed."; return 0; fi
  oc --kubeconfig "$PRI_KC" delete volumegroupreplication -n "$VM_NS" --all --wait=true --timeout=300s || fail "VGR delete did not finish"
  local new
  for _ in $(seq 1 30); do
    new="$(oc --kubeconfig "$PRI_KC" get volumegroupreplicationcontent -o jsonpath='{.items[*].metadata.name}' 2>/dev/null)"
    [[ -n "$new" && "$new" != "$old" ]] && break; sleep 10
  done
  [[ -n "${new:-}" && "$new" != "$old" ]] || fail "Ramen did not recreate the VGRC within 5 min"
  log "Ramen recreated the group as $new"
  s3_remove_old_vgrc "$old"
}

log "waiting up to ${WAIT}s for DRPC $DRPC Protected=True with a lastGroupSyncTime (check-only=$CHECK_ONLY)"
start=$SECONDS; remedied=0
while (( SECONDS - start < WAIT )); do
  if protected_ok; then log "OK: $(drpc_state)"; exit 0; fi
  elapsed=$(( SECONDS - start ))
  log "not protected yet (${elapsed}s): $(drpc_state)"
  if (( ! remedied && elapsed >= REMEDY_AFTER )); then
    if vgr_signature; then
      if [[ "$(unbound_claims)" != "0" ]]; then
        log "VGR signature seen but $(unbound_claims) claim(s) are not Bound yet; not touching anything"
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
