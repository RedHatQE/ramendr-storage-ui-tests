# QA: RamenDR data validation (Jira-ready)

## Automatic setup and post-DR handoff

| When | What |
|------|------|
| After `./scripts/redeploy.sh` | **HammerDB** (default): TPC-C **schema** on every edge VM; writers stay stopped. Sanity starts OLTP after DRPC Healthy and stops it on teardown. For manual DR: `start-hammerdb-load-incluster.sh`, then `status-hammerdb.sh` (fresh audit on every VM), then `save-db-baseline-snapshot.sh` (sanity does this automatically). Legacy: timestamp writers every **10 s** + rolling log snapshots every **5 min** when `DR_VALIDATION_MODE=timestamp`. |
| After DR + UI cleanup message | Run **one** automation script (see below) |

---

## DR test in the console

1. Open the hub console URL from redeploy output.
2. Run **Failover** or **Relocate** on **gitops-vm-protection** (`openshift-dr-ops`).
3. Wait until the UI shows the **cleanup** message / step.

---

## After DR — one command (Playwright / CI / anyone)

From repo root (hub `KUBECONFIG`, SSH key for VMs):

```bash
cd ramendr-storage-ui-tests
export KUBECONFIG=~/git/hub-cluster-install/auth/kubeconfig

./scripts/dr-validation/post-dr-automation.sh
```

This runs **automatically**, in order:

1. **Workload cleanup** on the non-primary (failed-over-from) cluster only, with DRPC
   safety guards and no confirmation prompt. It runs with `--skip-pvcs`, so the VMs/VMIs
   are removed while the demoted DataVolumes/PVCs stay in place for a fast relocate.
   Set `CLEANUP_STUCK_PVCS=1` to also delete PVCs left stuck by the failover
   (`--cleanup-stuck-pvcs`). A full wipe is a teardown action, not a post-DR one.
2. **Verify source release** through the DRPC progression, then wait for edge VMs
   to be **Running** on the new primary. If release remains unconfirmed after
   `POST_DR_RELEASE_TIMEOUT_SECONDS` (default 300), return **exit 2** before VM
   waiting or validation. Inspect the DRPC/VRG and remaining source DataVolumes/PVCs,
   choose the necessary storage cleanup explicitly, then rerun the wrapper.
   Storage-preserving cleanup does not guarantee release for discovered apps.
3. **Validate** HammerDB PostgreSQL data (default) or timestamp logs
   (`DR_VALIDATION_MODE=timestamp`). PASS requires a verified DRPC policy threshold
   or an explicit `DR_VALIDATION_MAX_RPO_SECONDS` override. Missing/unreadable policy
   data returns **INCONCLUSIVE (exit 2)**, with `rpo-threshold.json` and summary
   artifacts. A fallback of 300 seconds is diagnostic only and never authorizes PASS.

The wrapper propagates validation exit codes; exit `0` means the workflow passed.

### Playwright / sanity test

The UI sanity test (`tests/ui/sanity/test_sanity.py`) starts HammerDB writers after
DRPC is Healthy, then runs DR validation automatically after each DR phase (healthy on
the new primary).

**Storage recovery can delete demoted replicas by default:** classified stuck-PVC
deletion and narrow #2370 VRG-scoped recovery are enabled. Generic scoped recovery
require `RAMENDR_SANITY_ALLOW_FULL_WIPE=1`. For relocate-back promotion checks, set
`RAMENDR_SANITY_PRESERVE_REPLICAS=1` to disable all automatic replica recovery and classified
stuck-PVC deletion; a blocked run may then time out.

Validation runs:

1. After **failover** to `ocp-secondary` — `./scripts/dr-validation/check-after-dr.sh`
2. After **relocate** back to `ocp-primary` — same check again

Set `RAMENDR_SANITY_SKIP_DR_VALIDATION=1` (or `SKIP_DR_VALIDATION=1`) to skip.

The failover wait is DRPC-aware: right after the failover is initiated (before any
terminal UI status is required) the test polls the DRPC progression and runs the
non-primary cleanup **once**, when Ramen first reports `WaitOnUserToCleanUp` (the
source workload must be released before the target VMs can start — otherwise the old
30-minute VM wait deadlocked). No new volumes are created during a failover, so the
cleanup is not repeated on a timer. The terminal UI wait that follows tolerates a
brief `WaitOnUserToCleanUp` / `Replicating` window while the target VRG takes its
first snapshot. If Ramen is still in that state
`RAMENDR_SANITY_STUCK_PVC_NO_PROGRESS_SECONDS` (default 300) later, the test
checks the script's stuck-PVC classification and, when it returns claims,
runs the cleanup a second time with `--skip-pvcs --cleanup-stuck-pvcs`. Classification
requires no VMs or virt-launcher pods; unavailable or empty results are retried at a
bounded interval. Only after another unchanged no-progress window following a
successful classification (or the targeted deletion) does it consider VRG-scoped storage recovery:
the narrow #2370 signature below, or the generic workload-gone path when explicitly
enabled with `RAMENDR_SANITY_ALLOW_FULL_WIPE=1`. Backend progress resets this window.
When the backend explicitly requires cleanup, UI reloads/status changes do not
restart either recovery window.
Target kube-object protection blockers exclude both destructive paths. It stops after
`RAMENDR_SANITY_FAILOVER_CLEANUP_TIMEOUT_SECONDS` (default 900) and fails with the
progression plus the source-VM list.

During the post-failover/relocate healthy wait the test also runs the one-shot
stuck-PVC escalation: if the failed-over-from spoke has **no VMs and no
virt-launcher pods**, the DRPC has shown no progress for
`RAMENDR_SANITY_STUCK_PVC_NO_PROGRESS_SECONDS` (default 300), and
`cleanup-gitops-vms-non-primary.sh --list-stuck-pvcs` classifies at least one claim
as stuck, the test logs those PVC names and runs the cleanup once with
`--skip-pvcs --cleanup-stuck-pvcs`, then keeps waiting. The classification is the
script's own (Terminating claims, or unprotected group members whose
`VolumeGroupReplication` is gone, never a pod-mounted claim). Disable with
`RAMENDR_SANITY_STUCK_PVC_FALLBACK=0`.

RTO is measured from the UI Initiate click until all edge VMs pass an in-cluster SSH probe.
Defaults: warn at `RAMENDR_SANITY_RTO_WARN_SECONDS=900`, fail above `RAMENDR_SANITY_MAX_RTO_SECONDS=1200`.

For manual or one-off runs after the UI cleanup step:

```bash
./scripts/dr-validation/post-dr-automation.sh
```

Assert exit code `0` for PASS.

---

## Cleanup safety (built-in)

`cleanup-gitops-vms-non-primary.sh` now checks before deleting:

- DRPC exists
- DR progression is not mid-failover (e.g. not `FailingOver` / `Relocating`)
- **PlacementDecision** shows the current primary (unless `--force`)
- Sanity passes `--expected-cluster <source>` to classification and cleanup. If
  discovery finds a different target, the script refuses before accessing the spoke,
  including with `--force`. The positional cluster argument remains a fallback.

Each cleanup/classification invocation uses its own private temporary directory
and a read-only spoke kubeconfig, removed on exit. Concurrent hubs with the same
spoke name cannot overwrite one another's credentials.

Safe progressions include: `Completed`, `Deployed`, `Cleaning Up`, `WaitForUserToCleanUp`, etc.

**Timestamp logs on the live primary are not affected** when guards pass.

The script has two modes, and they differ in what they do with storage:

| Mode | Use | Deletes | Preserves |
|------|-----|---------|-----------|
| default | explicit full-wipe teardown | VMs, VMIs, Services, Routes, ExternalSecrets, DataVolumes, **all PVCs**, orphan PVs | nothing in `gitops-vms` |
| `--skip-pvcs` | in-flight failover/relocate | VMs (`--cascade=orphan`), VMIs, Services, Routes, ExternalSecrets; unmanaged leftover PVCs + their PVs | **DataVolumes and PVCs** (orphaned by the VM delete) |

During a failover the user is expected to remove the **workload** from the cluster
being failed over from — for KubeVirt, the VM/VMIs must stop so the PVC is released
(`Secondary transition failed as PVC is potentially in use by a pod` clears, and the
DRPC leaves `WaitOnUserToCleanUp`). The PVCs/DataVolumes are protected data, not
garbage: Ramen demotes them to secondary, so the script must not delete them.

Kubernetes GC cascades `VirtualMachine -> DataVolume -> PVC` through
`ownerReferences`, so a plain VM delete destroys the protected replica. With
`--skip-pvcs` the script deletes each VM with **`--cascade=orphan`** — GC drops the
`ownerReferences` on the VMI and the `dataVolumeTemplates` DataVolumes in the same
operation — and then deletes the VMI explicitly so the virt-launcher pod stops and
the PVC is released. (Patching the DataVolume `ownerReferences` beforehand is not
used: the VM controller re-applies them, which is a race we have lost in practice.)
It also clears unmanaged leftovers — `additionalPvcDisks` PVCs that no
DataVolume/VirtualMachine owns, no pod mounts and no VGR/Ramen/CDI finalizer
protects — which can otherwise hold `WaitOnUserToCleanUp`.

Selected PV cleanup records the live claim UID before deleting its PVC. A retry
requires that UID to match the PV's `claimRef.uid`, the claim name to be absent,
and the PV phase to be `Released`, `Failed`, or empty; `Bound` PVs are excluded.
Older cleanup labels without a recorded UID do not authorize resumed deletion.
A matching selected PV still in `Bound` or another unfinished phase returns an
incomplete result; retry after the controller releases it.
A resume with no namespace or no listed workload/PVCs still requires the current
operator's confirmation (or `--yes` / `AUTO_CONFIRM=yes`) before deleting marked
PVs. Retained markers identify candidates; they do not carry forward consent.
PV deletion and finalizer removal recheck the original binding/phase and use
server-side PV UID/resourceVersion preconditions.

### Ramen #2370: demoted VRG stuck at DataReady=False (full-wipe fallback)

After the workload (VMs/VMIs and virt-launcher pods) is gone, the failed-over-from
VRG can stay `state=Unknown` or `state=Secondary` with `DataReady=False` and a
message containing “All PVCs” (for example, “All PVCs of the VolumeReplicationGroup
are not ready”). `Unknown` additionally requires empty `protectedPVCs`; `Secondary`
is the variant observed on 4.22.13-2 and may still track PVCs. Unrelated “not ready”
messages do not match. The DRPC can remain in `WaitOnUserToCleanUp`.

The sanity failover release and relocate source-clearance waits first try classified
stuck-PVC cleanup after `RAMENDR_SANITY_STUCK_PVC_NO_PROGRESS_SECONDS` (default 300),
then wait another unchanged window before applying this workaround. The second
window starts when classification or targeted cleanup finishes, including when
classification returns immediately. The failover terminal UI wait
only retries storage-preserving cleanup. The health recovery wait also supports
the VRG workaround when cleanup remains blocked.

The workaround invokes `--skip-pvcs --cleanup-vrg <drpc-name>` with the expected
source cluster, bypassing the namespace-wide teardown path. A claim must match a
non-empty positive VRG PVC selector in an explicitly protected namespace, or a
recorded protected-claim UID. Empty/negative-only selectors and old claim names
without UIDs do not establish ownership. Unknown ownership is refused, so some
stalled runs require an operator decision instead of automatic deletion.

The recipient rechecks VRG identity/spec/demoted state and source workload absence,
and checks **all pods**, including non-virt pods, before touching selected claims.
Only DataVolumes named by those PVCs' owner UIDs can qualify; a DV shared with
unrelated claims is refused. DVs are deleted with orphan propagation so their PVCs
still require their own conditional deletion. DV finalizers are left to controllers
so the orphan handoff completes; a blocked handoff returns incomplete cleanup. Independent namespace storage is not
selected. This still destroys the stalled workload's source replicas, preventing
a later relocate from promoting that data.

All scoped DV/PVC/PV deletions and PVC/PV finalizer removals use server-side
UID/resourceVersion preconditions. Selected PV retries additionally match the
original claim binding and a durable VRG UID marker. A new VRG with the same name
cannot inherit the old VRG's scoped PV recovery.

Controls:

- `RAMENDR_SANITY_PRESERVE_REPLICAS=1` disables **all** automatic replica recovery and
  classified stuck-PVC deletion. Normal `--skip-pvcs` cleanup continues to remove
  unprotected unmanaged leftovers.
- `RAMENDR_SANITY_FULL_WIPE_ON_STUCK_VRG=0` disables the narrow VRG workaround
  (enabled by default).
- `RAMENDR_SANITY_ALLOW_FULL_WIPE=1` opts into generic workload-gone recovery
  without requiring the #2370 signature (disabled by default). It still requires
  VRG ownership proof and never authorizes namespace-wide deletion.
- `RAMENDR_SANITY_STUCK_PVC_FALLBACK=0` disables classified stuck-PVC deletion.

The preservation switch overrides all other controls. Disabling only the VRG
workaround still permits classified stuck-PVC deletion and any explicitly enabled
generic scoped recovery.

### PVCs left on the failed-over-from cluster (ODF known issue)

Some PVCs can remain on the primary cluster after a failover and block the next DR
action (`oc delete pvc <name> -n gitops-vms` in the ODF documentation). Add
`--cleanup-stuck-pvcs` to `--skip-pvcs` to delete them:

- claims already stuck in `Terminating` **that are no longer members of a live
  `VolumeGroupReplication`**, and
- DR group claims (`ramendr.openshift.io/consistency-group` label) whose
  `VolumeGroupReplication` no longer exists and that no pod mounts.

A `Terminating` claim that still belongs to a live VGR is mid-demotion, not stuck,
and is never selected. Targeted cleanup retains the classified UID/resourceVersion
and uses server-side preconditions on deletion and finalizer removal. Replacement
claims and changed classifications require reclassification; name reuse does not
extend the original permission. Pod use and live VGR membership are rechecked
before mutation. The authenticated API proxy uses a private Unix socket that is
closed when targeted cleanup ends.

Ramen/CDI finalizers are cleared when needed. The script never touches claims that
a pod still mounts, or live members of an existing `VolumeGroupReplication`; do not
run this while a demotion is still settling.

```bash
# in-flight failover/relocate cleanup (workload only, storage preserved)
./scripts/cleanup-gitops-vms-non-primary.sh --yes --skip-pvcs

# same, plus delete PVCs left stuck by a completed failover
./scripts/cleanup-gitops-vms-non-primary.sh --yes --skip-pvcs --cleanup-stuck-pvcs

# full wipe after the DR action is complete (VMs + DataVolumes + all PVCs + PVs)
./scripts/cleanup-gitops-vms-non-primary.sh --yes
```

---

## Optional / debugging

| Task | Command |
|------|---------|
| Cleanup only (interactive, full wipe) | `./scripts/cleanup-gitops-vms-non-primary.sh` |
| Cleanup only (automation, full wipe) | `./scripts/cleanup-gitops-vms-non-primary.sh --yes` |
| Cleanup during failover/relocate | `./scripts/cleanup-gitops-vms-non-primary.sh --yes --skip-pvcs` |
| Cleanup stuck PVCs after failover | `./scripts/cleanup-gitops-vms-non-primary.sh --yes --skip-pvcs --cleanup-stuck-pvcs` |
| Data check only | `./scripts/dr-validation/check-after-dr.sh` |
| Writer status (schema present) | `./scripts/dr-validation/status.sh` |
| OLTP recording (audit fresh) | `./scripts/dr-validation/status-hammerdb.sh` |
| Start HammerDB writers | `./scripts/dr-validation/start-hammerdb-load-incluster.sh` |
| Stop HammerDB writers | `./scripts/dr-validation/stop-hammerdb-load-incluster.sh` |

---

## Jira evidence

- Attach terminal output from `post-dr-automation.sh`, or
- Folder `.work/dr-validation-logs/checks/<timestamp>/` (created by step 3 inside the script)
- Paste into **your** test ticket manually (no automatic Jira integration)

---

## Checklist

- [ ] Redeploy done; HammerDB schema present (writers stopped until sanity / start-load)
- [ ] Sanity started OLTP after Healthy (or ran `start-hammerdb-load-incluster.sh`)
- [ ] DR completed in UI; cleanup message shown
- [ ] Ran `./scripts/dr-validation/post-dr-automation.sh` → **PASS**
- [ ] Attached output or report folder to ticket if needed
