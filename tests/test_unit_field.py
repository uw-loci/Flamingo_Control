"""Units sit beside number fields, not inside them."""

from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def app():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_with_unit_clears_the_suffix_and_shows_the_unit_outside(app):
    from PyQt5.QtWidgets import QDoubleSpinBox, QLabel

    from py2flamingo.views.widgets.unit_field import FIELD_WIDTH_PX, with_unit

    spin = QDoubleSpinBox()
    spin.setSuffix(" µm nominal move")
    spin.setValue(50)
    row = with_unit(spin, "µm")
    assert spin.suffix() == ""
    assert spin.text() == "50.00"
    assert spin.width() == FIELD_WIDTH_PX
    assert [w.text() for w in row.findChildren(QLabel)] == ["µm"]


def test_the_pixel_calibrator_has_only_numbers_in_its_fields(app):
    from PyQt5.QtWidgets import QAbstractSpinBox

    from py2flamingo.views.dialogs.pixel_calibrator_dialog import (
        PixelCalibratorDialog,
    )

    dialog = PixelCalibratorDialog(app=None)
    try:
        spins = dialog.findChildren(QAbstractSpinBox)
        assert len(spins) == 5
        for spin in spins:
            float(spin.text())  # raises if words share the field
    finally:
        dialog.deleteLater()
