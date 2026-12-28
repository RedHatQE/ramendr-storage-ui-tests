"""Scoped storage recovery and PV identity/binding precondition regressions."""

from copy import deepcopy

import pytest

from scripts.lib.cleanup_claims import (
    CleanupError,
    cleanup_selected_pvs,
    recover_vrg_storage,
)


class StorageAPI:
    def __init__(self, race=None):
        self.vrg = {
            "metadata": {
                "name": "dr",
                "uid": "vrg-uid",
                "namespace": "openshift-dr-ops",
            },
            "spec": {
                "replicationState": "Secondary",
                "protectedNamespaces": ["gitops-vms"],
                "pvcSelector": {"matchLabels": {"app": "dr"}},
            },
            "status": {
                "state": "Secondary",
                "protectedPVCs": [
                    {"name": "replica", "namespace": "gitops-vms", "uid": "replica-uid"}
                ],
            },
        }
        self.claims = {}
        self.volumes = {}
        self.dvs = {}
        for name, app in [("replica", "dr"), ("independent", "other")]:
            self.claims[name] = {
                "metadata": {
                    "name": name,
                    "uid": name + "-uid",
                    "resourceVersion": "1",
                    "labels": {"app": app},
                    "ownerReferences": [
                        {"kind": "DataVolume", "name": name, "uid": name + "-dv"}
                    ],
                }
            }
            self.volumes[name] = {
                "metadata": {
                    "name": name,
                    "uid": name + "-pv",
                    "resourceVersion": "1",
                    "finalizers": ["storage-protection"],
                },
                "spec": {
                    "claimRef": {
                        "namespace": "gitops-vms",
                        "name": name,
                        "uid": name + "-uid",
                    }
                },
                "status": {"phase": "Bound"},
            }
            self.dvs[name] = {
                "metadata": {"name": name, "uid": name + "-dv", "resourceVersion": "1"}
            }
        self.mounted = {"independent"}  # A non-virt pod uses unrelated storage.
        self.race = race
        self.calls = []

    def __call__(self, method, path, body=None, patch=False):
        self.calls.append((method, path, deepcopy(body)))
        name = path.rsplit("/", 1)[-1]
        if path in {"/apis/ramendr.openshift.io", "/apis/cdi.kubevirt.io"}:
            return {
                "preferredVersion": {"groupVersion": path.split("/")[-1] + "/v1alpha1"}
            }
        if "/volumereplicationgroups/" in path:
            return deepcopy(self.vrg)
        if name in {"virtualmachines", "virtualmachineinstances"}:
            return {"items": []}
        if name == "pods":
            return {
                "items": [
                    {
                        "spec": {
                            "volumes": [
                                {"persistentVolumeClaim": {"claimName": n}}
                                for n in self.mounted
                            ]
                        }
                    }
                ]
            }
        if name in {"persistentvolumeclaims", "persistentvolumes", "datavolumes"}:
            store = (
                self.claims
                if name == "persistentvolumeclaims"
                else self.volumes
                if name == "persistentvolumes"
                else self.dvs
            )
            return {"items": deepcopy(list(store.values()))}
        is_pv = "/persistentvolumes/" in path
        is_dv = "/datavolumes/" in path
        store = self.volumes if is_pv else self.dvs if is_dv else self.claims
        if method == "GET":
            return deepcopy(store.get(name))
        if (
            is_pv
            and self.race in {"replace-delete", "rebind-delete"}
            and method == "DELETE"
        ):
            self._race(name)
        if (
            is_pv
            and self.race in {"replace-patch", "rebind-patch"}
            and method == "PATCH"
            and body[-1]["path"] == "/metadata/finalizers"
        ):
            self._race(name)
        obj = store[name]
        if method == "DELETE":
            if any(
                obj["metadata"].get(k) != v for k, v in body["preconditions"].items()
            ):
                raise CleanupError("HTTP 409: identity/version changed")
            if is_dv:
                assert body["propagationPolicy"] == "Orphan"
                for claim in self.claims.values():
                    if any(
                        r.get("uid") == obj["metadata"]["uid"]
                        for r in claim["metadata"].get("ownerReferences", [])
                    ):
                        claim["metadata"]["ownerReferences"] = []
                        self._bump(claim)
                del store[name]
            elif is_pv:
                obj["metadata"]["deletionTimestamp"] = "now"
                self._bump(obj)
            else:
                del store[name]
                self.volumes[name]["status"]["phase"] = "Released"
                self._bump(self.volumes[name])
            return {}
        assert method == "PATCH"
        for op in body:
            if (
                op["op"] == "test"
                and obj["metadata"].get(op["path"].split("/")[-1]) != op["value"]
            ):
                raise CleanupError("HTTP 422: identity/version changed")
        if body[-1]["path"] == "/metadata/labels":
            obj["metadata"]["labels"] = body[-1]["value"]
            self._bump(obj)
        else:
            del store[name]
        return {}

    @staticmethod
    def _bump(obj):
        obj["metadata"]["resourceVersion"] = str(
            int(obj["metadata"]["resourceVersion"]) + 1
        )

    def _race(self, name):
        obj = self.volumes[name]
        if self.race.startswith("replace"):
            obj["metadata"]["uid"] = "new-pv-uid"
        obj["spec"]["claimRef"]["uid"] = "new-binding"
        obj["status"]["phase"] = "Bound"
        self._bump(obj)


def test_vrg_recovery_only_deletes_proven_replica_and_keeps_independent_mounted_data():
    api = StorageAPI()
    recover_vrg_storage(
        "dr", "openshift-dr-ops", "gitops-vms", api, sleep=lambda _: None
    )
    assert set(api.claims) == set(api.dvs) == set(api.volumes) == {"independent"}
    assert all(
        not path.endswith("/independent")
        for method, path, _ in api.calls
        if method != "GET"
    )


def test_vrg_recovery_checks_non_virt_pod_usage_before_any_mutation():
    api = StorageAPI()
    api.mounted.add("replica")
    with pytest.raises(CleanupError, match="mounted"):
        recover_vrg_storage("dr", "openshift-dr-ops", "gitops-vms", api)
    assert all(method == "GET" for method, _, _ in api.calls)


def test_vrg_recovery_does_not_delete_dv_shared_with_unrelated_claim():
    api = StorageAPI()
    api.claims["independent"]["metadata"]["ownerReferences"][0]["uid"] = "replica-dv"
    with pytest.raises(CleanupError, match="outside the triggering VRG"):
        recover_vrg_storage("dr", "openshift-dr-ops", "gitops-vms", api)
    assert all(method == "GET" for method, _, _ in api.calls)


@pytest.mark.parametrize("proof", ["empty-selector", "stale-name", "wrong-namespace"])
def test_unknown_membership_fails_closed(proof):
    api = StorageAPI()
    api.vrg["status"]["protectedPVCs"] = []
    if proof == "wrong-namespace":
        api.vrg["spec"]["protectedNamespaces"] = ["different"]
    else:
        api.vrg["spec"]["pvcSelector"] = {}
        if proof == "stale-name":
            api.vrg["status"]["protectedPVCs"] = [
                {"name": "replica", "namespace": "gitops-vms"}
            ]
    with pytest.raises(CleanupError, match="proven to belong"):
        recover_vrg_storage("dr", "openshift-dr-ops", "gitops-vms", api)
    assert all(method == "GET" for method, _, _ in api.calls)


def _discovered_app_vrg(api):
    """A demoted VRG as seen in the field: negative-only selector, nothing tracked."""
    api.vrg["status"]["state"] = "Unknown"
    api.vrg["status"]["protectedPVCs"] = []
    api.vrg["spec"]["pvcSelector"] = {
        "matchExpressions": [
            {
                "key": "velero.io/exclude-from-backup",
                "operator": "NotIn",
                "values": ["true"],
            }
        ]
    }
    api.claims["replica"]["metadata"]["labels"].update(
        {
            "ramendr.openshift.io/consistency-group": "cg1",
            "volumegroupreplication-owner": "vgr-cg1-dr",
        }
    )


def test_vrg_recovery_accepts_ramen_group_labels_for_negative_only_selector():
    api = StorageAPI()
    _discovered_app_vrg(api)
    recover_vrg_storage(
        "dr", "openshift-dr-ops", "gitops-vms", api, sleep=lambda _: None
    )
    assert set(api.claims) == set(api.dvs) == set(api.volumes) == {"independent"}


@pytest.mark.parametrize(
    "labels",
    [
        {"volumegroupreplication-owner": "vgr-cg1-dr"},
        {"ramendr.openshift.io/consistency-group": "cg1"},
        {
            "ramendr.openshift.io/consistency-group": "cg1",
            "volumegroupreplication-owner": "vgr-cg1-other-dr",
        },
        {
            "ramendr.openshift.io/consistency-group": "cg1",
            "volumegroupreplication-owner": "vgr-cg2-dr",
        },
    ],
)
def test_ramen_group_labels_must_match_this_vrg_exactly(labels):
    api = StorageAPI()
    _discovered_app_vrg(api)
    api.claims["replica"]["metadata"]["labels"] = {"app": "dr", **labels}
    with pytest.raises(CleanupError, match="proven to belong"):
        recover_vrg_storage("dr", "openshift-dr-ops", "gitops-vms", api)
    assert all(method == "GET" for method, _, _ in api.calls)


def test_ramen_group_labels_do_not_override_an_excluding_selector():
    api = StorageAPI()
    _discovered_app_vrg(api)
    api.claims["replica"]["metadata"]["labels"]["velero.io/exclude-from-backup"] = (
        "true"
    )
    with pytest.raises(CleanupError, match="proven to belong"):
        recover_vrg_storage("dr", "openshift-dr-ops", "gitops-vms", api)
    assert all(method == "GET" for method, _, _ in api.calls)


def prepare_selected_pv(api):
    del api.claims["replica"]
    pv = api.volumes["replica"]
    pv["status"]["phase"] = "Released"
    pv["metadata"]["labels"] = {
        "ramendr.openshift.io/cleanup-selected": "true",
        "ramendr.openshift.io/cleanup-claim-uid": "replica-uid",
    }
    return [
        {
            "name": "replica",
            "uid": pv["metadata"]["uid"],
            "resourceVersion": pv["metadata"]["resourceVersion"],
            "claimRef": deepcopy(pv["spec"]["claimRef"]),
        }
    ]


@pytest.mark.parametrize(
    "race", ["replace-delete", "rebind-delete", "replace-patch", "rebind-patch"]
)
def test_pv_replacement_or_rebinding_rejects_conditional_mutation(race):
    api = StorageAPI(race)
    selected = prepare_selected_pv(api)
    with pytest.raises(CleanupError, match="HTTP"):
        cleanup_selected_pvs(selected, "gitops-vms", api, sleep=lambda _: None)
    current = api.volumes["replica"]
    assert current["spec"]["claimRef"]["uid"] == "new-binding"
    assert current["metadata"]["finalizers"] == ["storage-protection"]


def test_pv_handoff_rechecks_binding_before_delete():
    api = StorageAPI()
    selected = prepare_selected_pv(api)
    api.volumes["replica"]["spec"]["claimRef"]["uid"] = "rebound"
    with pytest.raises(CleanupError, match="binding/selection changed"):
        cleanup_selected_pvs(selected, "gitops-vms", api)
    assert all(method == "GET" for method, _, _ in api.calls)


def test_vrg_resume_uses_vrg_uid_and_preserves_other_marked_storage():
    api = StorageAPI()
    prepare_selected_pv(api)
    api.volumes["replica"]["metadata"]["labels"][
        "ramendr.openshift.io/cleanup-vrg-uid"
    ] = "vrg-uid"
    api.vrg["spec"]["pvcSelector"] = {}  # Only the durable scoped marker remains.
    api.vrg["status"]["protectedPVCs"] = []
    recover_vrg_storage(
        "dr", "openshift-dr-ops", "gitops-vms", api, sleep=lambda _: None
    )
    assert set(api.volumes) == {"independent"}


def test_dv_orphan_finalizers_are_not_cleared_before_pvc_handoff():
    class PendingOrphanAPI(StorageAPI):
        def __call__(self, method, path, body=None, patch=False):
            if method == "DELETE" and "/datavolumes/" in path:
                self.calls.append((method, path, deepcopy(body)))
                assert body["propagationPolicy"] == "Orphan"
                dv = self.dvs[path.rsplit("/", 1)[-1]]
                dv["metadata"].update(deletionTimestamp="now", finalizers=["orphan"])
                self._bump(dv)
                return {}
            return super().__call__(method, path, body, patch)

    api = PendingOrphanAPI()
    with pytest.raises(CleanupError, match="incomplete"):
        recover_vrg_storage(
            "dr", "openshift-dr-ops", "gitops-vms", api, sleep=lambda _: None
        )
    assert set(api.claims) == {"replica", "independent"}
    assert api.dvs["replica"]["metadata"]["finalizers"] == ["orphan"]
    assert not any(method == "PATCH" for method, _, _ in api.calls)


def test_pv_resume_refuses_non_virt_pod_references_even_after_claim_disappears():
    api = StorageAPI()
    selected = prepare_selected_pv(api)
    api.mounted.add("replica")
    with pytest.raises(CleanupError, match="referenced by a pod"):
        cleanup_selected_pvs(selected, "gitops-vms", api)
    assert all(method == "GET" for method, _, _ in api.calls)


class HeldByRamenAPI(StorageAPI):
    """A claim carries a protection finalizer until Ramen releases it."""

    def __init__(self, release_after_polls=None):
        super().__init__()
        self.polls = 0
        self.release_after = release_after_polls
        self.claims["replica"]["metadata"]["finalizers"] = ["ramen-protection"]

    def __call__(self, method, path, body=None, patch=False):
        if path.endswith("/persistentvolumeclaims/replica"):
            if method == "DELETE":
                self.calls.append((method, path, deepcopy(body)))
                self.claims["replica"]["metadata"]["deletionTimestamp"] = "now"
                return {}
            if (
                method == "GET"
                and "replica" in self.claims
                and "deletionTimestamp" in self.claims["replica"]["metadata"]
            ):
                self.polls += 1
                if self.release_after is not None and self.polls > self.release_after:
                    del self.claims["replica"]
                    self.volumes["replica"]["status"]["phase"] = "Released"
                    return None
        return super().__call__(method, path, body, patch)


def test_recovery_waits_for_ramen_and_never_strips_pvc_finalizers():
    api = HeldByRamenAPI(release_after_polls=3)
    recover_vrg_storage(
        "dr", "openshift-dr-ops", "gitops-vms", api, sleep=lambda _: None
    )
    assert "replica" not in api.claims
    assert not [
        1
        for method, path, body in api.calls
        if method == "PATCH"
        and "/persistentvolumeclaims/" in path
        and any(op.get("path") == "/metadata/finalizers" for op in body or [])
    ]


def test_recovery_fails_clearly_when_ramen_never_releases_the_claim(monkeypatch):
    monkeypatch.setenv("RAMENDR_RECOVERY_PVC_RELEASE_SECONDS", "15")
    api = HeldByRamenAPI(release_after_polls=None)
    with pytest.raises(CleanupError, match="PVCs are still Terminating"):
        recover_vrg_storage(
            "dr", "openshift-dr-ops", "gitops-vms", api, sleep=lambda _: None
        )
    assert api.claims["replica"]["metadata"]["finalizers"] == ["ramen-protection"]


def test_recovery_reads_claims_after_last_release_sleep(monkeypatch):
    monkeypatch.setenv("RAMENDR_RECOVERY_PVC_RELEASE_SECONDS", "15")
    api = HeldByRamenAPI(release_after_polls=3)
    recover_vrg_storage(
        "dr", "openshift-dr-ops", "gitops-vms", api, sleep=lambda _: None
    )
    assert "replica" not in api.claims


@pytest.mark.parametrize("change", ["uid", "usage"])
def test_final_release_read_preserves_identity_and_usage_checks(monkeypatch, change):
    monkeypatch.setenv("RAMENDR_RECOVERY_PVC_RELEASE_SECONDS", "15")
    api = HeldByRamenAPI()
    sleeps = []

    def sleep(_):
        sleeps.append(1)
        if len(sleeps) == 3:
            if change == "uid":
                api.claims["replica"]["metadata"]["uid"] = "replacement"
            else:
                api.mounted.add("replica")

    with pytest.raises(CleanupError, match="replaced|mounted"):
        recover_vrg_storage("dr", "openshift-dr-ops", "gitops-vms", api, sleep=sleep)


def test_partial_release_retry_cleans_previously_marked_pv_with_live_selected_claim():
    api = StorageAPI()
    # This PV's PVC disappeared during the previous attempt, while replica remains.
    previous = deepcopy(api.volumes["replica"])
    previous["metadata"].update(name="previous", uid="previous-pv")
    previous["metadata"]["labels"] = {
        "ramendr.openshift.io/cleanup-selected": "true",
        "ramendr.openshift.io/cleanup-claim-uid": "previous-uid",
        "ramendr.openshift.io/cleanup-vrg-uid": "vrg-uid",
    }
    previous["spec"]["claimRef"].update(name="previous", uid="previous-uid")
    previous["status"]["phase"] = "Released"
    api.volumes["previous"] = previous
    recover_vrg_storage(
        "dr", "openshift-dr-ops", "gitops-vms", api, sleep=lambda _: None
    )
    assert set(api.volumes) == {"independent"}


@pytest.mark.parametrize("replacement", ["vrg", "claim"])
def test_retry_rejects_replacement_authorization(tmp_path, monkeypatch, replacement):
    api = StorageAPI()
    state = tmp_path / "selection.json"

    # A timeout after marking leaves the original selection available for retry.
    def pending(*args, **kwargs):
        raise CleanupError("PVCs are still Terminating")

    with monkeypatch.context() as patch:
        patch.setattr("scripts.lib.cleanup_claims.cleanup_selected", pending)
        with pytest.raises(CleanupError, match="Terminating"):
            recover_vrg_storage(
                "dr", "openshift-dr-ops", "gitops-vms", api, recovery_state=state
            )
    if replacement == "vrg":
        api.vrg["metadata"]["uid"] = "replacement"
    else:
        api.claims["replica"]["metadata"]["uid"] = "replacement"
    api.calls.clear()
    with pytest.raises(CleanupError, match="[Aa]uthorized .*changed"):
        recover_vrg_storage(
            "dr", "openshift-dr-ops", "gitops-vms", api, recovery_state=state
        )
    assert all(method == "GET" for method, _, _ in api.calls)


def test_resume_without_authorization_cannot_select_a_new_vrg(tmp_path):
    api = StorageAPI()
    with pytest.raises(CleanupError, match="fresh stall decision"):
        recover_vrg_storage(
            "dr",
            "openshift-dr-ops",
            "gitops-vms",
            api,
            recovery_state=tmp_path / "missing.json",
            resume=True,
        )
    assert api.calls == []


def test_partial_timeout_retry_finishes_all_marked_volumes(tmp_path, monkeypatch):
    class SlowReleaseAPI(StorageAPI):
        def __call__(self, method, path, body=None, patch=False):
            if method == "DELETE" and "/persistentvolumeclaims/" in path:
                name = path.rsplit("/", 1)[-1]
                claim = self.claims[name]
                assert all(
                    claim["metadata"][k] == v for k, v in body["preconditions"].items()
                )
                claim["metadata"]["deletionTimestamp"] = "now"
                self._bump(claim)
                return {}
            return super().__call__(method, path, body, patch)

    api = SlowReleaseAPI()
    api.claims["second"] = deepcopy(api.claims["replica"])
    api.claims["second"]["metadata"].update(name="second", uid="second-uid")
    api.volumes["second"] = deepcopy(api.volumes["replica"])
    api.volumes["second"]["metadata"].update(name="second", uid="second-pv")
    api.volumes["second"]["spec"]["claimRef"].update(name="second", uid="second-uid")
    for name in ("replica", "second"):
        api.claims[name]["metadata"].update(
            ownerReferences=[], finalizers=["ramen-protection"]
        )
    monkeypatch.setenv("RAMENDR_RECOVERY_PVC_RELEASE_SECONDS", "0")
    state = tmp_path / "selection.json"

    def release(name):
        if name not in api.claims:
            return
        assert api.claims[name]["metadata"]["finalizers"] == ["ramen-protection"]
        del api.claims[name]
        api.volumes[name]["status"]["phase"] = "Released"
        api._bump(api.volumes[name])

    with pytest.raises(CleanupError, match="still Terminating"):
        recover_vrg_storage(
            "dr",
            "openshift-dr-ops",
            "gitops-vms",
            api,
            sleep=lambda _: release("replica"),
            recovery_state=state,
        )
    assert "second" in api.claims and "replica" in api.volumes
    recover_vrg_storage(
        "dr",
        "openshift-dr-ops",
        "gitops-vms",
        api,
        sleep=lambda _: release("second"),
        recovery_state=state,
        resume=True,
    )
    assert set(api.volumes) == {"independent"}
