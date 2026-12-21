"""Delete classified PVC instances with Kubernetes UID/version preconditions.

An oc proxy supplies the invocation's existing authentication over a private Unix
socket; credentials are never decoded here or shared with another invocation.
"""

import argparse
from contextlib import contextmanager
import http.client
import json
from pathlib import Path
import signal
import socket
import subprocess
import sys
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
    path = Path(work_dir) / "api.sock"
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


def cleanup_selected(selected, namespace, request, sleep=time.sleep):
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
        if owner:
            group = request("GET", "/apis/replication.storage.openshift.io")
            if not group:
                raise CleanupError("Could not verify live VolumeGroupReplications")
            version = group["preferredVersion"]["groupVersion"]
            vgr = request(
                "GET",
                f"/apis/{version}/namespaces/{quote(namespace, safe='')}/volumegroupreplications/{quote(owner, safe='')}",
            )
            if vgr:
                raise CleanupError(
                    f"Claim {name} belongs to a live VGR; refusing cleanup"
                )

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
        print(f"Deleting classified PVC instance: {name} (UID {uid})", flush=True)
        request(
            "DELETE",
            resource,
            {
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "preconditions": {
                    "uid": uid,
                    "resourceVersion": item["resourceVersion"],
                },
            },
        )
        for _ in range(6):
            current = request("GET", resource)
            if current is None:
                break
            md = current["metadata"]
            if md.get("uid") != uid:
                raise CleanupError(
                    f"Claim {name} was replaced; replacement is untouched"
                )
            if md.get("deletionTimestamp") and md.get("finalizers"):
                ensure_unused(name, current)
                request(
                    "PATCH",
                    resource,
                    [
                        {"op": "test", "path": "/metadata/uid", "value": uid},
                        {
                            "op": "test",
                            "path": "/metadata/resourceVersion",
                            "value": md["resourceVersion"],
                        },
                        {"op": "replace", "path": "/metadata/finalizers", "value": []},
                    ],
                    patch=True,
                )
            sleep(5)
        else:
            raise CleanupError(
                f"Classified claim {name} still exists; cleanup incomplete"
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--work-dir", required=True)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    selected = [json.loads(line) for line in sys.stdin if line.strip()]
    if selected:
        with proxy(args.kubeconfig, args.work_dir) as request:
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
