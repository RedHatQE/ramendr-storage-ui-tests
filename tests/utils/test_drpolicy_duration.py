"""DRPolicy duration parsing stays consistent between Python and shell callers."""

import os
from pathlib import Path
import subprocess

import pytest

from tests.utils.dr_validation import drpolicy_interval_seconds, parse_duration_seconds

LIB = Path(__file__).resolve().parents[2] / "scripts/dr-validation/lib.sh"


@pytest.mark.parametrize(
    "raw,seconds",
    [
        ("1d", 86400),
        ("1.5d", 129600),
        ("1d2h30m", 95400),
        ("5m", 300),
        ("500ms", 0.5),
        ("", None),
        ("1day", None),
    ],
)
def test_python_and_shell_parse_policy_durations(raw, seconds):
    assert parse_duration_seconds(raw) == seconds
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; dr_validation_duration_to_seconds "$2"',
            "test",
            str(LIB),
            raw,
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    if seconds is None:
        assert result.returncode != 0
    else:
        assert result.returncode == 0, result.stderr
        assert int(result.stdout) == int(seconds)


@pytest.mark.parametrize(
    "raw,exit_code,expected", [("1d", 0, 86400), ("invalid", 0, 300), ("", 1, 300)]
)
def test_policy_lookup_uses_days_and_retains_shell_fallback(
    monkeypatch, raw, exit_code, expected
):
    from tests.utils import dr_validation

    with monkeypatch.context() as patch:
        patch.setattr(
            dr_validation.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess([], exit_code, raw, ""),
        )
        assert drpolicy_interval_seconds(kubeconfig="fake", policy_name="test") == (
            86400 if raw == "1d" else None
        )
    # Use the real subprocess for the shell path, with a fake oc function.
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "DR_VALIDATION_MAX_RPO_SECONDS",
            "DR_VALIDATION_MAX_RPO_FALLBACK_SECONDS",
        }
    }
    env.update(TEST_INTERVAL=raw, TEST_EXIT=str(exit_code))
    result = subprocess.run(
        [
            "bash",
            "-c",
            """source "$1"
oc() {
  if [[ "$2" == drpolicy ]]; then printf '%s' "$TEST_INTERVAL"; return "$TEST_EXIT"; fi
  echo test
}
dr_validation_max_rpo_seconds
""",
            "test",
            str(LIB),
        ],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert int(result.stdout) == expected
