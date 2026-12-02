import os
import sys
from pathlib import Path

import pytest

# Force Qt's offscreen backend for the whole suite, before anything can import
# PyQt5. Without it, constructing a widget on a headless box (WSL, CI, ssh)
# SEGFAULTS the whole pytest process — you get a bare "Extension modules: …"
# faulthandler dump and no test results, which reads like a catastrophic
# failure rather than a missing display. Individual test modules used to set
# this themselves, so whether the run survived depended on which file imported
# Qt first; conftest is loaded before every test module, so this covers all of
# them. setdefault, so an explicit QT_QPA_PLATFORM still wins (e.g. running a
# GUI test on a real display).
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Ensure the src directory is on the Python path for imports
ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# These modules are interactive debug *scripts*, not pytest unit tests. Their
# ``test_*`` functions take a live ``main_window`` / ``app`` / ``controller``
# (a connected microscope GUI) — pytest would otherwise mis-collect them and
# treat those parameters as missing fixtures, producing collection errors.
# They are kept on disk because src/py2flamingo/main_window.py and
# tests/run_3d_voxel_test.py import their entry-point functions to drive the
# manual debug flow from the Connection tab.
#
# ``pytest_ignore_collect`` (unlike ``collect_ignore``) is consulted even when
# these files are passed explicitly on the command line, so they stay excluded
# in every invocation.
_DEBUG_SCRIPT_NAMES = {
    "test_3d_voxel_rotation.py",
    "test_3d_voxel_movement.py",
    "test_3d_movement_simple.py",
}


def pytest_ignore_collect(collection_path, config):
    # Firstresult hook: return True to ignore, or None to defer to other
    # mechanisms (e.g. the ``--ignore`` CLI flag). Returning False here would
    # *override* --ignore and force-collect everything, so only return True.
    if collection_path.name in _DEBUG_SCRIPT_NAMES:
        return True
    return None


def pytest_collection_modifyitems(config, items):
    # Belt-and-suspenders: pytest still collects a file's ``test_*`` functions
    # when that file is passed explicitly on the command line (bypassing
    # ``pytest_ignore_collect``). Drop any items that slipped through from the
    # debug scripts so they never reach fixture setup.
    kept = []
    removed = []
    for item in items:
        if Path(str(item.fspath)).name in _DEBUG_SCRIPT_NAMES:
            removed.append(item)
        else:
            kept.append(item)
    if removed:
        config.hook.pytest_deselected(items=removed)
        items[:] = kept


@pytest.fixture(autouse=True)
def _reset_stage_motion_gate():
    """Never let one test's blocked stage leak into the next.

    `stage_motion_gate` is module-level state, set as a side effect of
    constructing or reloading a `ConfigurationService`. A test that connects to
    a deliberately unconfigured scope (e.g. the reload tests) leaves motion
    blocked, and any later test that moves would then fail for a reason that has
    nothing to do with it — an order-dependent failure, which is the worst kind
    to debug. Reset before and after every test.
    """
    from py2flamingo.services import stage_motion_gate

    def reset():
        stage_motion_gate.set_motion_blocked(None)
        stage_motion_gate.clear_emergency_stop()
        stage_motion_gate._stop_hooks.clear()

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def _reset_server_stage_limits():
    """The server soft limits stored at connect are module-level state too
    (services/server_stage_limits); a test that connected to the synthetic
    scope must not narrow the next test's stage limits."""
    from py2flamingo.services import server_stage_limits

    server_stage_limits.clear()
    yield
    server_stage_limits.clear()


@pytest.fixture(autouse=True)
def _reset_camera_binning():
    """The camera binning published to configs/config_loader is module-level
    state: a test that set 2x2 must not double the next test's pixel size."""
    from py2flamingo.configs import config_loader

    def reset():
        if config_loader._camera_binning != (1, 1):
            config_loader._camera_binning = (1, 1)
            config_loader.invalidate_hardware_config()

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def _reset_stage_command_dedup():
    """The moves in flight (services/stage_command_dedup) are module-level
    state: a test that sent a move and never saw it stop must not make the
    next test's identical move a dropped duplicate."""
    from py2flamingo.services import stage_command_dedup

    stage_command_dedup.reset()
    yield
    stage_command_dedup.reset()
