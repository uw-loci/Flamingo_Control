#!/usr/bin/env python3
"""Refuse files the microscope computer writes, before they reach a commit.

The app saves verification reports (with an 8 MB image each) and the server's
settings document while it runs. They were committed from the rig and pushed
to the public repository three times in 2026-11/12. ``.gitignore`` lists them,
but an ignore rule does nothing for a file that is already tracked or was
added with ``git add -f``, and a merge can drop the rule itself.

Usage: ``check_no_rig_output.py FILE...`` (the pre-commit hook passes the
staged files), or with no arguments to check every tracked file (the test in
``tests/test_no_rig_output_tracked.py`` and CI do this). Exit 1 names each
file and the command that fixes it.
"""

from __future__ import annotations

import fnmatch
import subprocess
import sys

#: Path patterns (fnmatch, forward slashes) that are rig output, never source.
RIG_OUTPUT = (
    "verification/*",
    "microscope_settings/SystemMetaData.txt",
    "microscope_settings/progress_timing_cache.json",
    "microscope_settings/stitching_timing_cache.json",
    "*.tif",
    "*.tiff",
    "*.raw",
)


def offenders(paths) -> list:
    return [
        p
        for p in (str(p).replace("\\", "/") for p in paths)
        if any(fnmatch.fnmatch(p, pattern) for pattern in RIG_OUTPUT)
    ]


def main(argv) -> int:
    paths = (
        argv
        or subprocess.run(
            ["git", "ls-files"], capture_output=True, text=True, check=True
        ).stdout.splitlines()
    )
    bad = offenders(paths)
    if not bad:
        return 0
    print("Files written by the running app must not be committed:")
    for path in bad[:20]:
        print(f"  {path}")
    if len(bad) > 20:
        print(f"  ... and {len(bad) - 20} more")
    print(
        "\nFix: git rm -r --cached <those paths>, then commit. The files stay on "
        "disk. On the microscope computer, do not commit at all: update with\n"
        "  git fetch origin\n  git reset --keep origin/main"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
