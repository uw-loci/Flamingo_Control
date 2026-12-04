"""A number field with its unit beside it, not inside it.

A spin box suffix sits in the same box as the number being typed, so the
cursor has to be placed around words that cannot be edited. ``with_unit`` puts
the unit in a gray label to the right of a fixed-width field instead.
"""

from __future__ import annotations

from PyQt5.QtWidgets import QAbstractSpinBox, QHBoxLayout, QLabel, QWidget

#: Wide enough for "20000.00" and the arrows.
FIELD_WIDTH_PX = 110
UNIT_STYLE = "color: gray;"


def with_unit(
    spin: QAbstractSpinBox, unit: str, width: int = FIELD_WIDTH_PX
) -> QWidget:
    """Return a row holding ``spin`` at ``width`` px and ``unit`` after it.

    Any suffix on ``spin`` is removed. The label follows the spin box's
    enabled state because the row is disabled with it by the caller, or stays
    gray either way.
    """
    spin.setSuffix("")
    spin.setFixedWidth(width)
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    layout.addWidget(spin)
    label = QLabel(unit)
    label.setStyleSheet(UNIT_STYLE)
    layout.addWidget(label)
    layout.addStretch(1)
    return row
