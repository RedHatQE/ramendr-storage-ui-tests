"""Exercise the console entrypoint without an implicit repository sys.path."""

import os
from pathlib import Path
import subprocess
import sys


def test_pytest_collects_without_pythonpath(tmp_path):
    env = dict(
        os.environ,
        RAMENDR_ENV_FILE=str(tmp_path / "absent.env"),
        JIRA_REPORT_RESULTS="false",
        JIRA_REPORT_DRY_RUN="true",
    )
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [
            str(Path(sys.executable).parent / "pytest"),
            "tests/ui/sanity",
            "--collect-only",
            "-q",
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "3 tests collected" in result.stdout
