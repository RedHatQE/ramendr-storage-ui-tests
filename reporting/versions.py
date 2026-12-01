"""Best-effort version snapshot captured before tests can change DR placement."""

from __future__ import annotations

import functools
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone

from utils.oc import run_oc

logger = logging.getLogger(__name__)
UNKNOWN = "unknown"


def label_version(value: str | None) -> str:
    """Only a complete x.y.z may become a Jira version label."""
    match = re.fullmatch(
        r"(\d+\.\d+\.\d+)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", value or ""
    )
    return match.group(1) if match else UNKNOWN


@dataclass(frozen=True)
class ClusterVersions:
    ocp: str = UNKNOWN
    odf: str = UNKNOWN


@dataclass(frozen=True)
class VersionSnapshot:
    hub: ClusterVersions = ClusterVersions()
    primary: ClusterVersions = ClusterVersions()
    secondary: ClusterVersions = ClusterVersions()
    workload_cluster: str = UNKNOWN
    ocp_override: str | None = None
    odf_override: str | None = None
    expected_ocp: str | None = None

    @property
    def selected(self) -> ClusterVersions:
        detected = getattr(self, self.workload_cluster, ClusterVersions())
        return ClusterVersions(
            self.ocp_override or detected.ocp, self.odf_override or detected.odf
        )

    @property
    def mismatch(self) -> bool:
        clusters = (self.hub, self.primary, self.secondary)
        # The hub may run only the multicluster orchestrator, not the managed
        # clusters' ODF CSV. Keep its observation without comparing unlike roles.
        differs = len({c.ocp for c in clusters}) > 1 or (
            self.primary.odf != self.secondary.odf
        )
        # Compare expectation against observation, never against the override.
        observed = getattr(self, self.workload_cluster, ClusterVersions()).ocp
        expected = label_version(self.expected_ocp)
        expectation_differs = bool(self.expected_ocp) and (
            label_version(observed) != expected
            if expected != UNKNOWN
            else observed != self.expected_ocp
        )
        return differs or expectation_differs


def _read(args: list[str], kubeconfig: str, role: str, *, resource: str):
    try:
        data = json.loads(run_oc(args, kubeconfig, timeout_seconds=15))
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data
    except Exception:
        # run_oc errors can include stderr: do not echo them or credentials.
        logger.warning(
            "Version detection: unable to read %s on %s; using unknown", resource, role
        )
        return {}


def _ocp(data: dict) -> str:
    completed = []
    for entry in data.get("status", {}).get("history", []):
        if not isinstance(entry, dict) or entry.get("state") != "Completed":
            continue
        value, started = entry.get("version"), entry.get("startedTime")
        if (
            not isinstance(value, str)
            or not value.strip()
            or not isinstance(started, str)
        ):
            continue
        try:
            timestamp = datetime.fromisoformat(started.replace("Z", "+00:00"))
            if timestamp.tzinfo is None:
                continue
        except ValueError:
            continue
        completed.append((timestamp.astimezone(timezone.utc), value.strip()))
    # An undated entry cannot establish the newest completed version.
    return max(completed, key=lambda item: item[0])[1] if completed else UNKNOWN


def _detect_cluster(
    role: str, kubeconfig: str, prefix: str
) -> tuple[ClusterVersions, bool | None]:
    """Read one role independently; None means workload data was unavailable."""
    ocp = odf = UNKNOWN
    try:
        ocp = _ocp(
            _read(
                ["get", "clusterversion", "version", "-o", "json"],
                kubeconfig,
                role,
                resource="clusterversion",
            )
        )
    except Exception:
        logger.warning("Version detection: invalid OCP data on %s; using unknown", role)
    if prefix:
        try:
            data = _read(
                ["get", "csv", "-A", "-o", "json"], kubeconfig, role, resource="csv"
            )
            matches = [
                i
                for i in data.get("items", [])
                if i.get("metadata", {}).get("name", "").startswith(prefix)
                and i.get("status", {}).get("phase") == "Succeeded"
            ]
            if len(matches) == 1:
                value = matches[0].get("spec", {}).get("version")
                odf = (
                    value.strip()
                    if isinstance(value, str) and value.strip()
                    else UNKNOWN
                )
            elif matches:
                logger.warning(
                    "Version detection: ambiguous ODF CSV on %s; using unknown", role
                )
            else:
                logger.info(
                    "Version detection: no matching ODF CSV on %s; using unknown", role
                )
        except Exception:
            logger.warning(
                "Version detection: invalid ODF data on %s; using unknown", role
            )
    running = None
    if role != "hub":
        try:
            vmis = _read(
                ["get", "vmi", "-n", "gitops-vms", "-o", "json"],
                kubeconfig,
                role,
                resource="vmi",
            )
            items = vmis.get("items")
            if not isinstance(items, list):
                raise ValueError("VMI items must be a list")
            # A host is usable only after every item has been validated.
            running = False
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("VMI item must be an object")
                status = item.get("status", {})
                metadata = item.get("metadata", {})
                if not isinstance(status, dict) or not isinstance(metadata, dict):
                    raise ValueError("VMI status and metadata must be objects")
                phase = status.get("phase")
                deleting = metadata.get("deletionTimestamp")
                if (not isinstance(phase, str) or not phase) or (
                    deleting is not None and not isinstance(deleting, str)
                ):
                    raise ValueError("Invalid VMI phase or deletion timestamp")
                if phase == "Running" and not deleting:
                    running = True
        except Exception:
            running = None
            logger.warning("Version detection: invalid workload data on %s", role)
    return ClusterVersions(ocp, odf), running


def detect_versions() -> VersionSnapshot:
    """Read all three clusters concurrently, before any test can initiate DR."""
    from config import settings

    prefix = os.getenv("RAMENDR_ODF_CSV_PREFIX", "").strip()
    roles = ("hub", "primary", "secondary")
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {
            role: pool.submit(
                _detect_cluster,
                role,
                getattr(settings, role.upper() + "_KUBECONFIG"),
                prefix,
            )
            for role in roles
        }
        observations = {role: future.result() for role, future in futures.items()}
    clusters = {role: value[0] for role, value in observations.items()}
    hosts = [role for role in ("primary", "secondary") if observations[role][1] is True]
    host_reads = sum(
        observations[role][1] is not None for role in ("primary", "secondary")
    )
    # Both managed cluster reads must succeed to establish a unique host.
    host = hosts[0] if len(hosts) == 1 and host_reads == 2 else UNKNOWN
    snapshot = VersionSnapshot(
        **clusters,
        workload_cluster=host,
        ocp_override=os.getenv("RAMENDR_OCP_VERSION", "").strip() or None,
        odf_override=os.getenv("RAMENDR_ODF_VERSION", "").strip() or None,
        expected_ocp=os.getenv("RAMENDR_EXPECTED_OCP_VERSION", "").strip() or None,
    )
    if host == UNKNOWN:
        logger.warning(
            "Version detection: workload host is unknown; no managed cluster assumed"
        )
    if snapshot.mismatch:
        logger.warning(
            "Version mismatch: hub=%s primary=%s secondary=%s workload=%s expected OCP=%s",
            snapshot.hub,
            snapshot.primary,
            snapshot.secondary,
            host,
            snapshot.expected_ocp or "not set",
        )
    return snapshot


@functools.lru_cache(maxsize=1)
def get_session_versions() -> VersionSnapshot:
    """Shared immutable snapshot; never re-query after a DR action."""
    return detect_versions()
