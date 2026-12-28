"""Delete only the selected VGR UID through an authenticated private API proxy."""

import argparse
import time
from urllib.parse import quote

from cleanup_claims import CleanupError, proxy


def delete_vgr(name, namespace, uid, request, *, sleep=time.sleep):
    group = request("GET", "/apis/replication.storage.openshift.io")
    version = group["preferredVersion"]["groupVersion"]
    path = f"/apis/{version}/namespaces/{quote(namespace, safe='')}/volumegroupreplications/{quote(name, safe='')}"
    request(
        "DELETE",
        path,
        {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "preconditions": {"uid": uid},
        },
    )
    for attempt in range(61):
        current = request("GET", path)
        if current is None or current["metadata"].get("uid") != uid:
            return
        if attempt < 60:
            sleep(5)
    raise CleanupError("Selected VGR UID still exists after 300 seconds")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("kubeconfig", "work-dir", "namespace", "name", "uid"):
        parser.add_argument("--" + arg, required=True)
    args = parser.parse_args()
    with proxy(args.kubeconfig, args.work_dir) as request:
        delete_vgr(args.name, args.namespace, args.uid, request)
