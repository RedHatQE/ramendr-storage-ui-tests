"""The API must reject name reuse even between the final read and mutation."""

from copy import deepcopy

import pytest

from scripts.lib.cleanup_claims import CleanupError, cleanup_selected


class API:
    def __init__(self, race=None):
        self.claim = {
            "metadata": {
                "name": "claim",
                "uid": "original",
                "resourceVersion": "1",
                "finalizers": ["protect"],
            }
        }
        self.volume = {
            "metadata": {"name": "pv", "uid": "pv-uid", "resourceVersion": "9"},
            "spec": {
                "claimRef": {
                    "namespace": "gitops-vms",
                    "name": "claim",
                    "uid": "original",
                }
            },
        }
        self.race = race
        self.calls = []
        self.mounted = False

    def __call__(self, method, path, body=None, patch=False):
        self.calls.append((method, path, deepcopy(body)))
        is_claim = path.endswith("/persistentvolumeclaims/claim")
        if method == "GET":
            if is_claim:
                return deepcopy(self.claim)
            if path.endswith("/pods"):
                return (
                    {
                        "items": [
                            {
                                "spec": {
                                    "volumes": [
                                        {
                                            "persistentVolumeClaim": {
                                                "claimName": "claim"
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                    if self.mounted
                    else {"items": []}
                )
            if path.endswith("/persistentvolumes"):
                return {"items": [deepcopy(self.volume)]}
            raise AssertionError(path)
        if (self.race == "delete" and method == "DELETE") or (
            self.race == "patch" and method == "PATCH" and is_claim
        ):
            self.claim = {
                "metadata": {
                    "name": "claim",
                    "uid": "replacement",
                    "resourceVersion": "10",
                    "finalizers": ["new-protection"],
                }
            }
        if method == "DELETE":
            assert body["preconditions"] == {"uid": "original", "resourceVersion": "1"}
            if any(
                self.claim["metadata"].get(k) != v
                for k, v in body["preconditions"].items()
            ):
                raise CleanupError("HTTP 409")
            self.claim["metadata"].update(deletionTimestamp="now", resourceVersion="2")
        elif method == "PATCH":
            obj = self.claim if is_claim else self.volume
            for op in body:
                if (
                    op["op"] == "test"
                    and obj["metadata"].get(op["path"].split("/")[-1]) != op["value"]
                ):
                    raise CleanupError("HTTP 422")
            if is_claim:
                self.claim = None
            else:
                obj["metadata"]["labels"] = body[-1]["value"]
        else:
            raise AssertionError(method)
        return {}


SELECTED = [{"name": "claim", "uid": "original", "resourceVersion": "1"}]


def test_deletion_and_finalizer_removal_use_server_preconditions():
    api = API()
    cleanup_selected(SELECTED, "gitops-vms", api, sleep=lambda _: None)
    assert api.claim is None
    assert (
        api.volume["metadata"]["labels"]["ramendr.openshift.io/cleanup-claim-uid"]
        == "original"
    )
    patch = next(
        body
        for method, path, body in api.calls
        if method == "PATCH" and "/persistentvolumeclaims/" in path
    )
    assert patch[:2] == [
        {"op": "test", "path": "/metadata/uid", "value": "original"},
        {"op": "test", "path": "/metadata/resourceVersion", "value": "2"},
    ]


@pytest.mark.parametrize("race", ["delete", "patch"])
def test_replacement_between_read_and_mutation_is_untouched(race):
    api = API(race)
    with pytest.raises(CleanupError, match="HTTP"):
        cleanup_selected(SELECTED, "gitops-vms", api, sleep=lambda _: None)
    assert api.claim["metadata"] == {
        "name": "claim",
        "uid": "replacement",
        "resourceVersion": "10",
        "finalizers": ["new-protection"],
    }


def test_replacement_before_pv_marking_authorizes_nothing():
    api = API()
    api.claim["metadata"]["uid"] = "replacement"
    with pytest.raises(CleanupError, match="changed"):
        cleanup_selected(SELECTED, "gitops-vms", api)
    assert all(method == "GET" for method, _, _ in api.calls)


def test_protection_change_since_classification_requires_reclassification():
    api = API()
    api.claim["metadata"]["resourceVersion"] = "2"
    with pytest.raises(CleanupError, match="changed"):
        cleanup_selected(SELECTED, "gitops-vms", api)
    assert all(method == "GET" for method, _, _ in api.calls)


def test_new_pod_mount_prevents_deletion_and_pv_marking():
    api = API()
    api.mounted = True
    with pytest.raises(CleanupError, match="mounted"):
        cleanup_selected(SELECTED, "gitops-vms", api)
    assert all(method == "GET" for method, _, _ in api.calls)


@pytest.mark.parametrize("appears_after_delete", [False, True])
def test_live_vgr_blocks_deletion_or_finalizer_removal(appears_after_delete):
    class VgrAPI(API):
        def __init__(self):
            super().__init__()
            self.deleted = False
            self.claim["metadata"]["labels"] = {"volumegroupreplication-owner": "group"}

        def __call__(self, method, path, body=None, patch=False):
            if method == "GET" and path == "/apis/replication.storage.openshift.io":
                return {
                    "preferredVersion": {
                        "groupVersion": "replication.storage.openshift.io/v1alpha1"
                    }
                }
            if method == "GET" and path.endswith("/volumegroupreplications/group"):
                return (
                    {"metadata": {"name": "group"}}
                    if self.deleted or not appears_after_delete
                    else None
                )
            result = super().__call__(method, path, body, patch)
            if method == "DELETE":
                self.deleted = True
            return result

    api = VgrAPI()
    with pytest.raises(CleanupError, match="live VGR"):
        cleanup_selected(SELECTED, "gitops-vms", api, sleep=lambda _: None)
    assert api.claim["metadata"]["finalizers"] == ["protect"]
    assert not any(
        method == "PATCH" and "/persistentvolumeclaims/" in path
        for method, path, _ in api.calls
    )
    assert api.deleted is appears_after_delete


def test_successive_proxy_phases_use_distinct_sockets_and_remove_stale_files(
    tmp_path, monkeypatch
):
    from pathlib import Path
    from scripts.lib import cleanup_claims as module

    sockets = []

    class Process:
        def __init__(self, args, **kwargs):
            path = Path(
                next(a.split("=", 1)[1] for a in args if a.startswith("--unix-socket="))
            )
            path.touch()
            sockets.append(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def terminate(self):
            pass  # Emulate an exited proxy leaving its socket behind.

        def wait(self, **kwargs):
            return 0

    monkeypatch.setattr(module.subprocess, "Popen", Process)
    for _ in range(2):
        with module.proxy("private-config", tmp_path):
            assert sockets[-1].exists()
        assert not sockets[-1].exists()
    assert sockets[0] != sockets[1]
