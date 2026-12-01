"""Record one tech-preview manual result. Dry-run unless --write is supplied."""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import replace

from config.env_file import load_env_file
from reporting.jira_client import JiraClientError
from reporting.jira_config import reporting_config_from_env
from reporting.jira_models import TestOutcome, TestResultExecution
from reporting.jira_results import (
    JiraCredentialsUnavailableError,
    build_jira_client,
    execution_marker,
    get_session_run_id,
    report_test_result,
)
from reporting.tp_cases import TP_CASES
from reporting.versions import detect_versions, label_version


def _version(value: str) -> str:
    value = value.strip()
    if label_version(value) == "unknown":
        raise argparse.ArgumentTypeError(
            "version must contain x.y.z, optionally with a build/prerelease suffix"
        )
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True, choices=sorted(TP_CASES))
    parser.add_argument(
        "--outcome", required=True, choices=[o.value for o in TestOutcome]
    )
    parser.add_argument("--backend", required=True, choices=["dell-powerstore", "odf"])
    parser.add_argument("--ocp", type=_version)
    parser.add_argument("--odf", type=_version)
    parser.add_argument("--from-cluster", action="store_true")
    parser.add_argument("--bug")
    parser.add_argument("--note")
    parser.add_argument(
        "--write",
        action="store_true",
        help="create and transition the Jira result and mark the parent",
    )
    args = parser.parse_args(argv)
    if args.from_cluster:
        if args.ocp or args.odf:
            parser.error("--from-cluster cannot be combined with --ocp or --odf")
    elif not (args.ocp and args.odf):
        parser.error("provide both --ocp and --odf, or use --from-cluster")
    bug = (args.bug or "").strip() or None
    note = (args.note or "").strip() or None
    if bug and not re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", bug):
        parser.error("--bug must be a Jira issue key")
    if args.outcome in {"FAIL", "BLOCKED"} and not (bug or note):
        parser.error("FAIL and BLOCKED require --bug or --note")

    load_env_file()
    snapshot = detect_versions() if args.from_cluster else None
    ocp = snapshot.selected.ocp if snapshot else args.ocp
    odf = snapshot.selected.odf if snapshot else args.odf
    if any(label_version(v) == "unknown" for v in (ocp, odf)):
        parser.error(
            "both cluster versions must be readable: configure RAMENDR_ODF_CSV_PREFIX "
            "(or RAMENDR_ODF_VERSION) and identify a workload host for versions "
            "without overrides, or provide explicit --ocp and --odf instead"
        )

    try:
        # The CLI's --write is the only write gate; ambient pytest flags cannot enable writes.
        config = replace(
            reporting_config_from_env(), report_results=True, dry_run=not args.write
        )
        execution = TestResultExecution(
            test_case_key=args.case,
            scenario=f"Manual execution of {args.case}",
            outcome=TestOutcome(args.outcome),
            run_id=get_session_run_id(config),
            compose_version=config.compose_version,
            ocp_version=ocp,
            odf_version=odf,
            versions=snapshot,
            test_function="manual",
            execution_method="manual",
            backend=args.backend,
            bug=bug,
            note=note,
        )
        client = build_jira_client(config, capture_versions=False)
        result = report_test_result(execution, client=client, config=config)
    except (JiraClientError, JiraCredentialsUnavailableError, ValueError) as exc:
        parser.exit(1, f"Recording result failed: {exc}\n")
    output = {
        "dry_run": result.dry_run,
        "issue_key": result.issue_key,
        "execution_label_added": result.execution_label_added,
    }
    if result.dry_run:
        marker = execution_marker(execution)
        output.update(
            {
                "create": {"fields": result.fields},
                "transition": {
                    "transition": {"id": config.transition_id_for(execution.outcome)}
                },
                "parent_update_after_success": {
                    "issue_key": execution.test_case_key,
                    "body": {"update": {"labels": [{"add": marker}]}},
                }
                if marker
                else None,
            }
        )
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
