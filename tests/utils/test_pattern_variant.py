import tests.utils.pattern_variant as pv


def test_odf_variant_is_default_qe_mixed_fleet(monkeypatch):
    monkeypatch.delenv("PATTERN_VARIANT", raising=False)
    import importlib

    importlib.reload(pv)
    assert pv.PATTERN_VARIANT == "odf"
    assert pv.is_qe_mixed_fleet()
    assert pv.is_v13_variant()
    assert not pv.is_partner_variant()
    assert pv.has_odf_mirrorpeer()
    assert pv.has_edge_vms()
    assert pv.has_vm_drpc()
    assert not pv.has_s4_storage()
    assert pv.hub_argocd_namespace() == "vp-gitops"
    assert pv.hub_pattern_app_name() == "ramendr-starter-kit-odf"


def test_drpartner_s4_has_s3_without_odf_or_vms(monkeypatch):
    monkeypatch.setattr(pv, "PATTERN_VARIANT", "drpartner-s4")
    assert pv.is_partner_variant()
    assert pv.has_s4_storage()
    assert not pv.has_odf_mirrorpeer()
    assert not pv.has_edge_vms()
    assert not pv.has_vm_drpc()
    assert not pv.is_minimal_variant()
    assert pv.hub_argocd_namespace() == "vp-gitops"
    assert pv.hub_pattern_app_name() == "ramendr-starter-kit-drpartner-s4"


def test_drpartner_minimal_has_neither_s4_nor_odf(monkeypatch):
    monkeypatch.setattr(pv, "PATTERN_VARIANT", "drpartner-minimal")
    assert pv.is_partner_variant()
    assert pv.is_minimal_variant()
    assert not pv.has_s4_storage()
    assert not pv.has_odf_mirrorpeer()
    assert not pv.has_edge_vms()
    assert not pv.has_vm_drpc()
    assert pv.hub_argocd_namespace() == "vp-gitops"
    assert pv.hub_pattern_app_name() == "ramendr-starter-kit-minimal"


def test_drpolicy_names_default_and_env_override(monkeypatch):
    import importlib

    try:
        with monkeypatch.context() as env:
            env.delenv("RAMENDR_VM_DRPOLICY", raising=False)
            env.delenv("RAMENDR_NOVM_DRPOLICY", raising=False)
            importlib.reload(pv)
            assert pv.vm_drpolicy_name() == "5m-vm"
            assert pv.novm_drpolicy_name() == "5m-novm"

            env.setenv("RAMENDR_VM_DRPOLICY", "10m-vm")
            env.setenv("RAMENDR_NOVM_DRPOLICY", "10m-novm")
            importlib.reload(pv)
            assert pv.vm_drpolicy_name() == "10m-vm"
            assert pv.novm_drpolicy_name() == "10m-novm"
    finally:
        # The context restores the original environment before module reload,
        # including when an assertion above fails.
        importlib.reload(pv)


def test_policy_test_restores_overrides_even_on_assertion_failure(monkeypatch):
    import importlib

    import pytest

    original_reload = importlib.reload
    try:
        with monkeypatch.context() as env:
            env.setenv("RAMENDR_VM_DRPOLICY", "17m-vm")
            env.setenv("RAMENDR_NOVM_DRPOLICY", "19m-novm")
            original_reload(pv)
            calls = []

            def reload_with_failure(module):
                calls.append(module)
                result = original_reload(module)
                if len(calls) == 2:
                    raise AssertionError("simulated assertion failure")
                return result

            env.setattr(importlib, "reload", reload_with_failure)
            with pytest.raises(AssertionError, match="simulated assertion failure"):
                test_drpolicy_names_default_and_env_override(monkeypatch)
            assert pv.vm_drpolicy_name() == "17m-vm"
            assert pv.novm_drpolicy_name() == "19m-novm"
    finally:
        original_reload(pv)
