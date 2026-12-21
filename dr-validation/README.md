# RamenDR data validation

Default mode (`DR_VALIDATION_MODE=hammerdb`) runs **HammerDB TPC-C** on **every edge VM**
in `gitops-vms` (2× Linux PostgreSQL + 2× Windows SQL Server by default). Set
`DR_VALIDATION_HAMMERDB_ALL_VMS=0` and `DR_VALIDATION_HAMMERDB_VM` to restore the legacy
single-VM install (`rhel9-node-001`). Use `DR_VALIDATION_HAMMERDB_VMS` for an explicit
comma-separated name list.

Set `DR_VALIDATION_MODE=timestamp` to use the original per-VM timestamp writer
(described below).

## HammerDB workflow (default)

1. **Deploy environment** — `./scripts/redeploy.sh` installs PostgreSQL/SQL Server and
   builds the TPC-C **schema** on all edge VMs (unless `SKIP_DR_VALIDATION=1`). Autopilot
   and the audit writer stay **stopped and not enabled at boot**. Smoke checks that the
   databases exist (`status-hammerdb.sh --schema-only`). Redeploy does **not** save a DR
   baseline and does **not** start OLTP.
2. **Before DR (sanity)** — after `gitops-vm-protection` is Healthy, sanity starts
   autopilot + audit on every VM (`systemctl enable --now` / Windows AtStartup so both
   resume after failover reboot), polls until the audit is fresh and two snapshots
   show TPC-C growth on every VM (PostgreSQL: orders/history/order_line;
   SQL Server: orders/history), then captures a fresh baseline immediately before
   each Initiate (failover and relocate). For manual DR:
   `./scripts/dr-validation/start-hammerdb-load-incluster.sh`, then
   `./scripts/dr-validation/status-hammerdb.sh` (fresh audit on every VM), then
   `./scripts/dr-validation/save-db-baseline-snapshot.sh`.
3. **Run DR** — failover / relocate on DRPC `gitops-vm-protection` (writers stay running
   during the DR window).
4. **After DR** — sanity or `./scripts/dr-validation/post-dr-automation.sh` validates
   TPC-C table data on all supported platforms (PostgreSQL on Linux, SQL Server on Windows).
   Sanity **stops** the writers on teardown (pass, fail, or skip after start). Manual:
   `./scripts/dr-validation/stop-hammerdb-load-incluster.sh` (Linux `systemctl disable`
   and Windows drop the AtStartup trigger so a reboot does not resume OLTP).

HammerDB mode uses a fixed pre-DR baseline at `.work/dr-validation-db/auto/latest`.
`start-snapshot-daemon.sh` only seeds it if missing; it does not start a rolling
HammerDB daemon. After an authorized database rebuild, capture a new baseline
before any manual DR comparison. Sanity refreshes it immediately before Initiate.
The baseline collector normally refreshes audit services on its selected targets;
set `DR_VALIDATION_SKIP_AUDIT_REFRESH=1` for collection without service restarts.

On Linux, the installer uses the separate `ramendr-dr-hammerdb-build.service`
unit to run `ramendr-hammerdb-autopilot --build-only` and exit without starting
OLTP. The continuous workload unit remains flagless. The wrapper verifies an
existing schema before building and restores a missing completion marker when
the schema is complete. It refuses to rebuild an incomplete, nonempty or
unverifiable database; rerun the installer for an intentional database rebuild.
Verification failures and invalid settings preserve an existing marker.
Generated Tcl uses environment credentials and attempts to disable the jobs
repository when those HammerDB internals are available.
The wrapper rejects invalid warehouse/VU counts and verifies the populated tables
and all five procedures before recording completion. `new_order` must exist but
need not grow: delivery transactions drain this queue.
Installer and wrapper share `DR_VALIDATION_HAMMERDB_STATE_DIR`, defaulting to
`${DR_VALIDATION_DATA_ROOT:-/var/lib/ramendr-dr-validation}/hammerdb`.

Do **not** `TRUNCATE`/`DELETE` TPC-C tables to reclaim space: post-DR compare treats
row-count drops as data loss, and live TPC-C needs FK-consistent rows.

A **PASS** means audit sequence continuity, no TPC-C row-count regression vs baseline
on any supported platform (PostgreSQL or SQL Server),
and RPO within a verified DRPC-referenced DRPolicy `schedulingInterval` or an
explicit `DR_VALIDATION_MAX_RPO_SECONDS` override. Missing policy references and
unreadable intervals return **INCONCLUSIVE (exit 2)**, with provenance in
`rpo-threshold.json` and the summary. The numeric fallback is diagnostic only and
cannot authorize PASS.

| Path | Purpose |
|------|---------|
| `hammerdb/install-on-vm.sh` | PostgreSQL + TPC-C schema on Linux (writers left stopped) |
| `hammerdb/install-on-vm-windows.ps1` | SQL Server + TPC-C schema on Windows (tasks registered, stopped) |
| `ramendr_dr_validation/db_audit.py` | Continuous audit inserts (started for sanity / manual DR) |
| `ramendr_dr_validation/db_snapshot.py` | Export DB snapshot JSON |
| `ramendr_dr_validation/db_validator.py` | Gap/RPO/TPC-C validation |
| `scripts/dr-validation/install-hammerdb-incluster.sh` | In-cluster SSH install job |
| `scripts/dr-validation/start-hammerdb-load-incluster.sh` | Start autopilot + audit; enable at boot for the DR window |
| `scripts/dr-validation/stop-hammerdb-load-incluster.sh` | Stop writers; Linux disable on boot |
| `scripts/dr-validation/status-hammerdb.sh` | OLTP recording check (audit freshness) |
| `scripts/dr-validation/status-hammerdb.sh --schema-only` | Schema-present check (no audit required) |
| `scripts/dr-validation/collect-db-snapshot-incluster.sh` | In-cluster snapshot collect |
| `scripts/dr-validation/save-db-baseline-snapshot.sh` | Capture pre-DR DB baseline (updates `auto/latest`) |
| `scripts/dr-validation/check-after-dr-hammerdb.sh` | Post-DR HammerDB validation |

Windows VMs receive **SQL Server 2022 Express** (via staged `SQLEXPR_x64_ENU.exe` from
`download.microsoft.com`; override with `DR_VALIDATION_SQL_SSEI_URL`) and **HammerDB**
`HammerDB-5.0-Prod-Win.tar.gz`. The old `SQL2022-SSEI-Expr.exe` CDN path 404s, and the
former Express fwlink now redirects to SQL 2025 — do not use those. The in-cluster
install Job stages installers on the utility container and copies them over SSH — no winget,
choco, or golden-image changes required. In-cluster HammerDB Jobs use **password SSH only**
(no `ssh-privatekey` mount): Linux `cloud-user` from Vault `secret/global/cloud-init`
(userData `password`), Windows `Administrator` from Vault `secret/global/windows-admin`.
Env overrides: `DR_VALIDATION_SSH_PASSWORD`, `DR_VALIDATION_WINDOWS_SSH_PASSWORD`.
`VALUES_SECRET` is a fallback when Vault is unreachable. `mssql-hammerdb` in
`VALUES_SECRET` (`sa_password`, `user`, `password`) for Windows SQL install credentials,
or set `DR_VALIDATION_MSSQL_*`. See
[`examples/values-secret-v2-windows.fragment.yaml`](examples/values-secret-v2-windows.fragment.yaml).

Table reference: [`DATABASE-SCHEMA.md`](DATABASE-SCHEMA.md).

### Dual-disk layout (one `tpcc` database)

Each edge VM has an OS disk plus a DR-protected `{vm-name}-data` block volume. HammerDB
install prepares the data disk and keeps **one** logical database while splitting storage:

| Platform | Data disk | TPC-C tables (HammerDB) | Audit table (`dr_validation_audit`) |
|----------|-----------|-------------------------|-------------------------------------|
| Linux (PostgreSQL) | XFS at `/mnt/ramendr-data`; `PGDATA` there | Default tablespace on data disk | `ramendr_os` tablespace on OS disk |
| Windows (SQL Server) | NTFS `D:` (`RAMENDR-DATA`) | `PRIMARY` filegroup on `D:\MSSQL` | `ramendr_os` filegroup on OS disk |

DB snapshots include a `storage` section with `dual_disk: true` when the split layout
is detected. Override mount/drive via `DR_VALIDATION_DATA_DISK_MOUNT` /
`DR_VALIDATION_DATA_DISK_DRIVE` if needed.

### In-cluster utility container (amd64)

DR validation Jobs (`install-hammerdb-incluster.sh`, `collect-db-snapshot-incluster.sh`,
`start-hammerdb-load-incluster.sh`, `stop-hammerdb-load-incluster.sh`, etc.) use
`DR_VALIDATION_UTILITY_CONTAINER_IMAGE` from `scripts/dr-validation/lib.sh`.
The default is the semver tag **`quay.io/validatedpatterns/utility-container:v1.0.5`** (amd64).

This test harness targets **amd64** hub and spoke workers (AWS `openshift-install` in
`eu-north-1` / `eu-central-1` / `eu-west-1`). Do not schedule these Jobs on arm64 nodes
unless you override the image to a multi-arch tag or add explicit `nodeSelector` for
`kubernetes.io/arch: amd64`.

---

## Legacy timestamp mode (`DR_VALIDATION_MODE=timestamp`)

Validates that data on DR-protected VM disks stays continuous across failover by appending
sequence + UTC timestamp records to a log on each edge VM, then checking for gaps after DR.

## Log format

Each line is CSV (no header):

```text
<seq>,<iso8601-utc>,<hostname>,<pid>
```

Example:

```text
42,2026-05-17T14:03:01.123Z,edgenode-0,1842
```

The log lives on the VM root disk (`/var/lib/ramendr-dr-validation/timestamps.log`), which is
replicated with the protected KubeVirt workload.

## Workflow

1. **Deploy environment** — `./scripts/redeploy.sh` (four edge VMs in `gitops-vms`: 2 Linux + 1 Windows Server 2022 + 1 Windows Server 2025).
   Add `privatevm-credentials` (Quay robot) and `windows-admin` (`password` for local
   `Administrator` SSH on pre-configured Windows images) to `~/values-secret.yaml`.
   When redeploy finishes, it **automatically** waits for VMs, installs timestamp writers on
   each edge VM, verifies recording, and saves the first baseline snapshot
   (unless `SKIP_DR_VALIDATION=1`).
   Edge VMs need **cloud-init** from Vault: keep `disableExternalSecrets: false` in
   `overrides/values-egv-dr.yaml`, and include `ssh_pwauth: true` in `~/values-secret.yaml`
   `cloud-init` userData (see `examples/cloud-init-fragment.yaml`).
3. **Automatic baseline** — a daemon saves logs every 5 minutes to
   `.work/dr-validation-logs/auto/latest` (started by redeploy).
4. **Run DR** — failover / relocate / failback via console (DRPC `gitops-vm-protection`).
5. **After DR (one command)**:

   ```bash
   ./scripts/dr-validation/check-after-dr.sh
   ```

A **PASS** means no missing sequence numbers, no parse errors, and no RPO threshold breach.
Sequence gaps imply lost writes (RPO breach); the checker estimates an upper bound as
`gap * interval` seconds and fails when that estimate is greater than the DRPolicy
`schedulingInterval` (read from the DRPC's referenced policy; `5m-vm` commonly uses
`300` seconds / 5 minutes).
Set `DR_VALIDATION_MAX_RPO_SECONDS` only to override the policy-derived threshold.
When policy lookup fails, `DR_VALIDATION_MAX_RPO_FALLBACK_SECONDS` defaults to 300
for diagnostic provenance; the wrapper returns INCONCLUSIVE (exit 2), not PASS.
The DRPolicy must come from the DRPC reference; a configured default policy does
not establish the applicable threshold.

## Components

| Path | Purpose |
|------|---------|
| `ramendr_dr_validation/writer.py` | Append-only writer (systemd or manual) |
| `ramendr_dr_validation/validator.py` | Gap detection and optional before/after compare |
| `systemd/ramendr-dr-writer.service` | Run writer on boot |
| `examples/cloud-init-fragment.yaml` | Optional Vault `cloud-init` merge |
| `scripts/dr-validation/bootstrap.sh` | Wait for VMs, install writers, verify (also run by redeploy) |
| `scripts/dr-validation/*.sh` | Install, collect, validate, status |

## Environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `SSH_USER` | `cloud-user` | Linux VM SSH user (HammerDB / writer install); Windows guests use OpenSSH on port 22 |
| `DR_VALIDATION_EXPECTED_VMS` | `4` | Full fleet in gitops-vms for post-DR automation |
| `DR_VALIDATION_BOOTSTRAP_VM_COUNT` | `2` | Running Linux VMs required before HammerDB bootstrap |
| `DR_VALIDATION_BOOTSTRAP_VM_PATTERN` | `rhel` | Regular expression matched against bootstrap VM / SSH endpoint names during bootstrap wait |
| `DR_VALIDATION_UTILITY_CONTAINER_IMAGE` | `v1.0.5` in `lib.sh` | Utility container for in-cluster SSH Jobs; **amd64 only** on default AWS workers |
| `SSH_IDENTITY_FILE` | `~/.ssh/id_rsa` | Private key for direct/laptop SSH (`install-writer.sh`, non-in-cluster collect) |
| `DR_VALIDATION_SSH_PASSWORD` | (from Vault) | Password for in-cluster install/collect Jobs (private keys are not copied to spokes) |
| `DR_VALIDATION_INCLUSTER_COLLECT` | `1` | Use in-cluster collect Job (password required on spoke) |
| `DR_VALIDATION_STATUS_MAX_AGE_SEC` | `300` | Max audit age for `status-hammerdb.sh` freshness check (not used with `--schema-only`) |
| `DR_VALIDATION_LOG_PATH` | `/var/lib/ramendr-dr-validation/timestamps.log` | Log on VM |
| `DR_VALIDATION_INTERVAL` | `10.0` | Seconds between records |
| `DR_VALIDATION_MAX_RPO_SECONDS` | DRPolicy `schedulingInterval` when available | Explicit RPO override; otherwise require verified DRPC policy lookup. Missing lookup returns INCONCLUSIVE (exit 2). |
| `DR_VALIDATION_MAX_RPO_FALLBACK_SECONDS` | `300` | Diagnostic threshold when policy lookup fails; never authorizes PASS. Provenance is written to `rpo-threshold.json`. |
| `RAMENDR_SANITY_MAX_RTO_SECONDS` | `1200` | UI sanity test: fail when measured failover/relocate RTO exceeds this limit |
| `RAMENDR_SANITY_RTO_WARN_SECONDS` | `900` | UI sanity test: log a warning when RTO exceeds this threshold (still below hard limit) |
| `DR_VALIDATION_SNAPSHOT_KEEP` | `1` | Auto-snapshot dirs to retain (latest only; `latest` symlink always points at current baseline) |
| `SKIP_DR_VALIDATION` | `0` | Set `1` in redeploy to skip automatic writer setup |
| `REQUIRE_DR_VALIDATION` | `0` | Set `1` to fail redeploy if writers are not recording |
| `HUB_INSTALL_DIR` | `~/git/hub-cluster-install` | Hub kubeconfig for DRPC lookup |
| `PRIMARY_INSTALL_DIR` / `SECONDARY_INSTALL_DIR` | `~/git/ocp-*-install` | Spoke kubeconfigs |

## Unit tests

```bash
python3 -m pytest tests/dr_validation -q
```

No cluster required for validator unit tests.
