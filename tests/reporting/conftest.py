"""Shared fixtures for tests/reporting/."""

from __future__ import annotations

import pytest

from reporting.jira_results import _generated_run_id


@pytest.fixture(autouse=True)
def _isolated_session_run_id_cache():
    """Clear reporting.jira_results' process-wide fallback run id cache
    before and after every test in this directory.

    Without this, one test exercising the no-``$JIRA_RUN_ID``-set fallback
    path (``get_session_run_id()``) could leak its generated id into a
    later, unrelated test's assertions -- the cache is deliberately
    process-wide (see its docstring) so it must be cleared at test
    boundaries here.
    """
    _generated_run_id.cache_clear()
    yield
    _generated_run_id.cache_clear()


@pytest.fixture(autouse=True)
def _mock_cluster_versions(monkeypatch):
    """Reporting unit tests must never contact clusters."""
    from reporting import versions

    versions.get_session_versions.cache_clear()
    for name in ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    def unavailable(*args, **kwargs):
        raise AssertionError("mocked cluster unavailable")

    monkeypatch.setattr(versions, "run_oc", unavailable)
    for name in (
        "RAMENDR_ODF_CSV_PREFIX",
        "RAMENDR_ODF_VERSION",
        "RAMENDR_OCP_VERSION",
        "RAMENDR_EXPECTED_OCP_VERSION",
        "JIRA_REPORT_BLOCKED",
    ):
        monkeypatch.delenv(name, raising=False)
    yield
    versions.get_session_versions.cache_clear()
