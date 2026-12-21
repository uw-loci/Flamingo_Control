"""Data models for PSF (point spread function) analysis.

Part of the self-contained ``psf_analysis`` package: no imports from the rest of
py2flamingo, so the package can later be split into a standalone repo (the same
path the stitcher took).

Credit / provenance
-------------------
The analysis this package implements is a reimplementation of the approach in
`mesoSPIM-PSFanalysis <https://github.com/mesoSPIM/mesoSPIM-PSFanalysis>`_
(MIT licensed), which is itself adapted from Nick Sofroniew's ``psf`` package
(https://github.com/sofroniewn/psf, MIT). We reimplement rather than vendor the
code, but the algorithm — detect well-separated beads, fit Gaussians per axis,
report FWHM = 2.3548·sigma — is theirs. See ``NOTICE`` in this package.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

# FWHM of a Gaussian = 2*sqrt(2*ln2) * sigma. Same constant mesoSPIM/psf use.
FWHM_PER_SIGMA = 2.3548200450309493

# A Gaussian beam's 1/e^2 intensity diameter (2 w0) is this many times its
# intensity FWHM: 2 / sqrt(2 ln 2).
ONE_OVER_E2_PER_FWHM = 1.6986436005760381


def bead_corrected_fwhm(
    fwhm_um: Optional[float], bead_diameter_um: Optional[float]
) -> Optional[float]:
    """FWHM with the bead's own size removed.

    A uniform sphere of diameter d adds variance d**2 / 20 along any axis, and
    variances add under convolution: sigma_psf**2 = sigma_measured**2 - d**2/20.

    Args:
        fwhm_um: measured FWHM.
        bead_diameter_um: bead diameter; None or 0 returns ``fwhm_um`` unchanged.

    Returns:
        The corrected FWHM, or None if ``fwhm_um`` is None or the bead is too
        large for the correction to mean anything (variance would go negative).
    """
    if fwhm_um is None or not bead_diameter_um:
        return fwhm_um
    var = (fwhm_um / FWHM_PER_SIGMA) ** 2 - bead_diameter_um**2 / 20.0
    return FWHM_PER_SIGMA * float(np.sqrt(var)) if var > 0 else None


@dataclass
class AxisFit:
    """Result of a 1-D Gaussian fit of one bead profile along one axis.

    The intensity model fitted (via ``scipy.optimize.curve_fit``) is
    ``amplitude * exp(-(x - mu)**2 / (2*sigma**2)) + offset`` with ``x`` in
    pixels. ``fwhm_um`` applies the per-axis voxel size so anisotropic stacks
    (Flamingo Z-step is typically much coarser than the XY pixel) are reported
    correctly per axis.

    Attributes:
        amplitude / mu_px / sigma_px / offset: fitted parameters (mu, sigma in px)
        fwhm_um: FWHM in micrometers (``FWHM_PER_SIGMA * sigma_px * scale_um``)
        r_squared: goodness of fit (1.0 = perfect)
        fwhm_err_um: standard error of ``fwhm_um`` from the fit, or None
        coords_px / profile / fit_curve: arrays for plotting (not serialized)
    """

    amplitude: float
    mu_px: float
    sigma_px: float
    offset: float
    fwhm_um: float
    r_squared: float
    coords_px: Optional[np.ndarray] = field(default=None, repr=False)
    profile: Optional[np.ndarray] = field(default=None, repr=False)
    fit_curve: Optional[np.ndarray] = field(default=None, repr=False)
    fwhm_err_um: Optional[float] = None

    @property
    def fwhm_px(self) -> float:
        """FWHM in samples (pixels or Z planes): how finely it was sampled."""
        return FWHM_PER_SIGMA * self.sigma_px

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the scalar parameters only (arrays are for plotting)."""
        return {
            "amplitude": self.amplitude,
            "mu_px": self.mu_px,
            "sigma_px": self.sigma_px,
            "offset": self.offset,
            "fwhm_um": self.fwhm_um,
            "r_squared": self.r_squared,
        }


@dataclass
class PSFBead:
    """Per-bead PSF measurement.

    Attributes:
        bead_id: sequential id (detection order)
        centroid_voxel: bead center in voxel coords (z, y, x)
        fits: per-axis :class:`AxisFit` keyed by ``"x"``/``"y"``/``"z"``
        accepted: whether the bead passed all quality gates
        reject_reason: why the bead was rejected (None if accepted)
        sheet: fit of the bead's light summed over each plane against Z; its
            FWHM is the light-sheet thickness at this bead
        sheet_flag: why the sheet thickness should not be trusted, or None
        notes: other cautions (for example an undersampled axis)
        focus_fwhm_x_um / focus_fwhm_y_um: lateral FWHM at that axis's own
            sharpest plane; differs from the peak-plane value when X and Y
            come into focus at different depths (astigmatism)
        focus_z_x_um / focus_z_y_um: Z (um, from the stack's first plane) of
            those sharpest planes
    """

    bead_id: int
    centroid_voxel: Tuple[float, float, float]  # (z, y, x)
    fits: Dict[str, AxisFit] = field(default_factory=dict)
    accepted: bool = True
    reject_reason: Optional[str] = None
    sheet: Optional[AxisFit] = None
    sheet_flag: Optional[str] = None
    notes: List[str] = field(default_factory=list)
    focus_fwhm_x_um: Optional[float] = None
    focus_fwhm_y_um: Optional[float] = None
    focus_z_x_um: Optional[float] = None
    focus_z_y_um: Optional[float] = None

    @property
    def astigmatism_um(self) -> Optional[float]:
        """Z of the sharpest X profile minus Z of the sharpest Y profile (um)."""
        if self.focus_z_x_um is None or self.focus_z_y_um is None:
            return None
        return self.focus_z_x_um - self.focus_z_y_um

    @property
    def sheet_fwhm_um(self) -> Optional[float]:
        """Light-sheet thickness (FWHM) at this bead, if measured and usable."""
        if self.sheet is None or self.sheet_flag is not None:
            return None
        return self.sheet.fwhm_um

    def _fwhm(self, axis: str) -> Optional[float]:
        fit = self.fits.get(axis)
        return fit.fwhm_um if fit is not None else None

    @property
    def fwhm_x_um(self) -> Optional[float]:
        return self._fwhm("x")

    @property
    def fwhm_y_um(self) -> Optional[float]:
        return self._fwhm("y")

    @property
    def fwhm_z_um(self) -> Optional[float]:
        return self._fwhm("z")

    def to_dict(self) -> Dict[str, Any]:
        """JSON/CSV-compatible dict (scalars only)."""
        return {
            "bead_id": self.bead_id,
            "z_voxel": self.centroid_voxel[0],
            "y_voxel": self.centroid_voxel[1],
            "x_voxel": self.centroid_voxel[2],
            "fwhm_x_um": self.fwhm_x_um,
            "fwhm_y_um": self.fwhm_y_um,
            "fwhm_z_um": self.fwhm_z_um,
            "r2_x": self.fits["x"].r_squared if "x" in self.fits else None,
            "r2_y": self.fits["y"].r_squared if "y" in self.fits else None,
            "r2_z": self.fits["z"].r_squared if "z" in self.fits else None,
            "sheet_fwhm_um": self.sheet.fwhm_um if self.sheet is not None else None,
            "sheet_1e2_um": (
                self.sheet.fwhm_um * ONE_OVER_E2_PER_FWHM
                if self.sheet is not None
                else None
            ),
            "sheet_flag": self.sheet_flag,
            "focus_fwhm_x_um": self.focus_fwhm_x_um,
            "focus_fwhm_y_um": self.focus_fwhm_y_um,
            "astigmatism_um": self.astigmatism_um,
            "accepted": self.accepted,
            "reject_reason": self.reject_reason,
            "notes": "; ".join(self.notes),
        }


# CSV column order for :func:`write_csv`.
_CSV_COLUMNS = [
    "stack",
    "bead_id",
    "x_um",
    "y_um",
    "z_um",
    "z_voxel",
    "y_voxel",
    "x_voxel",
    "fwhm_x_um",
    "fwhm_y_um",
    "fwhm_z_um",
    "r2_x",
    "r2_y",
    "r2_z",
    "sheet_fwhm_um",
    "sheet_1e2_um",
    "sheet_flag",
    "focus_fwhm_x_um",
    "focus_fwhm_y_um",
    "astigmatism_um",
    "accepted",
    "reject_reason",
    "notes",
]


@dataclass
class PSFResult:
    """Output of :meth:`PSFAnalysisService.analyze`.

    Attributes:
        beads: all beads (accepted and rejected)
        voxel_size_um: (z, y, x) voxel size used, in micrometers
        n_detected: number of candidate beads detected before quality gates
        label: which stack this is (file name or acquisition tile/channel/side)
        bead_diameter_um: bead diameter used for the size correction, or None
        sources: where the voxel size came from, keyed "xy" and "z"
        warnings: cautions about the whole stack (Z step, repeated planes)
    """

    beads: List[PSFBead] = field(default_factory=list)
    voxel_size_um: Tuple[float, float, float] = (1.0, 1.0, 1.0)
    n_detected: int = 0
    label: str = ""
    bead_diameter_um: Optional[float] = None
    sources: Dict[str, str] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)

    @property
    def accepted(self) -> List[PSFBead]:
        return [b for b in self.beads if b.accepted]

    @property
    def n_accepted(self) -> int:
        return len(self.accepted)

    def summary(self) -> Dict[str, Optional[float]]:
        """Mean/median/std per measure across accepted beads.

        Keys are ``fwhm_{x,y,z}_um_{mean,median,std}``,
        ``sheet_fwhm_um_{mean,median,std}`` (beads with a usable sheet
        measurement) and ``n_accepted``. With a bead diameter set, also
        ``fwhm_{x,y,z}_um_median_bead_corrected``. A value is None when no
        accepted bead has it.
        """
        out: Dict[str, Optional[float]] = {"n_accepted": float(self.n_accepted)}
        measures = {
            "fwhm_x_um": lambda b: b.fwhm_x_um,
            "fwhm_y_um": lambda b: b.fwhm_y_um,
            "fwhm_z_um": lambda b: b.fwhm_z_um,
            "sheet_fwhm_um": lambda b: b.sheet_fwhm_um,
            "focus_fwhm_x_um": lambda b: b.focus_fwhm_x_um,
            "focus_fwhm_y_um": lambda b: b.focus_fwhm_y_um,
            "astigmatism_um": lambda b: b.astigmatism_um,
        }
        for key, get in measures.items():
            vals = [v for v in (get(b) for b in self.accepted) if v is not None]
            arr = np.asarray(vals, dtype=float)
            out[f"{key}_mean"] = float(np.mean(arr)) if vals else None
            out[f"{key}_median"] = float(np.median(arr)) if vals else None
            out[f"{key}_std"] = float(np.std(arr)) if vals else None
        if self.bead_diameter_um:
            for axis in ("x", "y", "z"):
                out[f"fwhm_{axis}_um_median_bead_corrected"] = bead_corrected_fwhm(
                    out[f"fwhm_{axis}_um_median"], self.bead_diameter_um
                )
        return out

    def rows(self) -> List[Dict[str, Any]]:
        """One dict per bead with the stack label and physical position (um)."""
        vz, vy, vx = self.voxel_size_um
        out = []
        for b in self.beads:
            row = {"stack": self.label}
            row.update(b.to_dict())
            row["z_um"] = b.centroid_voxel[0] * vz
            row["y_um"] = b.centroid_voxel[1] * vy
            row["x_um"] = b.centroid_voxel[2] * vx
            out.append(row)
        return out


def write_csv(results: List["PSFResult"], path) -> None:
    """Per-bead rows of one or more stacks in one CSV file."""
    import csv
    from pathlib import Path

    with Path(path).open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=_CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for result in results:
            for row in result.rows():
                writer.writerow(row)
