"""Neither the pixel calibrator nor PSF Analysis invents a pixel size or Z step.

Both used to start from 0.406 µm (and PSF Analysis from a 4 µm Z step), values
that describe one old objective and one old acquisition.
"""

import os
import tempfile
from pathlib import Path
from unittest import mock

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def test_the_calibrator_will_not_size_its_first_move_from_a_guess():
    from py2flamingo.services.pixel_calibration_service import PixelCalibrationService

    moves = []
    with tempfile.TemporaryDirectory() as d:
        svc = PixelCalibrationService(calibration_file=str(Path(d) / "cal.json"))
        with pytest.raises(ValueError, match="Move size"):
            svc.run_sweep(
                move_relative=lambda axis, mm: moves.append((axis, mm)),
                get_position=lambda axis: 10.0,
                grab_frame=lambda: np.random.default_rng(0).random((256, 256)),
            )
    assert moves == []  # the stage was never moved


@pytest.fixture
def psf_dialog():
    pytest.importorskip("PyQt5")
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(
        []
    )  # noqa: F841 - must outlive the dialog
    from py2flamingo.views.dialogs import psf_analysis_dialog as mod

    # No hardware config to prefill from: the fields must say so, not guess.
    with mock.patch(
        "py2flamingo.configs.config_loader.get_hardware_config",
        side_effect=RuntimeError("no config"),
    ):
        dlg = mod.PSFAnalysisDialog()
    yield dlg
    dlg.deleteLater()
    del app


def test_psf_analysis_starts_with_pixel_size_and_z_step_not_set(psf_dialog):
    d = psf_dialog
    assert d._xy_um.value() == 0 and d._xy_um.specialValueText() == "not set"
    assert d._z_um.value() == 0 and d._z_um.specialValueText() == "not set"


def test_psf_analysis_cannot_run_until_both_are_set(psf_dialog):
    from py2flamingo.psf_analysis.batch import StackInput

    d = psf_dialog
    # As if a file without a voxel size had been added.
    d._stacks = [
        StackInput(
            "beads.tif",
            lambda: np.zeros((4, 8, 8), np.uint16),
            (None, None, None),
            {"xy": "not in the file", "z": "not in the file"},
        )
    ]
    d._fill_stack_table()
    assert not d._run_btn.isEnabled()
    d._xy_um.setValue(0.5)
    assert not d._run_btn.isEnabled()
    d._z_um.setValue(2.0)
    assert d._run_btn.isEnabled()
