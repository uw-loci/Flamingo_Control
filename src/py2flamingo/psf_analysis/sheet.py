"""Light-sheet thickness across the field: waist, its position, Rayleigh range.

A Gaussian light sheet is thinnest at its waist and widens along the direction
it travels:

    FWHM(p) = FWHM0 * sqrt(1 + ((p - p0) / z_R)**2)

``p`` is the position along the propagation axis, ``FWHM0`` the waist
thickness, ``p0`` the waist position and ``z_R`` the Rayleigh range, where the
thickness has grown by sqrt(2). The usable sheet length is usually quoted as
2 z_R (Dean et al. 2015, Biophys J, doi:10.1016/j.bpj.2015.05.013).

Which image axis the sheet travels along differs between microscopes, so both
are fitted and the one along which thickness changes is reported. A sheet whose
thickness does not change across the field (an axially swept sheet, or a waist
far longer than the field) is reported as flat, with no waist.

Beads from different tiles and acquisitions can be pooled: the sheet is fixed
relative to the camera frame, so positions are taken within the frame.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

import numpy as np
from scipy.optimize import curve_fit

logger = logging.getLogger(__name__)

MIN_BEADS = 6


@dataclass
class SheetProfile:
    """Thickness of one light sheet across the field of view.

    Attributes:
        axis: image axis along which the thickness changes ("x" or "y").
        n_beads: beads used.
        median_fwhm_um: median thickness over those beads.
        flat: True if thickness does not change measurably across the field;
            the waist fields are then None.
        waist_fwhm_um: thickness at the waist (FWHM).
        waist_position_um: waist position along ``axis``, from the frame edge.
        rayleigh_range_um: distance from the waist where thickness is sqrt(2)
            times the waist thickness.
        waist_outside_field: the fitted waist lies outside the imaged field, so
            its thickness and position are extrapolated.
        r_squared: fit quality of the widening model along ``axis``.
        field_um: (start, end) of bead positions along ``axis``.
    """

    axis: str
    n_beads: int
    median_fwhm_um: float
    flat: bool
    waist_fwhm_um: Optional[float]
    waist_position_um: Optional[float]
    rayleigh_range_um: Optional[float]
    waist_outside_field: bool
    r_squared: float
    field_um: Tuple[float, float]

    @property
    def length_um(self) -> Optional[float]:
        """Sheet length, 2 x Rayleigh range."""
        return 2.0 * self.rayleigh_range_um if self.rayleigh_range_um else None

    def describe(self) -> str:
        """One or two sentences for the user."""
        if self.flat:
            return (
                f"Thickness {self.median_fwhm_um:.2f} µm (median of {self.n_beads} "
                f"beads), with no measurable change across the field."
            )
        if self.waist_outside_field:
            lo, hi = self.field_um
            f_lo, f_hi = (
                float(
                    thickness_model(
                        p,
                        self.waist_fwhm_um,
                        self.waist_position_um,
                        self.rayleigh_range_um,
                    )
                )
                for p in (lo, hi)
            )
            return (
                f"Thickness changes across the field: {f_lo:.2f} µm at "
                f"{self.axis.upper()} = {lo:.0f} µm to {f_hi:.2f} µm at {hi:.0f} µm "
                f"({self.n_beads} beads, R² {self.r_squared:.2f}). The thinnest point "
                f"lies outside the imaged field, so the waist and the Rayleigh range "
                f"cannot be measured from these beads."
            )
        return (
            f"Waist {self.waist_fwhm_um:.2f} µm thick at {self.axis.upper()} = "
            f"{self.waist_position_um:.0f} µm; Rayleigh range {self.rayleigh_range_um:.0f} µm, "
            f"sheet length (2 x Rayleigh range) {self.length_um:.0f} µm "
            f"({self.n_beads} beads, R² {self.r_squared:.2f})."
        )


def thickness_model(p, f0, p0, zr):
    """Sheet FWHM at position ``p``: waist FWHM ``f0`` at ``p0``, Rayleigh range ``zr``."""
    return f0 * np.sqrt(1.0 + ((p - p0) / zr) ** 2)


def _fit_axis(pos: np.ndarray, fwhm: np.ndarray):
    """(params, r_squared) of the widening model, or None if it does not fit."""
    span = float(pos.max() - pos.min())
    if span <= 0:
        return None
    i_min = int(np.argmin(fwhm))
    p_init = [float(fwhm.min()), float(pos[i_min]), span / 2.0]
    lower = [1e-6, float(pos.min()) - 2 * span, span / 100.0]
    upper = [float(fwhm.max()) * 2, float(pos.max()) + 2 * span, span * 100.0]
    try:
        popt, _ = curve_fit(
            thickness_model, pos, fwhm, p0=p_init, bounds=(lower, upper), maxfev=20000
        )
    except (RuntimeError, ValueError) as e:
        logger.debug("Sheet widening fit failed: %s", e)
        return None
    resid = fwhm - thickness_model(pos, *popt)
    ss_tot = float(np.sum((fwhm - fwhm.mean()) ** 2))
    r2 = 1.0 - float(np.sum(resid**2)) / ss_tot if ss_tot > 0 else 0.0
    return popt, r2


def fit_sheet_profile(
    points: Iterable[Tuple[float, float, float]],
    axis: Optional[str] = None,
) -> Optional[SheetProfile]:
    """Fit thickness against position for one light sheet.

    Args:
        points: (x_um, y_um, sheet_fwhm_um) per bead, positions within the
            camera frame. Beads from one illumination side and wavelength only.
        axis: "x" or "y" to fix the propagation axis; None chooses the axis
            along which the widening model explains the most.

    Returns:
        A :class:`SheetProfile`, or None with fewer than ``MIN_BEADS`` beads.
    """
    data = np.asarray(
        [p for p in points if p[2] is not None and np.isfinite(p[2])], dtype=float
    ).reshape(-1, 3)
    if len(data) < MIN_BEADS:
        return None
    fwhm = data[:, 2]
    fits = {}
    for name, col in (("x", 0), ("y", 1)):
        if axis is not None and name != axis:
            continue
        fit = _fit_axis(data[:, col], fwhm)
        if fit is not None:
            fits[name] = (fit, col)
    median = float(np.median(fwhm))
    if not fits:
        return SheetProfile(
            axis or "x",
            len(data),
            median,
            True,
            None,
            None,
            None,
            False,
            0.0,
            (0.0, 0.0),
        )
    name = max(fits, key=lambda k: fits[k][0][1])
    (popt, r2), col = fits[name]
    pos = data[:, col]
    lo, hi = float(pos.min()), float(pos.max())
    span = hi - lo
    f0, p0, zr = (float(v) for v in popt)

    # Flat: the model explains little, or the thickness changes by under 10%
    # across the imaged field.
    across = thickness_model(np.linspace(lo, hi, 200), f0, p0, zr)
    widening = float(across.max() / across.min()) - 1.0
    flat = r2 < 0.3 or widening < 0.10 or zr >= 50 * span
    if flat:
        return SheetProfile(
            name, len(data), median, True, None, None, None, False, r2, (lo, hi)
        )
    return SheetProfile(
        axis=name,
        n_beads=len(data),
        median_fwhm_um=median,
        flat=False,
        waist_fwhm_um=f0,
        waist_position_um=p0,
        rayleigh_range_um=zr,
        waist_outside_field=not (lo <= p0 <= hi),
        r_squared=r2,
        field_um=(lo, hi),
    )


def sheet_points(results: Sequence) -> List[Tuple[float, float, float]]:
    """(x_um, y_um, sheet_fwhm_um) for accepted beads with a usable sheet value."""
    out = []
    for r in results:
        vz, vy, vx = r.voxel_size_um
        for b in r.accepted:
            if b.sheet_fwhm_um is not None:
                out.append(
                    (
                        b.centroid_voxel[2] * vx,
                        b.centroid_voxel[1] * vy,
                        b.sheet_fwhm_um,
                    )
                )
    return out
