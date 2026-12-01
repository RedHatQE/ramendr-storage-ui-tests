# Jira Test Result reporting

Automated reporting of PASS/FAIL outcomes for a small, fixed set of Ramen DR
scenarios to Jira (`VIRTDR` project, `Test Result` issue type), from the
sanity and smoke UI test suites.

The design is deliberately minimal for the current scale (three known
scenarios, two outcomes): a thin write-only Jira client, a static
scenario -> Jira Test Case key map, and one shared "report this scenario
outcome" function used from both sanity and smoke. There is no schema
discovery, no generic marker framework, no parent re-validation, and no
post-write verification -- the project id, issue type id, and transition
ids are already known and hardcoded in `jira_config.py`.

## Reporting is opt-in

**An ordinary `pytest` run makes zero Jira calls and needs zero
credentials.** `JIRA_REPORT_RESULTS` defaults to `false`. Set it (plus real
credentials) explicitly to report for real, e.g. in CI:

For local development, copy [`.env.example`](../.env.example) to `.env` and
fill in the reporting values. Pytest and the manual result CLI load that file;
exported environment variables still take precedence. `.env` is only for this
repository's pytest/reporting code, not Cursor MCP credentials.

After the VIRTDR migration, update or remove any retained
`JIRA_PROJECT_KEY=RHELTEST` shell or CI override. The reporter verifies that
the configured result project matches the mapped parent Test Case project and
rejects a mismatch before creating a Jira issue.

```bash
export JIRA_REPORT_RESULTS=true
export JIRA_BASE_URL="https://redhat.atlassian.net"
export JIRA_EMAIL="<red-hat-email>"
export JIRA_API_TOKEN="<token>"
```

`JIRA_REPORT_DRY_RUN` defaults to `true` whenever reporting is enabled, so
turning reporting on still makes zero Jira calls until you also set
`JIRA_REPORT_DRY_RUN=false`. Credentials are only required for that last,
real-write combination (`report_results=true` **and** `dry_run=false`).

| `JIRA_REPORT_RESULTS` | `JIRA_REPORT_DRY_RUN` | Behavior |
| --- | --- | --- |
| `false` (default) | n/a | Zero Jira calls; no credentials needed. |
| `true` | `true` (default) | Zero Jira calls (dry run); no credentials needed. |
| `true` | `false` | Real create + transition + parent label add; credentials required, fails fast if missing. |

## What exists

- **`reporting/jira_client.py`** -- a thin Jira Cloud REST API v3 client
  with three write operations: `create_issue(fields)`,
  `transition_issue(issue_key, transition_id)`, and `add_label(case_key, label)`. No discovery/GET/search
  machinery. Write errors are never retried automatically: a clear HTTP
  error raises `JiraWriteError` with a sanitized message (only Jira's
  structured `errorMessages`/`errors`, truncated, never the raw body or
  credentials); a network error/timeout during a POST raises
  `JiraAmbiguousWriteError` (outcome unknown -- do not blindly retry).
- **`reporting/jira_config.py`** -- `reporting_config_from_env()` reads the
  env vars below (including the known project/issue-type/transition ids)
  into a `JiraReportingConfig` (non-credential, safe to log/print).
- **`reporting/jira_models.py`** -- `TestOutcome` (`PASS`/`FAIL`/`BLOCKED`)
  and `TestResultExecution`, the small dataclass describing one scenario
  execution to report.
- **`reporting/jira_test_cases.py`** -- `RAMENDR_JIRA_TEST_CASES`, the
  static, approved-only scenario-id -> Jira Test Case key map:

  ```python
  RAMENDR_JIRA_TEST_CASES = {
      "failover_primary_to_secondary": "VIRTDR-392",
      "relocate_secondary_to_primary": "VIRTDR-389",
      "deployment_smoke_validation": "VIRTDR-391",
  }
  ```

  `resolve_test_case_key()` raises `KeyError` (never guesses) for any
  scenario id not in this map. Adding a new mapping is a one-line,
  reviewed change here.
- **`reporting/jira_results.py`** -- the core reporting logic:
  - `build_jira_client(config)` -- returns `None` immediately unless a real
    write is about to happen (`report_results=True and dry_run=False`); only
    then does it build a client (and require credentials).
  - `build_test_result_fields()` / `build_description_adf()` -- the create
    payload and a short, fact-only description (scenario, test function,
    run id, executed-at, duration, OCP/ODF versions, all cluster versions,
    outcome, failure summary).
  - `report_test_result(execution, client, config)` -- the three safety
    gates (`report_results`, `dry_run`, then a real `create_issue` ->
    `transition_issue`) for one execution.
  - **`report_scenario_outcome(...)`** -- the single shared entry point
    used by both sanity and smoke: resolves the Test Case key, builds the
    `TestResultExecution`, calls `report_test_result()`, and logs the
    outcome. A reporting failure (bad scenario id, Jira error) is logged
    and swallowed by default; pass `raise_on_error=True` to propagate it
    instead (used for PASS results under `JIRA_REPORT_STRICT`).
  - `JiraScenarioReporter` / `jira_test_case_result()` -- a small
    context-manager/manual-start-close wrapper around
    `report_scenario_outcome()` for a single scenario boundary (used by
    sanity).
  - `get_session_run_id(config)` -- `$JIRA_RUN_ID` if set, otherwise one
    fresh id memoized for the life of the pytest process
    (`functools.lru_cache`), so sanity and smoke share one run id per
    invocation.
- **`reporting/pytest_jira_plugin.py`** -- the `jira_aggregate_test_case`
  pytest marker: one Jira Test Result shared by every test carrying the
  same `scenario_id`, reported once at `pytest_sessionfinish` via
  `report_scenario_outcome()` (used by smoke -- see below).

## Sanity wiring

`tests/ui/sanity/test_sanity.py::test_sanity_disaster_recovery_ui` reports
two independent scenarios -- `failover_primary_to_secondary`
(VIRTDR-392) and `relocate_secondary_to_primary` (VIRTDR-389) -- via
`jira_test_case_result()`:

```python
with jira_test_case_result(
    "failover_primary_to_secondary",
    scenario="Failover primary to secondary",
    run_id=run_id, client=jira_client, config=jira_config,
):
    ...  # the whole scenario
```

- The block completing normally reports **PASS**; raising reports **FAIL**
  (using the exception as the failure summary) and always re-raises the
  original exception unmodified.
- PASS and FAIL results require a real DR action to have been initiated.
  Both adaptive/resume and force-full flows track an initiation flag.
  The initiation flag is set immediately after the Initiate click succeeds,
  before waiting for the popup to close. A popup-close failure therefore reports
  FAIL; failures before a successful click can only report optional BLOCKED.
- `JIRA_REPORT_BLOCKED=false` is the default: precondition failures create
  no result. Set it to `true` (alongside `JIRA_REPORT_RESULTS=true`) to
  report **BLOCKED** for the affected scenario before initiation. Dialog,
  baseline, initial state, and startup preconditions are included. Startup
  failures are attributed only when read-only DRPC state establishes the next
  scenario; unavailable or ambiguous state suppresses scenario-specific reporting.
  Both ordinary exceptions and `pytest.fail()` are handled; skips and interrupts
  are excluded. Resuming after failover attributes validation/precondition failures
  to relocate; phases already completed on resume are never marked PASS/FAIL.
  BLOCKED reporting preserves the original exception even in strict mode.
- Each reporter reports at most once (a second close is a no-op), so an
  outer safety-net handler can never double-report a boundary that already
  closed.

Resuming into an already-completed phase never fabricates a result for the
phase it's resuming past -- see
`tests/reporting/test_sanity_jira_wiring.py` for the full fresh/resume/
failure matrix.

## Smoke wiring

`tests/ui/smoke/test_smoke.py` reports one aggregated Jira Test Result --
`deployment_smoke_validation` / **VIRTDR-391** -- per invocation, via the
`@pytest.mark.jira_aggregate_test_case("deployment_smoke_validation", ...)`
marker on each applicable test:

```python
@_jira_deployment_smoke
def test_argocd_apps_synced_healthy(self, hub_kubeconfig):
    ...  # no Jira code in the test body at all
```

- Skipped tests and setup-phase (fixture) failures are never counted --
  same "never fabricate a result for something that didn't really run"
  rule as sanity. If every constituent test is skipped, nothing is
  reported.
- A teardown-phase failure is only counted when that same node id's own
  `"call"` phase already passed (cleanup for a check that actually ran and
  passed); it flips that one test's contribution to FAIL. Every other
  teardown outcome is ignored.
- At `pytest_sessionfinish`, the scenario reports exactly once: PASS if
  every counted test passed, FAIL (naming every failing node id) otherwise
  -- never one result per failing test.
- `pytest_collection_modifyitems` builds (or fails fast on) the Jira client
  once per session if any collected item carries the marker, so missing
  credentials are reported before any test runs, not buried in one test's
  result.

## Environment variables

```bash
JIRA_REPORT_RESULTS=false   # default: opt-in; set true to report at all
JIRA_REPORT_DRY_RUN=true    # default when reporting is enabled: no writes
JIRA_REPORT_STRICT=false    # raise (fail the test) if a PASS result fails to report
JIRA_REPORT_BLOCKED=false   # opt-in BLOCKED results for sanity precondition failures

JIRA_BASE_URL=
JIRA_PROJECT_KEY=VIRTDR
JIRA_EMAIL=
JIRA_API_TOKEN=

JIRA_TEST_RESULT_ISSUE_TYPE_ID=10272
JIRA_COMPOSE_VERSION_FIELD_ID=customfield_11500
# Jira site-specific; leave unset until the OCP Version field is created.
JIRA_OCP_VERSION_FIELD_ID=

JIRA_PASS_TRANSITION_ID=3
JIRA_FAIL_TRANSITION_ID=4
JIRA_BLOCKED_TRANSITION_ID=5

RAMENDR_COMPOSE_VERSION=    # optional; omitted from the payload if unset
RAMENDR_OCP_VERSION=        # optional; override selected OCP version
RAMENDR_ODF_VERSION=        # optional; override selected ODF version
RAMENDR_ODF_CSV_PREFIX=     # optional; one explicit CSV name prefix, NO default
RAMENDR_EXPECTED_OCP_VERSION= # optional; compare against detected workload OCP
JIRA_RUN_ID=                # optional; otherwise one id is generated per pytest process
```

Compose Version is never fabricated: `customfield_11500` is only sent when
`RAMENDR_COMPOSE_VERSION` is set.

## Cluster versions and dashboard filters

`reporting/versions.py` captures one immutable snapshot per pytest session,
before fixtures/tests can initiate DR. The reporter's client setup also captures
it for direct sanity use. Reporting disabled makes no discovery calls.
All detection uses `utils.oc.run_oc` with the hub, primary and secondary
kubeconfigs from `config.settings`, with a 15-second timeout per query.
The three cluster roles are read concurrently; all reads finish before the
snapshot is returned and any DR action can start. Queries within one role
remain sequential.
No TLS settings or kubeconfigs are changed.

- OCP: `oc get clusterversion version -o json`, choosing the Completed
  readable history entry with the newest `startedTime`; Partial entries and
  malformed entries are ignored individually. An entry needs a nonblank version
  and a valid timestamp with a timezone. If none qualify, OCP is `unknown`.
- ODF: `oc get csv -A -o json`, only when `RAMENDR_ODF_CSV_PREFIX` is set.
  Match `metadata.name.startswith(prefix)` and require exactly one CSV in
  `Succeeded` phase; read its full `spec.version`. Missing or ambiguous
  matches use `unknown`. There is no built-in operator name or prefix.
  No matching CSV is logged at INFO (normal on a hub that runs only the
  multicluster orchestrator); ambiguous matches and failed reads log warnings.
- Workload host: query running, non-deleting VM instances in `gitops-vms`
  on both managed clusters. Both reads must succeed and exactly one cluster
  must have running VMIs. Otherwise the host and selected versions are
  `unknown`; primary is never assumed. This matches the current VM workload.
- `RAMENDR_OCP_VERSION` and `RAMENDR_ODF_VERSION` independently override
  selected values. Observed hub/primary/secondary values stay in the description.
- Failed reads never fail tests. No version is guessed or defaulted.
  With no CSV prefix and no ODF override, the result carries `odf-unknown`.

Every Test Result carries `ramen-dr`, `automation`, `backend-odf`, and
`ocp-<x.y.z>` / `odf-<x.y.z>` (or `ocp-unknown` / `odf-unknown`). Labels
remove prerelease/build suffixes; full versions appear in the description,
alongside the starting host and all three observed cluster versions. The
summary contains `OCP <v> | ODF <v>` and is capped at 255 characters. Long
scenario/compose segments are shortened to preserve the version prefix and
complete run ID. If the prefix and run ID alone cannot fit, reporting returns
an error rather than silently dropping the correlation ID.

Different observed OCP versions across hub/primary/secondary, or different ODF
versions between primary and secondary, including known-versus-unknown values,
add `version-mismatch` and produce a warning. Hub ODF is still described, but is
excluded from comparison because its orchestrator may not have the managed
clusters' ODF CSV. Optional `RAMENDR_EXPECTED_OCP_VERSION` is compared to the
detected starting workload OCP version as normalized x.y.z, before overrides;
prerelease/build suffixes do not affect that expectation. A difference (including unknown)
also adds `version-mismatch` and logs expected and observed versions.

Use labels directly in JQL, without a custom field:

```jql
project = VIRTDR AND issuetype = "Test Result"
AND labels = "ocp-4.22.19" AND labels = "odf-4.22.1"
AND labels = "backend-odf"
```

`JIRA_OCP_VERSION_FIELD_ID` remains optional and unchanged: if configured,
the selected full OCP version is also written to that field. Compose Version
is still sent only when explicitly supplied.

## Parent Test Case execution marker

After creating a result and successfully transitioning it to PASS or FAIL,
add `tp-executed-ocp-<x.y.z>` to its parent Test Case. The marker uses the
same normalized OCP version as the result. BLOCKED, unknown/non-normalizable
OCP versions, failed creates, and failed transitions never mark the parent.
The single PUT uses Jira's additive operation, preserving existing labels:

```json
{"update": {"labels": [{"add": "tp-executed-ocp-4.22.19"}]}}
```

A failed label update only logs a warning naming the case and label; it
never fails the test, even in strict mode, and is never retried. Dry-run
logs this intended update after the hypothetical successful create and
transition without sending any Jira request.

Live CSV verification for ODF and Dell PowerStore is deferred until cluster
access is confirmed. Query read-only, show the DR/ODF CSV names and versions,
propose the ODF CSV, and wait for the user's choice before setting the prefix.
The current automation labels its backend `backend-odf`; PowerStore backend
detection is deferred.

## Manual tech-preview results

`reporting/tp_cases.py` contains the approved scope: 19 P1 cases (16 manual
Dell PowerStore cases and the three automated cases) and 48 P2 cases. It is
independent of `jira_test_cases.py`; automation coverage remains limited to
VIRTDR-391, VIRTDR-392, and VIRTDR-389. The recorder accepts any listed P1/P2
case and rejects keys outside that scope.

The CLI uses the same result summary, version labels, optional custom fields,
and ADF description as automation. It replaces `automation` with `manual`
and sets the requested `backend-dell-powerstore` or `backend-odf` label.
`ramen-dr` stays present. Bug keys and notes are included in the description.

```bash
# Dry-run PASS, with explicit full versions (illustrative values).
python -m reporting.record_result --case VIRTDR-416 --outcome PASS \
  --backend dell-powerstore --ocp 4.22.19 --odf 4.22.1

# Dry-run BLOCKED; no parent execution marker is planned.
python -m reporting.record_result --case VIRTDR-421 --outcome BLOCKED \
  --backend dell-powerstore --ocp 4.22.19 --odf 4.22.1 \
  --note "Storage prerequisite unavailable"

# Read-only version discovery using the configured clusters.
python -m reporting.record_result --case VIRTDR-416 --outcome PASS \
  --backend dell-powerstore --from-cluster
```

Supply **both** `--ocp` and `--odf`, or `--from-cluster`; the two modes are
mutually exclusive. Explicit mode never reads clusters and never substitutes
environment versions for missing arguments. Versions must contain a complete
x.y.z, optionally with prerelease/build suffixes. Cluster mode uses the shared
detector and its explicit override rules; it rejects unreadable/unknown versions
before attempting any Jira write. Detecting ODF needs a configured CSV prefix,
unless `RAMENDR_ODF_VERSION` overrides it. An identifiable starting workload host
is needed for each version without an override. With both environment overrides,
an unknown host is accepted and remains unknown in the description. No Dell
operator CSV or cluster layout is guessed. With explicit versions, unobserved
cluster versions and workload host remain `unknown` in the description.

FAIL and BLOCKED require a nonblank `--bug KEY` or `--note TEXT`. PASS may
also carry either. Backend and outcome are required; no backend/version defaults
are supplied by the CLI.

**Dry-run is always the CLI default**, even if ambient
`JIRA_REPORT_RESULTS=true` and `JIRA_REPORT_DRY_RUN=false`. It prints JSON with
the proposed create payload, transition, and conditional parent label update.
Only appending `--write` requests real writes; exported Jira credentials are
then required. The standalone CLI loads the repository `.env` in `main()` using
`config.env_file.load_env_file`; exported environment variables always take
priority. Set `RAMENDR_ENV_FILE` to an alternate file for CI or isolated tests.
Loading `.env` never enables writes without `--write`.
The pytest reporting flags do not override the CLI's `--write` gate.

PASS/FAIL use the same parent execution-marker implementation as automation.
BLOCKED never marks a parent. Successful real writes print the created issue key
and `execution_label_added`; a failed marker update logs a warning and prints
`false`, without retrying or failing the recorded result. A create/transition
failure exits nonzero; transition errors include the already-created issue key.

To show manual and automated runs together, use a base dashboard filter that
includes both execution labels:

```jql
project = VIRTDR AND issuetype = "Test Result"
AND labels = "ramen-dr" AND labels in ("manual", "automation")
```

Add the same OCP/ODF version and backend label filters to this base as needed.
A filter requiring `automation` or `backend-odf` alone excludes manual PowerStore
results. The code does not create or modify Jira dashboards or filters.

## Security

- Credentials come only from `JIRA_EMAIL` / `JIRA_API_TOKEN` env vars --
  never pass them as CLI args, never commit them.
- The client never logs or raises the token, email, or `Authorization`
  header -- including inside sanitized error messages.

## Tests

```bash
python -m pytest tests/reporting tests/utils -v
python -m pytest tests/ui/sanity --collect-only
```

The `reporting-tests` GitHub Actions workflow runs this suite on pull requests
and pushes to `main`, with Jira credentials cleared and reporting disabled.
It also collects the DR UI sanity suite without running cluster workflows;
Tekton continues to run the actual UI sanity tests against deployed clusters.

All Jira interaction is mocked (a fake client); no test contacts a real
Jira instance. Coverage is focused on the contract that actually matters at
this scale:

- `reporting/jira_test_cases.py`'s exact approved mapping (3 scenarios).
- `jira_client.py`'s create/transition happy path and error handling
  (401/403/400, credential-leak prevention, truncation, no retry).
- `versions.py`: mocked cluster snapshots, newest Completed OCP history,
  explicit CSV prefix, missing/ambiguous operators, overrides, mismatch,
  unreachable clusters, workload host selection, and capture before DR.
- Execution marker: PASS/FAIL, BLOCKED, unknown, create/transition/update
  failure, additive PUT, no retry, and dry-run preview.
- `report_test_result()`'s safety gates and `report_scenario_outcome()`'s
  shared policy (resolve key, build execution, log, swallow-or-raise).
- `JiraScenarioReporter` (sanity): PASS/FAIL, strict mode, double-close,
  disabled/dry-run, independent two-scenario reporting.
- `pytest_jira_plugin` (smoke aggregate): skip/setup/teardown accounting,
  one-PASS/one-FAIL-naming-every-failure, missing-credentials fail-fast.
- `tests/reporting/test_sanity_jira_wiring.py`: the real
  `test_sanity_disaster_recovery_ui` method with every DR/Playwright/`oc`
  dependency faked, covering fresh run, resume after failover, resume
  after relocate, independent failure attribution, and -- the one rule
  both flows share -- no Jira result for a failure before the DR action is
  actually initiated.
