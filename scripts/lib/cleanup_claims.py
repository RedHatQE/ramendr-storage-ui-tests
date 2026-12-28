"""Recover selected storage instances with server-side identity preconditions.

An oc proxy supplies the invocation's existing authentication over a private Unix
socket; credentials are never decoded here or shared with another invocation.
"""

import argparse
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote


class CleanupError(RuntimeError):
    pass


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=20)
        self.socket_path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


@contextmanager
def proxy(kubeconfig, work_dir):
    # A second cleanup phase must not reuse a stale Unix socket from the first.
    with tempfile.TemporaryDirectory(prefix="api-", dir=work_dir) as directory:
        path = Path(directory) / "api.sock"
        with subprocess.Popen(
            ["oc", f"--kubeconfig={kubeconfig}", "proxy", f"--unix-socket={path}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                deadline = time.monotonic() + 10
                while not path.exists():
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise CleanupError(
                            "Could not start private authenticated API proxy"
                        )
                    time.sleep(0.05)

                def request(method, resource, body=None, patch=False):
                    connection = UnixConnection(path)
                    try:
                        connection.request(
                            method,
                            resource,
                            body=None if body is None else json.dumps(body),
                            headers={
                                "Content-Type": "application/json-patch+json"
                                if patch
                                else "application/json"
                            },
                        )
                        response = connection.getresponse()
                        data = response.read()
                        if response.status == 404 and method == "GET":
                            return None
                        if response.status < 200 or response.status >= 300:
                            raise CleanupError(
                                f"{method} {resource} rejected (HTTP {response.status}); reclassify before retrying"
                            )
                        return json.loads(data) if data else {}
                    finally:
                        connection.close()

                yield request
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def identity_tests(metadata):
    return [
        {"op": "test", "path": "/metadata/" + key, "value": metadata[key]}
        for key in ("uid", "resourceVersion")
    ]


def delete_instance(
    resource,
    uid,
    request,
    validate,
    *,
    version=None,
    sleep=time.sleep,
    propagation=None,
    clear_finalizers=True,
):
    current = request("GET", resource)
    if current is None:
        return
    md = current["metadata"]
    if md.get("uid") != uid or (
        version is not None and md.get("resourceVersion") != version
    ):
        raise CleanupError(f"{resource} changed; refusing deletion")
    validate(current)
    options = {
        "apiVersion": "v1",
        "kind": "DeleteOptions",
        "preconditions": {k: md[k] for k in ("uid", "resourceVersion")},
    }
    if propagation:
        options["propagationPolicy"] = propagation
    request("DELETE", resource, options)
    for _ in range(6):
        current = request("GET", resource)
        if current is None:
            return
        md = current["metadata"]
        if md.get("uid") != uid:
            raise CleanupError(f"{resource} was replaced; replacement is untouched")
        validate(current)
        if clear_finalizers and md.get("deletionTimestamp") and md.get("finalizers"):
            request(
                "PATCH",
                resource,
                identity_tests(md)
                + [{"op": "replace", "path": "/metadata/finalizers", "value": []}],
                patch=True,
            )
        sleep(5)
    raise CleanupError(f"{resource} still exists; cleanup incomplete")


def cleanup_selected_pvs(selected, namespace, request, sleep=time.sleep, *, scope=None):
    for item in selected:
        if any(not item.get(k) for k in ("name", "uid", "resourceVersion", "claimRef")):
            raise CleanupError("PV selection lacks identity/binding")
        ref = item["claimRef"]
        if (
            ref.get("namespace") != namespace
            or not ref.get("uid")
            or not ref.get("name")
        ):
            raise CleanupError("PV selection has no authorized claim binding")

        def validate(volume):
            if scope is not None:
                scope(volume)
            current_ref = volume.get("spec", {}).get("claimRef") or {}
            labels = volume["metadata"].get("labels") or {}
            if (
                current_ref != ref
                or labels.get("ramendr.openshift.io/cleanup-selected") != "true"
                or labels.get("ramendr.openshift.io/cleanup-claim-uid") != ref["uid"]
            ):
                raise CleanupError("PV binding/selection changed; refusing cleanup")
            phase = (volume.get("status") or {}).get("phase") or ""
            if phase not in {"", "Released", "Failed"}:
                raise CleanupError("PV cleanup deferred until release")
            claim = request(
                "GET",
                f"/api/v1/namespaces/{quote(namespace, safe='')}/persistentvolumeclaims/{quote(ref['name'], safe='')}",
            )
            if claim is not None:
                raise CleanupError("PV claim name is live again; refusing cleanup")
            pods = request(
                "GET", f"/api/v1/namespaces/{quote(namespace, safe='')}/pods"
            )
            if pods is None or any(
                (volume.get("persistentVolumeClaim") or {}).get("claimName")
                == ref["name"]
                for pod in pods["items"]
                for volume in pod.get("spec", {}).get("volumes", [])
            ):
                raise CleanupError(
                    "PV claim is referenced by a pod or pod usage is unknown"
                )

        delete_instance(
            "/api/v1/persistentvolumes/" + quote(item["name"], safe=""),
            item["uid"],
            request,
            validate,
            version=item["resourceVersion"],
            sleep=sleep,
        )


def selector_matches(selector, labels, *, allow_negative_only=False):
    # An empty/negative-only namespace-wide selector is not ownership evidence
    # on its own. allow_negative_only is for callers that already hold other
    # proof of ownership and only need the selector not to exclude the claim.
    matches = selector.get("matchLabels") or {}
    expressions = selector.get("matchExpressions") or []
    if (
        not allow_negative_only
        and not matches
        and not any(e.get("operator") in {"In", "Exists"} for e in expressions)
    ):
        return False
    if any(labels.get(k) != v for k, v in matches.items()):
        return False
    for expression in expressions:
        key, op = expression.get("key"), expression.get("operator")
        values = expression.get("values") or []
        if op == "In" and (key not in labels or labels[key] not in values):
            return False
        if op == "NotIn" and labels.get(key) in values:
            return False
        if op == "Exists" and key not in labels:
            return False
        if op == "DoesNotExist" and key in labels:
            return False
        if op not in {"In", "NotIn", "Exists", "DoesNotExist"}:
            raise CleanupError("Unsupported VRG PVC selector")
    return True


def vrg_owns_claim(vrg, namespace, claim):
    md = claim["metadata"]
    # A recorded UID is direct evidence; a name without a UID is insufficient.
    if any(
        (entry.get("namespace"), entry.get("name"), entry.get("uid"))
        == (namespace, md["name"], md["uid"])
        for entry in vrg.get("status", {}).get("protectedPVCs") or []
    ):
        return True
    spec = vrg.get("spec") or {}
    namespaces = spec.get("protectedNamespaces") or [vrg["metadata"].get("namespace")]
    labels = md.get("labels") or {}
    if namespace not in namespaces:
        return False
    if selector_matches(spec.get("pvcSelector") or {}, labels):
        return True
    # Discovered apps use a negative-only selector (velero.io/exclude-from-backup
    # NotIn true), and a demoted VRG stuck in state Unknown records no
    # protectedPVCs. Ramen itself stamps every claim it protects with the
    # consistency-group id and the VGR owner name "vgr-<group>-<vrg name>"; an
    # exact match of both is direct proof of membership, and the selector must
    # still not exclude the claim.
    group = labels.get("ramendr.openshift.io/consistency-group") or ""
    owner = labels.get("volumegroupreplication-owner") or ""
    vrg_name = vrg["metadata"].get("name") or ""
    return bool(
        group
        and vrg_name
        and owner == f"vgr-{group}-{vrg_name}"
        and selector_matches(
            spec.get("pvcSelector") or {}, labels, allow_negative_only=True
        )
    )


def explain_unowned_claims(vrg, namespace, claims):
    """One-line, secret-free reason per claim, so a refusal is diagnosable."""
    spec = vrg.get("spec") or {}
    state = (vrg.get("status") or {}).get("state")
    parts = [
        f"VRG {vrg['metadata'].get('name')} state={state!r} "
        f"protectedNamespaces={spec.get('protectedNamespaces')!r} "
        f"pvcSelector={spec.get('pvcSelector')!r} claims_seen={len(claims)}"
    ]
    for claim in claims[:12]:
        labels = claim["metadata"].get("labels") or {}
        group = labels.get("ramendr.openshift.io/consistency-group")
        owner = labels.get("volumegroupreplication-owner")
        parts.append(
            f"{claim['metadata'].get('name')}: group={group!r} owner={owner!r} "
            f"expected_owner={'vgr-%s-%s' % (group, vrg['metadata'].get('name'))!r}"
        )
    return "; ".join(parts)


def recover_vrg_storage(
    name,
    vrg_namespace,
    namespace,
    request,
    sleep=time.sleep,
    *,
    recovery_state=None,
    resume=False,
):
    """Recover a demoted VRG, retaining exact authorization across timed retries."""
    if resume and (not recovery_state or not Path(recovery_state).is_file()):
        raise CleanupError(
            "Recovery authorization is missing; a fresh stall decision is required"
        )
    group = request("GET", "/apis/ramendr.openshift.io")
    if not group:
        raise CleanupError("Cannot discover the triggering VRG")
    version = group["preferredVersion"]["groupVersion"]
    vrg_path = f"/apis/{version}/namespaces/{quote(vrg_namespace, safe='')}/volumereplicationgroups/{quote(name, safe='')}"
    vrg = request("GET", vrg_path)
    if not vrg or not vrg["metadata"].get("uid"):
        raise CleanupError("Cannot identify the triggering VRG")

    authorization = None
    if recovery_state and Path(recovery_state).exists():
        authorization = json.loads(Path(recovery_state).read_text())
        if authorization["vrg"] != [
            name,
            vrg_namespace,
            namespace,
            vrg["metadata"]["uid"],
            vrg.get("spec"),
        ]:
            raise CleanupError(
                "Authorized VRG identity/spec changed; refusing recovery"
            )

    def guard_vrg():
        current_vrg = request("GET", vrg_path)
        if (
            not current_vrg
            or current_vrg["metadata"].get("uid") != vrg["metadata"]["uid"]
            or current_vrg.get("spec") != vrg.get("spec")
            or (current_vrg.get("status", {}).get("state") or "").lower()
            not in {"unknown", "secondary"}
            or (current_vrg.get("spec", {}).get("replicationState") or "").lower()
            == "primary"
        ):
            raise CleanupError("VRG demotion identity/state changed; refusing recovery")
        # Reject an active source even if the earlier sanity read observed no VMs.
        for kind in ("virtualmachines", "virtualmachineinstances"):
            workloads = request(
                "GET",
                f"/apis/kubevirt.io/v1/namespaces/{quote(namespace, safe='')}/{kind}",
            )
            if workloads is None or workloads["items"]:
                raise CleanupError("Source workload is present or unknown")

        return current_vrg

    def guard(item, claim):
        current_vrg = guard_vrg()
        if not vrg_owns_claim(current_vrg, namespace, claim):
            raise CleanupError("Claim is not proven to belong to the triggering VRG")

    def guard_pv(volume):
        guard_vrg()
        if (volume["metadata"].get("labels") or {}).get(
            "ramendr.openshift.io/cleanup-vrg-uid"
        ) != vrg["metadata"]["uid"]:
            raise CleanupError("PV is not selected for this VRG instance")
        ref = volume.get("spec", {}).get("claimRef") or {}
        if (
            authorization is not None
            and [ref.get("name"), ref.get("uid")] not in authorization["claims"]
        ):
            raise CleanupError("PV claim is outside the authorized recovery")

    claims = request(
        "GET", f"/api/v1/namespaces/{quote(namespace, safe='')}/persistentvolumeclaims"
    )
    selected = []
    scoped = []
    for claim in claims["items"]:
        if vrg_owns_claim(vrg, namespace, claim):
            md = claim["metadata"]
            selected.append({k: md[k] for k in ("name", "uid", "resourceVersion")})
            scoped.append(claim)
    if recovery_state:
        identity = [
            name,
            vrg_namespace,
            namespace,
            vrg["metadata"]["uid"],
            vrg.get("spec"),
        ]
        if authorization is None:
            authorized_claims = {(s["name"], s["uid"]) for s in selected}
            volumes = request("GET", "/api/v1/persistentvolumes")
            for volume in volumes["items"]:
                labels = volume["metadata"].get("labels") or {}
                ref = volume.get("spec", {}).get("claimRef") or {}
                if (
                    ref.get("namespace") == namespace
                    and labels.get("ramendr.openshift.io/cleanup-vrg-uid")
                    == vrg["metadata"]["uid"]
                    and labels.get("ramendr.openshift.io/cleanup-selected") == "true"
                    and ref.get("name")
                    and ref.get("uid")
                    and labels.get("ramendr.openshift.io/cleanup-claim-uid")
                    == ref["uid"]
                ):
                    authorized_claims.add((ref["name"], ref["uid"]))
            authorization = {
                "vrg": identity,
                "claims": [list(item) for item in sorted(authorized_claims)],
            }
            # Persist before the first mutation; every retry reuses this selection.
            with Path(recovery_state).open("x") as state:
                json.dump(authorization, state)
        allowed = {tuple(item) for item in authorization["claims"]}
        if any((s["name"], s["uid"]) not in allowed for s in selected):
            raise CleanupError("Authorized claim identities changed; refusing recovery")
    if not selected:
        volumes = request("GET", "/api/v1/persistentvolumes")
        pending = []
        for volume in volumes["items"]:
            md = volume["metadata"]
            ref = volume.get("spec", {}).get("claimRef") or {}
            if (
                ref.get("namespace") == namespace
                and (md.get("labels") or {}).get("ramendr.openshift.io/cleanup-vrg-uid")
                == vrg["metadata"]["uid"]
            ):
                pending.append(
                    {
                        "name": md["name"],
                        "uid": md["uid"],
                        "resourceVersion": md["resourceVersion"],
                        "claimRef": ref,
                    }
                )
        if not pending:
            if authorization is not None and authorization["claims"]:
                guard_vrg()
                return
            raise CleanupError(
                "No claim instances can be proven to belong to this VRG; operator storage cleanup required. "
                + explain_unowned_claims(vrg, namespace, claims["items"])
            )
        cleanup_selected_pvs(pending, namespace, request, sleep=sleep, scope=guard_pv)
        return
    # Check all scoped claims for pod use/VRG scope before deleting any DV/PVC.
    for item, claim in zip(selected, scoped):
        guard(item, claim)
        ensure_claim_unused(namespace, claim, request, allow_live_vgr=True)
    # Only DVs identified by the selected PVC owner UID qualify. Orphan the PVC
    # on DV deletion so its own conditional deletion remains authoritative.
    owners = {
        ref["uid"]
        for claim in scoped
        for ref in claim["metadata"].get("ownerReferences") or []
        if ref.get("kind") == "DataVolume" and ref.get("uid")
    }
    if owners:
        group = request("GET", "/apis/cdi.kubevirt.io")
        version = group["preferredVersion"]["groupVersion"]
        dv_base = f"/apis/{version}/namespaces/{quote(namespace, safe='')}/datavolumes"
        dvs = request("GET", dv_base)
        for dv in dvs["items"]:
            if dv["metadata"]["uid"] not in owners:
                continue
            related = [
                c
                for c in claims["items"]
                if any(
                    r.get("uid") == dv["metadata"]["uid"]
                    for r in c["metadata"].get("ownerReferences") or []
                )
            ]
            if any(not vrg_owns_claim(vrg, namespace, c) for c in related):
                raise CleanupError(
                    "DataVolume also owns claims outside the triggering VRG"
                )

            def validate_dv(current):
                guard_vrg()
                live_claims = request(
                    "GET",
                    f"/api/v1/namespaces/{quote(namespace, safe='')}/persistentvolumeclaims",
                )
                authorized = {(item["name"], item["uid"]): item for item in selected}
                for claim in live_claims["items"]:
                    if not any(
                        ref.get("uid") == current["metadata"]["uid"]
                        for ref in claim["metadata"].get("ownerReferences") or []
                    ):
                        continue
                    md = claim["metadata"]
                    item = authorized.get((md["name"], md["uid"]))
                    if item is None:
                        raise CleanupError(
                            "DataVolume now owns a claim outside this recovery"
                        )
                    guard(item, claim)
                    ensure_claim_unused(namespace, claim, request, allow_live_vgr=True)

            delete_instance(
                dv_base + "/" + quote(dv["metadata"]["name"], safe=""),
                dv["metadata"]["uid"],
                request,
                validate_dv,
                version=dv["metadata"]["resourceVersion"],
                sleep=sleep,
                propagation="Orphan",
                clear_finalizers=False,
            )
    # Orphaning a DV can update ownerReferences/resourceVersion on its PVC.
    # Refresh only the already-authorized UID after rechecking scope and usage.
    for item in selected:
        current = request(
            "GET",
            f"/api/v1/namespaces/{quote(namespace, safe='')}/persistentvolumeclaims/{quote(item['name'], safe='')}",
        )
        if current is not None:
            if current["metadata"].get("uid") != item["uid"]:
                raise CleanupError("Scoped claim was replaced; refusing cleanup")
            guard(item, current)
            ensure_claim_unused(namespace, current, request, allow_live_vgr=True)
            item["resourceVersion"] = current["metadata"]["resourceVersion"]
    cleanup_selected(
        selected,
        namespace,
        request,
        sleep=sleep,
        scope=guard,
        allow_live_vgr=True,
        selection_vrg_uid=vrg["metadata"]["uid"],
        mark_then_wait=True,
        release_wait_seconds=float(
            os.environ.get("RAMENDR_RECOVERY_PVC_RELEASE_SECONDS", "420")
        ),
    )
    # Scope PV handoff to the exact claim UIDs just recovered, not the namespace.
    volumes = request("GET", "/api/v1/persistentvolumes")
    identities = {(namespace, s["name"], s["uid"]) for s in selected}
    pvs = []
    for volume in volumes["items"]:
        ref = volume.get("spec", {}).get("claimRef") or {}
        md = volume["metadata"]
        previously_selected = (
            ref.get("namespace") == namespace
            and (md.get("labels") or {}).get("ramendr.openshift.io/cleanup-vrg-uid")
            == vrg["metadata"]["uid"]
        )
        if (
            ref.get("namespace"),
            ref.get("name"),
            ref.get("uid"),
        ) in identities or previously_selected:
            pvs.append(
                {
                    "name": md["name"],
                    "uid": md["uid"],
                    "resourceVersion": md["resourceVersion"],
                    "claimRef": ref,
                }
            )
    cleanup_selected_pvs(pvs, namespace, request, sleep=sleep, scope=guard_pv)


def ensure_claim_unused(namespace, current, request, *, allow_live_vgr=False):
    name = current["metadata"]["name"]
    base = f"/api/v1/namespaces/{quote(namespace, safe='')}/"
    pods = request("GET", base + "pods")
    if pods is None:
        raise CleanupError("Could not verify pod usage")
    if any(
        (v.get("persistentVolumeClaim") or {}).get("claimName") == name
        for p in pods["items"]
        for v in p.get("spec", {}).get("volumes", [])
    ):
        raise CleanupError(f"Claim {name} is now mounted; refusing cleanup")
    owner = (current["metadata"].get("labels") or {}).get(
        "volumegroupreplication-owner"
    )
    if owner and not allow_live_vgr:
        group = request("GET", "/apis/replication.storage.openshift.io")
        if not group:
            raise CleanupError("Could not verify live VolumeGroupReplications")
        version = group["preferredVersion"]["groupVersion"]
        vgr = request(
            "GET",
            f"/apis/{version}/namespaces/{quote(namespace, safe='')}/volumegroupreplications/{quote(owner, safe='')}",
        )
        if vgr:
            raise CleanupError(f"Claim {name} belongs to a live VGR; refusing cleanup")


def cleanup_selected(
    selected,
    namespace,
    request,
    sleep=time.sleep,
    *,
    scope=None,
    allow_live_vgr=False,
    selection_vrg_uid=None,
    mark_then_wait=False,
    release_wait_seconds=0,
):
    """Delete the selected claims.

    ``mark_then_wait`` is for a VRG that is being demoted: Ramen refuses to demote
    ("PersistentVolumeClaim is not marked for deletion") until the user deletes the
    claims, and it needs the protection finalizers to stay until the group is
    demoted at the storage level. So every claim is only marked for deletion, then
    we wait for Ramen to release them. Finalizers are NEVER stripped on this path:
    doing so removed the claims before the demote and left the old side's group
    primary, which later broke replication after relocate.
    """
    base = f"/api/v1/namespaces/{quote(namespace, safe='')}/"
    pvcs = base + "persistentvolumeclaims/"
    seen = set()
    for item in selected:
        if any(
            not isinstance(item.get(k), str) or not item[k]
            for k in ("name", "uid", "resourceVersion")
        ):
            raise CleanupError(
                "Classification must include name, UID and resourceVersion"
            )
        if item["name"] in seen:
            raise CleanupError("Duplicate classified claim")
        seen.add(item["name"])
        current = request("GET", pvcs + quote(item["name"], safe=""))
        if current and any(
            current["metadata"].get(k) != item[k] for k in ("uid", "resourceVersion")
        ):
            raise CleanupError(
                f"Classified claim {item['name']} changed; reclassify before retrying"
            )

    def ensure_unused(name, current):
        if scope is not None:
            scope(next(i for i in selected if i["name"] == name), current)
        ensure_claim_unused(namespace, current, request, allow_live_vgr=allow_live_vgr)

    waiting = []
    for item in selected:
        name, uid = item["name"], item["uid"]
        resource = pvcs + quote(name, safe="")
        current = request("GET", resource)
        if current:
            if any(
                current["metadata"].get(k) != item[k]
                for k in ("uid", "resourceVersion")
            ):
                raise CleanupError(f"Classified claim {name} changed; refusing cleanup")
            ensure_unused(name, current)
        volumes = request("GET", "/api/v1/persistentvolumes")
        for volume in volumes["items"]:
            ref = volume.get("spec", {}).get("claimRef") or {}
            if (ref.get("namespace"), ref.get("name"), ref.get("uid")) != (
                namespace,
                name,
                uid,
            ):
                continue
            md = volume["metadata"]
            labels = dict(md.get("labels") or {})
            labels.update(
                {
                    "ramendr.openshift.io/cleanup-selected": "true",
                    "ramendr.openshift.io/cleanup-claim-uid": uid,
                }
            )
            if selection_vrg_uid:
                labels["ramendr.openshift.io/cleanup-vrg-uid"] = selection_vrg_uid
            request(
                "PATCH",
                "/api/v1/persistentvolumes/" + quote(md["name"], safe=""),
                [
                    {"op": "test", "path": "/metadata/uid", "value": md["uid"]},
                    {
                        "op": "test",
                        "path": "/metadata/resourceVersion",
                        "value": md["resourceVersion"],
                    },
                    {"op": "add", "path": "/metadata/labels", "value": labels},
                ],
                patch=True,
            )
        if not current:
            continue
        if mark_then_wait:
            print(f"Marking PVC for deletion: {name} (UID {uid})", flush=True)
            md = current["metadata"]
            request(
                "DELETE",
                resource,
                {
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "preconditions": {k: md[k] for k in ("uid", "resourceVersion")},
                },
            )
            waiting.append((name, uid, resource))
            continue
        print(f"Deleting classified PVC instance: {name} (UID {uid})", flush=True)
        delete_instance(
            resource,
            uid,
            request,
            lambda c: ensure_unused(name, c),
            version=item["resourceVersion"],
            sleep=sleep,
        )
    polls = max(1, int(release_wait_seconds // 5)) if waiting else 0
    # Include a read after the final sleep, preserving identity/usage checks.
    for poll in range(polls + 1 if waiting else 0):
        remaining = []
        for name, uid, resource in waiting:
            current = request("GET", resource)
            if current is None:
                continue
            if current["metadata"].get("uid") != uid:
                raise CleanupError(f"{name} was replaced; replacement is untouched")
            ensure_unused(name, current)
            remaining.append((name, uid, resource))
        waiting = remaining
        if not waiting:
            return
        if poll < polls:
            sleep(5)
    if waiting:
        raise CleanupError(
            "PVCs are still Terminating after "
            f"{release_wait_seconds}s ({', '.join(n for n, _, _ in waiting)}); Ramen has "
            "not released them. Finalizers were left in place on purpose so the group "
            "can still be demoted."
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--work-dir", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--selected-pvs", action="store_true")
    mode.add_argument("--recover-vrg")
    parser.add_argument("--vrg-namespace", default="openshift-dr-ops")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    selected = (
        []
        if args.recover_vrg
        else [json.loads(line) for line in sys.stdin if line.strip()]
    )
    if selected or args.recover_vrg:
        with proxy(args.kubeconfig, args.work_dir) as request:
            if args.recover_vrg:
                recover_vrg_storage(
                    args.recover_vrg,
                    args.vrg_namespace,
                    args.namespace,
                    request,
                    recovery_state=os.environ.get("RAMENDR_RECOVERY_STATE_FILE"),
                    resume=os.environ.get("RAMENDR_RECOVERY_RESUME") == "1",
                )
            elif args.selected_pvs:
                cleanup_selected_pvs(selected, args.namespace, request)
            else:
                cleanup_selected(selected, args.namespace, request)


if __name__ == "__main__":
    try:
        main()
    except (
        CleanupError,
        OSError,
        ValueError,
        KeyError,
        http.client.HTTPException,
    ) as exc:
        print(f"Targeted cleanup refused/incomplete: {exc}", file=sys.stderr)
        sys.exit(1)
