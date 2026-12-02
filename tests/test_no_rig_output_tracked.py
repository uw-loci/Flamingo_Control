"""No file the running app writes is tracked in git.

Verification reports, their 8 MB images and the server's settings document
were committed from the microscope computer and pushed three times. The check
is ``scripts/check_no_rig_output.py``; it also runs as a pre-commit hook.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import check_no_rig_output as check  # noqa: E402


def test_the_patterns_catch_what_was_pushed():
    pushed = [
        "verification/princess_20261121_170145/report.json",
        "verification/princess_20261121_170145/target_current_position.tif",
        "microscope_settings/SystemMetaData.txt",
        "microscope_settings/progress_timing_cache.json",
    ]
    assert check.offenders(pushed) == pushed


def test_source_is_not_caught():
    source = [
        "src/py2flamingo/verification/checks.py",
        "microscope_settings/princess_settings.json",
        "docs/images/workflow.PNG",
    ]
    assert check.offenders(source) == []


def test_nothing_the_app_writes_is_tracked():
    if not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    out = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "check_no_rig_output.py")],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stdout
